"""T04 平台观测查询与 Trace 强关联。

边界：
- 只读：ListOpsTrace / ShowOpsTrace，不修改平台记录；
- 只有“平台明确返回的 TraceID”或“唯一一条链里能复核本次 request_ref / 工具回执号”
  才算同次；时间接近、提问相同、同会话都不够；
- 缺权限、延迟或缺节点时如实标注，不重发推理、不伪造成功。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Mapping

CONFIGURED_STATUS = "unconfigured"
PENDING = "pending"
LINKED = "linked"
MANUAL = "manual"
AMBIGUOUS = "ambiguous"
UNVERIFIED = "unverified"
MISMATCH = "mismatch"
NOT_FOUND = "not_found"

DEFAULT_WINDOW_MS = 120_000


def configured() -> bool:
    return bool((os.getenv("POLICE_AGENTARTS_OBS_URL") or "").strip())


def _base_url() -> str:
    raw = (os.getenv("POLICE_AGENTARTS_OBS_URL") or "").strip()
    if not raw:
        raise RuntimeError("未配置 POLICE_AGENTARTS_OBS_URL，无法查询平台观测")
    return raw.rstrip("/")


def _headers(body: bytes, url: str) -> dict:
    from app import agent_runtime

    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    return agent_runtime._apply_auth(headers, body, url)


def _post(path: str, payload: Mapping, *, timeout: float = 15.0) -> dict:
    url = _base_url() + path
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers=_headers(body, url),
                                     method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8") or "{}")


def _get(path: str, *, timeout: float = 15.0) -> dict:
    url = _base_url() + path
    request = urllib.request.Request(url, headers=_headers(b"", url), method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8") or "{}")


def list_traces(*, resource_id: str, started_ms: int, ended_ms: int,
                session_id: str | None = None,
                trace_id: str | None = None) -> dict:
    """POST /v1/ops/observation/traces；只发必要的过滤字段。"""
    payload = {
        "resource_id": resource_id,
        "start_time": int(started_ms),
        "end_time": int(ended_ms),
    }
    if session_id:
        payload["session_id"] = session_id
    if trace_id:
        payload["trace_id"] = trace_id
    return _post("/v1/ops/observation/traces", payload)


def show_trace(trace_id: str) -> dict:
    return _get("/v1/ops/observation/traces/" + urllib.parse.quote(str(trace_id)))


def _span_text(span: Mapping) -> str:
    parts = [str(span.get("name") or ""), str(span.get("span_type") or "")]
    for key in ("input", "output", "attributes", "metadata"):
        value = span.get(key)
        if value:
            parts.append(json.dumps(value, ensure_ascii=False, default=str)[:4000])
    return " ".join(parts)


def _flatten_spans(trace: Mapping) -> list[dict]:
    spans = trace.get("span_list") or trace.get("spans") or []
    out: list[dict] = []

    def walk(items: list) -> None:
        for item in items or []:
            if not isinstance(item, dict):
                continue
            out.append(item)
            for key in ("children", "child_spans", "sub_spans"):
                if isinstance(item.get(key), list):
                    walk(item[key])

    walk(list(spans))
    return out


def summarize_spans(trace: Mapping) -> list[dict]:
    items = []
    for span in _flatten_spans(trace)[:60]:
        items.append({
            "span_id": span.get("span_id") or span.get("id"),
            "parent_span_id": span.get("parent_span_id") or span.get("parent_id"),
            "name": span.get("name"),
            "type": span.get("span_type") or span.get("type"),
            "status": span.get("status") or span.get("status_code"),
            "start_time": span.get("start_time"),
            "end_time": span.get("end_time"),
            "duration_ms": span.get("duration") or span.get("latency"),
        })
    return items


def match_trace(*, attempt: Mapping, candidates: list[dict],
                platform_trace_id: str | None = None) -> dict:
    """按强关联规则选出唯一 Trace；返回 link_status 与匹配依据。"""
    request_ref = str(attempt.get("request_ref") or "")
    receipt_id = str(attempt.get("receipt_id") or "")
    if platform_trace_id:
        hits = [item for item in candidates
                if str(item.get("trace_id")) == str(platform_trace_id)]
        if len(hits) == 1:
            return {"link_status": LINKED, "method": "platform_trace_id",
                    "trace": hits[0], "trace_id": platform_trace_id}
        return {"link_status": UNVERIFIED, "method": "platform_trace_id",
                "trace": None, "reason": "platform_trace_not_in_list"}
    matched = []
    for item in candidates:
        text = json.dumps(item, ensure_ascii=False, default=str)
        tokens = [token for token in (request_ref, receipt_id) if token]
        if tokens and any(token in text for token in tokens):
            matched.append(item)
    if len(matched) == 1:
        return {"link_status": LINKED, "method": "unique_marker",
                "trace": matched[0], "trace_id": matched[0].get("trace_id")}
    if len(matched) > 1:
        return {"link_status": AMBIGUOUS, "method": "unique_marker",
                "trace": None, "candidates": [item.get("trace_id")
                                              for item in matched[:5]]}
    if not candidates:
        return {"link_status": NOT_FOUND, "method": "unique_marker", "trace": None}
    if len(candidates) == 1:
        return {"link_status": UNVERIFIED, "method": "single_candidate_no_marker",
                "trace": candidates[0], "trace_id": candidates[0].get("trace_id"),
                "reason": "候选链里没有本次 request_ref / 回执号，不能仅凭唯一候选判定同次"}
    return {"link_status": NOT_FOUND, "method": "unique_marker", "trace": None,
            "reason": "多条候选但无本次标记"}


def verify_fields(*, trace: Mapping, attempt: Mapping,
                  expected_tools: list[str] | None = None) -> list[str]:
    """字段冲突清单；空表示可核对字段一致。

    只把本次 request_ref 与工具名当作强制标记：业务回执号由服务端分配，
    不一定出现在平台 Span 里，不作为关联前提。
    """
    conflicts: list[str] = []
    text = json.dumps(trace, ensure_ascii=False, default=str)
    request_ref = attempt.get("request_ref")
    if request_ref and str(request_ref) not in text:
        conflicts.append(f"marker_missing:{request_ref}")
    for tool in expected_tools or []:
        if tool and tool not in text:
            conflicts.append(f"tool_missing:{tool}")
    expected_scope = attempt.get("scope_digest")
    if expected_scope and expected_scope not in text:
        conflicts.append("scope_digest_missing")
    return conflicts


def link_attempt(*, attempt: Mapping, resource_id: str,
                 window_ms: int = DEFAULT_WINDOW_MS,
                 session_id: str | None = None,
                 expected_tools: list[str] | None = None,
                 manual: Mapping | None = None) -> dict:
    """查询并关联一次外呼；返回可直接落盘的 trace_link 片段。"""
    started = int(attempt.get("started_ms") or (time.time() * 1000) - window_ms)
    ended = int(attempt.get("ended_ms") or (time.time() * 1000) + 5_000)
    record = {
        "schema": "trace-link.v1",
        "attempt_id": attempt.get("attempt_id"),
        "request_ref": attempt.get("request_ref"),
        "resource_id": resource_id,
        "queried_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "window_ms": [started, ended],
        "link_status": CONFIGURED_STATUS if not configured() else NOT_FOUND,
    }
    if not configured():
        record["reason"] = "未配置 POLICE_AGENTARTS_OBS_URL；未执行平台查询"
        return record
    if manual:
        record.update({"link_status": MANUAL,
                       "method": "console_manual_check",
                       "trace_id": manual.get("trace_id"),
                       "checked_fields": list(manual.get("checked_fields") or []),
                       "operator": manual.get("operator"),
                       "note": "控制台人工按同一规则核对；投屏只显示短别名。"})
        return record
    try:
        listed = list_traces(resource_id=resource_id, started_ms=started,
                             ended_ms=ended, session_id=session_id)
    except urllib.error.HTTPError as exc:
        record.update({"link_status": UNVERIFIED,
                       "reason": f"http_{exc.code}"})
        return record
    except Exception as exc:  # noqa: BLE001 - 查询失败要留原因
        record.update({"link_status": UNVERIFIED,
                       "reason": f"{type(exc).__name__}"})
        return record
    candidates = listed.get("trace_list") or listed.get("traces") or listed.get("items") or []
    matched = match_trace(attempt=attempt, candidates=list(candidates))
    record.update({key: value for key, value in matched.items() if key != "trace"})
    if matched.get("link_status") != LINKED:
        return record
    trace = matched["trace"]
    trace_id = str(trace.get("trace_id"))
    try:
        detail = show_trace(trace_id)
    except Exception as exc:  # noqa: BLE001
        record.update({"link_status": UNVERIFIED,
                       "reason": f"detail_unavailable:{type(exc).__name__}"})
        return record
    conflicts = verify_fields(trace=detail, attempt=attempt,
                              expected_tools=expected_tools)
    record["trace_id"] = trace_id
    record["span_summary"] = summarize_spans(detail)
    record["conflicts"] = conflicts
    record["link_status"] = MISMATCH if conflicts else LINKED
    record["note"] = ("字段冲突，拒绝判定为同次。" if conflicts else
                      "仅时间接近或同会话不可判定；本结果已按标记与工具名核对。")
    return record


def public_view(link: Mapping | None) -> dict:
    """页面只显示一致的短别名与核验状态，不暴露 TraceID 全量。"""
    data = dict(link or {})
    trace_id = str(data.get("trace_id") or "")
    return {
        "link_status": data.get("link_status") or PENDING,
        "method": data.get("method"),
        "trace_alias": (trace_id[:8] + "…") if trace_id else None,
        "model_ms": data.get("model_ms"),
        "span_count": len(data.get("span_summary") or []),
        "conflicts": data.get("conflicts") or [],
        "note": data.get("note") or data.get("reason"),
    }
