"""rs_free T11 回归测试：覆盖手册 A01–A24 与零费用策略。"""
from __future__ import annotations

import hashlib
import json
import urllib.error
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]

from rs_free.audit import run_audit  # noqa: E402
from rs_free.evidence import (build_evidence_records,  # noqa: E402
                              permit_status_for_geometry)
from rs_free.evaluation import summarize_samples  # noqa: E402
from rs_free.inventory import build_assets, build_inventory, build_readiness  # noqa: E402
from rs_free.mining import (build_replay_cache, detect_interior_activity,  # noqa: E402
                            detect_new_open_pit)
from rs_free.orchestrator import (AgentTools, Gap, advance,  # noqa: E402
                                  discover_gaps, rerun_affected_tasks)
from rs_free.policy import FreeOnlyPolicy  # noqa: E402
from rs_free.preprocess import (check_evidence_chain, dedupe_observations,  # noqa: E402
                                validate_chip)
from rs_free.river import detect_sar_target_branch, river_coverage_table  # noqa: E402
from rs_free.sources import SourceAdapter  # noqa: E402
from rs_free.util import sha256_file, write_json, write_jsonl  # noqa: E402


@pytest.fixture(scope="module")
def audit(tmp_path_factory):
    out = tmp_path_factory.mktemp("rsfree_audit")
    return run_audit(ROOT, out)


@pytest.fixture(scope="module")
def assets_doc():
    return build_assets(ROOT, None, None)


def _gap_run(tmp_path, audit, assets_doc, rows=None):
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    write_json(run_dir / "audit_t00.json", audit)
    write_jsonl(run_dir / "assets.jsonl", assets_doc["assets"])
    if rows:
        write_jsonl(run_dir / "restoration_state.jsonl", rows)
    return run_dir


def _obs(date="2025-06-04", year=2025, valid=None, albedo=None, ndvi=None,
         bsi=None, mndwi=None, shape=(12, 12), scene_ids=("s1",)):
    ones = np.ones(shape, dtype=bool) if valid is None else valid
    nan = lambda v: np.full(shape, v, dtype="float32")
    return {
        "scene": {"date": date, "year": year},
        "scene_ids": list(scene_ids),
        "valid": ones,
        "albedo": nan(0.30 if albedo is None else albedo),
        "ndvi": nan(0.15 if ndvi is None else ndvi),
        "bsi": nan(0.32 if bsi is None else bsi),
        "mndwi": nan(-0.10 if mndwi is None else mndwi),
    }


# ---------------------------------------------------------------- A01
def test_a01_missing_54_gives_one_aggregate_gap_with_children(tmp_path, audit, assets_doc):
    assert audit["mining_belt"]["state_counts"].get("missing") == 54
    run_dir = _gap_run(tmp_path, audit, assets_doc)
    doc = discover_gaps(ROOT, run_dir)
    mb = next(g for g in doc["gaps"] if g["gap_id"] == "GAP-MB-USABLE-001")
    assert mb["expected_items"] == 54
    assert mb["local_items_found"] == 0
    assert len(mb["children"]) == 54
    assert mb["blocking_scope"] == "usable_analysis"
    assert mb["max_incremental_cost_cny"] == 0
    exact = next(g for g in doc["gaps"] if g["gap_id"] == "GAP-MB-EXACT-001")
    assert exact["blocking_scope"] == "exact_replay_only"


# ---------------------------------------------------------------- A02
def test_a02_same_name_other_aoi_not_substitute_and_hash_match(tmp_path):
    root = tmp_path
    scan = root / "scan"
    scan.mkdir()
    f = scan / "S2Z_50SQG_20250101_0_L2A.tif"
    f.write_bytes(b"other-aoi-crop")
    policy = FreeOnlyPolicy(ledger_path=tmp_path / "ledger.jsonl", root=root)
    ad = SourceAdapter(policy, tmp_path / "ledger.jsonl", root,
                       tmp_path / "tmp", "t")
    wanted = {"S2Z_50SQG_20250101_0_L2A": hashlib.sha256(b"original-crop").hexdigest()}
    res = ad.search_local_by_hash(wanted, [scan])
    assert res["matched_count"] == 0
    f.write_bytes(b"original-crop")
    res2 = ad.search_local_by_hash(wanted, [scan])
    assert res2["matched_count"] == 1


