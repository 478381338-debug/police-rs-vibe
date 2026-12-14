// 20261214 方案：影像复核视图、选择栏、单期禁用与切换清空（回环地址 + 临时实例）。
const { chromium } = require("../../_tmp/node_modules/playwright-core");
const { spawn } = require("node:child_process");
const { mkdtempSync, mkdirSync } = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");

const root = path.resolve(__dirname, "../..");
const temp = path.join(root, ".tmp");
mkdirSync(temp, { recursive: true });
const instance = mkdtempSync(path.join(temp, "review-view-"));

async function startServer() {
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
      POLICE_DB_BACKEND: "sqlite", POLICE_DB_PATH: path.join(instance, "police.db"),
      POLICE_REDIS_URL: "", POLICE_AGENT_LLM_ENABLED: "0",
      POLICE_DEMO_MODE: "1", POLICE_WEB_USER: "", POLICE_WEB_PASSWORD: "" },
  });
  server.stderr.pipe(process.stderr);
  const port = await new Promise((ok, fail) => {
    const timer = setTimeout(() => fail(Error("临时工作台 60 秒内未就绪")), 60000);
    const lines = require("node:readline").createInterface({ input: server.stdout });
    lines.on("line", (line) => {
      const ready = /^READY (\d+)$/.exec(line);
      if (ready) { clearTimeout(timer); ok(Number(ready[1])); }
    });
    server.once("exit", (code) => { clearTimeout(timer); fail(Error("server exited " + code)); });
  });
  return { server, base: "http://127.0.0.1:" + port };
}

async function pickRegion(page, id) {
  await page.evaluate((value) => {
    const sel = document.querySelector("#yw-region");
    sel.value = value;
    sel.dispatchEvent(new Event("change", { bubbles: true }));
  }, id);
  await page.waitForFunction((value) =>
    window.__cmpViewer && window.__cmpViewer.scene &&
    window.__cmpViewer.scene.pairId === value, id, { timeout: 20000 });
  await page.waitForTimeout(400);
}

async function clickStage(page, fx, fy) {
  const box = await page.locator("#yw-compare-stage").boundingBox();
  await page.mouse.click(box.x + box.width * fx, box.y + box.height * fy);
  await page.waitForTimeout(900);
}

async function main() {
  const { server, base } = await startServer();
  let browser;
  try {
    browser = await chromium.launch({ channel: "msedge", headless: true });
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(30000);
    await page.route("**/*", (route) => {
      const url = new URL(route.request().url());
      return url.origin !== base || url.pathname.startsWith("/api/tile/")
        ? route.abort() : route.continue();
    });
    await page.goto(base + "/yantai");
    await page.waitForFunction(() =>
      document.querySelectorAll("#yw-region option").length >= 3);
    await page.waitForTimeout(1200);

    // 1. 选择栏：场景、业务批次、云端运行分列
    await pickRegion(page, "p07_2023b");
    const sceneText = await page.locator("#yw-rb-scene").innerText();
    assert(sceneText.includes("p07_2023b"), "选择栏未显示影像场景");
    assert(/v20261209_01/.test(sceneText), "选择栏未显示版本");
    assert((await page.locator("#yw-rb-runtime").innerText()).includes("未发起"),
           "云端运行不应被业务批次替代");
    assert(!(await page.locator("#yw-rb-batch").innerText()).includes("未发起"));

    // 2. 影像复核视图：收起队列、放大画布，可返回
    await page.locator("#yw-review-focus").click();
    await page.waitForTimeout(300);
    assert(await page.locator("#yw-shell").evaluate((el) =>
      el.classList.contains("review-focus")), "未进入影像复核视图");
    const shellCols = await page.locator("#yw-shell").evaluate((el) =>
      getComputedStyle(el).gridTemplateColumns.split(" ")[0]);
    assert(parseFloat(shellCols) === 0, "复核视图未收起队列");
    await page.locator("#yw-review-exit").click();
    await page.waitForTimeout(200);
    assert(!(await page.locator("#yw-shell").evaluate((el) =>
      el.classList.contains("review-focus"))), "未退出影像复核视图");

    // 3. 单期证据包：禁用卷帘与差值，统计给出原因
    await pickRegion(page, "MINING-BELT-ANN-08");
    assert(await page.locator("#yw-compare").evaluate((el) =>
      el.classList.contains("single-phase")), "单期未标记");
    assert(await page.locator("#yw-split").isDisabled(), "单期仍可拖动卷帘");
    assert(await page.locator("#yw-overlay-dndvi").isDisabled(), "单期仍可开关 ΔNDVI");
    assert((await page.locator("#yw-rb-status").innerText()).includes("单期"));

    await page.locator('[data-vselect="point"]').click();
    await clickStage(page, 0.5, 0.5);
    const singleStats = await page.locator("#yw-stats").innerText();
    assert(singleStats.includes("单期"), "单期点查未说明禁用差值");

    // 4. 多期证据包：切回后恢复卷帘与差值
    await pickRegion(page, "MINING-BELT-ANN-01");
    assert(!(await page.locator("#yw-compare").evaluate((el) =>
      el.classList.contains("single-phase"))), "多期仍停在单期状态");
    assert(!(await page.locator("#yw-split").isDisabled()), "多期卷帘未恢复");
    assert((await page.locator("#yw-phase-base option").count()) >= 2);

    // 5. 切换场景清空旧统计与旧选择
    await pickRegion(page, "p07_2023b");
    await page.evaluate(() => {
      window.__cmpViewer.setSelectMode("point");
      document.querySelectorAll("[data-vselect]").forEach((b) =>
        b.setAttribute("aria-pressed", String(b.dataset.vselect === "point")));
    });
    await page.waitForFunction(() => window.__cmpViewer.selectMode === "point");
    await clickStage(page, 0.5, 0.5);
    await page.waitForFunction(() => {
      const el = document.querySelector("#yw-stats");
      return el && !el.hidden;
    }, { timeout: 10000 });
    assert(await page.locator("#yw-stats").isVisible(), "点查结果未显示");
    await pickRegion(page, "p07_recent");
    assert(await page.locator("#yw-stats").isHidden(), "切换场景后旧统计未清空");
    assert((await page.locator("#yw-rb-scene").innerText()).includes("p07_recent"));

    await page.screenshot({ path: path.join(instance, "review-view.png") });
    console.log("REVIEW_VIEW_SMOKE_OK");
  } finally {
    try { if (browser) await browser.close(); } catch (_) { /* ignore */ }
    server.kill();
  }
}

main().catch((err) => {
  console.error(err && err.stack || err);
  process.exit(1);
});
