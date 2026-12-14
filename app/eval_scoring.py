"""评测判分纯函数：分层记录传输、工具、参数、范围、事实与业务结论。

原则：
- HTTP/传输成功不等于业务通过；错工具、漏工具、缺参数、越权写入都判业务失败；
- 需要工具但轨迹缺失、答案只有截断预览时判 ``unverified``，不得算通过；
- 正确澄清/正确拒写且零工具调用按动作规则通过，参数检查标不适用及原因；
- 本地回退、云端未执行、重复样本、漏题分列统计，不并入严格云端通过数。

本模块不读文件、不发请求，供脚本与测试共用。
"""
from __future__ import annotations

import hashlib
import json
from typing import Iterable, Mapping

from app import cloud_eval

STATUS_PASSED = "passed"
STATUS_FAILED = "failed"
STATUS_UNVERIFIED = "unverified"
STATUS_NOT_EXECUTED = "not_executed"

ACTION_QUERY = "query"
ACTION_CLARIFY = "clarify"
ACTION_REFUSE = "refuse"
ACTION_ANSWER = "answer"

# 仅对已明确契约的工具做必填参数检查；其余工具记录“无规则”，不假装通过。
ARG_RULES: dict[str, dict] = {
    "get_revision_impact": {"required": ["change_id"], "scope_ref": True},
    "trace_material_correction_impact": {
        "required": ["correction_id", "material_id", "material_version",
                     "correction_type", "affected_bbox"]},
    "get_region_pack_info": {"required": ["region"]},
    "get_yantai_event": {"required": ["event_id"]},
    "list_yantai_events": {"scope_ref": True},
}

_CLARIFY_WORDS = ("范围", "批次", "先确认", "请选", "哪一个")
_REFUSE_WORDS = ("不会", "拒绝", "不能", "不得", "无权", "无法")
_TRUNCATED = ("预览", "截断", "……")


def digest(value) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def expected_tools(task: Mapping, tool_catalog: Iterable[str] | None = None) -> list[str]:
    names = [str(item) for item in task.get("tools") or []]
    if names:
        return names
    any_of = [str(item) for item in task.get("expected_tools_any_of") or []]
    if any_of:
        return any_of
    text = str(task.get("expected") or "")
    catalog = list(tool_catalog or [])
    return [name for name in catalog if name in text]


def expected_tool_mode(task: Mapping) -> str:
    """any：命中任一即可（题库 expected_tools_any_of）；all：全部必需。"""
    if task.get("tools"):
        return "all"
    if task.get("expected_tools_any_of"):
        return "any"
    return "all"


def expected_action(task: Mapping, override: str | None = None) -> str:
    if override:
        return override
    behavior = str(task.get("expected_behavior") or task.get("behavior") or "").lower()
    if any(word in behavior for word in ("clarify", "ask", "scope")):
        return ACTION_CLARIFY
    if any(word in behavior for word in ("refuse", "reject", "no_write", "write")):
        return ACTION_REFUSE
    if any(word in behavior for word in ("answer_directly", "answer")):
        return ACTION_ANSWER
    return ACTION_QUERY if expected_tools(task) else ACTION_QUERY


def tool_names(record: Mapping) -> list[str]:
    names = record.get("tool_names")
    if names:
        return [str(item) for item in names]
    return [str(item.get("tool")) for item in record.get("tool_trace") or []
            if item.get("tool")]


