"""R1–R4：证据记录、门控顺序、建议引用校验与人机交接。"""
from __future__ import annotations

import json

import pytest

from app import agent_orchestrator, agent_tools, review_planner


def _state(**kwargs):
    state = agent_orchestrator.BlackboardState(run_id="r", event_id="E1")
    for key, value in kwargs.items():
        setattr(state, key, value)
    return state


def _classification(decision, decisive=False, geometry_ok=True):
    return {"ok": True, "data": {
        "decision": decision,
        "decision_basis": {"decisive_counter": decisive,
                           "geometry_ok": geometry_ok}}}


# ------------------------------------------------------------- R2 门控顺序
@pytest.mark.parametrize("decision,suff,decisive,expected", [
    ("retain", None, False, "need_more"),
    ("retain", 40, False, "need_more"),
    ("retain", 60, False, "retain"),
    ("exclude", 60, False, "need_more"),
    ("exclude", 60, True, "exclude"),
    ("need_more", 90, False, "need_more"),
])
def test_gate_order_requires_sufficiency_before_decision(
        decision, suff, decisive, expected):
    event = {"id": "E1", "geometry": {"type": "Polygon", "coordinates": []},
             "observation_status": "valid"}
    gate = agent_orchestrator._decide_gate(
        event, _classification(decision, decisive), _state(
            evidence_sufficiency=suff))
    assert gate == expected


def test_gate_stops_hard_without_geometry_or_gap_observation():
    state = _state(evidence_sufficiency=90)
    assert agent_orchestrator._decide_gate(
        {"id": "E1", "observation_status": "valid"}, None, state) == "gap_stop"
    assert agent_orchestrator._decide_gate(
        {"id": "E1", "geometry": {"type": "Polygon", "coordinates": []},
         "observation_status": "gap"}, None, state) == "gap_stop"


def _event(**kwargs):
    base = {
        "id": "YT-MB-1", "title": "采石扩边", "subtitle": "",
        "activity_status": "农田管理（待复核）", "compliance_status": "许可待核",
        "counter_evidence": [], "missing": [], "rule_score": 80,
        "area_ha": 1.2, "geometry": {"type": "Polygon", "coordinates": []},
        "observation_status": "valid", "center_lonlat": None,
    }
    base.update(kwargs)
    return base


def test_farmland_label_alone_cannot_exclude(monkeypatch):
    monkeypatch.setattr(agent_tools, "get_yantai_event", lambda _: _event())
    monkeypatch.setattr(agent_tools, "search_negative_cases",
                        lambda *a, **k: {"items": []})
    result = agent_tools.classify_disturbance("YT-MB-1")
    assert result["decision"] == "need_more"
    assert result["decision_basis"]["decisive_counter"] is False
    assert result["check_plan"]


def test_highres_excluded_is_decisive_counter(monkeypatch):
    monkeypatch.setattr(agent_tools, "get_yantai_event", lambda _: _event(
        hr_review={"label": "excluded", "scene_id": "GF2-1"}))
    monkeypatch.setattr(agent_tools, "search_negative_cases",
                        lambda *a, **k: {"items": []})
    result = agent_tools.classify_disturbance("YT-MB-1")
    assert result["decision"] == "exclude"
    assert result["decision_basis"]["decisive_counter"] is True
    assert result["decision_basis"]["counter_refs"] == ["hr_review:GF2-1"]


# ------------------------------------------------------------- R1 事实核查
def test_claim_verification_matches_values_and_flags_unknown():
    facts = [
        {"value": 2.68, "source_group": "platform_event"},
        {"value": 0.73, "source_group": "quality"},
        {"value": "待研判", "source_group": "platform_event"},
    ]
    audit = agent_orchestrator._verify_answer_claims(
        "图斑 2.68 ha，有效比例 73%，另有 12.4 ha 未核实", facts)
    assert audit["supported"] == 2
    assert audit["unsupported"] == 1
    assert audit["unsupported_samples"][0]["value"] == "12.4"
    assert audit["independent_evidence_count"] == 2


def test_claim_verification_is_provisional_without_facts():
    audit = agent_orchestrator._verify_answer_claims("面积约 3.5 ha", [])
    assert audit["provisional"] is True
    assert audit["unsupported"] == 1


def test_fact_records_freeze_tool_envelope():
    trace = [{
        "tool": "get_yantai_event", "role": "scout", "ok": True,
        "data": {"observed_at": "2026-09-22", "area_ha": 2.68,
                 "observation_status": "valid",
                 "geometry": {"coordinates": [[0, 0]]}},
    }]
    audit = {"source_version": "yt-nrt-test", "tool_calls": [{
        "tool_call_id": "tc-yt-nrt-test-01",
        "field_path": "/yantai/events/{event_id}"}]}
    facts = agent_orchestrator._fact_records(
        _state(), trace, audit, {"observed_at": "2026-09-22"})
    area = next(f for f in facts if f["value"] == 2.68)
    assert area["unit"] == "ha"
    assert area["tool_call_id"] == "tc-yt-nrt-test-01"
    assert area["data_batch"] == "yt-nrt-test"
    assert area["object"] == "E1"
    assert "geometry" not in area["field_path"]


