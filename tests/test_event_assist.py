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


def demo_login(client, role):
    assert client.post("/api/auth/demo-login", json={"username": role}).is_success


def test_review_recall_loop(client):
    event = "/api/yantai/events/YT-E-2026-001"
    other = "/api/yantai/events/YT-E-2026-003"
    assert client.post(event + "/assist").status_code == 401
    login(client, "reviewer")
    before = client.get(event).json()
    brief = client.post(event + "/assist").json()
    # R2：农田静态标签/单期线索只到 need_more，不再默认 exclude。
    assert brief["gate"] == "need_more" and brief["execution_env"] == "local_multi", brief
    assert isinstance(brief.get("latency_ms"), int) and brief["latency_ms"] >= 0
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
    curation = next(item for item in client.get(event + "/timeline").json()["items"]
                    if item["kind"] == "memory_curated")
    assert memory["id"] in curation["detail"] and feedback["id"] in curation["detail"]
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


def test_memory_threshold_conflict_version_and_export(client, monkeypatch):
    demo_login(client, "reviewer")
    event = "/api/yantai/events/YT-E-2026-001"
    assert client.get(event).status_code == 200
    excluded = client.post(event + "/feedback", json={
        "verdict": "excluded", "reason_code": "农田清表", "note": "同期农事对照"}).json()["feedback"]
    client.post(f"/api/yantai/feedback/{excluded['id']}/curate",
                json={"title": "同类图斑农事排除", "version": "v2026.12"})
    confirmed = client.post(event + "/feedback", json={
        "verdict": "confirmed", "reason_code": "其他", "note": "现场核实"}).json()["feedback"]
    client.post(f"/api/yantai/feedback/{confirmed['id']}/curate",
                json={"title": "同类图斑农事排除", "version": "v2026.12"})

    recall = agent_tools.retrieve_similar_feedback_cases("同类图斑农事排除", region="yantai")
    verdicts = {item["verdict"] for item in recall["items"] if item["source"] == "episodic_memory"}
    assert recall["conflict"] is True and {"confirmed", "excluded"} <= verdicts
    assert recall["conflict_note"]

    monkeypatch.setenv("POLICE_MEMORY_MIN_SIMILARITY", "0.99")
    filtered = agent_tools.retrieve_similar_feedback_cases("同类图斑农事排除", region="yantai")
    assert filtered["items"] == []
    monkeypatch.delenv("POLICE_MEMORY_MIN_SIMILARITY")

    inconclusive = client.post(event + "/feedback", json={
        "verdict": "inconclusive", "reason_code": "云影或观测质量不足", "note": "云量过高"}).json()["feedback"]
    exported = client.get("/api/yantai/learning/feedback-export").json()
    assert any(item["feedback_id"] == inconclusive["id"] for item in exported["items"])
    assert all("reviewer_name" not in item for item in exported["items"])

    demo_login(client, "officer")
    assert client.post("/api/yantai/learning/memory/v2026.12/deactivate").status_code == 403
    assert client.get("/api/yantai/learning/feedback-export").status_code == 403
    demo_login(client, "admin")
    assert client.post("/api/yantai/learning/memory/v2026.12/deactivate").json()["deactivated"] >= 2
    after = agent_tools.retrieve_similar_feedback_cases("同类图斑农事排除", region="yantai")
    assert not any(item["source"] == "episodic_memory" for item in after["items"])


def test_assist_role_rate_and_single_flight(client, monkeypatch):
    from app import cache

    event = "/api/yantai/events/YT-E-2026-001"
    run_id = client.get(event).json()["run_id"]
    demo_login(client, "officer")
    assert client.post(event + "/assist").status_code == 403

    demo_login(client, "reviewer")
    user_id = client.get("/api/auth/me").json()["user"]["id"]
    cache.delete(f"rate:assist:user:{user_id}")
    cache.delete("rate:assist:global")
    monkeypatch.setenv("POLICE_RATE_ASSIST_PER_USER_PER_MIN", "1")
    assert client.post(event + "/assist").status_code == 200
    assert client.post(event + "/assist").status_code == 429

    monkeypatch.delenv("POLICE_RATE_ASSIST_PER_USER_PER_MIN")
    cache.delete(f"rate:assist:user:{user_id}")
    cache.delete("rate:assist:global")
    lock = f"assist:YT-E-2026-001:{run_id}"
    token = cache.acquire_lock(lock, ttl=30)
    try:
        assert client.post(event + "/assist").status_code == 429
    finally:
        cache.release_lock(lock, token)


