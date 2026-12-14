// 前台实体作用与智能体帮办联调：数据状态卡、判读帮助摘要、中文协办流水线、KML 下载、
// 经验记忆库、云底座弹窗、案件协办实效卡。使用临时实例，不连接现有工作台或云租户。
const { chromium } = require("../../_tmp/node_modules/playwright-core");
const { spawn } = require("node:child_process");
const { mkdtempSync, mkdirSync, writeFileSync } = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const root = path.resolve(__dirname, "../..");
const temp = path.join(root, ".tmp");
mkdirSync(temp, { recursive: true });
const instance = mkdtempSync(path.join(temp, "value-ui-"));

async function run() {
  const server = spawn(path.join(root, ".venv/Scripts/python.exe"), ["-u", "-c", `
import asyncio, os, uvicorn
from pathlib import Path

class TestServer(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets)
        if self.started:
            print("READY", self.servers[0].sockets[0].getsockname()[1], flush=True)
            self.stop_task = asyncio.create_task(self.wait_for_stop())

    async def wait_for_stop(self):
        marker = Path(os.environ["POLICE_INSTANCE_DIR"]) / "stop"
        for _ in range(600):
            if marker.exists():
                break
            await asyncio.sleep(0.5)
        self.should_exit = True

TestServer(uvicorn.Config("app.main:app", host="127.0.0.1", port=0, access_log=False)).run()
`],
    { cwd: root, windowsHide: true, stdio: ["ignore", "pipe", "pipe"], env: { ...process.env, POLICE_INSTANCE_DIR: instance,
      YANTAI_RELEASE_DIR: path.join(instance, "releases"),
      POLICE_DB_BACKEND: "sqlite", POLICE_DB_PATH: path.join(instance, "police.db"), POLICE_REDIS_URL: "",
      POLICE_AGENT_LLM_ENABLED: "0", POLICE_AGENT_RUNTIME_MODE: "local_multi",
      POLICE_DEMO_MODE: "1", POLICE_WEB_USER: "", POLICE_WEB_PASSWORD: "" } });
  let browser;
  server.stderr.pipe(process.stderr);
  try {
    const port = await new Promise((ok, fail) => {
      const timer = setTimeout(() => fail(Error("临时工作台在 60 秒内未就绪")), 60000);
      const lines = require("node:readline").createInterface({ input: server.stdout });
      lines.on("line", line => {
        const ready = /^READY (\d+)$/.exec(line);
        if (ready) { clearTimeout(timer); ok(Number(ready[1])); }
      });
      server.once("exit", () => clearTimeout(timer));
      server.once("error", fail);
      server.once("exit", code => fail(Error("test server exited " + code)));
    });
    const base = "http://127.0.0.1:" + port;
    browser = await chromium.launch({ channel: "msedge", headless: true });
    const page = await browser.newPage({ viewport: { width: 1440, height: 960 }, acceptDownloads: true });
    page.setDefaultTimeout(30000);
    await page.route("**/*", route => {
      const url = new URL(route.request().url());
      return url.origin !== base || url.pathname.startsWith("/api/tile/") ? route.abort() : route.continue();
    });
    const login = await page.request.post(base + "/api/auth/login",
      { data: { username: "admin", password: "Admin@12345" } });
    assert.equal(login.status(), 200);

    // 1. 现有数据状态分析卡 + L1–L8 就绪矩阵 + 缺口展开
    await page.goto(base + "/yantai?event_id=YT-E-2026-001");
    await page.locator("#yw-ds-slots .yw-ds-slot").first().waitFor();
    assert.equal(await page.locator("#yw-ds-slots .yw-ds-slot").count(), 8);
    assert((await page.locator("#yw-ds-slots .yw-ds-slot.active").count()) >= 1);
    assert.equal((await page.locator("#yw-ds-gap-count").innerText()).trim(), "3");
    assert.equal(await page.locator("#yw-ds-gaps").isHidden(), true);
    await page.locator("#yw-ds-gaps-toggle").click();
    assert.equal(await page.locator("#yw-ds-gaps").isVisible(), true);
    assert.equal(await page.locator("#yw-ds-gaps .yw-ds-gap-item").count(), 3);
    assert((await page.locator("#ywf-supp").innerText()).includes("已过滤"));
    await page.screenshot({ path: path.join(instance, "数据状态分析.png") });

    // 2. 单事件判读卡：先给 3 项办案帮助，再给技术审计
    await page.locator("#yw-assist-run").click();
    await page.getByRole("heading", { name: "先补资料" }).waitFor();
    assert((await page.locator(".yw-assist-brief").innerText()).includes("排误反证"));
    assert((await page.locator(".yw-assist-brief").innerText()).includes("还缺哪些材料"));
    assert.equal(await page.locator(".yw-ab-card").count(), 3);
    const source = await page.locator(".yw-assist-source").innerText();
    assert(source.includes("本地多智能体") && source.includes("调用"));
    await page.locator(".yw-assist").screenshot({ path: path.join(instance, "判读帮助卡.png") });

    // 人工核实经验 → 策展为可回滚版本（供经验记忆库验证）
    const evRes = await page.request.get(base + "/api/yantai/events/YT-E-2026-001");
    const runId = (await evRes.json()).latest_assist.agent_run_id;
    const fbRes = await page.request.post(base + "/api/yantai/events/YT-E-2026-001/feedback",
      { data: { verdict: "excluded", reason_code: "农田清表", assessment: "needs_correction",
          assist_run_id: runId, note: "人工核实为连片农田清表，非采掘变化" } });
    assert.equal(fbRes.status(), 200, await fbRes.text());
    const feedbackId = (await fbRes.json()).feedback.id;
    const curate = await page.request.post(base + "/api/yantai/feedback/" + encodeURIComponent(feedbackId) + "/curate",
      { data: { title: "P07 农田清表误报反证", exclusion_rule: "变化位于连片农田且无堆体外扩", version: "v2026.12" } });
    assert.equal(curate.status(), 200, await curate.text());

    // 3. 全局协办抽屉：中文工具名 + 云端执行态 + 航线下载
    await page.locator("#sn-assist-btn").click();
    await page.locator("#sa-drawer").waitFor();
    assert.equal(await page.locator("#sa-event").inputValue(), "YT-E-2026-001");
    await page.locator('[data-act="assist"]').click();
    await page.locator("#sa-result .sa-gate").waitFor();
    const exec = await page.locator(".sa-exec").innerText();
    assert(exec.includes("本地多智能体"));
    const roles = await page.locator(".sa-role i").allInnerTexts();
    const joined = roles.join(" ");
    assert(joined.includes("干扰排误诊断") && (joined.includes("读取线索与影像状态") || joined.includes("读取预警事件事实")), joined);
    assert(!joined.includes("classify_disturbance"), joined);
    await page.locator('[data-act="route"]').click();
    await page.locator("#sa-dl-kml").waitFor();
    const [kml] = await Promise.all([
      page.waitForEvent("download"),
      page.locator("#sa-dl-kml").click(),
    ]);
    assert(kml.suggestedFilename().endsWith(".kml"));
    await page.locator("#sa-result").screenshot({ path: path.join(instance, "协办抽屉.png") });
    await page.locator("#sa-close").click();

    // 4. 经验记忆库：沉淀概览 + 脱敏预览 + CSV 导出
    await page.goto(base + "/yantai");
    await page.locator(".yw-menu summary", { hasText: "数据更新" }).click();
    await page.locator("#yw-memory-open").click();
    await page.locator("#ywm-metrics .ywm-kpis").waitFor();
    assert.equal(await page.locator("#ywm-metrics .ywm-kpis > div").count(), 3);
    await page.locator("#ywm-versions .ywm-ver").first().waitFor();
    assert((await page.locator("#ywm-versions").innerText()).includes("v2026.12"));
    page.once("dialog", (dialog) => dialog.accept());
    await page.locator('[data-deactivate="v2026.12"]').click();
    await page.waitForFunction(() =>
      document.querySelector("#ywm-versions")?.textContent.includes("暂无激活经验版本"));
    await page.locator("#ywm-preview").click();
    await page.locator("#ywm-export-preview .ywm-feedback").waitFor();
    assert((await page.locator("#ywm-export-preview").innerText()).includes("YT-E-2026-001"));
    const [csv] = await Promise.all([
      page.waitForEvent("download"),
      page.locator("#ywm-export").click(),
    ]);
    assert(csv.suggestedFilename().endsWith(".csv"));
    await page.locator("#ywm-overlay").screenshot({ path: path.join(instance, "经验记忆库.png") });
    await page.locator("#ywm-close").click();

    // 5. 系统说明：云底座 6 卡 + 近 7 天运行统计
    await page.locator("#sn-about-btn").click();
    await page.locator("#sn-cards .sn-card").first().waitFor();
    assert.equal(await page.locator("#sn-cards .sn-card").count(), 6);
    const cards = await page.locator("#sn-cards").innerText();
    assert(cards.includes("本地多智能体") && cards.includes("本地 SQLite") && cards.includes("本地内存"));
    await page.locator("#sn-runtime-details summary").click();
    await page.locator("#sn-runtime-stats .sn-stats").waitFor();
    assert((await page.locator("#sn-runtime-stats").innerText()).includes("工具调用"));
    await page.locator("#sn-about-modal").screenshot({ path: path.join(instance, "系统说明.png") });
    await page.locator(".sn-modal-close").click();

    // 6. 案件页：协办实效 4 格 + 证据存储标识
    const draft = await page.request.post(base + "/api/yantai/events/YT-E-2026-001/case-draft", { data: {} });
    assert.equal(draft.status(), 200);
    const caseId = (await draft.json()).case.id;
    await page.goto(base + "/workspace?case=" + encodeURIComponent(caseId));
    await page.locator("#boot-screen").waitFor({ state: "hidden" });
    await page.locator("#case-assist-value .assist-value-cell").first().waitFor();
    assert.equal(await page.locator("#case-assist-value .assist-value-cell").count(), 4);
    const cells = await page.locator("#case-assist-value").innerText();
    assert(cells.includes("排误与依据研判") && cells.includes("证据链完整性"));
    assert((await page.locator("#evidence-store-badge").innerText()).includes("存储"));
    await page.locator("#case-assist-value").scrollIntoViewIfNeeded();
    await page.waitForTimeout(600);
    await page.screenshot({ path: path.join(instance, "案件协办实效.png") });

    // 7. 智能体页经验摘要不再藏在 debug 模式
    await page.goto(base + "/agent");
    const learning = page.locator("#agent-learning");
    await learning.waitFor();
    await page.waitForFunction(() => document.getElementById("agent-learning")?.textContent.includes("已沉淀"));
    assert((await learning.innerText()).includes("已沉淀"));

    console.log("通过：数据状态卡、判读帮助、协办中文化与 KML、经验记忆库、云底座、案件实效卡。截图目录 " + instance);
  } finally {
    try { if (browser) await browser.close(); } finally { writeFileSync(path.join(instance, "stop"), ""); }
  }
}
run().catch(err => { console.error(err); process.exitCode = 1; });