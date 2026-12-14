"""健康页云底座摘要与近 7 天运行统计：字段齐全、无敏感信息、鉴权生效。"""
import json

import pytest
from fastapi.testclient import TestClient

from app import agent_tools, case_store, db, main


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_MODE", "local_multi")
    monkeypatch.setenv("POLICE_AGENT_LLM_ENABLED", "0")
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    monkeypatch.setattr(agent_tools, "_EVENT_INDEX_CACHE", (0, {}))
    with TestClient(main.app) as c:
        yield c


def test_health_runtime_summary_has_no_secrets(client, monkeypatch):
    monkeypatch.setenv(
        "POLICE_AGENT_RUNTIME_URL",
        "https://secret-tenant.example.com/runtimes/app/invocations",
    )
    # 隔离快照不含 .env；显式给假凭据，避免测试依赖本机配置。
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_AUTH", "bearer")
    monkeypatch.setenv("POLICE_AGENT_RUNTIME_TOKEN", "unit-test-token")
    monkeypatch.setenv("POLICE_ASSIST_DAILY_BUDGET", "7")
    body = client.get("/api/health").json()
    assert {"runtime", "assist_budget", "mcp_readonly_tools", "lts_audit"} <= set(body)
    runtime = body["runtime"]
    assert runtime["remote_configured"] is True
    assert runtime["execution_env"] in ("agentarts_runtime", "agentarts_studio_preview", "local_multi")
    assert body["assist_budget"]["limit"] == 7
    assert 0 <= body["assist_budget"]["used"] <= 7
    assert body["assist_budget"]["remaining"] == 7 - body["assist_budget"]["used"]
    assert body["mcp_readonly_tools"] == len(agent_tools.TOOL_SPECS) >= 28
    dumped = json.dumps(body, ensure_ascii=False)
    for secret in ("secret-tenant", "https://", "PASSWORD", "SECRET", "AK", "SK"):
        assert secret not in dumped


def test_runtime_stats_requires_login_and_aggregates_real_runs(client):
    assert client.get("/api/yantai/learning/runtime-stats").status_code == 401
    assert client.post("/api/auth/login",
                       json={"username": "reviewer", "password": "Reviewer@12345"}).is_success
    empty = client.get("/api/yantai/learning/runtime-stats?days=7").json()
    assert empty["total_runs"] == 0 and empty["tool_calls"] == 0
    assert empty["window_days"] == 7 and empty["latency_ms"]["p50"] is None
    brief = client.post("/api/yantai/events/YT-E-2026-001/assist").json()
    assert brief["agent_run_id"]
    stats = client.get("/api/yantai/learning/runtime-stats?days=7").json()
    assert stats["total_runs"] >= 1 and stats["local_runs"] >= 1
    assert stats["tool_calls"] >= 1
    assert stats["latency_ms"]["p95"] is not None
    assert "platform-local-workflow" in stats["by_platform"]
    assert client.get("/api/yantai/learning/runtime-stats?days=0").status_code == 422

def test_verification_tier_annotation_and_filter(client):
    from app import yantai_api

    assert yantai_api._with_verification_tier({"id": "YT-E-2026-001"})["verification_tier"] == "negative_control"
    assert yantai_api._with_verification_tier(
        {"id": "YT-2025-EXP-01", "evidence_pack": "/x"})["verification_tier"] == "verified_2025_2026"
    assert yantai_api._with_verification_tier({"id": "YT-OTHER-1"})["verification_tier"] == "nrt_candidate"
    years = yantai_api._event_years({"change_period": "2025-05-20 → 2026-10-14"})
    assert years == {2025, 2026}

    response = client.get("/api/yantai/events", params={"verification_tier": "negative_control"})
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert items and all(e["verification_tier"] == "negative_control" for e in items)
    bad = client.get("/api/yantai/events", params={"verification_tier": "bogus"})
    assert bad.status_code == 400
