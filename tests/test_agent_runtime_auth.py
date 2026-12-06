"""双活运行时：AK/SK 签名、SSE 聚合与失败降级测试。"""
from __future__ import annotations

import json
import unittest
import urllib.error
from unittest.mock import patch

from app import agent_orchestrator

USER = {"id": 0, "username": "agent_service", "role": "reviewer", "active": True}


class FakeResponse:
    def __init__(self, body: bytes, content_type: str):
        self._body = body
        self.headers = {"Content-Type": content_type}

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class RuntimeAuthTest(unittest.TestCase):
    def test_aksk_signature_headers(self):
        captured = {}

        def fake_urlopen(request, timeout=0):
            captured["headers"] = dict(request.header_items())
            captured["body"] = request.data
            return FakeResponse(json.dumps({"answer": "云端回答"}).encode(), "application/json")

        env = {
            "POLICE_AGENT_RUNTIME_URL": "https://runtime.example.com/v1/chat",
            "POLICE_AGENT_RUNTIME_AUTH": "aksk",
            "POLICE_AGENT_RUNTIME_AK": "AKTEST123",
            "POLICE_AGENT_RUNTIME_SK": "SK-SECRET",
            "POLICE_AGENT_RUNTIME_PROJECT_ID": "proj-1",
        }
        with patch.dict("os.environ", env, clear=False), \
                patch.object(agent_orchestrator.urllib.request, "urlopen", side_effect=fake_urlopen):
            result = agent_orchestrator._remote_chat("测试", USER, None, None, None)

        headers = {key.lower(): value for key, value in captured["headers"].items()}
        auth = headers["authorization"]
        self.assertTrue(auth.startswith("SDK-HMAC-SHA256 Access=AKTEST123, "))
        self.assertIn("SignedHeaders=", auth)
        self.assertIn("Signature=", auth)
        signature = auth.rsplit("Signature=", 1)[1]
        self.assertRegex(signature, r"^[0-9a-f]{64}$")
        signed = auth.split("SignedHeaders=", 1)[1].split(",", 1)[0]
        self.assertIn("content-type", signed)
        self.assertIn("host", signed)
        self.assertIn("x-sdk-date", signed)
        self.assertIn("x-project-id", signed)
        self.assertEqual(headers["x-project-id"], "proj-1")
        self.assertEqual(result["answer"], "云端回答")

    def test_signature_changes_with_body(self):
        headers = {"Content-Type": "application/json", "Host": "runtime.example.com",
                   "X-Sdk-Date": "20261205T040000Z"}
        first = agent_orchestrator._sign_hwc_sdk_hmac_sha256(
            "POST", "https://runtime.example.com/v1/chat", headers, b'{"a":1}', "AK", "SK")
        second = agent_orchestrator._sign_hwc_sdk_hmac_sha256(
            "POST", "https://runtime.example.com/v1/chat", headers, b'{"a":2}', "AK", "SK")
        self.assertNotEqual(first["Authorization"], second["Authorization"])

    def test_sse_aggregates_answer_and_trace(self):
        body = (
            'data: {"choices":[{"delta":{"content":"结论"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"：疑似变化"}}],'
            '"tool_trace":[{"tool":"get_yantai_event","ok":true}]}\n\n'
            "data: [DONE]\n\n"
        ).encode()

        def fake_urlopen(request, timeout=0):
            return FakeResponse(body, "text/event-stream")

        env = {
            "POLICE_AGENT_RUNTIME_URL": "https://runtime.example.com/v1/chat",
            "POLICE_AGENT_RUNTIME_AUTH": "aksk",
            "POLICE_AGENT_RUNTIME_AK": "AKTEST123",
            "POLICE_AGENT_RUNTIME_SK": "SK-SECRET",
        }
        with patch.dict("os.environ", env, clear=False), \
                patch.object(agent_orchestrator.urllib.request, "urlopen", side_effect=fake_urlopen):
            result = agent_orchestrator._remote_chat("测试", USER, None, None, None)
        self.assertEqual(result["answer"], "结论：疑似变化")
        self.assertEqual(result["tool_trace"][0]["tool"], "get_yantai_event")

    def test_bearer_keeps_backward_compatibility(self):
        captured = {}

        def fake_urlopen(request, timeout=0):
            captured["headers"] = dict(request.header_items())
            return FakeResponse(json.dumps({"answer": "ok"}).encode(), "application/json")

        env = {
            "POLICE_AGENT_RUNTIME_URL": "https://runtime.example.com",
            "POLICE_AGENT_RUNTIME_AUTH": "bearer",
            "POLICE_AGENT_RUNTIME_TOKEN": "token-123",
        }
        with patch.dict("os.environ", env, clear=False), \
                patch.object(agent_orchestrator.urllib.request, "urlopen", side_effect=fake_urlopen):
            agent_orchestrator._remote_chat("测试", USER, None, None, None)
        headers = {key.lower(): value for key, value in captured["headers"].items()}
        self.assertEqual(headers["authorization"], "Bearer token-123")

    def test_aksk_and_network_failure_degrades_without_leak(self):
        env = {
            "POLICE_AGENT_RUNTIME_MODE": "agentarts_primary",
            "POLICE_AGENT_RUNTIME_URL": "https://runtime.example.com/v1/chat",
            "POLICE_AGENT_RUNTIME_AUTH": "aksk",
            "POLICE_AGENT_RUNTIME_AK": "AKTEST123",
            "POLICE_AGENT_RUNTIME_SK": "SK-SUPER-SECRET",
        }
        with patch.dict("os.environ", env, clear=False), \
                patch.object(agent_orchestrator.urllib.request, "urlopen",
                             side_effect=urllib.error.URLError("timeout")), \
                patch("app.agent_api._record_run", return_value=None), \
                patch("app.agent_api._audit"):
            response = agent_orchestrator.run("烟台现在有什么事件？", USER)
        self.assertEqual(response["runtime"], "local_fallback")
        joined = "\n".join(response["uncertainty"])
        self.assertIn("已降级", joined)
        self.assertNotIn("SK-SUPER-SECRET", json.dumps(response, ensure_ascii=False, default=str))
        self.assertNotIn("AKTEST123", json.dumps(response, ensure_ascii=False, default=str))


if __name__ == "__main__":
    unittest.main()