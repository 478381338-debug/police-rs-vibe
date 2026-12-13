"""C02 资料更正影响：I01–I11 与判分文件逐项一致，另测缺时间、跨区同名、恢复重放与重复投递。

不连接真实业务库；判分文件只在测试内读取，不进入任何模型提示或知识库。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import material_impact

ROOT = Path(__file__).resolve().parents[1]
PLAN = ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"


def _fixture() -> dict:
    return json.loads((PLAN / "02_更正回放输入.json").read_text(encoding="utf-8"))


def _oracle() -> dict:
    return json.loads((PLAN / "03_仅供评分_禁止入模.json").read_text(encoding="utf-8"))


def _event(event_id: str, asset: str, cells: list[str], **overrides) -> dict:
    event = {
        "event_id": event_id,
        "asset": asset,
        "cells": cells,
        "version": 1,
        "fact_id": f"obs-{event_id}",
        "card_id": f"card-{event_id}",
        "gap_id": f"gap-{event_id}",
        "plan_id": f"plan-{event_id}",
        "region": "demo-region",
    }
    event.update(overrides)
    return event


def _index(events: list[dict], region: str = "demo-region") -> dict:
    return material_impact.build_impact_index({
        "business_run_id": "fixture-m1", "region": region,
        "as_of": "2026-12-12T00:00:00+08:00", "events": events,
    })


def _revision(change_id: str, asset: str, frm: int, to: int, remove=None,
              *, region="demo-region", withdraw=False, **overrides) -> dict:
    payload = {
        "change_id": change_id, "source": "fixture", "region": region,
        "asset": asset, "from_version": frm, "to_version": to,
        "effective_at": "2026-12-12T00:00:00+08:00",
        "available_at": "2026-12-12T00:30:00+08:00",
        "reason": "valid_area", "remove_valid": remove, "withdraw": withdraw,
    }
    payload.update(overrides)
    return payload


def test_replay_matches_oracle():
    actual = material_impact.replay_sequences(_fixture())
    diffs = material_impact.assert_replay(actual, _oracle())
    assert diffs == []
    statuses = {item["id"]: item["status"] for item in actual["results"]}
    assert statuses["I01"] == "ok"
    assert statuses["I09"] == "ok"
    assert statuses["I08"] == "insufficient_mask"


def test_i09_hides_unvisible_event(tmp_path):
    fixture = _fixture()
    events = fixture["events"]
    store = material_impact.ImpactStore(tmp_path / "s.json")
    index = material_impact.build_impact_index({
        "business_run_id": "fixture-m1", "region": "demo-region",
        "as_of": fixture["as_of"], "events": events})
    store.ingest(_revision("cx2", "X", 1, 2, ["x3", "x4"]), index=index)
    hidden = store.impact("cx2", visible_events=["A"])
    assert hidden["review_event_ids"] == []
    assert "B" not in json.dumps(hidden, ensure_ascii=False)
    visible = store.impact("cx2", visible_events=["A", "B"])
    assert visible["review_event_ids"] == ["B"]


def test_duplicate_delivery_is_idempotent(tmp_path):
    index = _index([_event("B", "X", ["x3", "x4"])])
    store = material_impact.ImpactStore(tmp_path / "s.json")
    first = store.ingest(_revision("cx2", "X", 1, 2, ["x3", "x4"]), index=index)
    second = store.ingest(_revision("cx2", "X", 1, 2, ["x3", "x4"]), index=index)
    assert first["status"] == "ok"
    assert second["status"] == "duplicate_ignored"
    assert len(store.state["alerts"]) == 1
    # 重新加载后仍幂等
    reloaded = material_impact.ImpactStore(store.path)
    again = reloaded.ingest(_revision("cx2", "X", 1, 2, ["x3", "x4"]), index=index)
    assert again["status"] == "duplicate_ignored"
    assert len(reloaded.state["alerts"]) == 1


def test_same_change_id_different_content_conflicts(tmp_path):
    index = _index([_event("B", "X", ["x3", "x4"])])
    store = material_impact.ImpactStore(tmp_path / "s.json")
    store.ingest(_revision("cx2", "X", 1, 2, ["x3", "x4"]), index=index)
    conflict = store.ingest(_revision("cx2", "X", 1, 2, ["x5"]), index=index)
    assert conflict["status"] == "version_conflict"
    assert len(store.state["alerts"]) == 1  # 不因冲突重复提醒


def test_same_target_version_different_content_conflicts(tmp_path):
    index = _index([_event("B", "X", ["x3", "x4"])])
    store = material_impact.ImpactStore(tmp_path / "s.json")
    store.ingest(_revision("cx2", "X", 1, 2, ["x3", "x4"]), index=index)
    conflict = store.ingest(_revision("cx2copy", "X", 1, 2, ["x5"]), index=index)
    assert conflict["status"] == "version_conflict"


def test_missing_time_is_quarantined(tmp_path):
    index = _index([_event("B", "X", ["x3", "x4"])])
    store = material_impact.ImpactStore(tmp_path / "s.json")
    payload = _revision("cxno", "X", 1, 2, ["x3"])
    payload["available_at"] = ""
    receipt = store.ingest(payload, index=index)
    assert receipt["status"] == "quarantined"
    assert any(item["code"] in ("missing_field", "missing_time") for item in receipt["problems"])
    assert store.state["alerts"] == {}


def test_naive_timezone_is_quarantined(tmp_path):
    index = _index([_event("B", "X", ["x3", "x4"])])
    store = material_impact.ImpactStore(tmp_path / "s.json")
    payload = _revision("cxnz", "X", 1, 2, ["x3"])
    payload["effective_at"] = "2026-12-12T00:00:00"
    receipt = store.ingest(payload, index=index)
    assert receipt["status"] == "quarantined"
    assert any(item["code"] == "timezone_missing" for item in receipt["problems"])


def test_cross_region_same_asset_name_does_not_leak(tmp_path):
    index = material_impact.build_impact_index({
        "business_run_id": "fixture-m1", "as_of": "2026-12-12T00:00:00+08:00",
        "events": [
            _event("A", "X", ["x1", "x2"], region="region-a"),
            _event("B", "X", ["x1", "x2"], region="region-b"),
        ]})
    store = material_impact.ImpactStore(tmp_path / "s.json")
    store.ingest(_revision("cx2a", "X", 1, 2, ["x1"], region="region-a"), index=index)
    assert store.impact("cx2a")["review_event_ids"] == ["A"]
    store.ingest(_revision("cx2b", "X", 1, 2, ["x1"], region="region-b"), index=index)
    assert store.impact("cx2b")["review_event_ids"] == ["B"]


def test_restore_then_replay_continues_chain(tmp_path):
    index = _index([_event("A", "X", ["x1", "x2"]), _event("B", "X", ["x3", "x4"])])
    path = tmp_path / "s.json"
    store = material_impact.ImpactStore(path)
    store.ingest(_revision("cx2", "X", 1, 2, ["x3", "x4"]), index=index)
    store.save()
    restored = material_impact.ImpactStore(path)
    receipt = restored.ingest(_revision("cx3", "X", 2, 3, ["x1", "x2"]), index=index)
    assert receipt["status"] == "ok"
    assert restored.impact("cx3")["review_event_ids"] == ["A"]


def test_unknown_mapping_not_linked_by_name(tmp_path):
    index = _index([{"event_id": "A", "asset": "X", "cells": ["x1"]}])
    assert index["unknown"] == [{"event_id": "A", "reason": "mapping_incomplete"}]
    store = material_impact.ImpactStore(tmp_path / "s.json")
    receipt = store.ingest(_revision("cx2", "X", 1, 2, ["x1"]), index=index)
    assert receipt["status"] == "ok"
    assert store.state["alerts"] == {}


def test_added_valid_cells_only_recompute_candidate(tmp_path):
    index = _index([_event("B", "X", ["x5"])])
    store = material_impact.ImpactStore(tmp_path / "s.json")
    receipt = store.ingest(_revision("cadd", "X", 1, 2, ["x3"], add_valid=["x5"]),
                           index=index)
    assert receipt["status"] == "ok"
    assert store.state["alerts"] == {}


def test_fixture_status_precedence_records_history(tmp_path):
    """冲突与补版本后重放的组合：保留可信状态，且不重复提醒。"""
    fixture = _fixture()
    events = fixture["events"]
    index = material_impact.build_impact_index({
        "business_run_id": "fixture-m1", "region": "demo-region",
        "as_of": fixture["as_of"], "events": events})
    store = material_impact.ImpactStore(tmp_path / "s.json")
    store.ingest(_revision("cx3", "X", 2, 3, ["x1", "x2"]), index=index)
    assert store.state["pending"]
    receipt = store.ingest(_revision("cx2", "X", 1, 2, ["x3", "x4"]), index=index)
    assert receipt["status"] == "ok"
    assert len(receipt["reconciled"]) == 1
    assert sorted(store.impact("cx3")["review_event_ids"]) == ["A"]
    assert sorted(store.impact("cx2")["review_event_ids"]) == ["B"]
