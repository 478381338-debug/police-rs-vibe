"""H 链修复前/后通用归属核验测试（仅调用正式入口 eval_truth.grade_task）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "scripts"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import eval_truth  # noqa: E402


def _base_task(require: list[str] | None = None, tools: list[str] | None = None) -> dict:
    return {
        "id": "GEN-BIND-TEST",
        "question": "核查目标对象面积与时相",
        "require": require or [],
        "forbid": [],
        "tools": tools or ["get_yantai_event"],
        "fact_gate": {"min_rate": 1.0, "max_unsupported": 0},
    }


def _call(call_id: str, tool: str, data: dict, args: dict | None = None) -> dict:
    return {"call_id": call_id, "tool": tool, "ok": True, "args": args or {}, "data": data}


def test_h01_valid_exact_match_passes() -> None:
    trace = [_call("c1", "get_yantai_event", {
        "event_id": "YT-E-2026-002", "area_ha": 11.67, "observed_date": "2026-11-11",
    }, {"event_id": "YT-E-2026-002"})]
    g = eval_truth.grade_task(_base_task(["YT-E-2026-002"]),
                              "YT-E-2026-002 变化面积 11.67 公顷，观测时相 2026-11-11。", trace)
    assert g["pass"] is True, g


def test_h02_same_number_wrong_object_fails_in_grade_task() -> None:
    """CLAIM-04 核心反例：回答称 002，工具只查了 001，数值同为 11.67 公顷。"""
    trace = [_call("c1", "get_yantai_event", {
        "event_id": "YT-E-2026-001", "area_ha": 11.67, "observed_date": "2026-11-11",
    }, {"event_id": "YT-E-2026-001"})]
    g = eval_truth.grade_task(_base_task(["YT-E-2026-002"]),
                              "YT-E-2026-002 变化面积 11.67 公顷，观测时相 2026-11-11。", trace)
    assert g["pass"] is False, f"正式 grade_task 误放错对象同数值: {g}"
    assert g.get("object_binding_ok") is False, g


def test_h03_dual_object_area_swap_fails() -> None:
    """双对象均已查询，但回答将两条对象的面积互换。"""
    trace = [
        _call("c1", "get_yantai_event", {"event_id": "YT-E-2026-001", "area_ha": 3.25}, {"event_id": "YT-E-2026-001"}),
        _call("c2", "get_yantai_event", {"event_id": "YT-E-2026-002", "area_ha": 11.67}, {"event_id": "YT-E-2026-002"}),
    ]
    ans = "YT-E-2026-001 变化面积 11.67 公顷；YT-E-2026-002 变化面积 3.25 公顷。"
    g = eval_truth.grade_task(_base_task(), ans, trace)
    assert g["pass"] is False, f"双对象面积互换被误放: {g}"
    assert g.get("object_binding_ok") is False, g


def test_h04_same_object_wrong_field_fails() -> None:
    """同对象、同数值，但字段类型冲突（把周长/阈值数当成面积）。"""
    trace = [_call("c1", "get_yantai_event", {
        "event_id": "YT-E-2026-002", "area_ha": 2.40, "cloud_pct": 11.67,
    }, {"event_id": "YT-E-2026-002"})]
    g = eval_truth.grade_task(_base_task(),
                              "YT-E-2026-002 变化面积 11.67 公顷。", trace)
    assert g["pass"] is False, f"同对象错字段被误放: {g}"


def test_h05_legal_unit_conversion_passes() -> None:
    """仅返回 area_ha=11.67，回答同时给出 116700 平方米，应允许合法单位换算。"""
    trace = [_call("c1", "get_yantai_event", {
        "event_id": "YT-E-2026-002", "area_ha": 11.67, "observed_date": "2026-11-11",
    }, {"event_id": "YT-E-2026-002"})]
    ans = "YT-E-2026-002 变化面积 11.67 公顷（约 116700 平方米），观测时相 2026-11-11。"
    g = eval_truth.grade_task(_base_task(), ans, trace)
    assert g["pass"] is True, g
    assert g.get("object_binding_ok") is True, g


def test_h06_unrelated_url_cannot_pass() -> None:
    trace = [_call("c1", "get_yantai_event", {"event_id": "YT-E-2026-002", "area_ha": 11.67})]
    cits = [{"type": "url", "id": "u1", "url": "https://example.invalid/x"}]
    g = eval_truth.grade_task(_base_task(), "YT-E-2026-002 变化面积 42.30 公顷。", trace, citations=cits)
    assert g["pass"] is False, g


def test_h07_failed_tool_call_cannot_support_claim() -> None:
    trace = [{"call_id": "c1", "tool": "get_yantai_event", "ok": False,
              "args": {"event_id": "YT-E-2026-002"},
              "data": {"event_id": "YT-E-2026-002", "area_ha": 11.67}}]
    g = eval_truth.grade_task(_base_task(), "YT-E-2026-002 变化面积 11.67 公顷。", trace)
    assert g["pass"] is False, g


def test_h08_ambiguous_multi_object_single_clause_fails() -> None:
    """同一分句并列两个对象且仅给一个未分离数值，应判定归属模糊而拒绝。"""
    trace = [
        _call("c1", "get_yantai_event", {"event_id": "YT-E-2026-001", "area_ha": 11.67}),
        _call("c2", "get_yantai_event", {"event_id": "YT-E-2026-002", "area_ha": 5.0}),
    ]
    ans = "YT-E-2026-001 与 YT-E-2026-002 变化面积 11.67 公顷。"
    g = eval_truth.grade_task(_base_task(), ans, trace)
    assert g["pass"] is False, f"归属模糊分句被误放: {g}"


def test_h09_randomized_ids_generalization() -> None:
    """换两组随机对象编号，验证非硬编码事件号。"""
    for a_id, b_id, val_a, val_b in (
        ("EV-A-2099-713", "EV-B-2099-824", 7.41, 19.28),
        ("RS-X-2088-019", "RS-Y-2088-902", 4.55, 12.80),
    ):
        trace_bad = [_call("c1", "get_yantai_event", {"event_id": a_id, "area_ha": val_b})]
        g_bad = eval_truth.grade_task(_base_task(), f"{b_id} 变化面积 {val_b} 公顷。", trace_bad)
        assert g_bad["pass"] is False, (b_id, g_bad)
        assert g_bad.get("object_binding_ok") is False, g_bad

        trace_swap = [
            _call("c1", "get_yantai_event", {"event_id": a_id, "area_ha": val_a}),
            _call("c2", "get_yantai_event", {"event_id": b_id, "area_ha": val_b}),
        ]
        g_swap = eval_truth.grade_task(_base_task(), f"{a_id} 变化面积 {val_b} 公顷；{b_id} 变化面积 {val_a} 公顷。", trace_swap)
        assert g_swap["pass"] is False, g_swap

        g_ok = eval_truth.grade_task(_base_task(), f"{a_id} 变化面积 {val_a} 公顷；{b_id} 变化面积 {val_b} 公顷。", trace_swap)
        assert g_ok["pass"] is True, g_ok


def test_h10_cross_sentence_punctuation_wrong_date_blocked() -> None:
    """跨句错配核心反例：仅改变公顷后的逗号/句号/分号/换行，借用 001 的日期必须全部拦截。"""
    trace = [
        _call("0", "get_yantai_event", {"event_id": "YT-E-2026-001", "area_ha": 3.25, "observed_date": "2025-11-02"}, {"event_id": "YT-E-2026-001"}),
        _call("1", "get_yantai_event", {"event_id": "YT-E-2026-002", "area_ha": 11.67, "observed_date": "2026-11-11"}, {"event_id": "YT-E-2026-002"}),
    ]
    for sep in ("，", "。", "；", "\n"):
        ans = f"YT-E-2026-002 的变化面积为 11.67 公顷{sep}观测日期为 2025-11-02。"
        g = eval_truth.grade_task(_base_task(), ans, trace)
        assert g["pass"] is False, (sep, g)
        assert g["object_binding_ok"] is False, (sep, g)
        date_claims = [c for c in g["claims"] if c["kind"] == "date"]
        assert len(date_claims) == 1 and date_claims[0]["binding_status"] == "mismatch", (sep, date_claims)
        assert date_claims[0]["subject_id"] == "YT-E-2026-002", (sep, date_claims)


def test_h11_cross_sentence_valid_synonyms_and_explicit_switch_pass() -> None:
    """不能让所有跨句一律失败：同主体跨句/换行正确日期、合法换算与显式换对象必须通过。"""
    trace = [
        _call("0", "get_yantai_event", {"event_id": "YT-E-2026-001", "area_ha": 3.25, "observed_date": "2025-11-02"}, {"event_id": "YT-E-2026-001"}),
        _call("1", "get_yantai_event", {"event_id": "YT-E-2026-002", "area_ha": 11.67, "observed_date": "2026-11-11"}, {"event_id": "YT-E-2026-002"}),
    ]
    valid_cases = [
        "YT-E-2026-002 的变化面积为 11.67 公顷。观测日期为 2026-11-11。",
        "YT-E-2026-002 的变化面积为 116700 平方米\n观测日期为 2026-11-11。",
        "YT-E-2026-002 的变化面积为 11.67 公顷。YT-E-2026-001 的观测日期为 2025-11-02。",
    ]
    for ans in valid_cases:
        g = eval_truth.grade_task(_base_task(), ans, trace)
        assert g["pass"] is True, (ans, g)
        assert g["object_binding_ok"] is True, (ans, g)


def test_h12_no_inheritance_after_switch_blank_line_or_ambiguous_ref() -> None:
    """明确切换对象后、空行换段后、含糊指代后不再继承，多对象账本下保留待核（不借值）。"""
    trace = [
        _call("0", "get_yantai_event", {"event_id": "YT-E-2026-001", "area_ha": 3.25, "observed_date": "2025-11-02"}, {"event_id": "YT-E-2026-001"}),
        _call("1", "get_yantai_event", {"event_id": "YT-E-2026-002", "area_ha": 11.67, "observed_date": "2026-11-11"}, {"event_id": "YT-E-2026-002"}),
    ]
    # 1) 显式切换后再出现无主语句
    ans_after_switch = "YT-E-2026-002 的变化面积为 11.67 公顷。YT-E-2026-001 的面积为 3.25 公顷。观测日期为 2025-11-02。"
    g1 = eval_truth.grade_task(_base_task(), ans_after_switch, trace)
    assert g1["pass"] is False and g1["object_binding_ok"] is False, g1
    assert any(c["binding_status"] == "unbound" for c in g1["claims"]), g1["claims"]

    # 2) 空行换段后无主语，禁止跨对象借值
    ans_new_para = "YT-E-2026-002 的变化面积为 11.67 公顷。\n\n观测日期为 2025-11-02。"
    g2 = eval_truth.grade_task(_base_task(), ans_new_para, trace)
    assert g2["pass"] is False and g2["object_binding_ok"] is False, g2
    assert any(c["binding_status"] == "unbound" for c in g2["claims"]), g2["claims"]

    # 3) 含糊指代词阻止盲目继承
    ans_ambig_ref = "YT-E-2026-002 的变化面积为 11.67 公顷。另一对象的观测日期为 2025-11-02。"
    g3 = eval_truth.grade_task(_base_task(), ans_ambig_ref, trace)
    assert g3["pass"] is False and g3["object_binding_ok"] is False, g3

    # 4) 跨句错面积（句号隔开）同样拦截
    ans_wrong_area = "YT-E-2026-002。变化面积 3.25 公顷。"
    g4 = eval_truth.grade_task(_base_task(), ans_wrong_area, trace)
    assert g4["pass"] is False and g4["object_binding_ok"] is False, g4


def test_h13_cross_sentence_generalizes_to_new_ids_and_fields() -> None:
    """两组全新对象编号 + 跨句不同字段对照，验证非硬编码。"""
    for a_id, b_id, area_a, area_b, dt_a, dt_b in (
        ("EV-C-2097-104", "EV-D-2097-208", 6.12, 14.85, "2024-03-15", "2025-08-21"),
        ("RS-M-2091-331", "RS-N-2091-442", 2.75, 9.40, "2023-09-09", "2026-04-18"),
    ):
        trace = [
            _call("0", "get_yantai_event", {"event_id": a_id, "area_ha": area_a, "observed_date": dt_a, "cloud_pct": area_b}),
            _call("1", "get_yantai_event", {"event_id": b_id, "area_ha": area_b, "observed_date": dt_b, "cloud_pct": area_a}),
        ]
        # 跨句借用另一对象日期 -> 拒绝
        g_bad = eval_truth.grade_task(_base_task(), f"{b_id} 变化面积 {area_b} 公顷。观测日期 {dt_a}。", trace)
        assert g_bad["pass"] is False and g_bad["object_binding_ok"] is False, (b_id, g_bad)
        # 跨句同对象正确日期 + 平方米换算 -> 通过
        sqm_b = int(round(area_b * 10000))
        g_ok = eval_truth.grade_task(_base_task(), f"{b_id} 变化面积 {sqm_b} 平方米。观测日期 {dt_b}。", trace)
        assert g_ok["pass"] is True and g_ok["object_binding_ok"] is True, (b_id, g_ok)
        # 跨句同对象不同字段（把 cloud_pct=area_a 当成面积）-> 拒绝
        g_field = eval_truth.grade_task(_base_task(), f"{b_id} 观测日期 {dt_b}。变化面积 {area_a} 公顷。", trace)
        assert g_field["pass"] is False, (b_id, g_field)
