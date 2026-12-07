"""轻量安全中间件：安全响应头 + 限流。

限流默认走进程内内存；配置 `POLICE_REDIS_URL` 后由共享缓存计数，
多 worker 部署时所有副本共用同一份额度。
"""
from __future__ import annotations

import os

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app import cache

TRUST_PROXY = os.getenv("POLICE_TRUST_PROXY", "0").strip().lower() in {"1", "true", "yes", "on"}
HSTS = os.getenv("POLICE_HSTS", "0").strip().lower() in {"1", "true", "yes", "on"}

LOGIN_LIMIT = int(os.getenv("POLICE_RATE_LOGIN_PER_MIN", "10"))
API_LIMIT = int(os.getenv("POLICE_RATE_API_PER_MIN", "300"))
EXPENSIVE_LIMIT = int(os.getenv("POLICE_RATE_EXPENSIVE_PER_MIN", "30"))
REFRESH_LIMIT = int(os.getenv("POLICE_RATE_REFRESH_PER_5MIN", "6"))
AGENT_LIMIT = int(os.getenv("POLICE_RATE_AGENT_PER_MIN", "60"))
ASSIST_LIMIT = int(os.getenv("POLICE_RATE_ASSIST_PER_MIN", "20"))

CSP = (
    "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'self'; "
    "img-src 'self' data: blob: https:; "
    "script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:; "
    "style-src 'self' 'unsafe-inline'; "
    "connect-src 'self' https: blob:; font-src 'self' data:; "
    "worker-src 'self' blob:; child-src 'self' blob:; manifest-src 'self'"
)

def _client_ip(request: Request) -> str:
    if TRUST_PROXY:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _rule(method: str, path: str) -> tuple[str, int, int]:
    if method == "POST" and path == "/api/auth/login":
        return ("login", LOGIN_LIMIT, 60)
    if method == "POST" and (path == "/api/agent/chat" or path.startswith("/api/mcp")):
        return ("agent", AGENT_LIMIT, 60)
    if (method == "POST" and path.startswith("/api/yantai/events/")
            and path.endswith("/assist")):
        return ("assist", ASSIST_LIMIT, 60)
    if method == "POST" and (
        path in {"/api/arrival/circle", "/api/drone/plan"}
        or path.endswith("/arrival-circle")
        or path.endswith("/drone-plan")
    ):
        return ("expensive", EXPENSIVE_LIMIT, 60)
    if method == "POST" and path in {"/api/refresh/start", "/api/imagery/watch/refresh"}:
        return ("refresh", REFRESH_LIMIT, 300)
    if path.startswith("/api/"):
        return ("api", API_LIMIT, 60)
    return ("", 0, 0)


def _allow(key: tuple[str, str], limit: int, window: int) -> tuple[bool, int]:
    bucket_key = f"rate:{key[0]}:{key[1]}"
    count = cache.incr(bucket_key, window)
    if count > limit:
        return False, max(1, cache.ttl(bucket_key))
    return True, 0


def _headers(request: Request) -> dict[str, str]:
    headers = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "SAMEORIGIN",
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "geolocation=(self), camera=(self), microphone=()",
        "Cross-Origin-Opener-Policy": "same-origin",
        "Content-Security-Policy": CSP,
    }
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    if HSTS and (request.url.scheme == "https" or forwarded_proto == "https"):
        headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return headers


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        for key, value in _headers(request).items():
            response.headers.setdefault(key, value)
        return response


class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        bucket, limit, window = _rule(request.method, request.url.path)
        if limit:
            allowed, retry = _allow((_client_ip(request), bucket), limit, window)
            if not allowed:
                return JSONResponse(
                    {"detail": "请求过于频繁，请稍后再试"},
                    status_code=429,
                    headers={"Retry-After": str(retry)},
                )
        return await call_next(request)