"""P0：MCP JSON-RPC 端点（单条/批量/SSE/鉴权）与法条条号召回。"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import agent_tools, case_store, db, legal, main, mcp_core, warning_store, yantai_api

TOKEN = "mcp-test-token"
PROTOCOL = "2025-06-18"


class McpAndLegalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="mcp-test-"))
        db.DB_PATH = cls.tmp / "police.db"
        case_store.INSTANCE = cls.tmp
        case_store.EVIDENCE_DIR = cls.tmp / "evidence"
        case_store.init_db()
        warning_store.sync_events(yantai_api._base_events())
        cls.env = patch.dict(os.environ, {"POLICE_AGENT_TOKEN": TOKEN})
        cls.env.start()
        cls.client = TestClient(main.app)
        cls.client.__enter__()
        commander = case_store.authenticate("commander", "Commander@12345")
        warning_store.create_case_from_warning_event(commander, "YT-E-2026-001")

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        cls.env.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _rpc(self, payload, role: str | None = None, token: str | None = TOKEN, **headers):
        h = dict(headers)
        if token:
            h["Authorization"] = f"Bearer {token}"
        if role:
            h["X-Act-As-Role"] = role
        return self.client.post("/api/mcp", json=payload, headers=h)

    def _one(self, method: str, params: dict | None = None, role: str | None = None):
        resp = self._rpc({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, role=role)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body.get("jsonrpc"), "2.0")
        self.assertIn("result", body, body)
        return body["result"]

    # ------------------------------------------------------------ 协议

    def test_initialize_and_capabilities(self):
        result = self._one("initialize", {"protocolVersion": PROTOCOL, "capabilities": {}})
        self.assertEqual(result["protocolVersion"], PROTOCOL)
        self.assertEqual(result["serverInfo"]["name"], mcp_core.SERVER_INFO["name"])
        self.assertIn("tools", result["capabilities"])
        self.assertIn("resources", result["capabilities"])
        self.assertIn("prompts", result["capabilities"])

    def test_tools_list_is_read_only(self):
        result = self._one("tools/list")
        tools = result["tools"]
        self.assertEqual(len(tools), len(agent_tools.TOOL_SPECS))
        for tool in tools:
            self.assertTrue(tool["annotations"]["readOnlyHint"], tool["name"])
            self.assertFalse(tool["annotations"]["destructiveHint"], tool["name"])
        names = {tool["name"] for tool in tools}
        self.assertNotIn("create_case", names)
        self.assertNotIn("record_review_feedback", names)

    def test_resources_and_prompts(self):
        resources = self._one("resources/list")["resources"]
        uris = {item["uri"] for item in resources}
        self.assertEqual(uris, {
            "rs://events/yantai/overview",
            "rs://knowledge/negative-cases",
            "rs://model-card/p07-v2",
            "rs://layers/yantai/registry",
        })
        templates = self._one("resources/templates/list")["resourceTemplates"]
        self.assertEqual(templates[0]["uriTemplate"], "rs://events/{region}/{event_id}")
        self.assertEqual(templates[1]["uriTemplate"], "rs://skills/{name}")

        overview = self._one("resources/read", {"uri": "rs://events/yantai/overview"})
        payload = json.loads(overview["contents"][0]["text"])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["events_count"], 3)

        event = self._one("resources/read", {"uri": "rs://events/yantai/YT-E-2026-001"})
        event_payload = json.loads(event["contents"][0]["text"])
        self.assertEqual(event_payload["event"]["id"], "YT-E-2026-001")

        prompt = self._one("prompts/get", {
            "name": "sop_differential_diagnosis",
            "arguments": {"event_id": "YT-E-2026-002"},
        })
        text = prompt["messages"][0]["content"]["text"]
        self.assertIn("YT-E-2026-002", text)
        self.assertIn("gap_stop", text)

    def test_tools_call(self):
        result = self._one("tools/call", {"name": "get_yantai_event", "arguments": {"event_id": "YT-E-2026-003"}})
        self.assertFalse(result["isError"])
        data = result["structuredContent"]["data"]
        self.assertFalse(data["has_geometry"])
        self.assertEqual(data["disposition_status"], "待补资料")

    def test_batch_notification_and_sse(self):
        batch = self._rpc([
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ])
        self.assertEqual(batch.status_code, 200, batch.text)
        self.assertEqual(len(batch.json()), 2)

        note = self._rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(note.status_code, 202)
        self.assertEqual(note.content, b"")

        sse = self.client.post(
            "/api/mcp",
            json={"jsonrpc": "2.0", "id": 9, "method": "ping"},
            headers={"Authorization": f"Bearer {TOKEN}", "Accept": "text/event-stream"},
        )
        self.assertEqual(sse.status_code, 200, sse.text)
        self.assertIn("text/event-stream", sse.headers["content-type"])
        self.assertTrue(sse.text.startswith("event: message\ndata: "))
        self.assertIn("Mcp-Session-Id", sse.headers)

    def test_requires_token(self):
        resp = self.client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(resp.status_code, 401)
        health = self.client.get("/api/mcp/health")
        self.assertEqual(health.status_code, 401)

    def test_role_scoping(self):
        officer = self._one("tools/call", {"name": "list_cases", "arguments": {}}, role="officer")
        self.assertFalse(officer["isError"])
        self.assertEqual(officer["structuredContent"]["data"]["items"], [])
        reviewer = self._one("tools/call", {"name": "list_cases", "arguments": {}}, role="reviewer")
        self.assertGreaterEqual(len(reviewer["structuredContent"]["data"]["items"]), 1)

    def test_health(self):
        resp = self.client.get("/api/mcp/health", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["protocolVersion"], PROTOCOL)
        self.assertEqual(body["tools"], len(agent_tools.TOOL_SPECS))
        self.assertTrue(body["read_only"])

    # ------------------------------------------------------------ 法条

    def test_article_number_recall(self):
        for query in ("342", "刑法342", "第342条", "第三百四十二条"):
            result = legal.search(query)
            self.assertIsNotNone(result["primary"], query)
            self.assertEqual(result["primary"]["id"], "criminal-law-342", query)
        self.assertEqual(legal.search("二十七条")["primary"]["id"], "administrative-penalty-law-27")
        self.assertEqual(legal.search("五十条")["primary"]["id"], "criminal-procedure-law-50")

    def test_cn_to_int(self):
        self.assertEqual(legal.cn_to_int("三百四十二"), 342)
        self.assertEqual(legal.cn_to_int("二十七"), 27)
        self.assertEqual(legal.cn_to_int("五十"), 50)
        self.assertEqual(legal.cn_to_int("一百零五"), 105)
        self.assertIsNone(legal.cn_to_int("甲乙"))


if __name__ == "__main__":
    unittest.main()