# ---------------------------------------------------------------- A03
def test_a03_corrupt_html_and_missing_isolated(tmp_path):
    html = tmp_path / "fake.tif"
    html.write_bytes(b"<!DOCTYPE html><html>error</html>" + b"0" * 2000)
    r = validate_chip(html)
    assert not r["ok"] and "html_disguised_as_tiff" in r["errors"]
    small = tmp_path / "small.tif"
    small.write_bytes(b"II*\x00")
    assert "file_too_small" in validate_chip(small)["errors"]
    assert "file_missing" in validate_chip(tmp_path / "missing.tif")["errors"]


# ---------------------------------------------------------------- A04
def test_a04_event_id_mismatch_blocks_release():
    r = check_evidence_chain(
        ROOT / "data/yantai_releases/yt-nrt-20261210-022000-openw")
    assert r["ok"] is False
    assert any("event_id_set_mismatch" in e for e in r["errors"])
    assert r["checksums"]["ok"] == r["checksums"]["total"] == 9


# ---------------------------------------------------------------- A05
def test_a05_slc_metadata_only_blocked_and_last_snapshot_intact(audit, assets_doc, tmp_path):
    readiness = build_readiness(ROOT, audit, assets_doc)
    s2 = readiness["mining_belt"]["branches"]["S2"]
    assert s2["status"] == "blocked"
    assert "形变=null" in s2["allowed_output"]
    latest = json.loads((ROOT / "data/yantai_releases/LATEST.json").read_text("utf-8"))
    assert latest["slots"]["special_mining_belt"]["active_run_id"] == \
        "yt-nrt-20261210-022000-openw"


# ---------------------------------------------------------------- A06
def test_a06_same_sar_scene_and_same_pass_tiles_not_double_count():
    scenes = [
        {"scene_id": "S2A_50SQG_20250604_0_L2A", "date": "2025-06-04",
         "relative_orbit": "132", "acquisition_id": "S2|2025-06-04|132"},
        {"scene_id": "S2A_51STB_20250604_0_L2A", "date": "2025-06-04",
         "relative_orbit": "132", "acquisition_id": "S2|2025-06-04|132"},
        {"scene_id": "S1C_WINDOW_A", "sensor": "s1",
         "window_target_date": "2026-11-24", "acquisition_id": "S1|2026-12-02|3"},
        {"scene_id": "S1C_WINDOW_A", "sensor": "s1",
         "window_target_date": "2026-12-04", "acquisition_id": "S1|2026-12-02|3"},
    ]
    d = dedupe_observations(scenes)
    assert d["assets"] == 4
    assert d["acquisitions"] == 2
    assert d["duplicate_assets_within_acquisition"] == 2  # 同日两 tile + 同 SAR 两窗口
    assert d["scene_reused_across_windows"]["S1C_WINDOW_A"] == [
        "2026-11-24", "2026-12-04"]


# ---------------------------------------------------------------- A07
def test_a07_optical_all_cloud_no_optical_change_sar_branch_still_available(tmp_path):
    shape = (10, 10)
    cloud_valid = np.zeros(shape, dtype=bool)
    obs = [_obs(valid=cloud_valid, shape=shape)]
    base = _obs(shape=shape)
    base.pop("scene")
    res = detect_new_open_pit(obs, base, np.eye(3), tmp_path)
    assert res["status"] == "gap" and res["reason"] == "optical_all_cloud"
    assert res["events"] == []
    # 独立 SAR 支路在真实本地栅格上仍可运行（无光学差分）
    sar = detect_sar_target_branch(ROOT, tmp_path / "sar")
    assert sar["targets_total"] >= 0
    assert set(sar["segments"]) == {"R-大沽夹河", "R-五龙河", "R-界河"}
    assert all(v["status"] in ("valid_clear", "candidate", "gap")
               for v in sar["segments"].values())


