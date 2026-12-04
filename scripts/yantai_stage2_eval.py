"""Stage 2 定量验收：A_control 误报下降 / NRT 冗余压缩 / KNOWN_SITES Top-K 召回。

输入两次同目标期运行的候选（same_date_baseline 与 harmonic_baseline），
自动读取 events_snapshot.json 或 candidates.geojson。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_stage2_eval.py \
      --baseline-run data/yantai_releases/yt-nrt-20261204-112558-baseline \
      --harmonic-run data/yantai_releases/<harmonic 运行目录> \
      --out data/yantai_stage2/20261204
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# A_control：招远北部农田负对照
A_CONTROL_BBOX = (120.06, 37.40, 120.13, 37.47)
KNOWN_SITES = [
    {"id": "YT-007", "lon": 120.23434, "lat": 37.13838},
    {"id": "B-quarry-1", "lon": 120.30465, "lat": 37.11278},
    {"id": "B-quarry-2", "lon": 120.33115, "lat": 37.11626},
]
SCORE_KEYS = ("rule_score", "score", "rank_score_continuous", "evidence_score", "priority")


def _load_items(run: Path) -> list[dict]:
    for name in ("events_snapshot.json", "candidates.geojson"):
        path = run / name
        if not path.is_file():
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            items = data.get("items")
            if items is None:
                items = data.get("features") or []
        else:
            items = data
        out = []
        for feature in items:
            if not isinstance(feature, dict):
                continue
            props = feature.get("properties") if feature.get("type") == "Feature" else feature
            props = dict(props or {})
            geometry = feature.get("geometry")
            out.append({**props, "_geometry": geometry})
        return out
    raise SystemExit(f"{run} 下找不到 events_snapshot.json 或 candidates.geojson")


def _centroid(item: dict) -> tuple[float, float] | None:
    for key in ("center_lonlat", "centroid_lonlat"):
        value = item.get(key)
        if isinstance(value, (list, tuple)) and len(value) >= 2:
            try:
                return float(value[0]), float(value[1])
            except (TypeError, ValueError):
                pass
    geometry = item.get("_geometry") or item.get("geometry")
    if not geometry:
        return None
    coords = geometry.get("coordinates")
    while isinstance(coords, (list, tuple)) and coords and isinstance(coords[0], (list, tuple)):
        coords = coords[0]
    try:
        x, y = float(coords[0]), float(coords[1])
    except (TypeError, ValueError, IndexError):
        return None
    if abs(x) <= 180 and abs(y) <= 90:
        return x, y
    try:
        from pyproj import Transformer

        transformer = Transformer.from_crs("EPSG:32651", "EPSG:4326", always_xy=True)
        return transformer.transform(x, y)
    except Exception:  # noqa: BLE001
        return None


def _area_ha(item: dict) -> float:
    value = item.get("area_ha")
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _score(item: dict) -> float:
    for key in SCORE_KEYS:
        value = item.get(key)
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return 0.0


def _haversine_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    radius = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def _in_control(item: dict) -> bool:
    center = _centroid(item)
    if center is None:
        return False
    lon, lat = center
    west, south, east, north = A_CONTROL_BBOX
    return west <= lon <= east and south <= lat <= north


def _is_mining(item: dict) -> bool:
    """陆地采矿候选；河道三目标候选单列，不混入误报/冗余指标。"""
    domain = str(item.get("domain") or "").lower()
    if domain == "river":
        return False
    if domain == "mining":
        return True
    str_id = str(item.get("id") or "")
    return not str_id.startswith("RIV-")


def _summarize(items: list[dict]) -> dict:
    mining = [item for item in items if _is_mining(item)]
    river = [item for item in items if not _is_mining(item)]
    control = [item for item in mining if _in_control(item)]
    business = [item for item in mining if not _in_control(item)]
    return {
        "total_count": len(items),
        "total_area_ha": round(sum(_area_ha(item) for item in items), 4),
        "mining_count": len(mining),
        "mining_area_ha": round(sum(_area_ha(item) for item in mining), 4),
        "river_count": len(river),
        "river_area_ha": round(sum(_area_ha(item) for item in river), 4),
        "a_control_count": len(control),
        "a_control_area_ha": round(sum(_area_ha(item) for item in control), 4),
        "business_count": len(business),
        "business_area_ha": round(sum(_area_ha(item) for item in business), 4),
        "detectors": _count_detectors(items),
    }


def _count_detectors(items: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        quality = item.get("quality") or {}
        detector = quality.get("detector") if isinstance(quality, dict) else None
        key = str(detector or "unknown")
        counts[key] = counts.get(key, 0) + 1
    return counts


def _reduction(before: float, after: float) -> float | None:
    if before <= 0:
        return None
    return round((before - after) / before, 4)


def _topk_recall(items: list[dict], k: int, radius_m: float) -> dict:
    mining = [item for item in items if _is_mining(item)]
    ranked = sorted(mining, key=_score, reverse=True)[:k]
    matches = []
    for site in KNOWN_SITES:
        best = None
        for rank, item in enumerate(ranked, start=1):
            center = _centroid(item)
            if center is None:
                continue
            distance = _haversine_m(center[0], center[1], site["lon"], site["lat"])
            if best is None or distance < best["distance_m"]:
                best = {"rank": rank, "id": item.get("id"), "distance_m": round(distance, 1),
                        "score": _score(item)}
        matches.append({
            "site": site["id"],
            "recalled": bool(best and best["distance_m"] <= radius_m),
            "best": best,
        })
    return {
        "k": k,
        "radius_m": radius_m,
        "recalled": sum(1 for match in matches if match["recalled"]),
        "total": len(matches),
        "sites": matches,
        "top_ids": [item.get("id") for item in ranked],
    }


def evaluate(baseline: list[dict], harmonic: list[dict], k: int, radius_m: float) -> dict:
    base_summary = _summarize(baseline)
    harm_summary = _summarize(harmonic)
    control_reduction = {
        "count": _reduction(base_summary["a_control_count"], harm_summary["a_control_count"]),
        "area": _reduction(base_summary["a_control_area_ha"],
                           harm_summary["a_control_area_ha"]),
    }
    redundancy = {
        "count": _reduction(base_summary["business_count"], harm_summary["business_count"]),
        "area": _reduction(base_summary["business_area_ha"],
                           harm_summary["business_area_ha"]),
    }
    recall = _topk_recall(harmonic, k, radius_m)
    checks = {
        "a_control_reduction_50_70pct": {
            "value": control_reduction,
            "pass": (control_reduction["area"] is not None
                     and 0.50 <= control_reduction["area"] <= 0.70),
        },
        "nrt_redundancy_ge_60pct": {
            "value": redundancy,
            "pass": (redundancy["area"] is not None and redundancy["area"] >= 0.60),
        },
        "known_sites_topk_recall_100pct": {
            "value": recall,
            "pass": recall["recalled"] == recall["total"],
        },
    }
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "a_control_bbox": list(A_CONTROL_BBOX),
        "baseline": base_summary,
        "harmonic": harm_summary,
        "checks": checks,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 2 定量验收")
    parser.add_argument("--baseline-run", type=Path, required=True)
    parser.add_argument("--harmonic-run", type=Path, required=True)
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--match-radius-m", type=float, default=500.0)
    parser.add_argument("--out", type=Path,
                        default=ROOT / "data" / "yantai_stage2" / "latest")
    args = parser.parse_args()

    baseline = _load_items(args.baseline_run)
    harmonic = _load_items(args.harmonic_run)
    report = evaluate(baseline, harmonic, args.top_k, args.match_radius_m)
    report["inputs"] = {
        "baseline_run": str(args.baseline_run),
        "harmonic_run": str(args.harmonic_run),
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())