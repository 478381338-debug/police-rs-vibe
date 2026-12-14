"""T02/T07：复核执行、范围委托与幂等（对应 C01–C05、C10、C14）。

只读夹具与临时存储；不连云端、不写现网。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from app import agent_tools, case_store, db, material_impact, review_chain, review_execution, review_scope

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = (ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"
           / "02_更正回放输入.json")
USER = {"id": 7, "username": "reviewer_a", "role": "reviewer", "active": True}
OTHER = {"id": 8, "username": "reviewer_b", "role": "reviewer", "active": True}


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = tmp_path / "store.json"
    material_impact.seed_demo_store(_fixture(), store)
    monkeypatch.setenv("POLICE_MATERIAL_STORE", str(store))
    monkeypatch.setenv("POLICE_MATERIAL_DEMO_EVENTS", str(tmp_path / "demo_events.json"))
    monkeypatch.setenv("POLICE_REVIEW_STATE", str(tmp_path / "review.json"))
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "local_multi")
    monkeypatch.delenv("POLICE_AGENT_RUNTIME_WORKFLOW_URL", raising=False)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    agent_tools._MATERIAL_STORE_CACHE.update({"key": None, "store": None})
    review_execution.reset_store_for_tests(str(tmp_path / "review.json"))
    from fastapi.testclient import TestClient
    from app import main

    client = TestClient(main.app)
    client.__enter__()
    assert client.post("/api/auth/demo-login", json={"username": "reviewer"}).is_success
    try:
        yield {"tmp": tmp_path, "client": client, "store": store}
    finally:
        client.__exit__(None, None, None)


def _scope(user=USER, event_ids=None):
    scope = review_scope.resolve_scope(user, region="demo", run_id="fixture-m1",
                                       event_ids=event_ids)
    issued = review_scope.issue_scope_ref(user, scope)
    return {**scope, "scope_ref": issued["scope_ref"]}


def _me(client):
    return client.get("/api/agent/me").json()["user"]


def _api_scope(client, event_ids=None):
    body = client.post("/api/agent/scope", json={
        "region": "demo", "run_id": "fixture-m1", "event_ids": event_ids or ["A", "B", "C"]})
    assert body.status_code == 200, body.text
    return body.json()


def _draft(change_id="cx2", user=USER):
    scope = _scope(user)
    return review_execution.store().create_draft(
        user=user, scope={**scope, "as_of": "2026-12-12T00:00:00+08:00"},
        scope_ref=scope["scope_ref"], change_id=change_id, flow_id="flow_t",
        session_id="s1")


def _run(change_id="cx2", *, user=USER, idem=None):
    draft = _draft(change_id, user=user)
    record, _created = review_execution.store().submit(
        user=user, execution_ref=draft["execution_ref"],
        idempotency_key=idem or ("idem-" + change_id))
    return review_chain.execute(record["execution_id"], allow_cloud=False)


# ---------- C01：先问范围，前两轮不调业务工具 ----------

def test_c01_scope_first_without_tool_calls(env):
    client = env["client"]
    first = client.post("/api/agent/dialog", json={
        "message": "这次哪些建议要重看？", "execution_target": "review_workflow",
        "session_id": "c01"}).json()
    assert first["action"] == "clarify_scope"
    assert first["clarify"]["missing"] == "scope"
    assert first["flow_id"].startswith("flow_")
    stages = [item.get("stage") for item in first.get("timeline") or []]
    assert "tool_start" not in stages
    assert first["facts"] == [] and first["decisions"] == []

    scope = _api_scope(client)
    second = client.post("/api/agent/dialog", json={
        "message": "就查这三条", "draft_id": first["draft_id"],
        "scope_ref": scope["scope_ref"], "execution_target": "review_workflow",
        "session_id": "c01", "flow_id": first["flow_id"]}).json()
    assert "action" in second, second
    assert second["action"] == "clarify_change"
    assert sorted(second["clarify"]["options"]) == sorted(["cx2", "cx3", "cy2"])
    assert second["facts"] == [] and second["decisions"] == []


# ---------- C02：云端分支的本地等价执行 ----------

def test_c02_cards_match_expected(env):
    final = _run("cx2")
    assert final["state"] == review_execution.STATUS_COMPLETED
    result = final["result"]
    assert result["schema"] == "review-run.v1"
    cards = {card["event_id"]: card for card in result["cards"]}
    assert cards["A"]["assessment"] == "reusable"
    assert cards["B"]["assessment"] == "support_lost"
    assert cards["B"]["affected_count"] == cards["B"]["used_count"] == 2
    assert cards["C"]["assessment"] == "unrelated"
    assert cards["B"]["allowed_actions"] == ["request_review", "hold"]
    assert result["coverage"]["coverage_complete"] is True
    assert result["execution_env"] == "local_delegated"
    assert result["observation"]["link_status"] == "pending"


# ---------- C03：切版新增 A，B 保留前态 ----------

def test_c03_cross_version_accumulates(env):
    _run("cx2", idem="idem-c03-a")
    final = _run("cx3", idem="idem-c03-b")
    cards = {card["event_id"]: card for card in final["result"]["cards"]}
    assert cards["A"]["assessment"] == "support_lost"
    assert cards["B"]["assessment"] == "reusable"
    assert cards["B"]["prior_pending"] is True
    assert final["result"]["change_id"] == "cx3"


def test_c03_stale_response_carries_change_and_digest(env):
    first = _run("cx2", idem="idem-stale-1")
    second = _run("cx3", idem="idem-stale-2")
    assert first["result"]["change_id"] == "cx2"
    assert second["result"]["change_id"] == "cx3"
    assert first["flow_id"] == second["flow_id"] == "flow_t"
    assert first["scope_digest"] and second["scope_digest"]
    # 客户端只能用 execution/change 绑定判断晚到响应；服务端不混写两个执行。
    assert first["execution_id"] != second["execution_id"]


# ---------- C04：四个干净 v1 分支 ----------

def test_c04_scenarios_from_clean_v1(env):
    result = material_impact.seed_demo_store(_fixture(), env["tmp"] / "again.json")
    expectations = {
        "revokeX": {"A": "support_lost", "B": "support_lost", "C": "unrelated"},
        "cx_unknown": {"A": "undetermined", "B": "undetermined", "C": "unrelated"},
        "cx_idle": {"A": "reusable", "B": "reusable", "C": "unrelated"},
        "cx2copy": {"A": "reusable", "B": "reusable", "C": "unrelated"},
    }
    for change_id, want in expectations.items():
        store = material_impact.ImpactStore(result["scenarios"][change_id])
        explanation = material_impact.explain_revision(
            store=store, change_id=change_id, region="demo",
            business_run_id="fixture-m1", event_ids=["A", "B", "C"])
        got = {item["event_id"]: item["assessment"] for item in explanation["decisions"]}
        assert got == want, change_id
    cy2 = material_impact.explain_revision(
        store=material_impact.ImpactStore(env["store"]), change_id="cy2",
        region="demo", business_run_id="fixture-m1", event_ids=["A", "B", "C"])
    c = next(item for item in cy2["decisions"] if item["event_id"] == "C")
    assert c["assessment"] == "support_changed"
    assert (c["affected_count"], c["used_count"], c["remaining_count"]) == (1, 2, 1)


# ---------- C05：缺映射、空告警、同名事实 ----------

def test_c05_missing_mapping_is_unknown_not_reusable(env):
    fixture = _fixture()
    events = [dict(item) for item in fixture["events"]]
    events[0] = {**events[0], "fact_id": None}
    index = material_impact.build_impact_index({
        "business_run_id": "fixture-m1", "region": "demo",
        "as_of": fixture["as_of"], "events": events})
    store_path = env["tmp"] / "broken.json"
    store = material_impact.ImpactStore(store_path)
    raw = next(item for item in fixture["corrections"] if item["id"] == "cx2")
    payload = {**raw, "change_id": "cx2", "from_version": 1, "to_version": 2,
               "reason": "valid_area", "source": "fixture", "region": "demo",
               "effective_at": fixture["as_of"], "available_at": fixture["as_of"]}
    store.ingest(payload, index=index)
    explanation = material_impact.explain_revision(
        store=store, change_id="cx2", region="demo",
        business_run_id="fixture-m1", event_ids=["A", "B", "C"])
    a = next(item for item in explanation["decisions"] if item["event_id"] == "A")
    assert a["assessment"] == "undetermined"
    assert a["allowed_actions"] == ["request_material", "hold"]
    assert explanation["coverage"]["coverage_complete"] is False


def test_c05_duplicate_fact_across_events_not_merged(env):
    fixture = _fixture()
    events = [dict(item) for item in fixture["events"]]
    events[1] = {**events[1], "fact_id": events[0]["fact_id"]}
    index = material_impact.build_impact_index({
        "business_run_id": "fixture-m1", "region": "demo",
        "as_of": fixture["as_of"], "events": events})
    compared = material_impact.compare_support(index, {
        "change_id": "cx2", "asset": "X", "region": "demo",
        "from_version": 1, "to_version": 2, "remove_valid": ["x3", "x4"],
        "mask_known": True})
    fact_ids = [(item["event_id"], item["fact_id"]) for item in compared["facts"]]
    assert ("A", "obs-A") in fact_ids and ("B", "obs-A") in fact_ids


def test_c05_pagination_reports_coverage(env):
    scope = _scope()
    result = agent_tools.get_revision_impact(
        scope_ref=scope["scope_ref"], change_id="cx2", limit=1, offset=0,
        user=USER)
    assert len(result["decisions"]) == 1
    assert result["decision_total"] == 3
    assert result["coverage"]["coverage_complete"] is True


# ---------- C10：身份、委托与越权 ----------

def test_c10_other_user_cannot_read_execution(env):
    final = _run("cx2")
    with pytest.raises(review_execution.ExecutionError) as exc:
        review_execution.store().get(final["execution_id"], OTHER)
    assert exc.value.status_code == 404


def test_c10_user_scope_cannot_be_used_as_service(env):
    scope = _scope()
    with pytest.raises(review_scope.ScopeError) as exc:
        review_scope.verify_scope_ref(scope["scope_ref"],
                                      {"username": "agent_service", "role": "reviewer"})
    assert exc.value.code == "scope_identity"


def test_c10_delegation_expires_and_revokes(env):
    final = _run("cx2")
    record = review_execution.store().raw(final["execution_id"])
    delegated = review_execution.store().issue_context(
        execution_id=final["execution_id"],
        user={**(record.get("actor") or {}), "role": record.get("role")},
        service_identity="agent_service")
    review_execution.store().verify_context(delegated["context_ref"],
                                            service_identity="agent_service")
    with pytest.raises(review_execution.ExecutionError) as exc:
        review_execution.store().verify_context(delegated["context_ref"],
                                                service_identity="other_service")
    assert exc.value.code == "context_identity"
    review_execution.store().revoke_execution(final["execution_id"])
    with pytest.raises(review_execution.ExecutionError) as exc:
        review_execution.store().verify_context(delegated["context_ref"],
                                                service_identity="agent_service")
    assert exc.value.code == "context_invalid"


def test_c10_cancel_blocks_further_access(env):
    draft = _draft("cx2")
    record, _ = review_execution.store().submit(
        user=USER, execution_ref=draft["execution_ref"], idempotency_key="idem-cancel")
    cancelled = review_execution.store().cancel(record["execution_id"], USER)
    assert cancelled["state"] == review_execution.STATUS_CANCELLED
    with pytest.raises(review_execution.ExecutionError):
        review_execution.store().issue_context(
            execution_id=record["execution_id"], user=USER,
            service_identity="agent_service")


# ---------- C14：强行动作、同键与并发 ----------

def test_c14_reuse_on_lost_is_rejected(env):
    client = env["client"]
    response = client.post(
        "/api/yantai/material-revisions/cx2/acks?region=demo&run_id=fixture-m1",
        json={"event_id": "B", "decision": "reuse", "expected_version": 0,
              "idempotency_key": "c14-reuse-1"})
    assert response.status_code == 409
    assert "不允许" in response.json()["detail"]


def test_c14_same_key_same_body_idempotent(env):
    client = env["client"]
    body = {"event_id": "B", "decision": "request_review", "expected_version": 0,
            "idempotency_key": "c14-idem-1"}
    first = client.post(
        "/api/yantai/material-revisions/cx2/acks?region=demo&run_id=fixture-m1",
        json=body)
    second = client.post(
        "/api/yantai/material-revisions/cx2/acks?region=demo&run_id=fixture-m1",
        json=body)
    assert first.status_code == second.status_code == 201
    assert second.json()["created"] is False
    assert second.json()["ack"]["ack_id"] == first.json()["ack"]["ack_id"]

    changed = client.post(
        "/api/yantai/material-revisions/cx2/acks?region=demo&run_id=fixture-m1",
        json={**body, "decision": "hold"})
    assert changed.status_code == 409


def test_c14_ack_requires_matching_snapshot(env):
    client = env["client"]
    final = _run("cx2", user=_me(client))
    bad = client.post(
        "/api/yantai/material-revisions/cx2/acks?region=demo&run_id=fixture-m1",
        json={"event_id": "B", "decision": "request_review", "expected_version": 0,
              "idempotency_key": "c14-snap-1",
              "execution_id": final["execution_id"],
              "snapshot_digest": "deadbeef"})
    assert bad.status_code == 409
    good = client.post(
        "/api/yantai/material-revisions/cx2/acks?region=demo&run_id=fixture-m1",
        json={"event_id": "B", "decision": "request_review", "expected_version": 0,
              "idempotency_key": "c14-snap-2",
              "execution_id": final["execution_id"],
              "snapshot_digest": final["result"]["snapshot_digest"]})
    assert good.status_code == 201, good.text
    assert good.json()["ack"]["execution_id"] == final["execution_id"]


def test_counterfactual_endpoint_is_read_only(env):
    client = env["client"]
    response = client.get(
        "/api/yantai/material-revisions/cx2/counterfactual",
        params={"region": "demo", "run_id": "fixture-m1",
                "event_ids": "A,B,C"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["synthetic_contrast"] is True
    assert body["read_only"] is True
    ids = [item["id"] for item in body["scenarios"]]
    assert ids == ["one_cell", "two_cells_bad_time", "qualified"]
    b = next(item for item in body["scenarios"][2]["events"]
             if item["event_id"] == "B")
    assert b["hypothetical_assessment"] == "reusable"
    assert "permit_status" in b["remaining_missing"]
    assert "不签收" in body["note"]


# ---------- S2：参数序列化与专用工具严格校验 ----------

def test_cloud_inputs_serialized_non_empty(env, monkeypatch):
    import urllib.request

    from app import agent_runtime, review_mcp

    monkeypatch.setenv("POLICE_AGENT_RUNTIME_WORKFLOW_URL", "https://example.invalid/wf")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_WORKFLOW_CONTRACT", "inputs")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "agentarts_primary")
    captured = {}

    class FakeResponse:
        status = 200
        headers = {"Content-Type": "application/json"}

        def read(self):
            return json.dumps({"answer": "ok", "tool_trace": [],
                               "run_id": "run-s2"}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout=None):
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    scope = _scope()
    context_ref = "ctx_" + "a" * 40
    request_ref = "req-" + "b" * 24
    inputs = review_chain._cloud_inputs(
        {"region": "demo", "business_run_id": "fixture-m1",
         "release_id": "demo-release-v1", "change_id": "cx2",
         "as_of": "2026-12-12T00:00:00+08:00"},
        context_ref, request_ref)
    agent_runtime.call_workflow("这次哪些建议要重看？", USER, inputs=inputs)
    sent = captured["body"]["inputs"]
    assert sent["context_ref"] == context_ref
    assert sent["request_ref"] == request_ref
    assert sent["scope_ref"] == context_ref
    assert sent["change_ref"] == "cx2"
    assert 0 < len(sent["context_ref"]) <= 80
    assert 0 < len(sent["request_ref"]) <= 80
    assert sent["query"]


def test_empty_delegation_blocks_before_cloud(env, monkeypatch):
    called = {"count": 0}

    def fake_issue(**kwargs):
        return {"context_ref": "   ", "expires_at": time.time() + 60}

    def fake_call(*args, **kwargs):
        called["count"] += 1
        raise AssertionError("不应发起云端调用")

    monkeypatch.setattr(review_execution.store(), "issue_context", fake_issue)
    from app import agent_runtime
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_WORKFLOW_URL", "https://example.invalid/wf")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "agentarts_primary")
    monkeypatch.setattr(agent_runtime, "call_workflow", fake_call)
    draft = _draft("cx2")
    record, _created = review_execution.store().submit(
        user=USER, execution_ref=draft["execution_ref"], idempotency_key="empty-ref-idem")
    record = review_chain.execute(record["execution_id"], allow_cloud=True)
    assert record["state"] == review_execution.STATUS_FAILED, (
        record, agent_runtime.workflow_configured(), agent_runtime.runtime_mode())
    assert record["error"]["code"] == "delegation_invalid"
    assert called["count"] == 0


def test_review_mcp_requires_and_binds_request_ref(env):
    from app import review_mcp

    draft = _draft("cx2")
    record, _ = review_execution.store().submit(
        user=USER, execution_ref=draft["execution_ref"], idempotency_key="mcp-idem-1")
    issued = review_execution.store().issue_context(
        execution_id=record["execution_id"],
        user={**(record.get("actor") or {}), "role": record.get("role")},
        service_identity=review_execution.SERVICE_USERNAME)
    args = {"context_ref": issued["context_ref"], "request_ref": "req-mcp-1"}
    missing = review_mcp.review_revision_facts(
        {**args, "request_ref": "   "}, review_execution.SERVICE_USERNAME)
    assert missing["ok"] is False and missing["error"]["code"] == "request_required"
    review_execution.store().update(record["execution_id"], cloud_request_ref="req-mcp-1")
    wrong = review_mcp.review_revision_facts(
        {**args, "request_ref": "req-other"}, review_execution.SERVICE_USERNAME)
    assert wrong["ok"] is False and wrong["error"]["code"] == "request_mismatch"
    ok = review_mcp.review_revision_facts(args, review_execution.SERVICE_USERNAME)
    assert ok["ok"] is True, ok
    assert ok["receipt_id"]
    assert ok["change_id"] == "cx2"
    assert ok["decisions"]


def test_chain_rejects_legacy_tool_receipt(env):
    explanation = _run("cx2")["result"]
    legacy = [{"tool": "get_revision_impact", "ok": True, "data": {
        "change_id": "cx2", "receipt_id": "legacy-1", "decisions": []}}]
    verification = review_chain._verify_tool_receipts(legacy, explanation)
    assert verification["tool_executed"] is False
    assert "tool_not_executed" in verification["violations"]


def test_chain_detects_fact_level_mismatch(env):
    from app import material_impact

    store = agent_tools._material_store()
    explanation = material_impact.explain_revision(
        store=store, change_id="cx2", region="demo", business_run_id="fixture-m1",
        event_ids=["A", "B", "C"], as_of="2026-12-12T00:00:00+08:00")
    decisions = json.loads(json.dumps(explanation["decisions"]))
    decisions[0]["fact_decisions"][0]["affected_count"] += 1
    trace = [{"tool": "review_revision_facts", "ok": True, "data": {
        "receipt_id": "rcpt-mismatch", "change_id": "cx2", "decisions": decisions}}]
    verification = review_chain._verify_tool_receipts(trace, explanation)
    assert verification["ok"] is False
    assert any(item.startswith("facts:fact_affected")
               for item in verification["violations"])


def test_model_false_no_impact_statement_rejected():
    explanation = {"decisions": [
        {"event_id": "B", "assessment": "support_lost", "fact_ids": ["f1"],
         "allowed_actions": ["request_review"]}]}
    ok, violations = review_chain._verify_cloud(
        {"explanation": "本次更正未受影响，无需复核。", "suggested_action": "request_review"},
        explanation)
    assert ok is False
    assert "statement:false_no_impact" in violations


# ---------- 平台 MCP 节点无法传参时的单次租约（默认关闭） ----------

def test_lease_fallback_disabled_by_default(env, monkeypatch):
    monkeypatch.delenv("POLICE_REVIEW_LEASE_FALLBACK", raising=False)
    final = _run("cx2")
    record = review_execution.store().raw(final["execution_id"])
    delegated = review_execution.store().issue_context(
        execution_id=final["execution_id"],
        user={**(record.get("actor") or {}), "role": record.get("role")},
        service_identity="agent_service")
    review_execution.store().activate_lease(
        execution_id=final["execution_id"], context_ref=delegated["context_ref"],
        service_identity="agent_service")
    assert review_execution.store().lease_context_ref("agent_service") is None


def test_lease_fallback_single_use_and_identity(env, monkeypatch):
    monkeypatch.setenv("POLICE_REVIEW_LEASE_FALLBACK", "1")
    final = _run("cx2")
    record = review_execution.store().raw(final["execution_id"])
    delegated = review_execution.store().issue_context(
        execution_id=final["execution_id"],
        user={**(record.get("actor") or {}), "role": record.get("role")},
        service_identity="agent_service")
    review_execution.store().activate_lease(
        execution_id=final["execution_id"], context_ref=delegated["context_ref"],
        service_identity="agent_service")
    ref = review_execution.store().lease_context_ref("agent_service")
    assert ref == delegated["context_ref"]
    assert review_execution.store().lease_context_ref("other_service") is None
    review_execution.store().clear_lease(final["execution_id"])
    assert review_execution.store().lease_context_ref("agent_service") is None


def test_lease_rejects_closed_execution(env, monkeypatch):
    monkeypatch.setenv("POLICE_REVIEW_LEASE_FALLBACK", "1")
    draft = _draft("cx2")
    record, _ = review_execution.store().submit(
        user=USER, execution_ref=draft["execution_ref"],
        idempotency_key="idem-lease-closed")
    final = review_chain.execute(record["execution_id"], allow_cloud=False)
    review_execution.store().cancel(final["execution_id"], USER)
    assert review_execution.store().lease_context_ref("agent_service") is None


# ---------- S3：独立复算与逐事实对算 ----------

def test_independent_expectation_matches_chain_cards(env):
    record = _run("cx2")
    result = record["result"]
    store = agent_tools._material_store()
    independent = material_impact.independent_expectation(
        store=store, change_id="cx2", event_ids=["A", "B", "C"],
        as_of="2026-12-12T00:00:00+08:00")
    assert independent["ok"] is True
    cross = material_impact.compare_expectation(independent, result["cards"])
    assert cross["ok"] is True, cross
    assert cross["expected_events"] == 3


def test_compare_expectation_detects_fact_mismatch(env):
    store = agent_tools._material_store()
    independent = material_impact.independent_expectation(
        store=store, change_id="cx2", event_ids=["A", "B", "C"],
        as_of="2026-12-12T00:00:00+08:00")
    cards = json.loads(json.dumps(independent["decisions"]))
    for card in cards:
        if card["event_id"] == "B":
            card["facts"][0]["affected_count"] += 1
    cross = material_impact.compare_expectation(independent, cards)
    assert cross["ok"] is False
    assert any(item.startswith("fact_affected:B")
               for item in cross["mismatches"])


# ---------- S4：受控空间层与无几何空状态 ----------

def test_impact_exposes_spatial_availability(env):
    body = env["client"].get(
        "/api/yantai/material-revisions/cx2/impact",
        params={"region": "demo", "run_id": "fixture-m1", "event_ids": "A,B,C"})
    assert body.status_code == 200, body.text
    data = body.json()
    assert data["spatial"]["available"] is False
    assert data["spatial"]["reason"] == "no_authorized_layer"
    assert data["grid"]["prefixes"] == []
    assert data["removed_cells"]


def test_layer_route_refuses_to_draw_without_geometry(env):
    body = env["client"].get(
        "/api/yantai/material-revisions/cx2/layer",
        params={"region": "demo", "run_id": "fixture-m1",
                "event_id": "B", "fact_id": "obs-B"})
    assert body.status_code == 200, body.text
    data = body.json()
    assert data["available"] is False
    assert data["reason"] == "no_authorized_layer"
    assert "object_key" not in data and "mask_ref" not in data
    assert data["cells"]


def test_layer_route_rejects_out_of_scope_event(env):
    body = env["client"].get(
        "/api/yantai/material-revisions/cx2/layer",
        params={"region": "demo", "run_id": "fixture-m1", "event_id": "NOT-IN-SCOPE"})
    assert body.status_code == 400


# ---------- S5：工作台直接执行与独立对算 ----------

def test_revision_review_cloud_verified_by_independent_calc(env, monkeypatch):
    import types
    from app import agent_runtime

    store = agent_tools._material_store()
    explanation = material_impact.explain_revision(
        store=store, change_id="cx2", region="demo", business_run_id="fixture-m1",
        event_ids=["A", "B", "C"], as_of="2026-12-12T00:00:00+08:00")

    def fake_call(message, user, **kwargs):
        receipt = {"tool": "review_revision_facts", "ok": True, "data": {
            "receipt_id": "rcpt-cloud-1", "change_id": "cx2",
            "snapshot_digest": explanation.get("snapshot_digest"),
            "decisions": explanation["decisions"],
            "coverage": explanation.get("coverage") or {}}}
        return types.SimpleNamespace(
            answer="B 需复核。", tool_trace=[receipt], extra={"review": {}},
            session_id="s", run_id="run-cloud-1", trace_id="trace-1", task_id=None,
            request_id="req-1", latency_ms=10, contract="inputs", sse=False)

    monkeypatch.setattr(agent_runtime, "workflow_configured", lambda: True)
    monkeypatch.setattr(agent_runtime, "runtime_mode", lambda: agent_runtime.MODE_RUNTIME)
    monkeypatch.setattr(agent_runtime, "call_workflow", fake_call)
    scope = _api_scope(env["client"])
    response = env["client"].post("/api/agent/revision-review", json={
        "message": "这次哪些建议要重看？", "scope_ref": scope["scope_ref"],
        "change_ref": "cx2", "execution": "cloud", "idempotency_key": "cloud-idem-1"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["path"] == "cloud"
    assert data["status"] == "verified", data
    assert data["verification"]["tool_executed"] is True
    assert data["cross_check"]["ok"] is True
    assert [row["event_id"] for row in data["items"]] == ["A", "B", "C"]
    assert data["observation"]["cloud_run_id"] == "run-cloud-1"
    assert data["observation"]["cloud_trace_id"] == "trace-1"


def test_revision_review_cloud_mismatch_is_not_success(env, monkeypatch):
    import types
    from app import agent_runtime

    store = agent_tools._material_store()
    explanation = material_impact.explain_revision(
        store=store, change_id="cx2", region="demo", business_run_id="fixture-m1",
        event_ids=["A", "B", "C"], as_of="2026-12-12T00:00:00+08:00")
    decisions = json.loads(json.dumps(explanation["decisions"]))
    for row in decisions:
        if row["event_id"] == "B":
            row["assessment"] = "reusable"
            row["fact_decisions"] = []
            break

    def fake_call(message, user, **kwargs):
        receipt = {"tool": "review_revision_facts", "ok": True, "data": {
            "receipt_id": "rcpt-cloud-2", "change_id": "cx2",
            "snapshot_digest": explanation.get("snapshot_digest"),
            "decisions": decisions, "coverage": explanation.get("coverage") or {}}}
        return types.SimpleNamespace(
            answer="按回执处理。", tool_trace=[receipt], extra={"review": {}},
            session_id="s", run_id="run-cloud-2", trace_id=None, task_id=None,
            request_id="req-2", latency_ms=10, contract="inputs", sse=False)

    monkeypatch.setattr(agent_runtime, "workflow_configured", lambda: True)
    monkeypatch.setattr(agent_runtime, "runtime_mode", lambda: agent_runtime.MODE_RUNTIME)
    monkeypatch.setattr(agent_runtime, "call_workflow", fake_call)
    scope = _api_scope(env["client"])
    response = env["client"].post("/api/agent/revision-review", json={
        "message": "这次哪些建议要重看？", "scope_ref": scope["scope_ref"],
        "change_ref": "cx2", "execution": "cloud", "idempotency_key": "cloud-idem-2"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["ok"] is False
    assert data["status"] == "cloud_mismatch"
    assert data["verification"]["ok"] is False
    assert any(item.startswith("facts:")
               for item in data["verification"]["violations"])


def test_material_status_hides_demo_entry_in_real_mode(env, monkeypatch):
    monkeypatch.setenv("POLICE_MATERIAL_MODE", "real")
    monkeypatch.delenv("POLICE_MATERIAL_STORE", raising=False)
    monkeypatch.delenv("POLICE_MATERIAL_SOURCE_WHITELIST", raising=False)
    body = env["client"].get("/api/yantai/material-status")
    assert body.status_code == 200, body.text
    data = body.json()
    assert data["mode"] == "real"
    assert data["demo_enabled"] is False
    assert data["connected"] is False
    assert "未接入" in (data["reason"] or "")


# ---------- S4：受控几何路径（仅测试夹具；不写现网） ----------

def _inject_geometry_revision(env):
    store = material_impact.ImpactStore(env["store"])
    revision = json.loads(json.dumps(store.state["revisions"]["cx2"]))
    revision["change_id"] = "cx2-geo"
    for fact in revision["snapshot"]["facts"]:
        if str(fact.get("event_id")) == "B":
            fact["geometry"] = {
                "type": "Polygon",
                "coordinates": [[[120.1, 37.2], [120.11, 37.2],
                                 [120.11, 37.21], [120.1, 37.2]]]}
    store.state["revisions"]["cx2-geo"] = revision
    store.save()
    return store


def test_layer_route_returns_authorized_geometry(env):
    _inject_geometry_revision(env)
    body = env["client"].get(
        "/api/yantai/material-revisions/cx2-geo/layer",
        params={"region": "demo", "run_id": "fixture-m1", "event_id": "B"})
    assert body.status_code == 200, body.text
    data = body.json()
    assert data["available"] is True
    assert data["type"] == "FeatureCollection"
    assert data["features"][0]["properties"]["event_id"] == "B"
    assert data["features"][0]["properties"]["version"] == 1
    assert "object_key" not in data and "mask_ref" not in data


def test_impact_spatial_flips_when_geometry_present(env):
    _inject_geometry_revision(env)
    body = env["client"].get(
        "/api/yantai/material-revisions/cx2-geo/impact",
        params={"region": "demo", "run_id": "fixture-m1", "event_ids": "A,B,C"})
    assert body.status_code == 200, body.text
    data = body.json()
    assert data["spatial"]["available"] is True
    assert data["spatial"]["reason"] is None
