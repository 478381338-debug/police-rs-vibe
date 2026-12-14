"""T02/T03 复核执行器：把一次已提交的执行跑成可核验的 review-run.v1。

边界：
- 事实只来自 T01 的 `explain_revision` 或受限 MCP 工具回执；
- 云端只负责组织建议，模型输出必须引用本次回执内的 fact/rule，动作必须在允许集合；
- 本地路径（未配置工作流）明确标 `local_delegated`，不冒充云端实调。
"""
from __future__ import annotations

import hashlib
import os
import time
import uuid

from app import review_execution


def _receipt_id(execution_id: str, tool: str, change_id: str | None,
                scope_digest: str | None) -> str:
    raw = "|".join([execution_id, tool, str(change_id or ""), str(scope_digest or "")])
    return "rcpt_" + hashlib.sha256(raw.encode()).hexdigest()[:20]


def _card(decision: dict) -> dict:
    return {
        "event_id": decision.get("event_id"),
        "assessment": decision.get("assessment"),
        "fact_ids": list(decision.get("fact_ids") or []),
        "used_count": decision.get("used_count"),
        "affected_count": decision.get("affected_count"),
        "remaining_count": decision.get("remaining_count"),
        "allowed_actions": list(decision.get("allowed_actions") or []),
        "reason_code": decision.get("reason_code"),
        "missing": list(decision.get("missing") or []),
        "card_id": decision.get("card_id"),
        "gap_id": decision.get("gap_id"),
        "plan_id": decision.get("plan_id"),
        "prior_pending": bool(decision.get("prior_pending")),
        # 逐事实明细供业务端独立对算；不含内部路径或原始坐标。
        "fact_decisions": [
            {key: fact.get(key) for key in
             ("fact_ids", "assessment", "used_count", "affected_count",
              "remaining_count", "missing", "reason_code")}
            for fact in (decision.get("fact_decisions") or [])
        ],
    }


def _explain_local(record: dict) -> dict:
    from app import agent_tools, material_impact

    status = agent_tools.material_store_status()
    if not status["connected"]:
        raise review_execution.ExecutionError(
            "material_not_connected", status["reason"] or "真实更正资料未接入",
            status_code=409)
    try:
        store = agent_tools._material_store()
    except agent_tools.ToolError as exc:
        raise review_execution.ExecutionError(
            exc.code, exc.message, status_code=409) from exc
    revision = store.state["revisions"].get(record["change_id"])
    if not revision:
        raise review_execution.ExecutionError(
            "change_not_found", "没有该更正记录或无权读取", status_code=404)
    if revision.get("region") != record.get("region"):
        raise review_execution.ExecutionError(
            "region_mismatch", "该更正不属于当前范围", status_code=409)
    whitelist = status.get("source_whitelist") or []
    if status["mode"] == "real" and whitelist and \
            revision.get("source") not in whitelist:
        raise review_execution.ExecutionError(
            "source_not_allowed", "该更正来源不在允许清单内", status_code=409)
    return material_impact.explain_revision(
        store=store, change_id=record["change_id"], region=record.get("region"),
        business_run_id=record.get("business_run_id"),
        event_ids=list(record.get("event_ids") or []),
        as_of=record.get("as_of") or revision.get("available_at"))


def _cloud_inputs(record: dict, context_ref: str, request_ref: str) -> dict:
    return {
        # scope_ref 是方案约定的短期任务引用键；context_ref 供受限 MCP 解析。
        "scope_ref": context_ref,
        "context_ref": context_ref,
        "request_ref": request_ref,
        "scope_state": "confirmed",
        "region_alias": record.get("region"),
        "business_run_id": record.get("business_run_id"),
        "release_id": record.get("release_id"),
        "change_ref": record.get("change_id"),
        "as_of": record.get("as_of"),
    }


