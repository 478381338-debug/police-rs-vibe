// R4：判读卡事实来源、停止分支、批次切换与补查草案的实机验收。
const { chromium } = require("../../_tmp/node_modules/playwright-core");
const { spawn } = require("node:child_process");
const { mkdtempSync, mkdirSync, writeFileSync } = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const root = path.resolve(__dirname, "../..");
const temp = path.join(root, ".tmp");
mkdirSync(temp, { recursive: true });
const instance = mkdtempSync(path.join(temp, "r4-ui-"));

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
`], {
    cwd: root, windowsHide: true, stdio: ["ignore", "pipe", "pipe"],
    env: { ...process.env, POLICE_INSTANCE_DIR: instance,
      YANTAI_RELEASE_DIR: path.join(instance, "releases"), POLICE_DB_BACKEND: "sqlite",
      POLICE_DB_PATH: path.join(instance, "police.db"), POLICE_REDIS_URL: "",
      POLICE_AGENT_LLM_ENABLED: "0", POLICE_AGENT_RUNTIME_MODE: "local_multi",
      POLICE_DEMO_MODE: "1", POLICE_WEB_USER: "", POLICE_WEB_PASSWORD: "" }
  });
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
      server.once("error", fail);
      server.once("exit", code => fail(Error("test server exited " + code)));
    });
    const base = "http://127.0.0.1:" + port;
    browser = await chromium.launch({ channel: "msedge", headless: true });
    const page = await browser.newPage({ viewport: { width: 1440, height: 960 } });
    page.setDefaultTimeout(30000);
    await page.route("**/*", route => {
      const url = new URL(route.request().url());
      return url.origin !== base || url.pathname.startsWith("/api/tile/") ? route.abort() : route.continue();
    });
    const login = await page.request.post(base + "/api/auth/login",
      { data: { username: "reviewer", password: "Reviewer@12345" } });
    assert.equal(login.status(), 200);

    // 停止分支：gap 事件必须 gap_stop，且事实来源可回查。
    await page.goto(base + "/yantai?event_id=YT-E-2026-003");
    await page.locator("#yw-assist-run").click();
    await page.getByRole("heading", { name: "先补有效观测" }).waitFor();
    await page.getByText("事实来源（", { exact: false }).waitFor();
    const gapFacts = await page.locator(".yw-assist").innerText();
    assert.match(gapFacts, /工具|字段/);
    const gapCard = await page.locator(".yw-assist").innerText();
    assert(!gapCard.includes("下一步核查建议"), "gap_stop 不应给处置建议");
    await page.locator(".yw-assist").screenshot({ path: path.join(instance, "停止分支事实卡.png") });

    // 切换另一事件：不得残留上一事件的判读与事实。
    await page.goto(base + "/yantai?event_id=YT-E-2026-001");
    await page.locator("#boot-screen").waitFor({ state: "hidden" });
    const oldCard = await page.locator(".yw-assist").innerText();
    assert(!oldCard.includes("先补有效观测") || !oldCard.includes("YT-E-2026-003"));
    await page.locator("#yw-assist-run").click();
    await page.waitForFunction(() => {
      const el = document.querySelector(".yw-assist");
      return el && el.querySelector(".yw-assist-gate") && el.textContent.includes("YT-E-2026-001");
    });
    const validCard = await page.locator(".yw-assist").innerText();
    assert.notEqual(validCard, gapCard);
    await page.locator(".yw-assist").screenshot({ path: path.join(instance, "有效事件事实卡.png") });

    // 补查草案：同一批次事件生成计划并可回放快照。
    const events = await page.request.get(base + "/api/yantai/events");
    assert.equal(events.status(), 200);
    const ids = (await events.json()).items.map(item => item.id).slice(0, 3);
    const planResp = await page.request.post(base + "/api/yantai/review-plans", {
      data: { event_ids: ids, image_scenes: 1, analyst_minutes: 30 } });
    assert.equal(planResp.status(), 201, await planResp.text());
    const plan = await planResp.json();
    assert(plan.snapshot_digest && plan.plan_id);
    const fetched = await page.request.get(base + "/api/yantai/review-plans/" + plan.plan_id);
    assert.equal(fetched.status(), 200);
    writeFileSync(path.join(instance, "plan.json"), JSON.stringify({
      plan_id: plan.plan_id, release_id: plan.release_id,
      selected: plan.selected.length, gaps: plan.gaps.length }, null, 2));
    console.log("通过：停止分支事实卡、事件切换无残留、有效事件判读、补查草案。证据 " + instance);
  } finally {
    try { if (browser) await browser.close(); } finally { writeFileSync(path.join(instance, "stop"), ""); }
  }
}
run().catch(err => { console.error(err); process.exitCode = 1; });
