#!/usr/bin/env python3
"""警务遥感只读 MCP Server（stdio）。

协议实现统一在 `app.mcp_core`（与 `/api/mcp` 共用），本文件只保留 stdio
循环与两种后端选择：
- 默认直接调用 `app.agent_tools` 的本地实现，适合和平台同机部署；
- 设置 `POLICE_MCP_BACKEND=http` 后改为 POST `/api/agent/tool`，适合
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

from app import agent_tools, mcp_core  # noqa: E402

PROTOCOL_VERSION = mcp_core.PROTOCOL_VERSION
SERVICE_USER = dict(mcp_core.SERVICE_USER)


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _write(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _backend() -> str:
    return os.getenv("POLICE_MCP_BACKEND", "local").strip().lower()


def _call_tool(name: str, arguments: dict, user: dict | None = None) -> dict:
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
    return agent_tools.call_tool(name, arguments, user or SERVICE_USER)


def _handle(request: dict) -> tuple[dict | None, bool]:
    """返回 (response, keep_running)；协议细节交给 mcp_core。"""
    return mcp_core.handle_jsonrpc(request, user=SERVICE_USER, caller=_call_tool)


def main() -> int:
    _log("police-remote-sensing-agent MCP server: stdio ready")
    _log(f"tools={len(agent_tools.tool_schemas())} backend={_backend()} protocol={PROTOCOL_VERSION}")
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
                "id": request.get("id") if isinstance(request, dict) else None,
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