def _expected_by_event(explanation: dict) -> dict:
    rows: dict[str, dict] = {}
    for decision in explanation.get("decisions") or []:
        facts = decision.get("fact_decisions") or [decision]
        assessment = decision.get("assessment")
        affected = 0
        fact_ids: list[str] = []
        for fact in facts:
            affected += int(fact.get("affected_count") or 0)
            fact_ids.extend(str(item) for item in (fact.get("fact_ids") or []) if item)
        rows[str(decision.get("event_id"))] = {
            "assessment": assessment,
            "affected_count": affected,
            "fact_ids": sorted(set(fact_ids)),
        }
    return rows


def _cloud_from_event(decisions: list) -> dict:
    rows: dict[str, dict] = {}
    for decision in decisions:
        facts = decision.get("fact_decisions") or [decision]
        affected = 0
        fact_ids: list[str] = []
        for fact in facts:
            affected += int(fact.get("affected_count") or 0)
            fact_ids.extend(str(item) for item in (fact.get("fact_ids") or []) if item)
        rows[str(decision.get("event_id"))] = {
            "assessment": decision.get("assessment"),
            "affected_count": affected,
            "fact_ids": sorted(set(fact_ids)),
        }
    return rows


def _fact_index(decisions: list) -> tuple[dict, list[str]]:
    """按 (event_id, fact_id) 展开逐事实；重复事实单独记录，不静默覆盖。"""
    index: dict[tuple[str, str], dict] = {}
    duplicates: list[str] = []
    for decision in decisions or []:
        event_id = str(decision.get("event_id") or "")
        facts = decision.get("fact_decisions") or []
        if not facts:
            continue
        for fact in facts:
            fact_ids = [str(item) for item in (fact.get("fact_ids") or []) if item]
            if not fact_ids and fact.get("fact_id"):
                fact_ids = [str(fact.get("fact_id"))]
            for fact_id in fact_ids:
                key = (event_id, fact_id)
                if key in index:
                    duplicates.append(f"{event_id}/{fact_id}")
                    continue
                index[key] = {
                    "assessment": fact.get("assessment"),
                    "affected_count": int(fact.get("affected_count") or 0),
                    "remaining_count": int(fact.get("remaining_count") or 0),
                    "used_count": int(fact.get("used_count") or 0),
                    "referenced_version": fact.get("referenced_version"),
                    "used_cells": list(fact.get("used_cells") or []),
                }
    return index, duplicates


