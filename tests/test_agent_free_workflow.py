"""免输案件自由对话工作流、地区检索与免费/华为云 AI 模式切换测试。"""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from app import agent_api, agent_orchestrator, agent_runtime, agent_tools

USER = {"id": 1, "username": "tester", "display_name": "测试员", "role": "admin", "active": True}


class AgentFreeWorkflowTests(unittest.TestCase):
    def test_analytics_without_case_or_event(self):
        with patch.object(agent_api, "_audit"):
            res = agent_api.run_agent("分析当前全部预警和案件的统计分布", USER)
        self.assertEqual(res["intent"], "analytics")
        self.assertEqual(res["execution_env"], "local_multi")
        self.assertFalse(res["timings"]["remote_attempted"])
        self.assertIn("免编号全域分析", res["answer"])
        self.assertIn("预警线索", res["answer"])
        self.assertIn("analytics", res["panel"])
        self.assertGreaterEqual(res["panel"]["analytics"]["events_total"], 1)
        tools = [item["tool"] for item in res["tool_trace"]]
        self.assertIn("list_yantai_events", tools)
        self.assertIn("list_cases", tools)

    def test_search_pending_events_and_unarchived_cases(self):
        with patch.object(agent_api, "_audit"):
            res_ev = agent_api.run_agent("找出所有待核查和高优先级的预警线索", USER)
            res_case = agent_api.run_agent("列出当前所有未归档的案件及状态", USER)
        self.assertEqual(res_ev["intent"], "search")
        self.assertIn("HZ-E-2026-001", res_ev["answer"])
        self.assertTrue(any(a.get("kind") == "focus_event" for a in res_ev["suggested_actions"]))

        self.assertEqual(res_case["intent"], "search")
        self.assertNotIn("已归档", res_case["answer"].split("命中的案件记录：")[-1])

    def test_search_known_region_and_subarea(self):
        with patch.object(agent_api, "_audit"):
            res_hz = agent_api.run_agent("查一下横州郁江附近有哪些线索和案件", USER)
            res_dg = agent_api.run_agent("查一下大沽夹河片区现在什么情况", USER)
        self.assertEqual(res_hz["intent"], "search")
        self.assertIn("HZ-E-2026-001", res_hz["answer"])
        self.assertEqual(res_dg["intent"], "search")
        self.assertIn("YT-E-2026-003", res_dg["answer"])

    def test_search_unknown_region_without_coords(self):
        with patch.object(agent_api, "_audit"):
            res = agent_api.run_agent("查一下青岛地区有没有预警", USER)
        self.assertEqual(res["intent"], "search")
        self.assertIn("暂无「青岛」地区的入库预警或案件", res["answer"])
        self.assertIn("经纬度", res["answer"])

    def test_search_unknown_region_with_coords_fetches_weather_and_terrain(self):
        real_call = agent_tools.call_tool

        def fake_call(name, args, user):
            if name == "get_weather_window":
                return {
                    "ok": True,
                    "tool": name,
                    "args": args,
                    "elapsed_ms": 5,
                    "data": {
                        "period": {"start": "2026-11-25", "end": "2026-12-09"},
                        "metrics": {
                            "precip_total_mm": 12.4,
                            "precip_max_daily_mm": 6.2,
                            "tmin_min_c": 3.1,
                            "tmax_max_c": 11.8,
                            "wind_max_kmh": 28.5,
                        },
                        "flags": ["dry_spell"],
                    },
                }
            if name == "get_terrain_context":
                return {
                    "ok": True,
                    "tool": name,
                    "args": args,
                    "elapsed_ms": 4,
                    "data": {"elevation_m": 42.5, "local_relief_m": 18.0, "approx_slope_deg": 4.2},
                }
            return real_call(name, args, user)

        with patch.object(agent_api, "_audit"), patch.object(agent_tools, "call_tool", side_effect=fake_call):
            res = agent_api.run_agent("查一下青岛 120.3826, 36.0671 附近有没有预警", USER)
        self.assertEqual(res["intent"], "search")
        self.assertIn("暂无「青岛」地区的入库预警或案件", res["answer"])
        self.assertIn("气象窗口", res["answer"])
        self.assertIn("12.40 mm", res["answer"])
        self.assertIn("地形背景", res["answer"])
        self.assertIn("42.5 m", res["answer"])
        tools = [item["tool"] for item in res["tool_trace"]]
        self.assertIn("get_weather_window", tools)
        self.assertIn("get_terrain_context", tools)
        self.assertEqual(res["panel"]["map"]["center"], [120.3826, 36.0671])

    def test_runtime_mode_override_cloud_success_and_fallback(self):
        env_patch = {
            "POLICE_AGENT_RUNTIME_MODE": "local_multi",
            "POLICE_AGENT_RUNTIME_POLICY": "demo_with_visible_fallback",
            "POLICE_AGENT_RUNTIME_URL": "https://example.invalid/runtimes/test/invocations",
            "POLICE_AGENT_RUNTIME_AUTH": "bearer",
            "POLICE_AGENT_RUNTIME_TOKEN": "dummy-token",
        }
        with patch.dict(os.environ, env_patch, clear=False), patch.object(agent_api, "_audit"):
            # 1) 默认走免费本地工作流
            res_free = agent_api.run_agent("分析当前全部预警和案件的统计分布", USER)
            self.assertEqual(res_free["execution_env"], "local_multi")
            self.assertFalse(res_free["timings"]["remote_attempted"])

            # 2) 切换到华为云 AI 成功
            fake_remote = agent_runtime.RemoteResult(
                answer="云端综合分析：当前共 5 条激活预警线索，请人工核查重点目标。",
                tool_trace=[],
                run_id="hw-run-001",
                status_code=200,
                contract="inputs",
                latency_ms=320,
            )
            with patch.object(agent_runtime, "call_runtime", return_value=fake_remote):
                res_cloud = agent_api.run_agent(
                    "分析当前全部预警和案件的统计分布", USER, runtime_mode="agentarts_primary"
                )
            self.assertEqual(res_cloud["execution_env"], "agentarts_runtime")
            self.assertEqual(res_cloud["runtime_mode"], "agentarts_primary")
            self.assertFalse(res_cloud["degraded"])
            self.assertTrue(res_cloud["timings"]["remote_attempted"])
            self.assertIn("云端综合分析", res_cloud["answer"])

            # 3) 切换到华为云 AI 超时 -> 自动显式回退免费工作流
            with patch.object(
                agent_runtime,
                "call_runtime",
                side_effect=agent_runtime.RuntimeTimeoutError("模拟云端超时"),
            ):
                res_fb = agent_api.run_agent(
                    "分析当前全部预警和案件的统计分布", USER, runtime_mode="agentarts_primary"
                )
            self.assertEqual(res_fb["execution_env"], "local_multi")
            self.assertTrue(res_fb["degraded"])
            self.assertEqual(res_fb["degraded_reason_code"], "timeout")
            self.assertIn("已触发本地回退（local_multi）", res_fb["answer"])
            self.assertIn("免编号全域分析", res_fb["answer"])

    def test_me_endpoint_exposes_available_modes(self):
        env_patch = {
            "POLICE_AGENT_RUNTIME_URL": "https://example.invalid/runtimes/test/invocations",
            "POLICE_AGENT_RUNTIME_AUTH": "aksk",
            "POLICE_AGENT_RUNTIME_AK": "ak-demo",
            "POLICE_AGENT_RUNTIME_SK": "sk-demo",
        }
        with patch.dict(os.environ, env_patch, clear=False):
            info = agent_api.me(USER)
        self.assertTrue(info["remote_configured"])
        ids = [m["id"] for m in info["available_modes"]]
        self.assertEqual(ids, ["local_multi", "agentarts_primary"])


if __name__ == "__main__":
    unittest.main()
