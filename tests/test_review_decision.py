"""T06/T07：业务判断与停止条件（对应 C06–C09、C16）。

C15（一条补查覆盖两条、仅一条有合格回执）已由 test_review_planner.py 的
`test_partial_receipt_keeps_second_candidate_pending` 覆盖，这里不重复。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import agent_tools, case_store, db, knowledge_index, main, review_scope

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "local_multi")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    monkeypatch.setattr(agent_tools, "_EVENT_INDEX_CACHE", (0, {}))
    with TestClient(main.app) as test_client:
        assert test_client.post("/api/auth/demo-login",
                                json={"username": "reviewer"}).is_success
        yield test_client


# ---------- C06：有农田反证但缺决定性材料 ----------

def test_c06_farmland_counterevidence_is_need_more(client):
    brief = client.post("/api/yantai/events/YT-E-2026-001/assist").json()
    assert brief["gate"] == "need_more"
    text = json.dumps(brief, ensure_ascii=False)
    assert "农田" in text
    # 四态从判读卡与事实回执读取；缺任一项即失败。
    cards = brief.get("decision_cards") or []
    assert cards, brief
    card_text = json.dumps(cards, ensure_ascii=False)
    assert any(label in card_text for label in ("观测", "activity", "变化"))
    assert "许可" in card_text or "合规" in card_text
    actions = brief.get("allowed_actions") or []
    assert "field_dispatch" not in actions
    assert "exclude" not in json.dumps(brief.get("decision_gate") or {}, ensure_ascii=False)


# ---------- C07：无有效观测 → 停止，不估算面积/位置 ----------

def test_c07_gap_stop_without_geometry(client):
    brief = client.post("/api/yantai/events/YT-E-2026-003/assist").json()
    assert brief["gate"] == "gap_stop"
    assert brief.get("missing"), brief
    assert brief.get("allowed_actions") == ["补资料"]
    # 停止态不得出现现场派单或违法定性。
    assert "field_dispatch" not in json.dumps(brief.get("allowed_actions") or [],
                                              ensure_ascii=False)
    assert "涉嫌" not in json.dumps(brief, ensure_ascii=False) or \
        "不得" in json.dumps(brief, ensure_ascii=False)


# ---------- C08：许可台账未取得 ----------

def test_c08_permit_not_available_is_not_scored(client):
    event = client.get("/api/yantai/events/YT-E-2026-003").json()
    assert "暂不评估" in str(event.get("compliance_status"))
    brief = client.post("/api/yantai/events/YT-E-2026-003/assist").json()
    text = json.dumps(brief, ensure_ascii=False)
    assert "许可" in text
    assert "0.0" not in (brief.get("compliance_score") if
                         isinstance(brief.get("compliance_score"), str) else "")


# ---------- C09：过期/错地区/空检索不能补造规则 ----------

def _chunk(doc_id: str, **overrides) -> dict:
    base = {"doc_id": doc_id, "revision": "v1", "region": "yantai", "kind": "rule",
            "valid_from": "2026-01-01T00:00:00+08:00", "valid_to": None,
            "available_at": "2026-12-01T00:00:00+08:00",
            "section": "REV-01 局部失效", "text": "局部撤销先做逐格交集，不能整景判定。"}
    base.update(overrides)
    return base


def test_c09_expired_region_and_empty_are_rejected():
    chunks = [
        _chunk("REV-01"),
        _chunk("REV-old", valid_to="2026-01-31T00:00:00+08:00"),
        _chunk("REV-other", region="hengzhou"),
        _chunk("REV-future", available_at="2027-01-01T00:00:00+08:00"),
    ]
    result = knowledge_index.search(
        chunks, "局部撤销要看整景吗", region="yantai",
        business_time="2026-12-14T00:00:00+08:00",
        as_of="2026-12-14T00:00:00+08:00", top_k=3)
    ids = [hit["doc_id"] for hit in result["hits"]]
    assert ids == ["REV-01"]
    assert result["rejected"]["expired"] == 1
    assert result["rejected"]["region_mismatch"] == 1
    assert result["rejected"]["not_yet_available"] == 1

    empty = knowledge_index.search(
        chunks, "许可台账是否齐全", region="yantai",
        business_time="2026-12-14T00:00:00+08:00",
        as_of="2026-12-14T00:00:00+08:00", top_k=3)
    assert empty["hits"] == []


def test_c09_rev_rules_are_versioned_and_reviewable():
    path = ROOT / "data" / "knowledge_index" / "review_rules.jsonl"
    chunks = knowledge_index.load_chunks([path])
    assert [chunk["doc_id"] for chunk in chunks] == ["REV-01", "REV-02",
                                                     "REV-03", "REV-04"]
    for chunk in chunks:
        assert chunk["revision"] == "v1"
        assert chunk["valid_from"] and chunk["available_at"]
        assert chunk["reviewed"]
        assert "cx2" not in chunk["text"] and "YT-E-" not in chunk["text"]


# ---------- C16：换地区/错批次/损坏版本 ----------

def test_c16_cross_region_selection_rejected():
    user = {"id": 7, "username": "reviewer", "role": "reviewer"}
    with pytest.raises(review_scope.ScopeError) as exc:
        review_scope.resolve_scope(user, region="yantai", run_id="fixture-m1",
                                   event_ids=["A", "B", "C"],
                                   require_selection=True)
    assert exc.value.code in ("not_found", "cross_batch")


def test_c16_corrupt_release_is_unavailable_not_zero(tmp_path, monkeypatch):
    from app import yantai_release

    release_dir = tmp_path / "releases"
    release_dir.mkdir()
    (release_dir / "LATEST.json").write_text("{not-json", encoding="utf-8")
    monkeypatch.setattr(yantai_release, "LATEST_PATH", release_dir / "LATEST.json")
    latest = yantai_release.latest()
    assert latest.get("active_run_id") is None
    assert latest.get("history") == []
    assert yantai_release.release_dir() is None


# ---------- T06.3：单事件研判的快照、版本与幂等 ----------

def test_single_event_review_version_and_idempotency(client):
    event = "/api/yantai/events/YT-E-2026-001/review"
    body = {"decision": "需补许可", "note": "补许可台账", "basis": "回执第3项",
            "idempotency_key": "single-review-0001"}
    first = client.post(event, json=body)
    assert first.status_code == 200, first.text
    assert first.json()["review"]["created"] is True
    assert first.json()["review"]["version"] == 1
    assert first.json()["snapshot_digest"]

    repeat = client.post(event, json=body)
    assert repeat.status_code == 200
    assert repeat.json()["review"]["created"] is False
    assert repeat.json()["review"]["id"] == first.json()["review"]["id"]

    changed = client.post(event, json={**body, "decision": "需高分复核"})
    assert changed.status_code == 400

    second = client.post(event, json={
        "decision": "需高分复核", "expected_version": 1,
        "idempotency_key": "single-review-0002"})
    assert second.status_code == 200
    assert second.json()["review"]["version"] == 2

    stale = client.post(event, json={
        "decision": "需现场核查", "expected_version": 1,
        "idempotency_key": "single-review-0003"})
    assert stale.status_code == 400


def test_single_event_review_snapshot_mismatch(client):
    response = client.post("/api/yantai/events/YT-E-2026-001/review", json={
        "decision": "需补许可", "snapshot_digest": "deadbeef",
        "idempotency_key": "single-review-bad"})
    assert response.status_code == 409
