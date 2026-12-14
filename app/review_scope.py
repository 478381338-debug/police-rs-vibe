"""C01 范围解析与不透明 scope_ref。

职责边界：
- 只做“这批事件 + 这个资料版本 + 这个授权主体”的解析与签名，不计算影响；
- 事件可见性仍由 `yantai_api._events`（服务端授权与隔离门禁）决定；
- 业务批次 business_run_id 与云端运行标识 runtime_run_id 分开命名，互不替代。

scope_ref 是有签名、带到期时间的不透明串，客户端只能“申请”，由后端签发；
每次使用都会重新按当前用户与当前可见事件复核，换用户、换角色、撤权或事件不再可见时失效。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Iterable, Mapping

from app import config, review_planner, yantai_api, yantai_release

SCOPE_VERSION = 1
TOKEN_PREFIX = "v1"
TASK_PREFIX = "t1"
TASK_VERSION = 1
DEFAULT_TTL_S = 900
TASK_TTL_S = 300
MAX_TTL_S = 3600
SERVICE_USERNAME = "agent_service"
TASK_TOOLS = frozenset({"get_revision_impact", "list_material_revisions"})


class ScopeError(Exception):
    """范围错误：code 供工具与前端区分，message 不包含不可见对象。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# 进程内回退密钥：没有配置 POLICE_SCOPE_SECRET / POLICE_AGENT_TOKEN 时，
# 只在本进程有效，重启后旧引用自然失效（本地演示可接受，生产必须配环境变量）。
_FALLBACK_SECRET = secrets.token_bytes(32)


def _secret() -> bytes:
    raw = (os.getenv("POLICE_SCOPE_SECRET") or os.getenv("POLICE_AGENT_TOKEN") or "").strip()
    return raw.encode("utf-8") if raw else _FALLBACK_SECRET


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _sign(payload: bytes) -> str:
    return _b64(hmac.new(_secret(), payload, hashlib.sha256).digest())


def _now() -> float:
    return time.time()


def principal(user: Mapping | None) -> str:
    """授权主体标识：优先 id，缺 id 时退 username；不接受空身份。"""
    data = dict(user or {})
    uid = data.get("id")
    name = str(data.get("username") or "").strip()
    if uid is not None and str(uid).strip() != "":
        return f"{uid}:{name}"
    if name:
        return f"-:{name}"
    raise ScopeError("identity_missing", "缺少可核对的操作人身份，拒绝签发范围。")


def batch_release_id(run_id: str | None) -> str | None:
    """S1：只有 yt-nrt- 批次自身的发布号可直接当 release_id。"""
    if run_id and run_id not in ("all", "base") and run_id.startswith("yt-nrt-"):
        return run_id
    return None


def resolve_release_id(run_id: str | None) -> tuple[str | None, str]:
    """返回 (release_id, 来源)。来源 batch=批次自身发布；active_slot=当前生效槽位。"""
    batch = batch_release_id(run_id)
    if batch:
        return batch, "batch"
    return yantai_release.latest().get("active_run_id"), "active_slot"


def demo_events_path():
    """独立合成演示事件：与真实业务库隔离，只用于隔离工作流与离线演示。"""
    from pathlib import Path

    raw = (os.getenv("POLICE_MATERIAL_DEMO_EVENTS") or "").strip()
    return Path(raw) if raw else (config.ROOT / "data" / "material_impact" / "demo_events.json")


def _load_events(region: str, run_id: str | None) -> list[dict]:
    if region == "demo":
        from app import agent_tools

        if agent_tools.material_mode() == "real":
            raise ScopeError("demo_disabled", "真实模式禁用合成演示范围，请选择真实业务批次。")
        path = demo_events_path()
        if not path.exists():
            raise ScopeError("demo_unavailable", "合成演示数据尚未生成。")
        data = json.loads(path.read_text(encoding="utf-8"))
        events = data.get("events") or []
        if run_id and run_id not in ("all", "base"):
            events = [item for item in events if str(item.get("run_id")) == run_id]
        return events
    return yantai_api._events(region or "yantai", run_id)