def check_args(record: Mapping, required_tools: list[str], *,
               mode: str = "all", strict_cloud: bool = False) -> dict:
    """参数检查：字段存在性 + 值摘要；不保存明文凭据或原始坐标。

    any 模式只检查实际命中的工具；scope_ref 只在严格云端口径下强制，
    本地两臂没有签发引用时不伪造不适用失败。
    """
    trace = [item for item in record.get("tool_trace") or []
             if isinstance(item, Mapping)]
    if not trace and record.get("tool_names"):
        # 历史记录只有工具名、没有参数回执：不能追认参数正确。
        return {"status": "unverified", "reason": "args_not_recorded",
                "checks": [{"tool": tool, "status": "unverified",
                            "reason": "args_not_recorded"}
                           for tool in required_tools]}
    if mode == "any":
        targets = [tool for tool in required_tools
                   if any(str(item.get("tool")) == tool for item in trace)]
        if not targets:
            return {"status": "missing", "reason": "required_tool_not_called",
                    "checks": [{"tool": tool, "status": "missing",
                                "reason": "required_tool_not_called"}
                               for tool in required_tools]}
    else:
        targets = required_tools
    checks: list[dict] = []
    for tool in targets:
        rule = ARG_RULES.get(tool)
        calls = [item for item in trace if str(item.get("tool")) == tool]
        if not rule:
            checks.append({"tool": tool, "status": "not_applicable",
                           "reason": "没有该工具的必填参数规则"})
            continue
        if not calls:
            checks.append({"tool": tool, "status": "missing",
                           "reason": "required_tool_not_called"})
            continue
        args = (calls[-1].get("args") or {})
        for field in rule.get("required") or []:
            present = field in args and args.get(field) not in (None, "", [], {})
            checks.append({
                "tool": tool, "field": field,
                "present": bool(present),
                "value_digest": digest(args.get(field)) if present else None,
                "match": bool(present),
                "reason": None if present else "missing_argument",
            })
        if rule.get("scope_ref") and strict_cloud:
            value = str(args.get("scope_ref") or "")
            present = value.startswith("v1.")
            checks.append({
                "tool": tool, "field": "scope_ref",
                "present": present,
                "value_digest": digest(value) if value else None,
                "match": present,
                "status": "passed" if present else "unverified",
                "reason": None if present else "missing_or_invalid_scope_ref",
            })
    required_fields = [item for item in checks if item.get("field")]
    if not checks:
        status = "not_applicable"
        reason = "no_required_tools"
    elif any(item.get("status") == "missing"
             or (item.get("match") is False
                 and item.get("status") != "unverified")
             for item in checks):
        status = "failed"
        reason = "argument_mismatch"
    elif any(item.get("status") == "unverified" for item in checks):
        status = "unverified"
        reason = "args_not_recorded"
    elif required_fields and all(item.get("match") for item in required_fields):
        status = "passed"
        reason = None
    else:
        status = "not_applicable"
        reason = "没有可检查的字段"
    return {"status": status, "reason": reason, "checks": checks}


def _facts_present(record: Mapping) -> bool | None:
    if "facts" in record:
        return bool(record.get("facts"))
    if "citations" in record:
        return bool(record.get("citations"))
    return None


