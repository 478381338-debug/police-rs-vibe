"""班次补查计划：同景复用、预算/期限、确认幂等与回执重排。"""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import agent_tools, case_store, db, main, review_planner


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    monkeypatch.setattr(agent_tools, "_EVENT_INDEX_CACHE", (0, {}))
    with TestClient(main.app) as c:
        yield c


def login(client, role="reviewer"):
    assert client.post("/api/auth/demo-login", json={"username": role}).is_success


def make_event(event_id: str, **overrides) -> dict:
    event = {
        "id": event_id,
        "run_id": "run-review-test",
        "aoi": "laizhou",
        "domain": "mining",
        "priority": "P1",
        "observation_status": "gap",
        "activity_status": "变化线索（待核）",
        "compliance_status": "暂不评估（资料未取得）",
        "change_state": "归属未知",
        "observed_at": "2026-12-03",
        "window": "2025-01-01 至 2026-12-03",
        "baseline_at": "2026-01-01",
        "area_ha": 1.5,
        "center_lonlat": [120.10, 37.20],
        "bbox": [120.09, 37.19, 120.11, 37.21],
        "evidence_tier": "C",
        "permit_count": 0,
        "quality": {"resolution_m": 10, "valid_ratio": 0.5,
                    "baseline_insufficient": True},
        "images": {"status": "gap", "scene_ids": [], "scene_date": None},
        "corroboration": {"missing": ["F14", "F15", "F07"]},
        "next_checks": [],
    }
    event.update(overrides)
    return event


def build(events, budget=None, deadline=None):
    return review_planner.build_plan(
        events, run_id="run-review-test", release_id="rel-1",
        budget=budget or {"image_scenes": 1, "analyst_minutes": 30,
                          "field_hours": 0},
        deadline=deadline,
        slot_snapshot={"L1_optical_change": {
            "version": "20261207-003835-earth-search-8657",
            "data_date": "2026-12-03"}},
    )


def test_snapshot_digest_and_gap_types():
    events = [make_event("GEE-L-laizhou-aaa"),
              make_event("GEE-L-laizhou-bbb")]
    first = build(events)
    second = build(list(reversed(events)))
    assert first["snapshot_digest"] == second["snapshot_digest"]
    types = {gap["question_type"] for gap in first["gaps"]}
    assert {"observation_gap", "permit_status", "baseline_confusion",
            "activity_nature"} <= types


def test_same_scene_bundle_shares_one_image_quota():
    events = [make_event("GEE-L-laizhou-aaa"),
              make_event("GEE-L-laizhou-bbb")]
    plan = build(events)
    tasking = [action for action in plan["selected"]
               if action["type"] == "highres_tasking"]
    assert tasking, plan["selected"]
    merged = [action for action in tasking if len(action["event_ids"]) == 2]
    assert merged, tasking
    assert merged[0]["resource_quote"]["image_scenes"] == 1
    assert plan["ledger"]["reserved"]["image_scenes"] == 1
    assert plan["ledger"]["reserved"]["analyst_minutes"] <= 30


def test_zero_image_budget_and_deadline_block_tasking():
    events = [make_event("GEE-L-laizhou-aaa"),
              make_event("GEE-L-laizhou-bbb")]
    zero = build(events, budget={"image_scenes": 0, "analyst_minutes": 40,
                                 "field_hours": 0})
    assert not [a for a in zero["selected"] if a["type"] == "highres_tasking"]
    assert any("budget_zero:image_scenes" in item["reason"]
               for item in zero["unscheduled"])

    tomorrow = (review_planner._today() + review_planner.timedelta(days=1)).isoformat()
    tight = build(events, deadline=tomorrow)
    assert not [a for a in tight["selected"] if a["type"] == "highres_tasking"]
    assert any("deadline" in item["reason"] for item in tight["unscheduled"])


def test_partial_receipt_keeps_second_candidate_pending():
    events = [make_event("GEE-L-laizhou-aaa"),
              make_event("GEE-L-laizhou-bbb")]
    plan = build(events)
    action = next(item for item in plan["selected"]
                  if item["type"] == "highres_tasking"
                  and len(item["event_ids"]) == 2)
    gaps = {gap["gap_id"]: gap for gap in plan["gaps"]}
    first = next(gap_id for gap_id in action["gap_links"]
                 if gaps[gap_id]["event_id"] == "GEE-L-laizhou-aaa")
    second = next(gap_id for gap_id in action["gap_links"]
                  if gaps[gap_id]["event_id"] == "GEE-L-laizhou-bbb")
    new_plan = review_planner.apply_receipt(
        plan, events, [], {
            "action_id": action["action_id"],
            "evidence_version": "partial-v1",
            "source_class": "controlled_fixture",
            "captured_at": "2026-12-10",
            "provider_date": "2026-12-11",
            "outcomes_by_gap": {first: "resolved", second: "unresolved"},
            "actual_resources": {
            "image_scenes": action["resource_quote"].get("image_scenes", 0),
            "analyst_minutes": min(8, action["resource_quote"].get(
                "analyst_minutes", 8)),
        },
        }, budget=plan["budget"], deadline=plan["deadline"])
    status = {gap["gap_id"]: gap["status"] for gap in new_plan["gaps"]}
    assert status[first] == "resolved"
    assert status[second] == "unresolved"
    assert new_plan["version"] == 2
    assert new_plan["status"] in ("draft", "closed")
    assert new_plan["budget"]["image_scenes"] == 0
    assert not [item for item in new_plan["selected"]
                if item["type"] == "highres_tasking"]