def test_assist_daily_budget_circuit(monkeypatch):
    from datetime import datetime, timezone

    from app import cache, yantai_api

    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    key = f"assist:budget:{day}"
    cache.delete(key)
    monkeypatch.setenv("POLICE_ASSIST_DAILY_BUDGET", "1")
    assert yantai_api._assist_budget_ok()[0] is True
    assert yantai_api._assist_budget_ok()[0] is False
    cache.delete(key)


@pytest.mark.parametrize("fact", [None, {"id": "other", "run_id": "batch"}, {"id": "E", "run_id": "old"}])
def test_unverified_source(fact):
    event = {"id": "E", "run_id": "batch", "geometry": {"type": "Point"}}
    result = {"tool_trace": [{"tool": "get_yantai_event", "ok": True, "data": fact}]}
    assert event_assist.make_brief(event, result)["gate"] == "unverified"


def test_parse_cloud_plugin_end_and_make_brief():
    """按 C1 实测形态回放：工具名在 content 或 content.result，缺省 ok 视为成功。"""
    from app import agent_runtime

    sse = "\n".join([
        'data: {"event":"plugin_end","content":{"result":{"tool":"get_yantai_event",'
        '"ok":true,"args":{"event_id":"YT-E-2026-001"},"data":{"id":"YT-E-2026-001",'
        '"run_id":"batch-1","window":"2026-11-01~2026-11-11",'
        '"counter_evidence":["同期农事记录"],"missing":["承包资料"],'
        '"recommended_actions":["核对农事台账"]}}}}',
        'data: {"event":"plugin_end","content":{"tool":"classify_disturbance",'
        '"result":{"event_id":"YT-E-2026-001","decision":"exclude",'
        '"rationale":"同期农事资料可解释变化"}}}',
        'data: {"event":"plugin_end","content":{"result":{'
        '"tool":"retrieve_similar_feedback_cases","output":{"items":[{"id":"MEM-1",'
        '"source":"episodic_memory","title":"农事排除案例","version":"v2026.12"}]}}}}',
        'data: {"event":"summary_response","content":"已核对事件与工具回执。"}',
    ])
    parsed = agent_runtime.parse_sse_response(sse)
    by_tool = {item["tool"]: item for item in parsed["tool_trace"]}
    assert all(item["ok"] is True for item in parsed["tool_trace"])
    assert by_tool["classify_disturbance"]["data"]["decision"] == "exclude"
    assert by_tool["retrieve_similar_feedback_cases"]["data"]["items"][0]["id"] == "MEM-1"

    event = {"id": "YT-E-2026-001", "run_id": "batch-1",
             "geometry": {"type": "Polygon"}, "observation_status": "ok"}
    brief = event_assist.make_brief(event, {
        **parsed, "agent_run_id": "ARUN-CLOUD-1", "as_of": "2026-12-07T00:00:00Z",
        "execution_env": "agentarts_runtime",
    })
    assert brief["gate"] == "exclude"
    assert brief["source_run_id"] == "batch-1"
    assert brief["counter"] == ["同期农事记录"]
    assert brief["memories"][0]["id"] == "MEM-1"


def test_plugin_end_error_is_not_ok():
    from app import agent_runtime

    parsed = agent_runtime.parse_sse_response(
        'data: {"event":"plugin_end","content":{"result":{"tool":"get_yantai_event",'
        '"error":"upstream_timeout"}}}\n'
        'data: {"event":"summary_response","content":"回执失败"}\n'
    )
    assert parsed["tool_trace"][0]["ok"] is False
    assert parsed["tool_trace"][0]["error"] == "upstream_timeout"
