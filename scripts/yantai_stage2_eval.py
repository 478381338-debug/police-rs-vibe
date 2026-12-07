"""Stage 2 定量验收：A_control 误报下降 / NRT 冗余压缩 / KNOWN_SITES Top-K 召回。

口径（2026-12 修正）：
  - A_control 归属优先看候选 `aoi` 字段，缺失才回退 bbox，避免越界图斑误归类；
  - 误报降幅拆成 全量 / 抑制层 / mine_candidate 净层，面积与图斑数分开；
  - 验收改单边下限：A_control 面积降 ≥0.50 且 图斑降 ≥0.30；
    业务区 mine_candidate 净面积降或总面积降 ≥0.60；
  - 物理合法性门禁：|ΔBSI|、|ΔNDVI| 不得超过 2.0；
  - valid_ratio <0.80 的 AOI 单列 degraded，不计入主验收；
  - Top-K 排序加入连续物理次级分打破并列，并同时输出 all_rank/topk_rank；
  - 单日无 2025 活动窗口的已知点标 not_applicable，不混记为 0/3。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_stage2_eval.py \
      --baseline-run data/yantai_stage2/2025-01-10/same-date \
      --harmonic-run data/yantai_stage2/2025-01-10/harmonic \
      --out data/yantai_stage2/2025-01-10/report \
      [--activity data/yantai_stage2/known_sites_activity.json]
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date, datetime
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
SUPPRESSED_LAYERS = {"farmland_management", "greenhouse_clearing", "other_bare"}


def _read_features(path: Path) -> list[dict]:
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
        if not props.get("id"):
            props["id"] = f"{props.get('source') or 'cand'}-{len(out) + 1}"
        out.append({**props, "_geometry": geometry})
    return out


def _load_items(run: Path) -> list[dict]:
    """合并候选与事件：候选提供 layer/ΔBSI，事件提供 rule_score/等级。

    events_snapshot 是发布事件，不含 layer/delta_bsi；candidates.geojson 才有
    物理量与抑制层。只读其中一个会让 layer 拆分和物理门禁失效。
    run 也可以是单个 GeoJSON 文件（全年/多景轨道直接评测）。
    """
    if run.is_file():
        return _read_features(run)
    candidates: list[dict] = []
    events: list[dict] = []
    found = False
    for name in ("candidates.geojson", "events_snapshot.json"):
        path = run / name
        if not path.is_file():
            continue
        found = True
        rows = _read_features(path)
        if name.startswith("candidates"):
            candidates = rows
        else:
            events = rows
    if not found:
        raise SystemExit(f"{run} 下找不到 events_snapshot.json 或 candidates.geojson")
    by_id: dict[str, dict] = {}
    order: list[str] = []
    for row in candidates:
        key = str(row.get("id") or f"cand-{len(order)}")
        by_id[key] = dict(row)
        order.append(key)
    for row in events:
        key = str(row.get("id") or f"event-{len(order)}")
        if key in by_id:
            by_id[key].update({k: v for k, v in row.items() if v is not None})
        else:
            by_id[key] = dict(row)
            order.append(key)
    return [by_id[key] for key in order]


def _load_observations(run: Path) -> list[dict]:
    if run.is_file():
        return []
    path = run / "observations.json"
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data
    return data.get("items") or data.get("segments") or []


def _valid_ratios(observations: list[dict]) -> dict[str, float]:
    out: dict[str, float] = {}
    for obs in observations:
        if not isinstance(obs, dict):
            continue
        aoi = str(obs.get("aoi") or obs.get("id") or "")
        if not aoi:
            continue
        value = obs.get("valid_ratio_land")
        if value is None:
            value = obs.get("valid_ratio")
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        if value == value:
            out[aoi] = round(value, 4)
    return out


def _valid_ratios_all(observations: list[dict]) -> dict[str, float]:
    out: dict[str, float] = {}
    for obs in observations:
        if not isinstance(obs, dict):
            continue
        aoi = str(obs.get("aoi") or obs.get("id") or "")
        value = obs.get("valid_ratio_all")
        if value is None:
            value = obs.get("valid_ratio")
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        if aoi and value == value:
            out[aoi] = round(value, 4)
    return out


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
        value = float(value)
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) else 0.0


def _score(item: dict) -> float:
    for key in SCORE_KEYS:
        value = item.get(key)
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            return value
    return 0.0


def _haversine_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    radius = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def _utm_transformer():
    from pyproj import Transformer

    return Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)


def _boundary_distance_m(item: dict, site: dict) -> float | None:
    """点到候选多边形外边界的最短距离；点在多边形内时为 0.0 m。"""
    geometry = item.get("_geometry") or item.get("geometry")
    if not geometry:
        return None
    try:
        from pyproj import Transformer  # noqa: F401
        from shapely.geometry import Point, shape
        from shapely.ops import transform as shp_transform

        transformer = _utm_transformer()
        geom = shape(geometry)
        if geom.is_empty:
            return None
        if not geom.is_valid:
            geom = geom.buffer(0)
        coords = geometry.get("coordinates") if isinstance(geometry, dict) else None
        while isinstance(coords, (list, tuple)) and coords and isinstance(
                coords[0], (list, tuple)):
            coords = coords[0]
        try:
            already_utm = (coords is not None
                           and (abs(float(coords[0])) > 180
                                or abs(float(coords[1])) > 90))
        except (TypeError, ValueError, IndexError):
            already_utm = False
        geom_utm = geom if already_utm else shp_transform(
            transformer.transform, geom)
        point = Point(*transformer.transform(site["lon"], site["lat"]))
        if geom_utm.covers(point):
            return 0.0
        return float(geom_utm.boundary.distance(point))
    except Exception:
        return None


def _in_control(item: dict) -> bool:
    aoi = str(item.get("aoi") or "")
    if aoi:
        return aoi == "A_control"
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


def _layer_of(item: dict) -> str:
    return str(item.get("layer") or "mine_candidate")


def _track_summary(items: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for item in items:
        track = str(item.get("track") or "nrt_new")
        entry = out.setdefault(track, {"count": 0, "area_ha": 0.0})
        entry["count"] += 1
        entry["area_ha"] = round(entry["area_ha"] + _area_ha(item), 4)
    return out


def _track_reduction(before: dict, after: dict) -> dict:
    keys = sorted(set(before) | set(after))
    out = {}
    for key in keys:
        b = before.get(key) or {"count": 0, "area_ha": 0.0}
        a = after.get(key) or {"count": 0, "area_ha": 0.0}
        out[key] = {
            "before": b,
            "after": a,
            "count": _reduction(b["count"], a["count"]),
            "area": _reduction(b["area_ha"], a["area_ha"]),
        }
    return out


def _summarize(items: list[dict], allowed_aois: set[str] | None = None) -> dict:
    if allowed_aois is not None:
        items = [item for item in items
                 if not item.get("aoi") or str(item.get("aoi")) in allowed_aois]
    mining = [item for item in items if _is_mining(item)]
    river = [item for item in items if not _is_mining(item)]
    control = [item for item in mining if _in_control(item)]
    business = [item for item in mining if not _in_control(item)]
    layers: dict[str, dict] = {}
    for item in mining:
        layer = _layer_of(item)
        entry = layers.setdefault(layer, {"count": 0, "area_ha": 0.0})
        entry["count"] += 1
        entry["area_ha"] = round(entry["area_ha"] + _area_ha(item), 4)
    net = [item for item in mining if _layer_of(item) == "mine_candidate"]
    suppressed = [item for item in mining if _layer_of(item) in SUPPRESSED_LAYERS]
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
        "net_mine_count": len(net),
        "net_mine_area_ha": round(sum(_area_ha(item) for item in net), 4),
        "suppressed_count": len(suppressed),
        "suppressed_area_ha": round(sum(_area_ha(item) for item in suppressed), 4),
        "layers": layers,
        "tracks": _track_summary(mining),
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


def _zero_aware_reduction(before: float, after: float) -> float | None:
    """负对照基线为 0：0→0 视为 100% 避免误报；0→>0 无法算降幅。"""
    if before <= 0:
        return 1.0 if after <= 0 else None
    return _reduction(before, after)


def _rank_key(item: dict) -> tuple:
    """排序主分相同时用连续物理量打破并列，避免退化为 AOI 顺序截断。"""
    delta_bsi = item.get("mean_delta_bsi", item.get("delta_bsi", 0.0))
    ndvi_drop = item.get("mean_ndvi_drop")
    if ndvi_drop is None and item.get("d_ndvi") is not None:
        ndvi_drop = -float(item.get("d_ndvi"))
    if ndvi_drop is None and item.get("ndvi_at_max") is not None:
        # 全年多景候选没有 drop 字段，用目标期末 NDVI 低值作连续代理。
        ndvi_drop = max(0.0, -float(item.get("ndvi_at_max")))
    try:
        physical = float(delta_bsi) * float(ndvi_drop or 0.0)
    except (TypeError, ValueError):
        physical = 0.0
    return (
        _score(item),
        1.0 if item.get("temporal_confirm") else 0.0,
        physical if math.isfinite(physical) else 0.0,
        _area_ha(item),
    )


def _site_active(site: dict, activity: dict | None, target_date: str | None) -> bool:
    if activity is None:
        return True
    entry = activity.get(site["id"])
    if entry is None:
        return False
    if not isinstance(entry, dict):
        return bool(entry)
    if target_date is None and entry.get("annual_positive") is not None:
        # 全年/多景轨道：存量老坑按 track3 计入，不受单日 active 窗口限制。
        return bool(entry["annual_positive"])
    if entry.get("active") is False:
        return False
    if str(entry.get("status") or "").lower() in ("not_applicable", "n/a",
                                                  "persistent_bare_no_change"):
        return False
    if not target_date:
        return True
    try:
        day = date.fromisoformat(str(target_date)[:10])
    except ValueError:
        return True
    active_from = entry.get("active_from") or entry.get("from")
    active_to = entry.get("active_to") or entry.get("to")
    if active_from and day < date.fromisoformat(str(active_from)[:10]):
        return False
    if active_to and day > date.fromisoformat(str(active_to)[:10]):
        return False
    return True


def _nearest(ranked: list[dict], site: dict) -> dict | None:
    best = None
    for rank, item in enumerate(ranked, start=1):
        center = _centroid(item)
        boundary = _boundary_distance_m(item, site)
        centroid_distance = None
        if center is not None:
            centroid_distance = round(_haversine_m(
                center[0], center[1], site["lon"], site["lat"]), 1)
        distance = boundary if boundary is not None else centroid_distance
        if distance is None:
            continue
        entry = {
            "rank": rank,
            "id": item.get("id"),
            "distance_m": round(float(distance), 1),
            "centroid_distance_m": centroid_distance,
            "boundary_distance_m": (None if boundary is None
                                    else round(float(boundary), 1)),
            "score": _score(item),
            "track": item.get("track"),
        }
        if best is None or entry["distance_m"] < best["distance_m"]:
            best = entry
    return best


def _match_distance(best: dict | None) -> float | None:
    if not best:
        return None
    if best.get("boundary_distance_m") is not None:
        return best["boundary_distance_m"]
    return best.get("centroid_distance_m", best.get("distance_m"))


def _topk_recall(items: list[dict], k: int, radius_m: float,
                 activity: dict | None = None,
                 target_date: str | None = None) -> dict:
    mining = [item for item in items if _is_mining(item)]
    ranked_all = sorted(mining, key=_rank_key, reverse=True)
    ranked_top = ranked_all[:k]
    matches = []
    for site in KNOWN_SITES:
        active = _site_active(site, activity, target_date)
        best_all = _nearest(ranked_all, site)
        best_top = _nearest(ranked_top, site)
        top_distance = _match_distance(best_top)
        all_distance = _match_distance(best_all)
        recalled = bool(active and top_distance is not None
                        and top_distance <= radius_m)
        matches.append({
            "site": site["id"],
            "status": "evaluated" if active else "not_applicable",
            "recalled": recalled,
            "best": best_top,
            "topk_distance_m": top_distance,
            "topk_centroid_distance_m": (
                best_top.get("centroid_distance_m") if best_top else None),
            "topk_boundary_distance_m": (
                best_top.get("boundary_distance_m") if best_top else None),
            "all_rank": best_all["rank"] if best_all else None,
            "all_distance_m": all_distance,
            "all_centroid_distance_m": (
                best_all.get("centroid_distance_m") if best_all else None),
            "all_boundary_distance_m": (
                best_all.get("boundary_distance_m") if best_all else None),
            "topk_rank": best_top["rank"] if best_top else None,
        })
    evaluated = [match for match in matches if match["status"] == "evaluated"]
    by_radius = {}
    by_radius_centroid = {}
    for radius in sorted({500.0, float(radius_m), 1000.0, 3000.0}):
        by_radius[str(int(radius))] = sum(
            1 for match in evaluated
            if match["topk_distance_m"] is not None
            and match["topk_distance_m"] <= radius)
        by_radius_centroid[str(int(radius))] = sum(
            1 for match in evaluated
            if match["topk_centroid_distance_m"] is not None
            and match["topk_centroid_distance_m"] <= radius)
    # 单日窗口不适用时，另算“全年多景轨（存量老坑）”召回，不与单日分母混算。
    annual_matches = []
    for site in KNOWN_SITES:
        if not _site_active(site, activity, None):
            annual_matches.append({"site": site["id"], "status": "not_applicable"})
            continue
        best_top = _nearest(ranked_top, site)
        top_distance = _match_distance(best_top)
        annual_matches.append({
            "site": site["id"],
            "status": "evaluated",
            "recalled": bool(top_distance is not None and top_distance <= radius_m),
            "topk_rank": best_top["rank"] if best_top else None,
            "topk_distance_m": top_distance,
        })
    annual_evaluated = [item for item in annual_matches
                        if item["status"] == "evaluated"]
    return {
        "k": k,
        "radius_m": radius_m,
        "radius_basis": "boundary_distance_m",
        "target_date": target_date,
        "recalled": sum(1 for match in evaluated if match["recalled"]),
        "detected_all": sum(
            1 for match in evaluated
            if match["all_distance_m"] is not None
            and match["all_distance_m"] <= radius_m),
        "evaluated": len(evaluated),
        "not_applicable": len(matches) - len(evaluated),
        "total": len(matches),
        "by_radius": by_radius,
        "by_radius_centroid": by_radius_centroid,
        "sites": matches,
        "annual": {
            "target_date": None,
            "basis": "annual_positive 多景轨（存量老坑，不受单日窗口限制）",
            "k": k,
            "radius_m": radius_m,
            "evaluated": len(annual_evaluated),
            "not_applicable": len(annual_matches) - len(annual_evaluated),
            "recalled": sum(1 for item in annual_evaluated if item["recalled"]),
            "sites": annual_matches,
        },
        "top_ids": [item.get("id") for item in ranked_top],
    }


def _sanity(items: list[dict], label: str) -> dict:
    violations = []
    for item in items:
        delta = item.get("mean_delta_bsi", item.get("delta_bsi"))
        drop = item.get("mean_ndvi_drop")
        if drop is None and item.get("d_ndvi") is not None:
            drop = -float(item.get("d_ndvi"))
        flags = []
        try:
            if delta is not None and abs(float(delta)) > 2.0001:
                flags.append(f"|ΔBSI|={abs(float(delta)):.3f}>2")
        except (TypeError, ValueError):
            flags.append("ΔBSI 非数值")
        try:
            if drop is not None and abs(float(drop)) > 2.0001:
                flags.append(f"|ΔNDVI|={abs(float(drop)):.3f}>2")
        except (TypeError, ValueError):
            flags.append("ΔNDVI 非数值")
        if _area_ha(item) < 0:
            flags.append("面积为负")
        if flags:
            violations.append({"run": label, "id": item.get("id"), "flags": flags})
    return {
        "violations": len(violations),
        "examples": violations[:20],
        "max_abs_delta_bsi": _max_abs(items, "mean_delta_bsi", "delta_bsi"),
        "max_abs_ndvi_drop": _max_abs(items, "mean_ndvi_drop", "d_ndvi"),
    }


def _max_abs(items: list[dict], *keys: str) -> float | None:
    values = []
    for item in items:
        for key in keys:
            value = item.get(key)
            try:
                value = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value):
                values.append(abs(value))
                break
    return round(max(values), 4) if values else None


def _fallback_aois(items: list[dict]) -> set[str]:
    """谐波参数包缺失、实际退回 same-date 的 AOI：不能算作谐波抑制成果。"""
    detectors: dict[str, set[str]] = {}
    for item in items:
        aoi = str(item.get("aoi") or "")
        if not aoi:
            continue
        quality = item.get("quality") or {}
        detector = quality.get("detector") if isinstance(quality, dict) else None
        detectors.setdefault(aoi, set()).add(str(detector or "unknown"))
    return {aoi for aoi, values in detectors.items()
            if values and values <= {"same_date_baseline"}}


def evaluate(baseline: list[dict], harmonic: list[dict], k: int, radius_m: float,
             *, baseline_obs: list[dict] | None = None,
             harmonic_obs: list[dict] | None = None,
             activity: dict | None = None,
             target_date: str | None = None) -> dict:
    valid_ratios = _valid_ratios(harmonic_obs or [])
    valid_ratios_all = _valid_ratios_all(harmonic_obs or [])
    if not valid_ratios:
        valid_ratios = _valid_ratios(baseline_obs or [])
        valid_ratios_all = _valid_ratios_all(baseline_obs or [])
    degraded = sorted(aoi for aoi, value in valid_ratios.items() if value < 0.80)
    primary = ({aoi for aoi, value in valid_ratios.items() if value >= 0.80}
               if valid_ratios else None)
    fallback = _fallback_aois(harmonic)
    suppression_aois = primary
    if primary is not None:
        reduced = primary - fallback
        suppression_aois = reduced or primary

    base_summary = _summarize(baseline)
    harm_summary = _summarize(harmonic)
    base_primary = (_summarize(baseline, suppression_aois)
                    if suppression_aois is not None else base_summary)
    harm_primary = (_summarize(harmonic, suppression_aois)
                    if suppression_aois is not None else harm_summary)

    control_reduction = {
        "count": _zero_aware_reduction(base_summary["a_control_count"],
                                       harm_summary["a_control_count"]),
        "area": _zero_aware_reduction(base_summary["a_control_area_ha"],
                                      harm_summary["a_control_area_ha"]),
        "before": {"count": base_summary["a_control_count"],
                   "area_ha": base_summary["a_control_area_ha"]},
        "after": {"count": harm_summary["a_control_count"],
                  "area_ha": harm_summary["a_control_area_ha"]},
        "degraded_aoi": "A_control" in degraded,
        "fallback_aoi": "A_control" in fallback,
        "low_sample_variance": base_summary["a_control_count"] < 5,
        "low_sample_variance_note": (
            "单季基线 A_control 候选 <5 条，面积比值受单图斑波动支配；"
            "结论以跨季汇总降幅为准。"
            if base_summary["a_control_count"] < 5 else None),
    }
    redundancy = {
        "total": {
            "count": _reduction(base_primary["business_count"],
                                harm_primary["business_count"]),
            "area": _reduction(base_primary["business_area_ha"],
                               harm_primary["business_area_ha"]),
        },
        "net_mine": {
            "count": _reduction(base_primary["net_mine_count"],
                                harm_primary["net_mine_count"]),
            "area": _reduction(base_primary["net_mine_area_ha"],
                               harm_primary["net_mine_area_ha"]),
        },
        "suppressed": {
            "count": _reduction(base_primary["suppressed_count"],
                                harm_primary["suppressed_count"]),
            "area": _reduction(base_primary["suppressed_area_ha"],
                               harm_primary["suppressed_area_ha"]),
        },
    }
    recall = _topk_recall(harmonic, k, radius_m, activity=activity,
                          target_date=target_date)
    sanity = {
        "baseline": _sanity(baseline, "baseline"),
        "harmonic": _sanity(harmonic, "harmonic"),
    }
    tracks = {
        "baseline": base_summary["tracks"],
        "harmonic": harm_summary["tracks"],
        "reduction": _track_reduction(base_summary["tracks"],
                                       harm_summary["tracks"]),
    }
    best_redundancy = [value for value in
                       (redundancy["total"]["area"], redundancy["net_mine"]["area"])
                       if value is not None]
    redundancy_applicable = (base_primary["business_count"] > 0
                             or base_primary["business_area_ha"] > 0)
    checks = {
        "a_control_reduction_ge_50pct": {
            "value": control_reduction,
            "status": ("evaluated"
                       if (base_summary["a_control_count"] > 0
                           or harm_summary["a_control_count"] > 0)
                       else "not_applicable"),
            "pass": (not control_reduction["degraded_aoi"]
                     and not control_reduction["fallback_aoi"]
                     and control_reduction["area"] is not None
                     and control_reduction["area"] >= 0.50
                     and control_reduction["count"] is not None
                     and control_reduction["count"] >= 0.30),
        },
        "nrt_redundancy_ge_60pct": {
            "value": redundancy,
            "status": ("evaluated" if redundancy_applicable
                       else "not_applicable"),
            "pass": (True if not redundancy_applicable else
                     (bool(best_redundancy)
                      and max(best_redundancy) >= 0.60)),
        },
        "known_sites_topk_recall_100pct": {
            "value": recall,
            # 无真实变化的日期/窗口记 N/A（evaluated=0）：不混记为 0/3，也不冒充通过。
            "status": ("not_applicable" if recall["evaluated"] == 0
                       else "evaluated"),
            "pass": (recall["evaluated"] > 0
                     and recall["recalled"] == recall["evaluated"]),
        },
        "physical_sanity": {
            "value": sanity,
            "pass": sanity["baseline"]["violations"] == 0
                    and sanity["harmonic"]["violations"] == 0,
        },
        "valid_ratio_ge_80pct": {
            "value": {"valid_ratios": valid_ratios,
                      "valid_ratios_all": valid_ratios_all,
                      "primary_aois": sorted(primary or []),
                      "degraded_aois": degraded},
            "pass": (True if primary is None else bool(primary)),
        },
    }
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "a_control_bbox": list(A_CONTROL_BBOX),
        "primary_aois": sorted(primary or []),
        "suppression_aois": sorted(suppression_aois or []),
        "harmonic_fallback_aois": sorted(fallback),
        "degraded_aois": degraded,
        "valid_ratios": valid_ratios,
        "valid_ratios_all": valid_ratios_all,
        "baseline": base_summary,
        "harmonic": harm_summary,
        "baseline_primary": base_primary,
        "harmonic_primary": harm_primary,
        "tracks": tracks,
        "checks": checks,
    }


def _agg_stats(values: list[float]) -> dict:
    finite = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    if not finite:
        return {"n": 0, "mean": None, "min": None, "max": None}
    return {
        "n": len(finite),
        "mean": round(sum(finite) / len(finite), 4),
        "min": round(min(finite), 4),
        "max": round(max(finite), 4),
    }


def aggregate_reports(paths: list[Path]) -> dict:
    """跨季汇总：多日期均值、最差季指标与逐 AOI 有效率矩阵。"""
    rows = []
    valid_matrix: dict[str, dict[str, float]] = {}
    for path in paths:
        report_path = path / "report.json" if path.is_dir() else path
        report = json.loads(report_path.read_text(encoding="utf-8"))
        date = (report.get("inputs", {}).get("date")
                or report_path.parent.name)
        checks = report.get("checks") or {}
        control = (checks.get("a_control_reduction_ge_50pct") or {}).get(
            "value") or {}
        redundancy = (checks.get("nrt_redundancy_ge_60pct") or {}).get(
            "value") or {}
        net = (redundancy.get("net_mine") or {})
        total = (redundancy.get("total") or {})
        recall = (checks.get("known_sites_topk_recall_100pct") or {}).get(
            "value") or {}
        annual = recall.get("annual") or {}
        sanity = (checks.get("physical_sanity") or {}).get("value") or {}
        row = {
            "date": date,
            "report": str(report_path),
            "control_area": control.get("area"),
            "control_count": control.get("count"),
            "control_before": control.get("before"),
            "control_after": control.get("after"),
            "control_low_sample_variance": bool(control.get("low_sample_variance")),
            "net_area": net.get("area"),
            "net_count": net.get("count"),
            "total_area": total.get("area"),
            "total_count": total.get("count"),
            "recall_recalled": recall.get("recalled"),
            "recall_evaluated": recall.get("evaluated"),
            "recall_by_radius": recall.get("by_radius"),
            "recall_annual_evaluated": annual.get("evaluated"),
            "recall_annual_recalled": annual.get("recalled"),
            "physical_violations": (
                (sanity.get("baseline") or {}).get("violations", 0)
                + (sanity.get("harmonic") or {}).get("violations", 0)),
            "checks": {key: bool((value or {}).get("pass"))
                       for key, value in checks.items()
                       if isinstance(value, dict) and "pass" in value},
            "check_status": {key: str((value or {}).get("status") or "evaluated")
                             for key, value in checks.items()
                             if isinstance(value, dict) and "pass" in value},
        }
        rows.append(row)
        statuses = row.get("check_status") or {}
        if statuses.get("a_control_reduction_ge_50pct") == "not_applicable":
            row["control_area"] = row["control_count"] = None
        if statuses.get("nrt_redundancy_ge_60pct") == "not_applicable":
            row["net_area"] = row["net_count"] = None
            row["total_area"] = row["total_count"] = None
        for aoi, value in (report.get("valid_ratios") or {}).items():
            valid_matrix.setdefault(aoi, {})[date] = value

    def _values(key: str) -> list[float]:
        return [row[key] for row in rows if row[key] is not None]

    # 跨季汇总降幅：先累加分子分母再算比值，避免单季 1 图斑把均值拉偏。
    pooled_before_count = sum(
        float((row["control_before"] or {}).get("count") or 0) for row in rows)
    pooled_after_count = sum(
        float((row["control_after"] or {}).get("count") or 0) for row in rows)
    pooled_before_area = sum(
        float((row["control_before"] or {}).get("area_ha") or 0) for row in rows)
    pooled_after_area = sum(
        float((row["control_after"] or {}).get("area_ha") or 0) for row in rows)
    annual_evaluated = sum(int(row.get("recall_annual_evaluated") or 0)
                           for row in rows)
    annual_recalled = sum(int(row.get("recall_annual_recalled") or 0)
                          for row in rows)
    control_pooled = {
        "dates": len(rows),
        "before": {"count": pooled_before_count, "area_ha": round(pooled_before_area, 4)},
        "after": {"count": pooled_after_count, "area_ha": round(pooled_after_area, 4)},
        "area": _zero_aware_reduction(pooled_before_area, pooled_after_area),
        "count": _zero_aware_reduction(pooled_before_count, pooled_after_count),
        "low_sample_variance_dates": [
            row["date"] for row in rows if row.get("control_low_sample_variance")],
        "note": "跨季汇总降幅=累计基线/累计谐波后再取比值；单季 <5 条基线候选标 low_sample_variance。",
    }
    annual_recall = {
        "evaluated": annual_evaluated,
        "recalled": annual_recalled,
        "dates": [row["date"] for row in rows
                  if (row.get("recall_annual_evaluated") or 0) > 0],
        "note": ("逐日年度轨：按 annual_positive 计，不与单日窗口分母混算。"
                 "空间留出日期若不覆盖 mining_belt，年度轨为 0 属 AOI 未覆盖，"
                 "不代表模型失败；以 --annual-report 的全年多景轨 annual_track 为准。"),
    }

    worst_net = min(rows, key=lambda row: (row["net_area"]
                                           if row["net_area"] is not None
                                           else 9.9))
    worst_control = min(rows, key=lambda row: (row["control_area"]
                                               if row["control_area"] is not None
                                               else 9.9))
    pass_counts: dict[str, int] = {}
    applicable_counts: dict[str, int] = {}
    for row in rows:
        for key, passed in row["checks"].items():
            if row["check_status"].get(key) == "not_applicable":
                continue
            applicable_counts[key] = applicable_counts.get(key, 0) + 1
            pass_counts[key] = pass_counts.get(key, 0) + (1 if passed else 0)
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": "aggregate",
        "dates": [row["date"] for row in rows],
        "rows": rows,
        "metrics": {
            "control_area": _agg_stats(_values("control_area")),
            "control_count": _agg_stats(_values("control_count")),
            "net_area": _agg_stats(_values("net_area")),
            "net_count": _agg_stats(_values("net_count")),
            "total_area": _agg_stats(_values("total_area")),
            "total_count": _agg_stats(_values("total_count")),
        },
        "worst": {
            "net_area": worst_net["date"],
            "net_area_value": worst_net["net_area"],
            "control_area": worst_control["date"],
            "control_area_value": worst_control["control_area"],
        },
        "valid_ratio_matrix": valid_matrix,
        "control_pooled": control_pooled,
        "annual_recall": annual_recall,
        "checks_pass_counts": pass_counts,
        "checks_applicable_counts": applicable_counts,
        "checks_all_pass": {
            key: pass_counts[key] == applicable_counts.get(key, 0)
            for key in pass_counts},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 2 定量验收")
    parser.add_argument("--baseline-run", type=Path, default=None)
    parser.add_argument("--harmonic-run", type=Path, default=None)
    parser.add_argument("--aggregate", default=None,
                        help="逗号分隔的 report 目录/JSON，跨季汇总")
    parser.add_argument("--annual-report", type=Path, default=None,
                        help="全年多景轨 recall-only report，并入汇总的 annual_track")
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--match-radius-m", type=float, default=500.0)
    parser.add_argument("--activity", type=Path, default=None,
                        help="已知点 2025 活动窗口 JSON；未列出的点标 not_applicable")
    parser.add_argument("--date", default=None, help="目标日 YYYY-MM-DD（活动窗口判定）")
    parser.add_argument("--recall-only", action="store_true",
                        help="只算 KNOWN_SITES Top-K 召回（供全年/多景轨道使用）")
    parser.add_argument("--out", type=Path,
                        default=ROOT / "data" / "yantai_stage2" / "latest")
    args = parser.parse_args()

    if args.aggregate:
        paths = [Path(part.strip()) for part in args.aggregate.split(",")
                 if part.strip()]
        if not paths:
            raise SystemExit("--aggregate 为空")
        report = aggregate_reports(paths)
        if args.annual_report:
            annual = json.loads(args.annual_report.read_text(encoding="utf-8"))
            annual_recall = annual.get("recall") or annual
            annual_recall["source_report"] = str(args.annual_report)
            report["annual_track"] = annual_recall
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "aggregate.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.baseline_run is None or args.harmonic_run is None:
        parser.error("需要 --baseline-run 与 --harmonic-run（或使用 --aggregate）")

    baseline = _load_items(args.baseline_run)
    harmonic = _load_items(args.harmonic_run)
    activity = None
    if args.activity:
        raw = json.loads(args.activity.read_text(encoding="utf-8"))
        activity = raw.get("sites", raw) if isinstance(raw, dict) else None
    if args.recall_only:
        report = {
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "mode": "recall_only",
            "run": str(args.harmonic_run),
            "recall": _topk_recall(harmonic, args.top_k, args.match_radius_m,
                                   activity=activity, target_date=args.date),
        }
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    report = evaluate(
        baseline, harmonic, args.top_k, args.match_radius_m,
        baseline_obs=_load_observations(args.baseline_run),
        harmonic_obs=_load_observations(args.harmonic_run),
        activity=activity, target_date=args.date)
    report["inputs"] = {
        "baseline_run": str(args.baseline_run),
        "harmonic_run": str(args.harmonic_run),
        "activity": str(args.activity) if args.activity else None,
        "date": args.date,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())