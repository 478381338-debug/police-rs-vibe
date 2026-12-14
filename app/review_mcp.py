"""T02 受限 MCP 入口的三项只读工具。

- 只接受本次执行的 `context_ref`，不接收用户 scope_ref、任意 URL 或替代范围；
- 每个物理调用单独回执号；同一执行跨调用共享只读快照摘要；
- 只返回字段白名单，不含内部路径、用户身份或原始坐标。
"""
from __future__ import annotations

import hashlib
import time
from typing import Mapping

from app import review_execution

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}

COMMON_PROPERTIES = {
    "context_ref": {"type": "string", "maxLength": 80,
                    "description": "本次执行的一次性委托引用"},
    "request_ref": {"type": "string", "maxLength": 80,
                    "description": "调用方随机请求标记，用于回查"},
}


def schemas() -> list[dict]:
    return [
        {
            "name": "review_revision_facts",
            "description": "读取本次更正对已核准范围内每条建议的引用与失效原因；只读，不创建待办或签收。",
            "inputSchema": {"type": "object", "properties": dict(COMMON_PROPERTIES),
                            "required": ["context_ref", "request_ref"],
                            "additionalProperties": False},
            "annotations": dict(READ_ONLY),
        },
        {
            "name": "review_event_facts",
            "description": "读取单条事件的成像窗口、四态、几何与来源摘要；只读。",
            "inputSchema": {"type": "object",
                            "properties": {**COMMON_PROPERTIES,
                                           "event_id": {"type": "string", "maxLength": 80}},
                            "required": ["context_ref", "request_ref", "event_id"],
                            "additionalProperties": False},
            "annotations": dict(READ_ONLY),
        },
        {
            "name": "review_counterevidence",
            "description": "在已有事实回执基础上读取替代解释、决定性反证、缺口与允许动作；只读。",
            "inputSchema": {"type": "object",
                            "properties": {**COMMON_PROPERTIES,
                                           "receipt_id": {"type": "string", "maxLength": 80},
                                           "event_id": {"type": "string", "maxLength": 80}},
                            "required": ["context_ref", "request_ref", "receipt_id",
                                         "event_id"],
                            "additionalProperties": False},
            "annotations": dict(READ_ONLY),
        },
    ]


def _receipt(execution_id: str, tool: str, request_ref: str, payload: Mapping) -> str:
    raw = f"{execution_id}|{tool}|{request_ref}|{sorted(payload.items(), key=lambda kv: kv[0])}"
    return "rcpt_" + hashlib.sha256(raw.encode()).hexdigest()[:20]


def _verify(context_ref: str, service_identity: str) -> dict:
    ref = str(context_ref or "").strip()
    if not ref:
        # 平台 MCP 节点无法绑定输入时的显式降级：只取同一服务身份下唯一的未过期租约。
        ref = review_execution.store().lease_context_ref(service_identity) or ""
    if not ref:
        raise review_execution.ExecutionError(
            "context_missing", "缺少 context_ref，且没有可用的本次执行租约", status_code=403)
    return review_execution.store().verify_context(
        ref, service_identity=service_identity)


def _delegated_user(record: Mapping) -> dict:
    execution = review_execution.store().raw(str(record["execution_id"]))
    actor = execution.get("actor") or {}
    return {"id": actor.get("id"), "username": actor.get("username") or "delegated",
            "display_name": actor.get("display_name"), "role": execution.get("role")}


ALLOWED_ROLES = ("admin", "commander", "reviewer")


def review_revision_facts(arguments: Mapping, service_identity: str) -> dict:
    from app import agent_tools, material_impact, review_execution

    context_ref = str(arguments.get("context_ref") or "").strip()
    request_ref = str(arguments.get("request_ref") or "").strip()
    if not context_ref:
        return {"ok": False, "error": {"code": "context_required",
                                       "message": "context_ref 不能为空"}}
    if not request_ref or len(request_ref) > 80:
        return {"ok": False, "error": {"code": "request_required",
                                       "message": "request_ref 必填且不超过 80 字符"}}
    context = _verify(context_ref, service_identity)
    execution_id = str(context["execution_id"])
    if str(context.get("role") or "") not in ALLOWED_ROLES:
        return {"ok": False, "error": {"code": "role_not_allowed",
                                       "message": "当前角色无权读取更正影响"}}
    execution = review_execution.store().raw(execution_id)
    bound = str(execution.get("cloud_request_ref") or "").strip()
    if bound and request_ref != bound:
        return {"ok": False, "error": {"code": "request_mismatch",
                                       "message": "request_ref 与本次云端尝试不一致"}}
    change_id = str(context.get("change_id") or "")
    if not change_id:
        return {"ok": False, "error": {"code": "no_change", "message": "本次执行没有绑定更正"}}
    status = agent_tools.material_store_status()
    if not status["connected"]:
        return {"ok": False, "error": {"code": "not_connected",
                                       "message": status["reason"] or "真实更正资料未接入"}}
    try:
        store = agent_tools._material_store()
    except agent_tools.ToolError as exc:
        return {"ok": False, "error": {"code": exc.code, "message": exc.message}}
    revision = store.state["revisions"].get(change_id)
    if not revision or revision.get("region") != context.get("region"):
        return {"ok": False, "error": {"code": "not_found",
                                       "message": "没有该更正记录或不属于本次范围"}}
    whitelist = status.get("source_whitelist") or []
    if status["mode"] == "real" and whitelist and             revision.get("source") not in whitelist:
        return {"ok": False, "error": {"code": "source_not_allowed",
                                       "message": "该更正来源不在允许清单内"}}
    started = time.monotonic()
    explanation = material_impact.explain_revision(
        store=store, change_id=change_id, region=context.get("region"),
        business_run_id=context.get("business_run_id"),
        event_ids=list(context.get("event_ids") or []),
        as_of=context.get("as_of") or revision.get("available_at"))
    receipt_id = _receipt(execution_id, "review_revision_facts",
                          str(arguments.get("request_ref") or ""),
                          {"change_id": change_id,
                           "snapshot": explanation.get("snapshot_digest") or ""})
    payload = {
        "ok": True,
        "receipt_id": receipt_id,
        "change_id": change_id,
        "assessment": explanation.get("status"),
        "coverage": explanation.get("coverage") or {},
        "snapshot_digest": explanation.get("snapshot_digest"),
        "decisions": explanation.get("decisions") or [],
        "removed_cells": explanation.get("removed_cells") or [],
        "added_cells": explanation.get("added_cells") or [],
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "read_only": True,
    }
    review_execution.store().append_receipt(execution_id, {
        "receipt_id": receipt_id, "tool": "review_revision_facts",
        "ok": True, "snapshot_digest": explanation.get("snapshot_digest"),
        "elapsed_ms": payload["elapsed_ms"]})
    return payload


