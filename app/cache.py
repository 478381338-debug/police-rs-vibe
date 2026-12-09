"""共享缓存 / 计数器 / 短锁。

默认走进程内内存，配置 `POLICE_REDIS_URL` 后走 Redis，用于多 worker
部署下共享限流计数、gate 失败次数、刷新状态和 Agent 工具缓存。
Redis 不可用时自动退回内存，不阻断主流程。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from typing import Any

REDIS_URL = os.getenv("POLICE_REDIS_URL", "").strip()
NAMESPACE = os.getenv("POLICE_CACHE_NAMESPACE", "police").strip() or "police"

_MEM: dict[str, tuple[Any, float | None]] = {}
_MEM_LOCK = threading.Lock()
_REDIS = None
_REDIS_LOCK = threading.Lock()
_REDIS_FAILED = False
_REDIS_RETRY_AFTER = 0.0
_REDIS_ERROR = ""
_REDIS_RETRY_SECONDS = 30.0

_RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""


def _key(key: str) -> str:
    return f"{NAMESPACE}:{key}"


def _now() -> float:
    return time.monotonic()


def _mem_get(key: str) -> Any:
    with _MEM_LOCK:
        item = _MEM.get(key)
        if item is None:
            return None
        value, expires_at = item
        if expires_at is not None and _now() >= expires_at:
            _MEM.pop(key, None)
            return None
        return value


def _mem_set(key: str, value: Any, ttl: int | None) -> None:
    expires_at = _now() + ttl if ttl and ttl > 0 else None
    with _MEM_LOCK:
        _MEM[key] = (value, expires_at)


def _mem_delete(key: str) -> None:
    with _MEM_LOCK:
        _MEM.pop(key, None)


def _mark_redis_failure(exc: Exception) -> None:
    """记录 Redis 故障并进入冷却期；冷却结束后自动重连，避免永久降级。"""
    global _REDIS, _REDIS_FAILED, _REDIS_RETRY_AFTER, _REDIS_ERROR
    _REDIS_FAILED = True
    _REDIS_RETRY_AFTER = time.monotonic() + _REDIS_RETRY_SECONDS
    _REDIS_ERROR = f"{type(exc).__name__}: {str(exc)[:200]}"
    _REDIS = None


def _client():
    global _REDIS, _REDIS_FAILED, _REDIS_ERROR
    if not REDIS_URL:
        return None
    if _REDIS is not None:
        return _REDIS
    if _REDIS_FAILED and time.monotonic() < _REDIS_RETRY_AFTER:
        return None
    with _REDIS_LOCK:
        if _REDIS is not None:
            return _REDIS
        if _REDIS_FAILED and time.monotonic() < _REDIS_RETRY_AFTER:
            return None
        try:
            import redis

            client = redis.Redis.from_url(
                REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
            )
            client.ping()
            _REDIS = client
            _REDIS_FAILED = False
            _REDIS_ERROR = ""
        except Exception as exc:  # noqa: BLE001 - 降级到内存，不让缓存故障影响业务
            _mark_redis_failure(exc)
            return None
    return _REDIS


def backend() -> str:
    return "redis" if _client() is not None else "memory"


def health() -> dict:
    client = _client()
    if not REDIS_URL:
        return {"backend": "memory", "ok": True, "detail": "POLICE_REDIS_URL 未配置"}
    if client is None:
        return {"backend": "memory", "ok": False, "detail": _REDIS_ERROR or "Redis 不可用，已回退内存"}
    try:
        client.ping()
        return {"backend": "redis", "ok": True, "detail": ""}
    except Exception as exc:  # noqa: BLE001
        return {"backend": "redis", "ok": False, "detail": f"{type(exc).__name__}: {str(exc)[:200]}"}


def incr(key: str, ttl: int = 60, refresh: bool = False) -> int:
    """计数 +1；ttl 秒后过期。refresh=True 时每次计数都重置过期时间。"""
    ttl = max(1, int(ttl))
    client = _client()
    if client is not None:
        try:
            count = int(client.incr(_key(key)))
            if refresh or count == 1:
                client.expire(_key(key), ttl)
            return count
        except Exception as exc:  # noqa: BLE001 - 记录后降级内存，冷却期满重连
            _mark_redis_failure(exc)
    with _MEM_LOCK:
        item = _MEM.get(key)
        now = _now()
        if item is None or (item[1] is not None and now >= item[1]):
            count = 1
            expires_at = now + ttl
        else:
            count = int(item[0]) + 1
            expires_at = now + ttl if refresh else item[1]
        _MEM[key] = (count, expires_at)
        return count


def get_int(key: str, default: int = 0) -> int:
    client = _client()
    if client is not None:
        try:
            value = client.get(_key(key))
            return default if value is None else int(value)
        except Exception as exc:  # noqa: BLE001 - 记录后降级内存，冷却期满重连
            _mark_redis_failure(exc)
    value = _mem_get(key)
    return default if value is None else int(value)


def set_int(key: str, value: int, ttl: int = 60) -> None:
    client = _client()
    if client is not None:
        try:
            client.set(_key(key), int(value), ex=max(1, int(ttl)))
            return
        except Exception as exc:  # noqa: BLE001 - 记录后降级内存，冷却期满重连
            _mark_redis_failure(exc)
    _mem_set(key, int(value), ttl)


def get_json(key: str, default: Any = None) -> Any:
    client = _client()
    if client is not None:
        try:
            raw = client.get(_key(key))
            return default if raw is None else json.loads(raw)
        except Exception as exc:  # noqa: BLE001 - 记录后降级内存，冷却期满重连
            _mark_redis_failure(exc)
    raw = _mem_get(key)
    return default if raw is None else raw


def set_json(key: str, value: Any, ttl: int = 300) -> None:
    client = _client()
    if client is not None:
        try:
            raw = json.dumps(value, ensure_ascii=False, default=str)
            client.set(_key(key), raw, ex=max(1, int(ttl)))
            return
        except Exception as exc:  # noqa: BLE001 - 记录后降级内存，冷却期满重连
            _mark_redis_failure(exc)
    _mem_set(key, value, ttl)


def delete(key: str) -> None:
    client = _client()
    if client is not None:
        try:
            client.delete(_key(key))
            return
        except Exception as exc:  # noqa: BLE001 - 记录后降级内存，冷却期满重连
            _mark_redis_failure(exc)
    _mem_delete(key)


def ttl(key: str) -> int:
    """剩余秒数；不存在返回 0。"""
    client = _client()
    if client is not None:
        try:
            value = client.ttl(_key(key))
            return max(0, int(value))
        except Exception as exc:  # noqa: BLE001 - 记录后降级内存，冷却期满重连
            _mark_redis_failure(exc)
    with _MEM_LOCK:
        item = _MEM.get(key)
        if item is None:
            return 0
        _, expires_at = item
        if expires_at is None:
            return 0
        return max(0, int(expires_at - _now()))


def acquire_lock(name: str, ttl: int = 60) -> str | None:
    """非阻塞获取短锁，成功返回 token，失败返回 None。"""
    token = uuid.uuid4().hex
    key = f"lock:{name}"
    client = _client()
    if client is not None:
        try:
            ok = client.set(_key(key), token, nx=True, ex=max(1, int(ttl)))
            return token if ok else None
        except Exception as exc:  # noqa: BLE001 - 记录后降级内存，冷却期满重连
            _mark_redis_failure(exc)
    with _MEM_LOCK:
        item = _MEM.get(key)
        if item is not None and (item[1] is None or _now() < item[1]):
            return None
        _MEM[key] = (token, _now() + max(1, int(ttl)))
    return token


def release_lock(name: str, token: str) -> None:
    key = f"lock:{name}"
    client = _client()
    if client is not None:
        try:
            client.eval(_RELEASE_LUA, 1, _key(key), token)
            return
        except Exception as exc:  # noqa: BLE001 - 记录后降级内存，冷却期满重连
            _mark_redis_failure(exc)
    with _MEM_LOCK:
        item = _MEM.get(key)
        if item is not None and item[0] == token:
            _MEM.pop(key, None)


def get_version(name: str, default: int = 0) -> int:
    """读取单调递增的数据版本号；键不存在时返回 default。"""
    return get_int(f"ver:{name}", default)


def bump_version(name: str, ttl: int = 86400 * 30) -> int:
    """数据写入口调用：递增版本号，让所有 worker 的派生缓存立刻失效。"""
    return incr(f"ver:{name}", ttl, refresh=False)