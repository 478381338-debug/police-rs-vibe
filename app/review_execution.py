"""T02 复核执行状态与一次性委托。

职责边界：
- 业务端只负责“信息是否齐全、授权与允许动作”，不在这里做影响判断；
- 一次执行（execution）绑定操作者、角色、会话、范围摘要与更正版本，原子消费；
- 云端工作流拿不到用户 scope_ref，只能用本次执行的 context_ref 换取同一份
  服务端授权上下文（主体、范围、白名单、次数、有效期）；
- 状态落盘在实例目录，进程重启后可按执行号回查；令牌与身份不写入文件。

实现选择：JSON 快照 + 文件锁（与 material_impact 相同的临界区做法）。
生产可换成 PostgreSQL 表，字段与判重语义保持一致。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import tempfile
import time
from pathlib import Path
from typing import Mapping

from app import config, review_scope

EXECUTION_TTL_S = 1800
DELEGATION_TTL_S = 600
MAX_EXECUTIONS = 500

STATUS_DRAFT = "draft"
STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUS_STOPPED = "stopped"

REVIEW_TOOLS = ("review_revision_facts", "review_event_facts", "review_counterevidence")
SERVICE_USERNAME = "agent_service"


class ExecutionError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _now() -> float:
    return time.time()


def _digest(payload: Mapping) -> str:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                     default=str).encode()).hexdigest()


def _state_path() -> Path:
    raw = (os.getenv("POLICE_REVIEW_STATE") or "").strip()
    if raw:
        return Path(raw)
    instance = (os.getenv("POLICE_INSTANCE_DIR") or "").strip()
    base = Path(instance) if instance else (config.ROOT / ".tmp" / "instance")
    return base / "agentarts_review.json"


class _FileLock:
    def __init__(self, target: Path, *, timeout: float = 10.0, stale: float = 30.0):
        self.path = target.with_suffix(target.suffix + ".lock")
        self.timeout = timeout
        self.stale = stale
        self.fd: int | None = None

    def __enter__(self):
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self.fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, str(os.getpid()).encode())
                return self
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                except OSError:
                    age = 0
                if age > self.stale:
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"获取执行状态写锁超时：{self.path}")
                time.sleep(0.005)

    def __exit__(self, *exc):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        try:
            self.path.unlink()
        except OSError:
            pass
        return False


class ReviewExecutionStore:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else _state_path()

    @staticmethod
    def _empty() -> dict:
        return {"schema": "review-execution-store-v1", "executions": {},
                "delegations": {}, "idempotency": {}, "lease": None}

    def _load(self) -> dict:
        if not self.path.exists():
            return self._empty()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 损坏时保留空状态，旧执行不可回查
            return self._empty()
        base = self._empty()
        base.update({key: data.get(key, base[key]) for key in base})
        return base

    def _save(self, state: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix="review-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            # Windows 上另一线程/进程短暂持有目标文件时 os.replace 会报 WinError 5；
            # 只重试原子替换，不放弃原子性。
            last_error = None
            for attempt in range(40):
                try:
                    os.replace(temp, self.path)
                    last_error = None
                    break
                except PermissionError as exc:
                    last_error = exc
                    time.sleep(0.01 + min(0.05, attempt * 0.002))
            if last_error is not None:
                raise last_error
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    def _locked(self):
        return _FileLock(self.path)

    # ---------------- 草稿与执行 ----------------
    def create_draft(self, *, user: Mapping, scope: Mapping, scope_ref: str,
                     change_id: str, flow_id: str | None,
                     session_id: str | None) -> dict:
        payload = {"scope_ref": scope_ref, "change_id": change_id,
                   "flow_id": flow_id, "session_id": session_id}
        with self._locked():
            state = self._load()
            self._prune(state)
            execution_ref = "draft_" + secrets.token_hex(12)
            execution_id = "exec_" + secrets.token_hex(12)
            record = {
                "execution_id": execution_id,
                "execution_ref": execution_ref,
                "state": STATUS_DRAFT,
                "stage": "awaiting_submit",
                "created_at": _now(),
                "expires_at": _now() + EXECUTION_TTL_S,
                "principal": review_scope.principal(user),
                "actor": {"id": dict(user).get("id"),
                          "username": dict(user).get("username"),
                          "display_name": dict(user).get("display_name")},
                "role": dict(user).get("role"),
                "flow_id": flow_id,
                "session_id": session_id,
                "scope_ref": scope_ref,
                "scope_digest": scope.get("scope_digest"),
                "region": scope.get("region"),
                "business_run_id": scope.get("run_id"),
                "release_id": scope.get("release_id"),
                "event_ids": list(scope.get("event_ids") or []),
                "as_of": scope.get("as_of"),
                "change_id": change_id,
                "request_digest": _digest(payload),
                "result": None,
                "receipts": [],
                "attempts": [],
                "cancel_requested": False,
            }
            state["executions"][execution_id] = record
            self._save(state)
        return {"execution_ref": execution_ref, "execution_id": execution_id,
                "expires_at": record["expires_at"], "flow_id": flow_id,
                "scope_digest": record["scope_digest"]}

    def submit(self, *, user: Mapping, execution_ref: str,
               idempotency_key: str) -> tuple[dict, bool]:
        """返回 (记录, 是否新建)。同键同内容返回原记录；同键不同内容冲突。"""
        if not idempotency_key or len(idempotency_key) < 8:
            raise ExecutionError("idempotency_required", "缺少有效的幂等键")
        with self._locked():
            state = self._load()
            self._prune(state)
            target = next((item for item in state["executions"].values()
                           if item.get("execution_ref") == execution_ref), None)
            if not target:
                raise ExecutionError("execution_not_found", "执行草稿不存在或已过期",
                                     status_code=404)
            if target.get("principal") != review_scope.principal(user):
                raise ExecutionError("execution_identity", "执行草稿属于其他操作人",
                                     status_code=403)
            key = hashlib.sha256(str(idempotency_key).encode()).hexdigest()
            bound = state["idempotency"].get(key)
            if bound:
                if bound.get("request_digest") != target.get("request_digest"):
                    raise ExecutionError("idempotency_conflict",
                                         "同一幂等键对应了不同请求", status_code=409)
                existing = state["executions"].get(bound["execution_id"])
                if existing:
                    return existing, False
            if target["state"] != STATUS_DRAFT:
                raise ExecutionError("execution_already_run", "该执行已提交，不能重复启动",
                                     status_code=409)
            if target["expires_at"] <= _now():
                raise ExecutionError("execution_expired", "执行草稿已过期，请重新确认",
                                     status_code=410)
            target["state"] = STATUS_QUEUED
            target["stage"] = "queued"
            target["submitted_at"] = _now()
            target["idempotency_digest"] = key
            state["idempotency"][key] = {"execution_id": target["execution_id"],
                                         "request_digest": target.get("request_digest")}
            self._save(state)
            return dict(target), True

    def get(self, execution_id: str, user: Mapping) -> dict:
        state = self._load()
        record = state["executions"].get(execution_id)
        if not record:
            raise ExecutionError("execution_not_found", "没有该执行记录", status_code=404)
        if record.get("principal") != review_scope.principal(user):
            raise ExecutionError("execution_not_found", "没有该执行记录", status_code=404)
        return record

    def raw(self, execution_id: str) -> dict:
        """内部执行器读取原始记录；不对外暴露，调用方必须是服务端任务。"""
        record = self._load()["executions"].get(execution_id)
        if not record:
            raise ExecutionError("execution_not_found", "没有该执行记录", status_code=404)
        return record

    def update(self, execution_id: str, **fields) -> dict:
        with self._locked():
            state = self._load()
            record = state["executions"].get(execution_id)
            if not record:
                raise ExecutionError("execution_not_found", "没有该执行记录", status_code=404)
            record.update(fields)
            self._save(state)
            return dict(record)

    def cancel(self, execution_id: str, user: Mapping) -> dict:
        with self._locked():
            state = self._load()
            record = state["executions"].get(execution_id)
            if not record:
                raise ExecutionError("execution_not_found", "没有该执行记录", status_code=404)
            if record.get("principal") != review_scope.principal(user):
                raise ExecutionError("execution_not_found", "没有该执行记录", status_code=404)
            if record["state"] in (STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED):
                return dict(record)
            record["cancel_requested"] = True
            record["state"] = STATUS_CANCELLED
            record["stage"] = "cancelled"
            record["cancelled_at"] = _now()
            record["cancel_note"] = "取消只停止本端展示与后续步骤；已发出的云端调用可能继续计费。"
            self._revoke_delegations(state, execution_id)
            self._save(state)
            return dict(record)

    # ---------------- 一次性委托 ----------------
    def issue_context(self, *, execution_id: str, user: Mapping,
                      service_identity: str) -> dict:
        with self._locked():
            state = self._load()
            record = state["executions"].get(execution_id)
            if not record:
                raise ExecutionError("execution_not_found", "没有该执行记录", status_code=404)
            if record.get("principal") != review_scope.principal(user):
                raise ExecutionError("execution_identity", "执行不属于当前操作人",
                                     status_code=403)
            if record["state"] in (STATUS_CANCELLED, STATUS_FAILED, STATUS_STOPPED):
                raise ExecutionError("execution_closed", "执行已结束，不能签发委托",
                                     status_code=409)
            expires = min(record["expires_at"], _now() + DELEGATION_TTL_S)
            context_ref = "ctx_" + secrets.token_hex(24)
            state["delegations"][context_ref] = {
                "context_ref": context_ref,
                "execution_id": execution_id,
                "principal": record["principal"],
                "role": record.get("role"),
                "service_identity": service_identity,
                "scope_digest": record.get("scope_digest"),
                "region": record.get("region"),
                "business_run_id": record.get("business_run_id"),
                "release_id": record.get("release_id"),
                "event_ids": list(record.get("event_ids") or []),
                "change_id": record.get("change_id"),
                "as_of": record.get("as_of"),
                "allowed_tools": list(REVIEW_TOOLS),
                "max_calls": 12,
                "calls": 0,
                "issued_at": _now(),
                "expires_at": expires,
            }
            self._save(state)
        return {"context_ref": context_ref, "expires_at": expires,
                "allowed_tools": list(REVIEW_TOOLS), "max_calls": 12}

    def verify_context(self, context_ref: str, *, service_identity: str) -> dict:
        with self._locked():
            state = self._load()
            record = state["delegations"].get(str(context_ref or ""))
            if not record:
                raise ExecutionError("context_invalid", "委托上下文不存在", status_code=403)
            if record.get("expires_at", 0) <= _now():
                state["delegations"].pop(context_ref, None)
                self._save(state)
                raise ExecutionError("context_expired", "委托上下文已过期", status_code=403)
            if str(record.get("service_identity")) != str(service_identity):
                raise ExecutionError("context_identity", "委托不属于当前服务身份",
                                     status_code=403)
            execution = state["executions"].get(record.get("execution_id")) or {}
            if execution.get("state") in (STATUS_CANCELLED, STATUS_FAILED, STATUS_STOPPED):
                raise ExecutionError("context_revoked", "执行已结束，委托失效", status_code=403)
            if int(record.get("calls") or 0) >= int(record.get("max_calls") or 0):
                raise ExecutionError("context_limit", "委托调用次数已用尽", status_code=429)
            record["calls"] = int(record.get("calls") or 0) + 1
            self._save(state)
        return dict(record)

    def _revoke_delegations(self, state: dict, execution_id: str) -> None:
        for key in [key for key, item in state["delegations"].items()
                    if item.get("execution_id") == execution_id]:
            state["delegations"].pop(key, None)

    def revoke_execution(self, execution_id: str) -> None:
        with self._locked():
            state = self._load()
            self._revoke_delegations(state, execution_id)
            self._save(state)

    # ---------------- 单次租约（仅用于平台 MCP 节点无法传参时的显式降级） ----------------
    def activate_lease(self, *, execution_id: str, context_ref: str,
                       service_identity: str) -> dict:
        """为紧接着的一次云端调用登记唯一租约；新租约覆盖旧的未用租约。"""
        with self._locked():
            state = self._load()
            record = state["executions"].get(execution_id)
            if not record:
                raise ExecutionError("execution_not_found", "没有该执行记录", status_code=404)
            if record["state"] in (STATUS_CANCELLED, STATUS_FAILED, STATUS_STOPPED):
                raise ExecutionError("execution_closed", "执行已结束，不能登记租约",
                                     status_code=409)
            state["lease"] = {
                "execution_id": execution_id,
                "context_ref": context_ref,
                "service_identity": service_identity,
                "issued_at": _now(),
                "expires_at": min(record["expires_at"], _now() + 300),
            }
            self._save(state)
            return dict(state["lease"])

    def lease_context_ref(self, service_identity: str) -> str | None:
        """参数为空时取唯一未过期租约；不存在/过期/服务不符/执行已结束都返回 None。"""
        if (os.getenv("POLICE_REVIEW_LEASE_FALLBACK") or "0").strip() != "1":
            return None
        with self._locked():
            state = self._load()
            lease = state.get("lease") or {}
            if not lease or lease.get("expires_at", 0) <= _now():
                state["lease"] = None
                self._save(state)
                return None
            if str(lease.get("service_identity")) != str(service_identity):
                return None
            execution = state["executions"].get(lease.get("execution_id")) or {}
            if execution.get("state") in (STATUS_CANCELLED, STATUS_FAILED, STATUS_STOPPED):
                state["lease"] = None
                self._save(state)
                return None
            return str(lease.get("context_ref"))

    def clear_lease(self, execution_id: str) -> None:
        with self._locked():
            state = self._load()
            lease = state.get("lease") or {}
            if lease.get("execution_id") == execution_id:
                state["lease"] = None
                self._save(state)

    def append_receipt(self, execution_id: str, receipt: dict) -> None:
        with self._locked():
            state = self._load()
            record = state["executions"].get(execution_id)
            if not record:
                raise ExecutionError("execution_not_found", "没有该执行记录", status_code=404)
            record.setdefault("receipts", []).append(receipt)
            self._save(state)

    def has_receipt(self, execution_id: str, receipt_id: str) -> bool:
        record = self._load()["executions"].get(execution_id) or {}
        return any(str(item.get("receipt_id")) == str(receipt_id)
                   for item in record.get("receipts") or [])

    def _prune(self, state: dict) -> None:
        now = _now()
        for key in [key for key, item in state["executions"].items()
                    if item.get("expires_at", 0) <= now and
                    item.get("state") in (STATUS_DRAFT, STATUS_QUEUED)]:
            state["executions"].pop(key, None)
        for key in [key for key, item in state["delegations"].items()
                    if item.get("expires_at", 0) <= now]:
            state["delegations"].pop(key, None)
        if len(state["executions"]) > MAX_EXECUTIONS:
            ordered = sorted(state["executions"].items(),
                             key=lambda item: item[1].get("created_at") or 0)
            for key, _item in ordered[:len(ordered) - MAX_EXECUTIONS]:
                state["executions"].pop(key, None)


_STORE: ReviewExecutionStore | None = None


def store() -> ReviewExecutionStore:
    global _STORE
    path = _state_path()
    if _STORE is None or _STORE.path != path:
        _STORE = ReviewExecutionStore(path)
    return _STORE


def reset_store_for_tests(path: str | Path | None = None) -> None:
    global _STORE
    _STORE = ReviewExecutionStore(path) if path else None


def resolve_delegated_scope(context_ref: str, *, service_identity: str) -> dict:
    """把 context_ref 换成服务端保存的授权上下文；不返回任何令牌或用户身份。"""
    record = store().verify_context(context_ref, service_identity=service_identity)
    from app import agent_tools, yantai_api

    region = record.get("region") or "yantai"
    event_ids = list(record.get("event_ids") or [])
    if region == "demo":
        from app import review_scope
        scope = review_scope.resolve_scope(None, region="demo",
                                          run_id=record.get("business_run_id"),
                                          event_ids=event_ids,
                                          require_selection=True)
        scope["scope_digest"] = record.get("scope_digest")
        return scope
    events = yantai_api._events(region, record.get("business_run_id"))
    index = {str(item.get("id")).upper(): item for item in events}
    missing = [event for event in event_ids if event.upper() not in index]
    if missing:
        raise ExecutionError("context_scope_stale", "委托范围中的对象已不可见",
                             status_code=403)
    return {
        "region": region,
        "run_id": record.get("business_run_id"),
        "release_id": record.get("release_id"),
        "event_ids": event_ids,
        "events": [index[event.upper()] for event in event_ids],
        "scope_digest": record.get("scope_digest"),
        "principal": record.get("principal"),
        "role": record.get("role"),
        "scope_ref": None,
    }


def service_identity_from_headers(headers: Mapping[str, str]) -> str | None:
    """受限 MCP 入口的服务身份：只接受专用令牌，不解析 Cookie 会话。"""
    lowered = {str(key).lower(): value for key, value in dict(headers or {}).items()}
    expected = (os.getenv("POLICE_REVIEW_MCP_TOKEN") or "").strip()
    if not expected:
        return None
    header = str(lowered.get("authorization") or "")
    if not header.lower().startswith("bearer "):
        return None
    token = header[7:].strip()
    if not secrets.compare_digest(token, expected):
        return None
    return SERVICE_USERNAME
