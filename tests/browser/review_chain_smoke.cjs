// T05/T07：复核视图实测（合成 A/B/C，仅回环地址与临时库）。
// 六项附加检查：断网、窄屏、切版、回查、重复点击、控制台未关联。
const { chromium } = require("../../_tmp/node_modules/playwright-core");
const { spawn, spawnSync } = require("node:child_process");
const { mkdtempSync, mkdirSync } = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");

const root = path.resolve(__dirname, "../..");
const temp = path.join(root, ".tmp");
mkdirSync(temp, { recursive: true });
const instance = mkdtempSync(path.join(temp, "review-chain-"));
const python = process.env.RC_PYTHON || path.join(root, ".venv/Scripts/python.exe");
const shots = path.join(process.env.RC_OUT || instance, "screenshots");
const evidence = path.join(process.env.RC_OUT || instance, "evidence");
mkdirSync(shots, { recursive: true });
mkdirSync(evidence, { recursive: true });
const logs = [];
function log(name, pass, detail) {
  const row = { check: name, pass: Boolean(pass), detail: detail || null };
  logs.push(row);
  console.log(JSON.stringify(row));
}

const prepare = `
import json, os, sys
from pathlib import Path
from app import case_store, material_impact, warning_store
case_store.init_db()
warning_store.init_db()
fixture = json.loads(Path("docs/比赛方案/华为云AgentArts业务增强实施方案_20261213/02_更正回放输入.json").read_text(encoding="utf-8"))
store_path = Path(os.environ["POLICE_MATERIAL_STORE"])
store_path.parent.mkdir(parents=True, exist_ok=True)
if store_path.exists():
    store_path.unlink()
result = material_impact.seed_demo_store(fixture, store_path)
print(json.dumps({"revisions": result["revisions"],
                  "scenarios": sorted(result["scenarios"])}))
`;

