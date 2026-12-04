"""P0 只读工具与工作流的轻量测试；不发外部网络请求。"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import agent_api, agent_tools, cache, case_store, db, warning_store, yantai_api, yantai_release

USER = {
    "id": 0,
    "username": "agent_service",
    "display_name": "智能体服务",
    "role": "reviewer",
    "active": True,
}


class AgentToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = Path(tempfile.mkdtemp(prefix="agent-tools-"))
        cls._orig_db = db.DB_PATH
        cls._orig_inst = case_store.INSTANCE
        cls._orig_evdir = case_store.EVIDENCE_DIR
        cls._orig_latest = yantai_release.LATEST_PATH
        db.DB_PATH = cls._tmp / "police.db"
        case_store.INSTANCE = cls._tmp
        case_store.EVIDENCE_DIR = cls._tmp / "evidence"
        yantai_release.LATEST_PATH = cls._tmp / "yantai_releases" / "LATEST.json"
        case_store.init_db()
        warning_store.sync_events(yantai_api._base_events())

    @classmethod
    def tearDownClass(cls):
        db.DB_PATH = cls._orig_db
        case_store.INSTANCE = cls._orig_inst
        case_store.EVIDENCE_DIR = cls._orig_evdir
        yantai_release.LATEST_PATH = cls._orig_latest
        with cache._MEM_LOCK:
            cache._MEM.clear()
        shutil.rmtree(cls._tmp, ignore_errors=True)

    def setUp(self):
        with cache._MEM_LOCK:
            cache._MEM.clear()

    def tearDown(self):
        with cache._MEM_LOCK:
            cache._MEM.clear()

    def test_registry_is_read_only(self):
        names = set(agent_tools.TOOL_SPECS)
        self.assertIn("list_yantai_events", names)
        self.assertIn("get_evidence_chain", names)
        self.assertIn("plan_arrival_circle", names)
        self.assertFalse(any(name.startswith(("create_", "add_", "review_", "archive_")) for name in names))
        self.assertEqual(len(agent_tools.tool_schemas()), len(names))

    def test_events_and_gap(self):
        result = agent_tools.call_tool("list_yantai_events", {}, USER)
        self.assertTrue(result["ok"])
        items = result["data"]["items"]
        self.assertEqual(len(items), 3)
        gap = agent_tools.call_tool("get_yantai_event", {"event_id": "YT-E-2026-003"}, USER)
        self.assertTrue(gap["ok"])
        self.assertFalse(gap["data"]["has_geometry"])
        self.assertEqual(gap["data"]["disposition_status"], "待补资料")

    def test_legal_and_checklist(self):
        legal = agent_tools.call_tool("search_legal", {"query": "采矿", "limit": 3}, USER)
        self.assertTrue(legal["ok"])
        self.assertGreaterEqual(legal["data"]["count"], 1)
        self.assertEqual(legal["data"]["review_status"], "draft_requires_legal_review")
        checklist = agent_tools.call_tool("get_legal_checklist", {"query": "农田清表", "limit": 3}, USER)
        self.assertTrue(checklist["ok"])
        self.assertGreaterEqual(len(checklist["data"]["checklist"]), 1)

    def test_assessment_is_v2_full_year(self):
        result = agent_tools.call_tool("get_p07_assessment", {"limit": 5}, USER)
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["candidate_count"], 68)
        self.assertEqual(result["data"]["candidate_area_ha"], 363.28)
        self.assertLessEqual(len(result["data"]["candidates"]), 5)

    def test_unknown_tool_is_rejected(self):
        result = agent_tools.call_tool("create_case", {}, USER)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "not_allowed")

    def test_workflow_discovery(self):
        with patch.object(agent_api, "_audit"):
            result = agent_api.run_agent("烟台现在有什么事件？", USER)
        self.assertEqual(result["intent"], "discovery")
        self.assertEqual(result["mode"], "workflow")
        self.assertIn("YT-E-2026-003", result["answer"])
        self.assertTrue(result["uncertainty"])
        self.assertTrue(result["citations"])
        tools = [item["tool"] for item in result["tool_trace"]]
        self.assertIn("list_yantai_events", tools)

    def test_workflow_compliance_negative_event(self):
        with patch.object(agent_api, "_audit"):
            result = agent_api.run_agent("YT-E-2026-002 涉及哪些法条、缺什么证据？", USER)
        self.assertEqual(result["intent"], "compliance")
        self.assertTrue(any(x in result["answer"] for x in ("待复核", "待补资料", "法制复核")))
        self.assertIn("草稿", result["answer"])
        self.assertIn("非法占用农用地", result["answer"])
        self.assertIn("不能反过来给农田清表定性", result["answer"])

    def test_workflow_dispatch_without_point(self):
        with patch.object(agent_api, "_audit"):
            result = agent_api.run_agent("30 分钟能到哪？", USER)
        self.assertEqual(result["intent"], "dispatch")
        self.assertIn("没有可用的点位", result["answer"])
        self.assertFalse(result["tool_trace"])

    def test_workflow_evidence_without_case(self):
        with patch.object(agent_api, "_audit"):
            result = agent_api.run_agent("案件证据链完整吗？", USER)
        self.assertEqual(result["intent"], "evidence")
        self.assertTrue(result["answer"])
        self.assertTrue(result["uncertainty"])


if __name__ == "__main__":
    unittest.main()