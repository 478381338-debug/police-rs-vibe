"""T11 独立复验：从真实产物读取并校验 P0 一致性，任何必需项失败即判 fail。"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from .util import now_iso, read_jsonl, sha256_file, write_json

RIVER_IDS = ("R-五龙河", "R-大沽夹河", "R-界河", "R-王河")
KNOWN_DETECTORS = {
    "yantai-open-quarry-v4", "rsfree-s1-1-v1", "rsfree-s1-3-v1",
    "rsfree-s7-v1", "rsfree-sar-cfar-v1", "river-three-targets-v1",
}


def _load(path: Path, default=None):
    if Path(path).is_file():
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return default
    return default


def check_category_consistency(records: list[dict], candidates: list[dict],
                               river_feats: list[dict] | None = None) -> dict[str, Any]:
    errors = []
    expected = Counter()
    if river_feats is not None:
        for f in river_feats:
            pr = f.get("properties") or {}
            expected[(pr.get("target"), pr.get("subtype"))] += 1
    for r in records:
        st = r.get("source_subtype")
        if r.get("domain") == "river" and st:
            st_u = str(st).upper()
            if st_u.startswith("A1") and r.get("behavior_type") != "beach_dry_mining":
                errors.append(f"subtype_mismatch:{r.get('event_id')}:{st}->{r.get('behavior_type')}")
            if st_u.startswith("A2") and r.get("behavior_type") != "in_water_optical":
                errors.append(f"subtype_mismatch:{r.get('event_id')}:{st}->{r.get('behavior_type')}")
            if st_u.startswith("B_") and (
                    r.get("behavior_type") != "river_encroachment"
                    or r.get("behavior_code") != "S8"):
                errors.append(f"B_not_S8:{r.get('event_id')}:{st}->{r.get('behavior_type')}")
            if st_u.startswith("C") and (
                    r.get("behavior_type") != "water_quality_anomaly"
                    or r.get("behavior_code") != "S9"):
                errors.append(f"C_not_S9:{r.get('event_id')}:{st}->{r.get('behavior_type')}")
            if r.get("behavior_type") in ("beach_dry_mining", "in_water_optical") and \
                    not st_u.startswith(("A1", "A2")):
                errors.append(f"non_A_as_sand_mining:{r.get('event_id')}:{st}")
    for c in candidates:
        pr = c.get("properties") or {}
        if pr.get("domain") == "river":
            if pr.get("behavior_type") == "beach_dry_mining" and not str(
                    pr.get("source_subtype") or "").upper().startswith("A1"):
                errors.append(f"candidate_A1_mismatch:{pr.get('event_id')}")
            if pr.get("behavior_type") == "river_encroachment" and not str(
                    pr.get("source_subtype") or "").upper().startswith("B_"):
                errors.append(f"candidate_S8_mismatch:{pr.get('event_id')}")
            if pr.get("behavior_type") == "water_quality_anomaly" and not str(
                    pr.get("source_subtype") or "").upper().startswith("C"):
                errors.append(f"candidate_S9_mismatch:{pr.get('event_id')}")
    by_behavior = Counter(r.get("behavior_type") for r in records)
    by_sub = Counter(r.get("source_subtype") for r in records if r.get("domain") == "river")
    return {
        "passed": not errors, "errors": errors[:50],
        "behavior_counts": dict(by_behavior),
        "subtype_counts": dict(by_sub),
        "expected_taxonomy": {
            "A1_beach_sand": "beach_dry_mining/S5-1",
            "A2_*": "in_water_optical/S5-2o",
            "B_*": "river_encroachment/S8",
            "C*": "water_quality_anomaly/S9",
        },
        "note": "原 target/subtype 保留；B_* 不是采砂，C* 不是水中采砂",
    }


def check_time_contract(fused: dict, snapshot: dict,
                        temporal: dict | None = None) -> dict[str, Any]:
    errors = []
    dom_as_of = fused.get("domain_as_of") or {}
    if dom_as_of.get("land") != "2026-09-22":
        errors.append("missing_or_wrong_land_as_of")
    if not dom_as_of.get("river") or dom_as_of.get("river") > "2026-12-16":
        errors.append("missing_or_invalid_river_as_of")
    snap_dom = snapshot.get("as_of_by_domain") or snapshot.get("domain_as_of") or {}
    if not snap_dom:
        errors.append("snapshot_missing_domain_as_of")
    records = fused.get("records") or []
    temporal = temporal or {}
    for r in records:
        dom = r.get("domain")
        cut = dom_as_of.get(dom)
        for key in ("first_visible_date", "latest_active_date", "observed_through"):
            val = r.get(key)
            if val and cut and str(val)[:10] > str(cut):
                errors.append(f"future_or_cross_domain_date:{r.get('event_id')}:{key}={val}>{cut}")
        if dom == "river":
            tm = temporal.get(r.get("segment_id")) or {}
            actual = tm.get("target_acquisition_date")
            if actual and str(r.get("latest_active_date"))[:10] != str(actual):
                errors.append(f"river_request_date_used_as_imaging:{r.get('event_id')}:"
                              f"{r.get('latest_active_date')}!=actual {actual}")
            if r.get("source_request_date") and actual and \
                    str(r.get("latest_active_date"))[:10] == str(r.get("source_request_date"))[:10] \
                    and str(r.get("source_request_date"))[:10] != str(actual):
                errors.append(f"river_request_date_equals_latest:{r.get('event_id')}")
        if r.get("observed_through") and r.get("latest_active_date") and \
                str(r["observed_through"])[:10] < str(r["latest_active_date"])[:10]:
            errors.append(f"observed_through_before_latest:{r.get('event_id')}")
    for item in snapshot.get("items") or []:
        if not item.get("observed_through"):
            errors.append(f"snapshot_item_missing_observed_through:{item.get('id')}")
    return {
        "passed": not errors, "errors": errors[:50],
        "domain_as_of": dom_as_of,
        "snapshot_as_of_by_domain": snap_dom,
        "note": "陆地截止 2026-09-22；河道截止 2026-12-08；真实成像日与请求日分列",
    }


def check_provenance(fused: dict, assets_rows: list[dict], candidates: list[dict],
                     provenance: dict) -> dict[str, Any]:
    errors = []
    asset_ids = {a.get("scene_id") for a in assets_rows if a.get("scene_id")}
    records = fused.get("records") or []
    cand_ids = [c.get("properties", {}).get("event_id") for c in candidates]
    prov_ids = [e.get("event_id") for e in provenance.get("events") or []]
    rec_ids = [r.get("event_id") for r in records]
    if any(not x for x in cand_ids + prov_ids + rec_ids):
        errors.append("empty_event_id")
    if len(cand_ids) != len(set(cand_ids)) or len(rec_ids) != len(set(rec_ids)):
        errors.append("duplicate_event_id")
    if set(cand_ids) != set(prov_ids) or set(cand_ids) != set(rec_ids):
        errors.append(
            f"event_id_set_mismatch:cand={len(cand_ids)}:prov={len(prov_ids)}:rec={len(rec_ids)}")
    missing_refs = []
    for r in records:
        sids = r.get("acquisition_ids") or []
        if not sids:
            errors.append(f"empty_scene_refs:{r.get('event_id')}")
        for sid in sids:
            if sid not in asset_ids:
                missing_refs.append((r.get("event_id"), sid))
        if r.get("detector_version") in (None, "", "unknown", "unregistered"):
            errors.append(f"detector_version_unknown:{r.get('event_id')}")
        if not r.get("run_id") or r.get("run_id") == "rsfree_unspecified":
            errors.append(f"run_id_missing:{r.get('event_id')}")
        if not r.get("parameter_hash"):
            errors.append(f"parameter_hash_missing:{r.get('event_id')}")
        if not r.get("gap_ids"):
            errors.append(f"gap_ids_empty:{r.get('event_id')}")
        ratios = r.get("valid_ratio_by_sensor") or {}
        if not any(isinstance(v, (int, float)) for v in ratios.values()):
            errors.append(f"valid_ratio_by_sensor_all_null:{r.get('event_id')}")
    # 参数指纹稳定：同 detector_version 必须同 hash
    hashes = defaultdict(set)
    for r in records:
        hashes[r.get("detector_version")].add(r.get("parameter_hash"))
    for dv, hs in hashes.items():
        if len(hs) > 1:
            errors.append(f"parameter_hash_unstable:{dv}:{sorted(hs)}")
    if missing_refs:
        errors.append(f"missing_scene_refs:{len(missing_refs)}")
    return {
        "passed": not errors, "errors": errors[:50],
        "missing_scene_refs_count": len(missing_refs),
        "missing_scene_refs_sample": missing_refs[:10],
        "detector_versions": {k: sorted(v) for k, v in hashes.items()},
        "assets_scene_ids": len(asset_ids),
        "event_count": len(records),
    }


def check_coverage_sync(coverage: dict, river_cov: dict, candidates: list[dict],
                        preprocess: dict, sensor_cov: dict | None = None,
                        temporal: dict | None = None) -> dict[str, Any]:
    errors = []
    feats = coverage.get("features") or []
    by_scope = {}
    for f in feats:
        pr = f.get("properties") or {}
        by_scope.setdefault(pr.get("scope_id"), []).append(f)
        if not f.get("geometry"):
            errors.append(f"coverage_missing_geometry:{pr.get('scope_id')}")
    # 矿带同步
    mb = (by_scope.get("mining_belt") or [{}])[0].get("properties") or {}
    pc = preprocess.get("coverage") or {}
    if mb.get("common_valid_area_m2") != pc.get("common_valid_area_m2"):
        errors.append(f"mining_common_area_mismatch:{mb.get('common_valid_area_m2')}!={pc.get('common_valid_area_m2')}")
    if mb.get("common_valid_ratio") != pc.get("common_valid_ratio"):
        errors.append("mining_common_ratio_mismatch")
    if mb.get("same_date_mask_merge") != "union_or":
        errors.append("same_date_mask_not_union")
    if mb.get("local_assets_present") != 54:
        errors.append("mining_coverage_assets_not_54")
    # 河道逐段对账
    cand_counts = Counter((c.get("properties") or {}).get("segment_id")
                          for c in candidates)
    sub_counts = defaultdict(Counter)
    for c in candidates:
        pr = c.get("properties") or {}
        sub_counts[pr.get("segment_id")][pr.get("source_subtype")] += 1
    rows = {r["segment_id"]: r for r in river_cov.get("segments") or []}
    sc_segs = (sensor_cov or {}).get("segments") or {}
    for sid in RIVER_IDS:
        row = rows.get(sid)
        if not row:
            errors.append(f"river_coverage_row_missing:{sid}")
            continue
        cov_f = (by_scope.get(sid) or [{}])[0].get("properties") or {}
        if not cov_f:
            errors.append(f"coverage_geojson_river_missing:{sid}")
        if row.get("candidates") != cand_counts.get(sid, 0):
            errors.append(f"river_candidate_count_mismatch:{sid}:"
                          f"coverage={row.get('candidates')}!={cand_counts.get(sid, 0)}")
        if cov_f.get("candidates") != cand_counts.get(sid, 0):
            errors.append(f"geojson_candidate_count_mismatch:{sid}:"
                          f"{cov_f.get('candidates')}!={cand_counts.get(sid, 0)}")
        if row.get("candidates_by_subtype") != dict(sub_counts[sid]):
            errors.append(f"subtype_count_mismatch:{sid}")
        sc = sc_segs.get(sid) or {}
        opt = sc.get("optical") or {}
        sar = sc.get("sar") or {}
        if row.get("optical_available") != bool(opt.get("available")):
            errors.append(f"optical_available_mismatch:{sid}")
        if row.get("sar_available") != bool(sar.get("available")):
            errors.append(f"sar_available_mismatch:{sid}")
        if opt.get("available") and row.get("optical_common_valid_ratio") != opt.get("common_valid_ratio"):
            errors.append(f"optical_common_ratio_mismatch:{sid}")
        if sar.get("available") and row.get("sar_common_valid_ratio") != sar.get("common_valid_ratio"):
            errors.append(f"sar_common_ratio_mismatch:{sid}")
    dagu = rows.get("R-大沽夹河") or {}
    if dagu.get("status") != "valid" or abs(float(dagu.get("valid_ratio") or 0) - 0.9998) > 1e-4:
        errors.append(f"dagu_not_synced:status={dagu.get('status')}:valid={dagu.get('valid_ratio')}")
    if dagu.get("candidates") != 104:
        errors.append(f"dagu_candidate_count_stale:{dagu.get('candidates')}")
    wh = rows.get("R-王河") or {}
    wh_sar_expected = bool((sc_segs.get("R-王河") or {}).get("sar", {}).get("available"))
    if wh.get("optical_available") is not True or wh.get("sar_available") != wh_sar_expected:
        errors.append("wanghe_sensor_availability_wrong")
    if wh.get("target_acquisition_date") != "2026-11-26" or \
            wh.get("baseline_acquisition_date") != "2025-11-21":
        errors.append("wanghe_dates_wrong")
    if wh.get("optical_common_valid_ratio") is None:
        errors.append("wanghe_common_ratio_missing")
    if wh.get("candidates_by_behavior", {}).get("sand_A1") != 120 or \
            wh.get("candidates_by_behavior", {}).get("encroachment") != 53 or \
            wh.get("candidates_by_behavior", {}).get("water_anomaly") != 4:
        errors.append("wanghe_subtype_counts_wrong")
    wl = rows.get("R-五龙河") or {}
    if wl.get("optical_branch_usable") is not False or wl.get("sar_branch_usable") is not True:
        errors.append("wulong_branch_flags_wrong")
    if wl.get("optical_available") is False or wl.get("sar_available") is False:
        errors.append("wulong_availability_contradiction")
    if (rows.get("R-界河") or {}).get("optical_branch_usable") is not False:
        errors.append("jiehe_optical_branch_should_be_insufficient")
    return {
        "passed": not errors, "errors": errors[:50],
        "river_counts": {k: cand_counts.get(k, 0) for k in RIVER_IDS},
        "subtype_counts": {k: dict(sub_counts[k]) for k in RIVER_IDS},
        "note": "覆盖图/覆盖表/候选逐项对账；补数结果已回写",
    }


def check_gaps_spatial(gaps_geo: dict, gap_tasks: list[dict],
                       nonspatial: list[dict],
                       reb_audit: dict | None = None) -> dict[str, Any]:
    errors = []
    for f in gaps_geo.get("features") or []:
        if not f.get("geometry"):
            errors.append(f"spatial_gap_without_geometry:{f.get('properties', {}).get('gap_id')}")
    non_ids = {g.get("gap_id") for g in nonspatial}
    if "GAP-HYDRO-PILOT-001" not in non_ids or "GAP-PERMIT-LEDGER-001" not in non_ids:
        errors.append("global_tasks_not_separated")
    by_id = {g.get("gap_id"): g for g in gap_tasks}
    for gid in ("GAP-HYDRO-PILOT-001", "GAP-PERMIT-LEDGER-001"):
        if gid in by_id and by_id[gid].get("spatial") is not False:
            errors.append(f"global_gap_marked_spatial:{gid}")
    exact = by_id.get("GAP-MB-EXACT-001")
    reb_px_verified = int((reb_audit or {}).get("pixel_exact_verified_count") or 0)
    if not exact:
        errors.append("missing_GAP-MB-EXACT-001")
    else:
        exact_closed = exact.get("status") == "resolved" or exact.get("acquisition_state") == "resolved"
        if exact_closed and reb_px_verified < 25:
            errors.append("exact_gap_false_closure")
        if not exact_closed and exact.get("local_items_found", 0) >= 54:
            errors.append("exact_gap_local_found_claims_54")
        if not exact_closed and exact.get("local_items_found") != 29:
            errors.append(f"exact_gap_exact_count_wrong:{exact.get('local_items_found')}")
    usable = by_id.get("GAP-MB-USABLE-001")
    if not usable or usable.get("status") != "resolved":
        errors.append("usable_gap_not_resolved")
    wh_static = by_id.get("GAP-RIVER-WANGHE-STATIC-001")
    if not wh_static:
        errors.append("wanghe_static_gap_missing")
    if any(k.startswith("GAP-MB-CHIP-S2C") for k in by_id):
        errors.append("synthetic_child_gap_present")
    return {"passed": not errors, "errors": errors[:50],
            "spatial_gap_count": len(gaps_geo.get("features") or []),
            "nonspatial_gap_count": len(nonspatial),
            "gap_count": len(gap_tasks)}


def check_evidence_refs(run_dir: Path, records: list[dict]) -> dict[str, Any]:
    errors = []
    land = river = 0
    for r in records:
        eid = r.get("event_id")
        d = run_dir / "evidence" / str(eid)
        if not d.is_dir():
            errors.append(f"evidence_dir_missing:{eid}")
            continue
        for fn in ("event.json", "mask.geojson", "evidence_manifest.json"):
            if not (d / fn).is_file():
                errors.append(f"evidence_file_missing:{eid}:{fn}")
        if r.get("domain") == "land":
            land += 1
            if len(list(d.glob("*_preview.png"))) < 2:
                errors.append(f"land_previews_missing:{eid}")
        else:
            river += 1
            wr = _load(d / "window_refs.json")
            if not wr:
                errors.append(f"river_window_refs_missing:{eid}")
                continue
            for period in ("baseline", "target"):
                sp = (wr.get("periods") or {}).get(period) or {}
                files = sp.get("files") or []
                if not files:
                    errors.append(f"river_window_{period}_missing:{eid}")
                    continue
                p = Path(files[0])
                if not p.is_absolute():
                    p = run_dir.parents[2] / p if not (run_dir / p).is_file() else run_dir / p
                if not p.is_file():
                    p2 = Path(run_dir.parent.parent.parent / files[0])
                    if not p2.is_file():
                        errors.append(f"river_window_file_missing:{eid}:{period}")
                if not (d / f"{period}_preview.png").is_file():
                    errors.append(f"river_preview_missing:{eid}:{period}")
    return {"passed": not errors, "errors": errors[:50],
            "land_events": land, "river_events": river}


def field_verification_gate(field_labels_nonempty: int,
                            blind_human_labels_present: bool,
                            blind_m2_gate_passed: bool) -> dict[str, Any]:
    """无真值保持 blocked；真实回执齐全后动态解除阻断（A22 升级条件）。"""
    if field_labels_nonempty > 0 and blind_human_labels_present and blind_m2_gate_passed:
        return {"status": "available",
                "reason": "已具备现场标签与双人盲测回执，可重算独立指标"}
    return {"status": "blocked",
            "reason": "外业 field_label 为空、盲测无双人结果；不得宣称达标",
            "field_labels_nonempty": field_labels_nonempty,
            "blind_human_labels_present": blind_human_labels_present,
            "blind_m2_gate_passed": blind_m2_gate_passed}


def run_verification(root: str | Path, run_dir: str | Path) -> dict[str, Any]:
    from .audit import audit_release
    root = Path(root).resolve()
    run_dir = Path(run_dir)
    audit = _load(run_dir / "audit_t00.json", {}) or {}
    preprocess = _load(run_dir / "preprocess_report.json", {}) or {}
    fused = _load(run_dir / "events_fused.json", {}) or {}
    snapshot = _load(run_dir / "events_snapshot.json", {}) or {}
    candidates_doc = _load(run_dir / "candidates.geojson", {}) or {}
    provenance = _load(run_dir / "provenance_manifest.json", {}) or {}
    coverage = _load(run_dir / "coverage.geojson", {}) or {}
    river_cov = _load(run_dir / "river_coverage.json", {}) or {}
    sensor_cov = _load(run_dir / "river_sensor_coverage.json", {}) or {}
    temporal = (_load(run_dir / "river_temporal_meta.json", {}) or {}).get("segments") or {}
    gaps_geo = _load(run_dir / "gaps.geojson", {}) or {}
    gap_tasks = read_jsonl(run_dir / "gap_tasks.jsonl")
    nonspatial = read_jsonl(run_dir / "gap_tasks_nonspatial.jsonl")
    assets = read_jsonl(run_dir / "assets.jsonl")
    ledger = read_jsonl(run_dir / "acquisition_ledger.jsonl")
    river_feats = (_load(run_dir / "river_replay_candidates.geojson", {}) or {}).get(
        "features") or []
    records = fused.get("records") or []
    candidates = candidates_doc.get("features") or []
    checks = {}

    # 1) 生产输入未改
    snap = audit.get("input_snapshot") or {}
    changed = []
    for relp, info in snap.items():
        p = root / relp
        if info.get("exists"):
            if not p.is_file() or sha256_file(p) != info.get("sha256"):
                changed.append(relp)
    checks["production_untouched"] = {"passed": len(changed) == 0,
                                      "changed_files": changed}

    # 2) 零费用
    paid = [r for r in ledger if float(r.get("estimated_cost_cny") or 0) > 0
            or r.get("operation") in ("paid", "trial", "requester_pays")]
    denied_leak = [r for r in ledger if r.get("allowed") is False
                   and int(r.get("transfer_bytes") or 0) > 0]
    checks["zero_paid_calls"] = {
        "passed": len(paid) == 0 and len(denied_leak) == 0,
        "paid_calls": len(paid), "denied_with_transfer": len(denied_leak),
        "denied_decisions": sum(1 for r in ledger if r.get("allowed") is False)}

    # 3) 同日掩膜并集与预处理
    pc = preprocess.get("coverage") or {}
    checks["preprocess_same_day_union"] = {
        "passed": preprocess.get("same_date_mask_merge") == "union_or"
        and pc.get("valid_assets") == 54 and not pc.get("invalid_assets"),
        "merge_mode": preprocess.get("same_date_mask_merge"),
        "valid_assets": pc.get("valid_assets"),
        "common_valid_area_m2": pc.get("common_valid_area_m2"),
        "common_valid_ratio": pc.get("common_valid_ratio"),
        "independent_dates": pc.get("independent_observation_dates"),
    }

    # 4) 证据链与事件集合
    from .preprocess import check_evidence_chain
    ec = check_evidence_chain(run_dir)
    checks["evidence_chain"] = {"passed": ec["ok"], "errors": ec["errors"][:20]}

    # 5) P0 专项
    checks["category_consistent"] = check_category_consistency(
        records, candidates, river_feats)
    checks["time_consistent"] = check_time_contract(fused, snapshot, temporal)
    checks["provenance_complete"] = check_provenance(fused, assets, candidates, provenance)
    checks["coverage_synced"] = check_coverage_sync(
        coverage, river_cov, candidates, preprocess, sensor_cov, temporal)
    reb_audit = _load(run_dir / "rebuilt_equivalence_audit.json", {}) or {}
    checks["gaps_spatial"] = check_gaps_spatial(gaps_geo, gap_tasks, nonspatial, reb_audit)
    checks["evidence_refs"] = check_evidence_refs(run_dir, records)

    # 6) 工具真实执行 / 新 AOI 闭环 / 测试
    tools_doc = _load(run_dir / "tool_contracts_evidence.json", {}) or {}
    tool_required = ["search_available_scenes", "fetch_authorized_data",
                     "validate_new_assets", "run_behavior_detector",
                     "rerun_affected_tasks"]
    tool_errors = []
    for k in tool_required:
        v = tools_doc.get(k) or {}
        if not v or v.get("executed") is False or "no_authorized" in str(v.get("reason", "")):
            tool_errors.append(f"tool_not_real_or_missing:{k}")
    if tools_doc.get("fetch_authorized_data", {}).get("reused") is not True:
        tool_errors.append("fetch_not_verified_reuse")
    checks["tool_execution_real"] = {"passed": not tool_errors, "errors": tool_errors}

    new_aoi = _load(run_dir / "new_aoi_cycle_report.json")
    if new_aoi:
        checks["new_aoi_cycle"] = {
            "passed": bool(new_aoi.get("status") == "resolved" and
                           new_aoi.get("restart_reused_without_network") and
                           new_aoi.get("state_transitions")),
            "status": new_aoi.get("status"),
            "restart_reused_without_network": new_aoi.get("restart_reused_without_network"),
            "transitions": new_aoi.get("state_transitions"),
        }
    else:
        checks["new_aoi_cycle"] = {"passed": False, "errors": ["new_aoi_cycle_report_missing"]}

    budget = _load(run_dir / "budget_persistence_check.json")
    if budget:
        checks["budget_persistence"] = {
            "passed": bool(budget.get("passed")), "detail": budget.get("detail")}
    else:
        checks["budget_persistence"] = {"passed": False,
                                        "errors": ["budget_persistence_check_missing"]}

    test_rep = _load(run_dir / "regression_test_report.json", {}) or {}
    checks["tests_passed"] = {"passed": bool(test_rep.get("passed") is True and
                                             test_rep.get("returncode") == 0),
                              "tests": test_rep.get("tests")}
    # 7) 外部受阻项：严格按真实证据动态判定，不写死固定阻断
    by_gid = {g.get("gap_id"): g for g in gap_tasks}
    import csv as _csv
    fv_path = root / "data/yantai_samples/field_verification_30_20261209.csv"
    field_nonempty = 0
    if fv_path.is_file():
        with fv_path.open(encoding="utf-8-sig", newline="") as fh:
            field_nonempty = sum(1 for r in _csv.DictReader(fh)
                                 if (r.get("field_label") or "").strip())
    blind = _load(root / "data/yantai_samples/blind60/READINESS.json", {}) or {}
    human_labels_present = bool(blind.get("human_labels_present"))
    m2_gate_passed = bool(blind.get("m2_gate_passed"))

    blocked: dict[str, Any] = {}
    if field_nonempty < 30:
        blocked["field_verification"] = {
            "status": "blocked", "field_labels_present": field_nonempty,
            "required": 30, "evidence": "data/yantai_samples/field_verification_30_20261209.csv",
        }
    if not (human_labels_present and m2_gate_passed):
        blocked["blind_eval"] = field_verification_gate(
            field_nonempty, human_labels_present, m2_gate_passed)

    hydro_gap = by_gid.get("GAP-HYDRO-PILOT-001") or {}
    hydro_tbl = _load(run_dir / "river_hydrology_table.json", {}) or {}
    if hydro_gap.get("status") != "resolved" and not hydro_tbl.get("all_segments_measured"):
        blocked["hydrology"] = {
            "status": "blocked", "gap": hydro_gap.get("status"),
            "missing_segments": hydro_tbl.get("missing_measured_segments") or RIVER_IDS,
        }

    permit_gap = by_gid.get("GAP-PERMIT-LEDGER-001") or {}
    wl_count = sum(len((_load(p, {}) or {}).get("features") or [])
                   for p in (root / "data/river_whitelist").glob("*.geojson"))
    if permit_gap.get("status") != "resolved" and wl_count <= 0:
        blocked["permit"] = {"status": "blocked", "gap": permit_gap.get("status"),
                             "whitelist_features": wl_count}

    wh_gap = by_gid.get("GAP-RIVER-WANGHE-STATIC-001") or {}
    wh_cov = next((r for r in (river_cov.get("segments") or [])
                   if r.get("segment_id") == "R-王河"), {})
    if wh_cov.get("status") == "degraded" or (wh_gap and wh_gap.get("status") != "resolved"):
        blocked["wanghe_degraded"] = {
            "status": "blocked", "coverage_status": wh_cov.get("status"),
            "gap": wh_gap.get("status"),
        }

    exact_gap = by_gid.get("GAP-MB-EXACT-001") or {}
    reb_audit = _load(run_dir / "rebuilt_equivalence_audit.json", {}) or {}
    exact_found = int(exact_gap.get("local_items_found") or 0)
    if exact_gap and exact_gap.get("status") != "resolved" and exact_found < 54:
        blocked["mining_exact_original_bytes"] = {
            "status": "blocked", "gap": exact_gap.get("status"),
            "exact_assets": exact_found,
            "rebuilt_pixel_verified": reb_audit.get("pixel_exact_verified_count", 0),
        }

    eval_doc = _load(run_dir / "evaluation.json", {}) or {}
    a2_truth_ok = bool(eval_doc.get("a2_truth_present")) or (
        root / "data/yantai_samples/a2_truth.json").is_file()
    if not a2_truth_ok:
        blocked["a2_inwater_no_truth"] = {
            "status": "blocked",
            "candidates_A2": sum(
                1 for r in records
                if str(r.get("source_subtype") or "").upper().startswith("A2")),
        }

    failed = [k for k, v in checks.items() if not v.get("passed")]
    result = ("fail" if failed else
              ("pass_with_blocked_verification" if blocked else "pass"))
    axes = {
        "engineering_status": "passed" if not failed else "failed",
        "data_availability_status": "sufficient" if not any(
            k in blocked for k in ("hydrology", "permit", "wanghe_degraded")
        ) else "degraded",
        "historical_exact_replay_status": (
            "exact_54_of_54" if "mining_exact_original_bytes" not in blocked else
            f"partial_exact_{exact_found}_of_54"
        ),
        "independent_accuracy_status": "verified" if not any(
            k in blocked for k in ("field_verification", "blind_eval", "a2_inwater_no_truth")
        ) else "blocked_missing_truth",
    }
    doc = {
        "generated_at": now_iso(), "result": result,
        "axes": axes,
        "required_failed": failed, "checks": checks,
        "blocked_external": blocked,
        "note": "必需项任一失败即 fail；四维结论分列；仅实际未解决项记入 blocked_external",
    }
    write_json(run_dir / "verification.json", doc)
    return doc
