// 统一 Playwright 解析模块：移除对开发机 ../../_tmp 的硬编码依赖
"use strict";

function loadPlaywright() {
  const candidates = [];
  if (process.env.PLAYWRIGHT_MODULE) candidates.push(process.env.PLAYWRIGHT_MODULE);
  candidates.push("playwright-core", "playwright");
  for (const mod of candidates) {
    try {
      return require(mod);
    } catch (_) {
      // try next
    }
  }
  throw new Error(
    "未找到 playwright-core/playwright。请先在独立测试环境执行 `npm install --no-save playwright-core` " +
    "或设置环境变量 PLAYWRIGHT_MODULE 指向已安装模块，禁止依赖开发机 _tmp。"
  );
}

module.exports = loadPlaywright();
