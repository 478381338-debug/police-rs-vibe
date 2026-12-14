"""C01 范围传递：批次解析一致、scope_ref 签发与失效、请求契约兼容。

不发外部网络请求；事件可见性用假 _events 代替，只验证范围与契约逻辑。
"""
from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

from app import agent_api, agent_tools, agent_runtime, case_api, case_store, db
from app import main, review_planner, review_scope, warning_store, yantai_api, yantai_release

USER = {"id": 7, "username": "reviewer_a", "display_name": "复核员甲",
        "role": "reviewer", "active": True}
OTHER = {"id": 8, "username": "reviewer_b", "display_name": "复核员乙",
         "role": "reviewer", "active": True}

M_RUN = "yt-nrt-20261205-minebelt"
F_RUN = "yt-nrt-20261201-full"
M_EVENT = "YT-E-2026-901"
F_EVENTS = ["YT-E-2026-001", "YT-E-2026-002"]


def _event(event_id: str, run_id: str, **overrides) -> dict:
    event = {
        "id": event_id,
        "run_id": run_id,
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


WORLD = {
    M_RUN: [_event(M_EVENT, M_RUN)],
    F_RUN: [_event(event_id, F_RUN) for event_id in F_EVENTS],
}


def _install_world(monkeypatch):
    def fake_events(region="yantai", run=None, **kwargs):
        if run == "all" or run is None:
            return copy.deepcopy([item for items in WORLD.values() for item in items])
        if run == "base":
            return copy.deepcopy(WORLD[F_RUN])
        return copy.deepcopy(WORLD.get(run, []))

    monkeypatch.setattr(yantai_api, "_events", fake_events)
    monkeypatch.setattr(yantai_release, "latest",
                        lambda: {"active_run_id": F_RUN})
    monkeypatch.setattr(yantai_api.yantai_layers, "snapshot", lambda: {"l1": "v1"})
    return fake_events


def test_same_batch_two_paths_agree(monkeypatch):
    """API 建计划与 MCP 工具对同一批次必须给出同一 release_id 与 snapshot_digest。"""
    _install_world(monkeypatch)
    captured: dict = {}

    def fake_store(plan, snapshot, actor):
        captured.update({"plan": plan, "snapshot": snapshot})
        return plan

    monkeypatch.setattr(warning_store, "create_review_plan", fake_store)
    monkeypatch.setattr(case_api, "current_user", lambda request: dict(USER))
    body = yantai_api.ReviewPlanIn(run_id=M_RUN, event_ids=[M_EVENT],
                                   image_scenes=1, analyst_minutes=30)
    yantai_api.review_plan_create(body, None)

    context = agent_tools.get_review_plan_context(
        run_id=M_RUN, event_ids=[M_EVENT], user=dict(USER))

    assert captured["plan"]["release_id"] == M_RUN
    assert context["release_id"] == M_RUN
    assert context["release_source"] == "batch"
    assert context["snapshot_digest"] == captured["plan"]["snapshot_digest"]
    # 全局活动槽位指向 F，但选中 M 时不得串用 F 的发布号。
    assert context["release_id"] != F_RUN


def test_scope_required_blocks_business_query(monkeypatch):
    _install_world(monkeypatch)
    monkeypatch.setenv("POLICE_SCOPE_REQUIRED", "1")

    def boom(*args, **kwargs):
        raise AssertionError("未确认范围时不允许读取业务数据")

    monkeypatch.setattr(yantai_api, "_events", boom)
    with pytest.raises(agent_tools.ToolError) as exc:
        agent_tools.get_review_plan_context(user=dict(USER))
    assert exc.value.code == "scope_required"

    response, _keep = __import__("app.mcp_core", fromlist=["mcp_core"]).handle_jsonrpc(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "get_review_plan_context", "arguments": {}}},
        user=dict(USER))
    assert response["result"]["isError"] is True
    assert "scope_required" in response["result"]["content"][0]["text"]