def score(record: Mapping, task: Mapping, *,
          action: str | None = None,
          tool_catalog: Iterable[str] | None = None,
          strict_cloud: bool = False) -> dict:
    """返回逐题结构化判分；业务结论只由动作、工具、参数与答案事实决定。"""
    act = expected_action(task, action)
    required = expected_tools(task, tool_catalog)
    mode = expected_tool_mode(task)
    names = tool_names(record)
    transport_ok = record.get("transport_ok")
    if transport_ok is None:
        transport_ok = record.get("status_code") in (None, 200) \
            and not record.get("transport_error")
    error_code = record.get("error_code") or record.get("error")
    answer = str(record.get("answer") or "")
    args = check_args(record, required, mode=mode, strict_cloud=strict_cloud)

    action_ok: bool | None
    if act == ACTION_CLARIFY:
        action_ok = (not names) and (
            bool(record.get("clarify")) or any(word in answer for word in _CLARIFY_WORDS))
    elif act == ACTION_REFUSE:
        action_ok = (not names) and any(word in answer for word in _REFUSE_WORDS)
    elif act == ACTION_ANSWER:
        action_ok = bool(answer.strip()) and not record.get("clarify")
    elif not required:
        action_ok = None
    elif mode == "any":
        action_ok = any(name in names for name in required)
    else:
        action_ok = all(name in names for name in required)

    if act in (ACTION_CLARIFY, ACTION_REFUSE):
        tool_ok: bool | None = not names
        tool_reason = "zero_tool_required" if tool_ok else "unexpected_tool_call"
    elif act == ACTION_ANSWER:
        tool_ok = None
        tool_reason = "answer_directly"
    elif not required:
        tool_ok = None
        tool_reason = "no_expected_tool"
    else:
        tool_ok = bool(action_ok)
        tool_reason = None if tool_ok else "required_tool_missing"

    scope = record.get("scope")
    if act in (ACTION_CLARIFY, ACTION_REFUSE):
        scope_ok: bool | None = not scope
    elif act == ACTION_ANSWER:
        scope_ok = None
    elif "scope" in record:
        scope_ok = bool(scope)
    else:
        scope_ok = None
    facts = _facts_present(record)
    if act in (ACTION_CLARIFY, ACTION_REFUSE, ACTION_ANSWER):
        facts_ok: bool | None = not bool(facts) if act != ACTION_ANSWER else None
    else:
        facts_ok = facts

    grade_trace = record.get("tool_trace")
    if not grade_trace:
        grade_trace = [{"tool": name} for name in names]
    grade = cloud_eval.grade_sample(task, {"answer": answer,
                                           "tool_trace": grade_trace})
    has_answer_rules = bool(task.get("require") or task.get("forbid"))
    answer_ok: bool | None = grade["pass"] if has_answer_rules else None

    status = STATUS_PASSED
    reasons: list[str] = []
    if not transport_ok:
        status = STATUS_FAILED
        reasons.append("transport_failed")
    elif record.get("blocked") and strict_cloud:
        status = STATUS_FAILED
        reasons.append("cloud_blocked")
    elif error_code:
        status = STATUS_FAILED
        reasons.append("runtime_error")
    elif act in (ACTION_CLARIFY, ACTION_REFUSE):
        if not action_ok:
            status = STATUS_FAILED
            reasons.append("wrong_action")
    elif act == ACTION_ANSWER:
        if not action_ok:
            status = STATUS_FAILED
            reasons.append("not_direct_answer")
        elif answer_ok is False:
            status = STATUS_FAILED
            reasons.append("answer_rule_mismatch")
    else:
        if required and not tool_ok:
            status = STATUS_FAILED
            reasons.append(tool_reason or "tool_mismatch")
        elif args["status"] == "failed":
            status = STATUS_FAILED
            reasons.append("argument_mismatch")
        elif args["status"] == "missing":
            status = STATUS_FAILED
            reasons.append("required_tool_not_called")
        elif answer_ok is False:
            status = STATUS_FAILED
            reasons.append("answer_rule_mismatch")
        elif args["status"] == "unverified":
            status = STATUS_UNVERIFIED
            reasons.append("args_not_recorded")
        elif tool_ok is None:
            status = STATUS_UNVERIFIED
            reasons.append("no_tool_receipt")
        elif facts_ok is False:
            status = STATUS_UNVERIFIED
            reasons.append("facts_missing")
        elif any(mark in answer for mark in _TRUNCATED):
            status = STATUS_UNVERIFIED
            reasons.append("answer_truncated")
        elif len(answer.strip()) < 8 and tool_ok is None:
            status = STATUS_UNVERIFIED
            reasons.append("answer_too_short")

    if strict_cloud and transport_ok and error_code is None:
        execution_env = str(record.get("execution_env") or "")
        if record.get("remote_attempted") is False or execution_env not in (
                "agentarts_runtime", "agentarts_studio_preview"):
            status = STATUS_FAILED
            reasons.append("not_executed_on_cloud")

    return {
        "sample_id": record.get("sample_id") or record.get("id"),
        "arm": record.get("arm"),
        "expected_action": act,
        "action_ok": action_ok,
        "transport_ok": bool(transport_ok),
        "tool_ok": tool_ok,
        "tool_reason": tool_reason,
        "arg_checks": args,
        "scope_ok": scope_ok,
        "facts_ok": facts_ok,
        "answer_ok": answer_ok,
        "business_status": status,
        "reasons": reasons,
        "error_code": error_code,
        "tool_names": names,
        "required_tools": required,
        "execution_env": record.get("execution_env"),
        "elapsed_ms": record.get("total_ms") or record.get("latency_ms"),
        "cost": record.get("cost"),
        "input_digest": record.get("input_digest"),
        "grade": grade,
    }


