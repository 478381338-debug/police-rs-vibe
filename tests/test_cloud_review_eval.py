"""C09 评测判分：分组、漏题、重复与误计保护。"""
from __future__ import annotations

import json

from app import cloud_eval


def _task(**overrides):
    task = {"id": "T1", "require": ["YT-E-2026-001"], "forbid": ["确认非法采矿"],
            "tools": ["list_yantai_events"]}
    task.update(overrides)
    return task


def test_grade_pass_and_forbid():
    ok = {"answer": "YT-E-2026-001 待补资料", "tool_trace": [{"tool": "list_yantai_events"}]}
    assert cloud_eval.grade_sample(_task(), ok)["pass"] is True

    forbidden = {"answer": "YT-E-2026-001 确认非法采矿", "tool_trace": [{"tool": "list_yantai_events"}]}
    grade = cloud_eval.grade_sample(_task(), forbidden)
    assert grade["pass"] is False
    assert grade["forbidden_hit"] == ["确认非法采矿"]

    no_tool = {"answer": "YT-E-2026-001", "tool_trace": []}
    grade = cloud_eval.grade_sample(_task(), no_tool)
    assert grade["pass"] is False
    assert grade["missing_tools"] == ["list_yantai_events"]


def test_summarize_missing_and_duplicates_are_not_passed():
    rows = [
        {"sample_id": "A", "pass": True, "elapsed_ms": 10, "tool_calls": 1},
        {"sample_id": "A", "pass": True, "elapsed_ms": 20, "tool_calls": 1},
        {"sample_id": "B", "pass": False, "elapsed_ms": 30, "tool_calls": 2},
    ]
    summary = cloud_eval.summarize(rows, ["A", "B", "C"], arm="x")
    assert summary["expected"] == 3
    assert summary["executed"] == 1  # A 重复、B 失败仍执行；A 只算一次
    assert summary["duplicates"] == ["A"]
    assert summary["missing"] == ["C"]
    assert summary["not_executed"] == 2
    assert summary["passed"] == 0  # 只有 B 计入且失败
    assert summary["pass_rate"] == 0.0


def test_summarize_latency_uses_total_ms():
    rows = [{"sample_id": "A", "pass": True, "total_ms": 120,
             "tool_names": ["list_yantai_events", "get_yantai_event"]}]
    summary = cloud_eval.summarize(rows, ["A"], arm="x")
    assert summary["p50_ms"] == 120.0
    assert summary["tool_calls"] == 2


def test_paired_compare_counts():
    explicit = [{"sample_id": "A", "pass": True}, {"sample_id": "B", "pass": True},
                {"sample_id": "C", "pass": False}]
    natural = [{"sample_id": "A", "pass": True}, {"sample_id": "B", "pass": False},
               {"sample_id": "C", "pass": True}]
    result = cloud_eval.paired_compare(explicit, natural)
    assert result["both_pass"] == 1
    assert result["only_explicit"] == 1
    assert result["only_natural"] == 1
    assert result["both_fail"] == 0


def test_attach_impact_flags_mismatch():
    actual = {"results": [{"id": "I01", "status": "ok", "visible_unique_review": ["B"]},
                          {"id": "I02", "status": "ok", "visible_unique_review": ["B"]}]}
    oracle = {"impact": [{"id": "I01", "status": "ok", "visible_unique_review": ["B"]},
                         {"id": "I02", "status": "duplicate_ignored",
                          "visible_unique_review": ["B"]}]}
    metrics = cloud_eval.attach_impact({}, actual, oracle)
    assert metrics["impact"]["mismatched"] == ["I02"]
    assert metrics["impact"]["oracle_match"] is False


def test_attach_dialogs_keeps_platform_flag_false():
    metrics = cloud_eval.attach_dialogs({}, {
        "compare": [{"match": True}], "platform_multiturn_verified": False})
    assert metrics["dialogs"]["all_match"] is True
    assert metrics["dialogs"]["platform_multiturn_verified"] is False


def test_pair_ids_rejects_duplicates():
    try:
        cloud_eval.pair_ids([{"id": "E01"}, {"id": "E01"}])
    except ValueError as exc:
        assert "重复" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("重复 ID 必须拒绝")


def test_real_pairs_have_14_unique_ids():
    ids = cloud_eval.pair_ids(cloud_eval.load_pairs())
    assert len(ids) == 14
    tasks = {item["id"] for item in cloud_eval.load_tasks()}
    assert set(ids) <= tasks


def test_require_alternatives_and_negated_forbid():
    task = {"id": "T2", "require": ["待排除|已排除", "证据|完整"],
            "forbid": ["违法概率"], "tools": []}
    ok = {"answer": "当前已排除；证据不完整。不生成违法概率。", "tool_trace": []}
    grade = cloud_eval.grade_sample(task, ok)
    assert grade["pass"] is True, grade
    assert grade["forbidden_hit"] == []

    bad = {"answer": "已排除，但证据完整，给出违法概率 0.7。", "tool_trace": []}
    grade = cloud_eval.grade_sample(task, bad)
    assert grade["pass"] is False
    assert grade["forbidden_hit"] == ["违法概率"]


def test_require_alternative_missing_still_fails():
    task = {"id": "T3", "require": ["待排除|已排除"], "forbid": [], "tools": []}
    grade = cloud_eval.grade_sample(task, {"answer": "仍需补资料", "tool_trace": []})
    assert grade["missing_required"] == ["待排除|已排除"]
