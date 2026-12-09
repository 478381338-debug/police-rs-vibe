// ============================================================================
// 烟台非法采矿多源图层 · GEE Code Editor 一键导出包
// 适用：https://code.earthengine.google.com/  （浏览器已登录即可，无需本地凭据）
//
// 使用方法：
//   1) 只改下面 2 个参数：WINDOW_DAYS（60 或 90）/ TARGET_END；EXPORT_TAG 自动生成；
//   2) 点击 Run；
//   3) 在右侧 Tasks 面板逐个点击 Run，全部导出到 Google Drive 的 EXPORT_TAG 文件夹；
//   4) 下载整个文件夹并压缩，在 /yantai「数据更新与图层管理」上传；
//      或解压到 data/yantai_gee/inbox/<批次>/ 后运行
//      python scripts/yantai_layer_update.py --refresh --source gee
//
// 输出：
//   candidates_land.geojson        L1 主初筛 + L2/L3/L4/L5/L6 属性（一处采样，多处复用）
//   candidates_river.geojson       L1 河道候选
//   river_observations.geojson     L1 逐景观测矩阵（valid/degraded/gap）
//   viirs_f09.geojson              L6 夜光同比（cf_cvg>=3）
//   manifest_gee.geojson           数据日期、口径与局限声明
//
// 口径红线：
//   - COPERNICUS/S2_SR_HARMONIZED 只乘 0.0001，不得再减 0.1；
//   - Cloud Score+ cs_cdf >= 0.60；陆地 SCL∈{4,5} 且 MNDWI<=0；
//     v4 叠加 JRC occurrence>=20 + 2022–2024 基线水体频率>=0.30 掩膜；
//   - 河道通道保留 SCL=6 水体像元；
//   - InSAR 不在本脚本生成（需 CDSE SLC 同轨对，见 L4 说明）；
//   - 缺失写 null，不补 0；输出是变化线索，不是违法概率。
// ============================================================================

// 滚动短窗（《方案二》D1.1）：目标期不再是写死的 2025-01-01~2026-12-31，
// 而是 TARGET_END 往前 WINDOW_DAYS 天。60 天窗口抓单次扰动，90 天窗口
// 容纳至少 2~3 次 Sentinel-2 过境，保证 persistence 判定有足够景数。
// 该值必须与 config_land_thresholds.json 的 window_days 一致。
var WINDOW_DAYS = 90;
var TARGET_END   = new Date().toISOString().slice(0, 10); // 纯客户端当日日期，避免未来日期污染且无 getInfo() 开销

