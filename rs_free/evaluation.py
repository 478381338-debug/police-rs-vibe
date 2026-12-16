"""T09 独立核验、漏检复盘与新旧算法对照（不伪造真值）。"""
from __future__ import annotations

import csv
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np

from .util import now_iso, write_json, write_jsonl

SAMPLE_TARGETS = [
    ("new_open_pit", 30, "新增露天"),
    ("old_mine_expansion", 30, "扩张"),
    ("remining", 20, "复采"),
    ("underground_deformation", 20, "地下相关形变"),
    ("beach_dry_mining", 30, "岸滩"),
    ("in_water_mining", 20, "水中"),
    ("agri_construction_disturbance", 80, "农业与建设干扰"),
    ("natural_hydrology_disturbance", 60, "自然水文干扰"),
    ("no_alarm_sample", 60, "无报警抽查"),
]


def wilson_ci(k: int, n: int, z: float = 1.96) -> list[float] | None:
    if n <= 0:
        return None
    p = k / n
    den = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / den
    half = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n) / den
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


def _read_csv(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _load_polygons(path: Path, names: list[str] | None = None) -> list[dict]:
    if not path or not Path(path).is_file():
        return []
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    if "features" in doc:
        return doc["features"]
    if "events" in doc:
        return [{"type": "Feature", "properties": e, "geometry": e.get("geometry")}
                for e in doc["events"] if e.get("geometry")]
    if "items" in doc:
        return [{"type": "Feature", "properties": e, "geometry": e.get("geometry")}
                for e in doc["items"] if e.get("geometry")]
    return []


def match_points_to_polygons(points: list[dict], polygons: list[dict],
                             radius_m: float = 100.0) -> dict[str, Any]:
    from shapely.geometry import Point, shape
    from shapely.ops import transform as shp_transform
    from pyproj import Transformer
    fwd = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
    geoms = []
    for f in polygons:
        g = f.get("geometry")
        if not g:
            continue
        try:
            ug = shp_transform(fwd.transform, shape(g))
            if not ug.is_valid:
                ug = ug.buffer(0)
            geoms.append((f.get("properties") or {}, ug))
        except Exception:  # noqa: BLE001
            continue
    rows = []
    pos_hit = neg_hit = 0
    pos_total = neg_total = 0
    for p in points:
        kind = p.get("kind") or ("positive" if p.get("label") == "positive" else "negative")
        try:
            x, y = fwd.transform(float(p.get("lon")), float(p.get("lat")))
            pt = Point(x, y)
        except Exception:  # noqa: BLE001
            continue
        best = None
        for props, g in geoms:
            d = float(g.distance(pt))
            if best is None or d < best[0]:
                best = (d, props)
        matched = best is not None and best[0] <= radius_m
        if kind in ("positive", "verified_positive"):
            pos_total += 1
            pos_hit += int(matched)
        else:
            neg_total += 1
            neg_hit += int(matched)
        rows.append({
            "point_id": p.get("point_id") or p.get("event_id"),
            "kind": kind, "lon": float(p.get("lon")) if p.get("lon") else None,
            "lat": float(p.get("lat")) if p.get("lat") else None,
            "matched": matched,
            "distance_m": round(best[0], 1) if best else None,
            "event_id": (best[1].get("event_id") or best[1].get("id")) if matched else None,
            "radius_m": radius_m,
        })
    return {
        "radius_m": radius_m,
        "positives": pos_total, "positives_hit": pos_hit,
        "negatives": neg_total, "negatives_hit": neg_hit,
        "point_recall_proxy": round(pos_hit / pos_total, 4) if pos_total else None,
        "point_recall_proxy_ci95": wilson_ci(pos_hit, pos_total),
        "negative_hit_rate": round(neg_hit / neg_total, 4) if neg_total else None,
        "negative_hit_rate_ci95": wilson_ci(neg_hit, neg_total),
        "rows": rows,
        "note": "点参考命中率为历史参考点代理指标，不是现场真值召回率；负点为难负参考",
    }


def summarize_samples(root: Path) -> dict[str, Any]:
    field = _read_csv(root / "data/yantai_samples/field_verification_30_20261209.csv")
    verified = _read_csv(root / "data/yantai_samples/verified_labels.csv")
    blind_p = root / "data/yantai_samples/blind60/READINESS.json"
    blind = json.loads(blind_p.read_text("utf-8")) if blind_p.is_file() else {}
    counts = Counter()
    for row in verified:
        reason = (row.get("reason_code") or "").upper()
        if "MINE" in reason or "PIT" in reason:
            counts["historical_visual_positive"] += 1
        elif row.get("label") == "positive":
            counts["historical_visual_positive"] += 1
        else:
            counts["historical_visual_negative"] += 1
    counts["field_points_total"] = len(field)
    counts["field_labels_nonempty"] = sum(
        1 for r in field if (r.get("field_label") or "").strip())
    counts["blind60_tasks"] = blind.get("n_tasks", 0)
    counts["blind60_human_labels_present"] = bool(blind.get("human_labels_present"))
    counts["blind60_m2_gate_passed"] = bool(blind.get("m2_gate_passed"))
    plan = []
    for code, target, label in SAMPLE_TARGETS:
        plan.append({
            "code": code, "label": label, "target": target,
            "available_independent": 0,
            "gap": target,
            "note": "尚无独立现场/正确时间回执" if code not in
                    ("agri_construction_disturbance", "natural_hydrology_disturbance")
                    else "仅有历史目视/难负参考，未形成独立现场集",
        })
    return {
        "counts": dict(counts),
        "current_truth_sources": {
            "verified_labels": "37 条历史高分目视记录（Wayback/Maxar），不等于当前现场真值",
            "field_30": "现场表 30 点，field_label 为空，禁止代填",
            "blind60": "60 项盲测包齐全但无双人结果，m2_gate_passed=false",
        },
        "sample_build_plan": plan,
        "sample_target_total": sum(x[1] for x in SAMPLE_TARGETS),
        "independent_verified_samples": 0,
        "metrics_claimed": False,
    }


def evaluate_candidates(root: str | Path, run_dir: str | Path,
                        as_of: str = "2026-09-22") -> dict[str, Any]:
    root = Path(root).resolve()
    run_dir = Path(run_dir)
    old_poly = _load_polygons(
        root / "data/yantai_releases/yt-nrt-20261210-022000-openw/candidates.geojson")
    new_poly = _load_polygons(run_dir / "mining_old_events.geojson")
    behavior_p = run_dir / "mining_behavior_results.json"
    behavior = json.loads(behavior_p.read_text("utf-8")) if behavior_p.is_file() else {}
    field = _read_csv(root / "data/yantai_samples/field_verification_30_20261209.csv")
    verified = _read_csv(root / "data/yantai_samples/verified_labels.csv")
    old_eval = match_points_to_polygons(field, old_poly, 100.0)
    new_eval = match_points_to_polygons(field, new_poly, 100.0)
    # 历史 37 条目视记录只报告覆盖/可匹配性，不作为当前真值
    old_verified = match_points_to_polygons(verified, old_poly, 100.0)
    new_verified = match_points_to_polygons(verified, new_poly, 100.0)
    result = {
        "task_id": "T09", "generated_at": now_iso(), "as_of": as_of,
        "verification_status": "unverified",
        "verification_note": (
            "尚无现场核验标签与双人盲测结果；以下点参考命中率仅作算法对照代理指标，"
            "禁止填作真实召回率/精确率。"),
        "old_release_eval": old_eval,
        "new_result_eval": new_eval,
        "historical_visual_records_eval": {
            "old": old_verified, "new": new_verified,
            "note": "37 条历史目视记录（2023 影像）与当前窗口不同，不能当现势真值",
        },
        "samples": summarize_samples(root),
        "behavior_summary": {
            code: {"status": info.get("status"),
                   "funnel": info.get("funnel"),
                   "note": info.get("note")}
            for code, info in (behavior.get("branches") or {}).items()
        },
        "blind60": {
            "human_labels_present": False, "m2_gate_passed": False,
            "note": "盲测 READINESS 显示未完成双人标注，禁止宣称达标",
        },
        "upgrade_gate": {
            "passed": False,
            "reasons": [
                "无独立现场可观测正例",
                "无盲测双人 κ",
                "样本建设 350 目标未积累",
                "字段 field_label 为空",
            ],
        },
        "sampling_frame": build_stratified_sampling_frame(root, run_dir),
    }
    write_json(run_dir / "evaluation.json", result)
    return result


def build_stratified_sampling_frame(root: Path, run_dir: Path,
                                    seed: int = 20261216) -> dict[str, Any]:
    """手册 11.1：按 8 层构建独立分层抽样框与待核任务（绝不编造人工标签）。"""
    import random

    rng = random.Random(seed)
    diag = (json.loads((run_dir / "mining_old_diagnostics.json").read_text("utf-8"))
            if (run_dir / "mining_old_diagnostics.json").is_file() else {})
    fused = (json.loads((run_dir / "events_fused.json").read_text("utf-8"))
             if (run_dir / "events_fused.json").is_file() else {})
    river_cov = (json.loads((run_dir / "river_coverage.json").read_text("utf-8"))
                 if (run_dir / "river_coverage.json").is_file() else {})

    records = fused.get("records") or []
    excl = diag.get("excluded") or []
    events = diag.get("events") or []

    # 1) 全量合格记录（修复原 [:200] 截断导致末尾 99 条被排除），逐条记录去重明细
    from shapely.geometry import Point, box, mapping, shape
    from shapely.ops import transform as shp_transform, unary_union
    from pyproj import Transformer

    to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
    to_wgs = Transformer.from_crs("EPSG:32651", "EPSG:4326", always_xy=True)
    eligible_alarms = []
    alarm_excluded = []
    seen_alarm_keys: set[str] = set()
    alarm_geoms_utm = []
    for r in records:
        eid = r.get("event_id")
        geom = r.get("geometry")
        if not eid or not geom:
            alarm_excluded.append({"event_id": eid, "reason": "missing_geometry_or_id"})
            continue
        dedupe_k = f"{r.get('domain')}|{r.get('behavior_type')}|{r.get('site_track_id') or eid}"
        if dedupe_k in seen_alarm_keys:
            alarm_excluded.append({"event_id": eid, "reason": "duplicate_site_track"})
            continue
        seen_alarm_keys.add(dedupe_k)
        eligible_alarms.append({
            "id": eid, "domain": r.get("domain"),
            "behavior_type": r.get("behavior_type"), "geometry": geom,
        })
        try:
            alarm_geoms_utm.append(shp_transform(to_utm.transform, shape(geom)))
        except Exception:  # noqa: BLE001
            pass

    # 2) 在投影坐标系内对有效监测掩膜扣除警报外包生成无报警随机单元
    alarm_union = unary_union(alarm_geoms_utm).buffer(100.0) if alarm_geoms_utm else None
    mb_minx, mb_miny = to_utm.transform(120.15, 37.08)
    mb_maxx, mb_maxy = to_utm.transform(120.36, 37.21)
    cell_m = 500.0
    clear_pool = []
    idx_cell = 0
    for _ in range(120):
        cx = rng.uniform(mb_minx + 300, mb_maxx - 300)
        cy = rng.uniform(mb_miny + 300, mb_maxy - 300)
        cell = box(cx - cell_m / 2, cy - cell_m / 2, cx + cell_m / 2, cy + cell_m / 2)
        if alarm_union is not None and cell.intersects(alarm_union):
            continue
        idx_cell += 1
        lon, lat = to_wgs.transform(cx, cy)
        g_wgs = shp_transform(to_wgs.transform, cell)
        clear_pool.append({
            "id": f"CLEAR-UTM-{idx_cell:02d}",
            "lon": round(lon, 6), "lat": round(lat, 6),
            "geometry": mapping(g_wgs),
        })
        if len(clear_pool) >= 24:
            break

    # 3) SAR 异常但光学弱层只纳入真正有 SAR 目标的河段/图斑
    sar_doc = (json.loads((run_dir / "river_sar_branch.json").read_text("utf-8"))
               if (run_dir / "river_sar_branch.json").is_file() else {})
    raw_sar_segs = sar_doc.get("segments") or {}
    if isinstance(raw_sar_segs, dict):
        sar_targets_by_seg = {
            sid: int((seg or {}).get("targets_count") or (seg or {}).get("targets") or 0)
            for sid, seg in raw_sar_segs.items()
        }
    else:
        sar_targets_by_seg = {
            seg.get("segment_id"): int(seg.get("targets_count") or seg.get("targets") or 0)
            for seg in raw_sar_segs if isinstance(seg, dict)
        }

    strata_pools = {
        "alarm_published": eligible_alarms,
        "blocked_publish_area": [
            {"id": e.get("candidate_id") or f"EXCL-AREA-{i+1:03d}",
             "blocked_stage": e.get("blocked_stage"), "area_ha": e.get("area_px_ha"),
             "geometry": e.get("geometry")}
            for i, e in enumerate(excl) if e.get("blocked_stage") == "publish_area"
        ],
        "blocked_landcover": [
            {"id": e.get("candidate_id") or f"EXCL-LC-{i+1:03d}",
             "blocked_stage": e.get("blocked_stage"), "worldcover": e.get("worldcover"),
             "geometry": e.get("geometry")}
            for i, e in enumerate(excl) if e.get("blocked_stage") == "landcover"
        ],
        "single_hit_short_span": [
            {"id": f"SHORT-{i+1:03d}", "area_ha": s.get("area_px_ha"),
             "blocked_stage": s.get("blocked_stage"), "first_alarm_date": s.get("first_alarm_date"),
             "geometry": s.get("geometry")}
            for i, s in enumerate(diag.get("short_time_pool") or [])
        ],
        "far_from_known_core": [
            {"id": e.get("candidate_id") or f"FAR-{i+1:03d}",
             "core_min_dist_m": e.get("core_min_dist_m"), "geometry": e.get("geometry")}
            for i, e in enumerate(excl) if e.get("blocked_stage") == "context"
        ],
        "sar_anomaly_optical_weak": [
            {"id": seg.get("segment_id"), "source_mode": seg.get("source_mode"),
             "optical_common_valid_ratio": seg.get("optical_common_valid_ratio"),
             "sar_common_valid_ratio": seg.get("sar_common_valid_ratio"),
             "sar_targets_count": sar_targets_by_seg.get(seg.get("segment_id"), 0)}
            for seg in (river_cov.get("segments") or [])
            if seg.get("optical_branch_usable") is False
            and seg.get("sar_branch_usable") is True
            and (sar_targets_by_seg.get(seg.get("segment_id"), 0) > 0 or int(seg.get("candidates") or 0) > 0)
        ],
        "historical_active_clear_now": [
            {"id": ev.get("event_id") or "S7-VALID-CLEAR-CORE",
             "scope": "mining_belt", "geometry": ev.get("geometry"),
             "note": "历史裸面已复绿/无新扰动对照区域"}
            for ev in events[:3]
        ] or [{"id": "S7-VALID-CLEAR-CORE", "scope": "mining_belt", "note": "无现存可对比轨迹，保留核查"}],
        "valid_clear_random_grid": clear_pool,
    }

    target_k = {
        "alarm_published": 15,
        "blocked_publish_area": 10,
        "blocked_landcover": 10,
        "single_hit_short_span": 8,
        "far_from_known_core": 5,
        "sar_anomaly_optical_weak": 4,
        "historical_active_clear_now": 3,
        "valid_clear_random_grid": 8,
    }

    summary = {}
    pending_tasks = []
    blind_export = []
    blind_idx = 0
    for stratum, pool in strata_pools.items():
        pop_n = len(pool)
        k = min(pop_n, target_k.get(stratum, 5))
        sampled = rng.sample(pool, k) if k > 0 else []
        prob = round(k / pop_n, 4) if pop_n > 0 else None
        summary[stratum] = {
            "population_size": pop_n,
            "sample_size": k,
            "sampling_probability": prob,
            "sampled_ids": [item.get("id") for item in sampled],
        }
        for item in sampled:
            blind_idx += 1
            blind_id = f"BLIND-{seed}-{blind_idx:04d}"
            pending_tasks.append({
                "task_id": f"SAMPLE-{stratum.upper()}-{item.get('id')}",
                "blind_id": blind_id,
                "stratum": stratum,
                "sampling_probability": prob,
                "seed": seed,
                "item": item,
                "human_label": None,
                "reviewer_a": None,
                "reviewer_b": None,
                "adjudicator": None,
                "status": "awaiting_independent_human_review",
            })
            # 去标签盲测分发包：不暴露分层、标签或分数
            blind_export.append({
                "blind_id": blind_id,
                "geometry": item.get("geometry"),
                "lon": item.get("lon"),
                "lat": item.get("lat"),
                "human_label": None,
            })

    rng.shuffle(blind_export)
    frame = {
        "generated_at": now_iso(),
        "seed": seed,
        "total_records_considered": len(records),
        "alarm_excluded_from_frame": alarm_excluded,
        "strata": summary,
        "total_sampled_tasks": len(pending_tasks),
        "human_labels_completed": 0,
        "note": "全量合格记录入池（已修复前200截断），UTM随机格网避开警报并集；去标签盲测包见 blind_review_export_anonymized.jsonl",
    }
    write_json(run_dir / "sampling_frame.json", frame)
    write_jsonl(run_dir / "blind_review_tasks_pending.jsonl", pending_tasks)
    write_jsonl(run_dir / "blind_review_export_anonymized.jsonl", blind_export)
    return {
        "seed": seed,
        "total_sampled_tasks": len(pending_tasks),
        "strata_count": len(summary),
        "alarm_population": len(eligible_alarms),
        "sampling_frame_path": "sampling_frame.json",
        "pending_tasks_path": "blind_review_tasks_pending.jsonl",
        "blind_export_path": "blind_review_export_anonymized.jsonl",
    }


def point_attribution(root: str | Path, restored_dir: str | Path,
                      out_dir: str | Path, as_of: str = "2026-09-22") -> dict[str, Any]:
    """用真实恢复缓存运行 Detector.daily_states 一次，对 30 个参考点归因。"""
    from .mining import build_replay_cache
    from mining_watch.quarry_watch import Detector, Settings
    from rasterio.warp import transform as warp_transform
    root = Path(root).resolve()
    out_dir = Path(out_dir)
    cache_dir = out_dir / "probe_replay_cache"
    build_replay_cache(root, Path(restored_dir), cache_dir, as_of=as_of)
    det = Detector(cache_dir=cache_dir, settings=Settings(), as_of=as_of)
    state = det.daily_states()
    points = _read_csv(root / "data/yantai_samples/field_verification_30_20261209.csv")
    rows = []
    base = state.get("base")
    for p in points:
        lon, lat = float(p["lon"]), float(p["lat"])
        x, y = warp_transform("EPSG:4326", "EPSG:32651", [lon], [lat])
        col, row = ~det.transform * (x[0], y[0])
        rr, cc = int(row), int(col)
        inside = 0 <= rr < det.shape[0] and 0 <= cc < det.shape[1]
        rec: dict[str, Any] = {
            "point_id": p.get("point_id"), "kind": p.get("kind"),
            "lon": lon, "lat": lat, "row": rr, "col": cc,
            "inside_grid": inside, "valid_dates": 0, "alarm_dates": 0,
            "baseline_core": None, "first_blocking_stage": None,
            "observability": None, "series": [],
        }
        if not inside:
            rec["first_blocking_stage"] = "outside_grid"
            rec["observability"] = "不可观测（网格外）"
            rows.append(rec)
            continue
        if state.get("status") != "ok" or base is None:
            rec["first_blocking_stage"] = state.get("status") or "no_baseline"
            rec["observability"] = "不可观测（截止前无完整基线/监测输入）"
            rec["data_status_reasons"] = state.get("reasons")
            rows.append(rec)
            continue
        r0, c0 = slice(rr, rr + 1), slice(cc, cc + 1)
        rec["baseline_core"] = bool(base["core"][r0, c0].any())
        rec["baseline_albedo"] = round(float(np.nanmean(base["albedo"][r0, c0])), 4) \
            if np.isfinite(base["albedo"][r0, c0]).any() else None
        rec["baseline_ndvi"] = round(float(np.nanmean(base["ndvi"][r0, c0])), 4) \
            if np.isfinite(base["ndvi"][r0, c0]).any() else None
        for day in state["days"]:
            cand = day["candidate"]
            valid = bool(cand["valid"][r0, c0].any())
            hit = bool(cand["mask"][r0, c0].any())
            rec["valid_dates"] += int(valid)
            rec["alarm_dates"] += int(hit)
            rec["series"].append({"date": day["date"], "valid": valid,
                                  "alarm": hit,
                                  "scene_ids": cand.get("scene_ids")})
        if rec["valid_dates"] == 0:
            rec["first_blocking_stage"] = "no_valid_monitor_observation"
            rec["observability"] = "不可观测（稀疏恢复期无有效监测观测）"
        elif rec["alarm_dates"] == 0:
            rec["first_blocking_stage"] = ("not_near_historical_core"
                                           if not rec["baseline_core"]
                                           else "no_index_threshold_hit")
            rec["observability"] = "可观测但旧规则未命中；局部恢复日期稀疏，结论降级"
        elif rec["alarm_dates"] == 1:
            rec["first_blocking_stage"] = "not_persistent_or_short_span"
            rec["observability"] = "单次命中，需多期复核"
        else:
            rec["first_blocking_stage"] = "passed_rule_gates_pending_event_area_merge"
            rec["observability"] = "规则命中；是否进入发布取决于图斑/地类/面积门槛"
        rows.append(rec)
    # 末端去向：用 detector 诊断几何反查 published / blocked_stage / 邻近对象
    diag_p = Path(out_dir) / "mining_old_diagnostics.json"
    diag = json.loads(diag_p.read_text("utf-8")) if diag_p.is_file() else {}
    if diag:
        from shapely.geometry import shape, Point
        from shapely.ops import transform as shp_transform
        from pyproj import Transformer
        fwd = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
        objs = []
        for ev in diag.get("events") or []:
            if ev.get("geometry"):
                objs.append(("event", ev.get("event_id"),
                             shp_transform(fwd.transform, shape(ev["geometry"])), ev))
        for ex in diag.get("excluded") or []:
            if ex.get("geometry"):
                objs.append(("excluded", ex.get("blocked_stage"),
                             shp_transform(fwd.transform, shape(ex["geometry"])), ex))
        for rec in rows:
            if not rec.get("inside_grid"):
                continue
            x, y = warp_transform("EPSG:4326", "EPSG:32651", [rec["lon"]], [rec["lat"]])
            pt = Point(x[0], y[0])
            hit = None
            nearest = None
            for kind, label, g, info in objs:
                if g.contains(pt):
                    hit = (kind, label, info, 0.0)
                    break
                d = g.distance(pt)
                if nearest is None or d < nearest[0]:
                    nearest = (d, kind, label, info)
            if hit:
                kind, label, info, d = hit
                rec["terminal_disposition"] = (
                    f"published_event:{label}" if kind == "event"
                    else f"blocked_{label}:{info.get('blocked_reason')}")
                if kind == "event":
                    rec["first_blocking_stage"] = "none_published_event"
                else:
                    rec["first_blocking_stage"] = f"blocked_{label}"
                    rec["blocked_reason"] = info.get("blocked_reason")
                rec["terminal_area_ha"] = info.get("area_px_ha")
                rec["terminal_candidate_pool"] = info.get("candidate_pool")
            elif nearest and nearest[0] <= 100.0:
                d, kind, label, info = nearest
                rec["terminal_disposition"] = (
                    f"within_{round(d,1)}m_of_" +
                    (f"event:{label}" if kind == "event" else f"blocked_{label}"))
                rec["terminal_area_ha"] = info.get("area_px_ha")
            else:
                rec["terminal_disposition"] = "no_persistent_component_at_point_within_100m"
                if rec.get("first_blocking_stage") in (
                        "passed_rule_gates_pending_event_area_merge",
                        "no_index_threshold_hit"):
                    rec["first_blocking_stage"] = "not_persistent_component_at_point"
    summary = Counter(r["first_blocking_stage"] for r in rows)
    terminal = Counter(r.get("terminal_disposition") for r in rows)
    report = {
        "task_id": "T09-point-probe", "generated_at": now_iso(),
        "as_of": as_of, "restored_dates": len(state.get("days") or []),
        "data_status": state.get("status"), "points": len(rows),
        "first_blocking_counts": dict(summary),
        "terminal_disposition_counts": dict(terminal),
        "note": "逐点反查至 published/blocked_stage/无持续连通块；规则命中不等于漏检",
        "rows": rows,
    }
    write_json(out_dir / "point_attribution.json", report)
    write_jsonl(out_dir / "point_attribution.jsonl", rows)
    return report
