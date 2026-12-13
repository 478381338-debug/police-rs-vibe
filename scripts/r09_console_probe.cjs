// R09 控制台只读探针：连接已登录的 Edge（CDP 9222），列出页面/标题/关键文本并截图。
// 用法：node scripts/r09_console_probe.cjs --out <目录> [--goto <url>]
const { chromium } = require("../_tmp/node_modules/playwright-core");
const { mkdirSync, writeFileSync } = require("node:fs");
const path = require("node:path");

const args = process.argv.slice(2);
function arg(name, fallback) {
  const index = args.indexOf(name);
  return index >= 0 && args[index + 1] ? args[index + 1] : fallback;
}
const out = path.resolve(arg("--out", path.join(__dirname, "../.tmp/r09-console")));
mkdirSync(out, { recursive: true });

(async () => {
  const browser = await chromium.connectOverCDP("http://127.0.0.1:9222");
  const pages = [];
  for (const context of browser.contexts()) {
    for (const page of context.pages()) pages.push(page);
  }
  const target = pages.find((p) => /console\.huaweicloud\.com|agentarts/i.test(p.url()))
    || pages[0];
  const goto = arg("--goto", "");
  if (goto) {
    await target.goto(goto, { waitUntil: "domcontentloaded", timeout: 60000 });
    await target.waitForTimeout(4000);
  }
  const info = [];
  for (const page of pages) {
    let title = "";
    let text = "";
    try {
      title = await page.title();
      text = await page.evaluate(() => document.body ? document.body.innerText.slice(0, 6000) : "");
    } catch (err) {
      text = "ERR " + err.message;
    }
    info.push({ url: page.url(), title, text });
  }
  const stamp = new Date().toISOString().replace(/[:.]/g, "-");
  await target.screenshot({ path: path.join(out, `console-${stamp}.png`), fullPage: false });
  writeFileSync(path.join(out, `console-${stamp}.json`),
    JSON.stringify({ at: stamp, pages: info }, null, 2));
  console.log(JSON.stringify({ pages: info.map((p) => ({ url: p.url, title: p.title })),
    screenshot: path.join(out, `console-${stamp}.png`) }, null, 2));
  await browser.close();
})().catch((err) => {
  console.error("ERR", err.message);
  process.exit(1);
});