def _event_ids(events: Iterable[dict]) -> list[str]:
    return sorted({str(item.get("id")) for item in events if item.get("id")})


def _digest(run_id: str | None, release_id: str | None, event_ids: list[str]) -> str:
    return review_planner.stable_digest({
        "run_id": run_id,
        "release_id": release_id,
        "event_ids": list(event_ids),
    })


def resolve_scope(user: Mapping | None = None, *, region: str = "yantai",
                  run_id: str | None = None, event_ids: list[str] | None = None,
                  require_selection: bool = False) -> dict:
    """按显式选择解析范围；不做“自动切到最新批次”。

    require_selection=True 时必须有 run_id 或 event_ids，否则 scope_required。
    """
    wanted = [str(item).strip() for item in (event_ids or []) if str(item).strip()]
    if require_selection and not run_id and not wanted:
        raise ScopeError("scope_required", "缺少批次或候选选择，拒绝查询业务数据。")
    events = _load_events(region or "yantai", run_id)
    if wanted:
        index = {str(item.get("id")).upper(): item for item in events}
        missing = [item for item in wanted if item.upper() not in index]
        if missing:
            raise ScopeError("not_found", "所选候选不在当前批次或无权读取：" + ", ".join(missing[:5]))
        events = [index[item.upper()] for item in wanted]
    if not events:
        raise ScopeError("not_found", "该批次没有可读取的候选")
    runs = {str(item.get("run_id") or "") for item in events if item.get("run_id")}
    if run_id and runs and runs != {run_id}:
        raise ScopeError("cross_batch", "所选候选不属于同一批次，拒绝混批查询。")
    if not run_id:
        if len(runs) > 1:
            raise ScopeError("cross_batch", "所选候选跨批次，请先指定批次。")
        run_id = next(iter(runs), None)
    if (region or "yantai") == "demo":
        release_id, release_source = "demo-release-v1", "demo_fixture"
    else:
        release_id, release_source = resolve_release_id(run_id)
    ids = _event_ids(events)
    if not ids:
        raise ScopeError("not_found", "该批次没有可读取的候选")
    return {
        "region": region or "yantai",
        "run_id": run_id,
        "release_id": release_id,
        "release_source": release_source,
        "event_ids": ids,
        "events": events,
        "scope_digest": _digest(run_id, release_id, ids),
        "principal": principal(user) if user is not None else None,
        "role": (dict(user or {}).get("role") if user is not None else None),
    }


def issue_scope_ref(user: Mapping | None, scope: dict, *, ttl_s: int | None = None,
                    request_ref: str | None = None) -> dict:
    """由服务端签发短期范围引用；返回 ref 与可展示的摘要。"""
    ttl = DEFAULT_TTL_S if ttl_s is None else int(ttl_s)
    ttl = max(60, min(ttl, MAX_TTL_S))
    issued = int(_now())
    payload = {
        "v": SCOPE_VERSION,
        "uid": principal(user),
        "role": dict(user or {}).get("role"),
        "region": scope.get("region"),
        "run_id": scope.get("run_id"),
        "release_id": scope.get("release_id"),
        "event_ids": list(scope.get("event_ids") or []),
        "digest": scope.get("scope_digest"),
        "iat": issued,
        "exp": issued + ttl,
        "jti": request_ref or secrets.token_hex(8),
    }
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ref = ".".join([TOKEN_PREFIX, _b64(body), _sign(body)])
    return {
        "scope_ref": ref,
        "expires_at": payload["exp"],
        "request_ref": payload["jti"],
        "scope": scope_summary(scope),
    }


