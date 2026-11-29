"""烟台预警事件到案件的闭环测试。

用临时实例目录建库，覆盖：事件入库、研判写库、建案去重、时间线、
复核反馈、Agent 轨迹落库和只读工具边界。
"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import case_store, db, main, warning_store, yantai_api


class WarningFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="warning-flow-"))
        db.DB_PATH = cls.tmp / "police.db"
        case_store.INSTANCE = cls.tmp
        case_store.EVIDENCE_DIR = cls.tmp / "evidence"
        case_store.init_db()
        warning_store.sync_events(yantai_api._base_events())
        cls.app = TestClient(main.app)
        cls.app.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.app.__exit__(None, None, None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _login(self, username, password):
        client = TestClient(main.app)
        resp = client.post("/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(resp.status_code, 200, resp.text)
        return client

    def test_full_chain(self):
        commander = self._login("commander", "Commander@12345")

        events = commander.get("/api/yantai/events")
        self.assertEqual(events.status_code, 200, events.text)
        payload = events.json()
        self.assertEqual(payload["event_store"], "warning_events")
        ids = {item["id"] for item in payload["items"]}
        self.assertEqual(ids, {"YT-E-2026-001", "YT-E-2026-002", "YT-E-2026-003"})

        review = commander.post(
            "/api/yantai/events/YT-E-2026-001/review",
            json={"decision": "非采掘变化", "note": "人工确认农田清表", "basis": "承包资料"},
        )
        self.assertEqual(review.status_code, 200, review.text)
        self.assertEqual(review.json()["event"]["disposition_status"], "已排除")

        draft = commander.post("/api/yantai/events/YT-E-2026-001/case-draft", json={})
        self.assertEqual(draft.status_code, 200, draft.text)
        case = draft.json()["case"]
        self.assertEqual(case["warning_event_id"], "YT-E-2026-001")
        self.assertEqual(case["case_origin"], "warning_event")

        dup = commander.post("/api/yantai/events/YT-E-2026-001/case-draft", json={})
        self.assertEqual(dup.status_code, 400)
        self.assertIn("已关联案件", dup.text)

        linked = commander.get("/api/cases/by-warning-event/YT-E-2026-001")
        self.assertTrue(linked.json()["has_case"])
        self.assertEqual(linked.json()["case"]["case_no"], case["case_no"])

        timeline = commander.get("/api/yantai/events/YT-E-2026-001/timeline")
        self.assertEqual(timeline.status_code, 200, timeline.text)
        kinds = [item["kind"] for item in timeline.json()["items"]]
        self.assertIn("warning_review", kinds)
        self.assertIn("case_created", kinds)

        anon_timeline = self.app.get("/api/yantai/events/YT-E-2026-001/timeline")
        self.assertEqual(anon_timeline.status_code, 200, anon_timeline.text)
        anon_payload = anon_timeline.json()
        anon_kinds = [item["kind"] for item in anon_payload["items"]]
        self.assertNotIn("case_created", anon_kinds)
        self.assertNotIn("task", anon_kinds)
        self.assertNotIn("evidence", anon_kinds)
        self.assertNotIn("verification", anon_kinds)
        self.assertEqual(
            set(anon_payload["case"].keys()),
            {"id", "case_no", "status"},
        )

        officer = self._login("officer", "Officer@12345")
        officer_timeline = officer.get("/api/yantai/events/YT-E-2026-001/timeline")
        self.assertEqual(officer_timeline.status_code, 200, officer_timeline.text)
        officer_kinds = [item["kind"] for item in officer_timeline.json()["items"]]
        self.assertNotIn("case_created", officer_kinds)
        officer_draft = officer.post("/api/yantai/events/YT-E-2026-002/case-draft", json={})
        self.assertEqual(officer_draft.status_code, 403)

        reviewer = self._login("reviewer", "Reviewer@12345")
        feedback = reviewer.post(
            f"/api/cases/{case['id']}/feedback",
            json={"verdict": "excluded", "reason_code": "农田清表", "note": "现场为农田清表"},
        )
        self.assertEqual(feedback.status_code, 200, feedback.text)
        self.assertEqual(feedback.json()["verdict"], "excluded")

        feedback_list = commander.get("/api/yantai/events/YT-E-2026-001/feedback")
        self.assertEqual(feedback_list.json()["stats"]["total"], 1)
        self.assertEqual(feedback_list.json()["items"][0]["reason_code"], "农田清表")

        chat = reviewer.post("/api/agent/chat", json={"message": "研判 YT-E-2026-003"})
        self.assertEqual(chat.status_code, 200, chat.text)
        self.assertIn("agent_run_id", chat.json())
        trace = warning_store.get_agent_run_trace(event_id="YT-E-2026-003")
        self.assertGreaterEqual(trace["count"], 1)
        self.assertTrue(trace["runs"][0]["tool_calls"])

        tool = warning_store.get_case_by_warning_event("YT-E-2026-001")
        self.assertEqual(tool["case_no"], case["case_no"])

    def test_agent_tools_read_only(self):
        from app import agent_tools

        user = case_store.authenticate("reviewer", "Reviewer@12345")
        self.assertNotIn("create_case", agent_tools.TOOL_SPECS)
        self.assertNotIn("dispatch_task", agent_tools.TOOL_SPECS)
        self.assertNotIn("upload_evidence", agent_tools.TOOL_SPECS)

        timeline = agent_tools.call_tool(
            "get_warning_event_timeline", {"event_id": "YT-E-2026-003"}, user
        )
        self.assertTrue(timeline["ok"], timeline)
        status = agent_tools.call_tool(
            "get_warning_event_case_status", {"event_id": "YT-E-2026-003"}, user
        )
        self.assertTrue(status["ok"], status)
        self.assertIn("disposition_status", status["data"])
        trace = agent_tools.call_tool("get_agent_run_trace", {}, user)
        self.assertTrue(trace["ok"], trace)


if __name__ == "__main__":
    unittest.main()