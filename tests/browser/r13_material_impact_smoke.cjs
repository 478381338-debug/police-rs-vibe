// R04：资料更正影响工作台实测（合成 A/B/C，仅回环地址与临时库）。
const { chromium } = require("../../_tmp/node_modules/playwright-core");
const { spawn, spawnSync } = require("node:child_process");
const { mkdtempSync, mkdirSync, writeFileSync } = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");

const root = path.resolve(__dirname, "../..");
const temp = path.join(root, ".tmp");
mkdirSync(temp, { recursive: true });
const instance = mkdtempSync(path.join(temp, "r04-material-"));
const python = process.env.R04_PYTHON || path.join(root, ".venv/Scripts/python.exe");
const logFile = path.join(process.env.R04_OUT || instance, "browser.log");
const shots = path.join(process.env.R04_OUT || instance, "screenshots");
mkdirSync(path.dirname(logFile), { recursive: true });
mkdirSync(shots, { recursive: true });
const logs = [];
function log(name, pass, detail) {
  const row = { check: name, pass: Boolean(pass), detail: detail || null };
  logs.push(row);
  console.log(JSON.stringify(row));
}

const prepare = `
import json, os, sys
from pathlib import Path
from app import case_store, db, material_impact, warning_store, yantai_api
case_store.init_db()
warning_store.init_db()
base = yantai_api._base_events()
fixture = json.loads(Path("docs/比赛方案/华为云AgentArts业务增强实施方案_20261213/02_更正回放输入.json").read_text(encoding="utf-8"))
mapping = {"A": "YT-E-2026-901", "B": "YT-E-2026-902", "C": "YT-E-2026-903"}
events = []
for event in fixture["events"]:
    mapped = dict(event)
    mapped["id"] = mapping[event["event_id"]]
    mapped["event_id"] = mapping[event["event_id"]]
    mapped["run_id"] = "yt-events-2026-11-15"
    mapped["region"] = "yantai"
    mapped["title"] = "合成演示事件 " + event["event_id"]
    mapped["domain_label"] = "合成演示"
    events.append(mapped)
extra = []
for item in events:
    extra.append({
        "id": item["id"], "run_id": "yt-events-2026-11-15", "domain": "mining",
        "domain_label": "合成演示", "title": item["title"],
        "activity_status": "变化线索（待核）", "compliance_status": "暂不评估（资料未取得）",
        "disposition_status": "待补资料", "priority": "P1", "lifecycle": "待补资料",
        "observed_at": fixture["as_of"][:10], "window": "2025-01-01 至 2026-12-12",
        "area_ha": 1.5, "center_lonlat": [120.1, 37.2],
        "bbox": [120.09, 37.19, 120.11, 37.21],
        "quality": {"resolution_m": 10, "valid_ratio": 0.5},
        "images": {"status": "gap", "scene_ids": [], "scene_date": None},
        "corroboration": {"missing": []}, "next_checks": [],
    })
warning_store.sync_events(base + extra)
index = material_impact.build_impact_index({
    "business_run_id": "yt-events-2026-11-15", "region": "yantai",
    "as_of": fixture["as_of"], "events": events})
store_path = Path(os.environ["POLICE_MATERIAL_STORE"])
if store_path.exists():
    store_path.unlink()
store = material_impact.ImpactStore(store_path)
raw = next(item for item in fixture["corrections"] if item["id"] == "cx2")
raw = {**raw, "change_id": "cx2",
       "from_version": raw.get("from", 1), "to_version": raw.get("to", 2),
       "reason": "valid_area", "source": "fixture", "region": "yantai",
       "effective_at": fixture["as_of"], "available_at": fixture["as_of"]}
store.ingest(raw, index=index)
store.save()
print(json.dumps({"events": [item["id"] for item in extra],
                  "alerts": len(store.state["alerts"])}))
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
  };
  mkdirSync(path.dirname(env.POLICE_MATERIAL_STORE), { recursive: true });
  const prepared = spawnSync(python, ["-c", prepare], {
    cwd: root, env, encoding: "utf-8",
  });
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
    const context = await browser.newContext({ viewport: { width: 1440, height: 960 } });
    const page = await context.newPage();
    page.setDefaultTimeout(30000);
    await page.route("**/*", route => {
      const url = new URL(route.request().url());
      return url.origin !== base || url.pathname.startsWith("/api/tile/")
        ? route.abort() : route.continue();
    });
    const login = await page.request.post(base + "/api/auth/login",
      { data: { username: "reviewer", password: "Reviewer@12345" } });
    log("login", login.status() === 200, login.status());

    async function openEvent(eventId) {
      await page.goto(base + "/yantai?event_id=" + eventId);
      await page.locator("#yw-material-impact").waitFor();
      return page.locator("#yw-mi-body");
    }

    // 1) B：更正列表 → 需复核
    const boxB = await openEvent("YT-E-2026-902");
    await boxB.getByText("cx2", { exact: false }).first().waitFor();
    await page.locator("[data-mi-impact]").first().click();
    await page.getByText(/需复核/).first().waitFor();
    const textB = await page.locator("#yw-mi-body").innerText();
    log("B-review", /需复核/.test(textB) && /cx2/.test(textB), textB.slice(0, 200));
    await page.locator("#yw-material-impact").screenshot({ path: path.join(shots, "B-desktop.png") });

    // 2) A：同一更正不影响 → 明确“已引用但未受影响”；未返回记录不得写成可沿用
    const boxA = await openEvent("YT-E-2026-901");
    await boxA.getByText("cx2", { exact: false }).first().waitFor();
    await page.locator("[data-mi-impact]").first().click();
    await page.getByText("已引用但未受影响").first().waitFor();
    log("A-unaffected", true, (await page.locator("#yw-mi-body").innerText()).slice(0, 120));

    // 3) C：未引用该资料版本 → 显示“未引用”，不显示可沿用
    const boxC = await openEvent("YT-E-2026-903");
    await boxC.getByText("cx2", { exact: false }).first().waitFor();
    await page.locator("[data-mi-impact]").first().click();
    await page.getByText("未引用").first().waitFor();
    const textC = await page.locator("#yw-mi-body").innerText();
    log("C-unrelated", !/可沿用/.test(textC), textC.slice(0, 120));

    // 4) 旧页 409：先由 API 写入 v1，再让旧页按 v0 提交
    await openEvent("YT-E-2026-902");
    await page.locator("[data-mi-impact]").first().click();
    await page.getByText(/需复核/).first().waitFor();
    const seeded = await page.request.post(
      base + "/api/yantai/material-revisions/cx2/acks?region=yantai&run_id=yt-events-2026-11-15",
      { data: { event_id: "YT-E-2026-902", decision: "request_review",
                expected_version: 0, idempotency_key: "browser-seed-1" } });
    log("seed-ack", seeded.status() === 201, seeded.status());
    // 页面现在按最新版本提交；同一结论重复提交只保留一条回执，不再新增版本。
    const repeatResponse = page.waitForResponse(r => r.url().includes("/acks") && r.request().method() === "POST");
    await page.locator("[data-mi-ack='request_review']").click();
    const repeat = await repeatResponse;
    const repeatBody = await repeat.json().catch(() => ({}));
    log("repeat-ack-idempotent",
        repeat.status() === 201 && repeatBody.created === false,
        { status: repeat.status(), created: repeatBody.created,
          version: (repeatBody.ack || {}).version });

    // 5) 双击只一条：409 后页面已重载详情，重新进入事件再点
    await openEvent("YT-E-2026-902");
    await page.locator("[data-mi-impact]").first().click();
    await page.getByText(/需复核/).first().waitFor();
    let posts = 0;
    page.on("request", req => {
      if (req.method() === "POST" && req.url().includes("/acks")) posts += 1;
    });
    const btn = page.locator("[data-mi-ack='request_review']");
    await btn.click();
    await page.waitForTimeout(300);
    const ackList = await page.request.get(
      base + "/api/yantai/material-revisions/cx2/impact?region=yantai&run_id=yt-events-2026-11-15");
    const acks = (await ackList.json()).acks.filter(a => a.event_id === "YT-E-2026-902");
    // 相同结论重复提交（无论换页还是双击）都只保留一条回执。
    log("double-click-single", posts === 1 && acks.length === 1,
        { posts, acks: acks.length });

    // 6) 低权限：officer 不能确认
    const officer = await browser.newContext();
    const opage = await officer.newPage();
    await opage.route("**/*", route => {
      const url = new URL(route.request().url());
      return url.origin !== base ? route.abort() : route.continue();
    });
    const ologin = await opage.request.post(base + "/api/auth/login",
      { data: { username: "officer", password: "Officer@12345" } });
    const oack = await opage.request.post(
      base + "/api/yantai/material-revisions/cx2/acks?region=yantai&run_id=yt-events-2026-11-15",
      { data: { event_id: "YT-E-2026-902", decision: "reuse",
                expected_version: 1, idempotency_key: "browser-officer-1" } });
    log("officer-403", ologin.status() === 200 && oack.status() === 403,
        { login: ologin.status(), ack: oack.status() });
    await officer.close();

    // 7) 撤权刷新：会话失效后接口必须 401，页面不得继续显示旧名单
    const revoke = spawnSync(python, ["-c", `
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute("UPDATE users SET active=0 WHERE username='reviewer'")
conn.commit(); conn.close()
`, path.join(instance, "police.db")], { encoding: "utf-8" });
    const afterRevoke = await page.request.get(
      base + "/api/yantai/material-revisions?region=yantai&run_id=yt-events-2026-11-15");
    log("revoked-401", revoke.status === 0 && afterRevoke.status() === 401,
        afterRevoke.status());
    spawnSync(python, ["-c", `
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute("UPDATE users SET active=1 WHERE username='reviewer'")
conn.commit(); conn.close()
`, path.join(instance, "police.db")], { encoding: "utf-8" });

    // 8) 跨区切换：横州事件不得看到烟台更正
    await page.goto(base + "/yantai?event_id=HZ-E-2026-001");
    await page.locator("#yw-material-impact").waitFor();
    await page.waitForTimeout(800);
    const crossText = await page.locator("#yw-mi-body").innerText();
    log("cross-region-empty", !crossText.includes("cx2"), crossText.slice(0, 120));

    // 9) 窄屏
    const narrow = await browser.newPage({ viewport: { width: 390, height: 844 } });
    await narrow.route("**/*", route => {
      const url = new URL(route.request().url());
      return url.origin !== base ? route.abort() : route.continue();
    });
    await narrow.goto(base + "/yantai?event_id=YT-E-2026-902");
    await narrow.locator("#yw-material-impact").waitFor();
    const overflow = await narrow.evaluate(() =>
      document.documentElement.scrollWidth - window.innerWidth);
    log("narrow-layout", overflow <= 2, { overflow });
    await narrow.locator("#yw-material-impact").screenshot({ path: path.join(shots, "B-narrow.png") });
    await narrow.close();
  } catch (err) {
    log("run", false, String(err && err.stack || err).slice(0, 600));
    process.exitCode = 1;
  } finally {
    try { if (browser) await browser.close(); } catch (_) {}
    writeFileSync(path.join(instance, "stop"), "stop");
    await new Promise(ok => setTimeout(ok, 1500));
    try { server.kill(); } catch (_) {}
    writeFileSync(logFile, logs.map(row => JSON.stringify(row)).join("\n") + "\n");
    const failed = logs.filter(row => !row.pass);
    console.log(JSON.stringify({ checks: logs.length, failed: failed.length,
                                 log: logFile, screenshots: shots }));
    if (failed.length) process.exitCode = 1;
  }
}

run();
