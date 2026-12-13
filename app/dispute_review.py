"""C06 争议复核：结构化触发、独立复核角色与结果合并。

约束：
- 只在证据冲突/版本分歧/建议与更正后状态矛盾时触发；同一事项最多复核一次；
- 复核角色只看本次冻结的事实与允许片段，不看首轮答案与聊天历史；
- 无法区分时返回 unresolved，不伪造事实或编号；冲突不得自动改为排除；
- 没有第二个已授权模型时，只能做“同引擎隔离上下文的第二角色”，不能声称模型间比较。
"""
from __future__ import annotations

import json
import os
import time
from typing import Mapping

TRIGGER_VERSION_CONFLICT = "version_conflict"
TRIGGER_CONTRADICTION = "advice_contradiction"
TRIGGER_EVIDENCE_CONFLICT = "evidence_conflict"

MAX_REVIEW_PER_ITEM = 1


def should_trigger(item: Mapping) -> dict:
    """结构化触发：不看自由文本情绪，只看字段矛盾。"""
    reasons: list[str] = []
    versions = [entry for entry in (item.get("evidence") or {}).get("versions") or []
                if entry.get("doc_id") or entry.get("doc")]
    doc_ids = {str(entry.get("doc_id") or entry.get("doc")) for entry in versions}
    if len(doc_ids) > 1:
        reasons.append(TRIGGER_VERSION_CONFLICT)
    impact_status = str((item.get("evidence") or {}).get("impact_status") or "")
    primary = str((item.get("primary") or {}).get("action") or "")
    if primary == "request_review" and impact_status == "reusable":
        reasons.append(TRIGGER_CONTRADICTION)
    if primary in ("reuse", "no_action") and impact_status in ("support_lost", "support_changed"):
        reasons.append(TRIGGER_CONTRADICTION)
    if (item.get("evidence") or {}).get("counter_ids") and \
            (item.get("evidence") or {}).get("support_ids"):
        reasons.append(TRIGGER_EVIDENCE_CONFLICT)
    simple = str(item.get("kind") or "") in ("count", "overview")
    return {"trigger": bool(reasons) and not simple, "reasons": sorted(set(reasons))}


def reviewer_local(item: Mapping) -> dict:
    """确定性复核角色：只用传入事实；信息不足返回 unresolved。"""
    evidence = item.get("evidence") or {}
    missing = list(evidence.get("missing") or [])
    versions = [entry for entry in evidence.get("versions") or []]
    impact_status = str(evidence.get("impact_status") or "")
    support_ids = [str(entry.get("doc_id") or entry.get("doc")) for entry in versions]
    if "valid_mask" in missing or (not support_ids and not impact_status):
        return {"status": "unresolved", "alternative": "资料不足，无法区分两种解释。",
                "support_ids": [], "counter_ids": [], "missing": missing or ["valid_mask"],
                "next_check": "补充有效区掩膜或更正记录后重跑"}
    if len({str(entry.get("doc_id") or entry.get("doc")) for entry in versions}) > 1:
        return {"status": "resolved",
                "alternative": "两个可用版本对同一事实说法不同，先按有效期确认适用版本，再复核。",
                "support_ids": support_ids, "counter_ids": [],
                "missing": [], "next_check": "对照两版 valid_from/valid_to 与本次业务时间"}
    if impact_status == "reusable":
        return {"status": "resolved", "alternative": "更正未触及原判读所用的有效格，建议可沿用。",
                "support_ids": support_ids, "counter_ids": [],
                "missing": [], "next_check": "抽查一个未受影响格确认读法"}
    if impact_status in ("support_lost", "support_changed"):
        return {"status": "resolved", "alternative": "原判读依据已变化，建议先复核再决定。",
                "support_ids": support_ids, "counter_ids": [],
                "missing": [], "next_check": "重跑原规则并比对更正前后依据"}
    return {"status": "unresolved", "alternative": "没有可区分的独立依据。",
            "support_ids": support_ids, "counter_ids": [], "missing": missing or ["evidence"],
            "next_check": "补充独立证据"}


