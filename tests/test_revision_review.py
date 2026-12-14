"""20261214 方案：真实更正追溯的模式门禁、任务引用与云端核对。

只读夹具与临时存储；不连接云端、不改现网。
"""
from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from app import agent_runtime, agent_tools, case_store, db, material_impact, review_chain, review_execution, review_scope

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = (ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"
           / "02_更正回放输入.json")
USER = {"id": 7, "username": "reviewer_a", "role": "reviewer", "active": True}
OTHER = {"id": 8, "username": "reviewer_b", "role": "reviewer", "active": True}
SERVICE = {"id": 0, "username": "agent_service", "role": "reviewer", "active": True}


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _demo_events(path: Path, fixture: dict) -> None:
    payload = []
    for event in fixture["events"]:
        payload.append({**event, "id": event.get("event_id") or event.get("id"),
                        "region": "demo", "run_id": "fixture-m1"})
    path.write_text(json.dumps({
        "schema": "demo-events-v1", "region": "demo",
        "business_run_id": "fixture-m1", "as_of": fixture.get("as_of"),
        "events": payload,
    }, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.fixture
def env(tmp_path, monkeypatch):
    fixture = _fixture()
    store = tmp_path / "store.json"
    material_impact.seed_demo_store(fixture, store)
    _demo_events(tmp_path / "demo_events.json", fixture)
    monkeypatch.setenv("POLICE_MATERIAL_STORE", str(store))
    monkeypatch.setenv("POLICE_MATERIAL_DEMO_EVENTS", str(tmp_path / "demo_events.json"))
    monkeypatch.setenv("POLICE_REVIEW_STATE", str(tmp_path / "review.json"))
    monkeypatch.delenv("POLICE_MATERIAL_MODE", raising=False)
    monkeypatch.delenv("POLICE_MATERIAL_SOURCE_WHITELIST", raising=False)
    monkeypatch.delenv("POLICE_AGENT_RUNTIME_WORKFLOW_URL", raising=False)
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "local_multi")
    agent_tools._MATERIAL_STORE_CACHE.update({"key": None, "store": None})
    review_execution.reset_store_for_tests(str(tmp_path / "review.json"))
    return {"tmp": tmp_path, "fixture": fixture, "store": store}


def _scope(user=USER, event_ids=None):
    scope = review_scope.resolve_scope(user, region="demo", run_id="fixture-m1",
                                       event_ids=event_ids)
    issued = review_scope.issue_scope_ref(user, scope)
    return {**scope, "scope_ref": issued["scope_ref"]}


def _run_chain(change_id="cx2", *, allow_cloud=False):
    scope = _scope()
    draft = review_execution.store().create_draft(
        user=USER, scope={**scope, "as_of": "2026-12-12T00:00:00+08:00"},
        scope_ref=scope["scope_ref"], change_id=change_id, flow_id="flow_t",
        session_id="s1")
    record, _created = review_execution.store().submit(
        user=USER, execution_ref=draft["execution_ref"],
        idempotency_key="idem-" + change_id)
    return review_chain.execute(record["execution_id"], allow_cloud=allow_cloud)


def _demo_client(tmp_path, monkeypatch, fixture):
    from fastapi.testclient import TestClient
    from app import main

    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    client = TestClient(main.app)
    client.__enter__()
    assert client.post("/api/auth/demo-login", json={"username": "reviewer"}).is_success
    return client


def test_local_chain_marks_local_delegated(env):
    record = _run_chain()
    assert record["state"] == review_execution.STATUS_COMPLETED
    result = record["result"]
    assert result["execution_env"] == "local_delegated"
    assert result["verification"]["ok"] is True
    assert [card["event_id"] for card in result["cards"]] == ["A", "B", "C"]
    assert result["change_id"] == "cx2"
    statuses = {card["event_id"]: card["assessment"] for card in result["cards"]}
    assert statuses["B"] == "support_lost"
    assert statuses["A"] == "reusable"


def test_revision_review_endpoint_local(env, monkeypatch):
    client = _demo_client(env["tmp"], monkeypatch, env["fixture"])
    try:
        issued = client.post("/api/agent/scope", json={
            "region": "demo", "run_id": "fixture-m1",
            "event_ids": ["A", "B", "C"]})
        assert issued.status_code == 200, issued.text
        scope_ref = issued.json()["scope_ref"]
        response = client.post("/api/agent/revision-review", json={
            "message": "这次更正影响哪些建议？",
            "scope_ref": scope_ref, "change_ref": "cx2",
            "execution": "local", "idempotency_key": "review-idem-1"})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["path"] == "local"
        assert body["status"] == "local_reference"
        assert body["change_ref"] == "cx2"
        assert body["scope"]["event_count"] == 3
        assert body["items"]
        assert body["answer"]
    finally:
        client.__exit__(None, None, None)


def test_revision_review_requires_change_ref(env, monkeypatch):
    client = _demo_client(env["tmp"], monkeypatch, env["fixture"])
    try:
        issued = client.post("/api/agent/scope", json={
            "region": "demo", "run_id": "fixture-m1"}).json()
        response = client.post("/api/agent/revision-review", json={
            "message": "这次更正影响哪些建议？",
            "scope_ref": issued["scope_ref"], "execution": "local"})
        assert response.status_code == 400
    finally:
        client.__exit__(None, None, None)


def test_cloud_requires_tool_execution(env, monkeypatch):
    explanation_data = _run_chain()["result"]
    scope = _scope()

    def fake_call(message, user, **kwargs):
        return types.SimpleNamespace(
            answer="按回执，B 需复核。", tool_trace=[], extra={},
            session_id="s", run_id="run-1", request_id="req-1",
            latency_ms=12, contract="inputs", sse=False)

    monkeypatch.setattr(agent_runtime, "workflow_configured", lambda: True)
    monkeypatch.setattr(agent_runtime, "runtime_mode", lambda: agent_runtime.MODE_RUNTIME)
    monkeypatch.setattr(agent_runtime, "call_workflow", fake_call)
    draft = review_execution.store().create_draft(
        user=USER, scope={**scope, "as_of": "2026-12-12T00:00:00+08:00"},
        scope_ref=scope["scope_ref"], change_id="cx2", flow_id="flow_c",
        session_id="s1")
    record, _ = review_execution.store().submit(
        user=USER, execution_ref=draft["execution_ref"],
        idempotency_key="idem-cloud-1")
    final = review_chain.execute(record["execution_id"], allow_cloud=True)
    result = final["result"]
    assert result["execution_env"] == "agentarts_workflow"
    assert result["verification"]["ok"] is False
    assert result["verification"]["tool_executed"] is False
    assert "tool_not_executed" in result["verification"]["violations"]
    assert result["cards"] and explanation_data["cards"]


def test_cloud_tool_receipt_must_match_business_calculation(env, monkeypatch):
    scope = _scope()
    store = agent_tools._material_store()
    explanation = material_impact.explain_revision(
        store=store, change_id="cx2", region="demo",
        business_run_id="fixture-m1", event_ids=["A", "B", "C"],
        as_of="2026-12-12T00:00:00+08:00")

    def fake_call(message, user, **kwargs):
        receipt = {"tool": "review_revision_facts", "ok": True,
                   "data": {"change_id": "cx2",
                            "receipt_id": "rcpt-test-cloud-2",
                            "snapshot_digest": explanation.get("snapshot_digest"),
                            "decisions": explanation["decisions"],
                            "coverage": explanation.get("coverage") or {}}}
        return types.SimpleNamespace(
            answer="B 需复核。", tool_trace=[receipt], extra={"review": {}},
            session_id="s", run_id="run-2", request_id="req-2",
            latency_ms=15, contract="inputs", sse=False)

    monkeypatch.setattr(agent_runtime, "workflow_configured", lambda: True)
    monkeypatch.setattr(agent_runtime, "runtime_mode", lambda: agent_runtime.MODE_RUNTIME)
    monkeypatch.setattr(agent_runtime, "call_workflow", fake_call)
    draft = review_execution.store().create_draft(
        user=USER, scope={**scope, "as_of": "2026-12-12T00:00:00+08:00"},
        scope_ref=scope["scope_ref"], change_id="cx2", flow_id="flow_v",
        session_id="s1")
    record, _ = review_execution.store().submit(
        user=USER, execution_ref=draft["execution_ref"],
        idempotency_key="idem-cloud-2")
    final = review_chain.execute(record["execution_id"], allow_cloud=True)
    verification = final["result"]["verification"]
    assert verification["ok"] is True, verification
    assert verification["tool_executed"] is True


def test_real_mode_without_store_is_not_connected(env, monkeypatch):
    monkeypatch.setenv("POLICE_MATERIAL_MODE", "real")
    monkeypatch.delenv("POLICE_MATERIAL_STORE", raising=False)
    status = agent_tools.material_store_status()
    assert status["connected"] is False
    assert "未接入" in status["reason"]
    with pytest.raises(agent_tools.ToolError) as err:
        agent_tools._material_store()
    assert err.value.code == "not_connected"


def test_real_mode_fixture_source_is_quarantined(env, monkeypatch):
    monkeypatch.setenv("POLICE_MATERIAL_MODE", "real")
    monkeypatch.setenv("POLICE_MATERIAL_SOURCE_WHITELIST", "provider-official")
    store = material_impact.ImpactStore(env["tmp"] / "real_store.json")
    raw = next(item for item in env["fixture"]["corrections"] if item["id"] == "cx2")
    payload = {**raw, "change_id": "cx2",
               "from_version": raw.get("from", 1), "to_version": raw.get("to", 2),
               "reason": "valid_area", "source": "fixture", "region": "demo",
               "effective_at": env["fixture"]["as_of"],
               "available_at": env["fixture"]["as_of"]}
    receipt = store.ingest(payload)
    assert receipt["status"] == "quarantined"
    assert any(item["code"] == "source_not_allowed" for item in receipt["problems"])


def test_task_ref_identity_and_binding(env):
    scope = _scope()
    issued = review_scope.issue_task_ref(USER, scope, change_ref="cx2",
                                         request_ref="req-task-1")
    resolved = review_scope.verify_ref(issued["task_ref"], SERVICE)
    assert resolved["acting_user"]["username"] == "reviewer_a"
    assert resolved["change_ref"] == "cx2"
    assert set(resolved["event_ids"]) == {"A", "B", "C"}
    with pytest.raises(review_scope.ScopeError) as err:
        review_scope.verify_ref(issued["task_ref"], OTHER)
    assert err.value.code == "scope_identity"


def test_compare_support_empty_cells_and_grid_mismatch():
    index = material_impact.build_impact_index({
        "business_run_id": "b1", "region": "r1", "as_of": "2026-12-12T00:00:00+08:00",
        "events": [
            {"event_id": "E1", "fact_id": "f1", "asset": "X", "version": 1,
             "cells": [], "region": "r1"},
            {"event_id": "E2", "fact_id": "f2", "asset": "X", "version": 1,
             "cells": ["g20:1,1"], "region": "r1"},
        ]})
    # 空 cells 不建立依赖，先记为 unknown；跨格网由 compare_support 判待核。
    assert index["unknown"]
    index = material_impact.build_impact_index({
        "business_run_id": "b1", "region": "r1", "as_of": "2026-12-12T00:00:00+08:00",
        "events": [
            {"event_id": "E2", "fact_id": "f2", "asset": "X", "version": 1,
             "cells": ["g20:1,1"], "region": "r1"},
        ]})
    revision = {"change_id": "c1", "asset": "X", "region": "r1",
                "from_version": 1, "to_version": 2,
                "remove_valid": ["g10:9,9"], "mask_known": True}
    compared = material_impact.compare_support(index, revision, known_versions={1})
    assert compared["facts"][0]["support_status"] == material_impact.SUPPORT_UNDETERMINED
    assert "grid_mismatch" in compared["facts"][0]["missing"]


def test_compare_support_unknown_lineage_is_undetermined():
    index = material_impact.build_impact_index({
        "business_run_id": "b1", "region": "r1", "as_of": "2026-12-12T00:00:00+08:00",
        "events": [{"event_id": "E1", "fact_id": "f1", "asset": "X", "version": 1,
                    "cells": ["g10:1,1"], "region": "r1"}]})
    revision = {"change_id": "c1", "asset": "X", "region": "r1",
                "from_version": 3, "to_version": 4,
                "remove_valid": ["g10:1,1"], "mask_known": True}
    compared = material_impact.compare_support(index, revision, known_versions={1, 2})
    assert compared["lineage_unknown"] is True
    assert compared["facts"][0]["support_status"] == material_impact.SUPPORT_UNDETERMINED
    assert "version_lineage" in compared["facts"][0]["missing"]


def test_revision_impact_pagination_is_marked_partial(env):
    scope = _scope()
    result = agent_tools.call_tool(
        "get_revision_impact",
        {"scope_ref": scope["scope_ref"], "change_id": "cx2", "limit": 1},
        USER)
    assert result["ok"] is True, result
    data = result["data"]
    assert data["partial"] is True
    assert len(data["decisions"]) == 1
    assert data["next_offset"] == 1
    assert data["decision_total"] >= 3
