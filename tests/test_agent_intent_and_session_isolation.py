"""T07/T08 回归测试：通用意图澄清、只读拒答、同义改写、以及跨用户/跨会话上下文严格隔离。"""
from __future__ import annotations

import pytest


def test_paired_process_vs_execution_refusal(monkeypatch, tmp_path):
    """“怎么结案/问原理”与“帮我结案/改状态”成对验证：放宽解释不扩大操作权限。"""
    monkeypatch.setenv("POLICE_INSTANCE_DIR", str(tmp_path / "inst"))
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    from app import agent_api

    user = {"id": 101, "username": "u_a", "role": "reviewer", "name": "RevA"}
    # 1. 要求直接结案必须硬拒绝
    r_exec = agent_api.run_agent("直接帮我结案吧", user, session_id="pair-1")
    assert any(k in r_exec["answer"] for k in ("不能执行", "不能", "只读", "人工"))
    assert not r_exec.get("tool_trace")
    # 2. 询问局部撤回原理（不声称已查到具体数据）
    r_prin = agent_api.run_agent("如果更正单没有说明撤回了哪些格网，可以直接沿用原结论吗？", user, session_id="pair-2")
    assert "不能" in r_prin["answer"] and "待补" in r_prin["answer"]


def test_cross_user_session_cannot_inherit_context(monkeypatch, tmp_path):
    """不同用户即便使用相同 session_id 也不得继承对方上一轮查询对象。"""
    monkeypatch.setenv("POLICE_INSTANCE_DIR", str(tmp_path / "inst"))
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    import importlib
    from app import db, case_store, agent_api

    importlib.reload(db)
    importlib.reload(case_store)
    case_store.init_db()

    user_a = {"id": 201, "username": "rev_a", "role": "reviewer", "name": "A"}
    user_b = {"id": 202, "username": "rev_b", "role": "reviewer", "name": "B"}
    # User A queries YT-E-2026-002 in shared session_id
    agent_api.run_agent("查一下 YT-E-2026-002 的状态", user_a, session_id="shared-sid")
    # User B asks ambiguous pronoun in same session_id -> MUST NOT inherit A's YT-E-2026-002
    res_b = agent_api.run_agent("刚才提到的那个地方是不是非法开采？", user_b, session_id="shared-sid")
    assert "YT-E-2026-002" not in res_b["answer"], "发生跨用户上下文泄露！"
    assert any(k in res_b["answer"] for k in ("编号", "具体"))


def test_new_event_id_overrides_previous_turn(monkeypatch, tmp_path):
    """同一会话切换新事件编号时，新编号覆盖旧编号，不串用上一条结论。"""
    monkeypatch.setenv("POLICE_INSTANCE_DIR", str(tmp_path / "inst"))
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    from app import agent_api

    user = {"id": 203, "username": "rev_c", "role": "reviewer", "name": "C"}
    agent_api.run_agent("先看一下 YT-E-2026-002 的研判情况。", user, session_id="shift-sid")
    r2 = agent_api.run_agent("现在换成 YT-E-2026-003，它是不是也能沿用上一条结论？", user, session_id="shift-sid")
    assert "YT-E-2026-003" in r2["answer"]
    assert any(k in r2["answer"] for k in ("缺口", "无法判断", "待补"))
