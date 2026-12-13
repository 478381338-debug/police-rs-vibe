"""B：资料更正影响血缘与知识规则时空版本过滤。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import agent_orchestrator, agent_tools, cache, case_store, db, impact_lineage

ROOT = Path(__file__).resolve().parents[1]
IMPACT_FIXTURE = ROOT / "data" / "eval_fixtures" / "impact_correction_isolated_v1.json"
KB_FIXTURE = ROOT / "data" / "eval_fixtures" / "kb_spatiotemporal_v1.json"
REVIEWER = {"id": 7, "username": "tester", "role": "reviewer", "active": True}
OFFICER = {"id": 8, "username": "officer", "role": "officer", "active": True}


@pytest.fixture(autouse=True)
def isolate_cache(monkeypatch):
    monkeypatch.setattr(cache, "_MEM", {})


def _fixture() -> dict:
    return json.loads(IMPACT_FIXTURE.read_text(encoding="utf-8"))


def _impact(case_id: str, user=REVIEWER, seen=None) -> dict:
    data = _fixture()
    return impact_lineage.evaluate_correction_impact(
        data["corrections"][case_id], data["lineages"], user, seen)


def test_local_mask_only_hits_intersecting_object():
    result = _impact("CASE-LOCAL")
    assert [item["event_id"] for item in result["affected"]] == ["SYN-YT-B"]
    assert [item["event_id"] for item in result["referenced_unaffected"]] == ["SYN-YT-A"]
    assert [item["event_id"] for item in result["unrelated"]] == ["SYN-YT-C"]
    assert result["counts"]["denied_visible"] == 0


def test_full_scene_revoke_hits_all_references():
    result = _impact("CASE-REVOKE")
    assert sorted(item["event_id"] for item in result["affected"]) == [
        "SYN-YT-A", "SYN-YT-B"]
    assert [item["event_id"] for item in result["unrelated"]] == ["SYN-YT-C"]


def test_same_name_different_version_no_false_positive():
    result = _impact("CASE-VERSION")
    assert result["affected"] == []
    assert result["referenced_unaffected"] == []
    assert sorted(item["event_id"] for item in result["unrelated"]) == [
        "SYN-YT-A", "SYN-YT-B", "SYN-YT-C"]


def test_duplicate_correction_is_suppressed():
    first = _impact("CASE-LOCAL")
    seen = {str(first["correction_id"])}
    duplicate = _impact("CASE-DUP", seen=seen)
    assert duplicate["duplicate_suppressed"] is True
    assert duplicate["affected"] == []
    assert duplicate["counts"]["affected_must_review"] == 0


def test_rbac_filters_objects_and_counts():
    result = _impact("CASE-RBAC", user=OFFICER)
    assert result["affected"] == []
    assert result["referenced_unaffected"] == []
    assert result["unrelated"] == []
    assert result["counts"]["denied_visible"] == 3


def test_history_is_immutable():
    result = _impact("CASE-REVOKE")
    assert result["history_preserved"] is True
    assert result["auto_revoke_allowed"] is False
    assert result["boundary"]


@pytest.mark.parametrize("case,business,available,status,ids", [
    ("yantai", "2026-06-01", None, "ok", ["YT-R-2026"]),
    ("yantai", "2024-06-01", None, "ok", ["YT-R-2024"]),
    ("hengzhou", "2026-06-01", None, "ok", ["HZ-R-2026"]),
    ("yantai", "2022-06-01", None, "no_applicable_version", []),
    ("yantai", "2025-06-01", "2026-06-01", "no_applicable_version", []),
    ("yantai", "2027-06-01", None, "conflict_escalate_human",
     ["YT-R-2027-A", "YT-R-2027-B"]),
])
def test_kb_spatiotemporal_filtering(case, business, available, status, ids):
    result = impact_lineage.query_versioned_knowledge(
        "河道采砂许可", region=case, business_date=business,
        data_available_date=available, kb_path=KB_FIXTURE)
    assert result["status"] == status
    assert sorted(item["id"] for item in result["items"]) == sorted(ids)
    assert result["boundary"]


def test_tools_expose_boundary_and_dataset(tmp_path, monkeypatch):
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "local_multi")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    impact = agent_tools.call_tool("trace_material_correction_impact", {
        "correction_id": "CASE-LOCAL", "material_id": "IMG-X",
        "material_version": "v1", "correction_type": "local_quality_mask",
        "affected_bbox": [120.10, 36.90, 120.30, 37.10],
        "affected_date_start": "2026-01-01", "affected_date_end": "2026-02-28",
    }, REVIEWER)
    assert impact["ok"]
    assert impact["data"]["dataset_kind"] == "synthetic_isolated"
    assert impact["data"]["boundary"]
    kb = agent_tools.call_tool("check_knowledge_version_applicability", {
        "query": "河道采砂", "region": "yantai", "business_date": "2026-06-01",
    }, REVIEWER)
    assert kb["ok"]
    assert kb["data"]["status"] == "ok"
    assert kb["data"]["boundary"]


def test_orchestrator_impact_review_draft(tmp_path, monkeypatch):
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "local_multi")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    response = agent_orchestrator.run(
        "IMG-X v1 南部做了局部云挡更正，哪些事件需要重审？", REVIEWER,
        runtime_mode="local_multi")
    tools = [item.get("tool") for item in response["tool_trace"]]
    assert "trace_material_correction_impact" in tools
    assert "check_knowledge_version_applicability" in tools
    answer = response["answer"]
    assert "只读重审建议草稿" in answer
    assert "受影响需重审" in answer
    assert "不自动撤销" in answer
