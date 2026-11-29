"""针对安全权限、Schema、LLM、编排与口径修复的回归测试。"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import (
    agent_llm,
    agent_orchestrator,
    agent_tools,
    case_store,
    db,
    legal,
    mcp_core,
    main,
    warning_store,
    yantai_api,
)


class SecurityAndFixesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="sec-fixes-"))
        db.DB_PATH = cls.tmp / "police.db"
        case_store.INSTANCE = cls.tmp
        case_store.EVIDENCE_DIR = cls.tmp / "evidence"
        case_store.init_db()
        warning_store.sync_events(yantai_api._events("all"))
        cls.env = patch.dict(os.environ, {
            "POLICE_AGENT_TOKEN": "sec-test-token",
            "POLICE_DEMO_MODE": "1",
        })
        cls.env.start()
        cls.client = TestClient(main.app)
        cls.client.__enter__()
        cls.commander = case_store.authenticate("commander", "Commander@12345")
        cls.officer = case_store.authenticate("officer", "Officer@12345")
        cls.reviewer = case_store.authenticate("reviewer", "Reviewer@12345")
        cls.case = warning_store.create_case_from_warning_event(cls.commander, "YT-E-2026-001")

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        cls.env.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_mcp_bearer_cannot_escalate_to_admin(self):
        user = mcp_core.resolve_mcp_user(
            headers={"authorization": "Bearer sec-test-token", "x-act-as-role": "admin"}
        )
        self.assertIsNotNone(user)
        self.assertEqual(user["role"], "reviewer")

    def test_event_case_and_write_endpoints_enforce_auth(self):
        self.assertEqual(self.client.post("/api/yantai/check").status_code, 401)
        self.assertEqual(
            self.client.post("/api/yantai/p07/detect", json={"now_item": "test"}).status_code,
            401,
        )
        detail = self.client.get("/api/yantai/events/YT-E-2026-001")
        self.assertEqual(detail.status_code, 200)
        self.assertTrue(detail.json()["case_ref"]["restricted"])
        self.assertEqual(detail.json()["feedback"], [])

        off_client = TestClient(main.app)
        off_client.post("/api/auth/login", json={"username": "officer", "password": "Officer@12345"})
        self.assertEqual(off_client.post("/api/yantai/check").status_code, 403)
        self.assertEqual(
            off_client.post("/api/yantai/p07/detect", json={"now_item": "test"}).status_code,
            403,
        )
        off_case = off_client.get("/api/yantai/events/YT-E-2026-001/case")
        self.assertTrue(off_case.json()["case"]["restricted"])

    def test_agent_tools_restrict_officer_case_and_trace(self):
        status = agent_tools.call_tool(
            "get_warning_event_case_status", {"event_id": "YT-E-2026-001"}, self.officer
        )
        self.assertTrue(status["ok"])
        self.assertTrue(status["data"]["case"].get("restricted"))

        run_id = warning_store.record_agent_run(
            platform="test", status="succeeded", case_id=self.case["id"], input_summary="secret"
        )
        self.assertTrue(run_id)
        trace = agent_tools.call_tool("get_agent_run_trace", {}, self.officer)
        self.assertTrue(trace["ok"])
        self.assertFalse(
            any(r.get("case_id") == self.case["id"] for r in trace["data"]["runs"])
        )

    def test_demo_login_and_no_hardcoded_html_passwords(self):
        for page in ("web/agent.html", "web/workspace.html"):
            html = Path(page).read_text(encoding="utf-8")
            self.assertNotIn("Commander@12345", html)
            self.assertNotIn("Reviewer@12345", html)
        demo_client = TestClient(main.app)
        ok_resp = demo_client.post("/api/auth/demo-login", json={"username": "reviewer"})
        self.assertEqual(ok_resp.status_code, 200, ok_resp.text)
        with patch.dict(os.environ, {"POLICE_DEMO_MODE": "0"}):
            blocked = demo_client.post("/api/auth/demo-login", json={"username": "reviewer"})
            self.assertEqual(blocked.status_code, 403)

    def test_llm_endpoint_and_forbidden_negation(self):
        with patch.dict(os.environ, {"POLICE_AGENT_LLM_URL": "https://api.modelarts-maas.com/v2"}):
            self.assertEqual(
                agent_llm._endpoint(),
                "https://api.modelarts-maas.com/v2/chat/completions",
            )
        self.assertFalse(agent_llm._has_unnegated_forbidden("本平台不得输出违法概率，也不判断是否构成犯罪。"))
        self.assertTrue(agent_llm._has_unnegated_forbidden("该地块违法概率为 90%。"))
        self.assertTrue(agent_llm._has_unnegated_forbidden("不能排除构成犯罪"))

    def test_tool_schemas_have_descriptions_and_support_hz(self):
        for name, spec in agent_tools.TOOL_SPECS.items():
            props = (spec.get("inputSchema") or {}).get("properties") or {}
            for pname, pspec in props.items():
                self.assertIn("description", pspec, f"{name}.{pname} 缺少 description")
        res = agent_tools.call_tool("score_evidence_sufficiency", {"event_id": "HZ-E-2026-001"}, self.reviewer)
        self.assertTrue(res["ok"], res)

    def test_review_preserves_activity_and_rollback_allows_recuration(self):
        before = warning_store.get_warning_event("YT-E-2026-002")["activity_status"]
        warning_store.record_warning_review(self.commander, "YT-E-2026-002", "非采掘变化", note="测试")
        after = warning_store.get_warning_event("YT-E-2026-002")
        self.assertEqual(after["activity_status"], before)
        self.assertEqual(after["disposition_status"], "已排除")

        fb = warning_store.record_review_feedback(
            self.reviewer, "excluded", "农田清表", event_id="YT-E-2026-002", note="回滚测试"
        )
        m1 = warning_store.curate_feedback_to_memory(fb["id"], self.reviewer, version="mem-test-v1")
        self.assertEqual(warning_store.deactivate_memory_version("mem-test-v1"), 1)
        m2 = warning_store.curate_feedback_to_memory(fb["id"], self.reviewer, version="mem-test-v2")
        self.assertNotEqual(m1["id"], m2["id"])

    def test_legal_cn_numbers_require_article_context(self):
        self.assertEqual(legal._numbers("两地一般情况"), set())
        self.assertEqual(legal._numbers("第三百四十二条"), {342})
        self.assertEqual(agent_orchestrator._find_unnegated("不能排除构成犯罪", "构成犯罪", window=6), [4])


if __name__ == "__main__":
    unittest.main()