def test_scope_ref_binds_identity_and_revocation(monkeypatch):
    _install_world(monkeypatch)
    scope = review_scope.resolve_scope(USER, run_id=M_RUN, event_ids=[M_EVENT])
    issued = review_scope.issue_scope_ref(USER, scope, ttl_s=300)
    ref = issued["scope_ref"]
    assert review_scope.verify_scope_ref(ref, USER)["run_id"] == M_RUN

    with pytest.raises(review_scope.ScopeError) as exc:
        review_scope.verify_scope_ref(ref, OTHER)
    assert exc.value.code == "scope_identity"

    with pytest.raises(review_scope.ScopeError) as exc:
        review_scope.verify_scope_ref(ref, {**USER, "role": "viewer"})
    assert exc.value.code == "scope_role_changed"

    # 撤权：事件不再可见后原引用失效。
    monkeypatch.setattr(yantai_api, "_events", lambda *a, **k: [])
    with pytest.raises(review_scope.ScopeError) as exc:
        review_scope.verify_scope_ref(ref, USER)
    assert exc.value.code in ("scope_stale", "not_found")


def test_scope_ref_expires(monkeypatch):
    _install_world(monkeypatch)
    scope = review_scope.resolve_scope(USER, run_id=M_RUN, event_ids=[M_EVENT])
    issued = review_scope.issue_scope_ref(USER, scope, ttl_s=60)
    monkeypatch.setattr(review_scope, "_now", lambda: issued["expires_at"] + 1)
    with pytest.raises(review_scope.ScopeError) as exc:
        review_scope.verify_scope_ref(issued["scope_ref"], USER)
    assert exc.value.code == "scope_expired"


def test_cross_batch_rejected(monkeypatch):
    _install_world(monkeypatch)
    with pytest.raises(review_scope.ScopeError) as exc:
        review_scope.resolve_scope(USER, run_id=M_RUN, event_ids=[F_EVENTS[0]])
    assert exc.value.code == "not_found"

    with pytest.raises(review_scope.ScopeError) as exc:
        review_scope.resolve_scope(USER, event_ids=[M_EVENT, F_EVENTS[0]])
    assert exc.value.code == "cross_batch"

    with pytest.raises(review_scope.ScopeError) as exc:
        review_scope.resolve_scope(USER, run_id=M_RUN, event_ids=["YT-E-2026-999"])
    assert exc.value.code == "not_found"


def test_scope_tool_rejects_out_of_scope_event(monkeypatch):
    _install_world(monkeypatch)
    scope = review_scope.resolve_scope(USER, run_id=M_RUN, event_ids=[M_EVENT])
    ref = review_scope.issue_scope_ref(USER, scope)["scope_ref"]
    with pytest.raises(agent_tools.ToolError) as exc:
        agent_tools.get_review_plan_context(scope_ref=ref, event_ids=[F_EVENTS[0]],
                                            user=dict(USER))
    assert exc.value.code == "scope_violation"
    ok = agent_tools.get_review_plan_context(scope_ref=ref, user=dict(USER))
    assert ok["scope_state"] == "confirmed"
    assert ok["release_id"] == M_RUN
    assert [item["event_id"] for item in ok["items"]] == [M_EVENT]


def test_payload_contracts_unchanged():
    """四种原契约在无附加输入时保持原样；inputs 只接受白名单键。"""
    meta = {"case_id": None, "event_id": None,
            "user": {"username": USER["username"], "role": USER["role"]}}
    assert agent_runtime._payload("messages", "q", USER, None, None, "s1") == {
        "messages": [{"role": "user", "content": "q"}],
        "stream": False,
        "session_id": "s1",
        "metadata": meta,
    }
    assert agent_runtime._payload("query", "q", USER, None, None, "s1") == {
        "query": "q", "session_id": "s1", "stream": False,
        "user": {"username": USER["username"], "role": USER["role"]},
    }
    assert agent_runtime._payload("studio", "q", USER, None, None, None) == {
        "query": "q", "files": [],
    }
    assert agent_runtime._payload("inputs", "q", USER, None, None, None) == {
        "inputs": {"query": "q"},
    }
    payload = agent_runtime._payload(
        "inputs", "q", USER, None, None, None,
        extra_inputs={"scope_ref": "ref", "scope_state": "confirmed",
                      "bogus": "drop", "business_run_id": M_RUN})
    assert payload["inputs"] == {
        "query": "q", "scope_ref": "ref", "scope_state": "confirmed",
        "business_run_id": M_RUN,
    }


