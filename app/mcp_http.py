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
    scope_ref = (request.headers.get("x-scope-ref") or "").strip() or None
    body = await asyncio.to_thread(mcp_core.handle_batch, payload, user=user,
                                   scope_ref=scope_ref)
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


# ---------------------------------------------------------------- 受限复核入口

REVIEW_PATH = "/review"
REVIEW_PROTOCOL = "2025-06-18"


def _review_unauthorized(session_id: str) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": None,
         "error": {"code": -32001, "message": "未认证：需要本次复核专用服务凭据"}},
        status_code=401,
        headers={SESSION_HEADER: session_id, "WWW-Authenticate": "Bearer"},
    )


def _review_dispatch(payload: dict, service_identity: str) -> dict | None:
    """只实现 initialize / ping / tools/list / tools/call；不暴露资源与提示词。"""
    from app import review_mcp

    if not isinstance(payload, dict):
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "请求必须是 JSON 对象"}}
    method = payload.get("method")
    request_id = payload.get("id")
    if request_id is None:
        return None
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": REVIEW_PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "police-review-mcp", "version": "1.0.0"},
            "instructions": "受限只读复核工具：仅接受 context_ref，不提供资源、提示词或其他工具。",
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id,
                "result": {"tools": review_mcp.schemas()}}
    if method == "tools/call":
        params = payload.get("params") or {}
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32602, "message": "arguments 必须是对象"}}
        result = review_mcp.call_tool(name, arguments, service_identity)
        return {"jsonrpc": "2.0", "id": request_id, "result": {
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
            "isError": not bool(result.get("ok")),
        }}
    return {"jsonrpc": "2.0", "id": request_id,
            "error": {"code": -32601, "message": f"该入口不提供此方法：{method}"}}


@router.post(REVIEW_PATH)
async def review_endpoint(request: Request):
    from app import review_execution

    session_id = _session_id(request)
    identity = review_execution.service_identity_from_headers(dict(request.headers))
    if not identity:
        return _review_unauthorized(session_id)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700, "message": "JSON 解析失败"}},
                            status_code=400, headers={SESSION_HEADER: session_id})
    if isinstance(payload, list):
        return JSONResponse({"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32600,
                                       "message": "该入口不支持批量请求"}},
                            status_code=400, headers={SESSION_HEADER: session_id})
    body = await asyncio.to_thread(_review_dispatch, payload, identity)
    if body is None:
        return Response(status_code=202, headers={SESSION_HEADER: session_id})
    text = json.dumps(body, ensure_ascii=False, default=str)
    # 只记方法名、工具名、参数形态与结果大小；不记录参数值、令牌或正文。
    params = payload.get("params") or {}
    arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    shape = {key: (len(value) if isinstance(value, str) else type(value).__name__)
             for key, value in arguments.items()}
    error_code = None
    if isinstance(body, dict):
        structured = (body.get("result") or {}).get("structuredContent") or {}
        error_code = (structured.get("error") or {}).get("code") if isinstance(
            structured, dict) else None
    print(json.dumps({"review_mcp": payload.get("method"),
                      "tool": params.get("name"),
                      "args": shape,
                      "bytes": len(text),
                      "is_error": bool((body.get("result") or {}).get("isError"))
                      if isinstance(body, dict) else None,
                      "error_code": error_code}, ensure_ascii=False), flush=True)
    if _wants_sse(request):
        return Response(content=f"event: message\ndata: {text}\n\n",
                        media_type="text/event-stream",
                        headers={SESSION_HEADER: session_id, "Cache-Control": "no-store"})
    return JSONResponse(body, headers={SESSION_HEADER: session_id,
                                       "Cache-Control": "no-store"})


def _review_identity_or_none(request: Request) -> str | None:
    from app import review_execution

    return review_execution.service_identity_from_headers(dict(request.headers))


@router.get(REVIEW_PATH)
async def review_stream(request: Request):
    """Streamable HTTP 的 GET 通道：本服务不推送服务端消息，只回心跳后关闭。"""
    session_id = _session_id(request)
    if not _review_identity_or_none(request):
        return _review_unauthorized(session_id)
    return Response(
        content=": review-mcp keepalive\n\n",
        media_type="text/event-stream",
        headers={SESSION_HEADER: session_id, "Cache-Control": "no-store"},
    )


@router.delete(REVIEW_PATH)
async def review_terminate(request: Request):
    """客户端结束会话；本服务不保存连接级状态，直接确认。"""
    session_id = _session_id(request)
    if not _review_identity_or_none(request):
        return _review_unauthorized(session_id)
    return Response(status_code=200,
                    headers={SESSION_HEADER: session_id, "Cache-Control": "no-store"})