# ---------------------------------------------------------------- A08
def test_a08_wanghe_gap_without_candidates(tmp_path, audit, assets_doc):
    run_dir = _gap_run(tmp_path, audit, assets_doc)
    doc = discover_gaps(ROOT, run_dir)
    g = next(x for x in doc["gaps"] if x["gap_id"] == "GAP-RIVER-WANGHE-S2-001")
    assert g["scope_id"] == "R-王河"
    assert g["reason"] == "missing_pre_post_s2"
    assert g["status"] == "pending" and g["acquisition_state"] == "detected"
    assert g["next_action"] == "search_earth_search_free"


# ---------------------------------------------------------------- A09
def test_a09_river_coverage_keeps_modes_separate():
    cov = river_coverage_table(ROOT)
    by = {s["segment_id"]: s for s in cov["segments"]}
    dagu = by["R-大沽夹河"]
    assert dagu["status"] == "degraded"
    assert dagu["valid_ratio"] == pytest.approx(0.4464, abs=1e-4)
    assert dagu["optical_coverage"] != dagu["sar_coverage"]
    wulong = by["R-五龙河"]
    assert wulong["source_mode"] == "sar_only"
    assert wulong["optical_coverage"] == "not_used_in_mode"
    assert wulong["sar_coverage"] == "available"
    jie = by["R-界河"]
    assert jie["source_mode"] == "sar_only"
    assert wulong["geometry_available"] and jie["geometry_available"]


# ---------------------------------------------------------------- A10
def test_a10_single_signal_not_upgraded_and_counter_evidence_present(tmp_path):
    fc = {"type": "FeatureCollection", "features": [{
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [120.75, 36.95]},
        "properties": {"target_id": "SAR-1", "segment_id": "R-五龙河",
                       "target_type": "sar_bright_water_target",
                       "behavior_type": "sar_bright_water_target",
                       "observed_at": "2026-12-04", "change_metrics": {"contrast_db_max": 8.0},
                       "independent_dates": 1, "scene_ids": ["s1"]}}]}
    recs = build_evidence_records(ROOT, fc["features"], tmp_path, "river_sar_branch")
    r = recs[0]
    assert r["evidence_grade"] in ("E1", "E2")
    assert r["evidence_grade"] != "E3" and r["evidence_grade"] != "E4"
    assert any(("bridge" in str(x) or "需排除" in str(x))
               for x in r["counter_evidence"])
    resp = AgentTools({}).check_counter_evidence({"change_metrics": {}}, {})
    assert resp["upgrade_allowed"] is False


# ---------------------------------------------------------------- A11
def test_a11_grade_separates_single_short_vs_multi_date(tmp_path):
    geom = {"type": "Polygon", "coordinates": [[
        [120.30, 37.13], [120.301, 37.13], [120.301, 37.131],
        [120.30, 37.131], [120.30, 37.13]]]}
    feat = lambda **kw: {"type": "Feature", "geometry": geom, "properties": {
        "event_id": kw.get("id", "E1"), "behavior_type": "new_open_pit",
        "change_metrics": {"delta_bsi": 0.2}, "scene_ids": ["s1"],
        "dates": ["2025-06-04"], **kw}}
    single = build_evidence_records(
        ROOT, [feat(id="S-1", independent_dates=1)], tmp_path / "a11a",
        "test")[0]
    multi = build_evidence_records(
        ROOT, [feat(id="S-2", independent_dates=2,
                    dates=["2025-06-04", "2026-05-05"])], tmp_path / "a11b",
        "test")[0]
    assert single["evidence_grade"] == "E1"
    assert multi["evidence_grade"] == "E2"
    assert all(x["evidence_grade"] != "E4" for x in (single, multi))


# ---------------------------------------------------------------- A12
def test_a12_small_patch_blocked_by_publish_threshold_kept_in_pool():
    fu_doc = json.loads((ROOT / "data/yantai_releases/yt-nrt-20261210-022000-openw/"
                         "funnel_stats.json").read_text("utf-8"))
    ex = fu_doc.get("excluded") or []
    small = [e for e in ex if e.get("blocked_stage") == "publish_area"]
    assert small and any(float(e.get("area_px_ha", 99)) < 2.0 for e in small)
    assert any(e.get("blocked_reason") == "below_publish_area" for e in small)
    assert all("blocked_stage" in e and "area_px_ha" in e for e in small)


