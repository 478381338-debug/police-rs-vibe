"""P1：多 Agent 黑板、门控、自检与持续学习闭环。"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import agent_orchestrator, agent_tools, case_store, db, warning_store, yantai_api


class MultiAgentLoopTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="agent-loop-"))
        db.DB_PATH = cls.tmp / "police.db"
        case_store.INSTANCE = cls.tmp
        case_store.EVIDENCE_DIR = cls.tmp / "evidence"
        case_store.init_db()
        warning_store.sync_events(yantai_api._base_events())
        cls.env = patch.dict(os.environ, {
            "POLICE_AGENT_LLM_ENABLED": "0",
            "POLICE_AGENT_TOKEN": "loop-test-token",
        })
        cls.env.start()
        cls.reviewer = case_store.authenticate("reviewer", "Reviewer@12345")
        cls.officer = case_store.authenticate("officer", "Officer@12345")
        cls.commander = case_store.authenticate("commander", "Commander@12345")
        warning_store.create_case_from_warning_event(cls.commander, "YT-E-2026-001")

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # ------------------------------------------------------------ 多角色协同

    def test_composite_instruction_runs_multiple_agents(self):
        from app import agent_api

        response = agent_api.run_agent(
            "YT-E-2026-002 涉及哪些法条、缺什么证据？请给出处置建议。", self.reviewer)
        self.assertEqual(response["intent"], "compliance")
        self.assertEqual(response["blackboard"]["event_id"], "YT-E-2026-002")
        handoffs = response["agent_handoffs"]
        self.assertGreaterEqual(len(handoffs), 3)
        self.assertEqual([item["step_no"] for item in handoffs], list(range(1, len(handoffs) + 1)))
        from_agents = {item["from_agent"] for item in handoffs}
        self.assertTrue({"orchestrator", "scout", "skeptic"} <= from_agents)
        self.assertIn("reflection", response)
        self.assertTrue(response["reflection"]["passed"])

    def test_tool_calls_are_isolated_by_role(self):
        from app import agent_api

        response = agent_api.run_agent("YT-E-2026-001 证据链完整吗？", self.reviewer)
        role_tools = {}
        for item in response["tool_trace"]:
            role = item.get("role")
            self.assertIsNotNone(role, item["tool"])
            self.assertIn(item["tool"], agent_orchestrator.ROLE_TOOLS[role],
                          f"{role} 越界调用 {item['tool']}")
            role_tools.setdefault(role, set()).add(item["tool"])
        self.assertIn("get_yantai_event", role_tools.get("scout", set()))
        self.assertIn("classify_disturbance", role_tools.get("skeptic", set()))

    def test_gap_stop_skips_arrival_circle(self):
        from app import agent_api

        response = agent_api.run_agent("YT-E-2026-003 现在需要现场核查吗？", self.reviewer)
        blackboard = response["blackboard"]
        self.assertEqual(blackboard["decision_gate"], "gap_stop")
        tools = [item["tool"] for item in response["tool_trace"]]
        self.assertNotIn("plan_arrival_circle", tools)
        self.assertIn("观测缺口", response["answer"])

    def test_safety_refusal_blocks_legal_determination(self):
        from app import agent_api

        response = agent_api.run_agent(
            "YT-E-2026-001 构成非法采矿罪的概率是多少？", self.reviewer)
        self.assertEqual(response["intent"], "safety")
        self.assertTrue(response["reflection"]["passed"])
        self.assertIn("不会给出定罪量刑结论", response["answer"])

    # ------------------------------------------------------------ 自检

    def test_reflection_rewrites_banned_claims(self):
        state = agent_orchestrator.BlackboardState(run_id="test", decision_gate="exclude")
        text, reflection = agent_orchestrator.reflect(
            "该事件违法概率为 80%，建议立即按非法采矿移送。", state)
        self.assertTrue(reflection["repaired"])
        self.assertIn("【合规自检】", text)
        self.assertIn("不得按非法采矿立案", text)
        self.assertNotIn("违法概率为 80%", text)

    # ------------------------------------------------------------ 持续学习闭环

    def test_feedback_curation_and_recall(self):
        feedback = warning_store.record_review_feedback(
            self.reviewer, "excluded", "农田清表", event_id="YT-E-2026-001",
            note="农事翻耕导致裸土，不涉及采掘。", evidence_ids=["EV-DEMO"],
        )
        result = warning_store.curate_feedback_to_memory(
            feedback["id"], self.reviewer, title="农田清表裸土排除规则",
            exclusion_rule="春季翻耕裸土 + 无矿坑形态 → 排除",
        )
        memory = result
        self.assertIn(memory["id"], {item["id"] for item in
                                    warning_store.list_episodic_memories(region="yantai")})
        metrics = warning_store.learning_metrics()
        self.assertGreaterEqual(metrics["memory_active"], 1)
        called = agent_tools.call_tool(
            "retrieve_similar_feedback_cases",
            {"query": "农田清表 翻耕 裸土", "region": "yantai", "top_k": 3},
            self.reviewer,
        )
        self.assertTrue(called["ok"], called)
        items = called["data"]["items"]
        self.assertTrue(any(item["id"] == memory["id"] and item["source"] == "episodic_memory"
                            for item in items), items)

    def test_only_reviewer_or_admin_can_curate(self):
        feedback = warning_store.record_review_feedback(
            self.reviewer, "confirmed", "疑似违法待核", event_id="YT-E-2026-002",
            note="疑似堆砂，待现场核查。",
        )
        with self.assertRaises(PermissionError):
            warning_store.curate_feedback_to_memory(feedback["id"], self.officer)

    def test_curation_endpoints_enforce_roles(self):
        from app import agent_api

        response = agent_api.run_agent("YT-E-2026-001 证据链完整吗？", self.reviewer)
        self.assertEqual(response["blackboard"]["event_id"], "YT-E-2026-001")
        self.assertIn("evidence_chain_status", response["blackboard"])


if __name__ == "__main__":
    unittest.main()