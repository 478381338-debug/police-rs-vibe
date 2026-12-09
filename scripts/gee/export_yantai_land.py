"""GEE 陆地采矿通道导出（需 GEE 凭据）。

处理口径（与执行方案 §2.3 一致）：
- S2_SR_HARMONIZED 反射率只乘 0.0001，不再减 0.1；
- Cloud Score+ `cs_cdf >= 0.60` 且 SCL ∈ {4,5} 且 MNDWI <= 0；
- v4 源头水体掩膜：JRC occurrence>=20 或 2022–2024 基线水体频率>=0.30
  的像元屏蔽；90 天窗内有效陆地观测 <3 景不进入候选；
- 2022–2024 季节谐波拟合 BSI，目标期残差 r_bsi，基线 median/(1.4826*MAD) 得 z；
- 连续 ≥2 景（或首末间隔 ≥15 天）满足 r_bsi>0.12、ΔNDVI<-0.10、BSI>0.25、z>3；
- 3×3 开闭后按 EPSG:32651 面积 >= 2000 m²；
- Dynamic World 仅做 N01/N02 软降权（0.67），不硬删除。

用法：
  python scripts/gee/export_yantai_land.py --run-id gee-20261201-full \
      --drive-folder yantai-gee [--start 2025-01-01 --end 2026-12-31]
"""
from __future__ import annotations

import argparse
import math
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.gee import gee_common  # noqa: E402
from scripts.gee import water_masks  # noqa: E402

TWO_PI = 2.0 * math.pi


def _join_cloud_score(ee, s2, cs_plus):
    join = ee.Join.saveFirst("cloud_score_plus")
    condition = ee.Filter.equals(leftField="system:index", rightField="system:index")
    return ee.ImageCollection(join.apply(s2, cs_plus, condition))


def _mask_land(ee, image):
    cs = ee.Image(image.get("cloud_score_plus"))
    scl = image.select("SCL")
    mndwi = image.expression(
        "(B3 - B11) / (B3 + B11)",
        {"B3": image.select("B3").multiply(0.0001),
         "B11": image.select("B11").multiply(0.0001)},
    ).rename("MNDWI")
    clear = cs.select("cs_cdf").gte(gee_common.THRESHOLDS["cloud_score_cdf"])
    scl_ok = None
    for value in gee_common.THRESHOLDS["land_scl"]:
        term = scl.eq(value)
        scl_ok = term if scl_ok is None else scl_ok.Or(term)
    return image.updateMask(clear.And(scl_ok).And(mndwi.lte(0.0)))


def _add_indices(ee, image):
    b = image.select(["B2", "B3", "B4", "B8", "B11", "B12"]).multiply(0.0001)
    bsi = b.expression(
        "((B11 + B4) - (B8 + B2)) / ((B11 + B4) + (B8 + B2))",
        {"B2": b.select("B2"), "B4": b.select("B4"),
         "B8": b.select("B8"), "B11": b.select("B11")},
    ).rename("BSI")
    ndvi = b.expression(
        "(B8 - B4) / (B8 + B4)",
        {"B4": b.select("B4"), "B8": b.select("B8")},
    ).rename("NDVI")
    ndbi = b.expression(
        "(B11 - B8) / (B11 + B8)",
        {"B8": b.select("B8"), "B11": b.select("B11")},
    ).rename("NDBI")
    mndwi = b.expression(
        "(B3 - B11) / (B3 + B11)",
        {"B3": b.select("B3"), "B11": b.select("B11")},
    ).rename("MNDWI")
    ndti = b.expression(
        "(B4 - B3) / (B4 + B3)",
        {"B3": b.select("B3"), "B4": b.select("B4")},
    ).rename("NDTI")
    iron = b.select("B4").divide(b.select("B2")).rename("IRON")
    hydroxyl = b.select("B11").divide(b.select("B12")).rename("HYDROXYL")
    return image.addBands([bsi, ndvi, ndbi, mndwi, ndti, iron, hydroxyl])


def _harmonic_predictors(ee, image, origin):
    t = ee.Number(image.date().difference(ee.Date(origin), "day")).divide(365.25)
    angle = t.multiply(TWO_PI)
    bands = ee.Image.cat([
        ee.Image.constant(1),
        ee.Image.constant(angle.cos()),
        ee.Image.constant(angle.sin()),
        ee.Image.constant(angle.multiply(2).cos()),
        ee.Image.constant(angle.multiply(2).sin()),
    ]).rename(["x0", "x1", "x2", "x3", "x4"])
    return image.addBands(bands)


def _fit_harmonic(ee, baseline, origin, band):
    stack = baseline.map(lambda img: _harmonic_predictors(ee, img, origin)
                         .select(["x0", "x1", "x2", "x3", "x4", band]))
    regression = stack.reduce(ee.Reducer.linearRegression(numX=5, numY=1))
    return regression.select("coefficients").arrayProject([0]).arrayFlatten(
        [["a0", "a1", "a2", "a3", "a4"]]
    )


