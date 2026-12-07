// 在临时实例运行真实页面和本地 API。不连接现有工作台或云租户。
const { chromium } = require("../../_tmp/node_modules/playwright-core");
const { spawn } = require("node:child_process");
const { mkdtempSync, mkdirSync } = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const root = path.resolve(__dirname, "../..");
const temp = path.join(root, ".tmp");
mkdirSync(temp, { recursive: true });
const instance = mkdtempSync(path.join(temp, "assist-ui-"));

async function run() {
  const server = spawn(path.join(root, ".venv/Scripts/python.exe"), ["-u", "-c",
    "import socket, sys, threading, uvicorn, faulthandler; faulthandler.dump_traceback_later(30); s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen(); s.setblocking(False); print(s.getsockname()[1]); app=uvicorn.Server(uvicorn.Config('app.main:app', log_level='info', access_log=False)); threading.Thread(target=lambda: (sys.stdin.read(), setattr(app,'should_exit',True)), daemon=True).start(); app.run(sockets=[s])"],
    { cwd: root, windowsHide: true, env: { ...process.env, POLICE_INSTANCE_DIR: instance,
      POLICE_DB_BACKEND: "sqlite", POLICE_DB_PATH: path.join(instance, "police.db"), POLICE_REDIS_URL: "",
      POLICE_AGENT_LLM_ENABLED: "0", POLICE_AGENT_RUNTIME_MODE: "local_multi",
      POLICE_DEMO_MODE: "1", POLICE_WEB_USER: "", POLICE_WEB_PASSWORD: "" } });
  let browser;
  server.stderr.pipe(process.stderr);
  try {
    const port = await new Promise((ok, fail) => {
      server.stdout.once("data", chunk => ok(Number(String(chunk).trim().split(/\s+/)[0])));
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
    let login;
    for (let i = 0; i < 50; i++) {
      try {
        login = await page.request.post(base + "/api/auth/login", { timeout: 1500, data: { username: "reviewer", password: "Reviewer@12345" } });
        break;
      } catch (err) { if (i === 49) throw err; await new Promise(r => setTimeout(r, 250)); }
    }
    assert.equal(login?.status(), 200);
    const deep = base + "/yantai?event_id=YT-E-2026-003";
    await page.goto(deep);
    await page.locator("#yw-assist-run").click();
    await page.getByRole("heading", { name: "先补有效观测" }).waitFor();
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
    await page.reload();
    await page.locator("#yw-assist-run").waitFor();
    assert.equal(await page.locator("[data-assist-history]").getAttribute("data-assist-history"), oldRun);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(base + "/yantai?event_id=HZ-E-2026-001");
    await page.locator("#yw-assist-run").waitFor();
    assert((await card.innerText()).includes("HZ-E-2026-001"));
    assert.equal(await page.locator("#yw-assessment").isDisabled(), true);
    assert(await card.evaluate(e => e.scrollWidth <= e.clientWidth + 1));
    console.log("通过：桌面判读、关联反馈、原建议回看、刷新、移动端跨样区定位。截图目录 " + instance);
  } finally {
    try { if (browser) await browser.close(); } finally { server.stdin.end(); }
  }
}
run().catch(err => { console.error(err); process.exitCode = 1; });
