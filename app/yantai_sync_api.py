"""同步控制面 HTTP 契约（方案 §5.3、§5.4）。

只挂同步路由：`/api/sync/v1/channels/{channel}/...`。案件路由、站点口令和
案件会话与本服务无关；设备 Bearer 与案件登录完全分离。
"""
from __future__ import annotations

import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from app import yantai_sync

router = APIRouter(prefix="/api/sync/v1", tags=["sync"])

_RATE_LOCK = threading.Lock()
_RATE: dict[str, deque[float]] = {}
RATE_PER_MIN = 240
AUTH_FAIL_PER_MIN = 30
PUBLIC_BASE = os.environ.get("YANTAI_SYNC_PUBLIC_BASE", "").strip().rstrip("/")


def _resolve(authorization: str | None, request: Request) -> dict:
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
    client_ip = request.client.host if request and request.client else "unknown"
    _throttle(f"auth:{client_ip}", AUTH_FAIL_PER_MIN)
    if not token:
        raise _error(401, "unauthorized", "缺少设备 Bearer 令牌")
    try:
        device = yantai_sync.verify_token(
            token, request.client.host if request and request.client else "")
    except yantai_sync.AuthError as exc:
        raise _error(exc.status, exc.code, exc.detail) from exc
    _throttle(device["credential_id"])
    return device


def _device(request: Request,
            authorization: str | None = Header(default=None)) -> dict:
    return _resolve(authorization, request)


def _throttle(key: str, limit: int = RATE_PER_MIN) -> None:
    now = time.monotonic()
    with _RATE_LOCK:
        bucket = _RATE.setdefault(key, deque())
        while bucket and now - bucket[0] > 60:
            bucket.popleft()
        if len(bucket) >= limit:
            raise _error(429, "rate_limited", "请求过于频繁")
        bucket.append(now)


def _error(status: int, code: str, detail: str = "") -> Any:
    from fastapi import HTTPException

    return HTTPException(status_code=status,
                         detail={"error": code, "detail": detail or code},
                         headers={"Cache-Control": "private, no-store"})


@router.get("/health")
def health() -> dict:
    try:
        state = yantai_sync.channel_state()
        return {"ok": True, "channel": state["channel"],
                "stream_epoch": state["stream_epoch"],
                "seq": state["last_seq"], "time": yantai_sync.now_iso()}
    except Exception as exc:  # noqa: BLE001 - 就绪探针返回原因即可
        return JSONResponse({"ok": False,
                             "detail": f"{type(exc).__name__}: {exc}"},
                            status_code=503)


@router.get("/channels/{channel}/latest")
def latest(channel: str, device: dict = Depends(_device)) -> dict:
    try:
        yantai_sync.require(device, "read_core", channel)
        return yantai_sync.latest(channel)
    except yantai_sync.AuthError as exc:
        raise _error(exc.status, exc.code, exc.detail) from exc


@router.get("/channels/{channel}/changes")
def changes(channel: str, epoch: str = Query(...), after: int = Query(0),
            limit: int = Query(50), through: int | None = Query(None),
            device: dict = Depends(_device)) -> dict:
    try:
        yantai_sync.require(device, "read_core", channel)
        return yantai_sync.changes(channel, epoch, after, through, limit)
    except yantai_sync.AuthError as exc:
        body = {"error": exc.code, "detail": exc.detail}
        if exc.status == 410:
            body["baseline"] = "/baselines/latest"
            return JSONResponse(body, status_code=410,
                                headers={"Cache-Control": "private, no-store"})
        raise _error(exc.status, exc.code, exc.detail) from exc


@router.get("/channels/{channel}/releases/{run_id}/manifests/{manifest_sha256}")
def get_manifest(channel: str, run_id: str, manifest_sha256: str,
                 device: dict = Depends(_device)) -> dict:
    try:
        yantai_sync.require(device, "read_core", channel)
        return yantai_sync.manifest(channel, run_id, manifest_sha256)
    except yantai_sync.AuthError as exc:
        raise _error(exc.status, exc.code, exc.detail) from exc


@router.get("/channels/{channel}/baselines/latest")
def baseline_latest(channel: str, device: dict = Depends(_device)) -> dict:
    try:
        yantai_sync.require(device, "read_core", channel)
        return yantai_sync.latest_baseline(channel)
    except yantai_sync.AuthError as exc:
        raise _error(exc.status, exc.code, exc.detail) from exc


@router.get("/channels/{channel}/baselines/{baseline_id}")
def baseline_get(channel: str, baseline_id: str,
                 device: dict = Depends(_device)) -> dict:
    try:
        yantai_sync.require(device, "read_core", channel)
        return yantai_sync.get_baseline(baseline_id, channel)
    except yantai_sync.AuthError as exc:
        raise _error(exc.status, exc.code, exc.detail) from exc


@router.put("/channels/{channel}/baselines/{baseline_id}/receipt")
def baseline_receipt(channel: str, baseline_id: str,
                     body: dict = Body(...),
                     device: dict = Depends(_device)) -> dict:
    try:
        return yantai_sync.put_baseline_receipt(device, channel, baseline_id, body)
    except yantai_sync.AuthError as exc:
        raise _error(exc.status, exc.code, exc.detail) from exc


@router.put("/channels/{channel}/receipts/{seq}")
def receipt(channel: str, seq: int, body: dict = Body(...),
            device: dict = Depends(_device)) -> dict:
    try:
        return yantai_sync.put_receipt(device, channel, seq, body)
    except yantai_sync.AuthError as exc:
        raise _error(exc.status, exc.code, exc.detail) from exc


@router.post("/channels/{channel}/objects/{sha256}/download-ticket")
def download_ticket(channel: str, sha256: str, request: Request,
                    device: dict = Depends(_device)) -> dict:
    try:
        yantai_sync.require(device, "read_assets", channel)
        ticket = yantai_sync.issue_ticket(channel, sha256)
        path = f"/api/sync/v1/channels/{channel}/objects/{sha256}/download" \
               f"?ticket={ticket['ticket']}"
        base = PUBLIC_BASE or str(request.base_url).rstrip("/")
        return {"method": "GET", "url": base + path, "path": path,
                "expires_at": ticket["expires_at"],
                "bytes": ticket["bytes"], "sha256": ticket["sha256"],
                "origin_etag": ticket["origin_etag"]}
    except yantai_sync.AuthError as exc:
        raise _error(exc.status, exc.code, exc.detail) from exc


@router.get("/channels/{channel}/objects/{sha256}/download")
def download(channel: str, sha256: str, request: Request,
             ticket: str | None = Query(None),
             authorization: str | None = Header(default=None)):
    try:
        if ticket:
            yantai_sync.consume_ticket(ticket, channel, sha256)
        else:
            device = _resolve(authorization, request)
            yantai_sync.require(device, "read_assets", channel)
        entry = yantai_sync.asset(channel, sha256)
    except yantai_sync.AuthError as exc:
        raise _error(exc.status, exc.code, exc.detail) from exc
    path = Path(entry["path"])
    return FileResponse(
        path, media_type=entry["media_type"],
        headers={
            "ETag": f'"{sha256}"',
            "Cache-Control": "private, no-store",
            "Accept-Ranges": "bytes",
            "X-Content-SHA256": sha256,
        })


class NoStoreMiddleware:
    """同步控制面统一禁缓存（方案 §7）。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not str(scope.get("path", "")) \
                .startswith("/api/sync/"):
            await self.app(scope, receive, send)
            return

        async def _send(message):
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers") or [])
                if not any(key.lower() == b"cache-control" for key, _ in headers):
                    headers.append((b"cache-control", b"private, no-store"))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, _send)