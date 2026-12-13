"""B6 溯源审计：逐条核对陆地有效比例与河道环境/基线缺失来源。

只读现有发布包、L1 槽位候选和本地气象缓存，不写库、不发布。
输出 JSON：每条事件的来源候选、有效比例取值/缺失原因、降雨与水位可用性。

用法：
  python scripts/audit_b6_traceability.py --release data/yantai_releases/yt-nrt-20261207-125935-layers-7642 \
      --out outputs/比赛方案/优化验收/20261212-ict/B6/traceability.json
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from shapely.geometry import Point, shape
from shapely.ops import transform as shp_transform
from pyproj import Transformer

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PROJ = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)


def _utm(lonlat):
    return shp_transform(PROJ.transform, Point(lonlat[0], lonlat[1]))


def _load_l1_candidates(release_dir: Path) -> tuple[list[dict], list[dict], str | None]:
    manifest = json.loads((release_dir / "manifest.json").read_text(encoding="utf-8"))
    slot = (manifest.get("slot_snapshot") or {}).get("L1_optical_change") or {}
    version = slot.get("version")
    if not version:
        return [], [], None
    base = ROOT / "data" / "yantai_layers" / "L1_optical_change" / version
    land = river = []
    for name, target in (("candidates_land.geojson", land),
                         ("candidates_river.geojson", river)):
        path = base / name
        if path.is_file():
            target.extend(json.loads(path.read_text(encoding="utf-8"))
                          .get("features") or [])
    return land, river, version


def _nearest(candidates: list[dict], center: list[float] | None,
             max_m: float = 150.0) -> tuple[dict | None, float | None]:
    if not center:
        return None, None
    point = _utm(center)
    best = None
    for feature in candidates:
        geometry = feature.get("geometry")
        if not geometry:
            continue
        try:
            dist = shape(geometry).distance(point)
        except Exception:  # noqa: BLE001
            continue
        if best is None or dist < best[0]:
            best = (dist, feature)
    if best and best[0] <= max_m:
        return best[1], round(float(best[0]), 2)
    return None, None


def _land_row(event: dict, candidates: list[dict]) -> dict:
    feature, distance = _nearest(candidates, event.get("center_lonlat"))
    props = (feature or {}).get("properties") or {}
    quality = event.get("quality") or {}
    ratio = quality.get("valid_ratio")
    status = props.get("valid_frac_status") or props.get("valid_dates_count_status")
    reason = props.get("valid_frac_reason")
    if ratio is not None:
        resolution = "value_present"
    elif props and (status or reason or props.get("valid_dates_count") is not None):
        resolution = "explicit_missing_reason"
    elif props:
        resolution = "source_missing_fields"
    else:
        resolution = "source_not_found"
    return {
        "event_id": event.get("id"),
        "domain": event.get("domain"),
        "valid_ratio": ratio,
        "valid_ratio_status": quality.get("valid_ratio_status"),
        "valid_dates_count": props.get("valid_dates_count"),
        "valid_dates_count_status": props.get("valid_dates_count_status"),
        "valid_frac": props.get("valid_frac"),
        "valid_frac_denominator": props.get("valid_frac_denominator"),
        "source_candidate": props.get("id"),
        "source_distance_m": distance,
        "source_scene_ids": (event.get("images") or {}).get("scene_ids"),
        "resolution": resolution,
        "reason": reason or (event.get("images") or {}).get("gap_reason"),
    }


def _river_row(event: dict, candidates: list[dict]) -> dict:
    feature = None
    for candidate in candidates:
        if candidate.get("properties", {}).get("id") == event.get("id"):
            feature = candidate
            break
    props = (feature or {}).get("properties") or {}
    quality = event.get("quality") or {}
    env = event.get("environment") or {}
    aoi = props.get("aoi")
    from mining_watch import environment_gates

    gate = environment_gates.gates(aoi, event.get("observed_at")) if aoi else \
        {"available": False, "reason": "候选无 AOI 键，无法定位气象缓存"}
    river = gate.get("river") or {}
    hydro = gate.get("hydrology") or (river.get("discharge") or {})
    return {
        "event_id": event.get("id"),
        "aoi": aoi,
        "segment_id": props.get("segment_id"),
        "baseline_insufficient": quality.get("baseline_insufficient"),
        "baseline_insufficient_source": (
            "candidate_props" if props.get("baseline_insufficient") is not None
            else "not_provided_by_candidate"),
        "valid_ratio": quality.get("valid_ratio"),
        "valid_frac_source": props.get("valid_frac"),
        "rain_available": river.get("rain_7d_mm") is not None,
        "rain_7d_mm": river.get("rain_7d_mm"),
        "wind_ms": river.get("wind_ms"),
        "discharge_available": bool(hydro.get("available")),
        "discharge_m3s": hydro.get("discharge_m3s"),
        "discharge_percentile": hydro.get("discharge_percentile"),
        "discharge_source": hydro.get("provider"),
        "environment_available": bool(gate.get("available")),
        "environment_reason": gate.get("reason") or (
            None if gate.get("available") else env.get("reason")),
        "water_level_available": bool(hydro.get("water_level_available")),
        "water_level_reason": hydro.get("water_level_reason")
        or "项目未接入水位站日值；不补 0",
    }


def audit(release_dir: Path) -> dict:
    events_doc = json.loads((release_dir / "events_snapshot.json")
                            .read_text(encoding="utf-8"))
    items = events_doc.get("items") or []
    land_candidates, river_candidates, slot_version = _load_l1_candidates(release_dir)
    land = [_land_row(e, land_candidates) for e in items if e.get("domain") == "mining"]
    river = [_river_row(e, river_candidates) for e in items if e.get("domain") == "river"]
    return {
        "release": release_dir.name,
        "l1_slot_version": slot_version,
        "land": {
            "count": len(land),
            "resolution": dict(Counter(row["resolution"] for row in land)),
            "value_present": sum(row["valid_ratio"] is not None for row in land),
            "items": land,
        },
        "river": {
            "count": len(river),
            "baseline_insufficient": dict(Counter(
                str(row["baseline_insufficient"]) for row in river)),
            "rain_available": sum(row["rain_available"] for row in river),
            "discharge_available": sum(row["discharge_available"] for row in river),
            "environment_available": sum(row["environment_available"] for row in river),
            "water_level_available": sum(row["water_level_available"] for row in river),
            "items": river,
        },
        "note": ("只核对来源与缺失原因，不补造有效比例、降雨或水位；"
                 "缺真实值保持 null。"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="B6 有效比例与河道输入溯源审计")
    parser.add_argument("--release", required=True, type=Path)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    report = audit(args.release)
    text = json.dumps(report, ensure_ascii=False, indent=1)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("release", "l1_slot_version")},
                     ensure_ascii=False))
    print("land:", report["land"]["count"], report["land"]["resolution"],
          "value_present:", report["land"]["value_present"])
    print("river:", report["river"]["count"],
          "env_available:", report["river"]["environment_available"],
          "rain_available:", report["river"]["rain_available"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
