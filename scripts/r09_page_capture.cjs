// R09 页面内抓取：包装 fetch，按原始字节 TextDecoder('utf-8') 解码 SSE，避免控制台二次解码乱码。
// 用法：node scripts/r09_page_capture.cjs --case D01 --query "..."
const { chromium } = require("../_tmp/node_modules/playwright-core");
const { appendFileSync, mkdirSync, writeFileSync } = require("node:fs");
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
const query = arg("--query", "这次哪些建议要重看？");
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
  await page.evaluate(() => {
    window.__sse = [];
    const proto = XMLHttpRequest.prototype;
    const originalOpen = proto.open;
    const originalSend = proto.send;
    proto.open = function patchedOpen(method, url, ...rest) {
      try { this.overrideMimeType("text/plain; charset=utf-8"); } catch (err) { /* ignore */ }
      this.__r09url = String(url || "");
      return originalOpen.call(this, method, url, ...rest);
    };
    proto.send = function patchedSend(...callArgs) {
      this.addEventListener("load", () => {
        try {
          if (/\/conversations\/[0-9a-f-]{36}$/.test(this.__r09url || "") && this.responseText) {
            window.__sse.push({ url: this.__r09url, text: this.responseText });
          }
        } catch (err) { /* ignore */ }
      });
      return originalSend.apply(this, callArgs);
    };
  });
  const input = page.getByPlaceholder(/请输入问题/).first();
  await input.waitFor({ timeout: 30000 });
  await input.fill(query);
  const started = Date.now();
  await page.keyboard.press("Enter");
  let captured = null;
  for (let i = 0; i < 120; i += 1) {
    await page.waitForTimeout(1000);
    const found = await page.evaluate(() => window.__sse && window.__sse.length
      ? window.__sse[window.__sse.length - 1] : null);
    if (found && found.text && found.text.length > 200) { captured = found; break; }
  }
  if (!captured) throw new Error("120 秒内未捕获对话 SSE");
  const events = [];
  for (const line of captured.text.split("\n")) {
    const text = line.trim();
    if (!text.startsWith("data:")) continue;
    try { events.push(JSON.parse(text.slice(5).trim())); } catch (err) { /* ignore */ }
  }
  const tools = new Set();
  const texts = [];
  for (const event of events) {
    if (event.tool_name) tools.add(event.tool_name);
    if (event.tool && event.tool.name) tools.add(event.tool.name);
    if (event.plugin && event.plugin.name) tools.add(event.plugin.name);
    if (typeof event.content === "string") texts.push(event.content);
    if (typeof event.answer === "string") texts.push(event.answer);
  }
  const record = {
    case: caseId,
    environment: "agentarts_studio_preview",
    url: captured.url,
    elapsed_s: ((Date.now() - started) / 1000).toFixed(1),
    events: events.length,
    types: [...new Set(events.map((event) => event.event))],
    tools: [...tools],
    answer: texts.join("").slice(0, 4000),
    at: new Date().toISOString(),
  };
  appendFileSync(path.join(out, "preview_trace.jsonl"),
    JSON.stringify(record) + "\n");
  writeFileSync(path.join(out, `raw_${caseId}.sse`), captured.text, "utf8");
  const cdp = await page.context().newCDPSession(page);
  const shot = await cdp.send("Page.captureScreenshot", { format: "png" });
  writeFileSync(path.join(out, `cloud-${caseId}.png`), Buffer.from(shot.data, "base64"));
  console.log(JSON.stringify({ case: caseId, elapsed: record.elapsed_s,
    events: record.events, tools: record.tools, answer_chars: record.answer.length,
    head: record.answer.slice(0, 120) }, null, 1));
  await browser.close();
})().catch((err) => { console.error("ERR", err.stack || err.message); process.exit(1); });
