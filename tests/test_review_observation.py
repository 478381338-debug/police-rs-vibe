"""T04/C11–C13：Trace 强关联与观测状态。

只验证契约与判定规则，不发真实网络请求。
"""
from __future__ import annotations

import json

from app import agentarts_observation as obs


def _trace(trace_id: str, marker: str | None = None) -> dict:
    spans = [{"span_id": "s1", "span_type": "tool", "name": "review_revision_facts",
              "input": {"request_ref": marker} if marker else {}, "output": {}}]
    return {"trace_id": trace_id, "span_list": spans}


def test_unique_platform_trace_id_is_linked():
    result = obs.match_trace(
        attempt={"request_ref": "req-1", "receipt_id": "rcpt-1"},
        candidates=[_trace("t-1"), _trace("t-2")],
        platform_trace_id="t-2")
    assert result["link_status"] == obs.LINKED
    assert result["trace_id"] == "t-2"
    assert result["method"] == "platform_trace_id"


def test_same_marker_in_two_traces_is_ambiguous():
    result = obs.match_trace(
        attempt={"request_ref": "req-1", "receipt_id": "rcpt-1"},
        candidates=[_trace("t-1", "req-1"), _trace("t-2", "req-1")])
    assert result["link_status"] == obs.AMBIGUOUS
    assert sorted(result["candidates"]) == ["t-1", "t-2"]


def test_single_candidate_without_marker_is_unverified():
    result = obs.match_trace(
        attempt={"request_ref": "req-1", "receipt_id": "rcpt-1"},
        candidates=[_trace("t-1")])
    assert result["link_status"] == obs.UNVERIFIED
    assert result["method"] == "single_candidate_no_marker"


def test_marker_missing_becomes_mismatch():
    conflicts = obs.verify_fields(
        trace={"trace_id": "t-1", "span_list": [{"name": "review_revision_facts"}]},
        attempt={"request_ref": "req-9", "receipt_id": "rcpt-9"},
        expected_tools=["review_revision_facts"])
    assert "marker_missing:req-9" in conflicts
    assert not any(item.startswith("tool_missing") for item in conflicts)


def test_public_view_hides_full_trace_id():
    view = obs.public_view({"link_status": obs.LINKED,
                            "trace_id": "abcdef1234567890",
                            "span_summary": [{"span_id": "s1"}]})
    assert view["trace_alias"] == "abcdef12…"
    assert "abcdef1234567890" not in json.dumps(view, ensure_ascii=False)


def test_unconfigured_does_not_query(monkeypatch):
    monkeypatch.delenv("POLICE_AGENTARTS_OBS_URL", raising=False)
    link = obs.link_attempt(attempt={"request_ref": "req-1"}, resource_id="app-1")
    assert link["link_status"] == obs.CONFIGURED_STATUS
    assert "未配置" in link["reason"]


def test_link_attempt_links_with_unique_marker(monkeypatch):
    monkeypatch.setenv("POLICE_AGENTARTS_OBS_URL", "https://obs.example/api")
    monkeypatch.setattr(obs, "_headers", lambda body, url: {})

    def fake_list(**kwargs):
        return {"trace_list": [_trace("t-1", "req-1"), _trace("t-2")]}

    def fake_show(trace_id):
        assert trace_id == "t-1"
        return _trace("t-1", "req-1")

    monkeypatch.setattr(obs, "list_traces", fake_list)
    monkeypatch.setattr(obs, "show_trace", fake_show)
    link = obs.link_attempt(attempt={"request_ref": "req-1",
                                     "receipt_id": "rcpt-1",
                                     "started_ms": 1, "ended_ms": 2},
                            resource_id="app-1",
                            expected_tools=["review_revision_facts"])
    assert link["link_status"] == obs.LINKED
    assert link["trace_id"] == "t-1"
    assert link["span_summary"][0]["name"] == "review_revision_facts"


def test_link_attempt_conflict_is_mismatch(monkeypatch):
    monkeypatch.setenv("POLICE_AGENTARTS_OBS_URL", "https://obs.example/api")
    monkeypatch.setattr(obs, "_headers", lambda body, url: {})
    monkeypatch.setattr(obs, "list_traces",
                        lambda **kwargs: {"trace_list": [_trace("t-1", "req-1")]})
    monkeypatch.setattr(obs, "show_trace", lambda trace_id: _trace("t-1"))
    link = obs.link_attempt(attempt={"request_ref": "req-1", "receipt_id": "rcpt-1",
                                     "started_ms": 1, "ended_ms": 2},
                            resource_id="app-1")
    assert link["link_status"] == obs.MISMATCH
    assert "marker_missing:req-1" in link["conflicts"]


def test_http_error_is_unverified_not_success(monkeypatch):
    monkeypatch.setenv("POLICE_AGENTARTS_OBS_URL", "https://obs.example/api")
    monkeypatch.setattr(obs, "_headers", lambda body, url: {})

    def boom(**kwargs):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(obs, "list_traces", boom)
    link = obs.link_attempt(attempt={"request_ref": "req-1"}, resource_id="app-1")
    assert link["link_status"] == obs.UNVERIFIED
    assert link["reason"] == "RuntimeError"


def test_manual_console_check_is_marked(monkeypatch):
    monkeypatch.setenv("POLICE_AGENTARTS_OBS_URL", "https://obs.example/api")
    link = obs.link_attempt(attempt={"request_ref": "req-1"}, resource_id="app-1",
                            manual={"trace_id": "t-9", "operator": "reviewer",
                                    "checked_fields": ["request_ref", "tool"]})
    assert link["link_status"] == obs.MANUAL
    assert link["method"] == "console_manual_check"
