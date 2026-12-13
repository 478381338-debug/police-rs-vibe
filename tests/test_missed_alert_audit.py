"""方案 1 主动查漏：网格单元、掩膜、分组抽样与盲审回执。"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import rasterio
from fastapi.testclient import TestClient
from rasterio.transform import from_origin

from app import case_api, case_store, db, missed_alert_audit as audit, yantai_release


def _grid(width: int = 300, height: int = 300) -> audit.Grid:
    return audit.Grid(left=200_000.0, top=4_000_000.0, width=width, height=height)


def _arrays(grid: audit.Grid) -> dict:
    shape = (grid.height, grid.width)
    return {
        "valid": np.ones(shape, dtype=bool),
        "signal": np.zeros(shape, dtype=bool),
        "persistence": np.zeros(shape, dtype=np.uint8),
        "phase_bits": np.zeros(shape, dtype=np.uint8),
        "delta_bsi": np.zeros(shape, dtype=np.float32),
        "delta_ndvi": np.zeros(shape, dtype=np.float32),
        "rgb_before": np.zeros((*shape, 3), dtype=np.uint8),
        "rgb_after": np.zeros((*shape, 3), dtype=np.uint8),
        "alarm_ids": [],
        "alarm_geoms": [],
    }


def _write_chip(directory: Path, *, signal: bool = True) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    transform = from_origin(200_000.0, 4_000_300.0, 10.0, 10.0)
    before = np.zeros((6, 30, 30), dtype=np.float32)
    before[0] = 0.20  # B4 red
    before[1] = 0.20  # B3 green
    before[2] = 0.20  # B2 blue
    before[3] = 0.30  # B11 SWIR1
    before[4] = 0.40  # B8 NIR
    before[5] = 0.30  # B12 SWIR2
    after = before.copy()
    if signal:
        after[0, 0:10, 0:20] = 0.35
        after[3, 0:10, 0:20] = 0.50
        after[4, 0:10, 0:20] = 0.30
    for name, data in (("T0_2024_baseline.tif", before), ("T3_2026_latest.tif", after)):
        with rasterio.open(
            directory / name, "w", driver="GTiff", height=30, width=30, count=6,
            dtype="float32", crs="EPSG:32651", transform=transform,
        ) as dataset:
            dataset.write(data)
    (directory / "evidence.json").write_text(json.dumps({
        "event_id": directory.name,
        "phases": [
            {"phase": "T0_2024_baseline", "status": "ok", "date": "2024-09-07"},
            {"phase": "T3_2026_latest", "status": "ok", "date": "2026-10-14"},
        ],
    }), encoding="utf-8")


def _user(name: str, role: str = "reviewer") -> dict:
    return {"id": name, "username": name, "display_name": name, "role": role}


@pytest.fixture()
def synthetic_env(tmp_path, monkeypatch):
    base = tmp_path / "verified"
    _write_chip(base / "MINING-BELT-ANN-01")
    monkeypatch.setattr(audit, "AUDIT_DIR", tmp_path / "audits")
    monkeypatch.setattr(audit, "VERIFIED_BASE", base)
    monkeypatch.setattr(audit, "P07_DIR", tmp_path / "missing_p07")
    monkeypatch.setattr(audit, "SUPPRESSED_CANDIDATES", (tmp_path / "missing.geojson",))
    monkeypatch.setattr(audit, "_release_events", lambda release_id: ({}, []))
    return tmp_path


def test_units_merge_only_across_shared_edge():
    grid = _grid()
    arrays = _arrays(grid)
    arrays["signal"][0:10, 0:20] = True
    units = audit._build_units(grid, arrays, [])
    signal_units = [item for item in units if item["signal_pixels"] > 0]
    assert len(signal_units) == 1
    assert signal_units[0]["cell_count"] == 2

    arrays = _arrays(grid)
    arrays["signal"][0:10, 0:10] = True
    arrays["signal"][10:20, 10:20] = True
    units = audit._build_units(grid, arrays, [])
    signal_units = [item for item in units if item["signal_pixels"] > 0]
    assert len(signal_units) == 2
    assert all(item["cell_count"] == 1 for item in signal_units)


def test_valid_ratio_threshold_keeps_70_percent():
    grid = _grid()
    arrays = _arrays(grid)
    arrays["valid"][:] = False
    arrays["valid"][0:7, 0:10] = True      # 70/100，保留
    arrays["valid"][0:7, 10:20] = True     # 同样 70，保留
    arrays["valid"][0:6, 20:30] = True     # 60/100，剔除
    units = audit._build_units(grid, arrays, [])
    cell_ids = {cell for item in units for cell in item["cell_ids"]}
    assert "C00000_00000" in cell_ids
    assert "C00001_00000" in cell_ids
    assert "C00002_00000" not in cell_ids


def test_build_audit_idempotent_and_groups(synthetic_env):
    body = audit.AuditCreateIn(aoi="mining_belt", units_per_group=2, seed=7,
                               budget_minutes=60)
    first, created = audit._build_audit(body, _user("admin", "admin"))
    assert created is True
    assert first["mask_digest"]
    assert set(first["groups"]) == {"A", "B", "B+", "C"}
    assert all(len(ids) <= 2 for ids in first["groups"].values())
    assert first["frame"]["unit_count"] >= 1
    second, created_again = audit._build_audit(body, _user("admin", "admin"))
    assert created_again is False
    assert second["audit_id"] == first["audit_id"]


def test_review_validation_and_blind_design(synthetic_env):
    body = audit.AuditCreateIn(aoi="mining_belt", units_per_group=1, seed=3,
                               budget_minutes=60)
    record, _ = audit._build_audit(body, _user("admin", "admin"))
    unit_id = record["selected_unit_ids"][0]
    unit = next(item for item in record["units"] if item["unit_id"] == unit_id)

    with pytest.raises(audit.AuditError, match="occurrence_id"):
        audit._append_review(record, audit.ReviewIn(
            unit_id=unit_id, outcome="confirmed", elapsed_seconds=30,
            evidence_refs=[unit["feature_refs"][0]]), _user("r1"))
    with pytest.raises(audit.AuditError, match="证据引用"):
        audit._append_review(record, audit.ReviewIn(
            unit_id=unit_id, outcome="confirmed", occurrence_id="OCC-X",
            cause_code="threshold_shortfall", elapsed_seconds=30,
            evidence_refs=["alarm:FAKE-REF"]), _user("r1"))

    review = audit._append_review(record, audit.ReviewIn(
        unit_id=unit_id, outcome="confirmed", occurrence_id="OCC-1",
        cause_code="threshold_shortfall", elapsed_seconds=30,
        evidence_refs=[unit["feature_refs"][0]]), _user("r1"))
    assert review["version"] == 1

    reviews = audit._read_json(
        audit.AUDIT_DIR / record["audit_id"] / "reviews.json")["items"]
    blind = audit._public_audit(record, design=False, reviews=reviews)
    assert blind["blind"] is True
    assert "groups" not in blind
    blind_unit = blind["units"][0]
    assert "groups" not in blind_unit
    assert "hypothesis" not in blind_unit
    design = audit._public_audit(record, design=True, reviews=reviews)
    assert "groups" in design
    assert "metrics" in design


def test_two_reviewer_conflict_then_adjudication(synthetic_env):
    body = audit.AuditCreateIn(aoi="mining_belt", units_per_group=1, seed=5,
                               budget_minutes=60)
    record, _ = audit._build_audit(body, _user("admin", "admin"))
    unit_id = record["selected_unit_ids"][0]
    unit = next(item for item in record["units"] if item["unit_id"] == unit_id)
    refs = [unit["feature_refs"][0]]

    audit._append_review(record, audit.ReviewIn(
        unit_id=unit_id, outcome="confirmed", occurrence_id="OCC-2",
        cause_code="threshold_shortfall", elapsed_seconds=20,
        evidence_refs=refs), _user("r1"))
    audit._append_review(record, audit.ReviewIn(
        unit_id=unit_id, outcome="rejected", elapsed_seconds=20,
        evidence_refs=refs), _user("r2"))
    reviews = audit._read_json(
        audit.AUDIT_DIR / record["audit_id"] / "reviews.json")["items"]
    latest = list(audit._latest_reviews(reviews)[unit_id].values())
    assert audit._consensus(latest)["state"] == "needs_adjudication"

    audit._append_review(record, audit.ReviewIn(
        unit_id=unit_id, outcome="confirmed", occurrence_id="OCC-2",
        cause_code="threshold_shortfall", elapsed_seconds=20,
        evidence_refs=refs), _user("r3"))
    reviews = audit._read_json(
        audit.AUDIT_DIR / record["audit_id"] / "reviews.json")["items"]
    latest = list(audit._latest_reviews(reviews)[unit_id].values())
    assert audit._consensus(latest)["state"] == "agreed"
    assert audit._consensus(latest)["outcome"] == "confirmed"


def test_metrics_dedupe_and_data_uncovered_not_algorithm_miss(synthetic_env):
    body = audit.AuditCreateIn(aoi="mining_belt", units_per_group=2, seed=11,
                               budget_minutes=60)
    record, _ = audit._build_audit(body, _user("admin", "admin"))
    ids = list(record["groups"]["B"])[:2]
    if len(ids) < 2:
        pytest.skip("synthetic frame 只有一个单元")
    for index, unit_id in enumerate(ids):
        unit = next(item for item in record["units"] if item["unit_id"] == unit_id)
        outcome = dict(
            unit_id=unit_id, outcome="confirmed",
            occurrence_id="OCC-SAME" if index == 0 else "OCC-GAP",
            cause_code="threshold_shortfall" if index == 0 else "data_uncovered",
            elapsed_seconds=60, evidence_refs=[unit["feature_refs"][0]])
        # A4：正式指标只用双人一致项；单人只计进度。
        audit._append_review(record, audit.ReviewIn(**outcome), _user("r1"))
        audit._append_review(record, audit.ReviewIn(**outcome), _user("r2"))
    reviews = audit._read_json(
        audit.AUDIT_DIR / record["audit_id"] / "reviews.json")["items"]
    metrics = audit._metrics(record, reviews)
    group = next(group for group, selected in record["groups"].items()
                 if set(ids) <= set(selected))
    assert metrics[group]["unique_occurrences"] == 2
    assert metrics[group]["algorithm_misses"] == 1
    feedback = {item["cause_code"]: item for item in metrics["rule_feedback"]["items"]}
    assert feedback["data_uncovered"]["not_algorithm_miss"] is True
    assert feedback["threshold_shortfall"]["proposed_change"]["kind"] == "threshold_relaxation_candidate"


def test_fabricated_hypothesis_refs_are_dropped():
    units = [{"unit_id": "MU-000000000001", "feature_refs": ["alarm:REAL"]}]
    hypotheses = {"MU-000000000001": {
        "evidence_refs": ["alarm:REAL", "alarm:FAKE"],
        "counter_refs": ["phase:single_period", "phase:FAKE"],
        "abstain_reason": None,
    }}
    audit._validate_hypothesis_refs(hypotheses, units, {"alarm:REAL", "phase:single_period"})
    assert hypotheses["MU-000000000001"]["evidence_refs"] == ["alarm:REAL"]
    assert hypotheses["MU-000000000001"]["counter_refs"] == ["phase:single_period"]
    assert hypotheses["MU-000000000001"]["abstain_reason"] is None

    empty = {"MU-000000000001": {
        "evidence_refs": ["alarm:FAKE"], "counter_refs": [], "abstain_reason": None,
    }}
    audit._validate_hypothesis_refs(empty, units, {"alarm:REAL"})
    assert empty["MU-000000000001"]["evidence_refs"] == []
    assert empty["MU-000000000001"]["abstain_reason"]


def test_api_auth_create_and_review(synthetic_env, monkeypatch):
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setattr(db, "DB_PATH", synthetic_env / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", synthetic_env)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", synthetic_env / "evidence")
    with TestClient(__import__("app.main", fromlist=["app"]).app) as client:
        assert client.get("/api/yantai/missed-alert-audits").status_code == 401
        assert client.post("/api/auth/demo-login",
                           json={"username": "admin"}).status_code == 200
        created = client.post("/api/yantai/missed-alert-audits", json={
            "aoi": "mining_belt", "units_per_group": 1, "seed": 9,
            "budget_minutes": 60,
        })
        assert created.status_code == 200, created.text
        payload = created.json()
        assert payload["created"] is True
        audit_id = payload["audit"]["audit_id"]
        detail = client.get(f"/api/yantai/missed-alert-audits/{audit_id}")
        assert detail.status_code == 200
        unit = detail.json()["audit"]["units"][0]
        invalid = client.post(
            f"/api/yantai/missed-alert-audits/{audit_id}/reviews",
            json={"unit_id": unit["unit_id"], "outcome": "confirmed",
                  "elapsed_seconds": 10, "evidence_refs": []})
        assert invalid.status_code == 409
        valid = client.post(
            f"/api/yantai/missed-alert-audits/{audit_id}/reviews",
            json={"unit_id": unit["unit_id"], "outcome": "confirmed",
                  "occurrence_id": "OCC-API", "cause_code": "threshold_shortfall",
                  "elapsed_seconds": 10,
                  "evidence_refs": [unit["feature_refs"][0]]})
        assert valid.status_code == 200, valid.text
        assert valid.json()["review"]["occurrence_id"] == "OCC-API"

# ---------------------------------------------------------------- A2/A5 云端
def _fake_units(count: int) -> list[dict]:
    units = []
    for index in range(count):
        unit_id = f"MU-{index:012d}"
        units.append({
            "unit_id": unit_id, "valid_ratio": 0.9, "valid_area_ha": 1.0,
            "persistence_max": 2, "mean_delta_bsi": 0.1,
            "mean_delta_ndvi": -0.1, "suppression_ids": [],
            "nearest_alarm_id": None, "nearest_alarm_m": None,
            "feature_refs": [f"image:{unit_id}:before"],
            "missing_features": [],
        })
    return units


class _RuntimeResult:
    def __init__(self, answer: str, run_id: str = "run-test"):
        self.answer = answer
        self.run_id = run_id
        self.latency_ms = 5


def test_runtime_batches_61_units_and_rejects_cross_unit_refs(monkeypatch):
    from app import agent_runtime

    units = _fake_units(61)
    calls: list[dict] = []

    def fake_call(message, user):
        import json as _json

        payload = _json.loads(message[message.find('{'):])
        calls.append(payload)
        items = []
        for item in payload["units"]:
            unit_id = item["unit_id"]
            items.append({"unit_id": unit_id,
                          "hypothesis_code": "H3_persistent_offrule",
                          "evidence_refs": [f"image:{unit_id}:before",
                                            "image:OTHER:before"],
                          "counter_refs": [], "check_question": "q"})
        return _RuntimeResult(_json.dumps(items))

    monkeypatch.setenv("POLICE_AUDIT_AGENTARTS", "1")
    monkeypatch.setattr(agent_runtime, "remote_configured", lambda: True)
    monkeypatch.setattr(agent_runtime, "call_runtime", fake_call)
    hypotheses, meta = audit._runtime_hypotheses(
        units, [], _user("r1"), "MAA-test", fingerprint="fp")
    assert len(calls) == 2 and meta["status"] == "ok"
    assert len(hypotheses) == 61
    assert meta["unit_coverage"] == 1.0
    assert all(item["evidence_refs"] == [f"image:{item_unit}:before"]
               for item_unit, item in hypotheses.items())
    assert meta["rejected"]["invalid_refs"] == 61


def test_runtime_partial_failure_marks_mixed(monkeypatch):
    from app import agent_runtime

    units = _fake_units(61)
    state = {"calls": 0}

    def fake_call(message, user):
        import json as _json

        state["calls"] += 1
        if state["calls"] == 2:
            raise RuntimeError("timeout")
        payload = _json.loads(message[message.find('{'):])
        items = [{"unit_id": item["unit_id"],
                  "hypothesis_code": "H3_persistent_offrule",
                  "evidence_refs": [f"image:{item['unit_id']}:before"],
                  "check_question": "q"} for item in payload["units"]]
        return _RuntimeResult(_json.dumps(items))

    monkeypatch.setenv("POLICE_AUDIT_AGENTARTS", "1")
    monkeypatch.setattr(agent_runtime, "remote_configured", lambda: True)
    monkeypatch.setattr(agent_runtime, "call_runtime", fake_call)
    hypotheses, meta = audit._runtime_hypotheses(
        units, [], _user("r1"), "MAA-test", fingerprint="fp")
    assert meta["engine"] == "mixed_local_fallback"
    assert meta["status"] == "mixed"
    assert len(hypotheses) == 60  # 第二批失败，只保留第一批
    assert meta["batches"][1]["status"] == "failed"


def test_runtime_invalid_json_falls_back_to_local(monkeypatch):
    from app import agent_runtime

    monkeypatch.setenv("POLICE_AUDIT_AGENTARTS", "1")
    monkeypatch.setattr(agent_runtime, "remote_configured", lambda: True)
    monkeypatch.setattr(agent_runtime, "call_runtime",
                        lambda *a, **k: _RuntimeResult("not json at all"))
    hypotheses, meta = audit._runtime_hypotheses(
        _fake_units(3), [], _user("r1"), "MAA-test", fingerprint="fp")
    assert hypotheses is None
    assert meta["engine"] == "local_rules_v1"
    assert "未返回可核验单元" in meta["reason"]


def test_duplicate_fingerprint_does_not_call_cloud_twice(synthetic_env, monkeypatch):
    from app import agent_runtime

    calls = {"n": 0}

    def fake_call(message, user):
        import json as _json

        calls["n"] += 1
        payload = _json.loads(message[message.find('{'):])
        items = [{"unit_id": item["unit_id"],
                  "hypothesis_code": "A1_insufficient_evidence",
                  "evidence_refs": [], "check_question": "q",
                  "abstain_reason": "test"} for item in payload["units"]]
        return _RuntimeResult(_json.dumps(items))

    monkeypatch.setenv("POLICE_AUDIT_AGENTARTS", "1")
    monkeypatch.setattr(agent_runtime, "remote_configured", lambda: True)
    monkeypatch.setattr(agent_runtime, "call_runtime", fake_call)
    body = audit.AuditCreateIn(aoi="mining_belt", units_per_group=1, seed=3,
                               budget_minutes=60, use_agentarts=True)
    first, created = audit._build_audit(body, _user("admin", "admin"))
    second, created_again = audit._build_audit(body, _user("admin", "admin"))
    assert created is True and created_again is False
    assert first["audit_id"] == second["audit_id"]
    assert calls["n"] == 1


def test_adjudication_elapsed_seconds_sum_all_reviewers(synthetic_env):
    body = audit.AuditCreateIn(aoi="mining_belt", units_per_group=1, seed=5,
                               budget_minutes=60)
    record, _ = audit._build_audit(body, _user("admin", "admin"))
    unit_id = record["selected_unit_ids"][0]
    unit = next(item for item in record["units"] if item["unit_id"] == unit_id)
    refs = [unit["feature_refs"][0]]
    audit._append_review(record, audit.ReviewIn(
        unit_id=unit_id, outcome="confirmed", occurrence_id="OCC-1",
        cause_code="threshold_shortfall", elapsed_seconds=60,
        evidence_refs=refs), _user("r1"))
    audit._append_review(record, audit.ReviewIn(
        unit_id=unit_id, outcome="rejected", elapsed_seconds=60,
        evidence_refs=refs), _user("r2"))
    audit._append_review(record, audit.ReviewIn(
        unit_id=unit_id, outcome="confirmed", occurrence_id="OCC-1",
        cause_code="threshold_shortfall", elapsed_seconds=30,
        evidence_refs=refs), _user("r3"))
    reviews = audit._read_json(
        audit.AUDIT_DIR / record["audit_id"] / "reviews.json")["items"]
    metrics = audit._metrics(record, reviews)
    group = next(group for group, ids in record["groups"].items()
                 if unit_id in ids)
    assert metrics[group]["reviewed"] == 1
    assert metrics[group]["elapsed_minutes"] == 2.5


# ---------------------------------------------- A1/A2/A3 抽样框与路由（2026-12-13）
def test_group_selection_uses_single_eligible_set(synthetic_env):
    body = audit.AuditCreateIn(aoi="mining_belt", units_per_group=1, seed=11,
                               budget_minutes=60)
    record, _ = audit._build_audit(body, _user("admin", "admin"))
    selection = record["group_selection"]
    assert selection["id_diff_zero"] is True
    eligible = set(record["eligible_unit_ids"])
    assert set(record["units"][0]["unit_id"] for record in [record]) <= eligible
    for ids in record["groups"].values():
        assert set(ids) <= eligible


def test_unit_routes_and_batch_summary_persisted(synthetic_env):
    body = audit.AuditCreateIn(aoi="mining_belt", units_per_group=1, seed=13,
                               budget_minutes=60)
    record, _ = audit._build_audit(body, _user("admin", "admin"))
    summary = record["batch_summary"]
    assert summary["status_sum"] == summary["units_total"]
    assert summary["status_counts"]["not_requested"] == summary["units_total"]
    routes = audit._read_json(
        audit.AUDIT_DIR / record["audit_id"] / "unit_routes.json")
    assert len(routes["items"]) == summary["units_total"]
    assert (audit.AUDIT_DIR / record["audit_id"] /
            "batch_summary.json").is_file()


def test_small_candidates_link_to_unit_without_excluding_alarm(
        synthetic_env, monkeypatch):
    from pyproj import Transformer
    from shapely.geometry import mapping, box
    from shapely.ops import transform as shp_transform

    release_dir = synthetic_env / "release"
    release_dir.mkdir()
    inverse = Transformer.from_crs("EPSG:32651", "EPSG:4326", always_xy=True)
    geom = shp_transform(inverse.transform,
                         box(200_020, 4_000_220, 200_060, 4_000_260))
    (release_dir / "small_candidates.geojson").write_text(json.dumps({
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "geometry": mapping(geom),
                      "properties": {"candidate_id": "SC-TEST-1",
                                     "area_px_ha": 0.64}}],
    }), encoding="utf-8")
    monkeypatch.setattr(audit.yantai_release, "release_dir",
                        lambda run_id=None: release_dir)
    monkeypatch.setattr(audit, "_release_events",
                        lambda release_id: ({"manifest": {}}, []))
    body = audit.AuditCreateIn(aoi="mining_belt", units_per_group=1, seed=17,
                               budget_minutes=60)
    record, _ = audit._build_audit(body, _user("admin", "admin"))
    frame = record["frame"]["small_candidates"]
    assert frame["loaded"] == 1
    assert frame["linked_to_units"] == 1
    assert frame["note"].startswith("未发布小斑只做关联")
    assert record["groups"]["A"]  # 告警排除仍是正式事件集，不由候选替换