def verify_scope_ref(ref: str | None, user: Mapping | None) -> dict:
    """校验签名、时效、主体与当前可见性；任何不一致都拒绝。"""
    text = str(ref or "").strip()
    if not text:
        raise ScopeError("scope_required", "缺少范围引用，拒绝查询业务数据。")
    parts = text.split(".")
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
        raise ScopeError("scope_invalid", "范围引用格式无效。")
    try:
        body = _unb64(parts[1])
    except Exception as exc:  # noqa: BLE001 - 任意解码错误按无效处理
        raise ScopeError("scope_invalid", "范围引用不可解码。") from exc
    if not hmac.compare_digest(_sign(body), parts[2]):
        raise ScopeError("scope_invalid", "范围引用签名不匹配。")
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ScopeError("scope_invalid", "范围引用内容不可解析。") from exc
    if int(payload.get("v") or 0) != SCOPE_VERSION:
        raise ScopeError("scope_invalid", "范围引用版本不受支持。")
    if int(payload.get("exp") or 0) <= int(_now()):
        raise ScopeError("scope_expired", "范围引用已过期，请重新选择范围。")
    who = principal(user)
    if not hmac.compare_digest(str(payload.get("uid") or ""), who):
        raise ScopeError("scope_identity", "范围引用属于其他操作人，拒绝使用。")
    role = dict(user or {}).get("role")
    if payload.get("role") and role != payload.get("role"):
        raise ScopeError("scope_role_changed", "当前角色与签发范围时不一致，请重新选择范围。")

    scope = resolve_scope(user, region=payload.get("region") or "yantai",
                          run_id=payload.get("run_id"),
                          event_ids=payload.get("event_ids") or [],
                          require_selection=True)
    bound = set(payload.get("event_ids") or [])
    if not bound or set(scope["event_ids"]) != bound:
        raise ScopeError("scope_stale", "范围内容已变化，请重新选择范围。")
    current_release, _source = resolve_release_id(scope.get("run_id"))
    return {
        **scope,
        "release_id": payload.get("release_id") or scope.get("release_id"),
        "current_release_id": current_release,
        "release_changed": bool(payload.get("release_id")) and current_release != payload.get("release_id"),
        "scope_digest": payload.get("digest") or scope.get("scope_digest"),
        "recomputed_digest": scope.get("scope_digest"),
        "request_ref": payload.get("jti"),
        "expires_at": payload.get("exp"),
    }


def _user_from_principal(uid: str, role: str | None) -> dict:
    """把签发时的授权主体还原成最小用户对象；不携带凭据或会话。"""
    raw = str(uid or "")
    ident, _, name = raw.partition(":")
    if ident == "-":
        ident = ""
    if ident.lstrip("-").isdigit():
        ident = int(ident)
    return {
        "id": ident or None,
        "username": name or "",
        "role": role,
        "display_name": name or "",
        "active": True,
        "service_identity": True,
    }


def issue_task_ref(user: Mapping | None, scope: dict, *, change_ref: str,
                   request_ref: str, ttl_s: int = TASK_TTL_S) -> dict:
    """签发短期、只读、绑定单一更正的任务引用。

    云端与 MCP 不直接持有登录用户凭据：任务引用只含授权范围、更正号、
    请求号和到期时间，由服务端用共享密钥验签并还原原操作人重新校验。
    """
    ttl = max(60, min(int(ttl_s or TASK_TTL_S), MAX_TTL_S))
    issued = int(_now())
    payload = {
        "v": TASK_VERSION,
        "kind": "agent_revision_task",
        "uid": principal(user),
        "role": dict(user or {}).get("role"),
        "region": scope.get("region"),
        "run_id": scope.get("run_id"),
        "release_id": scope.get("release_id"),
        "event_ids": list(scope.get("event_ids") or []),
        "digest": scope.get("scope_digest"),
        "change_ref": str(change_ref or ""),
        "iat": issued,
        "exp": issued + ttl,
        "jti": str(request_ref or secrets.token_hex(8)),
        "tools": sorted(TASK_TOOLS),
    }
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode()
    ref = ".".join([TASK_PREFIX, _b64(body), _sign(body)])
    return {"task_ref": ref, "scope_ref": ref,
            "expires_at": payload["exp"], "request_ref": payload["jti"],
            "change_ref": payload["change_ref"],
            "scope": scope_summary(scope), "read_only": True}


