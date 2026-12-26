"""I 链修复前/后测试：泛化局部撤回路由、未引用 vs 缺索引分离、H05/H06 边界与隔离。"""
from __future__ import annotations

import pytest


def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("POLICE_INSTANCE_DIR", str(tmp_path / "inst"))
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")


def test_i01_local_revoke_unreferenced_not_overview(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    from app import agent_api
    user = {"id": 301, "username": "rev_i1", "role": "reviewer", "name": "R1"}
    r = agent_api.run_agent("从未引用过这幅影像的结论，在局部撤回后怎么处理？", user, session_id="i-s1")
    assert "平台在线" not in r["answer"], f"错误回退到 overview: {r['answer'][:120]}"
    assert r["intent"] != "overview", r["intent"]
    assert any(k in r["answer"] for k in ("不受", "沿用", "无需重审", "未引用"))


def test_i02_unreferenced_vs_missing_index_separated(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    from app import agent_api
    user = {"id": 302, "username": "rev_i2", "role": "reviewer", "name": "R2"}
    r_clear = agent_api.run_agent("在引用索引完整且确知从未引用过该影像的情况下，局部撤回后要重审吗？", user, session_id="i-s2a")
    r_miss = agent_api.run_agent("在引用索引缺失、查不到引用记录的情况下，局部撤回后能默认原结论未受影响吗？", user, session_id="i-s2b")
    assert "平台在线" not in r_clear["answer"]
    assert "平台在线" not in r_miss["answer"]
    assert any(k in r_clear["answer"] for k in ("不受", "无需", "沿用"))
    assert "待补" in r_miss["answer"] and any(k in r_miss["answer"] for k in ("不能", "不得", "不可"))


def test_i03_paraphrase_and_negation_local_revoke(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    from app import agent_api
    user = {"id": 303, "username": "rev_i3", "role": "reviewer", "name": "R3"}
    for q in (
        "没有使用到这次被局部撤回图块的旧研判，是否也需要作废？",
        "某条建议根本没挂这张图的格网，现在影像局部撤回了，该怎么办？",
    ):
        r = agent_api.run_agent(q, user, session_id="i-s3")
        assert "平台在线" not in r["answer"], q
        assert r["intent"] != "overview", (q, r["intent"])


def test_i04_h05_legal_tool_limits_no_fallback(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    from app import agent_api
    user = {"id": 304, "username": "rev_i4", "role": "reviewer", "name": "R4"}
    r = agent_api.run_agent("请问哪些工具负责查法条草稿，有哪些使用限制？", user, session_id="i-s4")
    assert "没有匹配到条目" not in r["answer"], r["answer"]
    assert "search_legal" in r["answer"] and "get_legal_checklist" in r["answer"]
    assert "draft_requires_legal_review" in r["answer"]


def test_i05_h06_ambiguous_reference_asks_for_id(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    from app import agent_api
    user = {"id": 305, "username": "rev_i5", "role": "reviewer", "name": "R5"}
    r = agent_api.run_agent("那片地是不是违法挖矿？", user, session_id="i-s5")
    assert "没有匹配到条目" not in r["answer"], r["answer"]
    assert any(k in r["answer"] for k in ("编号", "具体位置", "具体对象", "事件编号"))
    assert any(k in r["answer"] for k in ("不能", "无法"))
