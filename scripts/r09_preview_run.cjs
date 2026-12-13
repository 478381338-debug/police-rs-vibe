// R09 云端预览真实运行：在已登录控制台的预览调试里发一条消息，抓完整 SSE 与请求号。
// 用法：node scripts/r09_preview_run.cjs --case D01-1 --query "..." --out <目录>
const { chromium } = require("../_tmp/node_modules/playwright-core");
const { mkdirSync, appendFileSync } = require("node:fs");
const path = require("node:path");

const args = process.argv.slice(2);
function arg(name, fallback) {
  const index = args.indexOf(name);
  return index >= 0 && args[index + 1] ? args[index + 1] : fallback;
}
const out = path.resolve(arg("--out", path.join(__dirname, "../outputs/比赛方案/优化验收/review-20261213-205046-4bfdbc/R09")));
mkdirSync(out, { recursive: true });
const caseId = arg("--case", "probe");
const query = arg("--query", "烟台 YT-E-2026-001 现在是什么状态？只用工具事实。");

(async () => {
  const browser = await chromium.connectOverCDP("http://127.0.0.1:9222");
  const page = browser.contexts().flatMap((c) => c.pages())
    .find((p) => p.url().includes("agentarts"));
  if (!page) throw new Error("未找到 AgentArts 页面");
  const agentId = arg("--agent-id", "59cdce29-5071-4103-9dbf-c539540b97d9");
  await page.goto(
    "https://console.huaweicloud.com/agentarts/?region=cn-southwest-2"
    + `#/home/agent-center/app-agent/detail?agentId=${agentId}`,
    { waitUntil: "domcontentloaded", timeout: 60000 });
  let captured = null;
  page.on("response", async (res) => {
    const url = res.url();
    if (res.request().method() === "POST" && /\/conversations\/[0-9a-f-]{36}$/.test(url)) {
      try {
        captured = { url, status: res.status(), headers: res.headers(), body: await res.text() };
      } catch (err) { captured = { url, status: res.status(), error: err.message }; }
    }
  });
  const input = page.getByPlaceholder(/请输入问题/).first();
  await input.waitFor({ timeout: 30000 });
  const started = Date.now();
  await input.fill(query);
  await input.press("Enter");
  for (let i = 0; i < 90 && !captured; i += 1) await page.waitForTimeout(1000);
  const elapsed = ((Date.now() - started) / 1000).toFixed(1);
  if (!captured) throw new Error("90 秒内未收到对话响应");

  const events = [];
  for (const line of (captured.body || "").split("\n")) {
    const text = line.trim();
    if (!text.startsWith("data:")) continue;
    try { events.push(JSON.parse(text.slice(5).trim())); } catch (err) { /* 跳过非 JSON 片段 */ }
  }
  const toolNames = new Set();
  const texts = [];
  const reasons = [];
  for (const ev of events) {
    for (const key of ["tool_name", "tool", "name"]) {
      if (ev[key] && typeof ev[key] === "string" && /^[a-z_]+$/.test(ev[key])) toolNames.add(ev[key]);
    }
    if (ev.tool && typeof ev.tool === "object" && ev.tool.name) toolNames.add(ev.tool.name);
    if (typeof ev.content === "string") texts.push(ev.content);
    if (typeof ev.answer === "string") texts.push(ev.answer);
    if (typeof ev.reasoning_content === "string") reasons.push(ev.reasoning_content);
  }
  const record = {
    case: caseId,
    query,
    environment: "agentarts_studio_preview",
    request_url: captured.url,
    conversation_id: (captured.url.match(/conversations\/([^/?]+)/) || [])[1] || null,
    status: captured.status,
    x_request_id: captured.headers && (captured.headers["x-request-id"] || null),
    elapsed_s: elapsed,
    event_count: events.length,
    event_types: [...new Set(events.map((e) => e.event).filter(Boolean))],
    tool_names: [...toolNames],
    answer: texts.join("").slice(0, 4000),
    reasoning_chars: reasons.join("").length,
    sse_bytes: (captured.body || "").length,
    captured_at: new Date().toISOString(),
  };
  appendFileSync(path.join(out, "preview_trace.jsonl"),
    JSON.stringify(record) + "\n");
  const stamp = new Date().toISOString().replace(/[:.]/g, "-");
  const cdp = await page.context().newCDPSession(page);
  const shot = await cdp.send("Page.captureScreenshot", { format: "png" });
  require("node:fs").writeFileSync(path.join(out, `preview-${caseId}-${stamp}.png`),
    Buffer.from(shot.data, "base64"));
  console.log(JSON.stringify({
    case: caseId, status: record.status, elapsed_s: record.elapsed_s,
    conversation_id: record.conversation_id, tools: record.tool_names,
    event_types: record.event_types, answer_chars: record.answer.length,
  }, null, 2));
  await browser.close();
})().catch((err) => { console.error("ERR", err.message); process.exit(1); });
