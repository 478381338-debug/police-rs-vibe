"""C03 只读 MCP 工具：范围校验、分页、越权与不写入。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app import agent_tools, material_impact, mcp_core, review_scope

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "data" / "eval_fixtures" / "02_更正回放输入.json"

USER = {"id": 7, "username": "reviewer_a", "role": "reviewer", "active": True}
OTHER = {"id": 8, "username": "reviewer_b", "role": "reviewer", "active": True}
SERVICE = {"id": 0, "username": "agent_service", "role": "reviewer", "active": True}


@pytest.fixture
def demo(tmp_path, monkeypatch):
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    store_path = tmp_path / "store.json"
    material_impact.seed_demo_store(fixture, store_path)
    monkeypatch.setenv("POLICE_MATERIAL_STORE", str(store_path))
    monkeypatch.setenv("POLICE_MATERIAL_DEMO_EVENTS", str(tmp_path / "demo_events.json"))
    agent_tools._MATERIAL_STORE_CACHE.update({"key": None, "store": None})
    scope = review_scope.resolve_scope(USER, region="demo", run_id="fixture-m1")
    issued = review_scope.issue_scope_ref(USER, scope)
    return {"store": store_path, "ref": issued["scope_ref"], "scope": scope,
            "expires_at": issued["expires_at"]}


def _file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_tools_require_scope(demo):
    for name in ("list_material_revisions", "get_revision_impact"):
        result = agent_tools.call_tool(name, {}, USER)
        assert result["ok"] is False
        assert result["error"]["code"] in ("scope_required", "bad_request")


def test_expired_scope_rejected(demo, monkeypatch):
    monkeypatch.setattr(review_scope, "_now", lambda: demo["expires_at"] + 1)
    result = agent_tools.call_tool("list_material_revisions",
                                   {"scope_ref": demo["ref"]}, USER)
    assert result["ok"] is False
    assert result["error"]["code"] == "scope_expired"


def test_list_and_pagination(demo):
    first = agent_tools.call_tool("list_material_revisions",
                                  {"scope_ref": demo["ref"], "limit": 1}, USER)
    assert first["ok"] is True
    data = first["data"]
    assert data["read_only"] is True
    assert data["limit"] == 1 and len(data["items"]) <= 1
    total = data["total"]
    second = agent_tools.call_tool("list_material_revisions",
                                   {"scope_ref": demo["ref"], "limit": 1,
                                    "offset": 1}, USER)
    assert second["ok"] is True
    assert second["data"]["total"] == total
    if total > 1:
        assert second["data"]["items"][0]["change_id"] != data["items"][0]["change_id"]


def test_impact_returns_visible_events_only(demo):
    result = agent_tools.call_tool("get_revision_impact",
                                   {"scope_ref": demo["ref"], "change_id": "cx2"}, USER)
    assert result["ok"] is True
    event_ids = [item["event_id"] for item in result["data"]["items"]]
    assert event_ids == ["B"]
    item = result["data"]["items"][0]
    assert item["assessment"] in ("support_changed", "support_lost")
    assert item["allowed_action"] == "request_review"
    assert item["requires_human"] is True
    assert item["fact_ids"] == ["obs-B"]


def test_impact_empty_subset_is_legal(demo):
    result = agent_tools.call_tool(
        "get_revision_impact",
        {"scope_ref": demo["ref"], "change_id": "cx2", "event_ids": ["A"]}, USER)
    assert result["ok"] is True
    assert result["data"]["total"] == 0
    assert result["data"]["items"] == []


def test_out_of_scope_event_rejected(demo):
    result = agent_tools.call_tool(
        "get_revision_impact",
        {"scope_ref": demo["ref"], "change_id": "cx2", "event_ids": ["Z"]}, USER)
    assert result["ok"] is False
    assert result["error"]["code"] == "scope_violation"


def test_unknown_change_does_not_leak(demo):
    result = agent_tools.call_tool(
        "get_revision_impact",
        {"scope_ref": demo["ref"], "change_id": "cx2; drop table"}, USER)
    assert result["ok"] is False
    assert result["error"]["code"] == "not_found"
    assert "cx3" not in result["error"]["message"]
    assert "cx2copy" not in result["error"]["message"]


def test_wrong_identity_cannot_use_scope(demo):
    result = agent_tools.call_tool("list_material_revisions",
                                   {"scope_ref": demo["ref"]}, OTHER)
    assert result["ok"] is False
    assert result["error"]["code"] == "scope_identity"


def test_tools_never_write(demo):
    before = _file_digest(demo["store"])
    agent_tools.call_tool("list_material_revisions", {"scope_ref": demo["ref"]}, USER)
    agent_tools.call_tool("get_revision_impact",
                          {"scope_ref": demo["ref"], "change_id": "cx2"}, USER)
    assert _file_digest(demo["store"]) == before
    assert list(Path(demo["store"]).parent.iterdir())


def test_jsonrpc_injects_connection_scope(demo):
    """MCP 连接头携带 scope_ref 时，工具参数可省略但范围仍被校验。"""
    body, _keep = mcp_core.handle_jsonrpc(
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
         "params": {"name": "get_revision_impact",
                    "arguments": {"change_id": "cx2"}}},
        user=dict(USER), scope_ref=demo["ref"])
    payload = body["result"]["structuredContent"]
    assert body["result"]["isError"] is False
    assert payload["data"]["total"] == 1
    assert payload["data"]["items"][0]["event_id"] == "B"


def test_jsonrpc_service_identity_needs_matching_scope(demo):
    service_scope = review_scope.resolve_scope(SERVICE, region="demo",
                                              run_id="fixture-m1")
    service_ref = review_scope.issue_scope_ref(SERVICE, service_scope)["scope_ref"]
    ok, _ = mcp_core.handle_jsonrpc(
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
         "params": {"name": "list_material_revisions", "arguments": {}}},
        user=dict(SERVICE), scope_ref=service_ref)
    assert ok["result"]["isError"] is False
    # 用户自己的范围不能给服务身份复用
    bad, _ = mcp_core.handle_jsonrpc(
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
         "params": {"name": "list_material_revisions", "arguments": {}}},
        user=dict(SERVICE), scope_ref=demo["ref"])
    assert "scope_identity" in bad["result"]["content"][0]["text"]


def test_tool_schemas_marked_read_only():
    names = set(agent_tools.TOOL_SPECS)
    assert {"list_material_revisions", "get_revision_impact"} <= names
    # create_data_request 仅生成纯内存资料补采规格草案（no_auto_purchase=True），不写业务库
    readonly_spec_helpers = {"create_data_request"}
    assert all(
        "write" not in name and "delete" not in name and ("create" not in name or name in readonly_spec_helpers)
        for name in names
    )
    spec_out = agent_tools.create_data_request({"gap_id": "G-TEST", "required_spec": {}}, [])
    assert spec_out.get("no_auto_purchase") is True
    schemas = {item["name"]: item for item in agent_tools.tool_schemas()}
    assert all(
        (item.get("annotations") or {}).get("readOnlyHint") is True
        and (item.get("annotations") or {}).get("destructiveHint") is False
        for item in schemas.values()
    )
    for name in ("list_material_revisions", "get_revision_impact"):
        assert schemas[name]["inputSchema"]["required"][0] == "scope_ref"


def test_demo_scope_only_for_service_identity(monkeypatch, tmp_path):
    """POLICE_DEMO_SCOPE_REF 只对服务身份生效；普通用户仍必须显式传范围。"""
    from app import material_impact

    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    store_path = tmp_path / "store.json"
    material_impact.seed_demo_store(fixture, store_path)
    monkeypatch.setenv("POLICE_MATERIAL_STORE", str(store_path))
    monkeypatch.setenv("POLICE_MATERIAL_DEMO_EVENTS", str(tmp_path / "demo_events.json"))
    agent_tools._MATERIAL_STORE_CACHE.update({"key": None, "store": None})
    service = {"id": 0, "username": "agent_service", "role": "reviewer", "active": True}
    scope = review_scope.resolve_scope(service, region="demo", run_id="fixture-m1")
    ref = review_scope.issue_scope_ref(service, scope)["scope_ref"]
    monkeypatch.setenv("POLICE_DEMO_SCOPE_REF", ref)

    ok = agent_tools.call_tool("list_material_revisions", {}, service)
    assert ok["ok"] is True
    denied = agent_tools.call_tool("list_material_revisions", {}, USER)
    assert denied["ok"] is False
    assert denied["error"]["code"] in ("scope_required", "scope_identity")