def test_api_plan_confirm_receipt_and_replay(client):
    assert client.post("/api/yantai/review-plans",
                       json={"event_ids": ["YT-E-2026-001"]}).status_code == 401
    login(client)
    events = client.get("/api/yantai/events").json()["items"]
    ids = [item["id"] for item in events]
    created = client.post("/api/yantai/review-plans", json={
        "event_ids": ids, "image_scenes": 1, "analyst_minutes": 30,
    })
    assert created.status_code == 201, created.text
    plan = created.json()
    plan_id = plan["plan_id"]
    assert plan["snapshot_digest"] and plan["selected"]
    assert client.get(f"/api/yantai/review-plans/{plan_id}").status_code == 200

    first = client.post(f"/api/yantai/review-plans/{plan_id}/confirm", json={
        "version": 1, "idempotency_key": "test-idem-0001"})
    assert first.status_code == 200 and first.json()["created"] is True
    repeated = client.post(f"/api/yantai/review-plans/{plan_id}/confirm", json={
        "version": 1, "idempotency_key": "test-idem-0001"})
    assert repeated.status_code == 200 and repeated.json()["created"] is False

    selected = first.json()["plan"]["selected"]
    # 回执实耗必须与所选动作的资源类型一致：优先取占用影像名额的动作。
    action = next((a for a in selected
                   if a["resource_quote"].get("image_scenes", 0) >= 1), selected[0])
    base = {
        "action_id": action["action_id"],
        "evidence_version": "img-test-v1",
        "source_class": action["source_class"],
        "captured_at": "2026-12-10",
        "provider_date": "2026-12-11",
        "outcomes_by_gap": {action["gap_links"][0]: "resolved"},
        "actual_resources": {
            "image_scenes": action["resource_quote"].get("image_scenes", 0),
            "analyst_minutes": min(8, action["resource_quote"].get(
                "analyst_minutes", 8)),
        },
    }
    imaging = action["resource_quote"].get("image_scenes", 0) >= 1
    # 影像动作必须带 captured_at；非影像动作以非法来源类别验证同一校验层。
    invalid = dict(base)
    if imaging:
        invalid.pop("captured_at")
    else:
        invalid["outcomes_by_gap"] = {"GAP-NOT-IN-ACTION": "resolved"}
    assert client.post(f"/api/yantai/review-plans/{plan_id}/receipts",
                       json=invalid).status_code == 400

    saved = client.post(f"/api/yantai/review-plans/{plan_id}/receipts", json=base)
    assert saved.status_code == 200, saved.text
    updated = saved.json()["plan"]
    assert updated["current_version"] == 2
    resolved = {gap["gap_id"]: gap["status"] for gap in updated["gaps"]}
    assert resolved[action["gap_links"][0]] == "resolved"

    duplicate = client.post(f"/api/yantai/review-plans/{plan_id}/receipts", json=base)
    assert duplicate.status_code == 200 and duplicate.json()["created"] is False

    stale = client.post(f"/api/yantai/review-plans/{plan_id}/confirm", json={
        "version": 1, "idempotency_key": "test-idem-0002"})
    assert stale.status_code == 409
    fresh = client.post(f"/api/yantai/review-plans/{plan_id}/confirm", json={
        "version": 2, "idempotency_key": "test-idem-0002"})
    assert fresh.status_code == 200
    replay = client.get(f"/api/yantai/review-plans/{plan_id}/replay").json()
    assert replay["match"] is True
    assert replay["version"] == 2

    # S4：实际用量超过预留但记录有效时保存原值、差额与待人工处置标记，
    # 不再直接 400；计划预算本身仍不被放开。用独立计划验证，避免前序
    # 回执已把该动作移出当前版本。
    second_plan = client.post("/api/yantai/review-plans", json={
        "event_ids": ids, "image_scenes": 1, "analyst_minutes": 30,
    }).json()
    second_id = second_plan["plan_id"]
    assert client.post(f"/api/yantai/review-plans/{second_id}/confirm", json={
        "version": 1, "idempotency_key": "test-idem-0003"}).status_code == 200
    second_action = next(
        a for a in client.get(f"/api/yantai/review-plans/{second_id}").json()["selected"]
        if a["resource_quote"].get("image_scenes", 0) >= 1)
    over_quote = {
        "action_id": second_action["action_id"],
        "evidence_version": "img-test-over",
        "source_class": second_action["source_class"],
        "captured_at": "2026-12-10",
        "provider_date": "2026-12-11",
        "outcomes_by_gap": {second_action["gap_links"][0]: "resolved"},
        "actual_resources": {
            "image_scenes": 2,
            "analyst_minutes": float(
                second_action["resource_quote"].get("analyst_minutes", 0)) + 5},
    }
    over = client.post(f"/api/yantai/review-plans/{second_id}/receipts",
                       json=over_quote)
    assert over.status_code == 200, over.text
    overrun = over.json()["plan"]
    assert overrun["pending_human_review"] is True
    assert overrun["receipt_overruns"]
    assert any(value < 0 for value in overrun["balance"].values())


def test_api_unknown_event_and_role(client):
    login(client, "officer")
    assert client.post("/api/yantai/review-plans", json={
        "event_ids": ["YT-E-2026-001"]}).status_code == 403
    login(client, "reviewer")
    unknown = client.post("/api/yantai/review-plans", json={
        "event_ids": ["NOT-A-REAL-EVENT"]})
    assert unknown.status_code == 400