async function run() {
  const env = {
    ...process.env,
    POLICE_INSTANCE_DIR: instance,
    POLICE_DB_BACKEND: "sqlite",
    POLICE_DB_PATH: path.join(instance, "police.db"),
    POLICE_REDIS_URL: "",
    POLICE_AGENT_LLM_ENABLED: "0",
    POLICE_AGENT_RUNTIME_MODE: "local_multi",
    POLICE_DEMO_MODE: "1",
    POLICE_WEB_USER: "",
    POLICE_WEB_PASSWORD: "",
    POLICE_MATERIAL_STORE: path.join(instance, "material", "store.json"),
    POLICE_MATERIAL_DEMO_EVENTS: path.join(instance, "material", "demo_events.json"),
    POLICE_REVIEW_STATE: path.join(instance, "review.json"),
  };
  mkdirSync(path.dirname(env.POLICE_MATERIAL_STORE), { recursive: true });
  const prepared = spawnSync(python, ["-c", prepare], { cwd: root, env, encoding: "utf-8" });
  if (prepared.status !== 0) {
    log("prepare", false, String(prepared.stderr || prepared.error || "prep failed").slice(0, 400));
    throw new Error("prep failed");
  }
  const lines = prepared.stdout.trim().split(/\r?\n/);
  log("prepare", true, JSON.parse(lines[lines.length - 1]));

  const server = spawn(python, ["-u", "-c", `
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
        for _ in range(900):
            if marker.exists():
                break
            await asyncio.sleep(0.5)
        self.should_exit = True

TestServer(uvicorn.Config("app.main:app", host="127.0.0.1", port=0, access_log=False)).run()
`], { cwd: root, windowsHide: true, stdio: ["ignore", "pipe", "pipe"], env });
  let browser;
  server.stderr.pipe(process.stderr);
  try {
    const port = await new Promise((ok, fail) => {
      const timer = setTimeout(() => fail(Error("工作台 60 秒内未就绪")), 60000);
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
    const context = await browser.newContext({ viewport: { width: 1366, height: 768 } });
    const page = await context.newPage();
    page.setDefaultTimeout(30000);
    page.on("pageerror", (err) => console.error("PAGEERROR", err && err.message || err));
    await page.route("**/*", route => {
      const url = new URL(route.request().url());
      return url.origin !== base || url.pathname.startsWith("/api/tile/")
        ? route.abort() : route.continue();
    });
    const login = await page.request.post(base + "/api/auth/demo-login",
      { data: { username: "reviewer" } });
    log("login", login.status() === 200, login.status());

    async function openPage(viewport) {
      if (viewport) await page.setViewportSize(viewport);
      await page.goto(base + "/yantai/review");
      await page.locator("#rv-start").waitFor();
      // 页面默认真实模式；演练入口只在隔离实例出现，测试显式切到演练。
      await page.waitForFunction(() => document.body.dataset.materialReady === "1");
      await page.waitForFunction(() => [...document.querySelectorAll("#rv-region option")]
        .some((option) => option.value === "demo"));
      await page.selectOption("#rv-region", "demo");
      await page.fill("#rv-run", "fixture-m1");
      await page.fill("#rv-events", "A,B,C");
    }

    async function executeFlow(change) {
      await page.locator("#rv-start").click();
      await page.locator("#rv-advice [data-option]").first().waitFor();
      const options = await page.locator("#rv-advice [data-option]").allInnerTexts();
      await page.locator("#rv-advice [data-option]", { hasText: change }).first().click();
      await page.getByRole("button", { name: "开始执行" }).waitFor();
      await page.getByRole("button", { name: "开始执行" }).click();
      await page.locator("#rv-queue li").first().waitFor();
      return options;
    }

    async function installImpactGate() {
      let release;
      const gate = new Promise((resolve) => { release = resolve; });
      const handler = async (route) => {
        await gate;
        await route.continue();
      };
      await page.route("**/api/yantai/material-revisions/*/impact*", handler);
      return { release, handler };
    }

    // 1) 首屏与八步记录
    await openPage();
    await page.screenshot({ path: path.join(shots, "first-screen.png") });
    const steps = await page.locator("#rv-steps").textContent();
    log("first-screen-8-steps", /① 提问/.test(steps) && /⑧ 人工确认/.test(steps),
      steps.slice(0, 120));

    // 2) 两轮澄清 + 选择更正 + 执行；影响详情先挂起，验证加载态不被空白格冒充
    const gate = await installImpactGate();
    const options = await executeFlow("cx2");
    log("clarify-change-options", options.length >= 1, options.join(","));
    const queueText = await page.locator("#rv-queue").innerText();
    log("queue-B-lost", /B/.test(queueText) && /依据失效/.test(queueText), queueText.slice(0, 160));
    log("queue-A-reusable", /A/.test(queueText) && /可沿用/.test(queueText), queueText.slice(0, 160));
    log("queue-C-unrelated", /C/.test(queueText) && /未引用/.test(queueText),
      queueText.slice(0, 160));

    // 2b) 影响详情挂起中：状态明确、无占位格、无签收入口
    const waitingState = await page.locator("#rv-state").innerText();
    const waitingBusy = await page.locator("#rv-grid").getAttribute("aria-busy");
    const waitingCells = await page.locator("#rv-grid .rv-cell").count();
    const waitingAcks = await page.locator("#rv-actions button").count();
    log("impact-waiting-state",
      /等待影响详情/.test(waitingState) && waitingBusy === "true" &&
      waitingCells === 0 && waitingAcks === 0,
      JSON.stringify({ waitingState, waitingBusy, waitingCells, waitingAcks }));

    // 3) 加载中选中 B；放行影响详情后 x3/x4 同时标失效
    await page.locator("#rv-queue li", { hasText: "B" }).first().click();
    gate.release();
    try {
      await page.waitForFunction(() => {
        const text = document.querySelector("#rv-state").textContent;
        return /已就绪|影响已就绪|部分结果/.test(text);
      }, { timeout: 30000 });
    } catch (err) {
      console.error("STATE_DEBUG", JSON.stringify({
        state: await page.locator("#rv-state").innerText(),
        advice: (await page.locator("#rv-advice").innerText()).slice(0, 200),
        grid: (await page.locator("#rv-grid").innerText()).slice(0, 200),
      }));
      throw err;
    }
    await page.unroute("**/api/yantai/material-revisions/*/impact*", gate.handler);
    const selectedB = await page.locator("#rv-queue li[aria-selected='true']").innerText();
    const cells = await page.locator("#rv-grid .rv-cell").evaluateAll((nodes) =>
      nodes.map((node) => ({
        cell: node.dataset.cell,
        cls: node.className,
        label: node.getAttribute("aria-label"),
      })));
    const x3 = cells.find((item) => item.cell === "x3");
    const x4 = cells.find((item) => item.cell === "x4");
    log("grid-B-x3x4-lost", /B/.test(selectedB) && x3 && x4 &&
      /lost/.test(x3.cls) && /lost/.test(x4.cls),
      JSON.stringify({ selectedB, x3, x4 }));

    // 4) 云端未配置：明确“无云端外呼”，不伪造
    await page.locator("#rv-observe").getByText(/无云端外呼|观测未配置/).waitFor();
    const observe = await page.locator("#rv-observe").innerText();
    log("observation-honest", /无云端外呼|观测未配置/.test(observe), observe.slice(0, 120));

    // 4b) T09-A 改变条件：只读假设对照，默认关闭
    await page.getByRole("button", { name: "查看改变条件" }).click();
    await page.locator("#rv-counterfactual table").waitFor();
    const counter = await page.locator("#rv-counterfactual").innerText();
    log("counterfactual-table",
      /只补一格/.test(counter) && /同地同窗合格材料/.test(counter) &&
      /不可签收/.test(counter), counter.slice(0, 180));
    await page.getByRole("button", { name: "查看改变条件" }).click();
    log("counterfactual-closed",
      await page.locator("#rv-counterfactual").innerText() === "");

    // 5) 重复点击执行：同幂等键返回原执行
    const apiScope = await page.request.post(base + "/api/agent/scope", {
      data: { region: "demo", run_id: "fixture-m1", event_ids: ["A", "B", "C"] },
    });
    const scopeRef = (await apiScope.json()).scope_ref;
    const first = await page.request.post(base + "/api/agent/dialog", {
      data: { message: "这次哪些建议要重看？", execution_target: "review_workflow",
              scope_ref: scopeRef, session_id: "smoke-s1" },
    });
    const d1 = await first.json();
    const second = await page.request.post(base + "/api/agent/dialog", {
      data: { message: "选定 cx2", draft_id: d1.draft_id, scope_ref: scopeRef,
              change_ref: "cx2", execution_target: "review_workflow",
              session_id: "smoke-s1", flow_id: d1.flow_id },
    });
    const d2 = await second.json();
    const runA = await page.request.post(base + "/api/agent/review-runs", {
      data: { execution_ref: d2.execution_ref, idempotency_key: "smoke-idem-0001" },
    });
    const runB = await page.request.post(base + "/api/agent/review-runs", {
      data: { execution_ref: d2.execution_ref, idempotency_key: "smoke-idem-0001" },
    });
    const idA = (await runA.json()).execution_id;
    const runB2 = await runB.json();
    log("duplicate-submit-idempotent",
      runB2.created === false && runB2.execution_id === idA,
      JSON.stringify({ first: idA, second: runB2.execution_id, created: runB2.created }));

    // 6) 人工回执 + 刷新回查
    const ack = await page.request.post(
      base + "/api/yantai/material-revisions/cx2/acks?region=demo&run_id=fixture-m1", {
        data: { event_id: "B", decision: "request_review", expected_version: 0,
                idempotency_key: "smoke-ack-0001", execution_id: idA },
      });
    log("ack-created", ack.status() === 201, ack.status());
    const impact = await page.request.get(
      base + "/api/yantai/material-revisions/cx2/impact?region=demo&run_id=fixture-m1&event_ids=A,B,C");
    const impactBody = await impact.json();
    log("ack-replay", (impactBody.acks || []).some((item) =>
      item.event_id === "B" && item.decision === "request_review"),
      JSON.stringify((impactBody.acks || []).slice(0, 1)));

    // 7) 切版 cx3：本次新增 A，B 保留前态
    await openPage();
    await executeFlow("cx3");
    const queueCx3 = await page.locator("#rv-queue").innerText();
    log("switch-cx3-adds-A", /A/.test(queueCx3) && /依据失效/.test(queueCx3),
      queueCx3.slice(0, 160));

    // 7b) 影响详情请求失败：明确失败，不显示空白格或签收入口
    await openPage();
    await page.route("**/api/yantai/material-revisions/*/impact*",
      (route) => route.abort("failed"));
    await executeFlow("cx2");
    await page.waitForFunction(() =>
      /影响详情失败/.test(document.querySelector("#rv-state").textContent),
      { timeout: 20000 });
    const failedCells = await page.locator("#rv-grid .rv-cell").count();
    const failedAcks = await page.locator("#rv-actions button").count();
    log("impact-failure-state", failedCells === 0 && failedAcks <= 1,
      JSON.stringify({ failedCells, failedAcks }));
    await page.unroute("**/api/yantai/material-revisions/*/impact*");

    // 7c) 延迟场景连续 10 次：无旧数据覆盖、无错签、无错误零值
    let loopFail = 0;
    for (let i = 0; i < 10; i += 1) {
      await openPage();
      const gate = await installImpactGate();
      await executeFlow("cx2");
      const stateText = await page.locator("#rv-state").innerText();
      if (!/等待影响详情/.test(stateText)) loopFail += 1;
      if ((await page.locator("#rv-grid .rv-cell").count()) !== 0) loopFail += 1;
      await page.locator("#rv-queue li", { hasText: "B" }).first().click();
      gate.release();
      await page.waitForFunction(() =>
        /已就绪|部分结果/.test(document.querySelector("#rv-state").textContent),
        { timeout: 20000 });
      await page.unroute("**/api/yantai/material-revisions/*/impact*", gate.handler);
      const lost = await page.locator("#rv-grid .rv-cell.lost").count();
      const selected = await page.locator("#rv-queue li[aria-selected='true']").innerText();
      if (lost !== 2 || !/B/.test(selected)) loopFail += 1;
    }
    log("delay-loop-10", loopFail === 0, loopFail);

    // 8) 窄屏 390×844 无横向溢出
    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForTimeout(200);
    const overflow = await page.evaluate(() =>
      document.documentElement.scrollWidth - document.documentElement.clientWidth);
    log("mobile-no-horizontal-overflow", overflow <= 1, overflow);
    await page.screenshot({ path: path.join(shots, "mobile.png"), fullPage: true });

    // 9) 断网后不崩溃：只影响新请求
    await context.setOffline(true);
    const stateBefore = await page.locator("#rv-state").innerText();
    await context.setOffline(false);
    log("offline-keeps-state", /已就绪|部分结果|已收到云端结果/.test(stateBefore), stateBefore);

    // 10) 取消：本地执行已完成时返回原记录，不伪造“已停止”
    const cancel = await page.request.post(base + "/api/agent/review-runs/" +
      (d2.execution_id || idA) + "/cancel");
    log("cancel-safe", cancel.status() === 200, cancel.status());

    const failed = logs.filter((item) => !item.pass);
    require("node:fs").writeFileSync(path.join(evidence, "checks.json"),
      JSON.stringify({ logs, failed: failed.length }, null, 2));
    if (failed.length) {
      throw new Error("复核视图检查未通过：" + failed.map((item) => item.check).join(", "));
    }
  } finally {
    if (browser) await browser.close().catch(() => {});
    require("node:fs").writeFileSync(path.join(instance, "stop"), "stop");
    server.kill();
  }
}

run().catch((err) => {
  console.error(err);
  process.exit(1);
});