def reviewer_cloud(item: Mapping, user: Mapping, *, allowed_snippets: list | None = None) -> dict:
    """云端复核角色：独立上下文，只发事实与允许片段；失败转 unresolved。"""
    from app import agent_runtime

    if not (agent_runtime.workflow_configured() or agent_runtime.remote_configured()):
        return {"status": "unresolved", "alternative": "云端复核未配置，转人工。",
                "support_ids": [], "counter_ids": [], "missing": ["reviewer_unavailable"],
                "next_check": "人工复核", "engine": "cloud_unavailable"}
    facts = {
        "facts": item.get("facts") or [],
        "evidence": {"impact_status": (item.get("evidence") or {}).get("impact_status"),
                     "versions": (item.get("evidence") or {}).get("versions") or []},
        "snippets": allowed_snippets or [],
    }
    message = ("复核角色只查看提供的原始事实和允许的片段。找出最强的另一种解释。\n"
               "返回 JSON：{\"alternative\",\"support_ids\",\"counter_ids\",\"missing\","
               "\"next_check\",\"status\"}；无法区分时 status=unresolved，不伪造编号。\n"
               + json.dumps(facts, ensure_ascii=False))
    started = time.monotonic()
    try:
        if agent_runtime.workflow_configured():
            result = agent_runtime.call_workflow(message, dict(user))
        else:
            result = agent_runtime.call_runtime(message, dict(user))
        text = (result.answer or "").strip()
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("no json")
        payload = json.loads(text[start:end + 1])
        payload.setdefault("status", "resolved" if payload.get("alternative") else "unresolved")
        payload.setdefault("support_ids", [])
        payload.setdefault("counter_ids", [])
        payload.setdefault("missing", [])
        payload["engine"] = "cloud_isolated"
        payload["request_id"] = result.request_id
        payload["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        return payload
    except Exception as exc:  # noqa: BLE001 - 复核故障转人工
        return {"status": "unresolved", "alternative": "复核调用失败，转人工。",
                "support_ids": [], "counter_ids": [], "missing": ["reviewer_error"],
                "next_check": "人工复核", "engine": "cloud_error",
                "error": str(exc)[:200],
                "elapsed_ms": int((time.monotonic() - started) * 1000)}


_IMPACT_ACTION = {"reusable": "reuse", "support_lost": "request_review",
                  "support_changed": "request_review"}


def merge(primary: Mapping, secondary: Mapping | None, *,
          reasons: list | None = None, impact_status: str | None = None) -> dict:
    """合并两角色结果。

    - 复核资料不足/失败：保留原建议并转人工，不伪造替代结论；
    - 原建议与后端确定性状态矛盾：采纳确定性状态对应的动作（记录 changed_advice）；
    - 两个可用版本说法不同：列出两种说法并转人工，不自动排除；
    - 结论一致：合并引用，不额外升级。
    """
    primary_action = str(primary.get("action") or "")
    if not secondary:
        return {"action": primary_action, "conflict": False, "requires_human": False,
                "explanations": [primary.get("reason")] if primary.get("reason") else [],
                "changed_advice": False, "review_trigger": []}
    if secondary.get("status") == "unresolved" or secondary.get("missing"):
        return {"action": primary_action, "conflict": True, "requires_human": True,
                "explanations": [primary.get("reason"), secondary.get("alternative")],
                "changed_advice": False,
                "review_trigger": list(secondary.get("missing") or [])}
    target = _IMPACT_ACTION.get(str(impact_status or ""))
    if target and target != primary_action and TRIGGER_CONTRADICTION in (reasons or []):
        return {"action": target, "conflict": False, "requires_human": False,
                "explanations": [primary.get("reason"), secondary.get("alternative")],
                "changed_advice": True,
                "citations": list(secondary.get("support_ids") or []),
                "review_trigger": list(reasons or [])}
    alt_action = "reuse" if "沿用" in str(secondary.get("alternative")) else \
        ("request_review" if "复核" in str(secondary.get("alternative")) else primary_action)
    if alt_action == primary_action:
        return {"action": primary_action, "conflict": False, "requires_human": False,
                "explanations": [primary.get("reason"), secondary.get("alternative")],
                "changed_advice": False,
                "citations": list(secondary.get("support_ids") or []),
                "review_trigger": []}
    return {"action": "human", "conflict": True, "requires_human": True,
            "explanations": [primary.get("reason"), secondary.get("alternative")],
            "changed_advice": True,
            "citations": list(secondary.get("support_ids") or []),
            "review_trigger": ["advice_disagreement"]}


def evaluate(scenarios: list[dict], *, user: Mapping | None = None,
             reviewer=reviewer_local) -> dict:
    """三组对照：单角色、固定双角色、仅冲突时复核。不伪造用量。"""
    arms = {"single": [], "dual_fixed": [], "triggered": []}
    for item in scenarios:
        primary = dict(item.get("primary") or {})
        expect = str((item.get("expect") or {}).get("action") or "")
        trigger = should_trigger(item)
        started = time.monotonic()
        evidence = item.get("evidence") or {}
        single = merge(primary, None)
        dual = merge(primary, reviewer(item), reasons=trigger["reasons"],
                     impact_status=evidence.get("impact_status"))
        triggered = (merge(primary, reviewer(item), reasons=trigger["reasons"],
                           impact_status=evidence.get("impact_status"))
                     if trigger["trigger"] else single)
        elapsed = int((time.monotonic() - started) * 1000)
        for name, merged, calls in (
                ("single", single, 1),
                ("dual_fixed", dual, 2),
                ("triggered", triggered, 2 if trigger["trigger"] else 1)):
            arms[name].append({
                "id": item.get("id"), "action": merged.get("action"),
                "expected": expect, "correct": merged.get("action") == expect,
                "conflict": merged.get("conflict"),
                "requires_human": merged.get("requires_human"),
                "changed_advice": merged.get("changed_advice"),
                "calls": calls, "elapsed_ms": elapsed,
            })
    metrics = {}
    for name, rows in arms.items():
        base = arms["single"]
        corrections = sum(1 for row, single in zip(rows, base)
                          if row["correct"] and not single["correct"])
        new_errors = sum(1 for row, single in zip(rows, base)
                         if single["correct"] and not row["correct"])
        metrics[name] = {
            "cases": len(rows),
            "correct": sum(1 for row in rows if row["correct"]),
            "corrections": corrections,
            "new_errors": new_errors,
            "misses": sum(1 for row in rows if not row["correct"]),
            "calls": sum(row["calls"] for row in rows),
            "changed_advice": sum(1 for row in rows if row["changed_advice"]),
            "escalated_to_human": sum(1 for row in rows if row["requires_human"]),
            "token_usage": None,
            "cost": None,
        }
    return {
        "schema": "role-compare-v1",
        "engine": "local_rules",
        "model_comparison": False,
        "note": "未接入第二个已授权模型；本对照只验证触发与合并机制，不构成模型间优劣结论。",
        "frozen": True,
        "metrics": metrics,
        "rows": arms,
    }
