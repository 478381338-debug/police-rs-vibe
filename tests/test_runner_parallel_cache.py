"""A3：只读工具并行批调用与会话级缓存。"""
from __future__ import annotations

import time

import pytest

from app import agent_orchestrator, agent_tools, cache, case_store, db
from app.agent_orchestrator import BlackboardState

USER = {"id": 7, "username": "tester", "role": "reviewer", "active": True}


@pytest.fixture(autouse=True)
def isolate_cache(monkeypatch):
    monkeypatch.setattr(cache, "_MEM", {})


@pytest.fixture(autouse=True)
def clear_read_cache():
    agent_orchestrator._READ_CACHE.clear()
    yield
    agent_orchestrator._READ_CACHE.clear()


def _state() -> BlackboardState:
    return BlackboardState(run_id="test")


def test_repeat_call_hits_cache(monkeypatch):
    calls: list[tuple] = []

    def fake(name, args, user):
        calls.append((name, args, user.get("role")))
        return {"ok": True, "tool": name, "args": args,
                "data": {"n": len(calls)}, "elapsed_ms": 5}

    monkeypatch.setattr(agent_tools, "call_tool", fake)
    state = _state()
    runner = agent_orchestrator._Runner(USER, state)
    first = runner.call("skeptic", "classify_disturbance", {"event_id": "YT-E-2026-001"})
    second = runner.call("skeptic", "classify_disturbance", {"event_id": "YT-E-2026-001"})
    assert first["data"]["n"] == 1
    assert second.get("cached_in_turn") is True
    assert len(calls) == 1
    assert state.tool_cache_hits == 1


def test_role_change_invalidates_cache(monkeypatch):
    calls: list[str] = []

    def fake(name, args, user):
        calls.append(user.get("role"))
        return {"ok": True, "tool": name, "data": {}, "elapsed_ms": 1}

    monkeypatch.setattr(agent_tools, "call_tool", fake)
    args = {"event_id": "YT-E-2026-001"}
    agent_orchestrator._Runner(USER, _state()).call(
        "skeptic", "classify_disturbance", args)
    officer = {**USER, "role": "officer"}
    agent_orchestrator._Runner(officer, _state()).call(
        "skeptic", "classify_disturbance", args)
    assert calls == ["reviewer", "officer"]


def test_release_change_invalidates_cache(monkeypatch):
    calls: list[str] = []
    release = {"value": "run-A"}

    def fake(name, args, user):
        calls.append(release["value"])
        return {"ok": True, "tool": name, "data": {}, "elapsed_ms": 1}

    monkeypatch.setattr(agent_tools, "call_tool", fake)
    monkeypatch.setattr(agent_orchestrator, "_active_release_key",
                        lambda: release["value"])
    args = {"event_id": "YT-E-2026-001"}
    runner = agent_orchestrator._Runner(USER, _state())
    runner.call("skeptic", "classify_disturbance", args)
    release["value"] = "run-B"
    runner.call("skeptic", "classify_disturbance", args)
    assert calls == ["run-A", "run-B"]


def test_parallel_matches_serial_order_and_is_faster(monkeypatch):
    def slow(name, args, user):
        time.sleep(0.08)
        return {"ok": True, "tool": name, "args": args,
                "data": {"tool": name}, "elapsed_ms": 80}

    monkeypatch.setattr(agent_tools, "call_tool", slow)
    calls = [
        ("skeptic", "classify_disturbance", {"event_id": "YT-E-2026-001"}),
        ("skeptic", "score_evidence_sufficiency", {"event_id": "YT-E-2026-001"}),
        ("skeptic", "search_negative_cases", {"query": "农田清表", "top_k": 3}),
    ]
    state = _state()
    runner = agent_orchestrator._Runner(USER, state)
    started = time.monotonic()
    results = runner.call_parallel(calls)
    parallel_ms = int((time.monotonic() - started) * 1000)
    assert [item["data"]["tool"] for item in results] == [call[1] for call in calls]
    assert [item["tool"] for item in runner.trace] == [call[1] for call in calls]
    assert state.parallel_batches == 1
    assert parallel_ms < 220

    agent_orchestrator._READ_CACHE.clear()
    serial_started = time.monotonic()
    for role, name, args in calls:
        runner.call(role, name, args)
    serial_ms = int((time.monotonic() - serial_started) * 1000)
    assert parallel_ms < serial_ms


def test_parallel_rejects_non_safe_tool():
    runner = agent_orchestrator._Runner(USER, _state())
    with pytest.raises(RuntimeError):
        runner.call_parallel([("scout", "get_yantai_event",
                               {"event_id": "YT-E-2026-001"})])


def test_run_timings_expose_cache_and_parallel(tmp_path, monkeypatch):
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "local_multi")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    response = agent_orchestrator.run(
        "YT-E-2026-001 是不是农田清表负样本？能否排除？", USER,
        runtime_mode="local_multi", variant="adaptive_multi")
    timings = response["timings"]
    for key in ("queue_ms", "retrieval_ms", "model_ms", "tools_ms", "retry_ms",
                "first_fact_ms", "total_ms", "tool_cache_hits", "parallel_batches"):
        assert key in timings
    assert timings["first_fact_ms"] is not None
    assert timings["parallel_batches"] >= 1
    assert timings["total_ms"] >= 0
