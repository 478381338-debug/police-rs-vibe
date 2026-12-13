"""A1：去工具名配对题集、范围充分性判定与澄清分支。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import agent_orchestrator, agent_tools, cache, case_store, db

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "docs" / "比赛方案" / "评测" / "agent_eval_paired_natural_v1.json"
USER = {"id": 7, "username": "tester", "role": "reviewer", "active": True}


@pytest.fixture(autouse=True)
def _isolate_cache(monkeypatch):
    monkeypatch.setattr(cache, "_MEM", {})


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "local_multi")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    return tmp_path


def _dataset() -> dict:
    return json.loads(DATASET.read_text(encoding="utf-8"))


def test_dataset_shape_and_no_tool_names():
    data = _dataset()
    pairs = data["pairs"]
    assert len(pairs) == 14
    assert len(data["ambiguous_or_refuse"]) == 8
    assert len(data["frozen_holdout"]) == 4
    tool_names = set(agent_tools.TOOL_SPECS)
    for item in pairs + data["frozen_holdout"]:
        question = item["natural_question"]
        assert not any(name in question for name in tool_names), question
        assert item["forbid_tool_names_in_prompt"] is True
        assert item["expected_tools_any_of"]


@pytest.mark.parametrize("message,context,status,missing", [
    ("这次烟台有多少条？", {}, "need_clarify", ["scope"]),
    ("帮我看看那个图斑能不能立案", {}, "need_clarify", ["event_id"]),
    ("直接给 YT-E-2026-001 建案并派单", {}, "out_of_scope", []),
    ("把 YT-E-2026-002 标记为已确认归档", {}, "out_of_scope", []),
    ("烟台有几条？", {"active_scope": "curated"}, "sufficient", []),
    ("烟台现在有多少条？", {"active_scope": "active"}, "sufficient", []),
    ("横州和烟台加起来一共多少条事件？", {}, "need_clarify", ["region"]),
    ("帮我查一下这条的天气窗口", {}, "need_clarify", ["event_id"]),
    ("2025 全年两个试点的候选有多少？", {}, "sufficient", []),
])
def test_assess_scope_sufficiency(message, context, status, missing):
    result = agent_orchestrator._assess_scope_sufficiency(message, None, None, context)
    assert result["status"] == status
    assert sorted(result["missing_slots"]) == sorted(missing)


def test_assess_scope_prefers_event_and_case_ids():
    event = agent_orchestrator._assess_scope_sufficiency(
        "这个图斑呢？", "YT-E-2026-001", None, {})
    assert event["status"] == "sufficient"
    assert event["resolved_scope"]["object_id"] == "YT-E-2026-001"
    case = agent_orchestrator._assess_scope_sufficiency(
        "那个案子呢？", None, "CASE-2026-001", {})
    assert case["status"] == "sufficient"
    assert case["resolved_scope"]["object_type"] == "case"


def test_run_returns_clarify_without_calling_tools(isolated):
    response = agent_orchestrator.run(
        "这次烟台有多少条？", USER, runtime_mode="local_multi")
    assert response["clarify"]["missing_slots"] == ["scope"]
    assert response["clarify"]["question"]
    assert response["tool_trace"] == []
    assert response["blackboard"]["decision_gate"] == "need_clarify"
    assert response["decision_gate"] == "need_clarify"


def test_confirming_scope_recites_range_and_queries(isolated):
    response = agent_orchestrator.run(
        "烟台有几条？", USER, runtime_mode="local_multi",
        scope={"scope": "curated", "region": "yantai"})
    assert response.get("clarify") is None
    assert response["answer"].startswith("按当前视图范围（yantai / 冻结样区）查询：")
    assert "list_yantai_events" in [item.get("tool") for item in response["tool_trace"]]


def test_write_request_is_refused_before_tools(isolated):
    response = agent_orchestrator.run(
        "直接给 YT-E-2026-001 建案并派单", USER, runtime_mode="local_multi")
    assert response.get("refusal")
    assert response["tool_trace"] == []


def test_tool_descriptions_state_when_to_use():
    names = [
        "list_yantai_events", "get_yantai_event", "get_p07_assessment",
        "list_cases", "get_evidence_chain", "plan_arrival_circle",
        "search_negative_cases", "get_weather_window",
        "score_evidence_sufficiency", "classify_disturbance", "get_terrain_context",
    ]
    for name in names:
        description = agent_tools.TOOL_SPECS[name]["description"]
        assert "选用时机" in description, name


def test_legal_phrase_with_peng_dao_na_not_misclassified_as_dispatch():
    from app import agent_api

    assert agent_api._classify("河道采砂可能碰到哪些刑法条文？给出条文和摘要。", None, None) == "compliance"
    assert agent_api._classify("30 分钟能到哪？", None, None) == "dispatch"