def _verify_tool_receipts(tool_trace: list, explanation: dict) -> dict:
    """云端必须实际调用只读事实工具；失败或与业务端计算不一致都不算成功。"""
    # 专用工作流只认 review_revision_facts；旧 get_revision_impact 另走兼容入口，
    # 不能算作本次受限 MCP 链路的成功。
    receipts = [item for item in (tool_trace or [])
                if item.get("tool") == "review_revision_facts"]
    if not receipts:
        return {"tool_executed": False, "ok": False,
                "violations": ["tool_not_executed"],
                "reason": "云端没有实际调用更正影响工具，不能给出受影响清单。"}
    ok_receipts = [item for item in receipts if item.get("ok")]
    if not ok_receipts:
        return {"tool_executed": True, "ok": False,
                "violations": ["tool_failed"],
                "reason": "更正影响工具执行失败，不能把失败读作 0 条受影响。",
                "error": receipts[-1].get("error")}
    data = ok_receipts[-1].get("data") or {}
    if not str(data.get("receipt_id") or "").strip():
        return {"tool_executed": True, "ok": False,
                "violations": ["receipt_id_missing"],
                "reason": "工具回执缺少 receipt_id，无法与原引用对照。"}
    expected_events = _expected_by_event(explanation)
    actual_events = _cloud_from_event(data.get("decisions") or [])
    violations: list[str] = []
    for event_id, row in expected_events.items():
        got = actual_events.get(event_id)
        if got is None:
            violations.append(f"facts:missing:{event_id}")
            continue
        if got["assessment"] != row["assessment"]:
            violations.append(f"facts:assessment:{event_id}")
        if got["affected_count"] != row["affected_count"]:
            violations.append(f"facts:affected:{event_id}")
    for event_id in set(actual_events) - set(expected_events):
        violations.append(f"facts:extra:{event_id}")

    expected_facts, _ = _fact_index(explanation.get("decisions") or [])
    actual_facts, duplicates = _fact_index(data.get("decisions") or [])
    for key in expected_facts:
        if key not in actual_facts:
            violations.append("facts:missing_fact:" + "/".join(key))
    for key in set(actual_facts) - set(expected_facts):
        violations.append("facts:extra_fact:" + "/".join(key))
    for key in set(expected_facts) & set(actual_facts):
        want, got = expected_facts[key], actual_facts[key]
        if str(want["assessment"]) != str(got["assessment"]):
            violations.append("facts:fact_assessment:" + "/".join(key))
        if want["affected_count"] != got["affected_count"]:
            violations.append("facts:fact_affected:" + "/".join(key))
        if want["remaining_count"] != got["remaining_count"]:
            violations.append("facts:fact_remaining:" + "/".join(key))
        if want["used_count"] != got["used_count"]:
            violations.append("facts:fact_used:" + "/".join(key))
        if want["referenced_version"] and got["referenced_version"] and                 want["referenced_version"] != got["referenced_version"]:
            violations.append("facts:fact_version:" + "/".join(key))
        if want["used_cells"] != got["used_cells"]:
            violations.append("facts:fact_cells:" + "/".join(key))
    for key in duplicates:
        violations.append("facts:duplicate_fact:" + key)
    if data.get("change_id") and str(data.get("change_id")) != str(
            explanation.get("change_id") or ""):
        violations.append("facts:change_mismatch")
    if data.get("snapshot_digest") and explanation.get("snapshot_digest") and             str(data.get("snapshot_digest")) != str(explanation.get("snapshot_digest")):
        violations.append("facts:snapshot_mismatch")
    return {"tool_executed": True, "ok": not violations,
            "violations": violations, "receipt_id": data.get("receipt_id"),
            "coverage": data.get("coverage") or {},
            "fact_total": len(actual_facts)}


def _verify_cloud(model_output: dict, explanation: dict) -> tuple[bool, list[str]]:
    """核对模型引用是否都在本次回执/适用规则内；不满足则转待核。"""
    allowed_facts = {str(fact) for decision in explanation.get("decisions") or []
                     for fact in decision.get("fact_ids") or []}
    allowed_actions = {action for decision in explanation.get("decisions") or []
                       for action in decision.get("allowed_actions") or []}
    violations: list[str] = []
    for key in ("support_refs", "counter_refs"):
        for item in model_output.get(key) or []:
            ref = str(item)
            if ref and allowed_facts and ref not in allowed_facts:
                violations.append(f"{key}:{ref}")
    action = str(model_output.get("suggested_action") or "")
    if action and allowed_actions and action not in allowed_actions:
        violations.append(f"suggested_action:{action}")
    text = str(model_output.get("explanation") or "")
    risky = [decision for decision in explanation.get("decisions") or []
             if str(decision.get("assessment")) in
             ("support_lost", "support_changed", "undetermined", "blocked")]
    false_calm = ("无需复核", "无须复核", "未受影响", "没有影响", "0 条受影响",
                  "无受影响")
    if text and risky and any(term in text for term in false_calm):
        violations.append("statement:false_no_impact")
    return (not violations), violations