# ------------------------------------------------------------- R3 建议校验
def test_agent_refs_reject_cross_event_and_urls():
    event = {"id": "E1", "event_id": "E1", "run_id": "run-1",
             "question_type": "permit_status"}
    refs = ["event:E1", "event:E2", "run:run-1", "run:other",
            "https://example.com/x", "unknown:1", "ledger:mining_rights"]
    accepted, rejected = review_planner._valid_refs(refs, event)
    assert accepted == ["event:E1", "run:run-1", "ledger:mining_rights"]
    assert rejected == 4


def test_merge_agent_gaps_counts_rejected_fields_and_refs():
    event = {"id": "E1", "question_type": "permit_status", "priority": "P2",
             "weight": 1.0, "gap_id": "GAP-E1-01", "event_id": "E1"}
    gaps = [dict(event), {**event, "gap_id": "GAP-E1-02",
                          "question_type": "activity_nature"}]
    payload = [{
        "gap_id": "GAP-E1-01", "event_id": "E1",
        "question_type": "permit_status",
        "material_refs": ["event:E1", "event:OTHER", "https://x"],
        "price": 100, "action": "buy",
    }]
    _gaps, report = review_planner.merge_agent_gaps(gaps, payload, {"E1"})
    assert report["accepted"] == 1
    assert report["rejected"]["invalid_refs"] == 2
    assert report["rejected"]["rejected_fields"] >= 2


# ------------------------------------------------------------- R4 交接预算
def _plan_event():
    return {"id": "E1", "run_id": "run-1", "domain": "mining",
            "priority": "P2", "observed_at": "2026-09-22", "bbox": [1, 2, 3, 4],
            "quality": {"valid_ratio": 0.95}, "permit_count": 0,
            "compliance_status": "许可待核",
            "activity_status": "变化线索（待核）", "observation_status": "valid"}


def test_exclude_gate_blocks_actions_but_keeps_gaps():
    event = {**_plan_event(), "decision_gate": "exclude"}
    plan = review_planner.build_plan(
        [event], run_id="run-1", release_id="rel-1",
        budget={"image_scenes": 1, "analyst_minutes": 30, "field_hours": 0})
    assert all(gap["status"] == "blocked_gate" for gap in plan["gaps"])
    assert plan["coverage"]["pending_total"] == 0
    assert plan["selected"] == []
    assert plan["coverage"]["blocked_gate_total"] == len(plan["gaps"])


def test_gap_stop_only_allows_observation_actions():
    event = {**_plan_event(), "decision_gate": "gap_stop",
             "observation_status": "gap"}
    plan = review_planner.build_plan(
        [event], run_id="run-1", release_id="rel-1",
        budget={"image_scenes": 1, "analyst_minutes": 30, "field_hours": 0})
    pending = [gap for gap in plan["gaps"] if gap["status"] == "pending"]
    assert pending and all(gap["question_type"] == "observation_gap"
                           for gap in pending)
    assert plan["coverage"]["blocked_gate_total"] > 0

# ------------------------------------------------ R2 gap_no_corridor 最高优先级
@pytest.mark.parametrize("observation", ["gap", "gap_no_corridor"])
def test_gap_no_corridor_beats_retain_and_high_sufficiency(observation):
    """有几何 + 充分性 90 + 分类 retain + gap_no_corridor → 仍必须 gap_stop。"""
    event = {"id": "E1", "geometry": {"type": "Polygon", "coordinates": []},
             "observation_status": observation, "activity_status": "active"}
    gate = agent_orchestrator._decide_gate(
        event, _classification("retain"), _state(evidence_sufficiency=90))
    assert gate == "gap_stop"


def test_unavailable_key_phase_stops_before_decision():
    event = {"id": "E1", "geometry": {"type": "Polygon", "coordinates": []},
             "observation_status": "valid", "key_phase_available": False}
    gate = agent_orchestrator._decide_gate(
        event, _classification("exclude", decisive=True),
        _state(evidence_sufficiency=95))
    assert gate == "gap_stop"


def test_positive_sample_not_all_blocked():
    """正向样例必须能 retain，不能被停止条件全部拦截。"""
    event = {"id": "E1", "geometry": {"type": "Polygon", "coordinates": []},
             "observation_status": "valid"}
    assert agent_orchestrator._decide_gate(
        event, _classification("retain"), _state(evidence_sufficiency=72)) == "retain"


