// ============================================================================
// 烟台 2022–2024 K=2 谐波基线参数包 · GEE Code Editor 导出脚本
// 适用：https://code.earthengine.google.com/  （浏览器已登录即可，无需本地凭据）
//
// 背景：本地 data/yantai_2025_v2/cache 只有 2025 年单年缓存，无法拟合
// 2022–2024 基线；把谐波回归放到 GEE 端，每个 AOI 只下载 2 个 8 波段小
// GeoTIFF（数 MB），NRT 即可从 "same_date_baseline" 切换到 "harmonic_baseline"。
//
// 使用方法：
//   1) 修改 EXPORT_FOLDER（默认 yantai_harmonic_20261204）；
//   2) 点击 Run，在右侧 Tasks 面板逐个 Run；
//   3) 下载 Google Drive 中 9 个 AOI × 2 个索引（含 A_control）的 GeoTIFF，放入
//      E:\警务遥感\data\yantai_harmonic\；
//   4) 本地执行（会补 origin 标签、校验 8 波段/CRS 并生成含 SHA-256 的 manifest）：
//      .venv\Scripts\python.exe scripts\build_yantai_harmonic_baselines.py --verify-existing
//
// 输出（每个 AOI）：
//   harmonic_baseline_<aoi>_bsi.tif    波段：b0,b1,cos1,sin1,cos2,sin2,resid_median,resid_mad
//   harmonic_baseline_<aoi>_ndvi.tif   同上
//
// 口径红线：
//   - S2_SR_HARMONIZED 只乘 0.0001，不得再减 0.1；
//   - Cloud Score+ cs_cdf >= 0.60；陆地 SCL∈{4,5,7}；河道 SCL∈{4,5,6,7}；
//   - 缺失写 NaN（nodata），不补 0；输出是基线参数，不是违法概率。
// ============================================================================

var BASELINE_START = '2022-01-01';
var BASELINE_END   = '2024-12-31';
var ORIGIN         = '2022-01-01';  // t=0 的原点，必须与本地 --origin 一致
var EXPORT_FOLDER  = 'yantai_harmonic_20261204';
var SCALE   = 0.0001;
var CS_CDF  = 0.60;
var SCALE_M = 20;
var CRS     = 'EPSG:32651';
var TWO_PI  = 2.0 * Math.PI;
var TERMS   = ['b0', 'b1', 'cos1', 'sin1', 'cos2', 'sin2'];

// 9 个 AOI：5 个陆地矿区 + 3 条河道 + 1 个农田负对照（A_control）。
// A_control 必须与业务 AOI 同批导出，否则 Stage 2 无法测误报下降。
var AOIS = [
  {id: 'zhaoyuan',  bbox: [120.30, 37.25, 120.52, 37.45], isRiver: false},
  {id: 'laizhou',   bbox: [119.85, 37.10, 120.18, 37.30], isRiver: false},
  {id: 'mining_belt', bbox: [120.15, 37.08, 120.36, 37.21], isRiver: false},
  {id: 'wulonghe_hills', bbox: [120.58, 36.96, 120.76, 37.08], isRiver: false},
  {id: 'longkou',   bbox: [120.35, 37.55, 120.60, 37.75], isRiver: false},
  {id: 'penglai',   bbox: [120.65, 37.70, 120.90, 37.90], isRiver: false},
  {id: 'qixia',     bbox: [120.70, 37.20, 120.95, 37.40], isRiver: false},
  {id: 'jiehe',     bbox: [120.30, 37.35, 120.55, 37.55], isRiver: true},
  {id: 'wulonghe',  bbox: [120.55, 36.85, 120.85, 37.05], isRiver: true},
  {id: 'dagujiahe', bbox: [121.10, 37.30, 121.35, 37.55], isRiver: true},
  {id: 'A_control', bbox: [120.06, 37.40, 120.13, 37.47], isRiver: false}
];

