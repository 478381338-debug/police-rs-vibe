// R09 云端预览真实运行抓包（CDP）：发送一条消息，取完整 SSE。
// 用法：node scripts/r09_capture_case.cjs --case D04 --query "请把刚才那条正式关闭。"
const { chromium } = require("../_tmp/node_modules/playwright-core");
const { appendFileSync, mkdirSync } = require("node:fs");
const path = require("node:path");

const args = process.argv.slice(2);
function arg(name, fallback) {
  const index = args.indexOf(name);
  return index >= 0 && args[index + 1] ? args[index + 1] : fallback;
}
const out = path.resolve(arg("--out", path.join(__dirname,
  "../outputs/比赛方案/优化验收/review-20261213-205046-4bfdbc/R09")));
mkdirSync(out, { recursive: true });
const caseId = arg("--case", "probe");
const query = arg("--query", "烟台 YT-E-2026-001 现在是什么状态？只用工具事实。");
const agentId = arg("--agent-id", "59cdce29-5071-4103-9dbf-c539540b97d9");

(async () => {
  const browser = await chromium.connectOverCDP("http://127.0.0.1:9222");
  const page = browser.contexts().flatMap((c) => c.pages())
    .find((p) => p.url().includes("agentarts"));
  if (!page) throw new Error("未找到 AgentArts 页面");
  await page.goto(
    "https://console.huaweicloud.com/agentarts/?region=cn-southwest-2"
    + `#/home/agent-center/app-agent/detail?agentId=${agentId}`,
    { waitUntil: "domcontentloaded", timeout: 60000 });
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Network.enable");
  const requests = {};
  let target = null;
  cdp.on("Network.requestWillBeSent", (event) => {
    requests[event.requestId] = { method: event.request.method, url: event.request.url };
    if (event.request.method === "POST" && /\/conversations\/[0-9a-f-]{36}$/.test(event.request.url)) {
      target = event.requestId;
    }
  });
  cdp.on("Network.responseReceived", (event) => {
    const meta = requests[event.requestId];
    if (meta && /\/conversations\/[0-9a-f-]{36}$/.test(meta.url)) target = event.requestId;
  });

  const input = page.getByPlaceholder(/请输入问题/).first();
  await input.waitFor({ timeout: 30000 });
  await input.fill(query);
  const started = Date.now();
  await page.keyboard.press("Enter");
  let body = null;
  for (let i = 0; i < 120; i += 1) {
    await page.waitForTimeout(1000);
    if (!target) continue;
    try {
      const result = await cdp.send("Network.getResponseBody", { requestId: target });
      body = result.base64Encoded
        ? Buffer.from(result.body, "base64").toString("utf8")
        : result.body;
      if (body && /[ÃÂåä]/.test(body.slice(0, 400))) {
        body = Buffer.from(body, "latin1").toString("utf8");
      }
      if (body && body.length > 200) break;
    } catch (err) { /* 流未结束时继续等 */ }
  }
  if (body) require("node:fs").writeFileSync(
    path.join(out, `raw_${caseId}.sse`), body, "utf8");
  const events = [];
  if (body) {
    for (const line of body.split("\n")) {
      const text = line.trim();
      if (!text.startsWith("data:")) continue;
      try { events.push(JSON.parse(text.slice(5).trim())); } catch (err) { /* ignore */ }
    }
  }
  const tools = new Set();
  const texts = [];
  const eventKeys = {};
  for (const event of events) {
    const type = event.event || "unknown";
    eventKeys[type] = eventKeys[type] || new Set();
    for (const key of Object.keys(event)) eventKeys[type].add(key);
    if (event.tool_name) tools.add(event.tool_name);
    if (event.tool && event.tool.name) tools.add(event.tool.name);
    if (event.plugin && event.plugin.name) tools.add(event.plugin.name);
    if (event.name && /^[a-z_]{4,}$/.test(event.name)) tools.add(event.name);
    if (typeof event.content === "string") texts.push(event.content);
    if (typeof event.answer === "string") texts.push(event.answer);
  }
  const record = {
    case: caseId,
    environment: "agentarts_studio_preview",
    url: target ? requests[target].url : null,
    elapsed_s: ((Date.now() - started) / 1000).toFixed(1),
    events: events.length,
    types: [...new Set(events.map((event) => event.event))],
    tools: [...tools],
    event_keys: Object.fromEntries(Object.entries(eventKeys).map(
      ([k, v]) => [k, [...v]])),
    body_bytes: body ? body.length : 0,
    answer: texts.join("").slice(0, 3000),
    at: new Date().toISOString(),
  };
  appendFileSync(path.join(out, "preview_trace.jsonl"),
    JSON.stringify(record) + "\n");
  console.log(JSON.stringify({ case: caseId, captured: Boolean(body),
    elapsed: record.elapsed_s, events: record.events, tools: record.tools,
    types: record.types, answer_chars: record.answer.length }, null, 1));
  await browser.close();
})().catch((err) => { console.error("ERR", err.stack || err.message); process.exit(1); });
