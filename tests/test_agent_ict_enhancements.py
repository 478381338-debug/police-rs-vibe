"""华为 ICT 赛题 2 增强项验收：班次补查意图、SSE 真流式、后置溯源核验、多轮会话与一致性。"""
from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import (
    agent_api,
    agent_orchestrator,
    agent_runtime,
    agent_skills,
    agent_tools,
    case_store,
    db,
    main,
    mcp_core,
    warning_store,
    yantai_api,
)
from scripts import check_agent_consistency


class _StreamingSseResponse:
    def __init__(self, lines: list[bytes]):
        self._buf = io.BytesIO(b"".join(lines))
        self.status = 200
        self.headers = {"Content-Type": "text/event-stream; charset=utf-8"}

    def readline(self) -> bytes:
        return self._buf.readline()

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class AgentIctEnhancementsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="agent-ict-"))
        db.DB_PATH = cls.tmp / "police.db"
        case_store.INSTANCE = cls.tmp
        case_store.EVIDENCE_DIR = cls.tmp / "evidence"
        case_store.init_db()
        warning_store.sync_events(yantai_api._base_events())
        cls.env = patch.dict(os.environ, {
            "POLICE_AGENT_LLM_ENABLED": "0",
            "POLICE_AGENT_RUNTIME_MODE": "local_multi",
            "POLICE_DEMO_MODE": "1",
            "POLICE_AGENT_TOKEN": "ict-test-token",
        })
        cls.env.start()
        cls.reviewer = case_store.authenticate("reviewer", "Reviewer@12345")
        cls.commander = case_store.authenticate("commander", "Commander@12345")
        cls.client = TestClient(main.app)
        cls.client.__enter__()
        assert cls.client.post("/api/auth/login", json={
            "username": "reviewer", "password": "Reviewer@12345",
        }).is_success

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        cls.env.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_consistency_script_passes(self):
        report = check_agent_consistency.check_consistency()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["tool_count"], 33)
        self.assertEqual(report["role_covered"], 33)
        self.assertGreaterEqual(report["skill_count"], 6)
        self.assertGreaterEqual(report["prompt_count"], 5)

    def test_review_plan_intent_and_readonly_preview(self):
        before = warning_store.list_review_plans() if hasattr(warning_store, "list_review_plans") else []
        res = agent_api.run_agent(
            "按 1 景影像、30 分钟内业生成烟台当前候选的班次补查计划草案。",
            self.reviewer,
        )
        self.assertEqual(res["intent"], "review_plan")
        tools = [item["tool"] for item in res["tool_trace"]]
        self.assertIn("get_review_plan_context", tools)
        self.assertIn("班次补查只读草案", res["answer"])
        self.assertTrue(res["reflection"]["passed"])
        self.assertIn("review-plan", [s["name"] for s in res["skills_applied"]])
        after = warning_store.list_review_plans() if hasattr(warning_store, "list_review_plans") else []
        self.assertEqual(len(before), len(after))

    def test_remote_sse_incremental_events_and_grounding_check(self):
        sse_lines = [
            b'data: {"event":"reasoning","reasoning":"Need to check YT-E-2026-001"}\n\n',
            b'data: {"event":"plugin_start","name":"get_yantai_event"}\n\n',
            b'data: {"event":"plugin_end","content":{"tool":"get_yantai_event","ok":true,"data":{"id":"YT-E-2026-001","area_ha":0.54}}}\n\n',
            b'data: {"event":"summary_response","content":"YT-E-2026-001 \xe9\x9d\xa2\xe7\xa7\xaf\xe4\xb8\xba 0.54 ha\xef\xbc\x8c\xe4\xbd\x86\xe5\x8f\xa6\xe6\x9c\x89 999 \xe5\x85\xac\xe9\xa1\xb7\xe6\x9c\xaa\xe6\xa0\xb8\xe9\xaa\x8c\xe3\x80\x82"}\n\n',
            b"data: [DONE]\n\n",
        ]
        streamed: list[tuple[str, dict]] = []
        env = {
            "POLICE_AGENT_RUNTIME_MODE": "agentarts_primary",
            "POLICE_AGENT_RUNTIME_URL": "https://runtime.example.com/invocations",
            "POLICE_AGENT_RUNTIME_AUTH": "bearer",
            "POLICE_AGENT_RUNTIME_TOKEN": "tok",
        }
        with patch.dict(os.environ, env, clear=False), \
                patch.object(agent_orchestrator.urllib.request, "urlopen",
                             return_value=_StreamingSseResponse(sse_lines)):
            res = agent_orchestrator.run(
                "查询 YT-E-2026-001 面积", self.reviewer,
                on_event=lambda t, p: streamed.append((t, p)),
            )
        self.assertEqual(res["execution_env"], agent_runtime.EXEC_RUNTIME)
        ev_types = [t for t, _ in streamed]
        self.assertIn("stage_start", ev_types)
        self.assertIn("thought", ev_types)
        kinds = [f["kind"] for f in res.get("post_filter") or []]
        self.assertIn("ungrounded_numbers", kinds)
        self.assertFalse(res["reflection"]["checks"]["remote_numbers_grounded"])
        self.assertTrue(any("999 公顷" in u for u in res["uncertainty"]))

    def test_session_history_and_coreference_inheritance(self):
        sid = "sess-ict-coref-1"
        first = self.client.post("/api/agent/chat", json={
            "message": "分析 YT-E-2026-001 当前状态",
            "session_id": sid,
            "runtime_mode": "local_multi",
        })
        self.assertEqual(first.status_code, 200, first.text)
        second = self.client.post("/api/agent/chat", json={
            "message": "刚才那个事件涉及哪些法条？",
            "session_id": sid,
            "runtime_mode": "local_multi",
        })
        self.assertEqual(second.status_code, 200, second.text)
        body2 = second.json()
        self.assertEqual(body2["context"]["event_id"], "YT-E-2026-001")
        self.assertTrue(body2["blackboard"]["session_context"].get("inherited"))

        sessions_resp = self.client.get("/api/agent/sessions")
        self.assertEqual(sessions_resp.status_code, 200)
        sessions = sessions_resp.json()["sessions"]
        self.assertTrue(any(s["session_id"] == sid and s["turn_count"] >= 2 for s in sessions))

        hist_resp = self.client.get(f"/api/agent/sessions/{sid}")
        self.assertEqual(hist_resp.status_code, 200)
        self.assertGreaterEqual(hist_resp.json()["count"], 2)

    def test_new_mcp_prompts_work(self):
        for name, args in (
            ("sop_change_detection", {"event_id": "YT-E-2026-002"}),
            ("sop_review_plan", {"event_id": "YT-E-2026-001"}),
        ):
            res = mcp_core.get_prompt(name, args)
            text = res["messages"][0]["content"]["text"]
            self.assertIn("YT-E-2026", text)

    def test_new_skills_loaded(self):
        skills = {s["name"] for s in agent_skills.load_skills(refresh=True)}
        self.assertIn("review-plan", skills)
        self.assertGreaterEqual(len(skills), 6)


if __name__ == "__main__":
    unittest.main()
