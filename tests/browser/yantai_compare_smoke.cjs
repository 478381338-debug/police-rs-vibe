// 同步影像精查浏览器冒烟：满幅、卷帘、缩放、点查/框选、0 候选与年度证据包多期切换。
// 使用临时 SQLite 实例；屏蔽全部外网与 /api/tile/*，不读写现有工作台数据。
const { chromium } = require("../../_tmp/node_modules/playwright-core");
const { spawn } = require("node:child_process");
const { mkdtempSync, mkdirSync } = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const root = path.resolve(__dirname, "../..");
const temp = path.join(root, ".tmp");
mkdirSync(temp, { recursive: true });
const instance = mkdtempSync(path.join(temp, "cmp-ui-"));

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
        for _ in range(1200):
            if marker.exists():
                break
            await asyncio.sleep(0.5)
        self.should_exit = True

TestServer(uvicorn.Config("app.main:app", host="127.0.0.1", port=0, access_log=False)).run()
`], {
    cwd: root, windowsHide: true, stdio: ["ignore", "pipe", "pipe"],
    env: { ...process.env, POLICE_INSTANCE_DIR: instance,
      YANTAI_RELEASE_DIR: path.join(instance, "releases"),
      POLICE_DB_BACKEND: "sqlite", POLICE_DB_PATH: path.join(instance, "police.db"),
      POLICE_REDIS_URL: "", POLICE_AGENT_LLM_ENABLED: "0",
      POLICE_DEMO_MODE: "1", POLICE_WEB_USER: "", POLICE_WEB_PASSWORD: "" },
  });
  server.stderr.pipe(process.stderr);
  const port = await new Promise((ok, fail) => {
    const timer = setTimeout(() => fail(Error("临时工作台在 60 秒内未就绪")), 60000);
    const lines = require("node:readline").createInterface({ input: server.stdout });
    lines.on("line", (line) => {
      const ready = /^READY (\d+)$/.exec(line);
      if (ready) { clearTimeout(timer); ok(Number(ready[1])); }
    });
    server.once("exit", (code) => { clearTimeout(timer); fail(Error("server exited " + code)); });
  });
  return { server, base: "http://127.0.0.1:" + port };
}

async function compareBox(page) {
  await page.evaluate(() => document.querySelector("#yw-compare").scrollIntoView({ block: "center" }));
  await page.waitForTimeout(250);
  return page.locator("#yw-compare-stage").boundingBox();
}

async function pickRegion(page, value) {
  await page.evaluate((id) => {
    const sel = document.querySelector("#yw-region");
    sel.value = id;
    sel.dispatchEvent(new Event("change", { bubbles: true }));
  }, value);
  await page.waitForFunction((id) =>
    window.__cmpViewer && window.__cmpViewer.scene &&
    window.__cmpViewer.scene.pairId === id, value, { timeout: 20000 });
  await page.waitForTimeout(400);
}

async function clickStage(page, fx, fy) {
  const box = await compareBox(page);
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
    page.on("pageerror", (err) => { throw err; });

    await page.goto(base + "/yantai");
    await page.waitForFunction(() =>
      document.querySelectorAll("#yw-region option").length >= 3);
    await page.waitForTimeout(1500);

    // 1. 满幅画布：stage 宽度等于容器宽度，影像横向无灰带。
    await pickRegion(page, "p07_2023b");
    const geometry = await page.evaluate(() => {
      const compare = document.querySelector("#yw-compare");
      const stage = document.querySelector("#yw-compare-stage");
      const viewer = window.__cmpViewer;
      const scene = viewer.scene;
      const [x0] = viewer.worldToScreen(scene.extent[0], scene.extent[3]);
      const [x1] = viewer.worldToScreen(scene.extent[2], scene.extent[1]);
      return {
        stage: stage.getBoundingClientRect().width,
        compare: compare.getBoundingClientRect().width,
        imageWidth: x1 - x0,
        mpp: viewer.view.mpp,
        status: scene.status,
      };
    });
    assert(Math.abs(geometry.stage - geometry.compare) <= 2, "画布未满幅");
    assert.equal(geometry.status, "ready_pair");
    assert(geometry.imageWidth >= geometry.stage - 2, "影像横向存在灰带");
    assert.equal((await page.locator("#yw-tag-before").innerText()).startsWith("S2B"), true);
    assert.equal((await page.locator("#yw-tag-after").innerText()).startsWith("S2C"), true);
    const canvasInk = await page.evaluate(() => {
      const canvas = document.querySelector("#yw-canvas-after");
      const ctx = canvas.getContext("2d");
      const data = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
      let nonBlank = 0;
      for (let i = 0; i < data.length; i += 4000) {
        if (data[i] + data[i + 1] + data[i + 2] > 40) nonBlank += 1;
      }
      return nonBlank;
    });
    assert(canvasInk > 50, "画布未绘制影像");
    await page.screenshot({ path: path.join(instance, "01-满幅-1440.png") });

    // 2. 卷帘 0/50/100 与放大倍率
    for (const value of [0, 100, 50]) {
      await page.evaluate((v) => {
        const range = document.querySelector("#yw-split");
        range.value = String(v);
        range.dispatchEvent(new Event("input", { bubbles: true }));
      }, value);
      const split = await page.evaluate(() => window.__cmpViewer.split);
      assert.equal(split, value);
    }
    const beforeZoom = await page.evaluate(() => window.__cmpViewer.view.mpp);
    await page.locator('[data-vzoom="in"]').click();
    const afterZoom = await page.evaluate(() => window.__cmpViewer.view.mpp);
    assert(afterZoom < beforeZoom, "放大未生效");
    await page.locator("[data-vfit]").click();
    const fitMpp = await page.evaluate(() => window.__cmpViewer.view.mpp);
    assert(fitMpp > afterZoom, "查看全区未缩小");

    // 3. 图斑点击与点查/框选统计
    // 上一操作会重绘视图：等两帧后再取屏幕坐标，避免点击落在旧位置上。
    await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(
      () => requestAnimationFrame(resolve))));
    const patch = await page.evaluate(() => {
      const viewer = window.__cmpViewer;
      const item = (viewer.patches || []).find((p) => p.id === "YT-001") || viewer.patches[0];
      const [x, y] = viewer.worldToScreen(item.center_utm[0], item.center_utm[1]);
      const stage = document.querySelector("#yw-compare-stage").getBoundingClientRect();
      return { id: item.id, x: stage.x + x, y: stage.y + y };
    });
    await page.mouse.click(patch.x, patch.y);
    // 用显式可见条件代替固定等待：渲染慢时等，不改变断言标准。
    await page.locator("#yw-patch-pop").waitFor({ state: "visible", timeout: 4000 });
    assert((await page.locator("#yw-patch-pop").isVisible()), "点击图斑未弹出说明");
    assert((await page.locator("#yw-patch-pop").innerText()).includes(patch.id));

    await page.locator('[data-vselect="point"]').click();
    await clickStage(page, 0.5, 0.5);
    const pointText = await page.locator("#yw-stats").innerText();
    assert(pointText.includes("点查结果"), "点查未返回结果");
    assert(pointText.includes("NDVI") && pointText.includes("BSI"));

    await page.locator('[data-vselect="rect"]').click();
    const box = await compareBox(page);
    await page.mouse.move(box.x + box.width * 0.42, box.y + box.height * 0.4);
    await page.mouse.down();
    await page.mouse.move(box.x + box.width * 0.58, box.y + box.height * 0.62, { steps: 8 });
    await page.mouse.up();
    await page.waitForTimeout(1000);
    const polyText = await page.locator("#yw-stats").innerText();
    assert(polyText.includes("选区统计"), "框选未返回统计");
    assert(polyText.includes("共同有效率"));
    await page.screenshot({ path: path.join(instance, "02-框选统计.png") });

    // 4. 0 候选：近一年样区自动进入点查模式，缺测横幅在图框外
    await pickRegion(page, "p07_recent");
    assert.equal((await page.locator("#yw-patch-summary").innerText()).includes("0"), true);
    assert.equal(await page.locator("#yw-patch-empty").isVisible(), true);
    assert.equal(await page.evaluate(() => window.__cmpViewer.selectMode), "point");
    await clickStage(page, 0.5, 0.5);
    assert((await page.locator("#yw-stats").innerText()).includes("点查结果"));

    // 5. 年度证据包：多期真实切换 + 按选中期次统计
    await pickRegion(page, "MINING-BELT-ANN-01");
    const phases = await page.evaluate(() =>
      [...document.querySelectorAll("#yw-phase-base option")].map((o) => o.value));
    assert(phases.length >= 2, "证据包未列出多期");
    await page.evaluate(() => {
      const base = document.querySelector("#yw-phase-base");
      base.value = "T1_2025_summer";
      base.dispatchEvent(new Event("change", { bubbles: true }));
      const now = document.querySelector("#yw-phase-now");
      now.value = "T2_2025_autumn";
      now.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await page.waitForTimeout(900);
    assert((await page.locator("#yw-tag-before").innerText()).includes("2025-05-20"));
    assert((await page.locator("#yw-img-meta").innerText()).includes("观测间隔"));
    await clickStage(page, 0.5, 0.5);
    const packText = await page.locator("#yw-stats").innerText();
    assert(packText.includes("2025-05-20") && packText.includes("2025-10-27"),
           "证据包统计未使用选中期次");
    await page.screenshot({ path: path.join(instance, "03-年度证据包.png") });

    // 6. 视口矩阵：1920 与移动端均满幅、无横向溢出
    await pickRegion(page, "p07_2023b");
    for (const [width, height, tag] of [[1920, 1080, "1920"], [390, 844, "390"]]) {
      await page.setViewportSize({ width, height });
      await page.waitForTimeout(600);
      if (width <= 900) {
        await page.locator('.yw-mobile-tabs button[data-view="map"]').click();
        await page.waitForTimeout(500);
      }
      await page.evaluate(() => document.querySelector("#yw-compare").scrollIntoView({ block: "center" }));
      const metrics = await page.evaluate(() => {
        const compare = document.querySelector("#yw-compare");
        const stage = document.querySelector("#yw-compare-stage");
        return {
          stage: stage.getBoundingClientRect().width,
          compare: compare.getBoundingClientRect().width,
          overflow: document.documentElement.scrollWidth - window.innerWidth,
          minimap: getComputedStyle(document.querySelector("#yw-minimap")).display,
        };
      });
      assert(metrics.stage > 100, tag + " 画布不可见");
      assert(Math.abs(metrics.stage - metrics.compare) <= 2, tag + " 画布未满幅");
      assert(metrics.overflow <= 1, tag + " 出现横向溢出");
      if (width <= 720) assert.equal(metrics.minimap, "none");
      await page.screenshot({ path: path.join(instance, `04-满幅-${tag}.png`) });
    }

    // 7. 全屏与退出（先退出框选模式，Esc 的优先级是“先取消选择再退全屏”）
    await page.setViewportSize({ width: 1440, height: 900 });
    if (await page.evaluate(() => !!(window.__cmpViewer && window.__cmpViewer.selectMode))) {
      await page.evaluate(() => window.__cmpViewer.setSelectMode(null));
      await page.evaluate(() => document.querySelectorAll("[data-vselect]")
        .forEach((b) => b.setAttribute("aria-pressed", "false")));
    }
    await page.locator("[data-vfull]").click();
    await page.waitForTimeout(500);
    assert.equal(await page.locator("#yw-compare").evaluate((el) =>
      el.classList.contains("is-fullscreen")), true);
    await page.keyboard.press("Escape");
    assert.equal(await page.locator("#yw-compare").evaluate((el) =>
      el.classList.contains("is-fullscreen")), false);

    console.log("COMPARE_SMOKE_OK");
  } finally {
    if (browser) await browser.close().catch(() => {});
    try { require("node:fs").writeFileSync(path.join(instance, "stop"), "1"); } catch (_) {}
    server.kill();
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});