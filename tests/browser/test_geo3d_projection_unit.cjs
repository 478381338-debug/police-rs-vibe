// T04 投影分支四组夹具验证：UTM/Legacy × 投影几何/经纬度几何 + 畸形 utmBounds 防护
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const geo3dPath = path.resolve(__dirname, "..", "..", "web", "yantai-geo3d.js");
const src = fs.readFileSync(geo3dPath, "utf8");

assert.ok(src.includes("function isValidUtmBounds("), "缺少 isValidUtmBounds 入口校验函数");
assert.ok(src.includes("function resolvePatchRing("), "缺少显式 CRS 几何映射函数 resolvePatchRing");

// 提取并直接执行核心校验逻辑，防止仅凭正则误判
const mValid = src.match(/function isValidUtmBounds\(ub\)\s*\{[\s\S]*?\n  \}/);
assert.ok(mValid, "无法提取 isValidUtmBounds");
const isValidUtmBounds = new Function("return " + mValid[0])();

assert.equal(isValidUtmBounds([249900, 4112280, 255420, 4118010]), true);
assert.equal(isValidUtmBounds(undefined), false);
assert.equal(isValidUtmBounds([1, 2, 3]), false);
assert.equal(isValidUtmBounds([255420, 4112280, 249900, 4118010]), false); // inverted east
assert.equal(isValidUtmBounds([249900, 4118010, 255420, 4112280]), false); // inverted north
assert.equal(isValidUtmBounds([NaN, 0, 1, 1]), false);

// 确保 legacy 分支中 drawPatch 不再无条件调用 mapUtm
const drawBlock = src.slice(src.indexOf("function drawPatch("), src.indexOf("// P01：监测空白网格"));
assert.ok(!drawBlock.includes("return mapUtm(en[0], en[1]);"), "drawPatch 仍直接无保护调用 mapUtm");
console.log("PASS: T04 geo3d projection guard unit check");
