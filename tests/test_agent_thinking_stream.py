"""思考过程、SSE 流与实体预览的接口回归。"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import db, case_store, main, warning_store, yantai_api


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "local_multi")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    with TestClient(main.app) as c:
        warning_store.sync_events(yantai_api._base_events())
        assert c.post("/api/auth/login", json={
            "username": "reviewer", "password": "Reviewer@12345",
        }).is_success
        yield c


def _sse_events(response):
    events = []
    event_type = "message"
    data_lines = []
    for line in response.iter_lines():
        if isinstance(line, bytes):
            line = line.decode("utf-8")
        if line == "":
            if data_lines:
                payload = json.loads("\n".join(data_lines))
                events.append((event_type, payload))
            event_type = "message"
            data_lines = []
            continue
        if line.startswith("event:"):
            event_type = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())
    return events


def test_stream_pushes_business_thinking_and_final(client):
    payload = {"message": "YT-E-2026-002 涉及哪些法条、缺什么证据？", "runtime_mode": "local_multi"}
    with client.stream("POST", "/api/agent/chat/stream", json=payload) as response:
        assert response.status_code == 200
        assert "text/event-stream" in response.headers["content-type"]
        events = _sse_events(response)
    types = [item[0] for item in events]
    assert "open" in types
    assert "stage_start" in types
    assert "thought" in types
    assert "gate" in types
    assert "reflection" in types
    assert "final" in types
    final = [item[1] for item in events if item[0] == "final"][0]
    steps = final["thinking_steps"]
    assert len(steps) >= 6
    assert [step["stage"] for step in steps][:2] == ["intent", "scout"]
    assert all(step["stage_label"] for step in steps)
    assert steps[-1]["stage"] == "critic"
    assert final["answer_display"]
    assert "draft_requires_legal_review" not in final["answer_display"]
    entities = final["entities"]
    assert any(item["type"] == "event" and item["id"] == "YT-E-2026-002" for item in entities)
    assert any(item["type"] == "legal" for item in entities)
    assert [item for item in events if item[0] == "stage_start"][0][1]["stage"] == "intent"


def test_sync_chat_keeps_contract_and_adds_thinking(client):
    response = client.post("/api/agent/chat", json={
        "message": "YT-E-2026-002 涉及哪些法条、缺什么证据？",
        "runtime_mode": "local_multi",
    })
    assert response.status_code == 200
    data = response.json()
    assert data["thinking_steps"]
    assert data["entities"]
    assert data["answer_display"]
    assert "blackboard" in data and "audit" in data


def test_entity_preview_event_layer_and_auth(client):
    event = client.get("/api/entity/preview", params={
        "type": "event", "id": "YT-E-2026-002",
    }).json()
    assert event["ok"] and event["type"] == "event"
    assert event["title"]
    assert event["target_url"].startswith("/yantai?event_id=")
    assert len(json.dumps(event, ensure_ascii=False)) < 1024

    layer = client.get("/api/entity/preview", params={
        "type": "layer", "id": "L5",
    }).json()
    assert layer["type"] == "layer" and layer["id"] == "L5_terrain_dem"
    assert "地形" in layer["title"]

    term = client.get("/api/entity/preview", params={"type": "term", "id": "F02"}).json()
    assert term["title"] == "新增开采面识别"

    bad = client.get("/api/entity/preview", params={"type": "event", "id": "NOPE"})
    assert bad.status_code == 200 and bad.json()["status"]

    client.cookies.clear()
    assert client.get("/api/entity/preview", params={
        "type": "event", "id": "YT-E-2026-002",
    }).status_code == 401