// ------------------------------------------------------------------ 工具
function predictors(image) {
  // 与 mining_watch/harmonic_baseline.design_matrix 完全一致：
  // [1, t, cos(2πt), sin(2πt), cos(4πt), sin(4πt)]
  var t = ee.Number(image.date().difference(ee.Date(ORIGIN), 'day'))
    .divide(365.25);
  var angle = t.multiply(TWO_PI);
  return ee.Image.cat([
    ee.Image.constant(1).toDouble(),
    ee.Image.constant(t).toDouble(),
    ee.Image.constant(angle.cos()).toDouble(),
    ee.Image.constant(angle.sin()).toDouble(),
    ee.Image.constant(angle.multiply(2).cos()).toDouble(),
    ee.Image.constant(angle.multiply(2).sin()).toDouble()
  ]).rename(TERMS);
}

function maskBaseline(image, spec) {
  var sclList = spec.isRiver ? [4, 5, 6, 7] : [4, 5, 7];
  var sclOk = ee.Image(0);
  sclList.forEach(function (value) {
    sclOk = sclOk.or(image.select('SCL').eq(value));
  });
  var clear = image.select('cs_cdf').gte(CS_CDF);
  return image.updateMask(clear.and(sclOk));
}

function addIndices(image) {
  var b = image.select(['B2', 'B3', 'B4', 'B8', 'B11', 'B12'])
    .multiply(SCALE);
  var bsi = b.expression(
    '((B11 + B4) - (B8 + B2)) / ((B11 + B4) + (B8 + B2))',
    {B2: b.select('B2'), B4: b.select('B4'),
     B8: b.select('B8'), B11: b.select('B11')}
  ).rename('BSI');
  var ndvi = b.expression('(B8 - B4) / (B8 + B4)',
    {B4: b.select('B4'), B8: b.select('B8')}).rename('NDVI');
  return image.addBands([bsi, ndvi]);
}

function baselineCollection(spec) {
  var aoi = ee.Geometry.Rectangle(spec.bbox);
  var s2 = ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED')
    .filterBounds(aoi).filterDate(BASELINE_START, BASELINE_END);
  var cs = ee.ImageCollection('GOOGLE/CLOUD_SCORE_PLUS/V1/S2_HARMONIZED')
    .filterBounds(aoi).filterDate(BASELINE_START, BASELINE_END);
  return s2.linkCollection(cs, ['cs_cdf'])
    .map(function (img) { return addIndices(maskBaseline(img, spec)); });
}

function fitPack(collection, band) {
  // 逐像元 6 项线性回归；缺测像元保留 NaN，不补 0。
  var stack = collection.map(function (image) {
    return predictors(image).addBands(image.select(band));
  });
  var regression = stack.reduce(ee.Reducer.linearRegression(6, 1));
  var coef = regression.select('coefficients')
    .arrayProject([0]).arrayFlatten([TERMS]);

  function predict(image) {
    return predictors(image).multiply(coef)
      .reduce(ee.Reducer.sum()).rename(band + '_hat');
  }

  var residuals = collection.map(function (image) {
    return image.select(band).subtract(predict(image)).rename('residual');
  });
  var residMedian = residuals.reduce(ee.Reducer.median())
    .rename('resid_median');
  var residMad = residuals.map(function (image) {
    return image.subtract(residMedian).abs().rename('resid_abs');
  }).reduce(ee.Reducer.median()).rename('resid_mad');

  // 8 波段顺序必须与 harmonic_baseline.read_parameter_pack 一致。
  return coef.addBands(residMedian).addBands(residMad);
}

// ------------------------------------------------------------------ 导出
AOIS.forEach(function (spec) {
  var collection = baselineCollection(spec);
  var region = ee.Geometry.Rectangle(spec.bbox);
  ['BSI', 'NDVI'].forEach(function (band) {
    var index = band.toLowerCase();
    var pack = fitPack(collection, band).toFloat();
    Export.image.toDrive({
      image: pack,
      description: 'harmonic_baseline_' + spec.id + '_' + index,
      fileNamePrefix: 'harmonic_baseline_' + spec.id + '_' + index,
      folder: EXPORT_FOLDER,
      region: region,
      scale: SCALE_M,
      crs: CRS,
      maxPixels: 1e13,
      fileFormat: 'GeoTIFF'
    });
  });
});

print('已排队 ' + AOIS.length * 2 + ' 个导出任务；请在 Tasks 面板逐个 Run。');
print('下载后放入 data/yantai_harmonic/，再运行 --verify-existing 补 origin 标签。');