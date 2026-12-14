"""Phase 5：公开影像疑似预警的稳态运行入口（检测 → 写产物 → 发布）。

`app/yantai_nrt.py::run_open_watch()` 与本模块共用同一条链路，避免脚本与
线上调度逻辑分叉。
"""
from __future__ import annotations

import hashlib
import numpy as np
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CACHE_BASE = ROOT / "data" / "yantai_open_cache"
OUT_BASE = ROOT / "data" / "yantai_open_watch"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def write_detection_outputs(results: dict, aoi: str, out_dir: Path,
                            plan_date: str | None = None,
                            run_id: str | None = None) -> dict:
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    events_path = out_dir / f"quarry_events_{aoi}.geojson"
    events_path.write_text(json.dumps(
        {"type": "FeatureCollection", "name": events_path.stem,
         "features": results["events"]}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    observations = [{
        "date": c["date"],
        "scene_ids": c["scene_ids"],
        "valid_ratio": round(float(c["valid_ratio"]), 4),
        "status": "valid" if c["valid_ratio"] >= 0.7 else "degraded",
    } for c in results["candidates"]]
    obs_path = out_dir / f"quarry_observations_{aoi}.json"
    obs_path.write_text(json.dumps({"aoi": aoi, "items": observations},
                                   ensure_ascii=False, indent=1), encoding="utf-8")
    summary = dict(results["summary"])
    summary["events_file"] = str(events_path.relative_to(ROOT))
    summary["observations_file"] = str(obs_path.relative_to(ROOT))
    summary_path = out_dir / f"quarry_summary_{aoi}.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                            encoding="utf-8")
    funnel_path = out_dir / "funnel_stats.json"
    funnel_path.write_text(json.dumps({
        "aoi": aoi,
        "generated_at": summary.get("generated_at"),
        "model_version": summary.get("model_version"),
        "observed_through": summary.get("observed_through"),
        "funnel": summary.get("funnel") or {},
        "excluded": summary.get("excluded") or [],
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    strata_path = out_dir / "area_strata.json"
    strata = area_strata(results)
    strata_path.write_text(json.dumps(strata, ensure_ascii=False, indent=1),
                          encoding="utf-8")
    review_path = out_dir / "targeted_review.json"
    review = targeted_review(results, aoi, plan_date=plan_date)
    review_path.write_text(json.dumps(review, ensure_ascii=False, indent=1),
                          encoding="utf-8")
    summary["review_pool_file"] = str(review_path.relative_to(ROOT))
    # T1：逐日有效区/变化面与逐事件掩膜随检测产物固化。
    mask_index = results.get("mask_index")
    if mask_index:
        index_path = out_dir / f"mask_index_{aoi}.json"
        index_path.write_text(json.dumps(mask_index, ensure_ascii=False),
                              encoding="utf-8")
        summary["mask_index_file"] = str(index_path.relative_to(ROOT))
    small = write_small_candidates(results, aoi, out_dir, run_id=run_id)
    summary["small_candidate_file"] = str(
        Path(small["small_candidates"]).relative_to(ROOT))
    summary["small_candidate_count"] = small["count"]
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                            encoding="utf-8")
    return {"events": str(events_path), "observations": str(obs_path),
            "summary": str(summary_path), "funnel": str(funnel_path),
            "area_strata": str(strata_path), "targeted_review": str(review_path),
            "small_candidates": small["small_candidates"],
            "small_candidate_count": small["count"]}


AREA_BINS = ((0.0, 0.5, "lt_0.5ha"), (0.5, 2.0, "0.5_2ha"),
             (2.0, float("inf"), "ge_2ha"))


def _area_bin(area_ha: float) -> str:
    for low, high, name in AREA_BINS:
        if low <= area_ha < high:
            return name
    return "unknown"


def area_strata(results: dict) -> dict:
    """按面积档报数（方案 §4.3）：分档候选/入队/拦截原因，供是否下调发布下限用。"""
    strata: dict[str, dict] = {name: {"events": 0, "blocked": {}}
                               for _, _, name in AREA_BINS}
    for event in results.get("events") or []:
        area = float((event.get("properties") or {}).get("area_px_ha") or 0.0)
        strata[_area_bin(area)]["events"] += 1
    for record in results.get("excluded") or []:
        area = float(record.get("area_px_ha") or 0.0)
        stage = str(record.get("blocked_stage") or "unknown")
        bucket = strata[_area_bin(area)]["blocked"]
        bucket[stage] = bucket.get(stage, 0) + 1
    return {
        "bins": [{"name": name, "min_ha": low,
                  "max_ha": (None if high == float("inf") else high), **strata[name]}
                 for low, high, name in AREA_BINS],
        "publish_floor_ha": (results.get("summary", {}).get("settings") or {})
        .get("min_publish_area_ha"),
        "note": "精确率/召回需与盲测或外业标签联算；本表只做分档报数与下限决策依据。",
    }


def _bbox_lonlat(record: dict) -> list | None:
    geom = record.get("geom_utm")
    if geom is None or getattr(geom, "is_empty", True):
        return None
    from rasterio.warp import transform_bounds

    minx, miny, maxx, maxy = geom.bounds
    return [round(v, 6) for v in transform_bounds(
        "EPSG:32651", "EPSG:4326", minx, miny, maxx, maxy, densify_pts=21)]


def _period_change(previous_utm: dict | None, current_lonlat: dict | None,
                   pixel_m: float = 20.0,
                   previous_valid: dict | None = None,
                   current_valid: dict | None = None) -> dict:
    """T1：前后两期轮廓的净新增/消退/稳定区与一像元不确定性带。

    比较区 = 冻结前轮廓 ∪ 既定邻域（1 像元缓冲）∪ 当期候选；
    V = 比较区 ∩ 前后有效区。新增 `(Q−P)∩V`、消退 `(P−Q)∩V`、
    稳定 `P∩Q∩V`。缺 V 或无有效交集时增减为 null，不能填 0。
    未提供有效区几何时退回多边形口径，并显式标注 `polygon_fallback`。
    """
    if not previous_utm or not current_lonlat:
        return {"available": False,
                "new_ha": None, "lost_ha": None, "stable_ha": None,
                "net_change_ha": None,
                "reason": "无可比上一期冻结轮廓" if not previous_utm
                else "当前事件缺几何"}
    from rasterio.warp import transform as warp_transform
    from shapely.geometry import shape
    from shapely.ops import transform as shp_transform

    def _utm(geom):
        return shp_transform(
            lambda x, y, z=None: warp_transform(  # type: ignore[arg-type]
                "EPSG:4326", "EPSG:32651", list(x), list(y)), geom)

    try:
        previous = shape(previous_utm)
        current = _utm(shape(current_lonlat))
        prev_valid = shape(previous_valid) if previous_valid else None
        curr_valid = shape(current_valid) if current_valid else None
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": f"几何解析失败：{str(exc)[:120]}",
                "new_ha": None, "lost_ha": None, "stable_ha": None,
                "net_change_ha": None}
    if previous.is_empty or current.is_empty:
        return {"available": False, "reason": "几何为空",
                "new_ha": None, "lost_ha": None, "stable_ha": None,
                "net_change_ha": None}
    comparison = previous.buffer(pixel_m).union(current)
    valid_source = "polygon_fallback"
    V = comparison
    if prev_valid is not None and curr_valid is not None:
        valid_source = "both_period_masks"
        V = (comparison.intersection(prev_valid).intersection(curr_valid)
             if not (prev_valid.is_empty or curr_valid.is_empty) else None)
        if V is None or V.is_empty:
            return {"available": False,
                    "reason": "前后有效区无交集（全遮挡或不可观测）",
                    "crs": "EPSG:32651", "pixel_m": pixel_m,
                    "valid_region_source": valid_source,
                    "new_ha": None, "lost_ha": None, "stable_ha": None,
                    "net_change_ha": None}
    band = current.boundary.buffer(pixel_m)
    new_area = current.difference(previous).intersection(V)
    lost_area = previous.difference(current).intersection(V)
    stable = current.intersection(previous).intersection(V)
    uncertain = (current.symmetric_difference(previous)
                 .intersection(band).intersection(V))
    prev_in_v = previous.intersection(V).area
    curr_in_v = current.intersection(V).area
    return {
        "available": True,
        "crs": "EPSG:32651",
        "pixel_m": pixel_m,
        "valid_region_source": valid_source,
        "previous_area_ha": round(previous.area / 10000.0, 3),
        "current_area_ha": round(current.area / 10000.0, 3),
        "previous_in_valid_ha": round(prev_in_v / 10000.0, 3),
        "current_in_valid_ha": round(curr_in_v / 10000.0, 3),
        "new_ha": round(new_area.area / 10000.0, 3),
        "lost_ha": round(lost_area.area / 10000.0, 3),
        "stable_ha": round(stable.area / 10000.0, 3),
        "net_change_ha": round(
            (new_area.area - lost_area.area) / 10000.0, 3),
        "common_region_ha": round(stable.area / 10000.0, 3),
        "new_outside_uncertainty_ha": round(
            new_area.difference(band).area / 10000.0, 3),
        "lost_outside_uncertainty_ha": round(
            lost_area.difference(band).area / 10000.0, 3),
        "boundary_uncertain_ha": round(uncertain.area / 10000.0, 3),
        "uncertainty_band_m": pixel_m,
        "note": ("净新增/消退/稳定只在前后共同有效区内计算；全遮挡或不可观测"
                 "不填 0。落在 1 像元边界带内的变化单列，不作为分辨率提高的证据。"
                 if valid_source == "both_period_masks" else
                 "未提供前后有效区几何，按冻结轮廓口径计算（polygon_fallback）。"),
    }


def _handoff_joins(events: list[dict], candidates: list[dict],
                   review_doc: dict, source_as_of: str | None,
                   plan_date: str | None) -> dict:
    """B4：任务单与事件/候选的关联体检，孤立键、重复键、过期误用必须为 0。"""
    event_ids = [str(e.get("id")) for e in events]
    candidate_ids = [str(c["properties"].get("id") or c["properties"].get("candidate_id"))
                     for c in candidates]
    event_set, candidate_set = set(event_ids), set(candidate_ids)
    duplicates = sorted({x for x in event_ids if event_ids.count(x) > 1})         + sorted({x for x in candidate_ids if candidate_ids.count(x) > 1})
    orphan: list[str] = []
    for item in review_doc.get("top_ranked") or []:
        key = str(item.get("event_id") or "")
        if key and key not in event_set:
            orphan.append(key)
    for item in review_doc.get("small_patch_pool") or []:
        key = str(item.get("candidate_id") or item.get("event_id") or "")
        if key and key not in candidate_set and key not in event_set:
            orphan.append(key)
    expired_misuse: list[str] = []
    window = review_doc.get("revisit_window") or {}
    if plan_date and window.get("end") and str(window["end"]) < str(plan_date)[:10]             and window.get("kind") != "historical_search":
        expired_misuse.append("revisit_window_after_plan_date")
    as_of = str(source_as_of or "")[:10]
    if as_of:
        for event in events:
            for key in ("first_visible_date", "first_confirm_date",
                        "confirmed_date", "latest_active_date",
                        "latest_valid_obs_date", "last_attempt_date"):
                value = str(event.get(key) or "")[:10]
                if value and value > as_of:
                    expired_misuse.append(f"{event.get('id')}:{key}:{value}")
    return {
        "events": len(events), "candidates": len(candidates),
        "review_items": len(review_doc.get("top_ranked") or []),
        "orphan_keys": orphan, "duplicate_keys": duplicates,
        "expired_misuse": expired_misuse,
        "orphan_count": len(orphan), "duplicate_count": len(duplicates),
        "expired_misuse_count": len(expired_misuse),
        "identity_backfill": review_doc.get("identity_backfill"),
        "version": 1,
    }


def _period_change_masks(prev_utm: dict, event_mask: np.ndarray,
                         valid_prev: np.ndarray, valid_curr: np.ndarray,
                         transform, pixel_m: float = 20.0) -> dict:
    """T1：在共同有效区内按栅格计数新增/消退/稳定，避免整幅有效区当分母。"""
    from rasterio.features import rasterize
    from scipy import ndimage

    Q = np.asarray(event_mask, dtype=bool)
    if Q.shape != valid_prev.shape or Q.shape != valid_curr.shape:
        return {"available": False, "new_ha": None, "lost_ha": None,
                "stable_ha": None, "net_change_ha": None,
                "reason": "掩膜尺寸不一致"}
    P = rasterize([prev_utm], out_shape=Q.shape, transform=transform,
                  fill=0, dtype="uint8").astype(bool)
    comparison = ndimage.binary_dilation(P, iterations=1) | P | Q
    V = comparison & valid_prev & valid_curr
    if not V.any():
        return {"available": False, "new_ha": None, "lost_ha": None,
                "stable_ha": None, "net_change_ha": None,
                "valid_region_source": "both_period_masks",
                "reason": "前后有效区无交集（全遮挡或不可观测）"}
    pixel_ha = (pixel_m ** 2) / 10000.0
    new = Q & ~P & V
    lost = P & ~Q & V
    stable = P & Q & V
    boundary = Q & ~ndimage.binary_erosion(Q, iterations=1)
    band = ndimage.binary_dilation(boundary, iterations=1)
    uncertain = (P ^ Q) & band & V
    prev_in = int((P & V).sum())
    curr_in = int((Q & V).sum())
    return {
        "available": True,
        "crs": "EPSG:32651",
        "pixel_m": pixel_m,
        "valid_region_source": "both_period_masks",
        "valid_region_pixels": int(V.sum()),
        "valid_region_ha": round(float(V.sum()) * pixel_ha, 4),
        "previous_area_ha": round(float(P.sum()) * pixel_ha, 4),
        "current_area_ha": round(float(Q.sum()) * pixel_ha, 4),
        "previous_in_valid_ha": round(prev_in * pixel_ha, 4),
        "current_in_valid_ha": round(curr_in * pixel_ha, 4),
        "new_ha": round(int(new.sum()) * pixel_ha, 4),
        "lost_ha": round(int(lost.sum()) * pixel_ha, 4),
        "stable_ha": round(int(stable.sum()) * pixel_ha, 4),
        "net_change_ha": round((int(new.sum()) - int(lost.sum())) * pixel_ha, 4),
        "new_outside_uncertainty_ha": round(
            int((new & ~band).sum()) * pixel_ha, 4),
        "lost_outside_uncertainty_ha": round(
            int((lost & ~band).sum()) * pixel_ha, 4),
        "boundary_uncertain_ha": round(int(uncertain.sum()) * pixel_ha, 4),
        "uncertainty_band_m": pixel_m,
        "note": ("新增/消退/稳定只在前后共同有效区内按栅格计数；"
                 "全遮挡不填 0，边界带内变化单列。"),
    }


def _period_change_for(previous_utm, current_lonlat, meta: dict,
                       mask_index: dict | None, event_id: str) -> dict:
    """T1：优先用真实双期掩膜；缺索引/前态时明确 null，不静默降级。"""
    if not previous_utm:
        return {"available": False, "new_ha": None, "lost_ha": None,
                "stable_ha": None, "net_change_ha": None,
                "reason": "first_appearance"}
    if mask_index is None:
        # 旧包无索引：只读兼容，显式标 polygon_fallback。
        return _period_change(previous_utm, current_lonlat)
    entry = (mask_index.get("events") or {}).get(str(event_id))
    if not entry:
        return {"available": False, "new_ha": None, "lost_ha": None,
                "stable_ha": None, "net_change_ha": None,
                "reason": "event_mask_missing"}
    prev_date = str(meta.get("previous_observed_at") or "")[:10]
    curr_date = str(meta.get("latest_valid_obs_date") or "")[:10]
    if not prev_date or not curr_date or prev_date == curr_date:
        return {"available": False, "new_ha": None, "lost_ha": None,
                "stable_ha": None, "net_change_ha": None,
                "reason": "comparable_dates_missing",
                "previous_observed_at": prev_date or None,
                "current_observed_at": curr_date or None}
    days = {str(day.get("date"))[:10]: day
            for day in (mask_index.get("days") or [])}
    prev_day, curr_day = days.get(prev_date), days.get(curr_date)
    if prev_day is None or curr_day is None:
        return {"available": False, "new_ha": None, "lost_ha": None,
                "stable_ha": None, "net_change_ha": None,
                "reason": "valid_mask_missing",
                "previous_observed_at": prev_date,
                "current_observed_at": curr_date}
    from rasterio.transform import Affine
    from .quarry_watch import _unpack_mask

    shape = (int(mask_index["height"]), int(mask_index["width"]))
    try:
        Q = _unpack_mask(entry["mask"], shape)
        valid_p = _unpack_mask(prev_day["valid"], shape)
        valid_q = _unpack_mask(curr_day["valid"], shape)
    except Exception as exc:  # noqa: BLE001 - 损坏掩膜不能当缺测放行
        raise ValueError(f"掩膜损坏，拒绝构包：{str(exc)[:120]}")
    result = _period_change_masks(
        previous_utm, Q, valid_p, valid_q,
        Affine(*mask_index["transform"]),
        float(mask_index.get("pixel_m") or 20.0))
    result["previous_observed_at"] = prev_date
    result["current_observed_at"] = curr_date
    return result


def _site_observability(tracks: dict, mask_index: dict | None) -> dict:
    """T1：已有站点在无候选日也记录可观测性，不创建假告警。"""
    if not mask_index:
        return {"available": False, "reason": "mask_index_missing", "sites": []}
    from rasterio.features import rasterize
    from rasterio.transform import Affine
    from .quarry_watch import _unpack_mask

    shape = (int(mask_index["height"]), int(mask_index["width"]))
    transform = Affine(*mask_index["transform"])
    sites = []
    for track_id, track in tracks.items():
        polygon = track.get("utm_polygon")
        if not polygon:
            continue
        window = rasterize([polygon], out_shape=shape, transform=transform,
                           fill=0, dtype="uint8").astype(bool)
        if not window.any():
            continue
        rows = []
        for day in mask_index.get("days") or []:
            valid = _unpack_mask(day["valid"], shape)[window]
            candidate = _unpack_mask(day["candidate"], shape)[window]
            ratio = float(valid.mean())
            share = float(candidate.mean())
            status = ("no_observation" if ratio < 0.7 else
                      "valid_change_unconfirmed" if share >= 0.15 else
                      "valid_no_change")
            rows.append({"date": day["date"], "valid_ratio": round(ratio, 4),
                         "candidate_share": round(share, 4), "status": status})
        sites.append({"site_track_id": track_id,
                      "area_ha": track.get("area_ha"), "days": rows})
    return {"available": True, "schema": "yt-site-observability-v1",
            "note": "已有站点逐日可观测性；valid_change_unconfirmed 不创建告警。",
            "sites": sites}


def _candidate_feature(record: dict) -> dict | None:
    """B5 小斑候选 GeoJSON：不复制全图掩膜，只带可定位几何与证据分量。"""
    geom = record.get("geom_utm")
    if geom is None or getattr(geom, "is_empty", True):
        return None
    from rasterio.warp import transform as warp_transform
    from shapely.ops import transform as shp_transform

    lonlat = shp_transform(
        lambda x, y, z=None: warp_transform(  # type: ignore[arg-type]
            "EPSG:32651", "EPSG:4326", list(x), list(y)), geom)
    cover = record.get("cover") or []
    return {
        "type": "Feature",
        "geometry": json.loads(json.dumps(lonlat.__geo_interface__)),
        "properties": {
            "candidate_id": record.get("candidate_id"),
            "candidate_pool": record.get("candidate_pool") or "small_candidate",
            "aoi": record.get("aoi"),
            "blocked_stage": record.get("blocked_stage"),
            "blocked_reason": record.get("blocked_reason"),
            "area_ha": round(float(record.get("area_px_ha") or 0.0), 3),
            "area_px_ha": record.get("area_px_ha"),
            "area_m2_utm32651": record.get("area_m2_utm32651"),
            "bbox": _bbox_lonlat(record),
            "centroid_lonlat": [round(float(v), 6) for v in
                                (lonlat.centroid.x, lonlat.centroid.y)],
            "first_alarm_date": record.get("first_alarm_date"),
            "confirmed_date": record.get("confirmed_date"),
            "last_active_date": record.get("last_active_date"),
            "latest_valid_obs_date": record.get("latest_valid_obs_date"),
            "confirm_count": record.get("confirm_count"),
            "scene_ids": sorted({str(sid) for c in cover
                                 for sid in (c.get("scene_ids") or [])}),
            "valid_ratio_first": round(float(cover[0]["valid_ratio"]), 4)
            if cover else None,
            "valid_ratio_latest": round(float(cover[-1]["valid_ratio"]), 4)
            if cover else None,
            "rank_score_continuous": record.get("rank_score_continuous"),
            "rank_components": record.get("rank_components"),
            "evidence_coverage": record.get("evidence_coverage"),
            "edge_adjacency": record.get("edge_adjacency"),
            "core_min_dist_m": record.get("core_min_dist_m"),
            "core_version": record.get("core_version"),
            "worldcover": record.get("worldcover"),
            "missing_flags": record.get("missing_flags"),
            "selection_rank_score": record.get("selection_rank_score"),
            "selection_rank_area": record.get("selection_rank_area"),
            "rank_policy": "score_desc_area_desc_key_asc",
        },
    }


def write_small_candidates(results: dict, aoi: str, out_dir: Path,
                           run_id: str | None = None) -> dict:
    """B5：独立小斑候选集。资格集唯一、ID 稳定、几何非空、批次可回查。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    qualified = _qualified_small_candidates(results)
    features = []
    seen: set[str] = set()
    for record in sorted(qualified["candidates"],
                         key=lambda r: str(r.get("candidate_id"))):
        candidate_id = str(record.get("candidate_id") or "")
        if not candidate_id or candidate_id in seen:
            raise ValueError(f"小斑候选 ID 重复或缺失：{candidate_id!r}")
        feature = _candidate_feature(record)
        if feature is None or not feature.get("geometry"):
            raise ValueError(f"小斑候选几何为空：{candidate_id}")
        seen.add(candidate_id)
        feature["properties"]["run_id"] = run_id
        feature["properties"]["candidate_id"] = candidate_id
        features.append(feature)
    doc = {
        "type": "FeatureCollection",
        "name": "small_candidates",
        "schema": "yt-small-candidates-v2",
        "aoi": aoi,
        "run_id": run_id,
        "policy": {
            "publish_floor_ha": (results.get("summary", {}).get("settings") or {})
            .get("min_publish_area_ha"),
            "candidate_range_ha": [0.2, 2.0],
            "note": ("小斑候选只用于定向复核与漏检归因，不进入正式预警台账；"
                     "0.2–2 ha 为候选资格带，发布门槛另按配置执行。"),
        },
        "eligibility": qualified["audit"],
        "features": features,
    }
    path = out_dir / "small_candidates.geojson"
    text = json.dumps(doc, ensure_ascii=False, indent=1)
    path.write_text(text, encoding="utf-8")
    return {"small_candidates": str(path), "count": len(features),
            "digest": _sha256_bytes(text.encode()), "audit": qualified["audit"]}


def _validate_small_candidates_doc(doc: dict, aoi: str,
                                   run_id: str | None = None) -> dict:
    """B5：附件 schema/坐标/唯一 ID/批次校验；任何失败阻断新包。"""
    if not isinstance(doc, dict) or doc.get("type") != "FeatureCollection":
        raise ValueError("小斑附件不是 FeatureCollection")
    if str(doc.get("aoi") or "") != str(aoi):
        raise ValueError("小斑附件批次区域不匹配")
    file_run = str(doc.get("run_id") or "")
    if run_id and file_run and file_run != str(run_id):
        raise ValueError("小斑附件批次号不匹配")
    features = doc.get("features")
    if not isinstance(features, list):
        raise ValueError("小斑附件缺少 features")
    ids = set()
    for feature in features:
        props = (feature or {}).get("properties") or {}
        candidate_id = str(props.get("candidate_id") or "")
        geometry = (feature or {}).get("geometry") or {}
        if not candidate_id or candidate_id in ids:
            raise ValueError("小斑附件存在缺失或重复 candidate_id")
        if not geometry.get("coordinates"):
            raise ValueError(f"小斑附件几何为空：{candidate_id}")
        ids.add(candidate_id)
    return {"count": len(features), "candidate_ids": sorted(ids),
            "schema": doc.get("schema") or "legacy",
            "run_id": file_run or None}


def _revisit_window(latest_date: str | None, plan_date: str | None = None) -> dict:
    """下一轮定向复核窗口：区分“未来复拍建议”和“已过期的历史检索”。

    B4：旧实现只按最新成像日 +7~45 天给出窗口，用 2026-12-12 回放时
    2026-09-29 至 11-06 早已过去，却仍被当成未来可安排的复拍。这里必须
    以计划基准日（请求时钟）计算，窗口已过时明确标 historical_search /
    expired，不能承诺卫星到达；缺成像日时给待查询状态。
    """
    from datetime import date, timedelta

    clock = str(plan_date or datetime.now().date().isoformat())[:10]
    try:
        base = date.fromisoformat(str(latest_date)[:10])
    except (TypeError, ValueError):
        return {"start": None, "end": None, "kind": "pending_query",
                "expired": None, "plan_date": clock,
                "note": "缺最新成像日，待查询影像可用时刻后再安排；不承诺复拍"}
    try:
        clock_date = date.fromisoformat(clock)
    except ValueError:
        clock_date = date.today()
    start = base + timedelta(days=7)
    end = base + timedelta(days=45)
    if end < clock_date:
        kind, expired = "historical_search", True
        note = ("建议窗口已早于计划基准日，只能作为历史影像检索；"
                "如需最新时相须另行提交新的成像申请")
    elif start < clock_date <= end:
        kind, expired = "partial_historical", False
        note = ("窗口前半段已成历史，可检索已有景；后半段可作为待成像建议，"
                "但需影像供应商确认到达时刻")
    else:
        kind, expired = "future_tasking", False
        note = "避开雨后 3 天内与云量 >30% 的景；同季对比可剥离物候差异"
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "kind": kind,
        "expired": expired,
        "plan_date": clock,
        "same_season": f"{base.month:02d} 月同季对照优先（云量 <=30%）",
        "note": note,
    }


def _qualified_small_candidates(results: dict) -> dict:
    """B5：唯一资格函数。只认 results.small_candidates，excluded 仅作审计。"""
    events = {str((f.get("properties") or {}).get("event_id"))
              for f in (results.get("events") or [])}
    inputs = list(results.get("small_candidates") or [])
    qualified: list[dict] = []
    rejected: list[dict] = []
    seen: dict[str, str] = {}
    for record in inputs:
        candidate_id = str(record.get("candidate_id") or "")
        area = float(record.get("area_px_ha") or 0.0)
        reason = None
        if not candidate_id:
            reason = "missing_candidate_id"
        elif record.get("blocked_stage") not in (None, "publish_area"):
            reason = "non_candidate_stage"
        elif not (0.2 <= area < 2.0):
            reason = "out_of_area_band"
        elif candidate_id in events:
            reason = "duplicate_of_event"
        elif record.get("geom_utm") is None or getattr(
                record.get("geom_utm"), "is_empty", True):
            reason = "missing_geometry"
        digest = _sha256_bytes(json.dumps(
            {"area": round(area, 4),
             "geom": (record.get("geom_utm").wkb.hex()
                      if record.get("geom_utm") is not None else None)},
            sort_keys=True).encode())
        if reason is None and candidate_id in seen and seen[candidate_id] != digest:
            raise ValueError(f"小斑候选 ID 冲突：{candidate_id}")
        seen[candidate_id] = digest
        if reason:
            rejected.append({"candidate_id": candidate_id or None,
                             "area_px_ha": round(area, 4), "reason": reason})
            continue
        qualified.append(record)
    return {
        "candidates": qualified,
        "rejected": rejected,
        "audit": {
            "input_count": len(inputs),
            "qualified_count": len(qualified),
            "rejected_count": len(rejected),
            "rejected_by_reason": {
                reason: sum(1 for row in rejected if row["reason"] == reason)
                for reason in sorted({row["reason"] for row in rejected})},
            "eligible_ids": sorted(str(r.get("candidate_id")) for r in qualified),
        },
    }


def _stable_candidate_id(record: dict, aoi: str) -> str:
    source = record.get("candidate_pool") or "small_candidate"
    geom = record.get("geom_utm")
    return _candidate_id(aoi, geom, record.get("first_alarm_date"),
                         record.get("confirmed_date")) if geom is not None else None


def _small_candidate_sort_key(record: dict) -> tuple:
    return (-float(record.get("area_px_ha") or 0.0),
            str(record.get("candidate_id") or ""))


def _small_candidate_score_key(record: dict) -> tuple:
    score = record.get("rank_score_continuous")
    missing = score is None
    return (1 if missing else 0, -float(score or 0.0),
            -float(record.get("area_px_ha") or 0.0),
            str(record.get("candidate_id") or ""))


def targeted_review(results: dict, aoi: str,
                    plan_date: str | None = None) -> dict:
    """定向复核任务单（方案 §2.3.4）：Top-15 高分线索 + 5 条小面积/边界待复查。"""
    summary = results.get("summary") or {}
    latest = summary.get("observed_through") or summary.get("baseline_last_date")
    events = sorted(results.get("events") or [],
                    key=lambda f: -float((f.get("properties") or {})
                                         .get("rank_score_continuous") or 0.0))
    top = []
    for feature in events[:15]:
        props = feature.get("properties") or {}
        top.append({
            "event_id": props.get("event_id"),
            "site_track_id": props.get("site_track_id"),
            "rank_score_continuous": props.get("rank_score_continuous"),
            "evidence_tier": props.get("evidence_tier"),
            "area_ha": props.get("area_ha"),
            "centroid_lonlat": props.get("centroid_lonlat"),
            "bbox": props.get("bbox") or _lonlat_bbox(feature),
            "reason": "高分值线索：优先高分/无人机定向复核",
        })
    qualified = _qualified_small_candidates(results)
    candidates = qualified["candidates"]
    eligible_ids = sorted(str(r.get("candidate_id")) for r in candidates)
    area_ranked = sorted(candidates, key=_small_candidate_sort_key)
    score_ranked = sorted(candidates, key=_small_candidate_score_key)
    area_ids = [str(r.get("candidate_id")) for r in area_ranked]
    score_ids = [str(r.get("candidate_id")) for r in score_ranked]
    if set(area_ids) != set(eligible_ids) or set(score_ids) != set(eligible_ids):
        raise ValueError("小斑两池排序前 ID 集不一致")

    def _row(record: dict, rank_key: str) -> dict:
        return {
            "candidate_id": record.get("candidate_id"),
            "area_px_ha": record.get("area_px_ha"),
            "rank_score_continuous": record.get("rank_score_continuous"),
            rank_key: record.get(rank_key),
            "first_alarm_date": record.get("first_alarm_date"),
            "confirmed_date": record.get("confirmed_date"),
            "blocked_stage": record.get("blocked_stage"),
            "blocked_reason": record.get("blocked_reason"),
            "missing_flags": record.get("missing_flags"),
            "bbox": _bbox_lonlat(record),
            "reason": ("面积前五候选：默认排序，用于定向复查"
                       if rank_key == "selection_rank_area"
                       else "综合分前五候选（影子排序，不改变正式发布）"),
        }

    pool = [_row(r, "selection_rank_area") for r in area_ranked[:5]]
    pool_by_score = [_row(r, "selection_rank_score") for r in score_ranked[:5]]
    return {
        "aoi": aoi,
        "generated_at": summary.get("generated_at"),
        "observed_through": summary.get("observed_through"),
        "revisit_window": _revisit_window(latest, plan_date),
        "top_ranked": top,
        "small_patch_pool": pool,
        "small_patch_pool_by_score": pool_by_score,
        "small_patch_audit": {
            **qualified["audit"],
            "area_order_ids": area_ids,
            "score_order_ids": score_ids,
            "id_diff_zero": set(area_ids) == set(score_ids) == set(eligible_ids),
            "default_order": "area",
        },
        "identity_backfill": False,
        "note": "高分/外业配额有限，按本单定向触发；不入单的线索保留在版本快照。",
    }


def _lonlat_bbox(feature: dict) -> list | None:
    geometry = feature.get("geometry") or {}
    coords = geometry.get("coordinates") or []
    xs, ys = [], []

    def _walk(node):
        if isinstance(node, (list, tuple)) and len(node) == 2 \
                and all(isinstance(v, (int, float)) for v in node):
            xs.append(float(node[0]))
            ys.append(float(node[1]))
        elif isinstance(node, (list, tuple)):
            for item in node:
                _walk(item)

    _walk(coords)
    if not xs:
        return None
    return [min(xs), min(ys), max(xs), max(ys)]


def load_inputs(aoi: str, base: Path) -> dict:
    base = Path(base)
    events_path = base / aoi / f"quarry_events_{aoi}.geojson"
    obs_path = base / aoi / f"quarry_observations_{aoi}.json"
    summary_path = base / aoi / f"quarry_summary_{aoi}.json"
    provenance_path = base / aoi / "evidence" / "provenance_manifest.json"
    for path in (events_path, obs_path, summary_path):
        if not path.is_file():
            raise FileNotFoundError(f"缺少输入 {path}")
    events = json.loads(events_path.read_text(encoding="utf-8"))
    observations = json.loads(obs_path.read_text(encoding="utf-8"))
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    provenance = {}
    if provenance_path.is_file():
        provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
    mask_index = None
    index_name = (summary.get("mask_index_file")
                  or f"mask_index_{aoi}.json")
    index_path = base / aoi / Path(str(index_name)).name
    if index_path.is_file():
        mask_index = json.loads(index_path.read_text(encoding="utf-8"))
    small_doc = None
    small_path = base / aoi / "small_candidates.geojson"
    if small_path.is_file():
        small_doc = json.loads(small_path.read_text(encoding="utf-8"))
    return {"events": events.get("features") or [], "observations": observations,
            "summary": summary, "provenance": provenance,
            "mask_index": mask_index,
            "small_candidates_doc": small_doc,
            "provenance_path": provenance_path if provenance_path.is_file() else None}


def build_package(aoi: str, inputs: dict, run_id: str,
                  base: Path | None = None,
                  plan_date: str | None = None,
                  identity_path: Path | str | None = None,
                  require_inputs: bool = False) -> dict:
    prov_by_id = {e["event_id"]: e for e in inputs["provenance"].get("events") or []}
    mask_index = inputs.get("mask_index")
    if mask_index is not None:
        required = ("version", "transform", "width", "height", "days", "events")
        if any(key not in mask_index for key in required):
            raise ValueError("掩膜索引缺少必要字段，拒绝构包")
        if mask_index.get("version") != "yt-mask-index-v1":
            raise ValueError(f"掩膜索引版本不支持：{mask_index.get('version')}")
    if require_inputs:
        # 07/09：新矿带包必须同时带双期掩膜索引与小斑附件（允许合法空集合）；
        # 历史包只读兼容，不经过该入口。
        if mask_index is None:
            raise ValueError("新包缺少双期掩膜索引，拒绝构包")
        if inputs.get("small_candidates_doc") is None:
            raise ValueError("新包缺少小斑候选附件，拒绝构包")
    candidates, events, scenes = [], [], {}
    for feature in inputs["events"]:
        props = dict(feature["properties"])
        event_id = props["event_id"]
        prov = prov_by_id.get(event_id) or {}
        geom_sha = (prov.get("geom") or {}).get("sha256") or _sha256_bytes(
            _canonical(feature["geometry"]).encode())
        mask_sha = (prov.get("mask") or {}).get("sha256")
        common = {
            "id": event_id,
            "event_id": event_id,
            "scene_ids": props.get("scene_ids") or [],
            "first_alarm_date": props.get("first_alarm_date"),
            "confirmed_date": props.get("confirmed_date"),
            "geom_sha256": geom_sha,
            "mask_sha256": mask_sha,
            "valid_ratio": props.get("valid_ratio_latest"),
            # T1：两端都要带最新有效观测日，供按日取有效掩膜。
            "latest_valid_obs_date": props.get("latest_valid_obs_date"),
            "area_m2_utm32651": props.get("area_m2_utm32651"),
            "area_px_ha": props.get("area_px_ha"),
            "area_rel_error": props.get("area_rel_error"),
            # T4：候选与事件两端携带同一版本 temporal，缺省保持原值。
            "temporal": props.get("temporal"),
        }
        candidates.append({
            "type": "Feature",
            "geometry": feature["geometry"],
            "properties": {
                **common,
                "aoi": aoi,
                "area_ha": props.get("area_ha"),
                "scene_type": props.get("scene_type"),
                "evidence_tier": props.get("evidence_tier"),
                "priority": props.get("priority"),
                "rank_score_continuous": props.get("rank_score_continuous"),
                "evidence_coverage": props.get("evidence_coverage"),
                "rank_components": props.get("rank_components"),
                "edge_adjacency": props.get("edge_adjacency"),
                "core_min_dist_m": props.get("core_min_dist_m"),
                "first_visible_date": props.get("first_visible_date"),
                "last_unseen_date": props.get("last_unseen_date"),
                "latest_active_date": props.get("latest_active_date"),
                "change_interval": props.get("change_interval"),
                "albedo_baseline": props.get("albedo_baseline"),
                "ndvi_baseline": props.get("ndvi_baseline"),
                "delta_albedo": props.get("delta_albedo"),
                "delta_ndvi": props.get("delta_ndvi"),
                "delta_bsi": props.get("delta_bsi"),
                "terrain_unknown": props.get("terrain_unknown"),
                "worldcover": props.get("worldcover"),
            },
        })
        events.append({
            "id": event_id,
            "title": f"{aoi} 疑似采石面扩边 {event_id}",
            "domain": "land",
            "source_type": "yantai_open_watch",
            "geometry": feature["geometry"],
            "area_ha": props.get("area_ha"),
            "priority": props.get("priority"),
            "evidence_tier": props.get("evidence_tier"),
            "rule_score": None,
            "rank_score_continuous": props.get("rank_score_continuous"),
            "evidence_coverage": props.get("evidence_coverage"),
            "edge_adjacency": props.get("edge_adjacency"),
            "core_min_dist_m": props.get("core_min_dist_m"),
            "activity_status": props.get("activity_status") or "疑似采石面扩边（双期确认）",
            "compliance_status": "许可待核",
            "observation_status": "valid",
            "quality": {"valid_ratio": props.get("valid_ratio_latest")},
            "disposition_status": "待研判",
            "baseline_last_date": props.get("baseline_last_date"),
            "first_alarm_date": props.get("first_alarm_date"),
            "first_visible_date": props.get("first_visible_date"),
            "last_unseen_date": props.get("last_unseen_date"),
            "latest_active_date": props.get("latest_active_date"),
            # T2/T3：末次可靠活跃日单列，云/缺测观测日不能顶替。
            "last_active_date": (props.get("last_active_date")
                                 or props.get("latest_active_date")),
            "change_interval": props.get("change_interval"),
            "confirmed_date": props.get("confirmed_date"),
            "latest_obs_date": props.get("latest_obs_date"),
            "confirm_count": props.get("confirm_count"),
            "confirm_scene_ids": props.get("confirm_scene_ids"),
            "slope_deg": props.get("slope_deg"),
            "tpi_abs_m": props.get("tpi_abs_m"),
            "centroid_lonlat": props.get("centroid_lonlat"),
            **common,
        })
        events[-1]["temporal"] = props.get("temporal")
        for scene_id in props.get("scene_ids") or []:
            scenes.setdefault(scene_id, {"id": scene_id})

    # 三层稳定身份：地点轨迹跨批次继承，geometry 快照号绑定本次 run。
    # T4：构包绝不隐式写正式注册表。未显式给路径时，先在 base/.identity/<run>
    # 复制一份候选表，在副本上分配身份；正式提交由 release 事务协议完成。
    ident_by_event: dict[str, dict] = {}
    identity_error = None
    identity_meta: dict = {}
    try:
        from . import site_tracks

        formal = site_tracks.registry_path()
        if identity_path is None:
            scratch_root = Path(base or CACHE_BASE) / ".identity" / run_id
            scratch_root.mkdir(parents=True, exist_ok=True)
            candidate_path = scratch_root / "registry.json"
            if formal.exists():
                shutil.copyfile(formal, candidate_path)
            identity_meta = {
                "formal_registry": str(formal),
                "candidate_registry": str(candidate_path),
                "existed": formal.exists(),
                "expected_sha256": (
                    hashlib.sha256(formal.read_bytes()).hexdigest()
                    if formal.exists() else None),
            }
        else:
            identity_meta = {
                "formal_registry": str(formal),
                "candidate_registry": str(Path(identity_path)),
                "existed": formal.exists(),
                "expected_sha256": (
                    hashlib.sha256(formal.read_bytes()).hexdigest()
                    if formal.exists() else None),
            }
        ident_by_event = site_tracks.assign_tracks(
            candidates, run_id, path=Path(identity_meta["candidate_registry"]))
    except Exception as exc:  # noqa: BLE001 - 失败只留诊断草稿，正式发布由门禁拒绝
        identity_error = f"{type(exc).__name__}: {str(exc)[:300]}"
        print(f"[site_tracks] 身份继承失败 {run_id}: {identity_error}", flush=True)
    for item in candidates:
        props = item.get("properties") or {}
        ident = ident_by_event.get(str(props.get("id") or ""))
        if ident:
            props.update(ident)
        # T1：真实双期掩膜优先；缺索引/前态时 null 并写明原因。
        props["period_change"] = _period_change_for(
            props.get("previous_utm_polygon"), item.get("geometry"),
            {**props, "previous_observed_at": props.get("previous_observed_at")},
            mask_index, str(props.get("event_id") or props.get("id") or ""))
        props.pop("previous_utm_polygon", None)
    for event in events:
        ident = ident_by_event.get(str(event.get("id") or ""))
        if ident:
            event.update(ident)
            event["title"] = f"{aoi} 疑似采石面扩边 {event.get('site_track_id')}"
        event["period_change"] = _period_change_for(
            event.get("previous_utm_polygon"), event.get("geometry"),
            event, mask_index, str(event.get("id") or ""))
        event.pop("previous_utm_polygon", None)

    summary = inputs["summary"]
    model_version = summary.get("model_version")
    # 时间口径解耦：source_as_of 与 observed_through 都必须是真实成像日，
    # 不再回退“运行当天”；latest_evidence_date 单独记录事件最新证据日。
    observed_through = str(summary.get("observed_through") or "")[:10] or max(
        (str(ob.get("date") or "")[:10]
         for ob in (inputs["observations"].get("items") or [])), default="")
    source_as_of = observed_through or max(
        (str(e["properties"].get("confirmed_date") or "")[:10]
         for e in inputs["events"]), default="")
    latest_evidence = max(
        (str(e["properties"].get("confirmed_date") or "")[:10]
         for e in inputs["events"]), default="") or None
    manifest_extra = {
        "evidence_mode": "real_open_watch",
        "model_version": model_version or "yantai-open-quarry-v2",
        "aoi": aoi,
        "observed_through": observed_through or None,
        "latest_evidence_date": latest_evidence,
        "identity_status": "failed" if identity_error else "ok",
        "identity_error": identity_error,
        "require_site_track": True,
        "thresholds": summary.get("settings"),
        "baseline_years": summary.get("baseline_years"),
        "baseline_last_date": summary.get("baseline_last_date"),
        "cache_dir": summary.get("cache_dir"),
        "provenance_manifest": "provenance_manifest.json",
        # 新版矿带契约：小斑、轨迹历史与注册表快照必须随包，缺一项发布校验即拒收。
        "required_attachments": ["small_candidates.geojson", "track_history.json",
                                 "site_tracks_registry.json"],
        "scale_policy": "Earth Search sentinel-2-l2a COG 已应用 BOA offset，统一 DN*0.0001；不写死 -0.1",
        "limitations": [
            "公开 Sentinel-2 20 m 分析粒度：只表达地表变化线索，不作违法结论。",
            "合规状态在许可资料未取得前固定为“许可待核”。",
            ("图斑以同像元两期复现定界，参与事件确认的成像需覆盖足够的有效图斑像元。"
             if model_version else "事件需两期独立成像（间隔≥15 天、图斑有效率≥70%）确认。"),
            "WorldCover 2021 仅作地类背景提示，不替代当期光学判断。",
            "地形缺失时标记 terrain_unknown，不外推坡度结论。",
        ],
    }
    provenance_doc = inputs["provenance"] or {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "aoi": aoi, "events": [],
    }
    extra = {"provenance_manifest.json": provenance_doc}
    small_doc = inputs.get("small_candidates_doc")
    if small_doc is not None:
        small_meta = _validate_small_candidates_doc(small_doc, aoi, run_id)
        extra["small_candidates.geojson"] = small_doc
        manifest_extra["small_candidates"] = small_meta
    # T4：按站点索引的冻结历史轨迹随版本包固化，供时间线与补查复用。
    if identity_error is None:
        try:
            from . import site_tracks

            track_ids = {str(e.get("site_track_id")) for e in events
                         if e.get("site_track_id")}
            registry = site_tracks.track_history(
                track_ids, path=Path(identity_path) if identity_path else None)
            grouped: dict[str, dict] = {}
            for event in events:
                track_id = event.get("site_track_id")
                if not track_id:
                    continue
                track = registry.get(track_id) or {}
                entry = grouped.setdefault(str(track_id), {
                    "site_track_id": track_id,
                    "episodes": track.get("episodes") or [],
                    "lineage": track.get("lineage") or [],
                    "needs_review": bool(track.get("needs_review")),
                    "observations": [],
                })
                entry["observations"].append({
                    "run_id": run_id,
                    "event_id": event.get("id"),
                    "episode_id": event.get("episode_id"),
                    "polygon_ver_id": event.get("polygon_ver_id"),
                    "first_visible_date": event.get("first_visible_date"),
                    "first_confirm_date": event.get("first_confirm_date")
                    or event.get("confirmed_date"),
                    "last_active_date": event.get("last_active_date"),
                    "latest_valid_obs_date": event.get("latest_valid_obs_date"),
                    "last_attempt_date": event.get("last_attempt_date"),
                    "last_unseen_date": event.get("last_unseen_date"),
                    "temporal": event.get("temporal"),
                    "area_ha": event.get("area_ha"),
                    "geom_sha256": (event.get("geom_sha256")
                                    or (event.get("properties") or {}).get("geom_sha256")),
                    "quality": event.get("quality"),
                    "period_change": event.get("period_change"),
                })
            extra["track_history.json"] = {
                "run_id": run_id,
                "as_of": source_as_of or None,
                "scope": ("按 site_track_id 汇总跨批次期次与本批观测；"
                          "缺历史时 observations 只有本批，不补造"),
                "tracks": [grouped[key] for key in sorted(grouped)],
            }
            registry = site_tracks.track_history(
                None, path=Path(identity_meta["candidate_registry"]))
            extra["site_observability.json"] = _site_observability(
                registry, mask_index)
        except Exception as exc:  # noqa: BLE001 - 历史附件失败不伪造
            extra["track_history.json"] = {
                "run_id": run_id, "as_of": source_as_of or None,
                "tracks": [], "error": f"{type(exc).__name__}: {str(exc)[:300]}",
            }
    # 审计附件随版本包固化：漏斗、分面积档、定向复核任务单。
    for name in ("funnel_stats.json", "area_strata.json", "targeted_review.json"):
        path = Path(base) / aoi / name if base is not None else None
        if path is not None and path.is_file():
            try:
                extra[name] = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
    # B4：任务单在身份分配前生成，这里按 event_id 回填最终站点身份；
    # 校验和在写包时统一重算，避免附件与 events_snapshot 身份不一致。
    review_doc = extra.get("targeted_review.json")
    if isinstance(review_doc, dict):
        if plan_date:
            review_doc["revisit_window"] = _revisit_window(
                review_doc.get("observed_through")
                or inputs["summary"].get("observed_through"), plan_date)
        by_event = {str(e.get("id")): e for e in events}
        backfilled = 0
        for item in review_doc.get("top_ranked") or []:
            event = by_event.get(str(item.get("event_id")))
            if not event:
                continue
            if event.get("site_track_id"):
                item["site_track_id"] = event["site_track_id"]
                item["episode_id"] = event.get("episode_id")
                item["polygon_ver_id"] = event.get("polygon_ver_id")
                backfilled += 1
        review_doc["identity_backfill"] = backfilled
        review_doc["identity_status"] = "failed" if identity_error else "ok"
        extra["handoff_joins.json"] = _handoff_joins(
            events, candidates, review_doc, source_as_of, plan_date)
    sources = {}
    for event in events:
        source = str((event.get("period_change") or {}).get(
            "valid_region_source") or
            ("unavailable" if (event.get("period_change") or {}).get("available") is False
             else "unknown"))
        sources[source] = sources.get(source, 0) + 1
    manifest_extra["period_change_sources"] = sources
    if mask_index is not None and sources.get("polygon_fallback"):
        raise ValueError("新包仍存在 polygon_fallback 可比较记录，拒绝构包")
    package = {
        "run_id": run_id,
        "trigger": "open-watch-manual",
        "source_as_of": source_as_of,
        "scenes": list(scenes.values()),
        "observations": inputs["observations"].get("items") or [],
        "candidates": candidates,
        "events": events,
        "manifest_extra": manifest_extra,
        "extra_files": extra,
        "identity": identity_meta,
    }
    return package


def publish_from_files(aoi: str, base: Path = OUT_BASE, run_id: str | None = None,
                       dry_run: bool = False, allow_empty: bool = False,
                       plan_date: str | None = None) -> dict:
    from app import yantai_release

    inputs = load_inputs(aoi, base)
    run_id = run_id or f"yt-nrt-{datetime.now().strftime('%Y%m%d-%H%M%S')}-openw"
    # T4：构包阶段只在隔离副本分配身份；正式表由发布事务在最后原子替换。
    package = build_package(aoi, inputs, run_id, base=Path(base),
                            plan_date=plan_date, require_inputs=True)
    if package["manifest_extra"].get("identity_status") == "failed" and not dry_run:
        # B4：身份失败的包只能是诊断草稿，正式发布由门禁拒绝。
        raise RuntimeError(
            "站点身份分配失败，禁止正式发布："
            + str(package["manifest_extra"].get("identity_error") or "unknown"))
    cache_dir = str(inputs["summary"].get("cache_dir") or "")
    if not (cache_dir and Path(cache_dir).is_dir()):
        # 跨机部署时 summary 里可能留着导出机的绝对路径，回退到相对目录。
        cache_dir = str(CACHE_BASE / aoi)
    cutoff = str(package["source_as_of"] or "")[:10]
    if cache_dir and Path(cache_dir).is_dir():
        from . import open_s2_cache

        for scene in open_s2_cache.load_manifest(cache_dir)["scenes"]:
            scene_date = str(scene.get("date") or "")[:10]
            # B1：构包只引用截止前参与本次计算的场景，未来景不进入版本包。
            if cutoff and scene_date and scene_date > cutoff:
                continue
            package["scenes"].append({
                "id": scene["scene_id"],
                "tile": scene.get("tile"),
                "datetime": scene.get("datetime"),
                "cloud_cover": scene.get("cloud_cover"),
                "valid_ratio": scene.get("valid_ratio"),
            })
    candidates_doc = {"type": "FeatureCollection", "name": "yantai_open_candidates",
                      "features": package["candidates"]}
    events_doc = {"run_id": run_id, "as_of": package["source_as_of"],
                  "items": package["events"]}
    observations_doc = {"run_id": run_id, "as_of": package["source_as_of"],
                        "items": package["observations"]}
    manifest = {
        "run_id": run_id, "product": "yantai_nrt_release",
        "trigger": package["trigger"], "source_as_of": package["source_as_of"],
        "scale_offset": {"reflectance": "DN*0.0001（Earth Search 已应用 BOA offset）"},
        "model_version": package["manifest_extra"]["model_version"],
        "limitations": package["manifest_extra"]["limitations"],
        **package["manifest_extra"],
    }
    if dry_run:
        gate = yantai_release.gate_check(manifest, candidates_doc, events_doc,
                                         observations_doc)
        synced = yantai_release.select_synced_events(package["events"])
        identity = package.get("identity") or {}
        scratch = Path(identity.get("candidate_registry") or "").parent             if identity.get("candidate_registry") else None
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
        return {"dry_run": True, "run_id": run_id,
                "identity_existed": identity.get("existed"),
                "identity_registry": identity.get("candidate_registry"),
                "formal_registry_sha256": identity.get("expected_sha256"),
                "candidates": len(package["candidates"]),
                "events": len(package["events"]),
                "synced_events": len(synced),
                "synced_ids": [e["id"] for e in synced],
                "observations": len(package["observations"]),
                "source_as_of": package["source_as_of"],
                "gate": gate}
    return yantai_release.publish(
        run_id=run_id, trigger=package["trigger"],
        source_as_of=package["source_as_of"], scenes=package["scenes"],
        observations=package["observations"], candidates=package["candidates"],
        events=package["events"], manifest_extra=package["manifest_extra"],
        extra_files=package["extra_files"], sync_db=True,
        allow_empty_override=allow_empty,
        override_reason="open-watch 空批次" if allow_empty else "",
        registry_commit=package.get("identity") or None)


def available_mb() -> float | None:
    """Linux 可用内存（MB）；非 Linux 或读取失败返回 None。"""
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                return float(line.split()[1]) / 1024.0
    except OSError:
        return None
    return None


def ensure_capacity(min_free_mb: float | None = None) -> float | None:
    """检测前内存闸：峰值约 1.0–1.4 GB，1.6 GB 小机器上必须先扩容或异地算。

    2026-12-10 在 1.6 GB / 无 swap 的 police-prod 上直接跑全量检测触发全局
    OOM，整机 SSH/HTTP 失联约 20 分钟。默认保留 1400 MB 可用内存才允许跑。
    """
    threshold = min_free_mb
    if threshold is None:
        try:
            threshold = float(os.environ.get("YANTAI_OPEN_WATCH_MIN_FREE_MB", "1400"))
        except ValueError:
            threshold = 1400.0
    free = available_mb()
    if free is not None and free < threshold:
        raise RuntimeError(
            f"可用内存 {free:.0f} MB 低于检测下限 {threshold:.0f} MB："
            "本机跑全量采石带检测会触发 OOM。请在工作站执行检测后上传版本包，"
            "或扩容内存；确认要强跑时设 YANTAI_OPEN_WATCH_MIN_FREE_MB=0。")
    return free


def run(aoi: str = "mining_belt", as_of: str | None = None,
        publish: bool = True, run_id: str | None = None,
        evidence: bool = True, max_events: int = 10) -> dict:
    """检测 + 可选证据 + 发布。供 app/yantai_nrt.py 定时调用。"""
    from .quarry_watch import Detector, Settings

    ensure_capacity()
    cache_dir = CACHE_BASE / aoi
    out_dir = OUT_BASE / aoi
    run_id = run_id or f"yt-nrt-{datetime.now().strftime('%Y%m%d-%H%M%S')}-openw"
    detector = Detector(cache_dir=cache_dir, settings=Settings(),
                        as_of=as_of or None)
    results = detector.detect()
    plan_date = datetime.now().date().isoformat()
    paths = write_detection_outputs(results, aoi, out_dir, plan_date=plan_date,
                                    run_id=run_id)
    evidence_info = None
    if evidence and results["events"]:
        evidence_info = detector.write_evidence(results, out_dir / "evidence",
                                                max_events=max_events)
        try:
            evidence_info["previews"] = detector.write_10m_previews(
                results, out_dir / "evidence", max_events=max_events)
        except Exception as exc:  # 预览失败不阻断发布
            evidence_info["previews"] = {"error": f"{type(exc).__name__}: {exc}"}
    result = {"aoi": aoi, "events": len(results["events"]),
              "excluded": len(results["excluded"]), "files": paths,
              "evidence": evidence_info}
    if publish and results["events"]:
        result["release"] = publish_from_files(aoi, OUT_BASE, run_id=run_id,
                                              plan_date=plan_date)
    elif publish:
        result["release"] = {"skipped": "no_confirmed_events"}
    return result
