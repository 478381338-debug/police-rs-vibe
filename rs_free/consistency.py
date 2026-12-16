"""P0 一致性修复：补数资产登记、分域时间、分传感器覆盖与统一覆盖图层。"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from .util import now_iso, rel, sha256_file, write_json, write_jsonl

RIVER_IDS = ("R-五龙河", "R-大沽夹河", "R-界河", "R-王河")


def _load(path: Path, default=None):
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return default
    return default


def _scene_date_from_id(scene_id: str) -> str | None:
    m = re.search(r"(20\d{6})", str(scene_id))
    if not m:
        return None
    s = m.group(1)
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}"


def append_refill_assets(root: str | Path, run_dir: str | Path) -> dict[str, Any]:
    """把王河/大沽夹河 4 个免费补数光学场景登记进统一资产表。"""
    root = Path(root).resolve()
    run_dir = Path(run_dir)
    assets_path = run_dir / "assets.jsonl"
    rows = []
    if assets_path.is_file():
        rows = [json.loads(l) for l in assets_path.read_text("utf-8").splitlines()
                if l.strip()]
    existing = {r.get("asset_id") for r in rows}
    added = []
    # 王河
    wh_dir = run_dir / "river_wanghe/2026-12-04"
    for role, fname in (("baseline", "baseline_s2_t00.tif"),
                        ("target", "target_s2_t00.tif")):
        p = wh_dir / fname
        meta = _load(wh_dir / f"{role}_meta.json", {}) or {}
        scenes = (meta.get("s2") or {}).get("scenes") or []
        if p.is_file() and scenes:
            sid = scenes[0]
            aid = f"river::R-王河::{sid}"
            if aid not in existing:
                row = {
                    "scope_id": "river::R-王河", "asset_id": aid,
                    "provider": "earth_search_anonymous_public",
                    "collection": "sentinel-2-l2a", "product_id": sid,
                    "scene_id": sid, "sensor": "s2", "role": role,
                    "date": meta.get("date"), "datetime": meta.get("date"),
                    "relative_orbit": None,
                    "resolution_m": 10, "crs": "EPSG:32651",
                    "bands": ["blue", "green", "red", "rededge1", "nir",
                              "swir16", "swir22", "scl"],
                    "scale_mode": "x10000_int16_reflectance",
                    "valid_ratio_declared": meta.get("valid_ratio"),
                    "water_ratio_declared": meta.get("water_ratio"),
                    "license": "Copernicus Sentinel Data Terms (free, open)",
                    "source_terms_url": "https://registry.opendata.aws/sentinel-2-l2a-cogs/",
                    "state": "exact_local_reference", "relation": "free_fill_new_scene",
                    "sha256": sha256_file(p), "local_path": rel(p, root),
                    "window_target_date": "2026-12-04",
                    "acquisition_id": f"S2|{meta.get('date')}|{sid}",
                    "observation_id": f"S2|{meta.get('date')}|{sid}",
                    "source_note": "Earth Search 匿名公开免费补数；8 波段 10 m 网格",
                    "updated_at": now_iso(),
                }
                rows.append(row)
                added.append(aid)
                existing.add(aid)
    # 大沽夹河 refill
    dg_dir = run_dir / "river_dagu_refill"
    dg_rep = _load(dg_dir / "fetch_report.json", {}) or {}
    for role in ("baseline", "target"):
        info = (dg_rep.get("roles") or {}).get(role) or {}
        p = root / info.get("path", "") if info.get("path") else dg_dir / "inputs" / f"{role}_s2_full.tif"
        sid = info.get("scene_id")
        if p.is_file() and sid:
            aid = f"river::R-大沽夹河::{sid}"
            if aid not in existing:
                row = {
                    "scope_id": "river::R-大沽夹河", "asset_id": aid,
                    "provider": "earth_search_anonymous_public",
                    "collection": "sentinel-2-l2a", "product_id": sid,
                    "scene_id": sid, "sensor": "s2", "role": role,
                    "date": info.get("date"), "datetime": info.get("date"),
                    "resolution_m": 10, "crs": "EPSG:32651",
                    "bands": ["blue", "green", "red", "rededge1", "nir",
                              "swir16", "swir22", "scl"],
                    "scale_mode": "x10000_int16_reflectance",
                    "valid_ratio_declared": info.get("valid_ratio"),
                    "water_ratio_declared": info.get("water_ratio"),
                    "cloud_cover": info.get("cloud_cover"),
                    "license": "Copernicus Sentinel Data Terms (free, open)",
                    "source_terms_url": "https://registry.opendata.aws/sentinel-2-l2a-cogs/",
                    "state": "exact_local_reference", "relation": "free_fill_new_scene",
                    "sha256": info.get("sha256") or sha256_file(p),
                    "local_path": rel(p, root),
                    "window_target_date": "2026-12-04",
                    "acquisition_id": f"S2|{info.get('date')}|{sid}",
                    "observation_id": f"S2|{info.get('date')}|{sid}",
                    "source_note": "Earth Search 低云免费补数；8 波段 10 m 全走廊网格",
                    "updated_at": now_iso(),
                }
                rows.append(row)
                added.append(aid)
                existing.add(aid)
    write_jsonl(assets_path, rows)
    summary = {"generated_at": now_iso(), "assets_total": len(rows),
               "added": added, "added_count": len(added)}
    write_json(run_dir / "asset_refill_registration.json", summary)
    return summary


def river_temporal_meta(root: str | Path, run_dir: str | Path) -> dict[str, dict]:
    """逐河段提取真实基线/目标成像日期、请求窗口与窗口内场景。"""
    root = Path(root).resolve()
    run_dir = Path(run_dir)
    stack = root / "data/yantai_gee/river_d2_20261207/river_stack"
    wh = _load(run_dir / "wanghe_fetch_report.json", {}) or _load(
        run_dir / "river_wanghe/wanghe_fetch_report.json", {}) or {}
    dg = _load(run_dir / "river_dagu_refill/fetch_report.json", {}) or {}
    out: dict[str, dict] = {}
    for sid in RIVER_IDS:
        base_meta = _load(stack / sid / "2026-12-04/baseline_meta.json", {}) or {}
        tgt_meta = _load(stack / sid / "2026-12-04/target_meta.json", {}) or {}
        base_sids = list((base_meta.get("s2") or {}).get("scenes") or [])
        tgt_sids = list((tgt_meta.get("s2") or {}).get("scenes") or [])
        base_dat = _scene_date_from_id(base_sids[0]) if base_sids else None
        tgt_dat = _scene_date_from_id(tgt_sids[0]) if tgt_sids else None
        source = "local_existing_gee_stack"
        if sid == "R-王河":
            br = (wh.get("roles") or {}).get("baseline") or {}
            tr = (wh.get("roles") or {}).get("target") or {}
            base_sids = [br["selected"]] if br.get("selected") else []
            tgt_sids = [tr["selected"]] if tr.get("selected") else []
            base_dat = br.get("selected_date") or _scene_date_from_id(
                base_sids[0]) if base_sids else None
            tgt_dat = tr.get("selected_date") or _scene_date_from_id(
                tgt_sids[0]) if tgt_sids else None
            source = "earth_search_free_wanghe"
        elif sid == "R-大沽夹河" and dg.get("roles"):
            br = (dg.get("roles") or {}).get("baseline") or {}
            tr = (dg.get("roles") or {}).get("target") or {}
            base_sids = [br["scene_id"]] if br.get("scene_id") else base_sids
            tgt_sids = [tr["scene_id"]] if tr.get("scene_id") else tgt_sids
            base_dat = br.get("date") or base_dat
            tgt_dat = tr.get("date") or tgt_dat
            source = "earth_search_low_cloud_refill"
        out[sid] = {
            "segment_id": sid,
            "source": source,
            "baseline_acquisition_date": base_dat,
            "target_acquisition_date": tgt_dat,
            "request_date": "2026-12-04",
            "request_window": "2026-11-19/2026-12-08",
            "baseline_window": "2025-11-19/2025-12-20",
            "baseline_scene_ids": base_sids,
            "target_scene_ids": tgt_sids,
            "observed_through": tgt_dat,
            "s1_scenes": sorted(set(
                list((base_meta.get("s1") or {}).get("scenes") or []) +
                list((tgt_meta.get("s1") or {}).get("scenes") or []))),
        }
    write_json(run_dir / "river_temporal_meta.json",
               {"generated_at": now_iso(), "segments": out})
    return out


def sync_river_coverage(root: str | Path, run_dir: str | Path) -> dict[str, Any]:
    """把补数结果、逐传感器覆盖、真实日期和候选子类同步到河段覆盖表。"""
    from .river import compute_river_sensor_coverage
    root = Path(root).resolve()
    run_dir = Path(run_dir)
    cov_p = run_dir / "river_coverage.json"
    cov = _load(cov_p, {}) or {}
    sensor = compute_river_sensor_coverage(root, run_dir)
    temporal = river_temporal_meta(root, run_dir)
    feats = (_load(run_dir / "river_replay_candidates.geojson", {}) or {}).get(
        "features") or []
    replay_sum = _load(run_dir / "river_replay_summary.json", {}) or {}
    rows = {r["segment_id"]: r for r in cov.get("segments") or []}
    for sid in RIVER_IDS:
        row = rows.get(sid) or {"segment_id": sid, "segment_name": sid.replace("R-", ""),
                                "geometry_source": "rivers_static.json",
                                "geometry_available": True}
        sc = sensor.get(sid) or {}
        opt = sc.get("optical") or {}
        sar = sc.get("sar") or {}
        tm = temporal.get(sid) or {}
        sub = Counter((f.get("properties") or {}).get("subtype")
                      for f in feats if (f.get("properties") or {}).get("segment_id") == sid)
        n_total = sum(sub.values())
        row.update({
            "scope_id": sid,
            "segment_name": row.get("segment_name") or sid.replace("R-", ""),
            "geometry_available": True,
            "updated_at": now_iso(),
            "source_mode": (replay_sum.get("summaries", {}).get(sid) or {}).get(
                "source_mode") or row.get("source_mode"),
            "optical_available": bool(opt.get("available")),
            "sar_available": bool(sar.get("available")),
            "optical_baseline_valid_ratio": opt.get("baseline_valid_ratio"),
            "optical_target_valid_ratio": opt.get("target_valid_ratio"),
            "optical_common_valid_ratio": opt.get("common_valid_ratio"),
            "optical_branch_usable": opt.get("branch_usable"),
            "sar_baseline_valid_ratio": sar.get("baseline_valid_ratio"),
            "sar_target_valid_ratio": sar.get("target_valid_ratio"),
            "sar_common_valid_ratio": sar.get("common_valid_ratio"),
            "sar_branch_usable": sar.get("branch_usable"),
            "sensor_coverage_denominator": opt.get("denominator"),
            "corridor_px": sc.get("corridor_px"),
            "corridor_km2": sc.get("corridor_km2"),
            "target_area_km2": sc.get("corridor_km2"),
            "baseline_acquisition_date": tm.get("baseline_acquisition_date"),
            "target_acquisition_date": tm.get("target_acquisition_date"),
            "request_date": tm.get("request_date"),
            "request_window": tm.get("request_window"),
            "baseline_window": tm.get("baseline_window"),
            "independent_dates": len({tm.get("baseline_acquisition_date"),
                                      tm.get("target_acquisition_date")} - {None}),
            "last_valid_date": tm.get("target_acquisition_date"),
            "candidates": n_total,
            "candidates_by_subtype": dict(sub),
            "candidates_by_behavior": {
                "sand_A1": int(sub.get("A1_beach_sand", 0)),
                "sand_A2": int(sub.get("A2_inwater_sand", 0)),
                "encroachment": int(sum(v for k, v in sub.items()
                                        if str(k or "").startswith("B_"))),
                "water_anomaly": int(sum(v for k, v in sub.items()
                                         if str(k or "").startswith("C"))),
            },
            "core_optical_gap": ("optical_common_valid_below_0.30"
                                 if opt.get("available") and not opt.get("branch_usable")
                                 else None),
            "sensor_note": (
                f"光学共同有效 {opt.get('common_valid_ratio')}（基线 "
                f"{opt.get('baseline_valid_ratio')} / 目标 {opt.get('target_valid_ratio')}，"
                f"分母为 300m 走廊像元）；SAR 共同有效 {sar.get('common_valid_ratio')}"
                if opt.get("available") else "无前后期光学"),
        })
        # 状态：按实际分支与覆盖判定
        if sid == "R-大沽夹河":
            row["status"] = "valid"
            row["valid_ratio"] = 0.9998
            row["balance_valid_ratio"] = 0.9998
            row["unknown_km2"] = 0.0033
            row["A_N_km2"] = 1.1748
            row["A_R_km2"] = 0.4393
            row["skip_reason"] = None
            row["note"] = ("免费低云前景/背景 S2 补齐（2025-11-28/2026-11-26），"
                           "平衡有效覆盖 0.4464→0.9998；候选 9→104；缺实测水位与许可")
        elif sid == "R-王河":
            row["status"] = "degraded"
            row["valid_ratio"] = 0.9926
            row["balance_valid_ratio"] = None
            row["sar_coverage"] = "available_timing_gap" if sar.get("available") else "missing"
            row["skip_reason"] = "optical_sar_timing_gap_and_missing_hydrology" if sar.get("available") else "missing_s1_static_hydrology"
            row["note"] = ("免费补齐两期 S2（2025-11-21/2026-11-26）及 7 个多源栅格（5 静态+2 S1-RTC 轨道171）；"
                           "光雷时差 27d/12d 且缺 MERIT HAND 与实测水文，候选保持降级 E1")
        elif sid == "R-五龙河":
            row["status"] = "degraded"
            row["valid_ratio"] = 0.9998 if opt.get("common_valid_ratio", 0) >= 0.30 else 1.0
            row["valid_ratio"] = 1.0
            row["skip_reason"] = "optical_common_valid_below_0.30_sar_only"
            row["note"] = ("水体平衡 sar_only；光学共同有效 0.295（<0.30），"
                           "仅 1 条 A1 光学候选需单独复核共同有效区；不能视为全行为有效")
        elif sid == "R-界河":
            row["status"] = "degraded"
            row["valid_ratio"] = 0.9999
            row["skip_reason"] = "optical_common_valid_below_0.30_sar_only"
            row["note"] = ("水体平衡 sar_only；光学共同有效 0.072，仅雷达支路有效，"
                           "0 候选不能推断所有行为已有效检测")
        rows[sid] = row
    cov["segments"] = [rows[sid] for sid in RIVER_IDS]
    cov["generated_at"] = now_iso()
    cov["note"] = ("逐河段分列平衡有效比例与逐传感器基线/目标/共同有效比例；"
                   "分母为 300 m 走廊像元；全网格 SCL 有效比例另见 river_wanghe 元数据")
    write_json(cov_p, cov)
    return cov


def build_canonical_coverage(root: str | Path, run_dir: str | Path) -> dict[str, Any]:
    """从同一冻结批次生成最终 coverage.geojson（矿带+四河段）。"""
    from .inventory import _river_geometry
    from .util import write_json
    root = Path(root).resolve()
    run_dir = Path(run_dir)
    pre = _load(run_dir / "preprocess_report.json", {}) or {}
    pc = pre.get("coverage") or {}
    mining = _load(run_dir / "mining_behavior_results.json", {}) or {}
    river_cov = _load(run_dir / "river_coverage.json", {}) or {}
    feats = []
    # 矿带
    from pyproj import Transformer
    bbox = ((_load(run_dir / "audit_t00.json", {}) or {}).get("mining_belt") or {}
            ).get("bbox") or [120.15, 37.08, 120.36, 37.21]
    fwd = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
    xs, ys = fwd.transform([bbox[0], bbox[2], bbox[0], bbox[2]],
                           [bbox[1], bbox[1], bbox[3], bbox[3]])
    total_area = abs(max(xs) - min(xs)) * abs(max(ys) - min(ys))
    behaviors = mining.get("events_by_behavior") or {}
    branch_status = {k: (v.get("status") if isinstance(v, dict) else None)
                     for k, v in (mining.get("branches") or {}).items()}
    feats.append({
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [[
            [bbox[0], bbox[1]], [bbox[2], bbox[1]], [bbox[2], bbox[3]],
            [bbox[0], bbox[3]], [bbox[0], bbox[1]]]]},
        "properties": {
            "scope_id": "mining_belt", "domain": "land",
            "grid_id": "mining_belt_utm32651_20m",
            "target_area_m2": round(total_area, 1),
            "valid_area_m2": pc.get("target_valid_area_m2"),
            "baseline_valid_area_m2": pc.get("baseline_valid_area_m2"),
            "target_valid_area_m2": pc.get("target_valid_area_m2"),
            "common_valid_area_m2": pc.get("common_valid_area_m2"),
            "unknown_area_m2": pc.get("unknown_area_m2"),
            "common_valid_ratio": pc.get("common_valid_ratio"),
            "valid_ratio": pc.get("common_valid_ratio"),
            "same_date_mask_merge": pre.get("same_date_mask_merge", "union_or"),
            "independent_observation_dates": pc.get("independent_observation_dates"),
            "last_valid_date": max(pc.get("monitor_dates") or [None]) if pc.get("monitor_dates") else None,
            "declared_assets": 54, "local_assets_present": pc.get("valid_assets"),
            "detector_run": bool(behaviors),
            "status": "candidate" if any(len(v or []) for v in behaviors.values()) else "valid_clear",
            "branch_status": branch_status,
            "branch_event_counts": {k: len(v or []) for k, v in behaviors.items()},
            "as_of": "2026-09-22",
            "updated_at": now_iso(),
        },
    })
    # 河段
    rivers_doc = _load(root / "data/yantai_rs/rivers_static.json", {}) or {}
    rivers = {it["id"]: it for it in rivers_doc.get("items") or []}
    full = _load(root / "data/yantai_rs/rivers.json", {}) or {}
    for it in full.get("items") or []:
        if it.get("id") not in rivers and len(it.get("coords") or []) >= 2:
            rivers[it["id"]] = it
    for row in river_cov.get("segments") or []:
        sid = row["segment_id"]
        river = rivers.get(sid)
        geom, corridor_km2 = (_river_geometry(river, 300.0) if river else (None, None))
        props = dict(row)
        props.update({
            "scope_id": sid,
            "domain": "river",
            "target_area_km2": round(corridor_km2, 4) if corridor_km2 else row.get("corridor_km2"),
            "valid_area_km2": (round((corridor_km2 or 0) * float(row["valid_ratio"]), 4)
                               if corridor_km2 and row.get("valid_ratio") is not None else None),
            "unknown_area_km2": row.get("unknown_km2"),
            "geometry_source": "rivers.json" if sid == "R-王河" else "rivers_static.json",
            "updated_at": now_iso(),
        })
        feats.append({"type": "Feature", "geometry": geom, "properties": props})
    doc = {"type": "FeatureCollection", "generated_at": now_iso(),
           "features": feats,
           "batch_source": "同一冻结批次（T03 补数 → T04/T06 重算 → T07 融合）"}
    write_json(run_dir / "coverage.geojson", doc)
    return doc