# ---------------------------------------------------------------- A13
def test_a13_missing_dem_or_depth_volume_null():
    obs = []
    base = _obs()
    base.pop("scene")
    res = detect_interior_activity(obs, base, np.zeros((12, 12), dtype=bool),
                                   np.eye(3))
    assert res["volume_m3"] is None and res["depth_m"] is None
    assert res["status"] == "gap"
    # 有监测但缺高程仍是 null（不补 0）
    res2 = detect_interior_activity([_obs()], base,
                                    np.ones((12, 12), dtype=bool), np.eye(3))
    assert res2["volume_m3"] is None and res2["depth_m"] is None


# ---------------------------------------------------------------- A14
def test_a14_permit_empty_partial_expired_keeps_physical_record():
    from shapely.geometry import box, mapping
    geom = mapping(box(0, 0, 10, 10))
    empty = permit_status_for_geometry(geom, [])
    assert empty["status"] == "资料不足"
    assert empty["physical_activity_retained"] is True
    half = permit_status_for_geometry(geom, [{
        "type": "Feature", "geometry": mapping(box(0, 0, 5, 10)),
        "properties": {"valid_from": "2024-01-01", "valid_to": "2027-01-01"}}])
    assert half["status"] == "部分覆盖" and half["coverage_fraction"] == pytest.approx(0.5)
    assert half["physical_activity_retained"] is True
    expired = permit_status_for_geometry(geom, [{
        "type": "Feature", "geometry": mapping(box(0, 0, 10, 10)),
        "properties": {"valid_from": "2010-01-01", "valid_to": "2020-01-01"}}],
        ("2025-01-01", "2026-01-01"))
    assert expired["status"] == "时段不确定"
    assert expired["physical_activity_retained"] is True


# ---------------------------------------------------------------- A15
def test_a15_paid_trial_requester_unknown_blocked_before_network(tmp_path, monkeypatch):
    policy = FreeOnlyPolicy(ledger_path=tmp_path / "ledger.jsonl", root=tmp_path)
    import urllib.request
    called = []

    def _boom(*a, **k):
        called.append(1)
        raise AssertionError("network must not be touched")
    monkeypatch.setattr(urllib.request, "build_opener", _boom)
    cases = [
        ("paid_api", "https://paid.example.com/x", {}),
        ("requester_pays", "https://s3.amazonaws.com/x", {"flags": ["requester_pays"]}),
        ("unknown", "https://unknown.example.com/x", {"cost_known": False}),
        ("earth_search", "https://earth-search.aws.element84.com/v1/search",
         {"flags": ["trial"]}),
        ("earth_search", "https://earth-search.aws.element84.com/v1/search",
         {"flags": ["metered"]}),
        ("earth_search", "https://evil.example.com/x", {}),
    ]
    for provider, url, kw in cases:
        with pytest.raises(PermissionError):
            policy.open_url(url, provider, "download", **kw)
    assert called == []
    ledger = [json.loads(l) for l in (tmp_path / "ledger.jsonl")
              .read_text("utf-8").splitlines() if l.strip()]
    assert ledger and all(r["allowed"] is False for r in ledger)