# --------------------------------------------- R3 引用回查（批次/对象/资料）
def _scoped_event(**extra):
    base = {"id": "E1", "run_id": "run-old", "domain": "mining",
            "priority": "P2", "bbox": [1, 2, 3, 4],
            "quality": {"valid_ratio": 0.95},
            "compliance_status": "许可待核", "activity_status": "变化线索（待核）",
            "observation_status": "valid", "permit_count": 1,
            "images": {"scene_ids": ["S2A_20250601"]}}
    base.update(extra)
    return base


def test_unrelated_run_and_foreign_image_refs_are_rejected():
    gaps = review_planner.derive_gaps(_scoped_event())
    target = gaps[0]
    msg = [{"gap_id": target["gap_id"], "event_id": "E1",
            "question_type": target["question_type"],
            "material_refs": ["run:unrelated",
                              "images:not_in_selected_event",
                              "images:missing"]}]
    merged, report = review_planner.merge_agent_gaps(gaps, msg, {"E1"})
    gap = merged[0]
    assert "run:unrelated" not in gap["material_refs"]
    assert "images:not_in_selected_event" not in gap["material_refs"]
    assert "images:missing" not in gap["material_refs"]
    assert report["rejected"]["invalid_refs"] == 3


def test_selected_run_and_real_scene_refs_are_accepted():
    gaps = review_planner.derive_gaps(_scoped_event())
    target = gaps[0]
    msg = [{"gap_id": target["gap_id"], "event_id": "E1",
            "question_type": target["question_type"],
            "run_id": "run-old",
            "material_refs": ["run:run-old", "images:S2A_20250601",
                              "ledger:land_use"]}]
    merged, report = review_planner.merge_agent_gaps(gaps, msg, {"E1"})
    refs = merged[0]["material_refs"]
    assert "images:S2A_20250601" in refs and "run:run-old" in refs
    assert report["rejected"]["invalid_refs"] == 0


def test_same_gap_id_from_other_batch_is_rejected():
    gaps = review_planner.derive_gaps(_scoped_event())
    target = gaps[0]
    msg = [{"gap_id": target["gap_id"], "event_id": "E1",
            "question_type": target["question_type"], "run_id": "run-other"}]
    _merged, report = review_planner.merge_agent_gaps(gaps, msg, {"E1"})
    assert report["accepted"] == 0
    assert report["rejected"]["cross_batch"] == 1


def test_four_legal_gaps_accepted_in_any_order():
    import itertools

    event = _scoped_event(quality={"valid_ratio": 0.6,
                                   "baseline_insufficient": True},
                          permit_count=0, change_state="归属未知")
    gaps = review_planner.derive_gaps(event)
    assert len(gaps) == 4
    payload = [{"gap_id": g["gap_id"], "event_id": "E1",
                "question_type": g["question_type"],
                "test_question": "q-" + g["question_type"]} for g in gaps]
    for order in itertools.permutations(payload):
        _merged, report = review_planner.merge_agent_gaps(
            review_planner.derive_gaps(event), list(order), {"E1"})
        assert report["accepted"] == 4


# ------------------------------------------- R4 判读卡与事实来源（2026-12-13）
def test_decision_card_observation_is_concrete_and_fact_bound():
    state = _state(observation_status="valid", four_states={
        "observation": "有效观测", "activity": "无法判断"})
    state.four_states = {"observation": "有效观测", "activity": "无法判断"}
    state.observation_quality = {"valid_ratio": 0.93}
    state.hypotheses = [{"label": "雨后浑浊", "support": ["event:E1"],
                         "against": [], "missing": ["水位"]}]
    state.decision_gate = "gap_stop"
    facts = [{"fact_id": "F-01-001", "object_id": "E1", "tool": "get_yantai_event",
              "field_path": "$.observation_status", "value": "valid"}]
    cards = agent_orchestrator._decision_cards(state, facts)
    card = cards[0]
    assert card["observation"]["object"] == "E1"
    assert card["observation"]["observation_status"] == "valid"
    assert card["observation"]["four_states"]["activity"] == "无法判断"
    assert card["observation"]["fact_refs"] == ["F-01-001"]
    assert card["allowed_actions"] == ["补资料"]
    assert card["gate"] == "gap_stop"


