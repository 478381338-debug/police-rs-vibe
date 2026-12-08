"""排假：用 ESA WorldCover + Dynamic World 剔除农田/建成区候选。

输入 `scripts/yantai_mining_activity_2025_2026.py` 输出的候选 GeoJSON。
对每个候选中心 100 m 缓冲统计：
  - ESA WorldCover 2021 众数（40=农田, 50=建成区 → 直接拒绝）；
  - Dynamic World 2024 均值（crops≥0.45 或 built≥0.35 → 拒绝；bare 记录保留）。

输出 `<stem>_landcover.geojson` + `.summary.json`，保留被拒候选与原因，不暗箱删除。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_filter_landcover.py \
      --candidates data/yantai_2025_v2/mining_activity_2025_mining_belt.geojson
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CROP_OR_BUILT_WC = {40.0, 50.0}
MAX_CROPS = 0.45
MAX_BUILT = 0.35
BATCH = 25


def _gee():
    import ee

    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
    except Exception:  # noqa: BLE001
        pass
    import time

    last = None
    for attempt in range(3):
        try:
            ee.Initialize(project=os.environ["GEE_PROJECT"])
            return ee
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(5 * (attempt + 1))
    raise last


def _sample(ee, features: list[dict]) -> dict[str, dict]:
    fc = ee.FeatureCollection([
        ee.Feature(ee.Geometry.Point(f["properties"]["centroid_lonlat"]).buffer(100),
                   {"id": f["properties"]["event_id"]})
        for f in features
    ])
    wc = ee.Image("ESA/WorldCover/v200/2021").select("Map")
    dw = (ee.ImageCollection("GOOGLE/DYNAMICWORLD/V1")
          .filterDate("2024-01-01", "2024-12-31")
          .filterBounds(fc).select(["bare", "crops", "built"]).median())
    wc_rows = wc.reduceRegions(collection=fc, reducer=ee.Reducer.mode(),
                               scale=10).getInfo()["features"]
    dw_rows = dw.reduceRegions(collection=fc, reducer=ee.Reducer.mean(),
                               scale=10).getInfo()["features"]
    stats: dict[str, dict] = {}
    for row in wc_rows:
        props = row["properties"]
        stats.setdefault(props["id"], {})["wc"] = props.get("mode")
    for row in dw_rows:
        props = row["properties"]
        stats.setdefault(props["id"], {}).update({
            "bare": props.get("bare"), "crops": props.get("crops"),
            "built": props.get("built")})
    return stats


def filter_candidates(path: Path) -> dict:
    doc = json.loads(path.read_text(encoding="utf-8"))
    features = doc.get("features") or []
    ee = _gee()
    stats: dict[str, dict] = {}
    for start in range(0, len(features), BATCH):
        chunk = features[start:start + BATCH]
        stats.update(_sample(ee, chunk))
        print(f"[filter] {min(start + BATCH, len(features))}/{len(features)}", flush=True)

    kept, rejected = [], []
    for feature in features:
        props = feature["properties"]
        s = stats.get(props["event_id"], {})
        wc = s.get("wc")
        crops = s.get("crops")
        built = s.get("built")
        reason = None
        if wc is not None and round(float(wc)) in CROP_OR_BUILT_WC:
            reason = f"WorldCover={int(round(float(wc)))}（农田/建成区）"
        elif crops is not None and float(crops) >= MAX_CROPS:
            reason = f"DynamicWorld crops={float(crops):.2f}≥{MAX_CROPS}"
        elif built is not None and float(built) >= MAX_BUILT:
            reason = f"DynamicWorld built={float(built):.2f}≥{MAX_BUILT}"
        props.update({"worldcover": None if wc is None else int(float(wc)),
                      "dw_bare": None if s.get("bare") is None else round(float(s["bare"]), 3),
                      "dw_crops": None if crops is None else round(float(crops), 3),
                      "dw_built": None if built is None else round(float(built), 3)})
        if reason:
            props["reject_reason"] = reason
            rejected.append(feature)
        else:
            kept.append(feature)

    kept.sort(key=lambda f: -float(f["properties"].get("area_ha") or 0))
    out = path.with_name(path.stem + "_landcover.geojson")
    out.write_text(json.dumps({"type": "FeatureCollection", "name": out.stem,
                               "features": kept}, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    rej = path.with_name(path.stem + "_rejected.geojson")
    rej.write_text(json.dumps({"type": "FeatureCollection", "name": rej.stem,
                               "features": rejected}, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "input": path.name, "input_features": len(features),
        "kept": len(kept), "rejected": len(rejected),
        "reject_reasons": {
            "worldcover_crop_or_built": sum(
                1 for f in rejected
                if str(f["properties"].get("reject_reason", "")).startswith("WorldCover")),
            "dw_crops": sum(1 for f in rejected
                            if "crops" in str(f["properties"].get("reject_reason", ""))),
            "dw_built": sum(1 for f in rejected
                            if "built" in str(f["properties"].get("reject_reason", ""))),
        },
        "out": out.name, "rejected_out": rej.name,
    }
    out.with_suffix(".summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidates",
                        default="data/yantai_2025_v2/mining_activity_2025_mining_belt.geojson")
    args = parser.parse_args()
    print(json.dumps(filter_candidates(ROOT / args.candidates),
                     ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()