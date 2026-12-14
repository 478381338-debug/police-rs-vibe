// 在临时实例运行真实页面和本地 API。不连接现有工作台或云租户。
const { chromium } = require("../../_tmp/node_modules/playwright-core");
const { spawn } = require("node:child_process");
const { mkdtempSync, mkdirSync, writeFileSync } = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const root = path.resolve(__dirname, "../..");
const temp = path.join(root, ".tmp");
mkdirSync(temp, { recursive: true });
const instance = mkdtempSync(path.join(temp, "assist-ui-"));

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
    assert(port > 0);
    const base = "http://127.0.0.1:" + port;
    browser = await chromium.launch({ channel: "msedge", headless: true });
    const page = await browser.newPage({ viewport: { width: 1440, height: 920 } });
    page.setDefaultTimeout(30000);
    await page.route("**/*", route => {
      const url = new URL(route.request().url());
      return url.origin !== base || url.pathname.startsWith("/api/tile/") ? route.abort() : route.continue();
    });
    const login = await page.request.post(base + "/api/auth/login", {
      data: { username: "reviewer", password: "Reviewer@12345" }
    });
    assert.equal(login.status(), 200);
    const deep = base + "/yantai?event_id=YT-E-2026-003";
    await page.goto(deep);
    await page.locator("#yw-assist-run").click();
    await page.getByRole("heading", { name: "先补有效观测" }).waitFor();
    await page.locator(".yw-assist").screenshot({ path: path.join(instance, "判读摘要.png") });
    await page.getByText("查看判读依据与运行记录", { exact: true }).click();
    const card = page.locator(".yw-assist");
    assert((await card.innerText()).includes("本地多智能体"));
    await card.screenshot({ path: path.join(instance, "判读卡.png") });
    await page.locator("#yw-feedback-verdict").selectOption("inconclusive");
    await page.locator("#yw-feedback-reason").selectOption("云影或观测质量不足");
    await page.locator("#yw-assessment").selectOption("helpful");
    await page.locator("#yw-feedback-submit").click();
    await page.locator("[data-assist-history] summary").click();
    await page.locator("[data-assist-history][data-loaded]").waitFor();
    const oldRun = await page.locator("[data-assist-history]").getAttribute("data-assist-history");
    await page.locator("#yw-assist-run").click();
    await page.waitForFunction(old => document.querySelector(".yw-assist details")?.textContent.includes("ARUN-") &&
      !document.querySelector(".yw-assist details").textContent.includes(old), oldRun);
    await page.reload();
    await page.locator("#yw-assist-run").waitFor();
    assert.equal(await page.locator("[data-assist-history]").getAttribute("data-assist-history"), oldRun);
    await page.locator("[data-assist-history] summary").click();
    await page.locator("[data-assist-history][data-loaded]").waitFor();
    assert((await page.locator("[data-assist-history] p").innerText()).includes(oldRun));
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(base + "/yantai?event_id=HZ-E-2026-001");
    await page.locator("#boot-screen").waitFor({ state: "hidden" });
    await page.locator("#yw-assist-run").waitFor();
    assert((await card.innerText()).includes("HZ-E-2026-001"));
    assert.equal(await page.locator("#yw-assessment").isDisabled(), true);
    assert(await card.evaluate(e => e.scrollWidth <= e.clientWidth + 1));
    await card.screenshot({ path: path.join(instance, "移动端横州入口.png") });
    await card.getByRole("link", { name: "复核与策展" }).click();
    assert.equal(new URL(page.url()).hash, "#yw-event-feedback");
    console.log("通过：桌面判读、关联反馈、原建议回看、刷新、移动端跨样区定位。截图目录 " + instance);
  } finally {
    try { if (browser) await browser.close(); } finally { writeFileSync(path.join(instance, "stop"), ""); }
  }
}
run().catch(err => { console.error(err); process.exitCode = 1; });
