"""GEE 对象级增强导出：L2 Dynamic World / L3 AlphaEarth / L5 DEM / L6 VIIRS。

只对已有候选多边形（默认最新 GEE candidates_land.geojson）做 reduceRegions，
不跑全区 reduceToVectors，避免内存超限；导出 1 个 GeoJSON，文件名含
`candidates_land`，本地 `yantai_gee_ingest.py` 可直接识别，随后
`yantai_layer_pipeline._derive_layer_payloads` 会拆出 L2/L3/L5 槽位。

字段口径：
- L2：`dw_crops_p50/dw_bare_p50/dw_trees_p50/dw_built_p50` 为目标期时间均值
  的对象中位数；`dw_crops_max` 为逐像元时间最大值的对象中位数；
  `dw_recovery = target_crops_p50 - baseline_crops_p50`（概率差，非面积）；
  `dw_water_p50/dw_water_max` 为目标期水体概率均值/最大值，
  `dw_base_water_p50` 为基线期水体概率均值，`dw_flooded_veg_p50` 为目标期
  洪水植被概率均值（识别水库库尾湿地/消落带）。
- L3：`ae_cosine_dist = 1 - mean(cos(2025 单位向量, 2024 单位向量))`；
  同时导出 `ae_00..ae_63` 目标年对象均值，供后续原型库使用。
- L5：`slope_deg`、`tpi`（DEM 减 300 m 邻域均值）、`roughness`（3×3 DEM 标准差）。
- L6：`viirs_rad_mean`（cf_cvg>=3 掩膜后 2025–2026 月均值）。

用法：
  python scripts/gee/export_yantai_object_layers.py --dry-run
  python scripts/gee/export_yantai_object_layers.py --start
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.gee import gee_common  # noqa: E402

DW_LABELS = ["crops", "bare", "trees", "built", "water", "grass",
             "shrub_and_scrub", "flooded_vegetation", "snow_and_ice"]
AE_COLLECTION = "GOOGLE/SATELLITE_EMBEDDING/V1/ANNUAL"
DEM_COLLECTION = "COPERNICUS/DEM/GLO30_2024_1"
VIIRS_COLLECTION = "NOAA/VIIRS/DNB/MONTHLY_V1/VCMSLCFG"


def _latest_candidates() -> Path:
    from mining_watch import multisource

    latest = multisource.latest_run(ROOT / "data" / "yantai_gee")
    if latest:
        path = latest / "candidates_land.geojson"
        if path.is_file():
            return path
    raise SystemExit("找不到最新 GEE candidates_land.geojson；请用 --candidates 指定")


def _load_features(path: Path):
    data = json.loads(path.read_text(encoding="utf-8"))
    features = data.get("features") or []
    if not features:
        raise SystemExit(f"{path} 没有要素")
    missing = [index for index, feature in enumerate(features)
               if not (feature.get("properties") or {}).get("id")]
    if missing:
        raise SystemExit(f"{path} 有 {len(missing)} 个要素缺少 id")
    return data, len(features)


def add_dynamic_world(ee, fc, region, target: tuple[str, str],
                      baseline: tuple[str, str]):
    target_col = (ee.ImageCollection("GOOGLE/DYNAMICWORLD/V1")
                  .filterBounds(region).filterDate(*target))
    base_col = (ee.ImageCollection("GOOGLE/DYNAMICWORLD/V1")
                .filterBounds(region).filterDate(*baseline))
    target_mean = target_col.select(DW_LABELS).mean()
    target_max = target_col.select(DW_LABELS).max()
    base_mean = base_col.select(DW_LABELS).mean()
    stack = ee.Image.cat([
        target_mean.select("crops").rename("dw_crops_p50"),
        target_mean.select("bare").rename("dw_bare_p50"),
        target_mean.select("trees").rename("dw_trees_p50"),
        target_mean.select("built").rename("dw_built_p50"),
        target_max.select("crops").rename("dw_crops_max"),
        target_mean.select("crops").subtract(
            base_mean.select("crops")).rename("dw_recovery"),
        target_mean.select("water").rename("dw_water_p50"),
        target_max.select("water").rename("dw_water_max"),
        base_mean.select("water").rename("dw_base_water_p50"),
        target_mean.select("flooded_vegetation").rename(
            "dw_flooded_veg_p50"),
    ])
    return stack.reduceRegions(
        collection=fc, reducer=ee.Reducer.median(), scale=30, tileScale=8)


def add_alphaearth(ee, fc, region, base_year: int, target_year: int):
    base_col = (ee.ImageCollection(AE_COLLECTION)
                .filterBounds(region)
                .filterDate(f"{base_year}-01-01", f"{base_year + 1}-01-01"))
    target_col = (ee.ImageCollection(AE_COLLECTION)
                  .filterBounds(region)
                  .filterDate(f"{target_year}-01-01", f"{target_year + 1}-01-01"))
    if base_col.size().getInfo() == 0 or target_col.size().getInfo() == 0:
        raise SystemExit(f"AlphaEarth 年度嵌入缺失：{base_year} 或 {target_year}")
    base_img = base_col.mosaic()
    target_img = target_col.mosaic()
    bands = base_img.bandNames().getInfo()
    if len(bands) != 64:
        raise SystemExit(f"AlphaEarth 波段数 {len(bands)} != 64")

    def unit(image):
        norm = image.pow(2).reduce(ee.Reducer.sum()).sqrt()
        return image.divide(norm)

    cosine = (unit(target_img).multiply(unit(base_img))
              .reduce(ee.Reducer.sum()).rename("ae_cos_sim"))
    distance = ee.Image(1).subtract(cosine).rename("ae_cosine_dist")
    renamed = target_img.rename([f"ae_{index:02d}" for index in range(64)])
    # 单波段 reduceRegions 的输出属性名是 "mean"，会与后续调用互相覆盖；
    # 与 64 维均值拼成多波段后一次降维，属性名才是波段名。
    return ee.Image.cat([distance, renamed]).reduceRegions(
        collection=fc, reducer=ee.Reducer.mean(), scale=10, tileScale=8)


def add_terrain(ee, fc, region):
    collection = ee.ImageCollection(DEM_COLLECTION).filterBounds(region)
    dem = collection.select("DEM").mosaic()
    slope = ee.Terrain.slope(dem).rename("slope_deg")
    tpi = dem.subtract(dem.focal_mean(radius=300, units="meters")).rename("tpi")
    roughness = dem.reduceNeighborhood(
        reducer=ee.Reducer.stdDev(),
        kernel=ee.Kernel.square(radius=1, units="pixels")).rename("roughness")
    terrain = ee.Image.cat([slope, tpi, roughness])
    return terrain.reduceRegions(
        collection=fc, reducer=ee.Reducer.mean(), scale=30, tileScale=8)


def add_viirs(ee, fc, region, start: str, end: str):
    collection = (ee.ImageCollection(VIIRS_COLLECTION)
                  .filterBounds(region).filterDate(start, end))

    def mask_low_coverage(image):
        return image.updateMask(image.select("cf_cvg").gte(3))

    mean_rad = collection.map(mask_low_coverage).select("avg_rad")
    combined = ee.Image.cat([
        mean_rad.mean().rename("viirs_rad_mean"),
        mean_rad.count().rename("viirs_valid_months"),
    ])
    return combined.reduceRegions(
        collection=fc, reducer=ee.Reducer.mean(), scale=500, tileScale=8)


def main() -> int:
    parser = argparse.ArgumentParser(description="GEE 对象级 L2/L3/L5/L6 增强导出")
    parser.add_argument("--candidates", type=Path, default=None)
    parser.add_argument("--run-id", default=f"object-{date.today():%Y%m%d}")
    parser.add_argument("--drive-folder", default="yantai_object_layers_20261204")
    parser.add_argument("--target-start", default="2025-01-01")
    parser.add_argument("--target-end", default=date.today().isoformat())
    parser.add_argument("--baseline-start", default="2022-01-01")
    parser.add_argument("--baseline-end", default="2024-12-31")
    parser.add_argument("--ae-base-year", type=int, default=2024)
    parser.add_argument("--ae-target-year", type=int, default=2025)
    parser.add_argument("--skip-l6", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-start", action="store_true")
    args = parser.parse_args()

    candidates = args.candidates or _latest_candidates()
    data, count = _load_features(candidates)
    ee = gee_common.ee_init()
    fc = ee.FeatureCollection(data)
    region = fc.geometry()
    print(f"[gee] 候选 {count} 个：{candidates}")

    fc = add_dynamic_world(
        ee, fc, region,
        (args.target_start, args.target_end),
        (args.baseline_start, args.baseline_end))
    fc = add_alphaearth(ee, fc, region, args.ae_base_year, args.ae_target_year)
    fc = add_terrain(ee, fc, region)
    if not args.skip_l6:
        fc = add_viirs(ee, fc, region, args.target_start, args.target_end)

    if args.dry_run:
        print(f"[dry-run] 已构建对象级导出图；候选 {count} 个，未提交任务。")
        return 0

    task = ee.batch.Export.table.toDrive(
        collection=fc,
        description=f"{args.run_id}-object-layers",
        fileNamePrefix=f"{args.run_id}_candidates_land_enriched",
        folder=args.drive_folder,
        fileFormat="GeoJSON",
    )
    if not args.no_start:
        task.start()
    print(f"[gee] task={task.id} started={not args.no_start}")
    print("下载后运行：python scripts/yantai_gee_ingest.py --src <下载目录> "
          f"--run-id {args.run_id} --allow-partial")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())