"""S1–S5：预算严格校验、共享影像调度、回执重排与回放比较。"""
from __future__ import annotations

import pytest

from app import review_planner


def _gap(gap_id, weight=1.0, event_id="E1", qtype="observation_gap"):
    return {"gap_id": gap_id, "event_id": event_id, "question_type": qtype,
            "weight": weight, "priority": "P1", "status": "pending"}


def _action(action_id, gaps, *, image=0.0, minutes=10.0, field=0.0,
            deadline="2026-12-20", arrival="2026-12-15", fits=None,
            requires=None, prerequisite=False, asset=None):
    return {
        "action_id": action_id,
        "type": "highres_tasking" if image else "existing_observation",
        "label": action_id,
        "asset_key": asset or f"asset:{action_id}",
        "gap_links": list(gaps),
        "event_ids": ["E1"],
        "requires_action_ids": list(requires or []),
        "resource_quote": {"image_scenes": image, "analyst_minutes": minutes,
                           "field_hours": field},
        "deadline": deadline,
        "arrival_at": arrival,
        "evidence_fit": fits or {gap: 1.0 for gap in gaps},
        "prerequisite": prerequisite,
        "bundled": False,
    }


def _budget(image=1, minutes=30, field=0.0):
    return {"image_scenes": image, "analyst_minutes": minutes,
            "field_hours": field}


# --------------------------------------------------------------- S1 预算
@pytest.mark.parametrize("budget", [
    {"image_scenes": float("nan")},
    {"analyst_minutes": float("inf")},
    {"image_scenes": -1},
    {"analyst_minutes": -5},
    {"image_scenes": 1.5},
    {"analyst_minutes": 30.25},
    {"field_hours": -0.5},
])
def test_budget_rejects_invalid_values(budget):
    with pytest.raises(review_planner.PlanError):
        review_planner.normalize_budget(budget)


def test_explicit_zero_budget_is_preserved():
    budget = review_planner.normalize_budget(
        {"image_scenes": 0, "analyst_minutes": 0, "field_hours": 0})
    assert budget == {"image_scenes": 0, "analyst_minutes": 0,
                      "field_hours": 0}


# --------------------------------------------------------------- S3 调度
def test_shared_scene_solves_two_gaps_once():
    gaps = [_gap("G1", 1.0), _gap("G2", 1.0)]
    actions = [
        _action("X", ["G1", "G2"], image=1, minutes=25,
                fits={"G1": 1.0, "G2": 1.0}),
        _action("Y", ["G1"], image=1, minutes=20),
    ]
    result = review_planner.schedule(actions, gaps, _budget(), "2026-12-20")
    chosen = [a["action_id"] for a in result["selected"]]
    assert chosen == ["X"]
    assert result["ledger"]["remaining"]["analyst_minutes"] == 5


def test_unavailable_asset_falls_back_to_alternative():
    gaps = [_gap("G1")]
    actions = [
        # X 到件晚于期限 → 不可选；Y 可替代。
        _action("X", ["G1"], image=1, minutes=10, arrival="2026-12-25"),
        _action("Y", ["G1"], image=1, minutes=20, arrival="2026-12-10"),
    ]
    result = review_planner.schedule(actions, gaps, _budget(), "2026-12-20")
    assert [a["action_id"] for a in result["selected"]] == ["Y"]
    reasons = {item["action_id"]: item["reason"]
               for item in result["unscheduled"]}
    assert reasons["X"] == ["deadline"]


def test_prerequisite_blocks_dependent_action():
    gaps = [_gap("G1")]
    actions = [
        _action("PRE", ["G1"], image=0, minutes=0, prerequisite=True),
        _action("DEP", ["G1"], image=1, minutes=10, requires=["MISSING"]),
    ]
    result = review_planner.schedule(actions, gaps, _budget(), "2026-12-20")
    assert result["selected"] == []
    assert result["unscheduled"][0]["reason"] == ["prerequisite_unmet"]


def test_zero_budget_does_not_divide_by_zero():
    gaps = [_gap("G1")]
    actions = [_action("X", ["G1"], image=1, minutes=10),
               _action("FREE", ["G1"], image=0, minutes=0)]
    result = review_planner.schedule(actions, gaps, _budget(0, 0, 0),
                                     "2026-12-20")
    assert [a["action_id"] for a in result["selected"]] == ["FREE"]
    assert result["ledger"]["remaining"]["image_scenes"] == 0


def test_subset_optimum_is_reported_for_small_candidates():
    gaps = [_gap("G1"), _gap("G2")]
    actions = [_action("A", ["G1", "G2"], image=1, minutes=25),
               _action("B", ["G1"], image=1, minutes=20)]
    result = review_planner.schedule(actions, gaps, _budget(), "2026-12-20")
    bound = result["ledger"]["optimal_bound"]
    assert bound["compared"] is not False
    assert bound["gain"] >= 0
    assert set(bound["action_ids"]) <= {"A", "B"}


# --------------------------------------------------------------- S4 回放
def test_partial_receipt_only_resolves_listed_gap():
    gaps = [_gap("G1"), _gap("G2")]
    action = _action("X", ["G1", "G2"], image=1, minutes=25)
    plan = {"selected": [action], "gaps": gaps,
            "ledger": {}, "coverage": {}}
    clean = review_planner.validate_receipt(plan, {
        "action_id": "X", "evidence_version": "ev1",
        "source_class": "historical_observation", "captured_at": "2026-12-10",
        "outcomes_by_gap": {"G1": "resolved"},
    })
    assert clean["outcomes_by_gap"] == {"G1": "resolved"}
    status = review_planner._apply_gap_status(gaps, {"G1": "resolved"})
    assert {gap["gap_id"]: gap["status"] for gap in status} == {
        "G1": "resolved", "G2": "pending"}


def test_replay_signature_compares_sequence_and_ledger():
    gaps = [_gap("G1")]
    actions = [_action("X", ["G1"], image=1, minutes=10)]
    result = review_planner.schedule(actions, gaps, _budget(), "2026-12-20")
    plan = {
        "selected": result["selected"], "gaps": gaps,
        "ledger": result["ledger"], "coverage": result["coverage"],
        "budget": _budget(), "deadline": "2026-12-20",
        "snapshot_digest": "d1", "policy_version": "p1",
        "workflow_version": "w1",
    }
    other = {**plan, "selected": [dict(actions[0])]}
    comparison = review_planner.compare_replay(plan, other)
    assert comparison["match"] is True
    changed = {**plan, "selected": [{**actions[0],
                                     "resource_quote": {"image_scenes": 1,
                                                        "analyst_minutes": 12,
                                                        "field_hours": 0}}]}
    comparison = review_planner.compare_replay(plan, changed)
    assert comparison["match"] is False
    assert "quotes" in comparison["diff_fields"]


def test_suggestion_diff_text_only_does_not_change_actions():
    gaps = [_gap("G1")]
    actions = [_action("X", ["G1"], image=1, minutes=10)]
    result = review_planner.schedule(actions, gaps, _budget(), "2026-12-20")
    plan = {"selected": result["selected"]}
    diff = review_planner.compare_selection(plan, {"selected": result["selected"]})
    assert diff["action_changed"] is False
    assert diff["reason"] == "仅说明性建议，未改变动作"
