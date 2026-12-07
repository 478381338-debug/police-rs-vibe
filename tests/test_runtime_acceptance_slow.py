"""慢速实机验收（默认跳过）：25 s 成功、42 s 超时显式回退。

运行：
    set RUN_SLOW_RUNTIME_TESTS=1
    .venv\\Scripts\\python.exe -m pytest tests/test_runtime_acceptance_slow.py -q -s

证据写入 outputs/比赛方案/方案4_运行时探针/runtime_delay_acceptance_*.json。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from app import agent_orchestrator, agent_runtime, case_store, db, warning_store, yantai_api

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "outputs" / "比赛方案" / "方案4_运行时探针"
USER = {"id": 0, "username": "agent_service", "display_name": "智能体服务",
        "role": "reviewer", "active": True}


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        delay = 25 if self.path.startswith("/delay25") else 50
        time.sleep(delay)
        raw = json.dumps({"answer": "延迟响应完成。", "run_id": "run-delay"},
                         ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


@unittest.skipUnless(os.getenv("RUN_SLOW_RUNTIME_TESTS") == "1",
                     "设置 RUN_SLOW_RUNTIME_TESTS=1 才跑 25s/42s 实机延迟验收")
class SlowRuntimeAcceptanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="agent-slow-"))
        db.DB_PATH = cls.tmp / "police.db"
        case_store.INSTANCE = cls.tmp
        case_store.EVIDENCE_DIR = cls.tmp / "evidence"
        case_store.init_db()
        warning_store.sync_events(yantai_api._base_events())
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.httpd.daemon_threads = True
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.evidence = []

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        OUT.mkdir(parents=True, exist_ok=True)
        target = OUT / f"runtime_delay_acceptance_{datetime.now().strftime('%Y%m%dT%H%M%S')}.json"
        target.write_text(json.dumps(cls.evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n证据文件：{target}")
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def env(self, path: str, timeout: int, policy: str = "demo_with_visible_fallback") -> dict:
        return {
            "POLICE_AGENT_LLM_ENABLED": "0",
            "POLICE_AGENT_RUNTIME_MODE": "agentarts_primary",
            "POLICE_AGENT_RUNTIME_URL": f"http://127.0.0.1:{self.port}{path}",
            "POLICE_AGENT_RUNTIME_CONTRACT": "messages",
            "POLICE_AGENT_RUNTIME_AUTH": "bearer",
            "POLICE_AGENT_RUNTIME_TIMEOUT": str(timeout),
            "POLICE_AGENT_CHAT_TIMEOUT_S": "60",
            "POLICE_AGENT_RUNTIME_POLICY": policy,
        }

    def run_agent(self, message: str, env: dict) -> dict:
        with patch.dict(os.environ, env, clear=False), \
                patch("app.agent_api._record_run", return_value=None), \
                patch("app.agent_api._audit"):
            return agent_orchestrator.run(message, USER)

    def test_25s_response_completes(self):
        started = time.monotonic()
        response = self.run_agent("烟台现在有什么事件？", self.env("/delay25", 40))
        wall_ms = int((time.monotonic() - started) * 1000)
        record = {
            "case": "25s_success",
            "wall_ms": wall_ms,
            "execution_env": response["execution_env"],
            "remote_latency_ms": response["timings"]["remote_latency_ms"],
            "total_latency_ms": response["timings"]["total_latency_ms"],
            "answer": response["answer"][:80],
        }
        type(self).evidence.append(record)
        print(json.dumps(record, ensure_ascii=False))
        self.assertEqual(response["execution_env"], agent_runtime.EXEC_RUNTIME)
        self.assertGreaterEqual(response["timings"]["remote_latency_ms"], 25000)
        self.assertGreaterEqual(wall_ms, 25000)

    def test_42s_timeout_is_explicit_fallback(self):
        started = time.monotonic()
        response = self.run_agent("烟台现在有什么事件？", self.env("/delay50", 42))
        wall_ms = int((time.monotonic() - started) * 1000)
        record = {
            "case": "42s_timeout",
            "wall_ms": wall_ms,
            "execution_env": response["execution_env"],
            "degraded": response["degraded"],
            "degraded_reason_code": response.get("degraded_reason_code"),
            "remote_latency_ms": response["timings"]["remote_latency_ms"],
            "answer_head": response["answer"][:80],
        }
        type(self).evidence.append(record)
        print(json.dumps(record, ensure_ascii=False))
        self.assertGreaterEqual(wall_ms, 41500)
        self.assertEqual(response["execution_env"], agent_runtime.EXEC_LOCAL)
        self.assertTrue(response["degraded"])
        self.assertEqual(response["degraded_reason_code"], "timeout")
        self.assertIn("【已触发本地回退（local_multi）：云端 Runtime 不可用 [timeout]】",
                      response["answer"])

    def test_42s_timeout_strict_mode_stops(self):
        started = time.monotonic()
        response = self.run_agent(
            "烟台现在有什么事件？", self.env("/delay50", 42, policy="strict_cloud_only"))
        wall_ms = int((time.monotonic() - started) * 1000)
        record = {
            "case": "42s_timeout_strict",
            "wall_ms": wall_ms,
            "execution_env": response["execution_env"],
            "blocked": response["blocked"],
            "blocked_reason_code": response.get("blocked_reason_code"),
            "answer_head": response["answer"][:80],
        }
        type(self).evidence.append(record)
        print(json.dumps(record, ensure_ascii=False))
        self.assertGreaterEqual(wall_ms, 41500)
        self.assertEqual(response["execution_env"], agent_runtime.EXEC_STOPPED)
        self.assertTrue(response["blocked"])
        self.assertEqual(response["blocked_reason_code"], "timeout")


if __name__ == "__main__":
    unittest.main()