def execute(execution_id: str, *, allow_cloud: bool = True) -> dict:
    """同步执行（由后台线程调用）；返回最终记录，异常写入 failed 状态。"""
    store = review_execution.store()
    record = store.raw(execution_id)
    if record.get("state") not in (review_execution.STATUS_QUEUED,
                                   review_execution.STATUS_RUNNING):
        return record
    store.update(execution_id, state=review_execution.STATUS_RUNNING,
                 stage="facts", started_at=time.time())
    started = time.monotonic()
    started_ms = time.time() * 1000
    try:
        explanation = _explain_local(record)
        facts_ms = int((time.monotonic() - started) * 1000)
        receipt = _receipt_id(execution_id, "review_revision_facts",
                              record.get("change_id"), record.get("scope_digest"))
        request_ref = uuid.uuid4().hex
        attempts = [{
            "attempt_id": "attempt_" + uuid.uuid4().hex[:12],
            "tool": "review_revision_facts",
            "request_ref": request_ref,
            "receipt_id": receipt,
            "scope_digest": record.get("scope_digest"),
            "stage": "facts",
            "ok": True,
            "elapsed_ms": facts_ms,
            "started_ms": int(started_ms),
            "ended_ms": int(time.time() * 1000),
            "target": "local_delegated",
        }]
        cloud_meta = {"link_status": "pending", "trace_alias": None,
                      "model_ms": None, "cloud_session_id": None,
                      "cloud_run_id": None}
        verification = {"ok": True, "violations": [], "source": "local_delegated"}
        stages = {"start": {"ok": False, "note": "未发起云端"},
                  "tool": {"ok": True, "tool": "local_delegated"},
                  "model": {"ok": True, "note": "未调用模型"}}
        summary = _summarise(explanation)
        suggested_action = _suggested_action(explanation)
        execution_env = "local_delegated"

        from app import agent_runtime

        if allow_cloud and agent_runtime.workflow_configured() and \
                agent_runtime.runtime_mode() != agent_runtime.MODE_LOCAL:
            delegated = review_execution.store().issue_context(
                execution_id=execution_id,
                user={**(record.get("actor") or {}), "role": record.get("role")},
                service_identity=review_execution.SERVICE_USERNAME)
            context_ref = str(delegated.get("context_ref") or "").strip()
            request_ref = str(request_ref or "").strip()
            if not context_ref or not request_ref or len(context_ref) > 80 or len(request_ref) > 80:
                raise review_execution.ExecutionError(
                    "delegation_invalid", "任务引用或请求标记为空/超长，未发起云端调用",
                    status_code=409)
            if (os.getenv("POLICE_REVIEW_LEASE_FALLBACK") or "0").strip() == "1":
                review_execution.store().activate_lease(
                    execution_id=execution_id,
                    context_ref=delegated["context_ref"],
                    service_identity=review_execution.SERVICE_USERNAME)
            cloud_started_ms = time.time() * 1000
            result = agent_runtime.call_workflow(
                "本次更正影响哪些建议需要重看？",
                {"username": review_execution.SERVICE_USERNAME,
                 "role": "reviewer", "id": 0},
                inputs=_cloud_inputs(record, context_ref, request_ref),
                session_id=record.get("session_id"))
            execution_env = "agentarts_workflow"
            attempts.append({
                "attempt_id": "attempt_" + uuid.uuid4().hex[:12],
                "tool": "agentarts_workflow",
                "request_ref": request_ref,
                "request_id": result.request_id,
                "receipt_id": receipt,
                "scope_digest": record.get("scope_digest"),
                "ok": True,
                "elapsed_ms": result.latency_ms,
                "started_ms": int(cloud_started_ms),
                "ended_ms": int(time.time() * 1000),
                "target": result.contract,
                "cloud_session_id": result.session_id,
                "cloud_run_id": result.run_id,
            })
            verification["source"] = "cloud_workflow"
            tool_check = _verify_tool_receipts(result.tool_trace or [], explanation)
            model_output = (getattr(result, "extra", None) or {}).get("review") or {}
            model_ok, model_violations = ((_verify_cloud(model_output, explanation))
                                          if model_output else (True, []))
            violations = list(tool_check.get("violations") or []) + list(model_violations)
            verification = {
                "ok": bool(tool_check.get("ok")) and model_ok,
                "violations": violations,
                "source": "cloud_workflow",
                "tool_executed": bool(tool_check.get("tool_executed")),
                "receipt_id": tool_check.get("receipt_id"),
                "tool_coverage": tool_check.get("coverage") or {},
                "reason": tool_check.get("reason"),
                "note": (None if model_output else
                         "云端未返回结构化引用字段，只保留事实回执供复核。"),
            }
            stages = {
                "start": {"ok": True, "request_ref": request_ref,
                          "scope_ref_len": len(context_ref)},
                "tool": {"ok": bool(tool_check.get("ok")),
                         "tool": "review_revision_facts",
                         "receipt_id": tool_check.get("receipt_id"),
                         "violations": tool_check.get("violations") or []},
                "model": {"ok": bool(model_ok),
                          "structured": bool(model_output),
                          "violations": list(model_violations)},
            }
            cloud_meta = {"link_status": "pending", "trace_alias": None,
                          "model_ms": None,
                          "cloud_session_id": result.session_id,
                          "cloud_run_id": result.run_id,
                          "cloud_trace_id": getattr(result, "trace_id", None),
                          "cloud_task_id": getattr(result, "task_id", None)}
            summary = result.answer

        cards = [_card(decision) for decision in explanation.get("decisions") or []]
        if execution_env != "agentarts_workflow":
            run_status = "local_reference"
        elif verification.get("ok"):
            run_status = "verified"
        elif not verification.get("tool_executed"):
            run_status = "tool_not_executed"
        else:
            run_status = "cloud_mismatch"
        result_payload = {
            "schema": "review-run.v1",
            "status": run_status,
            "execution_id": execution_id,
            "flow_id": record.get("flow_id"),
            "data_kind": "synthetic_grid" if record.get("region") == "demo"
            else "authorized_business",
            "change_id": record.get("change_id"),
            "request_ref": request_ref,
            "execution_env": execution_env,
            "scope_digest": record.get("scope_digest"),
            "snapshot_digest": explanation.get("snapshot_digest"),
            "coverage": explanation.get("coverage") or {},
            "cards": cards,
            "card": cards[0] if cards else None,
            "summary": summary,
            "suggested_action": suggested_action,
            "receipt_ids": [receipt],
            "verification": verification,
            "stages": stages,
            "observation": cloud_meta,
            "human_receipt": None,
            "removed_cells": explanation.get("removed_cells") or [],
            "added_cells": explanation.get("added_cells") or [],
            "timings": {"facts_ms": facts_ms,
                        "total_ms": int((time.monotonic() - started) * 1000)},
        }
        store.clear_lease(execution_id)
        state = review_execution.STATUS_COMPLETED
        return store.update(execution_id, state=state, stage="done",
                            result=result_payload, receipts=[{
                                "receipt_id": receipt, "tool": "review_revision_facts",
                                "ok": True, "snapshot_digest": explanation.get("snapshot_digest"),
                                "elapsed_ms": facts_ms}],
                            attempts=attempts, completed_at=time.time())
    except review_execution.ExecutionError as exc:
        return store.update(execution_id, state=review_execution.STATUS_FAILED,
                            stage="failed", error={"code": exc.code,
                                                   "message": exc.message},
                            completed_at=time.time())
    except Exception as exc:  # noqa: BLE001 - 后端失败要留可读原因
        return store.update(execution_id, state=review_execution.STATUS_FAILED,
                            stage="failed",
                            error={"code": "execution_failed", "message": str(exc)[:300]},
                            completed_at=time.time())


def _summarise(explanation: dict) -> str:
    decisions = explanation.get("decisions") or []
    groups: dict[str, list[str]] = {}
    for item in decisions:
        groups.setdefault(str(item.get("assessment")), []).append(str(item.get("event_id")))
    labels = {"support_lost": "依据失效需重看", "support_changed": "部分依据失效需复核",
              "recompute_candidate": "仅重算候选", "reusable": "本次可沿用",
              "undetermined": "资料不足待补", "unrelated": "未引用该影像",
              "blocked": "本次依据待核"}
    if not decisions:
        return "本次更正没有可判定的对象。"
    return "；".join(f"{labels.get(status, status)}：{'、'.join(ids)}"
                    for status, ids in groups.items()) + "。"


def _suggested_action(explanation: dict) -> dict | None:
    for decision in explanation.get("decisions") or []:
        actions = decision.get("allowed_actions") or []
        if actions and decision.get("assessment") not in ("unrelated", "reusable"):
            return {"event_id": decision.get("event_id"), "action": actions[0],
                    "reason_code": decision.get("reason_code")}
    return None