def review_event_facts(arguments: Mapping, service_identity: str) -> dict:
    from app import yantai_api

    context = _verify(str(arguments.get("context_ref")), service_identity)
    execution_id = str(context["execution_id"])
    event_id = str(arguments.get("event_id") or "").strip()
    if not event_id:
        return {"ok": False, "error": {"code": "bad_request", "message": "缺少 event_id"}}
    allowed = {str(item).upper() for item in context.get("event_ids") or []}
    if event_id.upper() not in allowed:
        return {"ok": False, "error": {"code": "scope_violation",
                                       "message": "事件不在本次委托范围"}}
    region = str(context.get("region") or "yantai")
    started = time.monotonic()
    if region == "demo":
        from app import review_scope

        try:
            events = review_scope._load_events("demo", context.get("business_run_id"))
        except review_scope.ScopeError as exc:
            return {"ok": False, "error": {"code": exc.code, "message": exc.message}}
    else:
        events = yantai_api._events(region, context.get("business_run_id"))
    event = next((item for item in events
                  if str(item.get("id")).upper() == event_id.upper()), None)
    if event is None:
        return {"ok": False, "error": {"code": "not_found", "message": "事件不可见"}}
    receipt_id = _receipt(execution_id, "review_event_facts",
                          str(arguments.get("request_ref") or ""), {"event": event_id})
    fields = {
        "event_id": event.get("id"),
        "observation_status": event.get("observation_status"),
        "activity_status": event.get("activity_status"),
        "compliance_status": event.get("compliance_status"),
        "change_state": event.get("change_state"),
        "window": event.get("window"),
        "geometry_available": bool(event.get("geometry_available",
                                              event.get("has_geometry"))),
        "source": event.get("source"),
        "layer_refs": (event.get("layers") or [])[:6] if isinstance(
            event.get("layers"), list) else None,
    }
    payload = {
        "ok": True,
        "receipt_id": receipt_id,
        "snapshot_digest": context.get("scope_digest"),
        "event": {key: value for key, value in fields.items() if value is not None},
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "read_only": True,
    }
    review_execution.store().append_receipt(execution_id, {
        "receipt_id": receipt_id, "tool": "review_event_facts",
        "ok": True, "snapshot_digest": context.get("scope_digest"),
        "elapsed_ms": payload["elapsed_ms"]})
    return payload


def review_counterevidence(arguments: Mapping, service_identity: str) -> dict:
    from app import agent_tools

    context = _verify(str(arguments.get("context_ref")), service_identity)
    execution_id = str(context["execution_id"])
    receipt_id = str(arguments.get("receipt_id") or "")
    event_id = str(arguments.get("event_id") or "").strip()
    if not event_id:
        return {"ok": False, "error": {"code": "bad_request", "message": "缺少 event_id"}}
    if not review_execution.store().has_receipt(execution_id, receipt_id):
        return {"ok": False, "error": {"code": "receipt_not_found",
                                       "message": "回执不属于本次执行"}}
    user = _delegated_user({"execution_id": execution_id})
    started = time.monotonic()
    parts: dict = {}
    for tool in ("classify_disturbance", "score_evidence_sufficiency"):
        result = agent_tools.call_tool(tool, {"event_id": event_id}, user)
        parts[tool] = (result.get("data") if result.get("ok")
                       else {"error": result.get("error")})
    payload = {
        "ok": True,
        "receipt_id": _receipt(execution_id, "review_counterevidence",
                               str(arguments.get("request_ref") or ""),
                               {"receipt": receipt_id, "event": event_id}),
        "parent_receipt_id": receipt_id,
        "event_id": event_id,
        "counterevidence": parts,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "read_only": True,
    }
    review_execution.store().append_receipt(execution_id, {
        "receipt_id": payload["receipt_id"], "tool": "review_counterevidence",
        "ok": True, "elapsed_ms": payload["elapsed_ms"]})
    return payload


TOOLS = {
    "review_revision_facts": review_revision_facts,
    "review_event_facts": review_event_facts,
    "review_counterevidence": review_counterevidence,
}


def call_tool(name: str, arguments: Mapping, service_identity: str) -> dict:
    handler = TOOLS.get(name)
    if not handler:
        return {"ok": False, "error": {"code": "unknown_tool", "message": f"未知工具：{name}"}}
    try:
        return handler(arguments or {}, service_identity)
    except review_execution.ExecutionError as exc:
        return {"ok": False, "error": {"code": exc.code, "message": exc.message}}
    except Exception as exc:  # noqa: BLE001 - 工具异常要回给调用方
        return {"ok": False, "error": {"code": "tool_failed",
                                       "message": str(exc)[:200]}}