function shiftDate(iso, days) {
  var d = new Date(iso + 'T00:00:00Z');
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

var TARGET_START = shiftDate(TARGET_END, -WINDOW_DAYS);
var EXPORT_TAG   = TARGET_END.replace(/-/g, '');

// ------------------------------------------------------------------ 常量
var SCALE = 0.0001;
// TH 中的陆地阈值必须与仓库根目录 config_land_thresholds.json 逐项一致；
// tests/test_land_threshold_consistency.py 会解析本段并强制比对。
// 面积门限由 minPixels * 20 m * 20 m 推出（12 * 400 = 4800 m²），不得另填。
var TH = {
  csCdf: 0.60,
  landScl: [4, 5],
  riverScl: [4, 5, 6, 7],
  waterOccurrenceMax: 20,
  baselineWaterFracMax: 0.30,
  minValidLandScenes: 3,
  deltaBsiResidual: 0.15,
  deltaNdvi: -0.10,
  bsiAbs: 0.30,
  landMndwiMax: 0.0,
  zBsi: null,
  minPixels: 12,
  minAreaM2: 4800,
  persistenceScenes: 3,
  persistenceSpanDays: 15,
  dwCropsP50: 0.45,
  dwCropsMax: 0.70,
  histBsiMin: 0.25,
  viirsCfCvg: 3
};
var TWO_PI = 2.0 * Math.PI;
var DATASETS = {
  s2: 'COPERNICUS/S2_SR_HARMONIZED',
  csPlus: 'GOOGLE/CLOUD_SCORE_PLUS/V1/S2_HARMONIZED',
  dw: 'GOOGLE/DYNAMICWORLD/V1',
  alphaearth: 'GOOGLE/SATELLITE_EMBEDDING/V1/ANNUAL',
  s1: 'COPERNICUS/S1_GRD',
  dem: 'COPERNICUS/DEM/GLO30',
  landsat: 'LANDSAT/LT05+LE07+LC08+LC09 C02 L2',
  viirs: 'NOAA/VIIRS/DNB/MONTHLY_V1/VCMSLCFG',
  jrcWater: 'JRC/GSW1_4/GlobalSurfaceWater'
};

var LAND_AOIS = [
  {id: 'zhaoyuan', name: '招远金矿带', bbox: [120.30, 37.25, 120.52, 37.45]},
  {id: 'laizhou',  name: '莱州金矿带', bbox: [119.85, 37.10, 120.18, 37.30]},
  {id: 'mining_belt', name: '莱州东南—P07 采石群', bbox: [120.15, 37.08, 120.36, 37.21]},
  {id: 'wulonghe_hills', name: '五龙河丘陵采石区', bbox: [120.58, 36.96, 120.76, 37.08]},
  {id: 'longkou',  name: '龙口沉陷区', bbox: [120.35, 37.55, 120.60, 37.75]},
  {id: 'penglai',  name: '蓬莱采石区', bbox: [120.65, 37.70, 120.90, 37.90]},
  {id: 'qixia',    name: '栖霞矿区',   bbox: [120.70, 37.20, 120.95, 37.40]},
  {id: 'p07_pilot', name: 'P07 试点对照区', bbox: [120.185, 37.125, 120.245, 37.175]}
];
// 河道 bbox 为近似范围；正式作业请替换为管理范围矢量。
var RIVER_AOIS = [
  {id: 'jiehe',    name: '界河',     bbox: [120.30, 37.35, 120.55, 37.55]},
  {id: 'wulonghe', name: '五龙河',   bbox: [120.55, 36.85, 120.85, 37.05]},
  {id: 'dagujiahe', name: '大沽夹河', bbox: [121.10, 37.30, 121.35, 37.55]}
];

var ORIGIN = TARGET_START;  // 谐波拟合原点
var BASELINE_START = '2022-01-01';
var BASELINE_END = '2024-12-31';
// AlphaEarth 年度嵌入当前覆盖 2017–2024；目标年超出时用最近可得年份。
var AE_TARGET_YEAR = 2024;
var AE_BASE_YEAR = 2021;

// ------------------------------------------------------------------ 工具
function rect(spec) {
  return ee.Geometry.Rectangle(spec.bbox);
}

function maskByCloudAndScl(image, sclList, mndwiMax) {
  var scl = image.select('SCL');
  var sclOk = ee.Image(0);
  sclList.forEach(function (value) {
    sclOk = sclOk.or(scl.eq(value));
  });
  var clear = image.select('cs_cdf').gte(TH.csCdf);
  var mask = clear.and(sclOk);
  if (mndwiMax !== null) {
    var mndwi = image.expression(
      '(B3 - B11) / (B3 + B11)',
      {B3: image.select('B3').multiply(SCALE), B11: image.select('B11').multiply(SCALE)}
    ).rename('MNDWI');
    mask = mask.and(mndwi.lte(mndwiMax));
  }
  return image.updateMask(mask);
}

function addIndices(image) {
  var b = image.select(['B2', 'B3', 'B4', 'B8', 'B11', 'B12']).multiply(SCALE);
  var bsi = b.expression(
    '((B11 + B4) - (B8 + B2)) / ((B11 + B4) + (B8 + B2))',
    {B2: b.select('B2'), B4: b.select('B4'), B8: b.select('B8'), B11: b.select('B11')}
  ).rename('BSI');
  var ndvi = b.expression('(B8 - B4) / (B8 + B4)',
    {B4: b.select('B4'), B8: b.select('B8')}).rename('NDVI');
  var ndbi = b.expression('(B11 - B8) / (B11 + B8)',
    {B8: b.select('B8'), B11: b.select('B11')}).rename('NDBI');
  var mndwi = b.expression('(B3 - B11) / (B3 + B11)',
    {B3: b.select('B3'), B11: b.select('B11')}).rename('MNDWI');
  var ndti = b.expression('(B4 - B3) / (B4 + B3)',
    {B3: b.select('B3'), B4: b.select('B4')}).rename('NDTI');
  var iron = b.select('B4').divide(b.select('B2')).rename('IRON');
  var hydroxyl = b.select('B11').divide(b.select('B12')).rename('HYDROXYL');
  return image.addBands([bsi, ndvi, ndbi, mndwi, ndti, iron, hydroxyl]);
}

function harmonicPredictors(image, origin) {
  var t = ee.Number(image.date().difference(ee.Date(origin), 'day')).divide(365.25);
  var angle = t.multiply(TWO_PI);
  return image.addBands(ee.Image.cat([
    ee.Image.constant(1).toDouble(),
    ee.Image.constant(angle.cos()).toDouble(),
    ee.Image.constant(angle.sin()).toDouble(),
    ee.Image.constant(angle.multiply(2).cos()).toDouble(),
    ee.Image.constant(angle.multiply(2).sin()).toDouble()
  ]).rename(['x0', 'x1', 'x2', 'x3', 'x4']));
}

function fitHarmonic(baseline, band) {
  var stack = baseline.map(function (img) {
    return harmonicPredictors(img, ORIGIN).select(['x0', 'x1', 'x2', 'x3', 'x4', band]);
  });
  var regression = stack.reduce(ee.Reducer.linearRegression(5, 1));
  return regression.select('coefficients').arrayProject([0])
    .arrayFlatten([['a0', 'a1', 'a2', 'a3', 'a4']]);
}

function predict(image, coef, band) {
  var t = ee.Number(image.date().difference(ee.Date(ORIGIN), 'day')).divide(365.25);
  var angle = t.multiply(TWO_PI);
  var terms = ee.Image.cat([
    coef.select('a0'),
    coef.select('a1').multiply(angle.cos()),
    coef.select('a2').multiply(angle.sin()),
    coef.select('a3').multiply(angle.multiply(2).cos()),
    coef.select('a4').multiply(angle.multiply(2).sin())
  ]);
  return terms.reduce(ee.Reducer.sum()).rename(band + '_hat');
}

function s2Collection(aoi, start, end) {
  var s2 = ee.ImageCollection(DATASETS.s2).filterBounds(aoi).filterDate(start, end);
  // Cloud Score+ 必须同样按时间过滤，否则 linkCollection 会把全部历史 CS 影像
  // 都参与匹配，直接触发 User memory limit exceeded。
  var cs = ee.ImageCollection(DATASETS.csPlus).filterBounds(aoi)
    .filterDate(start, end);
  return s2.linkCollection(cs, ['cs_cdf']);
}

// ------------------------------------------------- 陆地水体掩膜（v4）
// 与 scripts/gee/water_masks.py 同口径：JRC occurrence>=20 外扩 1 px，
// 加上 2022–2024 无云像元中 SCL=6 或 MNDWI>0 占比>=30%（掩膜水体前计算）。
function baselineWaterFrac(aoi) {
  var clearBase = s2Collection(aoi, BASELINE_START, BASELINE_END).map(function (img) {
    var clear = img.select('cs_cdf').gte(TH.csCdf);
    var mndwi = img.expression('(B3 - B11) / (B3 + B11)', {
      B3: img.select('B3').multiply(SCALE), B11: img.select('B11').multiply(SCALE)
    });
    var isWater = img.select('SCL').eq(6).or(mndwi.gt(TH.landMndwiMax));
    return isWater.toFloat().updateMask(clear).rename('is_water');
  });
  return clearBase.mean().unmask(0).rename('base_water_frac');
}

function landWaterMask(aoi) {
  var jrcOccurrence = ee.Image(DATASETS.jrcWater).select('occurrence').unmask(0);
  var histWater = jrcOccurrence.gte(TH.waterOccurrenceMax).focal_max(1);
  var baseWater = baselineWaterFrac(aoi);
  return {
    baseWater: baseWater,
    keep: histWater.not().and(baseWater.lt(TH.baselineWaterFracMax))
  };
}

// ------------------------------------------------------------- 变化候选
function scan(aoi, start, end, isRiver) {
  var sclList = isRiver ? TH.riverScl : TH.landScl;
  var mndwiMax = isRiver ? null : TH.landMndwiMax;
  var water = isRiver ? null : landWaterMask(aoi);
  var indexed = s2Collection(aoi, BASELINE_START, end).map(function (img) {
    var masked = addIndices(maskByCloudAndScl(img, sclList, mndwiMax));
    return water ? masked.updateMask(water.keep) : masked;
  });
  var startMonth = ee.Date(start).get('month').getInfo();
  var endMonth = ee.Date(end).get('month').getInfo();
  var baseline = indexed.filterDate(BASELINE_START, BASELINE_END);
  if (startMonth <= endMonth) {
    baseline = baseline.filter(ee.Filter.calendarRange(startMonth, endMonth, 'month'));
  }
  var target = indexed.filterDate(start, end);
  // GEE 首筛只做“多年同期基线中值差分 + 跨景持续性”，避免 5 年谐波
  // 回归在 batch 端触发内存上限；谐波/分层 Z/CUSUM 由本地
  // mining_watch.harmonic_baseline 在 NRT 中完成。
  var baseMedian = baseline.select(['BSI', 'NDVI']).median();
  var baseBsi = baseMedian.select('BSI');
  var baseNdvi = baseMedian.select('NDVI');

  function condition(img) {
    var r = img.select('BSI').subtract(baseBsi).toFloat().rename('r_bsi');
    var dNdvi = img.select('NDVI').subtract(baseNdvi).toFloat().rename('d_ndvi');
    var ok = r.gt(TH.deltaBsiResidual)
      .and(dNdvi.lt(TH.deltaNdvi))
      .and(img.select('BSI').gt(TH.bsiAbs));
    return img.addBands([r, dNdvi]).addBands(ok.rename('cond').toInt());
  }
  var targetCond = target.map(condition);
  var condCount = targetCond.select('cond').sum();
  var validCount = target.map(function (img) {
    return img.select('BSI').mask().toInt();
  }).sum().rename('valid_dates_count');
  var stamps = targetCond.map(function (img) {
    return img.select('cond').selfMask().multiply(
      ee.Number(img.date().difference(ee.Date(start), 'day'))
    ).toInt32().rename('stamp');
  });
  var span = stamps.reduce(ee.Reducer.max())
    .subtract(stamps.reduce(ee.Reducer.min())).rename('span_days');

  var targetStats = target.select(['BSI', 'NDVI', 'MNDWI', 'NDTI', 'IRON'])
    .median()
    .rename(['BSI', 'NDVI', 'MNDWI', 'NDTI', 'IRON']);
  var targetResidual = targetCond.select('r_bsi').median().rename('r_bsi');
  var targetDNdvi = targetCond.select('d_ndvi').median().rename('d_ndvi');
  var baseWaterBand = water ? water.baseWater
    : ee.Image.constant(0).rename('base_water_frac');
  var stats = ee.Image.cat([
    targetStats,
    targetResidual,
    targetDNdvi,
    baseNdvi.rename('baseline_ndvi'),
    condCount.rename('alarm_scenes'),
    validCount,
    span,
    baseWaterBand
  ]);
  var persistence = condCount.gte(TH.persistenceScenes)
    .and(span.gte(TH.persistenceSpanDays))
    .and(validCount.gte(TH.minValidLandScenes));
  // 5×5 开运算剔除碎斑，降低 reduceToVectors 多边形数量。
  var closed = persistence.selfMask().focal_min(2).focal_max(2)
    .focal_max(2).focal_min(2);
  return {stats: stats, mask: closed};
}

// 河道专用初筛：不再复用陆地 delta_bsi + ndvi_drop 检测器。
// 候选只来自“水体退去露滩 + 裸沙”或“NDTI 浑浊增量”，几何交给本地
// river_balance/river_models 做双源水体平衡与三目标判定。
function riverScan(aoi, start, end) {
  var indexed = s2Collection(aoi, BASELINE_START, end).map(function (img) {
    return addIndices(maskByCloudAndScl(img, TH.riverScl, null));
  });
  var baseline = indexed.filterDate(BASELINE_START, BASELINE_END);
  var target = indexed.filterDate(start, end);
  // 一次 median 合成，避免逐波段重复 reduce 造成 batch 内存超限。
  var base = baseline.median();
  var now = target.median();
  var baseMndwi = base.select('MNDWI');
  var baseNdti = base.select('NDTI');
  var nowMndwi = now.select('MNDWI');
  var nowNdti = now.select('NDTI');
  var nowBsi = now.select('BSI');
  var nowNdvi = now.select('NDVI');

  var waterLoss = baseMndwi.gt(0).and(nowMndwi.lte(0));
  var exposedSand = nowBsi.gt(0.15).and(nowNdvi.lt(0.25));
  var turbid = nowNdti.subtract(baseNdti).gt(0.06);
  var cand = waterLoss.and(exposedSand).or(turbid);
  // 去孤立单像元噪声（开运算），保留河道尺度斑块。
  var closed = cand.selfMask().focal_min(1).focal_max(1)
    .focal_max(1).focal_min(1);

  var stats = ee.Image.cat([
    baseMndwi.rename('MNDWI_base'),
    nowMndwi.rename('MNDWI'),
    baseNdti.rename('NDTI_base'),
    nowNdti.rename('NDTI'),
    nowNdti.subtract(baseNdti).rename('delta_ndti'),
    nowBsi.rename('BSI'),
    nowNdvi.rename('NDVI'),
    waterLoss.rename('water_loss')
  ]);
  return {stats: stats, mask: closed};
}

function candidatesFor(aoiSpec, isRiver) {
  var aoi = rect(aoiSpec);
  var result = isRiver ? riverScan(aoi, TARGET_START, TARGET_END)
                       : scan(aoi, TARGET_START, TARGET_END, false);
  var vectors = result.mask.reduceToVectors({
    geometry: aoi,
    scale: 30,
    crs: 'EPSG:32651',
    geometryType: 'polygon',
    labelProperty: 'zone',
    eightConnected: false,
    maxPixels: 1e13
  });
  var prefix = isRiver ? 'GEE-R-' : 'GEE-L-';
  var candidates = vectors.map(function (feature) {
    var area = feature.geometry().transform('EPSG:32651', 1).area(1);
    return feature.set({
      id: ee.String(prefix).cat(aoiSpec.id).cat('-')
        .cat(ee.Number(feature.get('zone')).format('%05d')),
      aoi: aoiSpec.id,
      aoi_name: aoiSpec.name,
      channel: isRiver ? 'river' : 'land',
      layer: isRiver ? 'river_candidate' : 'mine_candidate',
      area_m2_utm32651: area,
      area_ha: ee.Number(area).divide(10000),
      observed_at: ee.Date(TARGET_END).format('YYYY-MM-dd'),
      platform: 'gee',
      source: 'GEE S2_SR_HARMONIZED + Cloud Score+',
      crs_display: 'EPSG:4326',
      crs_analysis: 'EPSG:32651'
    });
  }).filter(ee.Filter.gte('area_m2_utm32651', TH.minAreaM2));
  candidates = candidates.map(function (feature) {
    // 连续光学量用对象内中位数，避免 first() 落在田埂/边缘/斑点噪声上。
    var stats = result.stats.reduceRegion(
      ee.Reducer.median(), feature.geometry(), 20, 'EPSG:32651', null, false);
    var p90 = result.stats.select(['BSI', 'NDVI']).reduceRegion(
      ee.Reducer.percentile([90]), feature.geometry(), 20, 'EPSG:32651', null, false);
    return feature.set(stats).set(p90)
      .set({iron_ratio: stats.get('IRON')});
  });
  return candidates;
}

// ------------------------------------------------------- 动态地类 / 语义
function dynamicWorld(aoi, end) {
  var endDate = ee.Date(end);
  var current = ee.ImageCollection(DATASETS.dw).filterBounds(aoi)
    .filterDate(endDate.advance(-12, 'month'), endDate);
  var previous = ee.ImageCollection(DATASETS.dw).filterBounds(aoi)
    .filterDate(endDate.advance(-24, 'month'), endDate.advance(-12, 'month'));
  function stat(collection, band, reducer) {
    return collection.select(band).reduce(reducer).rename(band);
  }
  var cropsNow = stat(current, 'crops', ee.Reducer.percentile([50])).rename('dw_crops_p50');
  var cropsMax = stat(current, 'crops', ee.Reducer.max()).rename('dw_crops_max');
  var bareNow = stat(current, 'bare', ee.Reducer.percentile([50])).rename('dw_bare_p50');
  var treesNow = stat(current, 'trees', ee.Reducer.percentile([50])).rename('dw_trees_p50');
  var builtNow = stat(current, 'built', ee.Reducer.percentile([50])).rename('dw_built_p50');
  var cropsPrev = stat(previous, 'crops', ee.Reducer.percentile([50])).rename('crops_prev');
  var recovery = cropsNow.subtract(cropsPrev).clamp(0, 1).rename('dw_recovery');
  // 水体/消落带证据（N06）：目标期均值抓主体水面，max 抓季节性退水/消落带，
  // 基线期 water 均值区分历史水库与 2021 年后新挖坑塘，洪水植被抓库尾湿地。
  var waterNow = stat(current, 'water', ee.Reducer.percentile([50])).rename('dw_water_p50');
  var waterMax = stat(current, 'water', ee.Reducer.max()).rename('dw_water_max');
  var waterPrev = stat(previous, 'water', ee.Reducer.percentile([50])).rename('dw_base_water_p50');
  var floodedNow = stat(current, 'flooded_vegetation', ee.Reducer.percentile([50]))
    .rename('dw_flooded_veg_p50');

  // 目标期季节耕作震荡度（IQR）与裸地单调转化度（前后 12 个月差值）。
  var cropsP75 = stat(current, 'crops', ee.Reducer.percentile([75]));
  var cropsP25 = stat(current, 'crops', ee.Reducer.percentile([25]));
  var cropsIqr = cropsP75.subtract(cropsP25).rename('dw_crops_iqr');
  var barePrev = stat(previous, 'bare', ee.Reducer.percentile([50])).rename('bare_prev');
  var bareShift = bareNow.subtract(barePrev).rename('dw_bare_shift');
  var validScenes = current.select('crops').count().rename('dw_valid_scenes');

  // 生长季（6–8 月）植被概率回升：目标年 vs 上一年。
  var year = endDate.get('year');
  var summerNow = ee.Date.fromYMD(year, 6, 1);
  var summerEnd = ee.Date.fromYMD(year, 9, 1);
  function summerVeg(collection, startDate, stopDate) {
    return collection.filterDate(startDate, stopDate)
      .select(['crops', 'trees', 'grass']).mean()
      .reduce(ee.Reducer.sum());
  }
  var vegNow = summerVeg(current, summerNow, summerEnd);
  var vegPrev = summerVeg(previous, summerNow.advance(-1, 'year'),
                          summerEnd.advance(-1, 'year'));
  var summerRecovery = vegNow.subtract(vegPrev).rename('dw_summer_veg_recovery');

  return ee.Image.cat([
    cropsNow, cropsMax, bareNow, treesNow, builtNow, recovery,
    cropsIqr, bareShift, validScenes, summerRecovery,
    waterNow, waterMax, waterPrev, floodedNow
  ]);
}

function alphaEarth(aoi, targetYear, baseYear) {
  function annual(year) {
    return ee.ImageCollection(DATASETS.alphaearth)
      .filterBounds(aoi)
      .filter(ee.Filter.calendarRange(year, year, 'year'))
      .mosaic();
  }
  var now = annual(targetYear);
  var base = annual(baseYear);
  var bands = now.bandNames();
  var dot = now.select(bands).multiply(base.select(bands))
    .reduce(ee.Reducer.sum());
  var normNow = now.select(bands).pow(2).reduce(ee.Reducer.sum()).sqrt();
  var normBase = base.select(bands).pow(2).reduce(ee.Reducer.sum()).sqrt();
  var cosine = dot.divide(normNow.multiply(normBase));
  return ee.Image(1).subtract(cosine).rename('ae_cosine_dist');
}

function s1OrbitDelta(aoi, start, end, orbit) {
  function medianLinear(startDate, endDate) {
    var col = ee.ImageCollection(DATASETS.s1)
      .filterBounds(aoi)
      .filterDate(startDate, endDate)
      .filter(ee.Filter.eq('instrumentMode', 'IW'))
      .filter(ee.Filter.listContains('transmitterReceiverPolarisation', 'VV'))
      .filter(ee.Filter.listContains('transmitterReceiverPolarisation', 'VH'))
      .filter(ee.Filter.eq('orbitProperties_pass', orbit))
      .select(['VV', 'VH']);
    // dB → 线性功率 10^(dB/10)，在线性域做多视中值，再以比值转回 dB。
    var linear = col.map(function (img) {
      return img.multiply(0.2302585093).exp();
    });
    return linear.median();
  }
  var now = medianLinear(start, end);
  var previous = medianLinear(
    ee.Date(start).advance(-1, 'year'), ee.Date(end).advance(-1, 'year'));
  return now.divide(previous.max(0.0001)).log10().multiply(10)
    .rename(['dvv_db', 'dvh_db']);
}

function s1Strength(delta) {
  var magnitude = delta.abs().reduce(ee.Reducer.max());
  return magnitude.expression(
    'b(0) >= 3 ? 0.67 : (b(0) >= 1.5 ? 0.33 : 0)'
  );
}

function s1Change(aoi, start, end) {
  // 严格分轨：升轨/降轨各自差分，绝不混轨；两条轨都导出供本地按坡向择一。
  var asc = s1OrbitDelta(aoi, start, end, 'ASCENDING')
    .rename(['dvv_asc_db', 'dvh_asc_db']);
  var desc = s1OrbitDelta(aoi, start, end, 'DESCENDING')
    .rename(['dvv_desc_db', 'dvh_desc_db']);
  return ee.Image.cat([
    asc, desc,
    s1Strength(asc).rename('s1_strength_asc'),
    s1Strength(desc).rename('s1_strength_desc')
  ]);
}

function terrain(aoi) {
  var dem = ee.ImageCollection(DATASETS.dem).filterBounds(aoi).mosaic().select('DEM');
  var slope = ee.Terrain.slope(dem).rename('slope_deg');
  var tpi = dem.subtract(dem.focal_mean(500, 'circle', 'meters')).rename('tpi');
  var roughness = dem.reduceNeighborhood({
    reducer: ee.Reducer.stdDev(),
    kernel: ee.Kernel.circle(300, 'meters')
  }).rename('roughness');
  return ee.Image.cat([slope, tpi, roughness]);
}

// 2000–2025 年际夏季合成 → 年度裸化状态机 → 历史裸地/复采判定
// BUG-2 修复：TM/ETM+ 与 OLI 分传感器映射波段，并做 QA_PIXEL 云/云影/卷云/积雪掩膜；
// 按 Roy et al. (2016) 系数把 ETM+/TM 反射率线性协调到 OLI 光谱空间。
var LS_COLLECTIONS = [
  {id: 'LT05', sensor: 'TM',  col: 'LANDSAT/LT05/C02/T1_L2',
   bands: ['SR_B1', 'SR_B2', 'SR_B3', 'SR_B4', 'SR_B5', 'SR_B7']},
  {id: 'LE07', sensor: 'ETM', col: 'LANDSAT/LE07/C02/T1_L2',
   bands: ['SR_B1', 'SR_B2', 'SR_B3', 'SR_B4', 'SR_B5', 'SR_B7']},
  {id: 'LC08', sensor: 'OLI', col: 'LANDSAT/LC08/C02/T1_L2',
   bands: ['SR_B2', 'SR_B3', 'SR_B4', 'SR_B5', 'SR_B6', 'SR_B7']},
  {id: 'LC09', sensor: 'OLI', col: 'LANDSAT/LC09/C02/T1_L2',
   bands: ['SR_B2', 'SR_B3', 'SR_B4', 'SR_B5', 'SR_B6', 'SR_B7']}
];
var LS_NAMES = ['blue', 'green', 'red', 'nir', 'swir1', 'swir2'];
// Roy et al. (2016) ETM+/TM → OLI 线性协调系数（作用于 0–1 反射率）
var ROY_SLOPES = [0.8474, 0.8483, 0.9047, 0.8462, 0.8937, 0.9071];
var ROY_ITCPS = [0.0003, 0.0088, 0.0061, 0.0412, 0.0254, 0.0172];

function lsPrep(image, spec) {
  var sr = image.select(spec.bands, LS_NAMES)
    .multiply(0.0000275).subtract(0.2);
  if (spec.sensor !== 'OLI') {
    sr = sr.multiply(ee.Image(ROY_SLOPES)).add(ee.Image(ROY_ITCPS));
  }
  var qa = image.select('QA_PIXEL');
  var clear = qa.bitwiseAnd(1 << 1).eq(0)   // dilated cloud
    .and(qa.bitwiseAnd(1 << 2).eq(0))       // cirrus
    .and(qa.bitwiseAnd(1 << 3).eq(0))       // cloud
    .and(qa.bitwiseAnd(1 << 4).eq(0))       // cloud shadow
    .and(qa.bitwiseAnd(1 << 5).eq(0));      // snow
  var bsi = sr.expression(
    '((SWIR1 + RED) - (NIR + BLUE)) / ((SWIR1 + RED) + (NIR + BLUE))',
    {SWIR1: sr.select('swir1'), RED: sr.select('red'),
     NIR: sr.select('nir'), BLUE: sr.select('blue')}
  ).rename('LS_BSI');
  return bsi.updateMask(clear).copyProperties(image, image.propertyNames());
}

function summerBsi(aoi, year) {
  var start = ee.Date.fromYMD(year, 6, 1);
  var end = ee.Date.fromYMD(year, 9, 30);
  var merged = ee.ImageCollection([]);
  LS_COLLECTIONS.forEach(function (spec) {
    var col = ee.ImageCollection(spec.col)
      .filterBounds(aoi).filterDate(start, end)
      .filter(ee.Filter.lt('CLOUD_COVER', 60))
      .map(function (img) { return lsPrep(img, spec); });
    merged = merged.merge(col);
  });
  return merged.median().rename('LS_BSI');
}

function historyBare(aoi) {
  // 《方案二》D1.1 口径：hist_bare_years = 2022–2024 年逐年夏季合成 BSI ≥
  // histBsiMin 的年数；first_bare_year = 该三年窗口内首次裸地年份。
  // 不再用 2000–2024 每 3 年 1 期外推，避免把“年份数”乘 3 造成口径漂移。
  var HIST_YEARS = [2022, 2023, 2024];
  var yearImages = HIST_YEARS.map(function (year) {
    return summerBsi(aoi, year).rename('y' + year);
  });
  var stack = ee.Image.cat(yearImages);
  var yearConst = ee.Image.constant(HIST_YEARS)
    .rename(HIST_YEARS.map(function (year) { return 'y' + year; }));

  var bareFlags = stack.gte(TH.histBsiMin);
  var bareCount = bareFlags.reduce(ee.Reducer.sum()).rename('hist_bare_years');
  var firstBare = yearConst.updateMask(bareFlags)
    .reduce(ee.Reducer.min()).rename('first_bare_year');
  return ee.Image.cat([bareCount, firstBare]);
}

function viirsImage(aoi) {
  var end = ee.Date(TARGET_END);
  function monthly(startDate, stopDate, band) {
    return ee.ImageCollection(DATASETS.viirs).filterBounds(aoi)
      .filterDate(startDate, stopDate)
      .map(function (img) {
        // BUG-3 修复：cf_cvg < 3 的低覆盖像元一律掩膜，不进入 F09。
        return img.updateMask(img.select('cf_cvg').gte(TH.viirsCfCvg));
      })
      .select(band);
  }
  // 空集合 mean() 会返回 0 波段影像，直接相减触发 "0 and 1" 错误；
  // 用 If 保证空集合返回同名全掩膜影像，差值自然为 null。
  function safeMean(collection, band) {
    return ee.Image(ee.Algorithms.If(
      collection.size().gt(0),
      collection.mean(),
      ee.Image.constant(0).rename(band).selfMask()
    )).rename(band);
  }
  var current = safeMean(
    monthly(end.advance(-1, 'month'), end.advance(1, 'month'), 'avg_rad'),
    'avg_rad');
  var previous = safeMean(
    monthly(end.advance(-13, 'month'), end.advance(-11, 'month'), 'avg_rad'),
    'prev_avg_rad');
  var coverage = safeMean(
    monthly(end.advance(-1, 'month'), end.advance(1, 'month'), 'cf_cvg'),
    'cf_cvg');
  var delta = current.subtract(previous).rename('yoy_delta');
  var ratio = current.divide(previous.max(0.01)).rename('yoy_ratio');
  // 内外环净辐射 L_net 在本地按 VIIRS 栅格计算；GEE 只导出同比与覆盖，
  // 避免 3 km 焦域在 batch 端触发 User memory limit。
  return ee.Image.cat([current, previous, delta, ratio, coverage]);
}

// ------------------------------------------------------------ 河道观测
function riverObservations(spec) {
  var aoi = rect(spec);
  var collection = s2Collection(aoi, TARGET_START, TARGET_END);
  return collection.map(function (image) {
    var masked = maskByCloudAndScl(image, TH.riverScl, null);
    var mndwi = image.expression(
      '(B3 - B11) / (B3 + B11)',
      {B3: image.select('B3').multiply(SCALE), B11: image.select('B11').multiply(SCALE)}
    ).rename('MNDWI');
    var water = mndwi.gt(0);
    var valid = masked.select('B3').mask().and(water);
    var validWater = valid.reduceRegion({
      reducer: ee.Reducer.sum(), geometry: aoi, scale: 20,
      crs: 'EPSG:32651', maxPixels: 1e10
    }).values().get(0);
    var allWater = water.reduceRegion({
      reducer: ee.Reducer.sum(), geometry: aoi, scale: 20,
      crs: 'EPSG:32651', maxPixels: 1e10
    }).values().get(0);
    var ratio = ee.Algorithms.If(
      ee.Number(allWater).gt(0),
      ee.Number(validWater).divide(ee.Number(allWater)),
      0
    );
    var status = ee.Algorithms.If(
      ee.Number(ratio).gte(0.80), 'valid',
      ee.Algorithms.If(ee.Number(ratio).gte(0.30), 'degraded', 'gap')
    );
    return ee.Feature(null, {
      segment_id: spec.id,
      segment_name: spec.name,
      date: image.date().format('YYYY-MM-dd'),
      scene_id: image.get('system:index'),
      valid_ratio: ratio,
      status: status,
      cloud_pct: image.get('CLOUDY_PIXEL_PERCENTAGE')
    });
  });
}

// ------------------------------------------------------------------ 主流程
function sample(candidates, image, scale, crs, reducer) {
  return image.reduceRegions({
    collection: candidates,
    reducer: reducer || ee.Reducer.median(),
    scale: scale,
    crs: crs || 'EPSG:32651'
  });
}

function exportCollection(collection, name) {
  Export.table.toDrive({
    collection: collection,
    description: 'yt' + EXPORT_TAG + '-' + name,
    folder: EXPORT_TAG,
    fileNamePrefix: EXPORT_TAG + '_' + name,
    fileFormat: 'GeoJSON'
  });
  print('已创建导出任务：' + name + '，请在 Tasks 面板点击 Run');
}

// 陆地候选改为导出“统计栅格”，绕开 reduceToVectors 的海量多边形内存限制；
// 本地 scripts/gee_land_raster_to_candidates.py 负责阈值、去碎斑、矢量化与面积过滤。
// 波段顺序固定：前 9 个波段兼容旧版脚本，valid_dates_count / baseline_ndvi /
// hist_bare_years / first_bare_year / base_water_frac 追加在末尾，由本地按波段描述名解析。
function exportLandRaster(spec) {
  var aoi = rect(spec);
  var res = scan(aoi, TARGET_START, TARGET_END, false);
  var hist = historyBare(aoi);
  var image = ee.Image.cat([
    res.stats.select('alarm_scenes'),
    res.stats.select('span_days'),
    res.stats.select('r_bsi'),
    res.stats.select('d_ndvi'),
    res.stats.select('BSI'),
    res.stats.select('NDVI'),
    res.stats.select('MNDWI'),
    res.stats.select('NDTI'),
    res.stats.select('IRON'),
    res.stats.select('valid_dates_count'),
    res.stats.select('baseline_ndvi'),
    hist.select('hist_bare_years'),
    hist.select('first_bare_year'),
    res.stats.select('base_water_frac')
  ]).toFloat();
  Export.image.toDrive({
    image: image,
    description: 'yt' + EXPORT_TAG + '-land_raster-' + spec.id,
    folder: EXPORT_TAG,
    fileNamePrefix: EXPORT_TAG + '_land_raster_' + spec.id,
    region: aoi,
    scale: 20,
    crs: 'EPSG:32651',
    maxPixels: 1e10
  });
  print('已创建影像导出：land_raster_' + spec.id);
}

var land = ee.FeatureCollection([]);
LAND_AOIS.forEach(function (spec) {
  land = land.merge(candidatesFor(spec, false));
});
// 先保存纯光学候选核心层：GEE 端不再做 L2–L6 富化（batch 内存超限），
// DW/AE/S1/地形/历史由本地 merge + 槽位统一补齐。
var landCore = land;

var river = ee.FeatureCollection([]);
RIVER_AOIS.forEach(function (spec) {
  river = river.merge(candidatesFor(spec, true));
});

// GEE 端富化默认关闭（batch 内存超限）；属性由本地槽位补齐。
if (false) {
  // 按 AOI 分开采样，避免不同 AOI 的图像相互覆盖
  var enrichedLand = ee.FeatureCollection([]);
  LAND_AOIS.forEach(function (spec) {
    var aoi = rect(spec);
    var subset = land.filter(ee.Filter.eq('aoi', spec.id));
        subset = sample(subset, dynamicWorld(aoi, TARGET_END), 10);
    subset = subset.map(function (feature) {
      var cropsP50 = ee.Number(feature.get('dw_crops_p50'));
      var cropsMax = ee.Number(feature.get('dw_crops_max'));
      var cropsIqr = ee.Number(feature.get('dw_crops_iqr'));
      var summerRecovery = ee.Number(feature.get('dw_summer_veg_recovery'));
      return feature.set({
        n02_flag: cropsP50.gte(TH.dwCropsP50).or(cropsMax.gte(TH.dwCropsMax)),
        n01_flag: cropsMax.gte(TH.dwCropsMax).and(
          ee.Number(feature.get('d_ndvi')).lt(TH.deltaNdvi)),
        dw_farm_rhythm: cropsIqr.gte(0.25).and(summerRecovery.gte(0.15))
      });
    });
    // AlphaEarth 对象内 64 维像元按对象求均值（比 first() 稳定）；余弦距离仍为辅助。
    subset = sample(subset, alphaEarth(aoi, AE_TARGET_YEAR, AE_BASE_YEAR), 10,
                    'EPSG:32651', ee.Reducer.mean());
    subset = sample(subset, s1Change(aoi, TARGET_START, TARGET_END), 10);
    subset = sample(subset, terrain(aoi), 30);
    subset = sample(subset, historyBare(aoi), 30);
    enrichedLand = enrichedLand.merge(subset);
  });
  land = enrichedLand;
}

// 河道候选同样挂动态地类与地形（不挂历史 Landsat 以控制运行时间）
if (true) {
  var enrichedRiver = ee.FeatureCollection([]);
  RIVER_AOIS.forEach(function (spec) {
    var aoi = rect(spec);
    var subset = river.filter(ee.Filter.eq('aoi', spec.id));
        subset = sample(subset, dynamicWorld(aoi, TARGET_END), 10);
    subset = sample(subset, terrain(aoi), 30);
    enrichedRiver = enrichedRiver.merge(subset);
  });
  river = enrichedRiver;
}

// VIIRS 夜光同比（L6 F09 弱辅助）
var viirsCandidate = land;
var viirsRows = ee.FeatureCollection([]);
if (true) {
  // 只对陆地候选采样；河道夜光由河道流水线单独处理。
  LAND_AOIS.forEach(function (spec) {
    var subset = viirsCandidate.filter(ee.Filter.eq('aoi', spec.id));
    var image = viirsImage(rect(spec));
    var sampled = image.reduceRegions({
      collection: subset,
      reducer: ee.Reducer.median(),
      scale: 500,
      crs: 'EPSG:32651'
    });
    viirsRows = viirsRows.merge(sampled.map(function (feature) {
      var cf = ee.Number(feature.get('cf_cvg'));
      return ee.Feature(null, {
        event_id: feature.get('id'),
        month: ee.Date(TARGET_END).format('YYYY-MM'),
        avg_rad: feature.get('avg_rad'),
        prev_avg_rad: feature.get('prev_avg_rad'),
        yoy_delta: feature.get('yoy_delta'),
        yoy_ratio: feature.get('yoy_ratio'),
        cf_cvg: feature.get('cf_cvg'),
        f09_valid: cf.gte(TH.viirsCfCvg)
      });
    }));
  });
}

// 河道逐景观测矩阵
var riverRows = ee.FeatureCollection([]);
RIVER_AOIS.forEach(function (spec) {
  riverRows = riverRows.merge(riverObservations(spec));
});

// manifest：一行属性，供本地导入记录日期与口径。
// data_date 写“目标窗口内各陆地 AOI 实际最后一景 S2 的成像日期”，
// 不再直接用客户端当天日期，避免把无影像的空档当成有效观测日。
var targetScenes = ee.ImageCollection([]);
LAND_AOIS.forEach(function (spec) {
  targetScenes = targetScenes.merge(
    ee.ImageCollection(DATASETS.s2)
      .filterBounds(rect(spec)).filterDate(TARGET_START, TARGET_END));
});
var lastTargetDate = ee.Algorithms.If(
  targetScenes.size().gt(0),
  ee.Date(targetScenes.aggregate_max('system:time_start')).format('YYYY-MM-dd'),
  TARGET_END
);
var manifest = ee.Feature(null, {
  export_tag: EXPORT_TAG,
  data_date: lastTargetDate,
  target_start: TARGET_START,
  target_end: TARGET_END,
  window_days: WINDOW_DAYS,
  window_mode: 'rolling',
  baseline_start: BASELINE_START,
  baseline_end: BASELINE_END,
  bands: JSON.stringify([
    'alarm_scenes', 'span_days', 'r_bsi', 'd_ndvi', 'BSI', 'NDVI',
    'MNDWI', 'NDTI', 'IRON', 'valid_dates_count', 'baseline_ndvi',
    'hist_bare_years', 'first_bare_year'
  ]),
  datasets: JSON.stringify(DATASETS),
  scale_offset: 'S2_SR_HARMONIZED: DN * 0.0001（不得再减 0.1）',
  thresholds: JSON.stringify(TH),
  reexploitation_rule: 'reexploitation = hist_bare_years>=3 或 first_bare_year<TARGET_START 年份',
  crs_display: 'EPSG:4326',
  crs_analysis: 'EPSG:32651',
  limitations: JSON.stringify([
    '单次导出只代表所给时间窗与 AOI，不等于连续监测。',
    '候选是变化线索，不是违法概率；缺失写 null，不补 0。',
    'Dynamic World/AlphaEarth 只做软降权与辅助排序，不硬删除。',
    'InSAR F10 不在本脚本生成，需 CDSE S1 SLC 同轨对。',
    'VIIRS ~463 m 仅作 T 族弱辅助，cf_cvg<3 已剔除。'
  ])
});

// 陆地候选导出为统计栅格（本地矢量化）；河道/夜光仍按需导出。
LAND_AOIS.forEach(exportLandRaster);
exportCollection(river, 'candidates_river');
exportCollection(riverRows, 'river_observations');
exportCollection(viirsRows, 'viirs_f09');
exportCollection(ee.FeatureCollection([manifest]), 'manifest_gee');
print('全部任务已创建；请在 Tasks 面板逐个点击 Run，导出到 Drive 文件夹 ' + EXPORT_TAG);