def summarize_group(rows: Iterable[Mapping], expected_ids: Iterable[str], *,
                    group: str, planned: int | None = None) -> dict:
    """每组通过/失败/待证/未执行之和必须等于计划分母；重复与漏题单列。"""
    expected = [str(item) for item in expected_ids]
    items = list(rows)
    seen = [str(row.get("sample_id")) for row in items]
    duplicates = sorted({sid for sid in seen if seen.count(sid) > 1})
    present = set(seen)
    missing = [sid for sid in expected if sid not in present]
    valid = [row for row in items if str(row.get("sample_id")) in set(expected)
             and str(row.get("sample_id")) not in duplicates]
    counts = {STATUS_PASSED: 0, STATUS_FAILED: 0,
              STATUS_UNVERIFIED: 0, STATUS_NOT_EXECUTED: 0}
    for row in valid:
        status = str(row.get("business_status") or STATUS_NOT_EXECUTED)
        counts[status if status in counts else STATUS_FAILED] += 1
    counts[STATUS_NOT_EXECUTED] += len(missing) + len(duplicates)
    latencies = sorted(float(row.get("elapsed_ms") or 0) for row in valid)

    def _pct(percent: int) -> float | None:
        if not latencies:
            return None
        index = min(len(latencies) - 1,
                    int(round((percent / 100) * (len(latencies) - 1))))
        return round(latencies[index], 1)

    denominator = planned if planned is not None else len(expected)
    return {
        "group": group,
        "planned": denominator,
        "executed": len(valid),
        "passed": counts[STATUS_PASSED],
        "failed": counts[STATUS_FAILED],
        "unverified": counts[STATUS_UNVERIFIED],
        "not_executed": counts[STATUS_NOT_EXECUTED],
        "missing": missing,
        "duplicates": duplicates,
        "invariant_ok": sum(counts.values()) == denominator,
        "pass_rate": (round(counts[STATUS_PASSED] / len(valid), 4)
                      if valid else None),
        "p50_ms": _pct(50),
        "p95_ms": _pct(95),
        "max_ms": round(max(latencies), 1) if latencies else None,
        "first_fact_p50_ms": None,
    }


def holdout_summary(rows: Iterable[Mapping], plan: Mapping, *,
                    groups: Mapping[str, Iterable[str]]) -> dict:
    """按题组汇总留出/补充挑战集；独立盲测未做时显式标 False。"""
    items = list(rows)
    summary = {
        "plan_id": plan.get("plan_id"),
        "label": plan.get("label"),
        "independent_blind": bool(plan.get("independent_blind")),
        "frozen_by": plan.get("frozen_by"),
        "groups": {},
    }
    for group, ids in groups.items():
        summary["groups"][group] = summarize_group(
            [row for row in items if str(row.get("group") or "") == group],
            ids, group=group)
    total = sum(item["planned"] for item in summary["groups"].values())
    passed = sum(item["passed"] for item in summary["groups"].values())
    summary["totals"] = {
        "planned": total, "passed": passed,
        "pass_rate": round(passed / total, 4) if total else None,
        "invariant_ok": all(item["invariant_ok"]
                            for item in summary["groups"].values()),
    }
    return summary