def _predict(ee, image, coef, origin, band):
    t = ee.Number(image.date().difference(ee.Date(origin), "day")).divide(365.25)
    angle = t.multiply(TWO_PI)
    terms = ee.Image.cat([
        coef.select("a0"),
        coef.select("a1").multiply(angle.cos()),
        coef.select("a2").multiply(angle.sin()),
        coef.select("a3").multiply(angle.multiply(2).cos()),
        coef.select("a4").multiply(angle.multiply(2).sin()),
    ])
    return terms.reduce(ee.Reducer.sum()).rename(f"{band}_hat")


def _scan(ee, aoi, start, end, baseline_start, baseline_end):
    s2 = (ee.ImageCollection(gee_common.COLLECTIONS["s2_sr_harmonized"])
          .filterBounds(aoi)
          .filterDate(baseline_start, end))
    cs = ee.ImageCollection(gee_common.COLLECTIONS["cloud_score_plus"]).filterBounds(aoi)
    joined = _join_cloud_score(ee, s2, cs).map(lambda img: _mask_land(ee, img))
    baseline_raw = joined.filterDate(baseline_start, baseline_end)
    base_water = water_masks.baseline_water_frac(
        ee, baseline_raw, cs_property="cloud_score_plus")
    not_water = (water_masks.hist_water_mask(ee).Not()
                 .And(base_water.lt(
                     gee_common.THRESHOLDS["baseline_water_frac_max"])))
    indexed = joined.map(
        lambda img: _add_indices(ee, img).updateMask(not_water))
    start_month = ee.Date(start).get("month")
    end_month = ee.Date(end).get("month")
    baseline = indexed.filterDate(baseline_start, baseline_end)
    if start_month.getInfo() <= end_month.getInfo():
        baseline = baseline.filter(ee.Filter.calendarRange(
            start_month.getInfo(), end_month.getInfo(), "month"))
    target = indexed.filterDate(start, end)

    coef = _fit_harmonic(ee, baseline, baseline_start, "BSI")
    base_res = baseline.map(
        lambda img: img.select("BSI").subtract(_predict(ee, img, coef, baseline_start, "BSI"))
        .rename("r_bsi")
    )
    base_median = base_res.reduce(ee.Reducer.median())
    base_mad = base_res.map(
        lambda img: img.subtract(base_median).abs()
    ).reduce(ee.Reducer.median())
    base_ndvi = baseline.select("NDVI").reduce(ee.Reducer.median())

    def condition(img):
        r = img.select("BSI").subtract(_predict(ee, img, coef, baseline_start, "BSI")).rename("r_bsi")
        z = r.subtract(base_median).divide(base_mad.multiply(1.4826)).rename("z_bsi")
        ndvi_drop = img.select("NDVI").subtract(base_ndvi).rename("d_ndvi")
        ok = (r.gt(gee_common.THRESHOLDS["delta_bsi_residual"])
              .And(ndvi_drop.lt(gee_common.THRESHOLDS["delta_ndvi"]))
              .And(img.select("BSI").gt(gee_common.THRESHOLDS["bsi_abs"])))
        z_min = gee_common.THRESHOLDS["z_bsi"]
        if z_min is not None:
            ok = ok.And(z.gt(z_min))
        return img.addBands([r, z, ndvi_drop]).addBands(ok.rename("cond").toInt())

    target_cond = target.map(condition)
    cond_count = target_cond.select("cond").sum()
    valid_count = target.map(
        lambda img: img.select("BSI").mask().toInt()
    ).sum().rename("valid_dates_count")
    day = ee.Number
    stamps = target_cond.map(
        lambda img: img.select("cond").selfMask().multiply(
            day(img.date().difference(ee.Date(start), "day"))
        ).rename("stamp")
    )
    first = stamps.reduce(ee.Reducer.min())
    last = stamps.reduce(ee.Reducer.max())
    span = last.subtract(first).rename("span_days")

    target_stats = target.select(["BSI", "NDVI", "MNDWI", "NDTI"]).reduce(
        ee.Reducer.median()
    )
    stats = ee.Image.cat([
        target_stats,
        base_ndvi.rename("baseline_ndvi"),
        base_res.reduce(ee.Reducer.median()).rename("baseline_r_bsi"),
        cond_count.rename("alarm_scenes"),
        valid_count,
        span,
        base_water,
    ])

    persistence = cond_count.gte(gee_common.THRESHOLDS["persistence_scenes"]).And(
        span.gte(gee_common.THRESHOLDS["persistence_min_span_days"])
    ).And(valid_count.gte(gee_common.THRESHOLDS["min_valid_land_scenes"]))
    candidate = persistence.selfMask()
    opening = candidate.focal_min(1).focal_max(1)
    closed = opening.focal_max(1).focal_min(1)
    return stats, closed, target, baseline

