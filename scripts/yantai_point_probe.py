"""坐标级漏检探针：反查某点在每个检测环节的数值与首阻断关口。

解决“漏检不可归因”（方案 §2.4）：输入任意已知/外业坐标与批次缓存，输出
逐期有效观测、异常命中、同像元复现状态、水体/地类/地形/邻接筛查结果，并给出
“首阻断环节”与“可观测性判定（真漏检 vs 观测盲区）”。

用法：
  python scripts/yantai_point_probe.py --lon 120.3124 --lat 37.1326 \
      --cache data/yantai_open_cache/mining_belt
  python scripts/yantai_point_probe.py --lon ... --lat ... --cache ... \
      --json outputs/probe.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
from rasterio.warp import transform as warp_transform
from scipy import ndimage

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch.quarry_watch import Detector, Settings, _mean, _persistent_mask  # noqa: E402


def _px(transform, lon: float, lat: float) -> tuple[int, int]:
    x, y = warp_transform("EPSG:4326", "EPSG:32651", [lon], [lat])
    col, row = ~transform * (x[0], y[0])
    return int(row), int(col)


def probe(cache: Path, lon: float, lat: float, *,
          settings: Settings | None = None) -> dict:
    detector = Detector(cache_dir=Path(cache), settings=settings or Settings())
    s = detector.settings

    # B1：与检测器共用同一份按日输入（as_of 截断、适用矿面版本、来源场景）。
    state = detector.daily_states()
    base = state["base"]
    row, col = _px(detector.transform, lon, lat)
    height, width = detector.shape
    inside = 0 <= row < height and 0 <= col < width
    result: dict = {
        "cache": str(cache),
        "lon": lon, "lat": lat,
        "row": row, "col": col,
        "inside_grid": inside,
        "settings": s.to_dict(),
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "series": [],
        "baseline": {},
        "gates": {},
        "first_blocking_stage": None,
        "observability": None,
        "data_status": state["status"],
        "data_status_reasons": state["reasons"],
    }
    if not inside:
        result["first_blocking_stage"] = "outside_grid"
        result["observability"] = "不可观测（坐标在缓存网格外）"
        return result
    if base is None:
        result["first_blocking_stage"] = "no_baseline"
        result["observability"] = "不可观测（截止前无基线年观测）"
        return result
    r, c = slice(row, row + 1), slice(col, col + 1)
    result["baseline"] = {
        "albedo": _mean(base["albedo"][r, c]),
        "ndvi": _mean(base["ndvi"][r, c]),
        "bsi": _mean(base["bsi"][r, c]),
        "water_freq": _mean(base["water_freq"][r, c]),
        "bare_years": int(base["bare_years"][r, c].max()),
        "in_core": bool(base["core"][r, c].any()),
        "baseline_last_date": base["last_date"],
    }
    hits, misses, valids, dates = [], [], [], []
    last_near_core = None
    for day in state["days"]:
        cand = day["candidate"]
        date = str(day["date"])
        valid = bool(cand["valid"][r, c].any())
        hit = bool(cand["mask"][r, c].any())
        dates.append(date)
        valids.append(valid)
        hits.append(hit)
        misses.append(valid and not hit)
        last_near_core = bool(day["core"][r, c].any())
        result["series"].append({
            "date": date,
            "scene_ids": cand.get("scene_ids"),
            "valid": valid,
            "alarm": hit,
            "strip": bool(cand["strip"][r, c].any()),
            "bare": bool(cand["bare"][r, c].any()),
            "albedo": _mean(cand["obs"]["albedo"][r, c]),
            "ndvi": _mean(cand["obs"]["ndvi"][r, c]),
            "bsi": _mean(cand["obs"]["bsi"][r, c]),
            "mndwi": _mean(cand["obs"]["mndwi"][r, c]),
            "water": bool(cand["obs"]["water"][r, c].any()),
            "core_version": day.get("core_version"),
            "rolling_years": day.get("rolling_years"),
        })
    result["baseline"]["near_core"] = last_near_core
    valid_count = int(sum(valids))
    hit_count = int(sum(hits))
    s0 = detector.settings
    if valid_count < 3:
        result["gates"]["valid_observations"] = {
            "ok": False, "count": valid_count, "required": 3}
    else:
        result["gates"]["valid_observations"] = {"ok": True, "count": valid_count}
    if hit_count < 2:
        result["gates"]["independent_hits"] = {
            "ok": False, "count": hit_count, "required": 2}
    else:
        result["gates"]["independent_hits"] = {"ok": True, "count": hit_count}
    confirmed = _persistent_mask(
        [(d, np.array([[h]])) for d, h in zip(dates, hits)],
        s0.confirm_span_days, s0.max_confirm_window_days,
        s0.recovery_observations,
        valid_masks=[np.array([[v]]) for v in valids])
    result["gates"]["persistent_state_machine"] = {
        "ok": bool(confirmed.any()),
        "note": "命中需落在确认窗口内且未被两次有效观测恢复重置",
    }
    slope, tpi = detector._terrain()
    worldcover = detector._worldcover()
    result["gates"]["terrain"] = {
        "ok": None if not np.isfinite(slope[r, c]).any() else (
            float(np.nanmean(slope[r, c])) >= s0.slope_min_deg
            or float(np.nanmean(np.abs(tpi[r, c]))) >= s0.tpi_min_abs),
        "slope_deg": _mean(slope[r, c]),
        "tpi_abs_m": _mean(np.abs(tpi[r, c])),
    }
    wc = int(worldcover[r, c].max()) if worldcover.size else 0
    result["gates"]["landcover"] = {
        "ok": wc not in (40, 50, 80),
        "worldcover": wc,
        "note": "40 耕地 / 50 建设 / 80 水体 会被排除；60 裸地放行",
    }
    core_dist = float(ndimage.distance_transform_edt(~base["core"])[r, c].max()) \
        * s0.pixel_m
    result["gates"]["quarry_context"] = {
        "ok": bool(last_near_core) and core_dist <= s0.core_buffer_m,
        "core_min_dist_m": round(core_dist, 1),
        "note": "点级只判距离；事件级还需边界邻接 ≥0.15",
    }
    stage_order = [
        ("outside_grid", result["gates"].get("observability", {"ok": True})),
        ("valid_observations", result["gates"]["valid_observations"]),
        ("independent_hits", result["gates"]["independent_hits"]),
        ("persistent_state_machine", result["gates"]["persistent_state_machine"]),
        ("terrain", result["gates"]["terrain"]),
        ("landcover", result["gates"]["landcover"]),
        ("quarry_context", result["gates"]["quarry_context"]),
    ]
    for name, gate in stage_order:
        if gate.get("ok") is False:
            result["first_blocking_stage"] = name
            break
    if valid_count < 2:
        result["observability"] = "观测盲区（有效成像不足，不能判定算法漏检）"
    elif result["first_blocking_stage"] is None:
        result["observability"] = "点级全环节通过（若仍漏报，查最小面积/连通域层面）"
    else:
        result["observability"] = f"真漏检路径：首阻断 {result['first_blocking_stage']}"
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="烟台坐标级漏检探针")
    parser.add_argument("--lon", type=float, required=True)
    parser.add_argument("--lat", type=float, required=True)
    parser.add_argument("--cache", type=Path,
                        default=ROOT / "data" / "yantai_open_cache" / "mining_belt")
    parser.add_argument("--json", type=Path, default=None)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()
    result = probe(args.cache, args.lon, args.lat)
    text = json.dumps(result, ensure_ascii=False, indent=1)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(text + "\n", encoding="utf-8")
    if not args.quiet:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())