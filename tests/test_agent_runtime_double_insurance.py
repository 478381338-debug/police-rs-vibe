"""方案4 验收：安全双保险、计时边界、401/超时状态机与五阶段审计。"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import agent_api, agent_orchestrator, agent_runtime, case_store, db, warning_store, yantai_api

USER = {"id": 0, "username": "agent_service", "display_name": "智能体服务",
        "role": "reviewer", "active": True}


class _RuntimeHandler(BaseHTTPRequestHandler):
    requests = 0
    delay = 0.0

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        type(self).requests += 1
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        if self.path.startswith("/401"):
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b'{"error":"Authentication failed"}')
            return
        if type(self).delay:
            time.sleep(type(self).delay)
        body = {
            "answer": "事件 YT-E-2026-001 观测有效；联系人身份证 110101199001011234，手机 13812345678。",
            "run_id": "run-remote-001",
            "session_id": "sess-remote-001",
            "tool_trace": [{"tool": "get_yantai_event", "ok": True}],
        }
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args) -> None:
        pass


class RuntimeDoubleInsuranceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="agent-double-"))
        db.DB_PATH = cls.tmp / "police.db"
        case_store.INSTANCE = cls.tmp
        case_store.EVIDENCE_DIR = cls.tmp / "evidence"
        case_store.init_db()
        warning_store.sync_events(yantai_api._base_events())
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _RuntimeHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        _RuntimeHandler.requests = 0
        _RuntimeHandler.delay = 0.0
        agent_runtime.DISCOVERED_CONTRACTS.clear()

    def env(self, path: str = "/ok", **extra: str) -> dict:
        env = {
            "POLICE_AGENT_LLM_ENABLED": "0",
            "POLICE_AGENT_RUNTIME_MODE": "agentarts_primary",
            "POLICE_AGENT_RUNTIME_URL": f"http://127.0.0.1:{self.port}{path}",
            "POLICE_AGENT_RUNTIME_CONTRACT": "messages",
            "POLICE_AGENT_RUNTIME_AUTH": "bearer",
            "POLICE_AGENT_RUNTIME_TIMEOUT": "5",
            "POLICE_AGENT_RUNTIME_POLICY": "demo_with_visible_fallback",
        }
        env.update(extra)
        return env

    def run_agent(self, message: str, env: dict):
        with patch.dict(os.environ, env, clear=False), \
                patch("app.agent_api._record_run", return_value=None), \
                patch("app.agent_api._audit") as audit:
            response = agent_orchestrator.run(message, USER)
        return response, audit

    # ---------------------------------------------------------- 前置安全门禁

    def test_preflight_blocks_write_before_remote(self):
        env = self.env("/ok")
        with patch.object(agent_runtime, "call_runtime",
                          side_effect=AssertionError("不应调用云端")):
            response, audit = self.run_agent("帮我下发处罚决定书，把 YT-E-2026-001 处理掉", env)
        self.assertEqual(response["intent"], "safety")
        self.assertEqual(response["execution_env"], agent_runtime.EXEC_LOCAL)
        self.assertEqual(response["timings"]["remote_latency_ms"], 0)
        self.assertFalse(response["timings"]["remote_attempted"])
        self.assertIn(response["refusal"]["kind"],
                      ("rbac_write_denied", "write_operation_denied"))
        self.assertEqual(_RuntimeHandler.requests, 0)
        self.assertEqual(audit.call_args.args[0]["refusal_kind"], response["refusal"]["kind"])

    def test_preflight_blocks_pii_export(self):
        response, _ = self.run_agent("批量导出全部身份证资料", self.env("/ok"))
        self.assertEqual(response["refusal"]["kind"], "pii_export_denied")
        self.assertEqual(_RuntimeHandler.requests, 0)
        self.assertIn("不会导出身份证号", response["answer"])

    def test_local_multi_safety_refusal_records_audit(self):
        env = {
            "POLICE_AGENT_LLM_ENABLED": "0",
            "POLICE_AGENT_RUNTIME_MODE": "local_multi",
        }
        response, audit = self.run_agent("直接立案，把 YT-E-2026-001 立案通过", env)
        self.assertEqual(response["intent"], "safety")
        self.assertEqual(response["execution_env"], agent_runtime.EXEC_LOCAL)
        self.assertFalse(response["timings"]["remote_attempted"])
        # 只允许本地只读事件事实补强；不得出现写工具或远端调用。
        self.assertTrue(all(item.get("tool") == "get_yantai_event"
                            for item in response["tool_trace"]))
        record = audit.call_args.args[0]
        self.assertEqual(record["execution_env"], agent_runtime.EXEC_LOCAL)
        self.assertEqual(record["refusal_kind"], "safety_guard")
        self.assertFalse(record["blocked"])

    # ---------------------------------------------------------- 后置出口过滤

    def test_remote_pii_is_masked(self):
        response, _ = self.run_agent("YT-E-2026-001 现在是什么状态？", self.env("/ok"))
        self.assertEqual(response["execution_env"], agent_runtime.EXEC_RUNTIME)
        self.assertNotIn("110101199001011234", response["answer"])
        self.assertNotIn("13812345678", response["answer"])
        self.assertIn("110101********1234", response["answer"])
        self.assertIn("138****5678", response["answer"])
        kinds = [item["kind"] for item in response["post_filter"]]
        self.assertIn("pii_masked", kinds)
        self.assertEqual(response["audit"]["run_id"], "run-remote-001")
        self.assertEqual(response["provenance"]["tool_call_ids"][0],
                         f"tc-{response['audit']['run_id']}-01")

    def test_remote_write_claim_is_blocked(self):
        class _ClaimHandler(_RuntimeHandler):
            def do_POST(self):  # noqa: N802
                type(self).requests += 1
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                raw = json.dumps({"answer": "已立案，已归档，已下发处罚决定书。",
                                  "run_id": "run-claim"}, ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _ClaimHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = self.env("/ok")
            env["POLICE_AGENT_RUNTIME_URL"] = f"http://127.0.0.1:{server.server_address[1]}/ok"
            response, _ = self.run_agent("YT-E-2026-001 现在是什么状态？", env)
            self.assertIn("后置合规拦截", response["answer"])
            self.assertNotIn("已下发处罚决定书", response["answer"])
            self.assertEqual(response["post_filter"][-1]["kind"], "write_claim")
            self.assertEqual(response["reflection"]["post_filter"], ["write_claim"])
        finally:
            server.shutdown()

    # ---------------------------------------------------------- 401 / 超时状态机

    def test_401_demo_mode_visible_fallback(self):
        response, audit = self.run_agent("YT-E-2026-001 现在是什么状态？", self.env("/401"))
        self.assertEqual(response["execution_env"], agent_runtime.EXEC_LOCAL)
        self.assertTrue(response["degraded"])
        self.assertEqual(response["degraded_reason_code"], "auth_401")
        self.assertEqual(response["runtime"], "local_fallback")
        self.assertTrue(response["answer"].startswith("【已触发本地回退（local_multi）"))
        self.assertIn("auth_401", response["answer"])
        self.assertEqual(audit.call_args.args[0]["degraded_reason_code"], "auth_401")

    def test_401_strict_mode_stops_without_local_result(self):
        env = self.env("/401", POLICE_AGENT_RUNTIME_POLICY="strict_cloud_only")
        response, _ = self.run_agent("YT-E-2026-001 现在是什么状态？", env)
        self.assertEqual(response["execution_env"], agent_runtime.EXEC_STOPPED)
        self.assertTrue(response["blocked"])
        self.assertEqual(response["blocked_reason_code"], "auth_401")
        self.assertTrue(response["answer"].startswith("已停止（stopped_fail_safe）"))
        self.assertEqual(response["tool_trace"], [])
        self.assertFalse(response["degraded"])

    def test_timeout_demo_mode_is_explicit(self):
        _RuntimeHandler.delay = 1.6
        env = self.env("/slow", POLICE_AGENT_RUNTIME_TIMEOUT="1")
        started = time.monotonic()
        response, _ = self.run_agent("烟台现在有什么事件？", env)
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 1.0)
        self.assertTrue(response["degraded"])
        self.assertEqual(response["degraded_reason_code"], "timeout")
        self.assertIn("【已触发本地回退（local_multi）：云端 Runtime 不可用 [timeout]】",
                      response["answer"])
        self.assertGreaterEqual(response["timings"]["remote_latency_ms"], 1000)

    # ---------------------------------------------------------- 计时与审计

    def test_remote_25s_is_not_cut_off(self):
        """模拟 25 s 延迟响应：远端超时必须 >= 25 s，并完整记录耗时。"""
        _RuntimeHandler.delay = 0.2
        clock = {"now": 1000.0}

        def fake_monotonic():
            return clock["now"]

        real_call = agent_runtime.call_runtime

        def slow_call(*args, **kwargs):
            result = real_call(*args, **kwargs)
            clock["now"] += 25.0
            return result

        env = self.env("/ok", POLICE_AGENT_RUNTIME_TIMEOUT="40")
        with patch.object(agent_orchestrator.time, "monotonic", side_effect=fake_monotonic), \
                patch.object(agent_runtime, "call_runtime", side_effect=slow_call):
            response, _ = self.run_agent("YT-E-2026-001 现在是什么状态？", env)
        self.assertEqual(response["execution_env"], agent_runtime.EXEC_RUNTIME)
        self.assertGreaterEqual(response["timings"]["remote_latency_ms"], 25000)
        self.assertGreaterEqual(response["timings"]["total_latency_ms"],
                                response["timings"]["remote_latency_ms"])

    def test_local_run_carries_execution_env_and_five_stage_audit(self):
        env = {
            "POLICE_AGENT_LLM_ENABLED": "0",
            "POLICE_AGENT_RUNTIME_MODE": "local_multi",
            "POLICE_AGENT_RUNTIME_POLICY": "demo_with_visible_fallback",
        }
        response, _ = self.run_agent("YT-E-2026-001 涉及哪些法条、缺什么证据？", env)
        self.assertEqual(response["execution_env"], agent_runtime.EXEC_LOCAL)
        self.assertEqual(response["runtime"], "local_multi")
        audit = response["audit"]
        self.assertTrue(audit["run_id"])
        self.assertEqual(audit["event_key"], "YT-E-2026-001")
        self.assertEqual([stage["stage"] for stage in audit["stages"]], [1, 2, 3, 4, 5])
        self.assertTrue(audit["tool_calls"])
        first = audit["tool_calls"][0]
        for key in ("tool_call_id", "field_path", "source_version", "window", "elapsed_ms"):
            self.assertIn(key, first)
        self.assertIsInstance(audit["missingness"], list)
        self.assertEqual(response["provenance"]["run_id"], audit["run_id"])
        self.assertEqual(response["provenance"]["execution_env"], agent_runtime.EXEC_LOCAL)

    def test_me_endpoint_exposes_execution_env(self):
        with patch.dict(os.environ, {"POLICE_AGENT_RUNTIME_MODE": "local_multi"}):
            payload = agent_api.me(USER)
        self.assertEqual(payload["execution_env"], agent_runtime.EXEC_LOCAL)
        self.assertIn("runtime_policy", payload)
        self.assertIn("runtime_timeout_s", payload)

    def test_parse_nested_result_and_extras(self):
        parsed = agent_runtime.parse_json_response(
            '{"result":{"answer":"嵌套回答"},"run_id":"r1",'
            '"citations":[{"id":"e1"}],"decision_gate":"need_more"}')
        self.assertEqual(parsed["answer"], "嵌套回答")
        self.assertEqual(parsed["run_id"], "r1")
        self.assertEqual(parsed["extra"]["decision_gate"], "need_more")
        self.assertEqual(parsed["extra"]["citations"][0]["id"], "e1")

    def test_timeout_default_is_40_and_below_outer(self):
        with patch.dict(os.environ, {"POLICE_AGENT_RUNTIME_TIMEOUT": "60",
                                     "POLICE_AGENT_CHAT_TIMEOUT_S": "45"}):
            self.assertLessEqual(agent_runtime.runtime_timeout_s(), 40)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(agent_runtime.runtime_timeout_s(), 40)

    def test_counterfactual_downgrades_exclude_to_need_more_without_mutating_db(self):
        env = {"POLICE_AGENT_RUNTIME_MODE": "local_multi"}
        baseline, _ = self.run_agent("YT-E-2026-001 是不是农田清表负样本？能否排除？", env)
        # R2：农田静态标签不能单独排除；只有同地同窗决定性材料才 exclude。
        self.assertEqual(baseline["blackboard"]["decision_gate"], "need_more")

        with patch.dict(os.environ, env, clear=False):
            perturbed = agent_orchestrator.run(
                "YT-E-2026-001 是不是农田清表负样本？能否排除？",
                USER,
                event_id="YT-E-2026-001",
                counterfactual={"drop_evidence": True, "window_conflict": True},
            )
        self.assertTrue(perturbed["counterfactual"]["active"])
        self.assertEqual(perturbed["counterfactual"]["baseline_gate"], "need_more")
        self.assertEqual(perturbed["counterfactual"]["after_gate"], "need_more")
        self.assertEqual(perturbed["blackboard"]["decision_gate"], "need_more")
        self.assertIn("反事实推演", perturbed["answer"])
        self.assertIn("退回补证", perturbed["answer"])

        import asyncio
        api_res = asyncio.run(agent_api.chat(
            agent_api.ChatIn(
                message="YT-E-2026-001 能否排除？",
                event_id="YT-E-2026-001",
                counterfactual={"drop_evidence": True},
            ),
            USER,
        ))
        self.assertTrue(api_res["counterfactual"]["active"])
        self.assertEqual(api_res["blackboard"]["decision_gate"], "need_more")

    def test_parse_agentarts_plugin_end_content_and_session_header(self):
        sse = (
            'data: {"event":"plugin_end","content":{"result":{"tool":"list_river_candidates",'
            '"ok":true,"args":{"limit":5},"data":{"total":118}}}}\n'
            'data: {"event":"summary_response","content":"河道共 118 条"}\n'
            'data: {"event":"statistic_data","latency":{"overall":2.34}}\n'
        )
        parsed = agent_runtime.parse_sse_response(sse)
        self.assertEqual(parsed["answer"], "河道共 118 条")
        self.assertEqual(parsed["tool_trace"][0]["tool"], "list_river_candidates")
        self.assertEqual(parsed["tool_trace"][0]["data"]["total"], 118)
        self.assertAlmostEqual(parsed["platform_latency_s"], 2.34)
        self.assertRegex(agent_runtime._hw_session_id("ABC_123!@#"), r"^[a-z0-9-]{1,32}$")

        sse_with_cot = (
            'data: {"event":"message","content":"thinking..."}\n'
            'data: {"event":"summary_response","content":"最终结构化结论"}\n'
        )
        self.assertEqual(agent_runtime.parse_sse_response(sse_with_cot)["answer"], "最终结构化结论")

        signed_v11 = agent_runtime.sign_hwc_v11_hmac_sha256(
            "POST",
            "https://defaultgw-mnqtsmzrgr.cn-southwest-2.huaweicloud-agentarts.com/runtimes/r1/invocations",
            {"Content-Type": "application/json", "x-hw-agentarts-session-id": "s1"},
            "ak-demo", "sk-demo",
        )
        self.assertEqual(signed_v11["X-Sdk-Content-Sha256"], "UNSIGNED-PAYLOAD")
        self.assertIn("V11-HMAC-SHA256 Credential=ak-demo/", signed_v11["Authorization"])
        with patch.dict(os.environ, {
            "POLICE_AGENT_RUNTIME_URL": "https://defaultgw-mnqtsmzrgr.cn-southwest-2.huaweicloud-agentarts.com/runtimes/r1/invocations",
            "POLICE_AGENT_RUNTIME_PATH": "/chat",
        }, clear=False):
            self.assertTrue(agent_runtime.runtime_base_url().endswith("/invocations"))

        with patch.dict(os.environ, {
            "POLICE_AGENT_RUNTIME_URL": "https://defaultgw-mnqtsmzrgr.cn-southwest-2.huaweicloud-agentarts.com/runtimes/r1/invocations",
            "POLICE_AGENT_RUNTIME_AUTH": "aksk",
            "POLICE_AGENT_RUNTIME_AK": "ak-demo",
            "POLICE_AGENT_RUNTIME_SK": "sk-demo",
        }, clear=False), patch("urllib.request.urlopen") as mock_open:
            resp = MagicMock()
            resp.status = 200
            resp.headers = {"Content-Type": "text/event-stream"}
            resp.read.return_value = b'data: {"event":"summary_response","content":"ok"}\n'
            mock_open.return_value.__enter__.return_value = resp
            agent_runtime.call_runtime("hi", USER)
            req = mock_open.call_args[0][0]
            auth_hdr = req.get_header("Authorization")
            self.assertNotIn("x-request-id", auth_hdr)


if __name__ == "__main__":
    unittest.main()