# ---------------------------------------------------------------- A16
class _FakeResp:
    def __init__(self, status=206, data=b"", headers=None):
        self.status = status
        self._data = [data]
        self.headers = headers or {}

    def read(self, n=-1):
        return self._data.pop(0) if self._data else b""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_a16_resume_backoff_and_disk_block(tmp_path, monkeypatch):
    policy = FreeOnlyPolicy(overrides={"network_conditions_known": True},
                            ledger_path=tmp_path / "ledger.jsonl", root=tmp_path)
    ad = SourceAdapter(policy, tmp_path / "ledger.jsonl", tmp_path,
                       tmp_path / "tmp", "t")
    sleeps = []
    ad.sleep = lambda s: sleeps.append(s)
    dest = tmp_path / "f.bin"
    part = tmp_path / "f.bin.part"
    part.write_bytes(b"abc")
    seen_headers = {}

    def fake_open(url, provider, operation, **kw):
        seen_headers.update(kw.get("headers") or {})
        return _FakeResp(206, b"def", {"ETag": "e1"})

    monkeypatch.setattr(ad, "_open", fake_open)
    sha = hashlib.sha256(b"abcdef").hexdigest()
    res = ad.download_file("https://earth-search.aws.element84.com/v1/x", dest,
                           "earth_search", expected_sha256=sha, max_attempts=3)
    assert res["ok"] is True and dest.read_bytes() == b"abcdef"
    assert seen_headers.get("Range") == "bytes=3-"

    # 超时后重试，不形成重试风暴（<=3 次）
    calls = {"n": 0}
    dest2 = tmp_path / "g.bin"

    def timeout_then_ok(url, provider, operation, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("timeout")
        return _FakeResp(200, b"xyz", {"ETag": "e2"})

    monkeypatch.setattr(ad, "_open", timeout_then_ok)
    res2 = ad.download_file("https://earth-search.aws.element84.com/v1/y", dest2,
                            "earth_search", max_attempts=3)
    assert res2["ok"] is True and res2["attempts"] == 2
    assert sleeps and len(sleeps) <= 3

    # 磁盘不足在发送前阻断
    strict = FreeOnlyPolicy(overrides={"minimum_free_disk_bytes": 10 ** 18,
                                       "network_conditions_known": True},
                            ledger_path=tmp_path / "ledger2.jsonl", root=tmp_path)
    d = strict.check("earth_search", "search",
                     "https://earth-search.aws.element84.com/v1/search")
    assert not d.allowed and d.reason == "disk_below_reserve"


# ---------------------------------------------------------------- A17
def test_a17_qc_failure_keeps_gap_unresolved_and_no_illegal_transition(tmp_path):
    gap = Gap("G-1", "s", None, "b", "r", "missing_raster", None,
              1, 0, ["T04"], "scope", "P0").to_dict()
    advance(gap, "searching", "found candidate")
    advance(gap, "downloading", "downloaded")
    advance(gap, "validating", "start qc")
    advance(gap, "searching", "qc failed: corrupt raster")
    assert gap["acquisition_state"] == "searching"
    assert gap["status"] == "pending"
    assert gap["attempts"][-1]["note"].startswith("qc failed")
    with pytest.raises(ValueError):
        advance(gap, "resolved", "skip")


# ---------------------------------------------------------------- A18
def test_a18_new_hydrology_only_reruns_related_river():
    r = rerun_affected_tasks(["hydro_station_A"],
                             {"hydro_station_A": ["R-五龙河-hydrology"],
                              "other_asset": ["T05"]}, "run-old")
    assert r["affected_tasks"] == ["R-五龙河-hydrology"]
    assert "只重算" in r["scope"]


# ---------------------------------------------------------------- A19
def test_a19_valid_clear_does_not_claim_uncovered_unknown(tmp_path):
    obs = [_obs(valid=np.ones((10, 10), dtype=bool), bsi=0.32, ndvi=0.15,
               shape=(10, 10))]
    base = _obs(bsi=0.32, ndvi=0.15, shape=(10, 10))
    base.pop("scene")
    res = detect_new_open_pit(obs, base, np.eye(3), tmp_path)
    assert res["status"] == "valid_clear"
    assert res["events"] == []
    assert res["funnel"]["raw_candidate_pixels"] == 0


# ---------------------------------------------------------------- A20
def test_a20_local_rules_work_without_remote_services(tmp_path, assets_doc):
    policy = FreeOnlyPolicy(root=tmp_path)
    assert policy.rules["remote_llm"] is False
    assert policy.rules["remote_compute_jobs"] is False
    assert policy.rules["cloud_write_or_egress"] is False
    ap = tmp_path / "assets.jsonl"
    write_jsonl(ap, assets_doc["assets"][:5])
    tools = AgentTools({})
    inv = tools.inspect_data_inventory("mining_belt",
                                       {"start": "2022-01-01", "end": "2026-09-22"},
                                       str(ap))
    assert inv["tool"] == "inspect_data_inventory" and inv["files"] >= 1


# ---------------------------------------------------------------- A21
def test_a21_restart_reuses_verified_asset_without_redownload(tmp_path):
    root = tmp_path
    restored = root / "restored"
    chip = restored / "chips/2026/X.tif"
    chip.parent.mkdir(parents=True, exist_ok=True)
    chip.write_bytes(b"already-verified")
    digest = sha256_file(chip)
    policy = FreeOnlyPolicy(ledger_path=tmp_path / "ledger.jsonl", root=root)
    ad = SourceAdapter(policy, tmp_path / "ledger.jsonl", root,
                       tmp_path / "tmp", "t")
    res = ad.restore_mining_scene(
        {"scene_id": "X", "date": "2026-09-22", "year": 2026,
         "sha256": digest}, [120.15, 37.08, 120.36, 37.21],
        restored, root / "manifest", allow_download=False)
    assert res["status"] == "exact" and res["reused"] is True
    assert (tmp_path / "ledger.jsonl").is_file() is False


# ---------------------------------------------------------------- A22
def test_a22_no_blind_labels_cannot_claim_accuracy():
    s = summarize_samples(ROOT)
    assert s["metrics_claimed"] is False
    assert s["counts"]["field_labels_nonempty"] == 0
    assert s["counts"]["blind60_human_labels_present"] is False
    assert s["counts"]["blind60_m2_gate_passed"] is False
    assert s["independent_verified_samples"] == 0


# ---------------------------------------------------------------- A23
def test_a23_wait_then_later_new_image_closes_gap_keeps_both_receipts(tmp_path):
    gap = Gap("G-2", "mining_belt", None, "b", "r", "missing_raster", None,
              1, 0, ["T04"], "scope", "P0").to_dict()
    advance(gap, "searching", "no free source today")
    advance(gap, "waiting_external", "retry when new Earth Search result appears")
    assert gap["status"] == "unresolved"
    advance(gap, "searching", "new scene found next cycle")
    advance(gap, "downloading", "downloaded")
    advance(gap, "validating", "validated")
    advance(gap, "reanalyzing", "recomputed")
    advance(gap, "resolved", "coverage improved and receipt written")
    assert gap["acquisition_state"] == "resolved"
    notes = [a["note"] for a in gap["attempts"]]
    assert any("no free source today" in n for n in notes)
    assert any("receipt written" in n for n in notes)


# ---------------------------------------------------------------- A24
def test_a24_future_scene_blocked_and_reused_composite_not_double_counted(tmp_path):
    restored = tmp_path / "restored"
    (restored / "chips/2025").mkdir(parents=True)
    (restored / "chips/2026").mkdir(parents=True)
    (restored / "chips/2025/A.tif").write_bytes(b"a")
    (restored / "chips/2026/B.tif").write_bytes(b"b")
    write_json(restored / "manifest_all.json", {
        "scenes": [
            {"scene_id": "A", "date": "2025-05-01", "year": 2025,
             "chip": str((restored / "chips/2025/A.tif").resolve())},
            {"scene_id": "B", "date": "2026-05-01", "year": 2026,
             "chip": str((restored / "chips/2026/B.tif").resolve())},
        ]})
    cache = build_replay_cache(tmp_path, restored, tmp_path / "replay",
                               as_of="2025-12-31")
    assert cache["scenes"] == 1
    doc = json.loads(Path(cache["manifest"]).read_text("utf-8"))
    assert [s["scene_id"] for s in doc["scenes"]] == ["A"]
    # 合成窗口共享旧观测只算一次独立观测/日期
    d = dedupe_observations([
        {"scene_id": "A", "date": "2025-05-01", "acquisition_id": "S2|2025-05-01|132",
         "window_target_date": "2026-11-24"},
        {"scene_id": "A", "date": "2025-05-01", "acquisition_id": "S2|2025-05-01|132",
         "window_target_date": "2026-12-04"}])
    assert d["acquisitions"] == 1 and d["independent_dates"] == 1
