#!/usr/bin/env python3
"""警务遥感只读 MCP Server（stdio）。

默认直接调用 `app.agent_tools` 的本地实现，适合和平台同机部署；
设置 `POLICE_MCP_BACKEND=http` 后改为 POST `/api/agent/tool`，适合
AgentArts 只允许访问 HTTPS 工具的场景。两种模式都只暴露只读工具。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import agent_tools  # noqa: E402

PROTOCOL_VERSION = "2025-06-18"
SERVICE_USER = {
    "id": 0,
    "username": "agent_service",
    "display_name": "智能体服务",
    "role": "reviewer",
    "active": True,
}


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _write(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _backend() -> str:
    return os.getenv("POLICE_MCP_BACKEND", "local").strip().lower()


def _call_tool(name: str, arguments: dict) -> dict:
    if _backend() == "http":
        import requests

        base = os.getenv("POLICE_PLATFORM_URL", "http://127.0.0.1:8080").rstrip("/")
        token = os.getenv("POLICE_AGENT_TOKEN", "").strip()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        response = requests.post(
            f"{base}/api/agent/tool",
            json={"name": name, "arguments": arguments},
            headers=headers,
            timeout=45,
        )
        response.raise_for_status()
        return response.json()
    return agent_tools.call_tool(name, arguments, SERVICE_USER)


def _tool_result(result: dict) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, default=str)}],
        "structuredContent": result,
        "isError": not bool(result.get("ok")),
    }


def _handle(request: dict) -> tuple[dict | None, bool]:
    """返回 (response, keep_running)。"""
    method = request.get("method")
    request_id = request.get("id")
    params = request.get("params") or {}
    if request_id is None:
        # notifications/initialized 等通知没有 id，不需要响应。
        return None, method != "exit"
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "police-remote-sensing-agent", "version": "0.1.0"},
                "instructions": (
                    "只读工具：烟台事件、法条/取证清单、案件与证据链、到达圈。"
                    "工具返回的候选不是违法认定；法条是草稿；不要自动建案/派单/复核。"
                ),
            },
        }, True
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}, True
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"tools": agent_tools.tool_schemas()},
        }, True
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": "arguments 必须是对象"},
            }, True
        if name not in agent_tools.TOOL_SPECS:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": f"未知工具：{name}"},
            }, True
        try:
            result = _call_tool(str(name), arguments)
        except Exception as exc:  # noqa: BLE001 - MCP 错误要回给客户端
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "content": [{"type": "text", "text": f"工具调用失败：{exc}"}],
                    "isError": True,
                },
            }, True
        return {"jsonrpc": "2.0", "id": request_id, "result": _tool_result(result)}, True
    if method == "shutdown":
        return {"jsonrpc": "2.0", "id": request_id, "result": None}, False
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"未实现的方法：{method}"},
    }, True


def main() -> int:
    _log("police-remote-sensing-agent MCP server: stdio ready")
    _log(f"tools={len(agent_tools.tool_schemas())} backend={_backend()}")
    running = True
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            _write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"JSON 解析失败：{exc}"}})
            continue
        try:
            response, running = _handle(request)
        except Exception as exc:  # noqa: BLE001 - 单条请求失败不能拖垮服务
            response = {
                "jsonrpc": "2.0",
                "id": request.get("id"),
                "error": {"code": -32603, "message": str(exc)},
            }
            running = True
        if response is not None:
            _write(response)
        if not running:
            break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())