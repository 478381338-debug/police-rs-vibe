"""独立验收报告 P0 修复回归测试：类别、时间、覆盖同步、溯源、缺口、失败即失败。"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from rs_free.evidence import classify_behavior
from rs_free.mining import detect_remining
from rs_free.policy import FreeOnlyPolicy
from rs_free.preprocess import preprocess_restored
from rs_free.verify import (check_category_consistency, check_coverage_sync,
                            check_gaps_spatial, check_provenance,
                            check_time_contract)
from rs_free.util import now_iso, sha256_file, write_json

ROOT = Path(__file__).resolve().parents[1]


def test_category_mapping_s8_s9_and_failure_injection():
    a1 = classify_behavior({"target": "sand", "subtype": "A1_beach_sand"}, "river")
    assert a1["behavior_type"] == "beach_dry_mining" and a1["behavior_code"] == "S5-1"
    b = classify_behavior({"target": "encroach", "subtype": "B_reenclosure"}, "river")
    assert b["behavior_type"] == "river_encroachment" and b["behavior_code"] == "S8"
    assert b["source_subtype"] == "B_reenclosure"
    c = classify_behavior({"target": "water_anomaly", "subtype": "C1_algae"}, "river")
    assert c["behavior_type"] == "water_quality_anomaly" and c["behavior_code"] == "S9"
    rec = {
        "event_id": "E1", "domain": "river",
        "behavior_type": "river_encroachment", "behavior_code": "S8",
        "source_target": "encroach", "source_subtype": "B_reenclosure",
    }
    cand = {"properties": {"event_id": "E1", "domain": "river",
                           "behavior_type": "river_encroachment",
                           "source_subtype": "B_reenclosure"}}
    good = check_category_consistency([rec], [cand])
    assert good["passed"] is True
    bad_rec = dict(rec)
    bad_rec["behavior_type"] = "bank_excavation"
    bad = check_category_consistency([bad_rec], [cand])
    assert bad["passed"] is False and any("B_not_S8" in e for e in bad["errors"])
    bad_rec2 = dict(rec, behavior_type="beach_dry_mining",
                    source_subtype="C1_algae", behavior_code="S5-1")
    bad2 = check_category_consistency([bad_rec2], [])
    assert bad2["passed"] is False


def test_time_contract_domain_as_of_and_future_injection():
    tm = {"R-大沽夹河": {"target_acquisition_date": "2026-11-26",
                         "baseline_acquisition_date": "2025-11-28"}}
    fused = {
        "domain_as_of": {"land": "2026-09-22", "river": "2026-12-08"},
        "records": [{
            "event_id": "R1", "domain": "river", "segment_id": "R-大沽夹河",
            "latest_active_date": "2026-11-26", "first_visible_date": "2026-11-26",
            "observed_through": "2026-11-26", "source_request_date": "2026-12-04"}],
    }
    snap = {"as_of_by_domain": {"land": "2026-09-22", "river": "2026-12-08"},
            "items": [{"id": "R1", "observed_through": "2026-11-26"}]}
    good = check_time_contract(fused, snap, tm)
    assert good["passed"] is True
    bad_fused = json.loads(json.dumps(fused))
    bad_fused["records"][0]["latest_active_date"] = "2026-12-04"
    bad = check_time_contract(bad_fused, snap, tm)
    assert bad["passed"] is False
    assert any("river_request_date_used_as_imaging" in e or
               "observ" in e or "cross" in e for e in bad["errors"])
    future = json.loads(json.dumps(fused))
    future["records"][0]["latest_active_date"] = "2026-12-20"
    future["records"][0]["observed_through"] = "2026-12-20"
    assert check_time_contract(future, snap, tm)["passed"] is False


def _good_coverage_fixture():
    def cfeat(scope, **props):
        return {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": []},
                "properties": {"scope_id": scope, **props}}
    coverage = {"features": [
        cfeat("mining_belt", common_valid_area_m2=285302400.0,
              common_valid_ratio=0.9995, same_date_mask_merge="union_or",
              local_assets_present=54),
        cfeat("R-五龙河", candidates=1),
        cfeat("R-大沽夹河", candidates=104),
        cfeat("R-界河", candidates=0),
        cfeat("R-王河", candidates=177),
    ]}
    river_cov = {"segments": [
        {"segment_id": "R-五龙河", "candidates": 1,
         "candidates_by_subtype": {"A1_beach_sand": 1},
         "optical_available": True, "sar_available": True,
         "optical_common_valid_ratio": 0.295, "sar_common_valid_ratio": 1.0,
         "optical_branch_usable": False, "sar_branch_usable": True,
         "status": "degraded", "valid_ratio": 1.0},
        {"segment_id": "R-大沽夹河", "candidates": 104,
         "candidates_by_subtype": {"A1_beach_sand": 104},
         "optical_available": True, "sar_available": True,
         "optical_common_valid_ratio": 1.0, "sar_common_valid_ratio": 0.9998,
         "status": "valid", "valid_ratio": 0.9998},
        {"segment_id": "R-界河", "candidates": 0, "candidates_by_subtype": {},
         "optical_available": True, "sar_available": True,
         "optical_common_valid_ratio": 0.0722, "sar_common_valid_ratio": 0.9999,
         "optical_branch_usable": False, "sar_branch_usable": True,
         "status": "degraded", "valid_ratio": 0.9999},
        {"segment_id": "R-王河", "candidates": 177,
         "candidates_by_subtype": {"A1_beach_sand": 120, "B_reenclosure": 20,
                                   "B_channel_narrowing": 18, "B_hardened": 15,
                                   "C1_algae": 4},
         "candidates_by_behavior": {"sand_A1": 120, "sand_A2": 0,
                                    "encroachment": 53, "water_anomaly": 4},
         "optical_available": True, "sar_available": False,
         "optical_common_valid_ratio": 0.9926,
         "baseline_acquisition_date": "2025-11-21",
         "target_acquisition_date": "2026-11-26",
         "status": "degraded"},
    ]}
    cands = []
    for sid, n, sub in [("R-五龙河", 1, "A1_beach_sand"),
                        ("R-大沽夹河", 104, "A1_beach_sand"),
                        ("R-王河", 120, "A1_beach_sand"),
                        ("R-王河", 20, "B_reenclosure"),
                        ("R-王河", 18, "B_channel_narrowing"),
                        ("R-王河", 15, "B_hardened"), ("R-王河", 4, "C1_algae")]:
        for i in range(n):
            cands.append({"properties": {"segment_id": sid, "source_subtype": sub}})
    preprocess = {"coverage": {"common_valid_area_m2": 285302400.0,
                               "common_valid_ratio": 0.9995}}
    sensor_cov = {"segments": {
        "R-五龙河": {"optical": {"available": True, "common_valid_ratio": 0.295},
                     "sar": {"available": True, "common_valid_ratio": 1.0}},
        "R-大沽夹河": {"optical": {"available": True, "common_valid_ratio": 1.0},
                      "sar": {"available": True, "common_valid_ratio": 0.9998}},
        "R-界河": {"optical": {"available": True, "common_valid_ratio": 0.0722},
                   "sar": {"available": True, "common_valid_ratio": 0.9999}},
        "R-王河": {"optical": {"available": True, "common_valid_ratio": 0.9926},
                   "sar": {"available": False}},
    }}
    return coverage, river_cov, cands, preprocess, sensor_cov


def test_coverage_sync_stale_map_fails():
    coverage, river_cov, cands, preprocess, sensor = _good_coverage_fixture()
    good = check_coverage_sync(coverage, river_cov, cands, preprocess, sensor)
    assert good["passed"] is True, good["errors"]
    stale = json.loads(json.dumps(river_cov))
    for row in stale["segments"]:
        if row["segment_id"] == "R-大沽夹河":
            row.update({"status": "degraded", "valid_ratio": 0.4464,
                        "candidates": 9,
                        "candidates_by_subtype": {"A1_beach_sand": 9}})
    stale_cands = [c for c in cands if not (
        c["properties"]["segment_id"] == "R-大沽夹河")]
    stale_cands += [{"properties": {"segment_id": "R-大沽夹河",
                                    "source_subtype": "A1_beach_sand"}}] * 9
    bad = check_coverage_sync(coverage, stale, stale_cands, preprocess, sensor)
    assert bad["passed"] is False
    assert any("dagu_not_synced" in e for e in bad["errors"])
    wrong_sensor = json.loads(json.dumps(river_cov))
    for row in wrong_sensor["segments"]:
        if row["segment_id"] == "R-王河":
            row["optical_available"] = False
    bad2 = check_coverage_sync(coverage, wrong_sensor, cands, preprocess, sensor)
    assert bad2["passed"] is False and any("wanghe_sensor" in e for e in bad2["errors"])


def test_gaps_spatial_and_false_closure_fails():
    geo = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": []},
         "properties": {"gap_id": "GAP-MB-USABLE-001"}},
        {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": []},
         "properties": {"gap_id": "GAP-MB-EXACT-001"}},
    ]}
    tasks = [
        {"gap_id": "GAP-MB-USABLE-001", "status": "resolved",
         "acquisition_state": "resolved", "spatial": True},
        {"gap_id": "GAP-MB-EXACT-001", "status": "unresolved",
         "acquisition_state": "waiting_external", "local_items_found": 29,
         "spatial": True},
        {"gap_id": "GAP-RIVER-WANGHE-STATIC-001", "status": "unresolved",
         "acquisition_state": "waiting_external", "spatial": True},
        {"gap_id": "GAP-HYDRO-PILOT-001", "status": "unresolved", "spatial": False},
        {"gap_id": "GAP-PERMIT-LEDGER-001", "status": "unresolved", "spatial": False},
    ]
    non = [{"gap_id": "GAP-HYDRO-PILOT-001"},
           {"gap_id": "GAP-PERMIT-LEDGER-001"}]
    good = check_gaps_spatial(geo, tasks, non)
    assert good["passed"] is True, good["errors"]
    bad_tasks = json.loads(json.dumps(tasks))
    bad_tasks[1].update({"status": "resolved", "acquisition_state": "resolved"})
    bad = check_gaps_spatial(geo, bad_tasks, non)
    assert bad["passed"] is False and any("false_closure" in e for e in bad["errors"])
    bad_geo = json.loads(json.dumps(geo))
    bad_geo["features"][0]["geometry"] = None
    bad2 = check_gaps_spatial(bad_geo, tasks, non)
    assert bad2["passed"] is False and any("without_geometry" in e for e in bad2["errors"])


def test_provenance_empty_refs_unknown_version_and_stability():
    rec = {
        "event_id": "E1", "domain": "river", "acquisition_ids": ["S1"],
        "detector_version": "river-three-targets-v1", "parameter_hash": "abc",
        "run_id": "r1", "gap_ids": ["GAP-PERMIT-LEDGER-001"],
        "valid_ratio_by_sensor": {"sentinel-2": 0.9, "sentinel-1": None},
    }
    fused = {"records": [rec]}
    assets = [{"scene_id": "S1"}]
    cands = [{"properties": {"event_id": "E1"}}]
    prov = {"events": [{"event_id": "E1"}]}
    good = check_provenance(fused, assets, cands, prov)
    assert good["passed"] is True, good["errors"]
    bad = json.loads(json.dumps(rec))
    bad["acquisition_ids"] = ["MISSING"]
    r = check_provenance({"records": [bad]}, assets, cands, prov)
    assert r["passed"] is False and r["missing_scene_refs_count"] == 1
    bad2 = json.loads(json.dumps(rec))
    bad2["detector_version"] = "unknown"
    assert check_provenance({"records": [bad2]}, assets, cands, prov)["passed"] is False
    bad3 = json.loads(json.dumps(rec))
    bad3["gap_ids"] = []
    assert check_provenance({"records": [bad3]}, assets, cands, prov)["passed"] is False
    bad4 = json.loads(json.dumps(rec))
    bad4["parameter_hash"] = "different"
    fused2 = {"records": [rec, bad4]}
    cands2 = [{"properties": {"event_id": "E1"}},
              {"properties": {"event_id": "E2"}}]
    prov2 = {"events": [{"event_id": "E1"}]}
    bad4["event_id"] = "E2"
    r4 = check_provenance(fused2, assets, cands2, {"events": [{"event_id": "E1"},
                                                              {"event_id": "E2"}]})
    assert r4["passed"] is False
    assert any("parameter_hash_unstable" in e for e in r4["errors"])


def test_policy_budget_persistent_unknown_network_and_redirect(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(json.dumps({
        "timestamp": now_iso(), "provider": "earth_search", "allowed": True,
        "transfer_bytes": 5368709000, "estimated_cost_cny": 0.0}) + "\n",
        encoding="utf-8")
    p = FreeOnlyPolicy(overrides={"network_conditions_known": True},
                       ledger_path=ledger, root=tmp_path)
    assert p.daily_bytes_used >= 5368709000
    d = p.check("earth_search", "search",
                "https://earth-search.aws.element84.com/v1/search",
                bytes_estimate=1000)
    assert not d.allowed and d.reason == "daily_download_limit"
    unknown = FreeOnlyPolicy(root=tmp_path)
    d2 = unknown.check("earth_search", "search",
                       "https://earth-search.aws.element84.com/v1/search")
    assert not d2.allowed and d2.reason == "network_conditions_unknown"
    p3 = FreeOnlyPolicy(overrides={"network_conditions_known": True},
                        ledger_path=tmp_path / "l3.jsonl", root=tmp_path)
    d3 = p3.check("earth_search", "search", "https://evil.example.com/x")
    assert not d3.allowed and d3.reason == "host_not_allowlisted"


def test_preprocess_same_day_tiles_union(tmp_path):
    import rasterio
    from affine import Affine
    from rs_free.util import write_jsonl
    root = tmp_path
    restored = root / "restored"
    chips = restored / "chips"
    chips.mkdir(parents=True)
    transform = Affine(20, 0, 0, 0, -20, 20)
    scenes = []
    # 基线与目标各两片互补有效掩膜；同日必须并集
    plans = [
        ("B1", "2024-06-24", 2024, np.array([[4, 4, 0, 0]] * 4, dtype="int16")),
        ("B2", "2024-06-24", 2024, np.array([[0, 0, 4, 4]] * 4, dtype="int16")),
        ("T1", "2026-05-05", 2026, np.array([[4, 4, 0, 0]] * 4, dtype="int16")),
        ("T2", "2026-05-05", 2026, np.array([[0, 0, 4, 4]] * 4, dtype="int16")),
    ]
    for sid, date, year, scl in plans:
        p = chips / f"{sid}.tif"
        data = np.full((7, 4, 4), 2000, dtype="int16")
        data[-1] = scl
        with rasterio.open(
            p, "w", driver="GTiff", height=4, width=4, count=7,
            dtype="int16", crs="EPSG:32651", transform=transform,
            nodata=-32768, compress="deflate") as dst:
            dst.write(data)
            for i, b in enumerate(["blue", "green", "red", "nir", "swir16",
                                   "swir22", "scl"], start=1):
                dst.set_band_description(i, b)
        scenes.append({"scene_id": sid, "date": date, "year": year,
                       "chip": str(p.resolve()), "sha256": sha256_file(p)})
    write_json(restored / "manifest_2024.json",
               {"aoi": "tmp", "bbox": [0, 0, 1, 1], "crs": "EPSG:32651",
                "resolution": 20, "band_order": ["blue", "green", "red", "nir",
                                                 "swir16", "swir22", "scl"],
                "scenes": [s for s in scenes if s["year"] == 2024]})
    write_json(restored / "manifest_2026.json",
               {"aoi": "tmp", "bbox": [0, 0, 1, 1], "crs": "EPSG:32651",
                "resolution": 20, "band_order": ["blue", "green", "red", "nir",
                                                 "swir16", "swir22", "scl"],
                "scenes": [s for s in scenes if s["year"] == 2026]})
    rep = preprocess_restored(root, restored, tmp_path / "out")
    cov = rep["coverage"]
    assert rep["same_date_mask_merge"] == "union_or"
    assert cov["valid_assets"] == 4
    assert cov["common_valid_ratio"] == 1.0
    assert cov["common_valid_area_m2"] == 4 * 4 * 400.0


def test_s7_status_never_mixes_valid_and_insufficient():
    base = {"bare_years": np.ones((10, 10), dtype="int16")}
    # 监测不足
    obs1 = [{"scene": {"date": "2025-06-04", "year": 2025}, "scene_ids": ["s1"],
             "valid": np.ones((10, 10), dtype=bool),
             "albedo": np.full((10, 10), 0.3, dtype="float32"),
             "ndvi": np.full((10, 10), 0.1, dtype="float32"),
             "bsi": np.full((10, 10), 0.4, dtype="float32"),
             "mndwi": np.full((10, 10), -0.2, dtype="float32")}]
    r = detect_remining(obs1, base, np.eye(3))
    assert r["status"] == "gap" and r["reason"] == "insufficient_monitor_dates"
    assert r["status"] != "valid_clear_or_insufficient_dates"
    # 有足够日期但无恢复阶段
    obs2 = obs1 + [{**obs1[0], "scene": {"date": "2026-05-05", "year": 2026}}]
    r2 = detect_remining(obs2, base, np.eye(3))
    assert r2["status"] in ("valid_clear", "candidate", "gap")
    assert r2["status"] != "valid_clear_or_insufficient_dates"


def test_empty_quality_valid_ratio_and_dynamic_field_gate():
    from rs_free.verify import field_verification_gate
    rec = {
        "event_id": "E1", "domain": "river", "acquisition_ids": ["S1"],
        "detector_version": "river-three-targets-v1", "parameter_hash": "abc",
        "run_id": "r1", "gap_ids": ["GAP-PERMIT-LEDGER-001"],
        "valid_ratio_by_sensor": {"sentinel-2": None, "sentinel-1": None},
    }
    r = check_provenance({"records": [rec]}, [{"scene_id": "S1"}],
                         [{"properties": {"event_id": "E1"}}],
                         {"events": [{"event_id": "E1"}]})
    assert r["passed"] is False
    assert any("valid_ratio_by_sensor_all_null" in e for e in r["errors"])
    # A22：无真值时阻断；未来真实回执齐全时可动态解除阻断
    blocked = field_verification_gate(0, False, False)
    assert blocked["status"] == "blocked"
    ready = field_verification_gate(30, True, True)
    assert ready["status"] == "available"


def test_open_meteo_flood_blocked_and_mpc_hosts_allowed(tmp_path):
    from rs_free.policy import FreeOnlyPolicy
    pol = FreeOnlyPolicy(overrides={"network_conditions_known": True},
                         ledger_path=tmp_path / "ledger.jsonl", root=ROOT)
    d_flood = pol.check("open_meteo_flood", "fetch",
                        "https://flood-api.open-meteo.com/v1/flood")
    assert d_flood.allowed is False
    for host in ("elevationeuwest.blob.core.windows.net",
                 "ai4edataeuwest.blob.core.windows.net",
                 "sentinel1euwestrtc.blob.core.windows.net",
                 "landsateuwest.blob.core.windows.net"):
        d = pol.check("mpc", "cog_read", f"https://{host}/item.tif")
        assert d.allowed is True, f"expected {host} allowed"


def test_agent_tools_12_contracts_and_zero_cost_guard():
    from app import agent_tools
    expected = {
        "inspect_data_inventory", "check_task_readiness",
        "find_missing_observations", "search_available_scenes",
        "fetch_authorized_data", "validate_new_assets",
        "run_behavior_detector", "check_counter_evidence",
        "create_data_request", "rerun_affected_tasks",
        "explain_detection_result", "explain_missed_detection",
    }
    assert expected <= set(agent_tools.TOOL_SPECS.keys())
    blocked = agent_tools.call_tool(
        "search_available_scenes",
        {"gap_id": "G1", "allowed_sources": ["paid_api"]},
        {"id": "u1", "username": "tester", "role": "admin"},
    )
    assert blocked["ok"] is True
    assert blocked["data"]["blocked"] is True
    assert blocked["data"]["paid_calls"] == 0


def test_review_planner_aoi_gaps_and_stage_separation():
    from app import review_planner
    items = review_planner.derive_aoi_gaps(
        "R-王河",
        {"status": "degraded", "skip_reason": "missing_s1"},
        [{"gap_id": "GAP-RIVER-WANGHE-STATIC-001", "scope_id": "R-王河",
          "event_id": None, "role": "static", "reason": "missing_s1",
          "status": "unresolved", "acquisition_state": "waiting_external"}],
    )
    assert len(items) == 2
    assert all(it["event_id"] is None for it in items)
    assert items[0]["stages"]["data_arrived"] is False


def test_river_bank_association_and_sampling_frame(tmp_path):
    from rs_free.river import associate_river_events
    from rs_free.evaluation import build_stratified_sampling_frame
    recs = [
        {"event_id": "R1", "domain": "river", "segment_id": "R-大沽夹河",
         "behavior_type": "beach_dry_mining", "latest_active_date": "2026-11-26",
         "acquisition_ids": ["S2A"],
         "geometry": {"type": "Polygon", "coordinates": [[
             [121.25, 37.45], [121.251, 37.45], [121.251, 37.451], [121.25, 37.451], [121.25, 37.45]]]}},
        {"event_id": "R2", "domain": "river", "segment_id": "R-大沽夹河",
         "behavior_type": "in_water_sar", "latest_active_date": "2026-12-02",
         "acquisition_ids": ["S1C"],
         "geometry": {"type": "Point", "coordinates": [121.2505, 37.4505]}},
    ]
    assoc = associate_river_events(ROOT, recs, tmp_path)
    assert assoc["same_type_same_bank_links"] == 0
    assert assoc["cross_type_supporting_links"] == 1
    sf = build_stratified_sampling_frame(ROOT, tmp_path)
    assert sf["strata_count"] == 8
    assert sf["total_sampled_tasks"] > 0
    frame_doc = json.loads((tmp_path / "sampling_frame.json").read_text("utf-8"))
    assert frame_doc["human_labels_completed"] == 0


def test_rs_free_api_readonly_endpoints():
    from fastapi.testclient import TestClient
    from app.main import app
    client = TestClient(app)
    r = client.get("/api/yantai/rs-free/latest")
    assert r.status_code == 200
    body = r.json()
    if body.get("available"):
        for layer in ("candidates", "coverage", "gaps"):
            lr = client.get(f"/api/yantai/rs-free/layer/{layer}")
            assert lr.status_code == 200
            assert lr.json().get("type") == "FeatureCollection"


def test_rebuilt_equivalence_pair_contracts(tmp_path):
    import rasterio
    from rasterio.transform import from_origin
    from rs_free.rebuilt_audit import verify_original_vs_rebuilt_pair
    from rs_free.util import sha256_file

    arr = np.zeros((7, 8, 8), dtype="int16")
    arr[:6] = 1200
    arr[6] = 4
    tr = from_origin(500000.0, 4120000.0, 20.0, 20.0)
    base_prof = {
        "driver": "GTiff", "height": 8, "width": 8, "count": 7,
        "dtype": "int16", "crs": "EPSG:32651", "transform": tr,
        "nodata": -32768, "compress": "deflate", "predictor": 2,
    }
    orig = tmp_path / "orig.tif"
    same = tmp_path / "same.tif"
    reenc = tmp_path / "reenc.tif"
    diff = tmp_path / "diff.tif"
    with rasterio.open(orig, "w", **base_prof) as dst:
        dst.write(arr)
    same.write_bytes(orig.read_bytes())
    reenc_prof = {**base_prof, "compress": "lzw"}
    reenc_prof.pop("predictor", None)
    with rasterio.open(reenc, "w", **reenc_prof) as dst:
        dst.write(arr)
    arr_diff = arr.copy()
    arr_diff[0, 3, 4] = 1205
    with rasterio.open(diff, "w", **base_prof) as dst:
        dst.write(arr_diff)

    exp_sha = sha256_file(orig)
    r_exact = verify_original_vs_rebuilt_pair(orig, same, expected_sha256=exp_sha)
    assert r_exact["status"] == "byte_exact" and r_exact["pixel_exact_equal"] is True
    r_reenc = verify_original_vs_rebuilt_pair(orig, reenc, expected_sha256=exp_sha)
    assert r_reenc["status"] == "pixel_exact_reencoded" and r_reenc["max_abs_diff"] == 0
    r_diff = verify_original_vs_rebuilt_pair(orig, diff, expected_sha256=exp_sha)
    assert r_diff["status"] == "pixel_mismatch" and r_diff["max_abs_diff"] == 5


def test_r01_default_deny_redaction_and_budget_persistence(tmp_path, monkeypatch):
    from rs_free.policy import _sanitize_url, load_auditable_policy_config

    monkeypatch.delenv("RS_FREE_NET_KNOWN", raising=False)
    monkeypatch.delenv("RS_FREE_POLICY_CONFIG", raising=False)
    # 1) 默认 network_conditions_known=False -> 0 出网直接阻断
    pol = FreeOnlyPolicy(ledger_path=tmp_path / "ledger.jsonl", root=tmp_path)
    assert pol.rules["network_conditions_known"] is False
    ev = pol.check("earth_search", "read_cog", "https://earth-search.aws.element84.com/v1/x", bytes_estimate=1024)
    assert ev.allowed is False and ev.reason == "network_conditions_unknown"

    # 2) agent_tools 同步门控在默认状态下阻断检索
    import app.agent_tools as at
    res = at.search_available_scenes(
        gap_id="GAP-TEST",
        allowed_sources=["earth_search"],
        time_window="2026-11-01/2026-12-01",
        public_bbox=[120.6, 36.8, 120.8, 37.0],
    )
    assert res.get("executed") is False
    assert res.get("status") in ("blocked", "failed") or res.get("error")

    # 3) SAS URL 脱敏与跨实例预算持久化
    san = _sanitize_url("https://mpc.example/item.tif?se=2026&sp=r&sig=SUPERSECRET123&sv=2024")
    assert "SUPERSECRET123" not in san and "sig=" not in san
    pol2 = FreeOnlyPolicy(
        overrides={"network_conditions_known": True, "daily_download_limit_bytes": 1000},
        ledger_path=tmp_path / "ledger2.jsonl",
        root=tmp_path,
    )
    resv = pol2.reserve_bytes("earth_search", "read_cog", "https://earth-search.aws.element84.com/v1/x", 600)
    assert resv.allowed is True
    pol2.record_transfer(
        "earth_search", "read_cog",
        "https://earth-search.aws.element84.com/v1/x.tif?sig=SECRET999",
        bytes_count=600, status="ok", reserved_estimate=600,
    )
    ledger_txt = (tmp_path / "ledger2.jsonl").read_text("utf-8")
    assert "SECRET999" not in ledger_txt
    # 新实例从 budget_state.json 恢复已消耗配额并拦截超限预占
    pol2_restarted = FreeOnlyPolicy(
        overrides={"network_conditions_known": True, "daily_download_limit_bytes": 1000},
        ledger_path=tmp_path / "ledger2.jsonl",
        root=tmp_path,
    )
    assert pol2_restarted.daily_bytes_used == 600
    over = pol2_restarted.reserve_bytes("earth_search", "read_cog", "https://earth-search.aws.element84.com/v1/y", 500)
    assert over.allowed is False and over.reason == "daily_download_limit"

    # 4) daily_download_limit_bytes 未知（None/0）直接暂停
    cfg_path = tmp_path / "pol_cfg.json"
    cfg_path.write_text(json.dumps({"network_conditions_known": True, "daily_download_limit_bytes": 0}), "utf-8")
    loaded = load_auditable_policy_config(cfg_path)
    pol_zero_q = FreeOnlyPolicy(overrides=loaded, ledger_path=tmp_path / "ledger3.jsonl", root=tmp_path)
    assert pol_zero_q.check("earth_search", "read_cog", "https://earth-search.aws.element84.com/v1/x", bytes_estimate=10).reason == "daily_quota_unknown_paused"


def test_r01_http_fault_simulation_and_range_corrupt_guards(tmp_path, monkeypatch):
    import threading
    import urllib.request
    from collections import namedtuple
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from rs_free.policy import PROVIDERS
    from rs_free.sources import SourceAdapter

    attempts = {"n429": 0}

    class FaultHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            if self.path == "/429":
                attempts["n429"] += 1
                if attempts["n429"] == 1:
                    self.send_response(429)
                    self.send_header("Retry-After", "0")
                    self.end_headers()
                    return
                body = json.dumps({"features": [{"id": "ok_after_429"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/range200":
                self.send_response(200)
                self.send_header("Content-Length", "16")
                self.end_headers()
                self.wfile.write(b"0" * 16)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), FaultHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        from rs_free.policy import PolicyDecision
        pol = FreeOnlyPolicy(
            overrides={"network_conditions_known": True, "daily_download_limit_bytes": 10_000_000, "minimum_free_disk_bytes": 1000},
            ledger_path=tmp_path / "fault_ledger.jsonl",
            root=tmp_path,
        )
        orig_auth = pol.authorize_url
        orig_open = pol.open_url

        def _auth_local(url, provider, operation, **kw):
            if url.startswith("http://127.0.0.1"):
                return PolicyDecision(True, provider, operation, "127.0.0.1", "local", "test_local", "", "anonymous", 0.0, 0)
            return orig_auth(url, provider, operation, **kw)

        def _http_local(url, provider, operation, **kw):
            if url.startswith("http://127.0.0.1"):
                req = urllib.request.Request(url, headers=kw.get("headers") or {}, method=kw.get("method"))
                return urllib.request.urlopen(req, timeout=5)
            return orig_open(url, provider, operation, **kw)

        monkeypatch.setattr(pol, "authorize_url", _auth_local)
        monkeypatch.setattr(pol, "open_url", _http_local)
        adapter = SourceAdapter(pol, tmp_path / "fault_ledger.jsonl", tmp_path, tmp_path / "tmp", "t-fault")
        adapter.sleep = lambda *_: None
        docs, _pages = adapter._get_json(f"http://127.0.0.1:{port}/429", "earth_search", "search")
        assert docs[0]["features"][0]["id"] == "ok_after_429"
        assert attempts["n429"] >= 2

        rng = adapter.range_probe(f"http://127.0.0.1:{port}/range200", "earth_search")
        assert rng.get("status") != 206 and rng.get("reason") == "range_ignored_200"
    finally:
        srv.shutdown()
        srv.server_close()

    # 磁盘不足保护
    Disk = namedtuple("Disk", ["total", "used", "free"])
    monkeypatch.setattr("shutil.disk_usage", lambda _: Disk(1000, 999, 1))
    pol_disk = FreeOnlyPolicy(
        overrides={"network_conditions_known": True, "daily_download_limit_bytes": 100_000, "minimum_free_disk_bytes": 10_000_000},
        ledger_path=tmp_path / "disk_ledger.jsonl",
        root=tmp_path,
    )
    assert pol_disk.reserve_bytes("earth_search", "read_cog", "https://earth-search.aws.element84.com/v1/x", 1024).reason == "disk_below_reserve"


def test_r02_agent_tools_fail_closed_and_asset_gates(tmp_path):
    from rs_free.orchestrator import AgentTools

    bad_det = AgentTools({
        "detector_callback": lambda **kw: {"ok": False, "status": "input_mismatch", "executed": False},
    }).run_behavior_detector(["fake_hash"], "v1", "mining_belt")
    assert bad_det["executed"] is False and bad_det["status"] == "input_mismatch"

    no_dep = AgentTools({
        "rerun_callback": lambda **kw: {"ok": True},
    }).rerun_affected_tasks(["missing_asset"], {"other_asset": ["T04"]}, "old_1")
    assert no_dep["executed"] is False and no_dep["status"] == "no_affected_tasks"

    fail_fetch = AgentTools({
        "fetch_callback": lambda **kw: (_ for _ in ()).throw(RuntimeError("network broken")),
    }).fetch_authorized_data("S2_X", 1000, str(tmp_path / "staging"))
    assert fail_fetch["executed"] is False and fail_fetch["status"] == "failed"

    corrupt_tif = tmp_path / "corrupt.tif"
    corrupt_tif.write_bytes(b"NOT_A_GEOTIFF_HEADER")
    val_corrupt = AgentTools({}).validate_new_assets({}, str(corrupt_tif), {})
    assert val_corrupt["usable"] is False

    ce = AgentTools({}).check_counter_evidence(
        {"change_metrics": {"delta_bsi": 0.25}, "optical_sar_conflict": "vv_drop_on_hardening"},
        {"water_level_measured": None, "permit_status": "unknown"},
    )
    assert ce["upgrade_allowed"] is False
    assert "hydrology_station_match" in ce["missing"] and "permit_boundary" in ce["missing"]
    assert ce["conflicts"] and isinstance(ce["supports"], dict) and isinstance(ce["excludes"], list)


def _build_synthetic_verify_env(base: Path, *, resolve_external: bool, corrupt_internal: bool = False):
    import csv
    import rasterio
    from rasterio.transform import from_origin
    root = base / "root"
    run_dir = base / "run"
    (root / "data/yantai_samples/blind60").mkdir(parents=True)
    (root / "data/river_whitelist").mkdir(parents=True)
    (root / "data/yantai_releases/yt-nrt-20261210-022000-openw").mkdir(parents=True)
    (run_dir / "evidence").mkdir(parents=True)

    with (root / "data/yantai_samples/field_verification_30_20261209.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["point_id", "field_label"])
        for i in range(30):
            w.writerow([f"P{i}", "yes" if resolve_external else ""])
    write_json(root / "data/yantai_samples/blind60/READINESS.json", {
        "n_tasks": 60,
        "human_labels_present": resolve_external,
        "m2_gate_passed": resolve_external,
    })
    if resolve_external:
        write_json(root / "data/river_whitelist/wl.geojson", {
            "type": "FeatureCollection",
            "features": [{"type": "Feature", "properties": {"id": "WL1"}, "geometry": None}],
        })
        write_json(root / "data/yantai_samples/a2_truth.json", {"samples": 10})

    chip = run_dir / "chip_exact.tif"
    arr = np.ones((2, 8, 8), dtype="int16") * 1000
    with rasterio.open(chip, "w", driver="GTiff", width=8, height=8, count=2,
                       dtype="int16", crs="EPSG:32651", transform=from_origin(250000, 4120000, 10, 10)) as dst:
        dst.write(arr)
    chip_sha = sha256_file(chip)

    records, candidates, snap_items, prov_events = [], [], [], []
    geom = {"type": "Polygon", "coordinates": [[[121.0, 37.0], [121.01, 37.0], [121.01, 37.01], [121.0, 37.0]]]}

    def _add_river_ev(eid: str, sid: str, tgt: str, sub: str, bt: str, bc: str, run_tag: str = "test-batch"):
        ev_dir = run_dir / "evidence" / eid
        ev_dir.mkdir(parents=True, exist_ok=True)
        (ev_dir / "baseline_preview.png").write_bytes(b"PNG")
        (ev_dir / "target_preview.png").write_bytes(b"PNG")
        rec = {
            "event_id": eid, "domain": "river", "segment_id": sid,
            "behavior_type": bt, "behavior_code": bc,
            "source_target": tgt, "source_subtype": sub,
            "detector_version": "river-three-targets-v1", "parameter_hash": "ph1",
            "run_id": run_tag, "gap_ids": ["GAP-TEST"],
            "acquisition_ids": ["S2_SCENE_1"],
            "valid_ratio_by_sensor": {"sentinel-2": 0.95},
            "first_visible_date": "2026-11-26", "latest_active_date": "2026-11-26",
            "observed_through": "2026-11-26", "source_request_date": "2026-12-04",
            "evidence_grade": "E1", "geometry": geom,
        }
        records.append(rec)
        candidates.append({"type": "Feature", "geometry": geom, "properties": {
            "event_id": eid, "domain": "river", "segment_id": sid,
            "behavior_type": bt, "source_subtype": sub, "run_id": "test-batch",
            "scene_ids": ["S2_SCENE_1"],
        }})
        snap_items.append({"id": eid, "observed_through": "2026-11-26"})
        prov_events.append({"event_id": eid, "run_id": "test-batch"})
        write_json(ev_dir / "event.json", rec)
        write_json(ev_dir / "mask.geojson", {"type": "FeatureCollection", "features": []})
        write_json(ev_dir / "evidence_manifest.json", {"event_id": eid, "preview_files": ["baseline_preview.png", "target_preview.png"]})
        write_json(ev_dir / "window_refs.json", {"periods": {
            "baseline": {"files": [str(chip)]},
            "target": {"files": [str(chip)]},
        }})

    for idx in range(104):
        _add_river_ev(f"EV-DG-{idx}", "R-大沽夹河", "sand", "A1_beach_sand", "beach_dry_mining", "S5-1",
                      run_tag="bad_other_run" if (corrupt_internal and idx == 0) else "test-batch")
    for idx in range(120):
        _add_river_ev(f"EV-WH-A-{idx}", "R-王河", "sand", "A1_beach_sand", "beach_dry_mining", "S5-1")
    for idx in range(53):
        _add_river_ev(f"EV-WH-B-{idx}", "R-王河", "encroach", "B_hardening", "river_encroachment", "S8")
    for idx in range(4):
        _add_river_ev(f"EV-WH-C-{idx}", "R-王河", "water_anomaly", "C1_algae", "water_quality_anomaly", "S9")

    snap_file = root / "data/yantai_samples/field_verification_30_20261209.csv"
    write_json(run_dir / "audit_t00.json", {
        "input_snapshot": {"data/yantai_samples/field_verification_30_20261209.csv": {
            "exists": True, "sha256": sha256_file(snap_file),
        }},
    })
    write_json(run_dir / "preprocess_report.json", {
        "same_date_mask_merge": "union_or",
        "coverage": {
            "valid_assets": 54, "invalid_assets": [],
            "common_valid_area_m2": 1000.0, "common_valid_ratio": 0.9,
            "independent_observation_dates": 10,
        },
    })
    write_json(run_dir / "restoration_summary.json", {
        "expected_assets": 54, "restored_total": 54,
        "state_counts": {"exact": 54 if resolve_external else 29, "rebuilt": 0 if resolve_external else 25},
    })
    write_json(run_dir / "rebuilt_equivalence_audit.json", {
        "pixel_exact_verified_count": 25 if resolve_external else 0,
    })
    (run_dir / "acquisition_ledger.jsonl").write_text(
        json.dumps({"allowed": True, "estimated_cost_cny": 0, "url": "https://example.com"}) + "\n", "utf-8")
    (run_dir / "assets.jsonl").write_text(
        json.dumps({"scene_id": "S2_SCENE_1", "sha256": chip_sha}) + "\n", "utf-8")

    write_json(run_dir / "events_fused.json", {
        "run_id": "test-batch", "domain_as_of": {"land": "2026-09-22", "river": "2026-12-08"},
        "records": records,
    })
    write_json(run_dir / "candidates.geojson", {"type": "FeatureCollection", "features": candidates})
    write_json(run_dir / "provenance_manifest.json", {"run_id": "test-batch", "events": prov_events})
    write_json(run_dir / "events_snapshot.json", {
        "as_of_by_domain": {"land": "2026-09-22", "river": "2026-12-08"},
        "items": snap_items,
    })
    write_json(run_dir / "river_temporal_meta.json", {"segments": {
        "R-大沽夹河": {"target_acquisition_date": "2026-11-26", "baseline_acquisition_date": "2025-11-28"},
        "R-王河": {"target_acquisition_date": "2026-11-26", "baseline_acquisition_date": "2025-11-21"},
    }})
    write_json(run_dir / "river_sensor_coverage.json", {
        "segments": {
            "R-五龙河": {"optical": {"available": True, "common_valid_ratio": 0.9}, "sar": {"available": True, "common_valid_ratio": 0.9}},
            "R-大沽夹河": {"optical": {"available": True, "common_valid_ratio": 0.92}, "sar": {"available": True, "common_valid_ratio": 0.9}},
            "R-界河": {"optical": {"available": True, "common_valid_ratio": 0.9}, "sar": {"available": True, "common_valid_ratio": 0.9}},
            "R-王河": {"optical": {"available": True, "common_valid_ratio": 0.8}, "sar": {"available": True, "common_valid_ratio": 0.8}},
        },
    })
    write_json(run_dir / "river_coverage.json", {
        "batch_source": "test-batch",
        "segments": [
            {"segment_id": "R-五龙河", "status": "ok", "valid_ratio": 0.9, "candidates": 0, "candidates_by_subtype": {},
             "optical_available": True, "sar_available": True, "optical_common_valid_ratio": 0.9, "sar_common_valid_ratio": 0.9,
             "optical_branch_usable": False, "sar_branch_usable": True},
            {"segment_id": "R-大沽夹河", "status": "valid", "valid_ratio": 0.9998, "candidates": 104,
             "candidates_by_subtype": {"A1_beach_sand": 104}, "optical_available": True, "sar_available": True,
             "optical_common_valid_ratio": 0.92, "sar_common_valid_ratio": 0.9},
            {"segment_id": "R-界河", "status": "ok", "valid_ratio": 0.9, "candidates": 0, "candidates_by_subtype": {},
             "optical_available": True, "sar_available": True, "optical_common_valid_ratio": 0.9, "sar_common_valid_ratio": 0.9,
             "optical_branch_usable": False},
            {"segment_id": "R-王河", "status": "ok" if resolve_external else "degraded", "valid_ratio": 0.8, "candidates": 177,
             "candidates_by_subtype": {"A1_beach_sand": 120, "B_hardening": 53, "C1_algae": 4},
             "candidates_by_behavior": {"sand_A1": 120, "encroachment": 53, "water_anomaly": 4},
             "target_acquisition_date": "2026-11-26", "baseline_acquisition_date": "2025-11-21",
             "optical_available": True, "sar_available": True,
             "optical_common_valid_ratio": 0.8, "sar_common_valid_ratio": 0.8,
             "sar_coverage": "available_timing_gap"},
        ],
    })
    write_json(run_dir / "coverage.geojson", {
        "type": "FeatureCollection", "batch_source": "test-batch",
        "features": [
            {"type": "Feature", "geometry": geom, "properties": {
                "scope_id": "mining_belt", "common_valid_area_m2": 1000.0,
                "common_valid_ratio": 0.9, "same_date_mask_merge": "union_or",
                "local_assets_present": 54,
            }},
        ] + [
            {"type": "Feature", "geometry": geom, "properties": {
                "scope_id": s, "status": "ok", "valid_ratio": 0.9,
                "candidates": 104 if s == "R-大沽夹河" else (177 if s == "R-王河" else 0),
            }} for s in ("R-五龙河", "R-大沽夹河", "R-界河", "R-王河")
        ],
    })
    write_json(run_dir / "river_hydrology_table.json", {
        "all_segments_measured": resolve_external,
        "missing_measured_segments": [] if resolve_external else ["R-五龙河"],
    })
    gaps = [
        {"gap_id": "GAP-MB-USABLE-001", "status": "resolved", "local_items_found": 54},
        {"gap_id": "GAP-MB-EXACT-001", "status": "resolved" if resolve_external else "waiting_external",
         "acquisition_state": "resolved" if resolve_external else "waiting_external",
         "local_items_found": 54 if resolve_external else 29},
        {"gap_id": "GAP-HYDRO-PILOT-001", "status": "resolved" if resolve_external else "waiting_external", "spatial": False},
        {"gap_id": "GAP-PERMIT-LEDGER-001", "status": "resolved" if resolve_external else "waiting_external", "spatial": False},
        {"gap_id": "GAP-RIVER-WANGHE-STATIC-001", "status": "resolved" if resolve_external else "waiting_external", "spatial": True,
         "geometry": {"type": "Point", "coordinates": [120.4, 37.3]}},
    ]
    write_json(run_dir / "gaps.json", {"gaps": gaps})
    (run_dir / "gap_tasks.jsonl").write_text("\n".join(json.dumps(g) for g in gaps) + "\n", "utf-8")
    (run_dir / "gap_tasks_nonspatial.jsonl").write_text(
        "\n".join(json.dumps(g) for g in gaps if g.get("spatial") is False) + "\n", "utf-8")
    write_json(run_dir / "gaps.geojson", {
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "geometry": {"type": "Point", "coordinates": [120.4, 37.3]},
                      "properties": {"gap_id": "GAP-RIVER-WANGHE-STATIC-001"}}],
    })
    write_json(run_dir / "comparison.json", {"counts": {"retained": 3}, "geometry_iou": [1, 2, 3]})
    write_json(run_dir / "river_dry_run_report.json", {"registry_unchanged": True})
    write_json(run_dir / "evaluation.json", {"a2_truth_present": resolve_external})
    write_json(run_dir / "tool_contracts_evidence.json", {
        "search_available_scenes": {"executed": True},
        "fetch_authorized_data": {"executed": True, "reused": True},
        "validate_new_assets": {"executed": True},
        "run_behavior_detector": {"executed": True},
        "rerun_affected_tasks": {"executed": True},
    })
    write_json(run_dir / "new_aoi_cycle_report.json", {
        "status": "resolved", "restart_reused_without_network": True, "state_transitions": ["waiting_external", "resolved"],
    })
    write_json(run_dir / "budget_persistence_check.json", {"passed": True, "detail": "ok"})
    write_json(run_dir / "regression_test_report.json", {"passed": not corrupt_internal, "returncode": 1 if corrupt_internal else 0})
    return root, run_dir


def test_r03_dynamic_verification_matrix_and_r00_mixed_batch(tmp_path):
    from rs_free.verify import run_verification

    r1, d1 = _build_synthetic_verify_env(tmp_path / "case1", resolve_external=True)
    v1 = run_verification(r1, d1)
    assert v1["required_failed"] == []
    assert v1["result"] == "pass" and v1["blocked_external"] == {}
    assert v1["axes"]["engineering_status"] == "passed"
    assert v1["axes"]["data_availability_status"] == "sufficient"
    assert v1["axes"]["historical_exact_replay_status"] == "exact_54_of_54"

    r2, d2 = _build_synthetic_verify_env(tmp_path / "case2", resolve_external=False)
    v2 = run_verification(r2, d2)
    assert v2["result"] == "pass_with_blocked_verification"
    assert "field_verification" in v2["blocked_external"]

    r3, d3 = _build_synthetic_verify_env(tmp_path / "case3", resolve_external=False, corrupt_internal=True)
    v3 = run_verification(r3, d3)
    assert v3["result"] == "fail" and v3["axes"]["engineering_status"] == "failed"


def test_r04_bbox_lonlat_validation_and_search_guards(tmp_path):
    from rs_free.multisource_free import bbox_from_lonlat_line, search_wulong_jiehe_s2
    from rs_free.sources import SourceAdapter

    good = bbox_from_lonlat_line([[120.70, 36.87], [120.78, 36.93]])
    assert good[0] > 119 and good[1] < 38
    with pytest.raises(ValueError):
        bbox_from_lonlat_line([[36.87, 120.70], [36.93, 120.78]])
    with pytest.raises(ValueError):
        bbox_from_lonlat_line([[100.0, 20.0], [100.1, 20.1]])

    # 离线模式 + 旧版缺失 coord_rule_version 缓存自动失效且不崩溃
    pol = FreeOnlyPolicy(ledger_path=tmp_path / "ledger.jsonl", root=tmp_path)
    adapter = SourceAdapter(pol, tmp_path / "ledger.jsonl", tmp_path, tmp_path / "tmp", "t-r04")
    stale_cache = tmp_path / "wulong_jiehe_optical_search.json"
    stale_cache.write_text(json.dumps({"coord_rule_version": "legacy_swapped", "segments": {"x": 1}}), "utf-8")
    out = search_wulong_jiehe_s2(ROOT, adapter, tmp_path, allow_network=False)
    assert out["coord_rule_version"] == "v2_lonlat_verified"
    assert out["segments"] == {} or all(
        w.get("status") == "blocked_offline"
        for v in out["segments"].values()
        for w in (v.get("windows") or {}).values()
    )


def test_r05_grade_no_coverage_only_promotion_and_site_tracks(tmp_path):
    from rs_free.evidence import build_evidence_records

    geom = {"type": "Polygon", "coordinates": [[[121.0, 37.0], [121.005, 37.0], [121.005, 37.005], [121.0, 37.0]]]}
    events = [
        # Coverage exists for S1 & S2, single monitoring date, negative dB without pit -> MUST NOT promote to E2!
        {"type": "Feature", "geometry": geom, "properties": {
            "event_id": "EV-COVERAGE-ONLY", "segment_id": "R-大沽夹河", "target": "sand", "subtype": "A1_beach_sand",
            "evidence": {"s2": 1, "s1": None}, "valid_ratio_by_sensor": {"sentinel-2": 0.9, "sentinel-1": 0.9},
            "change_metrics": {"delta_bsi": 0.2, "delta_vv_db": -3.04, "isolated_pit_adjacent": False},
            "scene_ids": ["S2A_1", "S1A_1"], "observed_at": "2026-11-26",
        }},
        # Same beach behavior with isolated pit adjacent + -2.8 dB -> genuine mutual support -> E2
        {"type": "Feature", "geometry": geom, "properties": {
            "event_id": "EV-PIT-SAR", "segment_id": "R-大沽夹河", "target": "sand", "subtype": "A1_beach_sand",
            "evidence": {"s2": 1}, "valid_ratio_by_sensor": {"sentinel-2": 0.9, "sentinel-1": 0.9},
            "change_metrics": {"delta_bsi": 0.2, "delta_vv_db": -2.8, "isolated_pit_adjacent": True},
            "scene_ids": ["S2A_1", "S1A_1"], "observed_at": "2026-11-26",
        }},
        # Same spot different behavior (encroachment) -> must not share site_track_id with beach_dry_mining
        {"type": "Feature", "geometry": geom, "properties": {
            "event_id": "EV-ENCROACH", "segment_id": "R-大沽夹河", "target": "encroach", "subtype": "B_hardening",
            "evidence": {"s2": 1}, "valid_ratio_by_sensor": {"sentinel-2": 0.9},
            "change_metrics": {"delta_ndbi": 0.2}, "scene_ids": ["S2A_1"], "observed_at": "2026-11-26",
        }},
    ]
    recs = build_evidence_records(ROOT, events, tmp_path, "river_replay_dryrun", run_id="r05-test")
    by_id = {r["event_id"]: r for r in recs}
    assert by_id["EV-COVERAGE-ONLY"]["evidence_grade"] == "E1"
    assert by_id["EV-PIT-SAR"]["evidence_grade"] == "E2"
    assert by_id["EV-COVERAGE-ONLY"]["site_track_id"] != by_id["EV-ENCROACH"]["site_track_id"]
    assert (tmp_path / "patch_sensor_observations.jsonl").is_file()
    assert (tmp_path / "grade_diff.jsonl").is_file()


def test_r06_r07_wanghe_degrade_and_longkou_6_states(tmp_path):
    from rs_free.multisource_free import classify_sea_quality_status
    from rs_free.river import run_wanghe_7raster_analysis

    assert classify_sea_quality_status(0, 0, 0, 0)["status"] == "gap"
    assert classify_sea_quality_status(100, 100, 0, 0)["status"] == "gap"
    assert classify_sea_quality_status(100, 0, 0, 0)["status"] == "gap"
    assert classify_sea_quality_status(100, 100, 10, 0)["status"] == "degraded"
    assert classify_sea_quality_status(100, 100, 80, 0)["status"] == "valid_clear"
    assert classify_sea_quality_status(100, 100, 80, 2)["status"] == "candidate"

    # Missing SAR target RTC in Wanghe gracefully degrades while building comparison + manifest
    import rasterio
    from rasterio.transform import from_origin
    wh_base = tmp_path / "river_wanghe/2026-12-04"
    wh_base.mkdir(parents=True)
    # Minimal matching UTM grid near R-王河 (Lon ~119.99-120.03 -> UTM 51N ~230000, 4120000)
    tr = from_origin(230000.0, 4126000.0, 10.0, 10.0)
    arr1 = np.zeros((1, 8, 8), dtype="float32")
    arr_rtc = np.full((1, 8, 8), -12.0, dtype="float32")
    for fn, band_arr in [
        ("baseline_s2_t00.tif", np.ones((8, 8, 8), dtype="float32")),
        ("target_s2_t00.tif", np.ones((8, 8, 8), dtype="float32")),
        ("elevation.tif", arr1), ("slope.tif", arr1), ("hand_derived.tif", arr1),
        ("occurrence.tif", arr1), ("seasonality.tif", arr1),
        ("baseline_s1_rtc.tif", arr_rtc),
    ]:
        with rasterio.open(wh_base / fn, "w", driver="GTiff", width=8, height=8,
                           count=band_arr.shape[0], dtype="float32", crs="EPSG:32651", transform=tr) as dst:
            dst.write(band_arr)
    out = run_wanghe_7raster_analysis(ROOT, tmp_path)
    assert (tmp_path / "wanghe_consumption_manifest.json").is_file()
    assert (tmp_path / "wanghe_3arm_comparison.json").is_file()
    assert out["manifest"]["all_7_consumed"] is False
    assert out["manifest"]["assets"]["target_s1_rtc"]["fetched"] is False


def test_r08_r10_r11_r12_manifest_rainfall_permit_cycle_and_sampling(tmp_path):
    from rs_free.agent_cycle import run_new_aoi_cycle
    from rs_free.evaluation import build_stratified_sampling_frame
    from rs_free.evidence import permit_status_for_geometry
    from rs_free.multisource_free import correlate_overpass_rainfall
    from rs_free.rebuilt_audit import audit_rebuilt_chips
    from rs_free.sources import SourceAdapter

    # R08 exact_request_manifest
    write_json(tmp_path / "events_fused.json", {"records": []})
    (tmp_path / "restoration_state.jsonl").write_text("", "utf-8")
    rep = audit_rebuilt_chips(ROOT, tmp_path, cross_check_mpc=False)
    assert rep["exact_request_manifest"] == "exact_request_manifest.jsonl"
    assert (tmp_path / "exact_request_manifest.jsonl").is_file()

    # R10 permit text-only rejected -> unknown
    p_text = permit_status_for_geometry({"type": "Point", "coordinates": [121.0, 37.0]}, [{"properties": {"name": "text_only"}, "geometry": None}])
    assert p_text["permit_outcome"] == "unknown"

    # R10 rainfall excludes dates after overpass
    hydro = correlate_overpass_rainfall(
        ROOT, {"R-王河": {"target_acquisition_date": "2026-12-04", "baseline_acquisition_date": "2025-11-28"}}, tmp_path,
    )
    assert (tmp_path / "river_hydrology_table.json").is_file()
    assert hydro["segments"]["R-王河"]["all_rainfall_on_or_before_target"] is True

    # R11 offline cycle stops at waiting_external with 0 network bytes, and restart reuses local manifest when ready
    pol = FreeOnlyPolicy(ledger_path=tmp_path / "cyc_ledger.jsonl", root=tmp_path)
    adp = SourceAdapter(pol, tmp_path / "cyc_ledger.jsonl", tmp_path, tmp_path / "cyc_tmp", "cyc-test")
    r_off = run_new_aoi_cycle(ROOT, tmp_path, adp, "cyc-test", scope_id="AOI-NEW", restart=False)
    assert r_off["acquisition_state"] == "waiting_external"
    rows1 = [json.loads(l) for l in (tmp_path / "cyc_ledger.jsonl").read_text("utf-8").splitlines() if l.strip()]
    assert rows1 and all(r.get("allowed") is False and int(r.get("transfer_bytes") or 0) == 0 for r in rows1)
    r_rst = run_new_aoi_cycle(ROOT, tmp_path, adp, "cyc-test", scope_id="AOI-NEW", restart=True)
    rows2 = [json.loads(l) for l in (tmp_path / "cyc_ledger.jsonl").read_text("utf-8").splitlines() if l.strip()]
    assert all(r.get("allowed") is False and int(r.get("transfer_bytes") or 0) == 0 for r in rows2)
    assert r_rst["acquisition_state"] == "waiting_external"

    # R12 stratified sampling over >200 records without [:200] truncation
    fake_records = [{
        "event_id": f"EV-{i}", "domain": "land",
        "behavior_type": "old_mine_expansion" if i % 2 == 0 else "beach_dry_mining",
        "evidence_grade": "E1", "rank_score": round(0.1 + (i % 9) * 0.1, 2),
        "geometry": {"type": "Polygon", "coordinates": [[[120.2 + i * 0.001, 37.1], [120.2005 + i * 0.001, 37.1], [120.2005 + i * 0.001, 37.1005], [120.2 + i * 0.001, 37.1]]]},
        "centroid_lonlat": [120.2 + i * 0.001, 37.1],
    } for i in range(250)]
    write_json(tmp_path / "events_fused.json", {"records": fake_records})
    sf = build_stratified_sampling_frame(ROOT, tmp_path)
    frame_doc = json.loads((tmp_path / "sampling_frame.json").read_text("utf-8"))
    assert frame_doc["total_records_considered"] == 250
    assert sf["alarm_population"] == 250
    assert (tmp_path / "blind_review_export_anonymized.jsonl").is_file()

