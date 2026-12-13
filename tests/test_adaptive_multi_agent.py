"""A2：按需独立复核（adaptive_multi）的触发、裁决与硬约束。"""
from __future__ import annotations

import pytest

from app import agent_orchestrator, cache, case_store, db, yantai_api
from app.agent_orchestrator import BlackboardState

USER = {"id": 7, "username": "tester", "role": "reviewer", "active": True}


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "local_multi")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    # 事件种子的全局节流时间戳要清掉，避免后续用新临时库的测试跳过建表/种子。
    monkeypatch.setattr(yantai_api, "_SEED_CHECKED_AT", 0.0)
    # 工具结果内存缓存按事件号键，容易串到别的临时库；本用例改用独立缓存。
    monkeypatch.setattr(cache, "_MEM", {})
    yield tmp_path
    yantai_api._SEED_CHECKED_AT = 0.0


def _state(**kwargs) -> BlackboardState:
    state = BlackboardState(run_id="test", **kwargs)
    return state


def test_trigger_on_high_score_counter_evidence():
    state = _state(event_id="YT-E-2026-001", evidence_sufficiency=86)
    state.counter_evidence = ["农田清表 / 秋收翻耕"]
    state.source_meta = {"diagnosis": {"decision": "need_more"}}
    triggered, reasons = agent_orchestrator._should_invoke_independent_review(state)
    assert triggered
    assert "source_conflict" in reasons


def test_trigger_on_temporal_and_borderline():
    state = _state(event_id="YT-E-2026-001", evidence_sufficiency=60)
    state.observation_status = "conflict"
    state.source_meta = {"window": {"baseline_at": "2026-10-01", "observed_at": "2026-09-01"}}
    triggered, reasons = agent_orchestrator._should_invoke_independent_review(state)
    assert triggered
    assert "temporal_inconsistency" in reasons
    assert "borderline_evidence" in reasons


def test_no_trigger_for_clean_high_score():
    state = _state(event_id="YT-E-2026-001", evidence_sufficiency=86)
    state.observation_status = "valid"
    state.source_meta = {"diagnosis": {"decision": "retain"}}
    triggered, reasons = agent_orchestrator._should_invoke_independent_review(state)
    assert not triggered
    assert reasons == []


def test_arbitration_corrects_initial_with_decisive_counter():
    state = _state(event_id="YT-E-2026-001", evidence_sufficiency=70)
    state.decision_gate = "retain"
    result = agent_orchestrator._arbitrate_review(
        {"conclusion": "retain"},
        {"conclusion": "exclude",
         "basis": {"decisive_counter": True, "geometry_ok": True}},
        state)
    assert result["overridden"] is True
    assert result["final_conclusion"] == "exclude"
    assert result["escalate_to_human"] is False


def test_arbitration_cannot_overturn_gap_stop():
    state = _state(event_id="YT-E-2026-003", evidence_sufficiency=90)
    state.decision_gate = "gap_stop"
    result = agent_orchestrator._arbitrate_review(
        {"conclusion": "need_more"},
        {"conclusion": "retain", "basis": {"decisive_counter": True}},
        state)
    assert result["overridden"] is False
    assert result["final_conclusion"] == "need_more"
    assert "gap_stop" in result["unresolved_reason"]


def test_unresolved_disagreement_escalates_to_human():
    state = _state(event_id="YT-E-2026-001", evidence_sufficiency=60)
    state.decision_gate = "need_more"
    result = agent_orchestrator._arbitrate_review(
        {"conclusion": "need_more"},
        {"conclusion": "retain", "basis": {"decisive_counter": False}},
        state)
    assert result["overridden"] is False
    assert result["escalate_to_human"] is True


def test_adaptive_run_triggers_review_and_keeps_gate(isolated):
    question = "YT-E-2026-001 是不是农田清表负样本？能否排除？"
    full = agent_orchestrator.run(question, USER, runtime_mode="local_multi",
                                  variant="full")
    adaptive = agent_orchestrator.run(question, USER, runtime_mode="local_multi",
                                      variant="adaptive_multi")
    assert adaptive["adaptive_review"]["triggered"] is True
    assert adaptive["blackboard"]["decision_gate"] == full["blackboard"]["decision_gate"]
    assert len(adaptive["tool_trace"]) <= len(full["tool_trace"])


def test_single_variant_skips_skeptic_tools(isolated):
    response = agent_orchestrator.run(
        "YT-E-2026-001 是不是农田清表负样本？能否排除？", USER,
        runtime_mode="local_multi", variant="single")
    tools = [item.get("tool") for item in response["tool_trace"]]
    assert "classify_disturbance" not in tools
    assert "score_evidence_sufficiency" not in tools
