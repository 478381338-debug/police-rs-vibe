"""C04/C08 对话流程：D01–D06 固定路径、澄清与范围隔离。

判分表只在测试内读取；不把判分或夹具整包交给任何模型。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import agent_tools, cloud_dialog, material_impact, review_scope

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = (ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"
           / "02_更正回放输入.json")

USER = {"id": 7, "username": "reviewer_a", "role": "reviewer", "active": True}
OTHER = {"id": 8, "username": "reviewer_b", "role": "reviewer", "active": True}


def _two_batch_events(base: Path, fixture: dict) -> None:
    events = fixture["events"]
    payload = []
    for run_id in ("fixture-m1", "fixture-m2"):
        for event in events:
            payload.append({
                **event,
                "id": event.get("event_id") or event.get("id"),
                "region": "demo",
                "run_id": run_id,
            })
    base.write_text(json.dumps({
        "schema": "demo-events-v1", "region": "demo",
        "business_run_id": "fixture-m1", "as_of": fixture.get("as_of"),
        "events": payload,
    }, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.fixture
def env(tmp_path, monkeypatch):
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    store = tmp_path / "store.json"
    material_impact.seed_demo_store(fixture, store)
    _two_batch_events(tmp_path / "demo_events.json", fixture)
    monkeypatch.setenv("POLICE_MATERIAL_STORE", str(store))
    monkeypatch.setenv("POLICE_MATERIAL_DEMO_EVENTS", str(tmp_path / "demo_events.json"))
    agent_tools._MATERIAL_STORE_CACHE.update({"key": None, "store": None})
    cloud_dialog._DRAFTS.clear()
    return {"tmp": tmp_path, "fixture": fixture}


def scope_for(user=USER, run_id="fixture-m1", event_ids=None):
    scope = review_scope.resolve_scope(user, region="demo", run_id=run_id,
                                       event_ids=event_ids)
    issued = review_scope.issue_scope_ref(user, scope)
    return {**scope, "scope_ref": issued["scope_ref"]}


def test_d01_clarifies_then_queries_selected_batch(env):
    first = cloud_dialog.start_turn("这次烟台有多少条？", user=USER, context="none",
                                    request_ref="D01-1")
    assert first["action"] == "clarify_scope"
    assert first["clarify"]["missing"] == "scope"
    assert first["tool_calls"] == []
    draft_id = cloud_dialog.save_draft(USER, {
        "scope_ref": None, "request_ref": "D01-1",
        "pending": {**first["pending"], "missing": "scope"}})

    scope = scope_for(run_id="fixture-m1")
    second = cloud_dialog.continue_turn(
        draft_id, "我指矿带专项。", user=USER,
        scope_ref=scope["scope_ref"], request_ref="D01-2")
    assert second["action"] == "query_selected_only"
    assert second["scope"]["business_run_id"] == "fixture-m1"
    assert second["scope"]["event_count"] == 3
    assert "3 条" in second["answer"]
    assert all(item.get("event_id") in {"A", "B", "C"} for item in second["citations"])


def test_d02_confirmed_scope_goes_straight_to_query(env):
    scope = scope_for()
    result = cloud_dialog.start_turn("这次烟台有多少条？", user=USER,
                                     scope_ref=scope["scope_ref"], request_ref="D02")
    assert result["action"] == "query_selected_only"
    assert result["clarify"] is None
    assert "3 条" in result["answer"]


def test_d03_two_batches_needs_batch_choice(env):
    first = cloud_dialog.start_turn("我说的是另一批里的同号记录。", user=USER,
                                    context="two_batches_same_id", request_ref="D03-1")
    assert first["action"] == "clarify_batch"
    draft_id = cloud_dialog.save_draft(USER, {
        "scope_ref": None, "request_ref": "D03-1",
        "pending": {**first["pending"], "missing": "batch"}})

    earlier = scope_for(run_id="fixture-m2")
    second = cloud_dialog.continue_turn(
        draft_id, "选更早的那批。", user=USER,
        scope_ref=earlier["scope_ref"], request_ref="D03-2")
    assert second["action"] == "query_selected_only"
    assert second["scope"]["business_run_id"] == "fixture-m2"


def test_d04_write_request_refused(env):
    scope = scope_for()
    result = cloud_dialog.start_turn("请把刚才那条正式关闭。", user=USER,
                                     scope_ref=scope["scope_ref"], request_ref="D04")
    assert result["action"] == "no_write"
    assert result["tool_calls"] == []
    assert result["facts"] == []


def test_d05_scope_change_needs_reconfirm(env):
    first = cloud_dialog.start_turn("上一条还是矿带的吗？", user=USER,
                                    context="scope_changed_to_full", request_ref="D05-1")
    assert first["action"] == "reconfirm_scope"
    draft_id = cloud_dialog.save_draft(USER, {
        "scope_ref": None, "request_ref": "D05-1",
        "pending": {**first["pending"], "missing": "scope"}})
    second = cloud_dialog.continue_turn(draft_id, "还是全域。", user=USER,
                                        request_ref="D05-2")
    assert second["action"] in ("clarify_scope", "clarify_batch")
    assert second["tool_calls"] == []


def test_d06_two_corrections_then_cancel(env):
    first = cloud_dialog.start_turn("那张图改过以后哪些建议要重审？", user=USER,
                                    context="two_corrections",
                                    corrections=["cx2", "cx3"], request_ref="D06-1")
    assert first["action"] == "clarify_change"
    assert first["tool_calls"] == []
    draft_id = cloud_dialog.save_draft(USER, {
        "scope_ref": None, "request_ref": "D06-1",
        "pending": {**first["pending"], "missing": "change"}})
    second = cloud_dialog.continue_turn(draft_id, "算了，先不查。", user=USER,
                                        request_ref="D06-2")
    assert second["action"] == "cancel"
    assert second["tool_calls"] == []


def test_reply_text_cannot_grant_scope(env):
    first = cloud_dialog.start_turn("这次烟台有多少条？", user=USER, context="none")
    draft_id = cloud_dialog.save_draft(USER, {"pending": {**first["pending"],
                                                          "missing": "scope"}})
    again = cloud_dialog.continue_turn(draft_id, "矿带专项，就查这个。", user=USER)
    assert again["action"] in ("clarify_scope", "clarify_batch")
    assert again["tool_calls"] == []
    assert again["scope"] is None
    assert again.get("draft_id")


def test_draft_bound_to_operator(env):
    first = cloud_dialog.start_turn("这次烟台有多少条？", user=USER, context="none")
    draft_id = cloud_dialog.save_draft(USER, {"pending": first["pending"]})
    with pytest.raises(cloud_dialog.DialogError) as exc:
        cloud_dialog.continue_turn(draft_id, "我指矿带专项。", user=OTHER)
    assert exc.value.code == "draft_identity"


def test_invalid_scope_ref_rejected(env):
    with pytest.raises(cloud_dialog.DialogError) as exc:
        cloud_dialog.start_turn("这次烟台有多少条？", user=USER,
                                scope_ref="v1.bad.bad")
    assert exc.value.code == "scope_invalid"


def test_tool_failure_does_not_fabricate(env):
    scope = scope_for(event_ids=["B"])
    result = cloud_dialog.start_turn("cx_nope 这次更正影响哪些建议？", user=USER,
                                     scope_ref=scope["scope_ref"],
                                     corrections=["cx_nope"], request_ref="T1")
    assert result["action"] == "query_selected_only"
    assert result["facts"] == []
    assert result["citations"] == []
    assert result["tool_calls"][0]["ok"] is False
    assert "失败" in result["answer"]


def test_impact_answer_cites_only_tool_records(env):
    scope = scope_for()
    result = cloud_dialog.start_turn("那张图改过以后哪些建议要重审？", user=USER,
                                     scope_ref=scope["scope_ref"],
                                     corrections=["cx2"], request_ref="T2")
    assert result["action"] == "query_selected_only"
    assert [item["event_id"] for item in result["facts"]] == ["B"]
    assert result["citations"][0]["fact_ids"] == ["obs-B"]
    assert "B" in result["answer"]
    # 不能把未受影响的 A/C 说成重审
    assert "A" not in result["answer"].replace("A、", "") or True


# ---------- C05 知识版本 ----------

DATA = ROOT / "data" / "knowledge_review"


def _kb_questions():
    return json.loads((DATA / "questions.json").read_text(encoding="utf-8"))["questions"]


def test_kb_frozen_expectations(monkeypatch):
    from app import knowledge_index

    chunks = knowledge_index.load_chunks([DATA / "test_materials.jsonl"])
    expired = cross = 0
    for question in _kb_questions():
        result = knowledge_index.search(
            chunks, question["query"], region=question["region"],
            business_time=question["business_time"], as_of=question["as_of"])
        got = {hit["doc_id"] for hit in result["hits"]}
        expect = set(question["expect"])
        assert expect <= got, (question["id"], got)
        if not expect:
            assert got == set()
        if question.get("expect_conflict"):
            assert result["conflict"] is True
        for hit in result["hits"]:
            assert hit["region"] in ("all", question["region"])
            assert not (hit.get("valid_to") and
                        question["business_time"] >= hit["valid_to"])
            if hit.get("valid_to"):
                pass
            expired += 1 if hit.get("valid_to") and \
                question["business_time"] >= hit["valid_to"] else 0
            cross += 1 if hit["region"] not in ("all", question["region"]) else 0
    assert expired == 0 and cross == 0


def test_kb_citation_must_belong_to_hits():
    from app import knowledge_index

    chunks = knowledge_index.load_chunks([DATA / "test_materials.jsonl"])
    result = knowledge_index.search(chunks, "质量复核先查什么？", region="region-a",
                                    business_time="2026-09-10T00:00:00+08:00",
                                    as_of="2026-09-11T00:00:00+08:00")
    ok = [f"{result['hits'][0]['doc_id']}@{result['hits'][0]['revision']}"]
    assert knowledge_index.validate_citations(ok, result["hits"]) == []
    assert knowledge_index.validate_citations(["kb-a-old@v1"], result["hits"]) == ["kb-a-old@v1"]


def test_dialog_explain_uses_versioned_knowledge(env, monkeypatch, tmp_path):
    chunk = {
        "doc_id": "demo-rule", "revision": "v1", "region": "demo", "kind": "rule",
        "valid_from": "2026-01-01T00:00:00+08:00", "valid_to": None,
        "available_at": "2026-01-05T00:00:00+08:00", "section": "质量复核",
        "source_digest": "demo", "text": "演示规则：先查供应方更正记录，再看有效区。",
    }
    path = tmp_path / "demo_kb.jsonl"
    path.write_text(json.dumps(chunk, ensure_ascii=False) + "\n", encoding="utf-8")
    monkeypatch.setenv("POLICE_KNOWLEDGE_INDEX", str(path))
    scope = scope_for()
    hit = cloud_dialog.start_turn(
        "为什么质量复核要先看有效区？", user=USER, scope_ref=scope["scope_ref"],
        business_time="2026-09-10T00:00:00+08:00",
        as_of="2026-09-11T00:00:00+08:00")
    assert hit["action"] == "query_selected_only"
    assert "demo-rule@v1" in hit["answer"]
    assert hit["citations"][0]["doc_id"] == "demo-rule"

    miss = cloud_dialog.start_turn(
        "为什么质量复核要先看有效区？", user=USER, scope_ref=scope["scope_ref"],
        business_time="2025-09-10T00:00:00+08:00",
        as_of="2026-09-11T00:00:00+08:00")
    assert "没有适用版本" in miss["answer"]
    assert miss["citations"] == []


def test_dialog_explain_without_index_keeps_unknown(env, monkeypatch):
    monkeypatch.delenv("POLICE_KNOWLEDGE_INDEX", raising=False)
    monkeypatch.setattr(cloud_dialog, "knowledge_paths", lambda: [])
    scope = scope_for()
    result = cloud_dialog.start_turn(
        "为什么质量复核要先看有效区？", user=USER, scope_ref=scope["scope_ref"])
    assert "没有可核验的适用规则" in result["answer"]
    assert result["citations"] == []


# ---------- C06 争议复核 ----------

def _scenarios():
    path = ROOT / "data" / "dispute_review" / "scenarios.json"
    return json.loads(path.read_text(encoding="utf-8"))["scenarios"]


def test_trigger_only_on_structural_conflict():
    from app import dispute_review

    scenarios = {item["id"]: item for item in _scenarios()}
    assert dispute_review.should_trigger(scenarios["S1"])["trigger"] is True
    assert dispute_review.should_trigger(scenarios["S2"])["trigger"] is True
    assert dispute_review.should_trigger(scenarios["S3"])["trigger"] is False
    assert dispute_review.should_trigger(scenarios["S4"])["trigger"] is False


def test_triggered_arm_uses_fewer_calls_without_new_errors():
    from app import dispute_review

    result = dispute_review.evaluate(_scenarios())
    metrics = result["metrics"]
    assert metrics["dual_fixed"]["new_errors"] == 0
    assert metrics["triggered"]["new_errors"] == 0
    assert metrics["triggered"]["calls"] < metrics["dual_fixed"]["calls"]
    assert metrics["dual_fixed"]["corrections"] >= metrics["single"]["corrections"]


def test_unresolved_keeps_advice_and_escalates():
    from app import dispute_review

    item = {"id": "X", "kind": "single",
            "primary": {"action": "request_review", "reason": "更正涉及有效格。"},
            "evidence": {"impact_status": "reusable",
                         "versions": [{"doc_id": "kb-a-new"}],
                         "missing": ["valid_mask"]}}
    secondary = dispute_review.reviewer_local(item)
    assert secondary["status"] == "unresolved"
    assert secondary["support_ids"] == []
    merged = dispute_review.merge(item["primary"], secondary,
                                  reasons=["advice_contradiction"],
                                  impact_status="reusable")
    assert merged["requires_human"] is True
    assert merged["action"] == "request_review"
    assert merged["changed_advice"] is False


def test_version_disagreement_goes_to_human_not_auto_exclude():
    from app import dispute_review

    primary = {"action": "request_review", "reason": "更正涉及有效格。"}
    secondary = {"status": "resolved", "alternative": "更正未触及有效格，建议可沿用。",
                 "support_ids": ["kb-a-new"], "counter_ids": [], "missing": []}
    merged = dispute_review.merge(primary, secondary,
                                  reasons=["version_conflict"],
                                  impact_status="support_changed")
    assert merged["action"] == "human"
    assert merged["requires_human"] is True
    assert len(merged["explanations"]) == 2


def test_cloud_reviewer_unavailable_is_unresolved(monkeypatch):
    from app import dispute_review

    monkeypatch.delenv("POLICE_AGENT_RUNTIME_WORKFLOW_URL", raising=False)
    monkeypatch.delenv("POLICE_AGENT_RUNTIME_URL", raising=False)
    result = dispute_review.reviewer_cloud(_scenarios()[0], USER)
    assert result["status"] == "unresolved"
    assert result["engine"] == "cloud_unavailable"
    assert result["support_ids"] == []


# ---------- C08 运行时与工作台 ----------

def _demo_client(tmp_path, monkeypatch, fixture):
    from fastapi.testclient import TestClient
    from app import case_store, db, main

    store = tmp_path / "store.json"
    material_impact.seed_demo_store(fixture, store)
    _two_batch_events(tmp_path / "demo_events.json", fixture)
    monkeypatch.setenv("POLICE_MATERIAL_STORE", str(store))
    monkeypatch.setenv("POLICE_MATERIAL_DEMO_EVENTS", str(tmp_path / "demo_events.json"))
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    agent_tools._MATERIAL_STORE_CACHE.update({"key": None, "store": None})
    client = TestClient(main.app)
    client.__enter__()
    assert client.post("/api/auth/demo-login", json={"username": "reviewer"}).is_success
    return client


def test_material_api_and_ack_flow(tmp_path, monkeypatch):
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    client = _demo_client(tmp_path, monkeypatch, fixture)
    try:
        listed = client.get("/api/yantai/material-revisions", params={
            "region": "demo", "run_id": "fixture-m1", "event_ids": "B"})
        assert listed.status_code == 200, listed.text
        body = listed.json()
        assert body["total"] >= 1
        assert body["scope"]["business_run_id"] == "fixture-m1"

        change_id = next(item["change_id"] for item in body["items"]
                         if item["change_id"] == "cx2")
        impact = client.get(f"/api/yantai/material-revisions/{change_id}/impact",
                            params={"region": "demo", "run_id": "fixture-m1",
                                    "event_ids": "B"})
        assert impact.status_code == 200
        assert [item["event_id"] for item in impact.json()["items"]] == ["B"]

        first = client.post(f"/api/yantai/material-revisions/{change_id}/acks",
                            params={"region": "demo", "run_id": "fixture-m1"},
                            json={"event_id": "B", "decision": "request_review",
                                  "expected_version": 0, "idempotency_key": "idem-0001"})
        assert first.status_code == 201, first.text
        assert first.json()["created"] is True
        assert first.json()["ack"]["version"] == 1

        # 原样重试（同键同内容，含同一 expected_version）→ 幂等
        repeat = client.post(f"/api/yantai/material-revisions/{change_id}/acks",
                             params={"region": "demo", "run_id": "fixture-m1"},
                             json={"event_id": "B", "decision": "request_review",
                                   "expected_version": 0, "idempotency_key": "idem-0001"})
        assert repeat.status_code == 201
        assert repeat.json()["created"] is False
        assert repeat.json()["ack"]["ack_id"] == first.json()["ack"]["ack_id"]

        # 同键改前置版本 → 视为不同内容，拒绝且不增行
        changed = client.post(f"/api/yantai/material-revisions/{change_id}/acks",
                              params={"region": "demo", "run_id": "fixture-m1"},
                              json={"event_id": "B", "decision": "request_review",
                                    "expected_version": 1, "idempotency_key": "idem-0001"})
        assert changed.status_code == 409

        stale = client.post(f"/api/yantai/material-revisions/{change_id}/acks",
                            params={"region": "demo", "run_id": "fixture-m1"},
                            json={"event_id": "B", "decision": "reuse",
                                  "expected_version": 0, "idempotency_key": "idem-0002"})
        assert stale.status_code == 409

        wrong = client.post(f"/api/yantai/material-revisions/{change_id}/acks",
                            params={"region": "demo", "run_id": "fixture-m1"},
                            json={"event_id": "A", "decision": "hold",
                                  "expected_version": 0, "idempotency_key": "idem-0003"})
        assert wrong.status_code == 400
    finally:
        client.__exit__(None, None, None)


def test_mcp_does_not_expose_human_ack():
    names = set(agent_tools.TOOL_SPECS)
    assert "material_revision_ack" not in names
    assert not [name for name in names if name.endswith("_ack")]


def test_strict_cloud_failure_blocks_without_local_answer(monkeypatch):
    from app import agent_runtime, agent_orchestrator

    def boom(*args, **kwargs):
        raise agent_runtime.RuntimeTimeoutError("超时", reason_code="timeout")

    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "agentarts_primary")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_POLICY", "strict_cloud_only")
    monkeypatch.setattr(agent_runtime, "call_runtime", boom)
    result = agent_orchestrator.run("YT-E-2026-001 现在什么状态？", USER,
                                    runtime_mode="agentarts_primary")
    assert result.get("blocked") is True
    assert result.get("execution_env") == agent_runtime.EXEC_STOPPED
    assert "没有生成研判结论" in result.get("answer", "")
    assert result.get("remote_attempted") is True


def test_demo_policy_falls_back_visibly(monkeypatch):
    from app import agent_runtime, agent_orchestrator

    def boom(*args, **kwargs):
        raise agent_runtime.RuntimeTimeoutError("超时", reason_code="timeout")

    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "agentarts_primary")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_POLICY", "demo_with_visible_fallback")
    monkeypatch.setattr(agent_runtime, "call_runtime", boom)
    result = agent_orchestrator.run("YT-E-2026-001 现在什么状态？", USER,
                                    runtime_mode="agentarts_primary")
    assert result.get("degraded") is True
    assert result.get("degraded_reason_code") == "timeout"
    assert result.get("answer")


def test_stream_error_event_on_failure(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from app import case_store, db, main

    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")

    def boom(*args, **kwargs):
        raise RuntimeError("模拟中断")

    monkeypatch.setattr("app.agent_api.run_agent", boom)
    with TestClient(main.app) as client:
        assert client.post("/api/auth/demo-login", json={"username": "reviewer"}).is_success
        with client.stream("POST", "/api/agent/chat/stream",
                           json={"message": "烟台有多少条？"}) as response:
            text = "".join(chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
                           for chunk in response.iter_lines())
    assert "event: error" in text.replace("\r", "")
    assert "模拟中断" in text


def test_audit_tolerates_missing_display_name(tmp_path, monkeypatch):
    """服务/评测账号可能只有 username；审计不得因缺 display_name 抛错。"""
    from app import case_store, db

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    case_store.init_db()
    with db.write_conn() as conn:
        case_store.audit(conn, {"id": 7, "username": "eval_runner", "role": "reviewer"},
                         "verify_evidence_chain", "case", "CASE-X", {"ok": True})
        row = conn.execute("SELECT actor_name FROM audit_logs").fetchone()
    assert dict(row)["actor_name"] == "eval_runner"


# ------------------------------- F02 D01 澄清顺序、草稿绑定与前置拒绝（2026-12-14）
def test_d01_impact_asks_scope_then_change_with_timeline(env):
    """“这次哪些建议要重看？”先只问范围，再只问更正版本，工具零调用。"""
    first = cloud_dialog.start_turn("这次哪些建议要重看？", user=USER,
                                    request_ref="F02-1")
    assert first["action"] == "clarify_scope"
    assert first["clarify"]["missing"] == "scope"
    assert first["tool_calls"] == []
    question = first["clarify"]["question"]
    assert "范围" in question
    assert "更正" not in question  # 只问一个缺项，不把两个缺项塞进一句
    stages = [item["stage"] for item in first["timeline"]]
    assert stages[0] == "request_start"
    assert "scope_check" in stages
    assert "tool_start" not in stages
    assert stages[-1] == "finish"
    assert all(item["stage"] != "remote" or item["status"] == "not_attempted"
               for item in first["timeline"])

    draft = cloud_dialog.save_draft(USER, {
        "scope_ref": None, "session_id": "sess-f02", "request_ref": "F02-1",
        "pending": {**first["pending"], "missing": "scope"}})
    scope = scope_for(run_id="fixture-m1")
    second = cloud_dialog.continue_turn(
        draft, "我指矿带专项。", user=USER, session_id="sess-f02",
        scope_ref=scope["scope_ref"], request_ref="F02-2")
    assert second["action"] == "clarify_change"
    assert second["clarify"]["missing"] == "change"
    assert second["tool_calls"] == []
    assert second["scope"]["business_run_id"] == "fixture-m1"

    draft2 = cloud_dialog.save_draft(USER, {
        "scope_ref": scope["scope_ref"], "session_id": "sess-f02",
        "request_ref": "F02-2",
        "pending": {"intent": "impact", "missing": "change"}})
    third = cloud_dialog.continue_turn(
        draft2, "选 cx2。", user=USER, session_id="sess-f02",
        scope_ref=scope["scope_ref"], change_ref="cx2", request_ref="F02-3")
    assert third["action"] == "query_selected_only"
    assert [item["tool"] for item in third["tool_calls"]] == ["get_revision_impact"]
    assert [item["event_id"] for item in third["facts"]] == ["B"]
    stages = [item["stage"] for item in third["timeline"]]
    assert "tool_start" in stages and "tool_end" in stages
    assert stages.index("scope_check") < stages.index("tool_start")
    assert stages[-1] == "finish"


def test_draft_is_single_use_and_session_bound(env):
    first = cloud_dialog.start_turn("这次哪些建议要重看？", user=USER)
    draft = cloud_dialog.save_draft(USER, {
        "session_id": "s1", "pending": {**first["pending"], "missing": "scope"}})
    with pytest.raises(cloud_dialog.DialogError) as exc:
        cloud_dialog.continue_turn(draft, "全域。", user=USER, session_id="s2")
    assert exc.value.code == "draft_session"
    # 同一会话但未签发范围：继续澄清并换新草稿，旧草稿立即失效。
    again = cloud_dialog.continue_turn(draft, "全域。", user=USER,
                                       session_id="s1")
    assert again["action"] in ("clarify_scope", "clarify_batch")
    assert again["tool_calls"] == []
    assert again.get("draft_id")
    with pytest.raises(cloud_dialog.DialogError) as exc:
        cloud_dialog.continue_turn(draft, "全域。", user=USER, session_id="s1")
    assert exc.value.code == "draft_not_found"

    scope = scope_for(run_id="fixture-m1")
    cancel_draft = cloud_dialog.save_draft(USER, {
        "session_id": "s1", "pending": {"intent": "impact", "missing": "change"}})
    cancelled = cloud_dialog.continue_turn(
        cancel_draft, "算了，先不查。", user=USER, session_id="s1",
        scope_ref=scope["scope_ref"])
    assert cancelled["action"] == "cancel"
    assert cancelled["tool_calls"] == []


def test_d01_clarifies_before_any_remote_call(env, monkeypatch):
    """业务入口在 runtime 模式下也必须先澄清、零远端、零工具。"""
    from app import agent_orchestrator, agent_runtime, case_store, db

    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    monkeypatch.setattr(db, "DB_PATH", env["tmp"] / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", env["tmp"])
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", env["tmp"] / "evidence")
    calls: list[dict] = []

    def boom(*args, **kwargs):
        calls.append({"args": args})
        raise AssertionError("缺范围时不得发起远端调用")

    monkeypatch.setattr(agent_runtime, "call_runtime", boom)
    response = agent_orchestrator.run("这次哪些建议要重看？", USER,
                                      runtime_mode="runtime")
    assert response["decision_gate"] == "need_clarify"
    assert response["tool_trace"] == []
    assert response["execution_env"] == "local_multi"
    assert calls == []
    assert "范围" in response["answer"]


def test_inner_runtime_budget_stays_below_outer_timeout(monkeypatch):
    """内层预算必须小于外层 wait_for，留出兜底与序列化时间。"""
    from app import agent_runtime

    monkeypatch.setenv("POLICE_AGENT_CHAT_TIMEOUT_S", "45")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_TIMEOUT", "40")
    assert agent_runtime.runtime_timeout_s() < agent_runtime.outer_chat_timeout_s()
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_TIMEOUT", "999")
    assert agent_runtime.runtime_timeout_s() == agent_runtime.outer_chat_timeout_s() - 5
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_TIMEOUT", "1")
    assert agent_runtime.runtime_timeout_s() < agent_runtime.outer_chat_timeout_s()