def verify_task_ref(ref: str | None, user: Mapping | None) -> dict:
    """验签任务引用，还原原操作人并按当前可见性重算范围。

    仅允许原操作人本人或 MCP 服务身份使用；服务身份不能扩大 event_ids、
    不能改更正号，也不能绕过当前权限与版本校验。
    """
    text = str(ref or "").strip()
    if not text:
        raise ScopeError("scope_required", "缺少任务引用，拒绝查询业务数据。")
    parts = text.split(".")
    if len(parts) != 3 or parts[0] != TASK_PREFIX:
        raise ScopeError("scope_invalid", "任务引用格式无效。")
    try:
        body = _unb64(parts[1])
    except Exception as exc:  # noqa: BLE001
        raise ScopeError("scope_invalid", "任务引用不可解码。") from exc
    if not hmac.compare_digest(_sign(body), parts[2]):
        raise ScopeError("scope_invalid", "任务引用签名不匹配。")
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ScopeError("scope_invalid", "任务引用内容不可解析。") from exc
    if int(payload.get("v") or 0) != TASK_VERSION or \
            payload.get("kind") != "agent_revision_task":
        raise ScopeError("scope_invalid", "任务引用版本或类型不受支持。")
    if int(payload.get("exp") or 0) <= int(_now()):
        raise ScopeError("scope_expired", "任务引用已过期，请重新发起追溯。")
    who = str(payload.get("uid") or "")
    caller = str((dict(user or {})).get("username") or "")
    if caller != SERVICE_USERNAME and principal(user) != who:
        raise ScopeError("scope_identity", "任务引用属于其他操作人或服务身份。")
    acting = _user_from_principal(who, payload.get("role"))
    scope = resolve_scope(acting, region=payload.get("region") or "yantai",
                          run_id=payload.get("run_id"),
                          event_ids=payload.get("event_ids") or [],
                          require_selection=True)
    bound = set(payload.get("event_ids") or [])
    if not bound or set(scope["event_ids"]) != bound:
        raise ScopeError("scope_stale", "任务引用的范围已变化，请重新发起追溯。")
    return {
        **scope,
        "release_id": payload.get("release_id") or scope.get("release_id"),
        "scope_digest": payload.get("digest") or scope.get("scope_digest"),
        "request_ref": payload.get("jti"),
        "expires_at": payload.get("exp"),
        "task_ref": text,
        "change_ref": payload.get("change_ref"),
        "task_tools": list(payload.get("tools") or []),
        "acting_user": acting,
    }


def verify_ref(ref: str | None, user: Mapping | None) -> dict:
    """统一验签入口：任务引用优先，其余按普通范围引用处理。"""
    text = str(ref or "").strip()
    if text.startswith(TASK_PREFIX + "."):
        return verify_task_ref(text, user)
    return verify_scope_ref(text, user)


def scope_summary(scope: dict) -> dict:
    """给前端/工具回执的最小可核对摘要，不含事件正文。"""
    return {
        "region": scope.get("region"),
        "business_run_id": scope.get("run_id"),
        "release_id": scope.get("release_id"),
        "release_source": scope.get("release_source"),
        "scope_digest": scope.get("scope_digest"),
        "event_ids": list(scope.get("event_ids") or []),
        "event_count": len(scope.get("event_ids") or []),
    }


def workflow_inputs(scope: dict, *, request_ref: str | None = None,
                    scope_state: str = "confirmed",
                    change_ref: str | None = None,
                    as_of: str | None = None) -> dict:
    """云工作流的白名单输入；只放后端已核验的值。"""
    return {
        "scope_ref": scope.get("scope_ref"),
        "scope_state": scope_state,
        "region_alias": scope.get("region"),
        "business_run_id": scope.get("run_id"),
        "release_id": scope.get("release_id"),
        "change_ref": change_ref,
        "as_of": as_of,
        "request_ref": request_ref,
    }
