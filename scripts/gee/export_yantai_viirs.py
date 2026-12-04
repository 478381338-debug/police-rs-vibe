"""GEE 夜光辅助通道（F09）导出。

- 对陆地候选图斑外扩 500 m 采样 VIIRS `avg_rad`；
- 要求 `cf_cvg >= 3`；
- 计算相对上年同月增量，仅作 T 族弱辅助因子，reliability=0.35；
- 缺 `--candidates` 时只导出月度区域序列，不生成候选点位因子。

用法：
  python scripts/gee/export_yantai_viirs.py --run-id gee-20261201-full \
      --candidates users/xxx/yantai_gee_land_candidates
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.gee import gee_common  # noqa: E402


def _monthly(ee, aoi):
    return (ee.ImageCollection(gee_common.COLLECTIONS["viirs_dnb"])
            .filterBounds(aoi)
            .filterDate(gee_common.DATE_WINDOWS["viirs"].split("/")[0],
                        gee_common.DATE_WINDOWS["viirs"].split("/")[1]))


def _yoy_table(ee, aoi, candidates):
    """每个候选取最新可用月份，与上年同月比较；输出一行/候选。"""
    viirs = _monthly(ee, aoi)
    latest = ee.Image(viirs.sort("system:time_start", False).first())
    date = ee.Date(latest.get("system:time_start"))
    prev = viirs.filterDate(
        date.advance(-1, "year"), date.advance(-1, "year").advance(1, "month")
    ).first()
    prev_rad = ee.Image(prev).select("avg_rad")

    def per_feature(feature):
        buffered = feature.geometry().buffer(500)
        current = latest.select("avg_rad").reduceRegion(
            ee.Reducer.mean(), buffered, 500, None, None, True
        ).get("avg_rad")
        previous = prev_rad.reduceRegion(
            ee.Reducer.mean(), buffered, 500, None, None, True
        ).get("avg_rad")
        coverage = latest.select("cf_cvg").reduceRegion(
            ee.Reducer.mean(), buffered, 500, None, None, True
        ).get("cf_cvg")
        current_n = ee.Number(current)
        previous_n = ee.Number(previous)
        delta = current_n.subtract(previous_n)
        return ee.Feature(None, {
            "event_id": feature.get("id"),
            "month": date.format("YYYY-MM"),
            "avg_rad": current_n,
            "prev_avg_rad": previous_n,
            "yoy_delta": delta,
            "yoy_ratio": ee.Algorithms.If(
                previous_n.gt(0), current_n.divide(previous_n), None),
            "cf_cvg": coverage,
            "reliability": gee_common.THRESHOLDS["viirs_reliability"],
            "valid": ee.Number(coverage).gte(gee_common.THRESHOLDS["viirs_cf_cvg_min"]),
        })

    return candidates.map(per_feature)


def main() -> int:
    parser = argparse.ArgumentParser(description="GEE VIIRS 夜光辅助导出")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--drive-folder", default="yantai-gee")
    parser.add_argument("--candidates", required=False,
                        help="GEE FeatureCollection asset id（陆地候选）")
    parser.add_argument("--no-start", action="store_true")
    args = parser.parse_args()

    ee = gee_common.ee_init()
    plan = gee_common.build_plan(args.run_id)
    bbox = plan["aois"]["aois"][0]["bbox_wgs84"]
    xs = [a["bbox_wgs84"] for a in plan["aois"]["aois"]]
    aoi = ee.Geometry.Rectangle([min(b[0] for b in xs), min(b[1] for b in xs),
                                 max(b[2] for b in xs), max(b[3] for b in xs)])
    if args.candidates:
        candidates = ee.FeatureCollection(args.candidates)
        table = _yoy_table(ee, aoi, candidates)
    else:
        # 没有候选资产时只导出月度区域均值，不伪造点位因子。
        viirs = _monthly(ee, aoi)
        table = viirs.map(lambda image: ee.Feature(None, {
            "month": ee.Date(image.get("system:time_start")).format("YYYY-MM"),
            "avg_rad": image.select("avg_rad").reduceRegion(
                ee.Reducer.mean(), aoi, 500, None, None, True).get("avg_rad"),
            "cf_cvg": image.select("cf_cvg").reduceRegion(
                ee.Reducer.mean(), aoi, 500, None, None, True).get("cf_cvg"),
            "note": "仅区域月度序列；候选点位 F09 需 --candidates",
        }))
    task = ee.batch.Export.table.toDrive(
        collection=table,
        description=f"{args.run_id}-viirs-f09",
        folder=args.drive_folder,
        fileNamePrefix=f"{args.run_id}/viirs_f09_rows",
        fileFormat="GeoJSON",
    )
    if not args.no_start:
        task.start()
    print(f"[gee] task={task.id} started={not args.no_start}")
    print("下载后运行 python scripts/yantai_gee_ingest.py --src <下载目录> --run-id", args.run_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())