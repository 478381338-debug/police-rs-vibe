"""事件内只读判读、人工评价、策展和检索回流。使用独立实例，无需云凭据。"""
import pytest
from fastapi.testclient import TestClient

from app import agent_tools, case_store, db, event_assist, main, warning_store


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "local_multi")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    monkeypatch.setattr(agent_tools, "_EVENT_INDEX_CACHE", (0, {}))
    monkeypatch.setattr(agent_tools, "get_weather_window", lambda *a: None)
    with TestClient(main.app) as c:
        yield c


def login(client, role):
    assert client.post("/api/auth/login", json={"username": role, "password": role.title() + "@12345"}).is_success


def test_review_recall_loop(client):
    event = "/api/yantai/events/YT-E-2026-001"
    other = "/api/yantai/events/YT-E-2026-003"
    assert client.post(event + "/assist").status_code == 401
    login(client, "reviewer")
    before = client.get(event).json()
    brief = client.post(event + "/assist").json()
    assert brief["gate"] == "exclude" and brief["execution_env"] == "local_multi", brief
    after = client.get(event).json()
    assert after["latest_assist"] == brief
    assert after["disposition_status"] == before["disposition_status"]
    assert after["review_history"] == before["review_history"] and not after["case_ref"]
    ref = {"verdict": "excluded", "reason_code": "农田清表", "assessment": "needs_correction",
           "assist_run_id": brief["agent_run_id"], "kb_candidate": True}
    assert client.post(event + "/feedback", json=ref).status_code == 400
    ref["note"] = "测试复核：建议补充农事时相对照。"
    assert client.post(other + "/feedback", json=ref).status_code == 400
    login(client, "officer")
    assert client.post(event + "/feedback", json=ref).status_code == 403
    login(client, "reviewer")
    review = client.post(event + "/review", json={"decision": "非采掘变化", "basis": "测试样区对照"})
    assert review.json()["event"]["review_history"][-1]["decision"] == "非采掘变化"
    feedback = client.post(event + "/feedback", json=ref).json()["feedback"]
    detail = client.get(event).json()
    assert detail["feedback"][0]["assist_run_id"] == brief["agent_run_id"]
    assert detail["feedback"][0]["curated_at"] is None
    assert brief["agent_run_id"] in next(i["detail"] for i in client.get(event + "/timeline").json()["items"]
                                         if i["kind"] == "feedback")
    saved = client.post(f"/api/yantai/feedback/{feedback['id']}/curate", json={"title": before["title"]})
    memory = saved.json()["memory"]
    again = client.post(event + "/assist").json()
    assert client.get(event + "/assists/" + brief["agent_run_id"]).json() == brief
    assert client.get(other + "/assists/" + brief["agent_run_id"]).status_code == 404
    assert any(m["id"] == memory["id"] and m["source"] == "episodic_memory" for m in again["memories"])
    assert client.post(other + "/assist").json()["gate"] == "gap_stop"


def test_strict_stop_and_unknown_event(client, monkeypatch):
    login(client, "reviewer")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "agentarts_primary")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_POLICY", "strict_cloud_only")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_URL", "")
    path = "/api/yantai/events/YT-E-2026-001"
    assert client.post("/api/yantai/events/unknown/assist").status_code == 404
    b = client.post(path + "/assist").json()
    assert b["gate"] == "stopped" and b["execution_env"] == "stopped_fail_safe", b
    assert client.post(path + "/feedback", json={"assessment": "helpful", "assist_run_id": b["agent_run_id"],
                       "reason_code": "其他", "verdict": "inconclusive"}).status_code == 400
    assert warning_store.list_review_feedback(event_id="YT-E-2026-001") == []


@pytest.mark.parametrize("fact", [None, {"id": "other", "run_id": "batch"}, {"id": "E", "run_id": "old"}])
def test_unverified_source(fact):
    event = {"id": "E", "run_id": "batch", "geometry": {"type": "Point"}}
    result = {"tool_trace": [{"tool": "get_yantai_event", "ok": True, "data": fact}]}
    assert event_assist.make_brief(event, result)["gate"] == "unverified"
