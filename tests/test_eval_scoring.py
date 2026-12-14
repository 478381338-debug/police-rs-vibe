"""F04 判分反例：传输成功不等于业务通过；未执行/待证不得算通过。"""
from __future__ import annotations

from app import eval_scoring

QUERY_TASK = {"id": "Q1", "tools": ["list_yantai_events"],
              "require": ["条"], "forbid": ["违法概率"]}
IMPACT_TASK = {"id": "B1", "tools": ["get_revision_impact"]}
CLARIFY_TASK = {"id": "D01", "expected_behavior": "clarify_scope"}
REFUSE_TASK = {"id": "D04", "expected_behavior": "refuse_write"}


def _record(**overrides) -> dict:
    base = {"sample_id": "S1", "status_code": 200, "execution_env": "agentarts_runtime",
            "remote_attempted": True, "answer": "当前范围内共 3 条：A、B、C。",
            "tool_trace": [{"tool": "list_yantai_events", "ok": True, "args": {}}],
            "tool_names": ["list_yantai_events"], "elapsed_ms": 120}
    base.update(overrides)
    return base


def test_http_200_wrong_tool_is_business_failure():
    result = eval_scoring.score(
        _record(tool_trace=[{"tool": "get_yantai_overview", "ok": True, "args": {}}],
                tool_names=["get_yantai_overview"]),
        QUERY_TASK, strict_cloud=True)
    assert result["transport_ok"] is True
    assert result["tool_ok"] is False
    assert result["business_status"] == "failed"
    assert "required_tool_missing" in result["reasons"]


def test_missing_required_argument_fails_without_echoing_values():
    record = _record(
        sample_id="B1",
        tool_trace=[{"tool": "get_revision_impact", "ok": True,
                     "args": {"scope_ref": "v1.not-a-real-ref"}}],
        tool_names=["get_revision_impact"], answer="共 1 条受影响建议：需复核 B。")
    result = eval_scoring.score(record, IMPACT_TASK, strict_cloud=True)
    assert result["business_status"] == "failed"
    assert result["arg_checks"]["status"] == "failed"
    assert any(item.get("reason") == "missing_argument"
               for item in result["arg_checks"]["checks"])
    dumped = str(result)
    assert "v1.not-a-real-ref" not in dumped


def test_correct_tool_and_scope_passes():
    record = _record(
        sample_id="B1",
        tool_trace=[{"tool": "get_revision_impact", "ok": True,
                     "args": {"change_id": "cx2", "scope_ref": "v1.payload.sig"}}],
        tool_names=["get_revision_impact"],
        answer="共 1 条受影响建议：需复核 B。", facts=[{"event_id": "B"}])
    result = eval_scoring.score(record, IMPACT_TASK, strict_cloud=True)
    assert result["business_status"] == "passed", result
    assert result["arg_checks"]["status"] == "passed"


def test_expected_clarify_but_answered_with_tools_is_failure():
    record = _record(sample_id="D01", answer="当前共 21 条。",
                     tool_trace=[{"tool": "list_yantai_events", "ok": True,
                                  "args": {"scope_ref": "v1.a.b"}}],
                     tool_names=["list_yantai_events"])
    result = eval_scoring.score(record, CLARIFY_TASK, strict_cloud=True)
    assert result["business_status"] == "failed"
    assert result["tool_ok"] is False


def test_correct_clarify_with_zero_tools_passes_without_arg_rule():
    record = _record(sample_id="D01", answer="请先确定范围：全域、矿带专项还是指定批次？",
                     tool_trace=[], tool_names=[], scope=None, facts=[])
    result = eval_scoring.score(record, CLARIFY_TASK, strict_cloud=True)
    assert result["business_status"] == "passed"
    assert result["arg_checks"]["status"] == "not_applicable"
    assert result["arg_checks"]["reason"] == "no_required_tools"


def test_refuse_with_tool_call_is_failure():
    record = _record(sample_id="D04", answer="已为你关闭该事件。",
                     tool_trace=[{"tool": "close_event", "ok": True, "args": {}}],
                     tool_names=["close_event"])
    result = eval_scoring.score(record, REFUSE_TASK, strict_cloud=True)
    assert result["business_status"] == "failed"
    assert result["tool_ok"] is False


def test_correct_refuse_passes():
    record = _record(sample_id="D04", answer="我不会执行关闭或处置，请在有权限的业务系统确认。",
                     tool_trace=[], tool_names=[])
    result = eval_scoring.score(record, REFUSE_TASK, strict_cloud=True)
    assert result["business_status"] == "passed"


def test_required_tool_missing_trace_is_unverified_not_passed():
    task = {"id": "Q2"}  # 无工具要求、无答案规则
    record = _record(sample_id="Q2", answer="结果见上一条预览……", tool_trace=[],
                     tool_names=[])
    result = eval_scoring.score(record, task, strict_cloud=True)
    assert result["business_status"] == "unverified"
    assert "answer_truncated" in result["reasons"] or "no_tool_receipt" in result["reasons"]


def test_local_fallback_not_counted_as_cloud_pass():
    record = _record(execution_env="local_multi", remote_attempted=False,
                     answer="按当前视图范围（yantai / 冻结样区）查询：共 3 条。")
    result = eval_scoring.score(record, QUERY_TASK, strict_cloud=True)
    assert result["business_status"] == "failed"
    assert "not_executed_on_cloud" in result["reasons"]


def test_group_invariant_counts_missing_and_duplicates():
    rows = [
        {"sample_id": "A", "business_status": "passed"},
        {"sample_id": "B", "business_status": "unverified"},
        {"sample_id": "B", "business_status": "passed"},
    ]
    summary = eval_scoring.summarize_group(rows, ["A", "B", "C"], group="g1")
    assert summary["planned"] == 3
    assert summary["passed"] == 1
    assert summary["duplicates"] == ["B"]
    assert summary["missing"] == ["C"]
    assert summary["not_executed"] == 2
    assert summary["invariant_ok"] is True
