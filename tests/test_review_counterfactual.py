"""T09-A：改变条件只读对照（假设对照，不可签收）。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import material_impact, review_counterfactual

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = (ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"
           / "02_更正回放输入.json")


@pytest.fixture
def store(tmp_path):
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    material_impact.seed_demo_store(fixture, tmp_path / "store.json")
    return material_impact.ImpactStore(tmp_path / "store.json")


def _compare(store, **overrides):
    params = {"store": store, "change_id": "cx2", "region": "demo",
              "business_run_id": "fixture-m1", "event_ids": ["A", "B", "C"]}
    params.update(overrides)
    return review_counterfactual.compare(**params)


def test_qualified_material_only_updates_covered_gap(store):
    result = _compare(store)
    assert result["allowed"] is True
    qualified = next(item for item in result["scenarios"] if item["id"] == "qualified")
    b = next(item for item in qualified["events"] if item["event_id"] == "B")
    assert b["original_assessment"] == "support_lost"
    assert b["hypothetical_assessment"] == "reusable"
    # 许可状态不由影像恢复；人工确认仍需保留。
    assert "permit_status" in b["remaining_missing"]
    a = next(item for item in qualified["events"] if item["event_id"] == "A")
    assert a["changed"] is False


def test_one_cell_still_needs_review(store):
    result = _compare(store)
    one = next(item for item in result["scenarios"] if item["id"] == "one_cell")
    b = next(item for item in one["events"] if item["event_id"] == "B")
    assert b["restored_cells"] == 1
    assert b["hypothetical_assessment"] in ("support_changed", "reusable")
    if b["hypothetical_assessment"] == "reusable":
        # 只补一格不能把两格全失效的对象直接判为完全沿用。
        assert b["changed"] is False or "observation_gap" in b["remaining_missing"]


def test_bad_time_window_does_not_clear_gap(store):
    result = _compare(store)
    bad = next(item for item in result["scenarios"] if item["id"] == "two_cells_bad_time")
    b = next(item for item in bad["events"] if item["event_id"] == "B")
    assert b["hypothetical_assessment"] == "support_lost"
    assert b["changed"] is False
    assert "valid_time_window" in b["remaining_missing"]


def test_unrelated_cell_does_not_change_b(store):
    scenarios = [{"id": "unrelated", "label": "补无关格", "cells": ["x5"],
                  "time_ok": True, "quality_ok": True, "permit_available": False}]
    result = _compare(store, scenarios=scenarios)
    b = next(item for item in result["scenarios"][0]["events"]
             if item["event_id"] == "B")
    assert b["restored_cells"] == 0
    assert b["changed"] is False


def test_incomplete_baseline_refuses_contrast(store, tmp_path):
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    events = [dict(item) for item in fixture["events"]]
    events[0] = {**events[0], "fact_id": None}
    index = material_impact.build_impact_index({
        "business_run_id": "fixture-m1", "region": "demo",
        "as_of": fixture["as_of"], "events": events})
    broken = material_impact.ImpactStore(tmp_path / "broken.json")
    raw = next(item for item in fixture["corrections"] if item["id"] == "cx2")
    broken.ingest({**raw, "change_id": "cx2", "from_version": 1, "to_version": 2,
                   "reason": "valid_area", "source": "fixture", "region": "demo",
                   "effective_at": fixture["as_of"],
                   "available_at": fixture["as_of"]}, index=index)
    result = _compare(broken)
    assert result["allowed"] is False
    assert result["scenarios"] == []