def test_event_assist_brief_exposes_fact_records():
    from app import event_assist

    event = {"id": "E1", "run_id": "run-1", "observation_status": "valid",
             "geometry": {"type": "Polygon", "coordinates": []}}
    result = {
        "agent_run_id": "ARUN-1", "as_of": "2026-12-13T00:00:00+08:00",
        "tool_trace": [{"tool": "get_yantai_event", "ok": True,
                        "data": {"id": "E1", "run_id": "run-1", "window": "w",
                                 "missing": [], "recommended_actions": []}}],
        "fact_records": [{"fact_id": "F-1", "tool": "get_yantai_event",
                          "tool_call_id": "call-1", "field_path": "$.area_ha",
                          "value": 2.5, "unit": "ha", "object_id": "E1"}],
        "claim_audit": {"checked": 5, "supported": 5, "unsupported": 0},
    }
    brief = event_assist.make_brief(event, result)
    assert brief["fact_records"][0]["field_path"] == "$.area_ha"
    assert brief["claim_audit"]["unsupported"] == 0
    assert brief["allowed_actions"] == []


# ------------------------------------- R3 先验后改（2026-12-13 阻断项）
def _r3_gaps():
    event = _scoped_event(quality={"valid_ratio": 0.6,
                                   "baseline_insufficient": True},
                          permit_count=0, change_state="归属未知",
                          images={"scene_ids": ["S2A_REAL"], "status": "gap"})
    return event, review_planner.derive_gaps(event)


def test_r3_all_invalid_refs_leave_rule_item_untouched():
    import copy
    event, gaps = _r3_gaps()
    original = copy.deepcopy(gaps)
    target = gaps[0]
    msg = [{"gap_id": target["gap_id"], "event_id": "E1",
            "question_type": target["question_type"],
            "test_question": "forged text",
            "material_refs": ["run:unrelated", "images:not_in_selected_event"]}]
    merged, report = review_planner.merge_agent_gaps(gaps, msg, {event["id"]})
    assert report["accepted"] == 0
    assert report["rejected"]["invalid_refs"] == 2
    assert merged == original  # 逐字段不变，文字未被覆盖
    # seen 未占位：随后同 ID 的合法建议仍可接纳
    good = [{"gap_id": target["gap_id"], "event_id": "E1",
             "question_type": target["question_type"],
             "test_question": "ok", "material_refs": ["event:E1"]}]
    _merged2, report2 = review_planner.merge_agent_gaps(gaps, good, {event["id"]})
    assert report2["accepted"] == 1


def test_r3_empty_or_null_refs_rejected_not_legacy():
    event, gaps = _r3_gaps()
    for value in ([], None, "event:E1", {"a": 1}):
        msg = [{"gap_id": gaps[0]["gap_id"], "event_id": "E1",
                "question_type": gaps[0]["question_type"],
                "test_question": "x", "material_refs": value}]
        _merged, report = review_planner.merge_agent_gaps(
            review_planner.derive_gaps(event), msg, {event["id"]})
        assert report["accepted"] == 0
        assert report["rejected"]["empty_refs"] == 1


def test_r3_mixed_refs_partial_keeps_text():
    event, gaps = _r3_gaps()
    target = gaps[0]
    before_question = target["test_question"]
    msg = [{"gap_id": target["gap_id"], "event_id": "E1",
            "question_type": target["question_type"],
            "test_question": "new text",
            "material_refs": ["event:E1", "run:unrelated"]}]
    merged, report = review_planner.merge_agent_gaps(gaps, msg, {event["id"]})
    assert report["accepted"] == 1 and report["partial"] == 1
    assert report["rejected"]["invalid_refs"] == 1
    assert merged[0]["test_question"] == before_question
    assert "run:unrelated" not in merged[0]["material_refs"]
    assert merged[0].get("legacy_unverified") is True


def test_r3_legacy_without_refs_is_display_only():
    event, gaps = _r3_gaps()
    before = gaps[0]["test_question"]
    msg = [{"gap_id": gaps[0]["gap_id"], "event_id": "E1",
            "question_type": gaps[0]["question_type"],
            "test_question": "legacy suggestion"}]
    merged, report = review_planner.merge_agent_gaps(gaps, msg, {event["id"]})
    assert report["accepted"] == 1 and report["legacy_unverified"] == 1
    assert merged[0]["test_question"] == before
    assert merged[0]["suggestion_text"] == "legacy suggestion"
    assert merged[0]["legacy_unverified"] is True


def test_r3_replay_signature_unchanged_after_reject():
    event, gaps = _r3_gaps()
    plan = review_planner.build_plan(
        [event], run_id="run-1", release_id="rel-1",
        budget={"image_scenes": 1, "analyst_minutes": 30, "field_hours": 0})
    sig_before = review_planner.replay_signature(plan)
    msg = [{"gap_id": plan["gaps"][0]["gap_id"], "event_id": "E1",
            "question_type": plan["gaps"][0]["question_type"],
            "test_question": "forged",
            "material_refs": ["run:unrelated"]}]
    review_planner.merge_agent_gaps(plan["gaps"], msg, {event["id"]})
    assert review_planner.replay_signature(plan) == sig_before