def test_workflow_inputs_whitelisted(monkeypatch):
    _install_world(monkeypatch)
    scope = review_scope.resolve_scope(USER, run_id=M_RUN, event_ids=[M_EVENT])
    issued = review_scope.issue_scope_ref(USER, scope, request_ref="demo-001")
    inputs = review_scope.workflow_inputs(
        {**scope, "scope_ref": issued["scope_ref"]}, request_ref="demo-001")
    assert inputs["scope_ref"] == issued["scope_ref"]
    assert inputs["business_run_id"] == M_RUN
    assert inputs["release_id"] == M_RUN
    assert inputs["request_ref"] == "demo-001"
    assert set(inputs) <= agent_runtime.WORKFLOW_INPUT_KEYS


@pytest.fixture
def client(tmp_path, monkeypatch):
    _install_world(monkeypatch)
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    with TestClient(main.app) as c:
        assert c.post("/api/auth/demo-login", json={"username": "reviewer"}).is_success
        yield c


def test_scope_endpoint_and_chat_stream_consistency(client, monkeypatch):
    issued = client.post("/api/agent/scope", json={
        "run_id": M_RUN, "event_ids": [M_EVENT]})
    assert issued.status_code == 200, issued.text
    ref = issued.json()["scope_ref"]
    assert issued.json()["scope"]["business_run_id"] == M_RUN

    empty = client.post("/api/agent/scope", json={})
    assert empty.status_code == 400

    seen: list[dict] = []

    def fake_run(message, user, case_id=None, event_id=None, session_id=None,
                 counterfactual=None, runtime_mode=None, on_event=None,
                 scope_ref=None):
        seen.append({"scope_ref": scope_ref, "verified": agent_api.verified_scope(
            scope_ref, user)})
        return {"answer": "ok", "execution_env": "local", "thinking_steps": [],
                "degraded": False, "blocked": False, "session_id": session_id}

    monkeypatch.setattr(agent_api, "run_agent", fake_run)
    plain = client.post("/api/agent/chat", json={"message": "这次有多少条？",
                                                 "scope_ref": ref})
    assert plain.status_code == 200
    with client.stream("POST", "/api/agent/chat/stream", json={
            "message": "这次有多少条？", "scope_ref": ref}) as response:
        assert response.status_code == 200

    assert len(seen) == 2
    assert seen[0]["scope_ref"] == seen[1]["scope_ref"] == ref
    assert seen[0]["verified"]["run_id"] == M_RUN
    assert seen[0]["verified"]["release_id"] == M_RUN


# ------------------------ F02 入口级：澄清先于远端，拒绝零工具（2026-12-14）
def test_dialog_endpoint_clarifies_before_tools(client, monkeypatch):
    from app import cloud_dialog

    cloud_dialog._DRAFTS.clear()
    calls: list[tuple] = []
    monkeypatch.setattr(agent_tools, "call_tool",
                        lambda *a, **k: calls.append(a) or {"ok": False})
    first = client.post("/api/agent/dialog", json={
        "message": "这次哪些建议要重看？", "session_id": "http-s1",
        "request_ref": "HTTP-D01-1"})
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["action"] == "clarify_scope"
    assert body["tool_calls"] == []
    assert calls == []
    assert body.get("draft_id")
    stages = [item["stage"] for item in body["timeline"]]
    assert "scope_check" in stages and "tool_start" not in stages
    assert stages[-1] == "finish"
    # 同一草稿换会话使用：拒绝，不产生查询。
    other = client.post("/api/agent/dialog", json={
        "message": "全域。", "draft_id": body["draft_id"],
        "session_id": "http-s2"})
    assert other.status_code == 400
    assert "会话" in other.json()["detail"]
    assert calls == []


def test_chat_and_stream_clarify_without_runtime_call(client, monkeypatch):
    from app import agent_runtime

    calls: list[dict] = []

    def boom(*args, **kwargs):
        calls.append({"kwargs": kwargs})
        raise AssertionError("缺范围时不得调用云端 Runtime")

    monkeypatch.setattr(agent_runtime, "call_runtime", boom)
    plain = client.post("/api/agent/chat", json={
        "message": "这次哪些建议要重看？", "runtime_mode": "runtime"})
    assert plain.status_code == 200, plain.text
    body = plain.json()
    assert body["decision_gate"] == "need_clarify"
    assert body["tool_trace"] == []
    assert body["execution_env"] == "local_multi"
    assert calls == []

    with client.stream("POST", "/api/agent/chat/stream", json={
            "message": "这次哪些建议要重看？", "runtime_mode": "runtime"}) as event:
        assert event.status_code == 200
        payload = "".join(event.iter_text())
    assert "need_clarify" in payload
    assert calls == []