def _dynamic_world(ee, aoi, target_end):
    dw = (ee.ImageCollection(gee_common.COLLECTIONS["dynamic_world"])
          .filterBounds(aoi)
          .filterDate(ee.Date(target_end).advance(-12, "month"), target_end))
    crops = dw.select("crops")
    return ee.Image.cat([
        crops.reduce(ee.Reducer.percentile([50])).rename("dw_crops_p50"),
        crops.reduce(ee.Reducer.max()).rename("dw_crops_max"),
    ])


def build_land_collection(ee, plan, start, end):
    outputs = []
    dw_stats_by_aoi = {}
    for aoi_spec in plan["aois"]["aois"]:
        if aoi_spec.get("channel") != "land":
            continue
        aoi = ee.Geometry.Rectangle(aoi_spec["bbox_wgs84"])
        baseline_start = ee.Date(plan["date_windows"]["baseline"].split("/")[0])
        baseline_end = ee.Date(plan["date_windows"]["baseline"].split("/")[1])
        stats, closed, target, baseline = _scan(
            ee, aoi, start, end, baseline_start, baseline_end
        )
        dw = _dynamic_world(ee, aoi, end)
        candidates = closed.reduceToVectors(
            geometry=aoi,
            scale=20,
            crs="EPSG:32651",
            geometryType="polygon",
            labelProperty="zone",
            eightConnected=False,
            maxPixels=int(1e13),
        )

        def enrich(feature):
            area = feature.geometry().transform("EPSG:32651", 1).area(1)
            return feature.set({
                "id": ee.String("GEE-L-").cat(feature.get("zone").format("%05d")),
                "aoi": aoi_spec["id"],
                "aoi_name": aoi_spec["name"],
                "layer": "mine_candidate",
                "area_m2_utm32651": area,
                "area_ha": ee.Number(area).divide(10000),
                "observed_at": ee.Date(end).format("YYYY-MM-DD"),
                "platform": "gee",
            })

        candidates = candidates.map(enrich).filter(ee.Filter.gte(
            "area_m2_utm32651", gee_common.THRESHOLDS["min_area_m2"]))
        candidates = candidates.map(lambda f: f.set(
            stats.reduceRegion(ee.Reducer.first(), f.geometry(), 20, "EPSG:32651", None, False)
        ))
        dw_values = dw.reduceRegions(candidates, ee.Reducer.first(), 10, "EPSG:32651")
        candidates = dw_values.map(lambda f: f.set({
            "negative_n02_strength": ee.Algorithms.If(
                ee.Number(f.get("dw_crops_p50")).gte(0.45)
                .Or(ee.Number(f.get("dw_crops_max")).gte(0.70)),
                0.67, None),
            "negative_n01_strength": ee.Algorithms.If(
                ee.Number(f.get("dw_crops_max")).gte(0.70)
                .And(ee.Number(f.get("NDVI")).subtract(ee.Number(f.get("baseline_ndvi"))).lt(-0.10)),
                0.67, None),
        }))
        outputs.append((aoi_spec, candidates))
    return outputs


def main() -> int:
    parser = argparse.ArgumentParser(description="GEE 陆地采矿通道导出")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--drive-folder", default="yantai-gee")
    parser.add_argument("--start", default="2025-01-01")
    parser.add_argument("--end", default=date.today().isoformat())
    parser.add_argument("--no-start", action="store_true", help="只建任务不启动")
    args = parser.parse_args()

    ee = gee_common.ee_init()
    plan = gee_common.build_plan(args.run_id)
    merged = ee.FeatureCollection([])
    for aoi_spec, collection in build_land_collection(ee, plan, args.start, args.end):
        task = ee.batch.Export.table.toDrive(
            collection=collection,
            description=f"{args.run_id}-{aoi_spec['id']}-land",
            folder=args.drive_folder,
            fileNamePrefix=f"{args.run_id}/{aoi_spec['id']}_candidates_land",
            fileFormat="GeoJSON",
        )
        if not args.no_start:
            task.start()
        print(f"[gee] {aoi_spec['id']}: task={task.id} started={not args.no_start}")
        merged = merged.merge(collection)
    if not args.no_start:
        task = ee.batch.Export.table.toDrive(
            collection=merged,
            description=f"{args.run_id}-land-all",
            folder=args.drive_folder,
            fileNamePrefix=f"{args.run_id}/candidates_land",
            fileFormat="GeoJSON",
        )
        task.start()
        print(f"[gee] 合并导出 task={task.id}")
    print("导出完成后运行：python scripts/yantai_gee_ingest.py --src <下载目录> --run-id", args.run_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())