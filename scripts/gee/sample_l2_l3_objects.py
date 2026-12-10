"""GEE 对象级 L2 Dynamic World / L3 AlphaEarth 采样（不依赖 Drive 导出）。

对当前激活 L1 的陆地候选逐面 ``reduceRegions``，按候选 ``id`` 汇总成
``dw_lulc_summary.json`` 与 ``embedding_scores.json``，可直接写入 L2/L3 槽位。
配额受限模式下 32 个 1 ha 级多边形可在 20 s 内一次取回；大 AOI 请分批。

用法：
  .venv\\Scripts\\python.exe scripts\\gee\\sample_l2_l3_objects.py --dry-run
  .venv\\Scripts\\python.exe scripts\\gee\\sample_l2_l3_objects.py --write-slots
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config, yantai_layers  # noqa: E402
from mining_watch import multisource  # noqa: E402
from scripts.gee import export_yantai_object_layers as obj  # noqa: E402
from scripts.gee import gee_common  # noqa: E402

DW_FIELDS = ("dw_crops_p50", "dw_bare_p50", "dw_trees_p50", "dw_built_p50",
             "dw_crops_max", "dw_recovery", "dw_water_p50", "dw_water_max",
             "dw_base_water_p50", "dw_flooded_veg_p50")
# 保留 64 维向量，供 mining_watch.ae_prototypes 构建矿业/难负原型；
# 只保存归一化前的均值向量即可，体积为每个对象 64 个浮点数。
AE_FIELDS = ("ae_cosine_dist",) + tuple(f"ae_{index:02d}" for index in range(64))


def _active_land_candidates() -> tuple[Path, Path]:
    entry = yantai_layers.active_entry("L1_optical_change")
    if not entry:
        raise SystemExit("L1_optical_change 未激活，先导入光学候选")
    directory = Path(entry["directory"])
    return directory, directory / "candidates_land.geojson"


def _to_wgs84(features: list[dict]) -> list[dict]:
    from rasterio.warp import transform_geom

    out = []
    for feature in features:
        geometry = feature.get("geometry")
        if not geometry:
            continue
        coords = str(geometry.get("coordinates"))
        try:
            projected = float(coords.replace("[", " ").replace("]", " ").split(",")[0]) > 180
        except (ValueError, IndexError):
            projected = False
        if projected:
            geometry = transform_geom("EPSG:32651", "EPSG:4326", geometry)
        out.append({"type": "Feature", "geometry": geometry,
                    "properties": feature.get("properties") or {}})
    return out


def _by_id(info: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for feature in info.get("features") or []:
        props = feature.get("properties") or {}
        event_id = str(props.get("id") or props.get("event_id") or "")
        if event_id:
            out[event_id] = props
    return out


def _slot_payload(items: dict[str, dict], note: str) -> dict:
    return {
        "items": items,
        "generated_at": date.today().isoformat(),
        "source": "gee_object_reduce",
        "note": note,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="GEE 对象级 L2/L3 采样入槽")
    parser.add_argument("--candidates", type=Path, default=None)
    parser.add_argument("--target-start", default="2025-01-01")
    parser.add_argument("--target-end", default=None)
    parser.add_argument("--baseline-start", default="2022-01-01")
    parser.add_argument("--baseline-end", default="2024-12-31")
    parser.add_argument("--ae-base-year", type=int, default=2024)
    parser.add_argument("--ae-target-year", type=int, default=2025)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--write-slots", action="store_true")
    args = parser.parse_args()

    directory, default_path = _active_land_candidates()
    path = args.candidates or default_path
    data = multisource.read_json(path, {})
    features = data.get("features") or []
    if args.limit:
        features = features[:args.limit]
    if not features:
        raise SystemExit(f"{path} 没有陆地候选")
    manifest = multisource.read_json(directory / "manifest.json", {})
    target_end = args.target_end or str(manifest.get("data_date") or "")[:10] \
        or date.today().isoformat()

    ee = gee_common.ee_init()
    fc = ee.FeatureCollection(_to_wgs84(features))
    region = fc.geometry()
    print(f"[gee] 陆地候选 {len(features)} 个：{path}")

    dw = obj.add_dynamic_world(
        ee, fc, region, (args.target_start, target_end),
        (args.baseline_start, args.baseline_end)).getInfo()
    ae = obj.add_alphaearth(
        ee, fc, region, args.ae_base_year, args.ae_target_year).getInfo()

    dw_items = {
        event_id: {field: props.get(field) for field in DW_FIELDS
                   if props.get(field) is not None}
        for event_id, props in _by_id(dw).items()
    }
    ae_items = {
        event_id: {field: props.get(field) for field in AE_FIELDS
                   if props.get(field) is not None}
        for event_id, props in _by_id(ae).items()
    }
    dw_items = {key: value for key, value in dw_items.items() if value}
    ae_items = {key: value for key, value in ae_items.items() if value}
    missing = [str((f.get("properties") or {}).get("id")) for f in features
               if str((f.get("properties") or {}).get("id")) not in dw_items]
    print(json.dumps({
        "l2_items": len(dw_items), "l3_items": len(ae_items),
        "missing_ids": missing[:10], "target_end": target_end,
    }, ensure_ascii=False))

    if args.dry_run or not args.write_slots:
        print("[dry-run] 未写入槽位；加 --write-slots 入槽")
        return 0

    with tempfile.TemporaryDirectory(dir=ROOT / ".tmp") as td:
        tmp = Path(td)
        l2_path = tmp / "dw_lulc_summary.json"
        l3_path = tmp / "embedding_scores.json"
        l2_path.write_text(json.dumps(_slot_payload(
            dw_items, "Dynamic World 对象中位数，只做软降权，不硬删除；缺失不补 0。"),
            ensure_ascii=False, indent=1), encoding="utf-8")
        l3_path.write_text(json.dumps(_slot_payload(
            ae_items, "AlphaEarth 年度嵌入距离，只作辅助排序；缺失不补 0。"),
            ensure_ascii=False, indent=1), encoding="utf-8")
        limitations = [
            "对象级 reduceRegions 只代表所给时间窗与候选多边形，不等于连续监测。",
            "Dynamic World/AlphaEarth 只做软降权与辅助排序，不硬删除。",
            "缺失写 null，不补 0。",
        ]
        l2 = yantai_layers.write_version(
            "L2_dynamic_lulc", {"dw_lulc_summary.json": l2_path},
            manifest={"source": "gee", "data_date": target_end,
                      "limitations": limitations,
                      "sampling": "reduceRegions median, scale=30 m"},
            source="gee", data_date=target_end)
        l3 = yantai_layers.write_version(
            "L3_alphaearth_emb", {"embedding_scores.json": l3_path},
            manifest={"source": "gee", "data_date": target_end,
                      "limitations": limitations,
                      "sampling": "reduceRegions mean, scale=10 m"},
            source="gee", data_date=target_end)
    print(json.dumps({"l2_version": l2["version"], "l3_version": l3["version"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())