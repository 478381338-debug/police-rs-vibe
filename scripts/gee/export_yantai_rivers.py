"""GEE 河道采砂通道导出：逐景观测日历 + 岸滩/浑浊度候选。

关键边界（执行方案 §0.4 / §2.3）：
- 河道通道只用 cs_cdf>=0.60 去云去雪，**保留 SCL=6 水体像元**；
- 逐河段逐日期输出 valid_ratio，>=0.80 valid、0.30–0.80 degraded、<0.30 gap；
- 水体像元算 ΔNDTI，河岸 150 m 非水体算 ΔBSI；S1 GRD 同轨道 ΔVV/ΔVH 只作旁证；
- 无观测日期写 gap，不补 0，不生成“非法采砂”结论。

用法：
  python scripts/gee/export_yantai_rivers.py --run-id gee-20261201-full \
      --drive-folder yantai-gee --start 2025-01-01 --end 2026-12-31
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.gee import gee_common  # noqa: E402


def _river_mask(ee, image, river_geom, keep_water=True):
    cs = ee.Image(image.get("cloud_score_plus"))
    scl = image.select("SCL")
    clear = cs.select("cs_cdf").gte(gee_common.THRESHOLDS["cloud_score_cdf"])
    if keep_water:
        scl_ok = scl.eq(4).Or(scl.eq(5)).Or(scl.eq(6)).Or(scl.eq(7))
    else:
        scl_ok = scl.eq(4).Or(scl.eq(5)).Or(scl.eq(7))
    return clear.And(scl_ok).And(ee.Image.constant(1).clip(river_geom))


def _clear(ee, image):
    cs = ee.Image(image.get("cloud_score_plus"))
    scl = image.select("SCL")
    clear = cs.select("cs_cdf").gte(gee_common.THRESHOLDS["cloud_score_cdf"])
    # 河道通道保留水体 SCL=6
    scl_ok = scl.eq(4).Or(scl.eq(5)).Or(scl.eq(6)).Or(scl.eq(7))
    return image.updateMask(clear.And(scl_ok))


def _indices(ee, image):
    b = image.select(["B2", "B3", "B4", "B8", "B11", "B12"]).multiply(0.0001)
    ndti = b.expression(
        "(B4 - B3) / (B4 + B3)",
        {"B3": b.select("B3"), "B4": b.select("B4")},
    ).rename("NDTI")
    bsi = b.expression(
        "((B11 + B4) - (B8 + B2)) / ((B11 + B4) + (B8 + B2))",
        {"B2": b.select("B2"), "B4": b.select("B4"),
         "B8": b.select("B8"), "B11": b.select("B11")},
    ).rename("BSI")
    mndwi = b.expression(
        "(B3 - B11) / (B3 + B11)",
        {"B3": b.select("B3"), "B11": b.select("B11")},
    ).rename("MNDWI")
    return image.addBands([ndti, bsi, mndwi])


def _join_cs(ee, s2):
    cs = ee.ImageCollection(gee_common.COLLECTIONS["cloud_score_plus"])
    join = ee.Join.saveFirst("cloud_score_plus")
    condition = ee.Filter.equals(leftField="system:index", rightField="system:index")
    return ee.ImageCollection(join.apply(s2, cs, condition))


def _observation_calendar(ee, plan, collection, rivers):
    """逐景 × 逐河段生成观测行。

    ImageCollection.map 的回调只能返回 Image/Feature；这里先取场景 ID 列表，
    在客户端拼 ee.Feature 列表，再一次性导出一个 FeatureCollection。
    """
    scene_ids = collection.aggregate_array("system:index").getInfo() or []
    features = []
    for scene_id in scene_ids:
        image = ee.Image(collection.filter(ee.Filter.eq("system:index", scene_id)).first())
        date_text = image.date().format("YYYY-MM-DD")
        for river in rivers:
            geom = ee.Geometry.LineString(river["line_lonlat"]).buffer(150)
            mask = _river_mask(ee, image, geom, keep_water=True).rename("valid")
            ratio = ee.Number(mask.reduceRegion(
                reducer=ee.Reducer.mean(),
                geometry=geom,
                scale=10,
                maxPixels=int(1e9),
                bestEffort=True,
            ).get("valid"))
            status = ee.Algorithms.If(
                ratio.gte(0.80), "valid",
                ee.Algorithms.If(ratio.gte(0.30), "degraded", "gap"),
            )
            features.append(ee.Feature(None, {
                "segment_id": river["id"],
                "segment_name": river["name"],
                "date": date_text,
                "scene_id": image.get("system:index"),
                "valid_ratio": ratio,
                "status": status,
                "cloud_pct": image.get("CLOUDY_PIXEL_PERCENTAGE"),
            }))
    return ee.FeatureCollection(features)


def _river_candidates(ee, plan, collection, rivers):
    """按河段计算水体 ΔNDTI 与岸滩 ΔBSI，再在河段缓冲带内提取持续性斑块。"""
    baseline_start = ee.Date(plan["date_windows"]["baseline"].split("/")[0])
    baseline_end = ee.Date(plan["date_windows"]["baseline"].split("/")[1])
    baseline = collection.filterDate(baseline_start, baseline_end)
    target = collection.filterDate(ee.Date(plan["date_windows"]["target"].split("/")[0]),
                                   ee.Date(plan["date_windows"]["target"].split("/")[1]))
    base_ndti = baseline.select("NDTI").reduce(ee.Reducer.median())
    base_bsi = baseline.select("BSI").reduce(ee.Reducer.median())

    def anomaly(image):
        # 水体像元：MNDWI > 0；河岸：MNDWI <= 0
        water = image.select("MNDWI").gt(0)
        d_ndti = image.select("NDTI").subtract(base_ndti).updateMask(water).rename("d_ndti")
        d_bsi = image.select("BSI").subtract(base_bsi).updateMask(water.Not()).rename("d_bsi")
        flagged = d_ndti.gt(0.05).Or(d_bsi.gt(0.12)).rename("flag").toInt()
        return image.addBands([d_ndti, d_bsi, flagged])

    flagged = target.map(anomaly)
    count = flagged.select("flag").sum()
    candidate = count.gte(2).selfMask()
    closed = candidate.focal_min(1).focal_max(1).focal_max(1).focal_min(1)

    aois = ee.FeatureCollection([
        ee.Feature(ee.Geometry.LineString(r["line_lonlat"]).buffer(150), {
            "segment_id": r["id"], "segment_name": r["name"],
        }) for r in rivers
    ])
    vectors = closed.reduceToVectors(
        geometry=aois.geometry().bounds(),
        scale=20,
        crs="EPSG:32651",
        geometryType="polygon",
        labelProperty="zone",
        maxPixels=int(1e13),
    ).filterBounds(aois.geometry())
    stats = ee.Image.cat([
        flagged.select(["d_ndti", "d_bsi"]).reduce(ee.Reducer.max()),
        count.rename("flag_scenes"),
    ])

    def enrich(feature):
        area = feature.geometry().transform("EPSG:32651", 1).area(1)
        values = stats.reduceRegion(
            ee.Reducer.first(), feature.geometry(), 20, "EPSG:32651", None, False
        )
        return feature.set(values).set({
            "id": ee.String("GEE-R-").cat(feature.get("zone").format("%05d")),
            "platform": "gee",
            "channel": "river",
            "layer": "river_candidate",
            "area_m2_utm32651": area,
            "area_ha": ee.Number(area).divide(10000),
            "caveat": "河道候选为水体浑浊/岸滩裸化线索；未叠加采砂许可、禁采期与水位，不能单独定性。",
        })

    return vectors.map(enrich).filter(ee.Filter.gte("area_m2_utm32651", 2000))


def main() -> int:
    parser = argparse.ArgumentParser(description="GEE 河道观测日历与采砂候选导出")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--drive-folder", default="yantai-gee")
    parser.add_argument("--start", default="2025-01-01")
    parser.add_argument("--end", default="2026-12-31")
    parser.add_argument("--no-start", action="store_true")
    args = parser.parse_args()

    ee = gee_common.ee_init()
    plan = gee_common.build_plan(args.run_id)
    rivers = plan["aois"]["rivers"]
    bounds = ee.Geometry.Rectangle(
        [min(r["bbox_wgs84"][0] for r in rivers), min(r["bbox_wgs84"][1] for r in rivers),
         max(r["bbox_wgs84"][2] for r in rivers), max(r["bbox_wgs84"][3] for r in rivers)]
    )
    s2 = (ee.ImageCollection(gee_common.COLLECTIONS["s2_sr_harmonized"])
          .filterBounds(bounds).filterDate(args.start, args.end))
    collection = _join_cs(ee, s2).map(lambda img: _indices(ee, _clear(ee, img)))

    calendar = _observation_calendar(ee, plan, collection, rivers)
    candidates = _river_candidates(ee, plan, collection, rivers)

    tasks = [
        ee.batch.Export.table.toDrive(
            collection=calendar,
            description=f"{args.run_id}-river-calendar",
            folder=args.drive_folder,
            fileNamePrefix=f"{args.run_id}/river_observations_rows",
            fileFormat="GeoJSON",
        ),
        ee.batch.Export.table.toDrive(
            collection=candidates,
            description=f"{args.run_id}-river-candidates",
            folder=args.drive_folder,
            fileNamePrefix=f"{args.run_id}/candidates_river",
            fileFormat="GeoJSON",
        ),
    ]
    for task in tasks:
        if not args.no_start:
            task.start()
        print(f"[gee] task={task.id} started={not args.no_start}")
    print("下载后运行 python scripts/yantai_gee_ingest.py --src <下载目录> --run-id", args.run_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())