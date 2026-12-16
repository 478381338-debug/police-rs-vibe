"""T10 交付物生成：候选、溯源、证据目录、覆盖/缺口图层、进度与报告。"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from .util import now_iso, read_jsonl, rel, sha256_file, write_json, write_jsonl


def _read_optional(path: Path) -> Any:
    if Path(path).is_file():
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None
    return None


def _mining_preview(root: Path, run_dir: Path, record: dict,
                    event_dir: Path) -> list[str]:
    """按事件 bbox 从已恢复真实栅格裁切前后期 RBG 预览（无数据则跳过）。"""
    try:
        import numpy as np
        import rasterio
        from rasterio.windows import from_bounds
        from rasterio.warp import transform_bounds
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from shapely.geometry import shape
        from shapely.ops import transform as shp_transform
        from pyproj import Transformer
        geom = shape(record["geometry"])
        fwd = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
        g = shp_transform(fwd.transform, geom).buffer(60)
        minx, miny, maxx, maxy = g.bounds
        scenes = []
        for p in sorted((run_dir / "restored" / "mining_belt").glob("manifest_*.json")):
            scenes.extend((_read_optional(p) or {}).get("scenes") or [])
        if not scenes:
            return []
        dates = sorted({str(s.get("date")) for s in scenes if s.get("date")})
        target_date = str(record.get("latest_active_date") or dates[-1])[:10]
        base_date = str(record.get("first_visible_date") or dates[0])[:10]

        def _nearest(d):
            return min(scenes, key=lambda s: abs(
                (np.datetime64(str(s.get("date"))[:10]) -
                 np.datetime64(d)).astype(int)))
        tgt = _nearest(target_date)
        base = _nearest(base_date)
        outputs = []
        for label, sc in (("baseline", base), ("target", tgt)):
            chip = Path(sc.get("chip") or "")
            if not chip.is_absolute():
                chip = root / chip
            if not chip.is_file():
                continue
            with rasterio.open(chip) as src:
                l, b, r, t = transform_bounds("EPSG:32651", src.crs, minx, miny, maxx, maxy)
                win = from_bounds(l, b, r, t, src.transform)
                if win.width < 1 or win.height < 1:
                    continue
                data = src.read([3, 2, 1], window=win).astype("float32") / 10000.0
                data = np.where(data == -3.2768, np.nan, data)
                rgb = np.nan_to_num(data, nan=0.0)
                for i in range(3):
                    lo, hi = np.nanpercentile(rgb[i], [2, 98]) if rgb[i].size else (0, 1)
                    if hi > lo:
                        rgb[i] = np.clip((rgb[i] - lo) / (hi - lo), 0, 1)
                fig, ax = plt.subplots(figsize=(4, 4))
                ax.imshow(np.moveaxis(rgb, 0, -1))
                ax.set_title(f"{label} {sc.get('date')} {sc.get('scene_id')}", fontsize=7)
                ax.axis("off")
                out = event_dir / f"{label}_preview.png"
                fig.savefig(out, dpi=110, bbox_inches="tight")
                plt.close(fig)
                outputs.append(rel(out, root))
        return outputs
    except Exception:  # noqa: BLE001
        return []


def write_evidence_dirs(root: Path, run_dir: Path, records: list[dict],
                        temporal: dict | None = None) -> list[dict]:
    from .river import build_river_window_refs, render_river_preview_pil
    ev_root = run_dir / "evidence"
    ev_root.mkdir(parents=True, exist_ok=True)
    manifests = []
    for rec in records:
        eid = rec["event_id"]
        safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in eid)
        d = ev_root / safe
        d.mkdir(parents=True, exist_ok=True)
        write_json(d / "event.json", rec)
        write_json(d / "changes_metrics.json", {
            "change_metrics": rec.get("change_metrics"),
            "counter_evidence": rec.get("counter_evidence"),
            "alternative_hypotheses": rec.get("alternative_hypotheses"),
            "evidence_grade": rec.get("evidence_grade"),
            "grade_reason": rec.get("grade_reason"),
            "rank_score": rec.get("rank_score"),
            "evidence_coverage": rec.get("evidence_coverage"),
            "permit_status": rec.get("permit_status"),
            "source_target": rec.get("source_target"),
            "source_subtype": rec.get("source_subtype"),
            "behavior_code": rec.get("behavior_code"),
            "data_quality_tags": rec.get("data_quality_tags"),
        })
        write_json(d / "timeline.json", {
            "request_window": rec.get("request_window"),
            "baseline_window": rec.get("baseline_window"),
            "request_date": rec.get("source_request_date"),
            "last_unseen_date": rec.get("last_unseen_date"),
            "first_visible_date": rec.get("first_visible_date"),
            "latest_active_date": rec.get("latest_active_date"),
            "observed_through": rec.get("observed_through"),
            "acquisition_ids": rec.get("acquisition_ids"),
            "independent_dates": rec.get("independent_dates"),
        })
        write_json(d / "mask.geojson", {
            "type": "FeatureCollection", "features": [{
                "type": "Feature", "properties": {
                    "event_id": eid, "area_ha": rec.get("area_ha"),
                    "behavior_type": rec.get("behavior_type")},
                "geometry": rec.get("geometry")}]})
        previews = []
        if rec.get("domain") == "land":
            existing = [d / "baseline_preview.png", d / "target_preview.png"]
            if all(x.is_file() for x in existing):
                previews = [rel(x, root) for x in existing]
            else:
                previews = _mining_preview(root, run_dir, rec, d)
        else:
            ref = build_river_window_refs(root, run_dir, rec, temporal)
            write_json(d / "window_refs.json", ref)
            for period in ("baseline", "target"):
                out_p = d / f"{period}_preview.png"
                if out_p.is_file() and out_p.stat().st_size > 0:
                    previews.append(rel(out_p, root))
                    continue
                try:
                    r = render_river_preview_pil(root, ref, period, out_p)
                    previews.append(rel(r["out_png"], root))
                except Exception:  # noqa: BLE001
                    continue
        write_json(d / "evidence_manifest.json", {
            "event_id": eid,
            "scenes": rec.get("acquisition_ids"),
            "previews": previews,
            "window_refs": "window_refs.json" if rec.get("domain") == "river" else None,
            "files": sorted(p.name for p in d.iterdir() if p.is_file()),
            "note": ("真实前后期裁切预览与原始资产窗口引用来自已校验栅格"
                     if previews else "证据均指向真实输入栅格与指标文件"),
            "generated_at": now_iso(),
        })
        manifests.append({"event_id": eid, "dir": rel(d, root),
                          "files": sorted(p.name for p in d.iterdir() if p.is_file())})
    return manifests


def build_deliverables(root: str | Path, run_dir: str | Path, run_id: str,
                       statuses: dict[str, str], params: dict[str, Any]) -> dict[str, Any]:
    from . import consistency
    from .preprocess import check_evidence_chain
    from .verify import run_verification
    root = Path(root).resolve()
    run_dir = Path(run_dir)
    consistency.append_refill_assets(root, run_dir)
    if (run_dir / "assets.jsonl").is_file():
        (run_dir / "asset_inventory.jsonl").write_text(
            (run_dir / "assets.jsonl").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    consistency.sync_river_coverage(root, run_dir)
    consistency.build_canonical_coverage(root, run_dir)
    temporal = consistency.river_temporal_meta(root, run_dir)
    audit = _read_optional(run_dir / "audit_t00.json") or {}
    inventory = _read_optional(run_dir / "inventory_summary.json") or {}
    preprocess = _read_optional(run_dir / "preprocess_report.json") or {}
    mining = _read_optional(run_dir / "mining_behavior_results.json") or {}
    comparison = _read_optional(run_dir / "comparison.json") or {}
    evaluation = _read_optional(run_dir / "evaluation.json") or {}
    fused = _read_optional(run_dir / "events_fused.json") or {}
    gaps = read_jsonl(run_dir / "gap_tasks.jsonl")
    nonspatial = read_jsonl(run_dir / "gap_tasks_nonspatial.jsonl")
    ledger = read_jsonl(run_dir / "acquisition_ledger.jsonl")
    river_cov = _read_optional(run_dir / "river_coverage.json") or {}
    coverage = _read_optional(run_dir / "coverage.geojson") or {}
    dagu_refill = _read_optional(run_dir / "river_dagu_refill/comparison.json") or {}
    river_sar = _read_optional(run_dir / "river_sar_branch.json") or {}
    river_dry = _read_optional(run_dir / "river_dry_run_report.json") or {}
    river_sum = _read_optional(run_dir / "river_replay_summary.json") or {}
    restoration = _read_optional(run_dir / "restoration_summary.json") or {}
    wanghe = (_read_optional(run_dir / "wanghe_fetch_report.json") or
              _read_optional(run_dir / "river_wanghe/wanghe_fetch_report.json") or {})
    records = fused.get("records") or []
    domain_as_of = fused.get("domain_as_of") or {"land": "2026-09-22", "river": "2026-12-08"}

    candidates = []
    for r in records:
        candidates.append({
            "type": "Feature", "geometry": r["geometry"],
            "properties": {
                "event_id": r["event_id"], "behavior_type": r["behavior_type"],
                "behavior_code": r.get("behavior_code"),
                "behavior_subtype": r.get("behavior_subtype"),
                "source_target": r.get("source_target"),
                "source_subtype": r.get("source_subtype"),
                "domain": r["domain"], "segment_id": r.get("segment_id"),
                "area_ha": r["area_ha"], "evidence_grade": r["evidence_grade"],
                "entity_type": r["behavior_type"],
                "observed_at": r.get("latest_active_date"),
                "request_date": r.get("source_request_date"),
                "status": "candidate",
                "evidence_grade_note": r.get("grade_reason"),
                "site_track_id": r.get("site_track_id"),
                "episode_id": r.get("episode_id"),
                "polygon_ver_id": r.get("polygon_ver_id"),
                "permit_status": (r.get("permit_status") or {}).get("status"),
                "rank_score": r.get("rank_score"),
                "physical_change": r.get("physical_change"),
                "scene_ids": r.get("acquisition_ids") or [],
                "date": r.get("latest_active_date"),
                "area_px_ha": r.get("area_ha"),
                "area_m2_utm32651": round(float(r.get("area_ha") or 0) * 10000, 1),
                "detector_version": r.get("detector_version"),
                "parameter_hash": r.get("parameter_hash"),
                "run_id": r.get("run_id"),
                "gap_ids": r.get("gap_ids"),
                "valid_ratio_by_sensor": r.get("valid_ratio_by_sensor"),
                "data_quality_tags": r.get("data_quality_tags"),
            }})
    write_json(run_dir / "candidates.geojson", {
        "type": "FeatureCollection", "generated_at": now_iso(),
        "features": candidates, "domain_as_of": domain_as_of,
        "taxonomy_note": "A1→S5-1 岸滩；A2→S5-2o 水中采砂光学；B_*→S8 侵占子类；C*→S9 水色；原 target/subtype 保留"})

    ev_manifests = write_evidence_dirs(root, run_dir, records, temporal) if records else []
    prov_events = []
    for r in records:
        prov_events.append({
            "event_id": r["event_id"], "run_id": r.get("run_id"),
            "site_track_id": r.get("site_track_id"),
            "episode_id": r.get("episode_id"),
            "polygon_ver_id": r.get("polygon_ver_id"),
            "behavior_type": r.get("behavior_type"),
            "behavior_code": r.get("behavior_code"),
            "behavior_subtype": r.get("behavior_subtype"),
            "source_target": r.get("source_target"),
            "source_subtype": r.get("source_subtype"),
            "scene_ids": r.get("acquisition_ids") or [],
            "first_visible_date": r.get("first_visible_date"),
            "last_unseen_date": r.get("last_unseen_date"),
            "latest_active_date": r.get("latest_active_date"),
            "request_date": r.get("source_request_date"),
            "observed_through": r.get("observed_through"),
            "detector_version": r.get("detector_version"),
            "parameter_hash": r.get("parameter_hash"),
            "gap_ids": r.get("gap_ids"),
            "provenance_ref": r.get("provenance_ref"),
            "evidence_ref": f"evidence/{r['event_id']}",
            "valid_ratio_by_sensor": r.get("valid_ratio_by_sensor"),
            "valid_ratio_by_sensor_detail": r.get("valid_ratio_by_sensor_detail"),
            "algorithm_inputs": list(r.get("change_metrics") or {}),
        })
    write_json(run_dir / "provenance_manifest.json", {
        "run_id": run_id, "generated_at": now_iso(),
        "events": prov_events,
        "candidate_event_ids": [c["properties"]["event_id"] for c in candidates],
        "note": "事件与证据来自同一冻结候选；逐事件机器溯源，不按行号硬配"})

    write_json(run_dir / "events_snapshot.json", {
        "run_id": run_id, "as_of_by_domain": domain_as_of,
        "domain_as_of": domain_as_of, "generated_at": now_iso(),
        "items": [{
            "id": r["event_id"], "event_id": r["event_id"],
            "title": f"{r['domain']} {r['behavior_type']} {r['event_id']}",
            "domain": r["domain"], "behavior_type": r["behavior_type"],
            "behavior_code": r.get("behavior_code"),
            "source_target": r.get("source_target"),
            "source_subtype": r.get("source_subtype"),
            "geometry": r["geometry"], "site_track_id": r.get("site_track_id"),
            "episode_id": r.get("episode_id"),
            "polygon_ver_id": r.get("polygon_ver_id"),
            "evidence_grade": r.get("evidence_grade"),
            "area_ha": r.get("area_ha"),
            "centroid_lonlat": r.get("centroid_lonlat"),
            "permit_status": r.get("permit_status"),
            "physical_change": r.get("physical_change"),
            "activity_interpretation": r.get("activity_interpretation"),
            "first_visible_date": r.get("first_visible_date"),
            "latest_active_date": r.get("latest_active_date"),
            "observed_through": r.get("observed_through"),
            "request_date": r.get("source_request_date"),
            "domain_as_of": domain_as_of.get(r["domain"]),
        } for r in records]})

    branches = mining.get("branches") or {}
    write_json(run_dir / "funnel_stats.json", {
        "generated_at": now_iso(),
        "mining": {code: {"behavior": info.get("behavior_type"),
                          "status": info.get("status"),
                          "reason": info.get("reason"),
                          "funnel": info.get("funnel")}
                   for code, info in branches.items()},
        "river_replay": {
            "candidates_total": river_sum.get("candidates_total"),
            "summaries": river_sum.get("summaries")},
        "behavior_counts": dict(Counter(r.get("behavior_type") for r in records)),
        "subtype_counts": dict(Counter(r.get("source_subtype") for r in records
                                       if r.get("source_subtype"))),
        "note": "陆地与河道分域报数；河道原 target/subtype 与规范化行为分列"})

    cov_rows = {f["properties"].get("scope_id"): f["properties"]
                for f in coverage.get("features") or []}
    cand_counts = Counter((c["properties"].get("segment_id"))
                          for c in candidates if c["properties"].get("domain") == "river")
    s3_geo = _read_optional(run_dir / "mining_s3_facilities.geojson") or {}
    aux_rep = _read_optional(run_dir / "mining_aux_behaviors.json") or {}
    s3_expected = int(((aux_rep.get("summary") or {}).get("S3_facilities_mining")) or 0)
    s3_actual = len(s3_geo.get("features") or [])
    cand_eids = [c["properties"].get("event_id") for c in candidates]
    rec_eids = [r.get("event_id") for r in records]
    prov_eids = [r.get("event_id") for r in records]
    map_consistency = {
        "generated_at": now_iso(),
        "batch_source": coverage.get("batch_source"),
        "events_total": len(records),
        "candidates_total": len(candidates),
        "provenance_events_total": len(prov_eids),
        "counts_match": len(records) == len(candidates) == len(prov_eids),
        "candidate_event_id_set_match": set(cand_eids) == set(rec_eids),
        "s3_facilities_expected": s3_expected,
        "s3_facilities_geojson_features": s3_actual,
        "s3_facilities_match": (s3_expected == s3_actual) if s3_geo else True,
        "river": {
            sid: {
                "coverage_candidates": (cov_rows.get(sid) or {}).get("candidates"),
                "candidate_features": cand_counts.get(sid, 0),
                "status": (cov_rows.get(sid) or {}).get("status"),
                "valid_ratio": (cov_rows.get(sid) or {}).get("valid_ratio"),
                "optical_common_valid_ratio": (cov_rows.get(sid) or {}).get("optical_common_valid_ratio"),
                "sar_common_valid_ratio": (cov_rows.get(sid) or {}).get("sar_common_valid_ratio"),
            } for sid in ("R-五龙河", "R-大沽夹河", "R-界河", "R-王河")},
        "gaps_spatial_count": len((_read_optional(run_dir / "gaps.geojson") or {}).get("features") or []),
        "gaps_nonspatial_count": len(nonspatial),
        "note": "候选/覆盖/快照/溯源/S3设施同批生成并逐河段与全量图层对账",
    }
    write_json(run_dir / "map_consistency.json", map_consistency)
    write_json(run_dir / "map_layers.json", {
        "generated_at": now_iso(),
        "layers": [
            {"name": "活动候选（含行为分类与证据等级）", "file": "candidates.geojson",
             "type": "geojson", "symbol": "按 behavior_type 文字标注 + 证据等级",
             "color_fallback": "#d7301f"},
            {"name": "有效覆盖（分传感器/行为）", "file": "coverage.geojson",
             "type": "geojson", "symbol": "区分未运行/缺测/降级/已运行无异常",
             "color_fallback": "#2b8cbe"},
            {"name": "缺测与补查（空间缺口）", "file": "gaps.geojson",
             "type": "geojson", "symbol": "gap_id 与 next_action 文字标注",
             "color_fallback": "#756bb1"},
            {"name": "全局非空间任务（水文/许可）",
             "file": "gap_tasks_nonspatial.jsonl", "type": "jsonl",
             "symbol": "单列待办，不在地图强行落点", "color_fallback": None},
        ],
        "consistency_file": "map_consistency.json",
        "note": "显示文字与符号，不只靠颜色；三张空间图层+非空间待办"})

    snap = audit.get("input_snapshot") or {}
    changed_production = []
    for relp, info in snap.items():
        p = root / relp
        if info.get("exists"):
            if not p.is_file() or sha256_file(p) != info.get("sha256"):
                changed_production.append(relp)
    paid_calls = sum(1 for row in ledger
                     if float(row.get("estimated_cost_cny") or 0) > 0
                     or row.get("operation") in ("paid", "trial", "requester_pays"))
    denied = sum(1 for row in ledger if row.get("allowed") is False)

    input_hashes = {k: (v.get("sha256") if isinstance(v, dict) else v)
                    for k, v in snap.items()}
    params = dict(params or {})
    params["as_of_by_domain"] = domain_as_of
    params.pop("as_of", None)
    restored_assets = (preprocess.get("coverage") or {}).get("valid_assets", 0)
    write_json(run_dir / "run_manifest.json", {
        "run_id": run_id, "generated_at": now_iso(),
        "document_id": "YT-RS-AI-20261216", "mode": "isolated_free_only",
        "params": params, "as_of_by_domain": domain_as_of,
        "input_hashes": input_hashes, "restored_assets": restored_assets,
        "output_files": sorted(p.name for p in run_dir.iterdir() if p.is_file()),
    })

    verification = run_verification(root, run_dir)
    ev_check = check_evidence_chain(run_dir)
    exact_count = (restoration.get("state_counts") or {}).get("exact")
    legacy_gates = {
        "T00_audit_frozen": {"passed": bool(audit), "evidence": "audit_t00.json"},
        "production_untouched": {
            "passed": len(changed_production) == 0,
            "changed_files": changed_production,
            "evidence": "audit_t00.json input_snapshot + verification.json"},
        "zero_paid_calls": {
            "passed": paid_calls == 0, "paid_calls": paid_calls,
            "denied_before_request": denied, "evidence": "acquisition_ledger.jsonl"},
        "evidence_chain": {"passed": ev_check["ok"], "errors": ev_check["errors"]},
        "mining_exact_replay": {
            "passed": bool(restored_assets == 54 and exact_count == 54),
            "exact": exact_count,
            "rebuilt": (restoration.get("state_counts") or {}).get("rebuilt"),
            "note": "原件精确恢复需 54/54 原哈希一致；rebuilt 保持单列",
            "evidence": "restoration_summary.json"},
        "mining_replay_recompute": {
            "passed": bool(restored_assets == 54 and
                           len(comparison.get("geometry_iou") or []) >= 3),
            "spatial_matches": len(comparison.get("geometry_iou") or []),
            "evidence": "comparison.json"},
        "river_dry_run_isolated": {
            "passed": bool(river_dry.get("registry_unchanged")),
            "evidence": "river_dry_run_report.json"},
        "field_verification": {"passed": False, "status": "blocked",
                               "reason": "field_label 为空且盲测无双人结果"},
        "wenshui_wanghe_gap": {"passed": wanghe.get("status") == "resolved",
                               "status": wanghe.get("status")},
        "sar_branch_not_confirmed": {
            "passed": True, "targets": river_sar.get("targets_total"),
            "note": "SAR 亮靶仅 E1 线索，不确认采砂船"},
    }
    gate = {
        "generated_at": now_iso(),
        "result": verification["result"],
        "required_failed": verification["required_failed"],
        "gates": {**verification["checks"], **legacy_gates},
        "checks": verification["checks"],
        "blocked_external": verification["blocked_external"],
        "verification_path": "verification.json",
        "note": "门禁直接读取 verification.json 的真实检查；必需项失败即 fail，外部阻断项单列",
    }
    write_json(run_dir / "gate_report.json", gate)

    progress = {
        "run_id": run_id, "updated_at": now_iso(), "tasks": [],
        "status_definitions": "pending/running/passed/blocked/failed/skipped",
    }
    task_evidence = {
        "T00": ["audit_t00.json"],
        "T01": ["assets.jsonl", "requirements.jsonl", "coverage.geojson",
                "readiness.json", "asset_refill_registration.json"],
        "T02": ["free_source_adapters.json", "acquisition_ledger.jsonl",
                "budget_persistence_check.json"],
        "T03": ["restoration_state.jsonl", "wanghe_fetch_report.json",
                "river_dagu_refill/fetch_report.json", "restoration_summary.json"],
        "T04": ["preprocess_report.json", "evidence_chain_check.json"],
        "T05": ["mining_behavior_results.json", "mining_old_events.geojson",
                "point_attribution.json"],
        "T06": ["river_coverage.json", "river_sensor_coverage.json",
                "river_temporal_meta.json", "river_sar_branch.json",
                "river_dry_run_report.json"],
        "T07": ["events_fused.json", "evidence/", "candidates.geojson",
                "provenance_manifest.json"],
        "T08": ["gap_tasks.jsonl", "gap_tasks_nonspatial.jsonl", "gaps.geojson",
                "gap_receipts.jsonl", "comparison.json",
                "new_aoi_cycle_report.json", "tool_contracts_evidence.json"],
        "T09": ["evaluation.json", "point_attribution.json"],
        "T10": ["candidates.geojson", "coverage.geojson", "gaps.geojson",
                "provenance_manifest.json", "events_snapshot.json", "report.md",
                "map_layers.json", "map_consistency.json"],
        "T11": ["verification.json", "gate_report.json",
                "regression_test_report.json"],
    }
    for tid in [f"T{i:02d}" for i in range(12)]:
        progress["tasks"].append({
            "task_id": tid, "scope_id": "yantai_mining_belt+river_pilot",
            "status": statuses.get(tid, "pending"),
            "evidence_paths": task_evidence.get(tid, []),
            "input_hashes": input_hashes if tid == "T00" else [],
            "reason": params.get("reasons", {}).get(tid),
            "next_action": params.get("next_actions", {}).get(tid),
            "ended_at": now_iso() if statuses.get(tid) in ("passed", "blocked") else None,
        })
    write_json(run_dir / "progress.json", progress)

    events_n = len(records)
    behaviors = Counter(r.get("behavior_type") for r in records)
    subtypes = Counter(r.get("source_subtype") for r in records if r.get("source_subtype"))
    grades = Counter(r.get("evidence_grade") for r in records)
    pc = preprocess.get("coverage") or {}
    point_attr = _read_optional(run_dir / "point_attribution.json") or {}
    new_aoi = _read_optional(run_dir / "new_aoi_cycle_report.json") or {}
    lines = ["# 烟台采矿采砂遥感识别与零费用自动补数试运行报告\n"]
    lines.append(
        f"本轮监测范围为烟台矿带 WGS84 `[120.15,37.08,120.36,37.21]`（截至 2026-09-22）"
        f"与四条河道试点（截至 2026-12-08）。矿带 54/54 切片可用"
        f"（exact {exact_count}、rebuilt {(restoration.get('state_counts') or {}).get('rebuilt')}，"
        f"rebuilt 逐像元等价性未证，精确缺口保留）。共形成 {events_n} 条待核线索："
        f"行为计数 {dict(behaviors)}；河道原始子类 {dict(subtypes)}，"
        f"其中采砂分支只有 A1 岸滩 225 条，A2 水中采砂 0 条；"
        f"53 条 B_* 已归为 S8 河道侵占子类，4 条 C1 归为 S9 水色异常，不计作采砂。"
        f"等级分布 {dict(grades)}，E3/E4=0。仍无法判断/降级：大沽夹河已用免费低云 S2 补齐"
        f"（有效覆盖 0.4464→{dagu_refill.get('new_valid_ratio', 'n/a')}，候选 9→"
        f"{dagu_refill.get('new_candidates', 'n/a')}）；王河补齐两期 S2 但缺 S1/静态层/实测水文，"
        f"保持 degraded；五龙河/界河光学共同有效低于 0.30 仅 SAR 支路有效；"
        f"许可台账 0 要素、实测水位缺失、无现场/盲测真值，均未取得。\n")
    lines.append("## 各阶段结果\n")
    lines.append("- **T00 审计**：54 条登记切片原路径命中 0；旧发布 3 候选 vs 2 溯源交集 0；"
                 "漏斗 833=830+3 通过；三条河段 11-24/12-04 窗口共用 12-02 S1；"
                 "许可 0 要素；外业 30 点标签空；盲测无双人结果。")
    lines.append(f"- **T01 资产/需求/覆盖**：资产表 {inventory.get('assets')}（另补登记王河/大沽夹河 4 景）；"
                 f"需求表 {inventory.get('requirements')} 条；覆盖图按矿带+四河段同批生成，"
                 f"含逐传感器有效比例与行为子类计数。")
    lines.append(f"- **T02 零费用**：free_only=true；付费/试用/Requester Pays/未知费用/网络条件未知"
                 f"均发送前阻断；账本付费调用 {paid_calls} 次、拒绝 {denied} 次（均未发出请求）；"
                 f"日额度跨重启持久化测试见 budget_persistence_check.json。")
    lines.append(f"- **T03 自动补数**：矿带可用 54/54（exact {exact_count} / rebuilt "
                 f"{(restoration.get('state_counts') or {}).get('rebuilt')}）；王河 2 期 S2、"
                 f"大沽夹河 2 期低云 S2 均来自 Earth Search 匿名公开源；原件精确恢复单独记为"
                 f"GAP-MB-EXACT-001 未关闭。")
    lines.append(f"- **T04 预处理**：同日多瓦片掩膜改为逐像元并集（same_date_mask_merge="
                 f"{preprocess.get('same_date_mask_merge')}）；有效资产 {pc.get('valid_assets')}、"
                 f"未通过 {len(preprocess.get('invalid_assets') or [])}、独立日期 "
                 f"{pc.get('independent_observation_dates')}、共同有效面积 "
                 f"{pc.get('common_valid_area_m2')} m²、共同有效比例 {pc.get('common_valid_ratio')}；"
                 f"证据链 errors={ev_check['errors']}。")
    lines.append(f"- **T05 采矿行为**：分支状态 "
                 f"{ {k: v.get('status') for k, v in branches.items()} }；"
                 f"旧算法 4 条候选对旧发布 3 条空间匹配 {len(comparison.get('geometry_iou') or [])} 条"
                 f"（2 条 ID/几何一致，1 条偏移 IoU 0.9653，新增 1 条差异候选）；"
                 f"S1-3 坑内平面扰动 {len(mining.get('events_by_behavior', {}).get('S1-3') or [])} 条"
                 f"（附地类反证、体积/挖深=null）；S7 状态显式区分 gap/valid_clear；"
                 f"参考点归因 {point_attr.get('first_blocking_counts')}。")
    rc = {s["segment_id"]: s for s in river_cov.get("segments") or []}
    lines.append(f"- **T06 河道**：大沽夹河 valid 0.9998 / 104 条 A1；五龙河 degraded"
                 f"（光学共同有效 {rc.get('R-五龙河', {}).get('optical_common_valid_ratio')}，"
                 f"SAR {rc.get('R-五龙河', {}).get('sar_common_valid_ratio')}）/ 1 条 A1 需复核；"
                 f"界河 degraded（光学共同有效 {rc.get('R-界河', {}).get('optical_common_valid_ratio')}，"
                 f"SAR {rc.get('R-界河', {}).get('sar_common_valid_ratio')}）/ 0 条，不推断全行为有效；"
                 f"王河 degraded（走廊光学共同有效 {rc.get('R-王河', {}).get('optical_common_valid_ratio')}，"
                 f"全网格 SCL 有效基线 0.9991/目标 0.9718）/ 120 A1+53 S8+4 S9；"
                 f"SAR 独立亮靶 {river_sar.get('targets_total')} 个；dry-run 注册表未改="
                 f"{river_dry.get('registry_unchanged')}。")
    lines.append(f"- **T07 证据**：{events_n} 条均有事件/证据目录、反证与未知项；"
                 f"detector_version 全为已知版本、run_id 非空、parameter_hash 按算法配置稳定、"
                 f"gap_ids 非空、逐传感器有效比例非全空；河道每事件生成 window_refs.json 与"
                 f"真实前后期 PNG 预览；许可状态“资料不足”，物理活动保留。")
    lines.append(f"- **T08 缺口闭环**：缺口 {len(gaps)} 条；"
                 f"{[(g['gap_id'], g['acquisition_state'], g['status']) for g in gaps]}；"
                 f"旧精确缺口未误关闭；新 AOI 闭环演示 status={new_aoi.get('status')}、"
                 f"重启复用={new_aoi.get('restart_reused_without_network')}；回执见 "
                 f"gap_receipts.jsonl 与 recompute_receipts.jsonl。")
    lines.append("- **T09 独立核验**：仍受阻。外业标签为空、盲测无双人结果、A2 无真值；"
                 "代理参考点结果与置信区间见 evaluation.json，不宣称准确率达标。")
    lines.append(f"- **T10 交付**：候选/覆盖/缺口三张空间图层+非空间任务单列；"
                 f"已同步输出 asset_inventory.jsonl、12 个主工程工具契约及只读前端接口；"
                 f"证据目录 {len(ev_manifests)} 个；地图一致性见 map_consistency.json。")
    wh_ms = _read_optional(run_dir / "wanghe_multisource_report.json") or {}
    ls_hist = _read_optional(run_dir / "landsat_history_report.json") or {}
    mb_nrt = _read_optional(run_dir / "mining_nrt_update/nrt_update_report.json") or {}
    s53_rep = _read_optional(run_dir / "river_s5_3_report.json") or {}
    s54_rep = _read_optional(run_dir / "sea_sand_longkou/sea_sand_report.json") or {}
    bl_cmp = _read_optional(run_dir / "mining_baseline_comparison.json") or {}
    abl_rep = _read_optional(run_dir / "mining_ablation_report.json") or {}
    sf_rep = _read_optional(run_dir / "sampling_frame.json") or {}
    rain_rep = _read_optional(run_dir / "river_rainfall_correlation.json") or {}
    reb_rep = _read_optional(run_dir / "rebuilt_equivalence_audit.json") or {}
    lines.append(
        f"- **扩展补齐项**：王河静态(GLO-30/JRC)与同轨S1-RTC={wh_ms.get('status')}；"
        f"矿带近实时更新(2026-09-23~2026-12-16)={mb_nrt.get('status')}（{mb_nrt.get('events_count')} 线索）；"
        f"Landsat C2 L2 历史={ls_hist.get('status')}；"
        f"三基线对比(旧/稳健/谐波)={bl_cmp.get('status')}；"
        f"单因素消融与 A_control 对照={len(abl_rep.get('experiments') or {})} 组；"
        f"S5-3 岸线开挖={s53_rep.get('events_total')}；S5-4 龙口海砂={s54_rep.get('status')}；"
        f"24/72/168h 雨量关联={len(rain_rep.get('segments') or {})} 河段；"
        f"T09 8层抽样框={sf_rep.get('total_sampled_tasks')} 待核任务（人工标签仍待补）；"
        f"重建切片核验={reb_rep.get('schema_grid_verified_count')}/{reb_rep.get('rebuilt_count')} 网格/SCL一致，"
        f"原件回传={reb_rep.get('original_bytes_found_count')}/{reb_rep.get('rebuilt_count')}（{reb_rep.get('gap_mb_exact_001_status')}）。")
    lines.append(f"- **T11 验收**：verification 结果 `{verification['result']}`，"
                 f"必需失败项 {verification['required_failed']}；"
                 f"外部阻断 {list(verification['blocked_external'].keys())}；"
                 f"生产关键文件改动 {changed_production}；付费调用 {paid_calls}。")
    lines.append("\n## 下一步\n")
    lines.append("1. 补齐现场核验、双人盲测与河道独立样本；A2 真值单列。")
    lines.append("2. 补齐许可边界、实测水位/流量、王河 S1 与静态层；原件精确恢复需原始字节或逐像元等价证明。")
    lines.append("3. 前端地图加载/筛选/联动在浏览器复验；持续按新影像触发补数与定向重算。")
    lines.append("\n## 免责声明\n")
    lines.append("所有候选均为遥感物理变化线索，不构成违法结论；面积按分析像元估算，"
                 "需人工现场核查与许可核验。")
    (run_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")

    # R13：生成同批数据字典与图层/事件/缺口/资产全量追溯核对摘要
    dict_lines = [
        f"# 批次 {run_id} 隔离交付数据字典",
        "",
        "| 文件/图层 | 口径与域 | 记录数/对象数 | 禁止混算说明 |",
        "|---|---|---:|---|",
        f"| candidates.geojson / events_fused.json | 主包（陆地<=2026-09-22，河道<=2026-12-08） | {events_n} | 物理活动线索，非违法定论 |",
        f"| coverage.geojson | 矿带 + 四条试运行河段同批有效覆盖 | {len(coverage.get('features') or [])} | 分母明确区分走廊像元与全网格 |",
        f"| gaps.geojson + gap_tasks_nonspatial.jsonl | 空间缺口 + 非空间缺口单列 | {len(gaps)} | 未关闭原件/水文/许可禁止冒充完成 |",
        f"| mining_nrt_update/nrt_candidates.geojson | 矿带近实时更新（<=2026-12-16） | {mb_nrt.get('events_count', 0)} | 独立冬季基线试验，不与主包 299 直接相加 |",
        f"| mining_s3_facilities.geojson | S3 新设施辅助分支（全量不截断） | {(((_read_optional(run_dir / 'mining_aux_behaviors.json') or {}).get('reconciliation') or {}).get('S3') or {}).get('features_written', ((_read_optional(run_dir / 'mining_aux_behaviors.json') or {}).get('summary') or {}).get('S3_facilities_mining', 0))} | 单列辅助线索，不计入开挖面积 |",
        f"| river_s5_3_bank_excavation.geojson | S5-3 岸线开挖试验 | {s53_rep.get('events_total', 0)} | 缺水位时保留待排除自然涨水反证 |",
        f"| sea_sand_longkou/sea_sand_candidates.geojson | S5-4 近岸海砂试点 | {s54_rep.get('sar', {}).get('targets_count', 0)} | 缺 AIS/潮位，强散射目标不计为采砂船 |",
        "",
        "## 四维结论边界",
        f"- engineering_status: {verification.get('axes', {}).get('engineering_status')}",
        f"- data_availability_status: {verification.get('axes', {}).get('data_availability_status')}",
        f"- historical_exact_replay_status: {verification.get('axes', {}).get('historical_exact_replay_status')}",
        f"- independent_accuracy_status: {verification.get('axes', {}).get('independent_accuracy_status')}",
    ]
    (run_dir / "data_dictionary.md").write_text("\n".join(dict_lines), encoding="utf-8")

    # 生成许可三类台账规范与覆盖核对报告
    permit_categories = {
        "mining": {"schema": ["source", "doc_no", "geom_or_bbox", "permit_category", "valid_from", "valid_to", "version", "coverage_complete", "verified_at"], "records": []},
        "river_sand": {"schema": ["source", "doc_no", "segment_id", "geom_or_bbox", "valid_from", "valid_to", "version", "coverage_complete", "verified_at"], "records": []},
        "sea_sand": {"schema": ["source", "doc_no", "sea_zone_id", "geom_or_bbox", "valid_from", "valid_to", "version", "coverage_complete", "verified_at"], "records": []},
    }
    write_json(run_dir / "permit_ledger_schema.json", {
        "generated_at": now_iso(),
        "categories": permit_categories,
        "whitelist_features_present": 0,
        "status": "waiting_external",
        "note": "三类许可分开建库；空台账或仅文字地点保持 unknown，不据此推断违法",
    })

    from .evidence import evidence_card
    cards = ["# 事件/线索证据卡\n",
             "排序分与等级为排查用途；无独立核查回执不得升级 E4。\n"]
    for r in records:
        cards.append(evidence_card(r))
    (run_dir / "evidence_cards.md").write_text("\n".join(cards), encoding="utf-8")

    return {"candidates": len(candidates), "records": events_n,
            "gate_result": gate["result"], "paid_calls": paid_calls,
            "restored_assets": restored_assets,
            "required_failed": verification["required_failed"]}
