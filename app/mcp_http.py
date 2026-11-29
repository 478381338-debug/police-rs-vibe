"""Streamable HTTP MCP 传输层（FastAPI Router，前缀 `/api/mcp`）。

协议处理全部委托 `app.mcp_core`；本模块只负责 HTTP 语义：Bearer/Cookie
鉴权、JSON-RPC 单条/批量、通知 202、Mcp-Session-Id 与可选 SSE 包装。
"""
from __future__ import annotations

import asyncio
import json
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from app import mcp_core

router = APIRouter(prefix="/api/mcp", tags=["mcp"])

SESSION_HEADER = "Mcp-Session-Id"
MAX_BATCH_SIZE = 20


def _session_id(request: Request) -> str:
    existing = (request.headers.get(SESSION_HEADER) or "").strip()
    if existing:
        return existing[:128]
    return uuid.uuid4().hex


def _unauthorized(session_id: str) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "未认证：需要 Bearer Token 或工作台会话"}},
        status_code=401,
        headers={SESSION_HEADER: session_id, "WWW-Authenticate": "Bearer"},
    )


def _wants_sse(request: Request) -> bool:
    return "text/event-stream" in (request.headers.get("accept") or "").lower()


@router.post("")
async def mcp_endpoint(request: Request):
    session_id = _session_id(request)
    user = mcp_core.resolve_mcp_user(dict(request.cookies), dict(request.headers))
    if not user:
        return _unauthorized(session_id)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - 非法 JSON 按 JSON-RPC 解析错误返回
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON 解析失败"}},
            status_code=400,
            headers={SESSION_HEADER: session_id},
        )
    if isinstance(payload, list) and len(payload) > MAX_BATCH_SIZE:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": f"批量请求最多 {MAX_BATCH_SIZE} 条"}},
            status_code=400,
            headers={SESSION_HEADER: session_id},
        )
    body = await asyncio.to_thread(mcp_core.handle_batch, payload, user=user)
    if body is None:
        # 通知类消息（notifications/initialized 等）不需要响应体。
        return Response(status_code=202, headers={SESSION_HEADER: session_id})
    text = json.dumps(body, ensure_ascii=False, default=str)
    headers = {SESSION_HEADER: session_id, "Cache-Control": "no-store"}
    if _wants_sse(request):
        return Response(
            content=f"event: message\ndata: {text}\n\n",
            media_type="text/event-stream",
            headers=headers,
        )
    return JSONResponse(body, headers=headers)


@router.get("/health")
def mcp_health(request: Request):
    user = mcp_core.resolve_mcp_user(dict(request.cookies), dict(request.headers))
    if not user:
        return _unauthorized(_session_id(request))
    payload = mcp_core.health_payload(user)
    payload["role"] = user.get("role")
    return JSONResponse(payload, headers={SESSION_HEADER: _session_id(request)})


@router.get("")
def mcp_info(request: Request):
    user = mcp_core.resolve_mcp_user(dict(request.cookies), dict(request.headers))
    if not user:
        return _unauthorized(_session_id(request))
    return JSONResponse(mcp_core.health_payload(user), headers={SESSION_HEADER: _session_id(request)})