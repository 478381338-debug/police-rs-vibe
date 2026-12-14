"""T09-A：只读“改变条件”对照（假设对照，不可签收）。

输入固定为一次更正的事实快照；只重算引用这些证据的事实，其余条件保持不变。
输出只用于展示“补什么材料会/不会改变建议”，不是新的业务结论。
"""
from __future__ import annotations

from typing import Iterable, Mapping

from app import material_impact

DEFAULT_SCENARIOS = (
    {"id": "one_cell", "label": "只补一格", "cells": None,
     "time_ok": True, "quality_ok": True, "permit_available": False},
    {"id": "two_cells_bad_time", "label": "补齐两格但时间不符", "cells": None,
     "time_ok": False, "quality_ok": True, "permit_available": False},
    {"id": "qualified", "label": "同地同窗合格材料", "cells": None,
     "time_ok": True, "quality_ok": True, "permit_available": False},
)


def _rank(status: str) -> int:
    return {material_impact.SUPPORT_LOST: 5,
            material_impact.SUPPORT_CHANGED: 4,
            material_impact.SUPPORT_RECOMPUTE: 3,
            material_impact.SUPPORT_UNDETERMINED: 2,
            material_impact.SUPPORT_REUSABLE: 1,
            material_impact.SUPPORT_UNRELATED: 0}.get(status, 0)


def _scenario_cells(scenario: Mapping, lost_cells: list[str]) -> list[str]:
    explicit = scenario.get("cells")
    if explicit is not None:
        return [str(cell) for cell in explicit]
    if scenario.get("id") == "one_cell" and lost_cells:
        return [lost_cells[0]]
    return list(lost_cells)


def _hypothetical(status: str, *, cells_restored: int, damage_remaining: int,
                  time_ok: bool, quality_ok: bool,
                  permit_available: bool) -> tuple[str, list[str]]:
    """只按证据覆盖变化重算；许可与活动性质不由影像恢复。"""
    missing: list[str] = []
    if not time_ok:
        missing.append("valid_time_window")
    if not quality_ok:
        missing.append("quality_compliant")
    if not permit_available:
        missing.append("permit_status")
    if not (time_ok and quality_ok) or cells_restored <= 0:
        # 材料不合格或没有恢复任何格：原结论不因这条材料改变。
        return status, sorted(set(missing + ["observation_gap"]))
    if damage_remaining > 0:
        # 只补回部分格：仍属部分依据失效，不能直接沿用。
        return material_impact.SUPPORT_CHANGED, sorted(
            set(missing + ["observation_gap"]))
    if status in (material_impact.SUPPORT_LOST, material_impact.SUPPORT_CHANGED):
        return material_impact.SUPPORT_REUSABLE, sorted(set(missing))
    return status, sorted(set(missing))


def compare(*, store: "material_impact.ImpactStore", change_id: str,
            region: str | None, business_run_id: str | None,
            event_ids: Iterable[str], scenarios: Iterable[Mapping] | None = None,
            as_of: str | None = None) -> dict:
    baseline = material_impact.explain_revision(
        store=store, change_id=change_id, region=region,
        business_run_id=business_run_id, event_ids=event_ids, as_of=as_of)
    if baseline.get("status") == material_impact.SUPPORT_BLOCKED or \
            not (baseline.get("coverage") or {}).get("coverage_complete"):
        return {
            "schema": "review-counterfactual.v1",
            "change_id": change_id,
            "synthetic_contrast": True,
            "allowed": False,
            "reason": "baseline_incomplete",
            "baseline": baseline,
            "scenarios": [],
            "note": "基线依据不完整，不能做假设对照；不得据此签收。",
        }

    lost_cells = [cell for decision in baseline.get("decisions") or []
                  for fact in decision.get("fact_decisions") or []
                  for cell in (fact.get("used_cells") or [])
                  if cell in set(baseline.get("removed_cells") or [])]
    lost_cells = sorted(set(lost_cells))
    results = []
    for scenario in (scenarios or DEFAULT_SCENARIOS):
        cells = _scenario_cells(scenario, lost_cells)
        restored = set(cells) & set(baseline.get("removed_cells") or [])
        per_event = []
        for decision in baseline.get("decisions") or []:
            event_id = decision.get("event_id")
            facts = decision.get("fact_decisions") or []
            event_restored = 0
            original_damage = 0
            for fact in facts:
                used = set(fact.get("used_cells") or [])
                damage = used & set(baseline.get("removed_cells") or [])
                original_damage += len(damage)
                event_restored += len(damage & restored)
            status, missing = _hypothetical(
                decision.get("assessment"),
                cells_restored=event_restored,
                damage_remaining=max(0, original_damage - event_restored),
                time_ok=bool(scenario.get("time_ok", True)),
                quality_ok=bool(scenario.get("quality_ok", True)),
                permit_available=bool(scenario.get("permit_available", False)),
            )
            per_event.append({
                "event_id": event_id,
                "original_assessment": decision.get("assessment"),
                "hypothetical_assessment": status,
                "changed": status != decision.get("assessment"),
                "original_damage": original_damage,
                "restored_cells": event_restored,
                "remaining_missing": missing,
            })
        results.append({
            "id": scenario.get("id"),
            "label": scenario.get("label"),
            "cells": cells,
            "time_ok": bool(scenario.get("time_ok", True)),
            "quality_ok": bool(scenario.get("quality_ok", True)),
            "permit_available": bool(scenario.get("permit_available", False)),
            "events": per_event,
            "changed_events": [item["event_id"] for item in per_event if item["changed"]],
        })
    return {
        "schema": "review-counterfactual.v1",
        "change_id": change_id,
        "synthetic_contrast": True,
        "allowed": True,
        "baseline": {
            "status": baseline.get("status"),
            "coverage_complete": (baseline.get("coverage") or {}).get("coverage_complete"),
            "removed_cells": baseline.get("removed_cells") or [],
            "decisions": [{key: decision.get(key) for key in
                           ("event_id", "assessment", "used_count",
                            "affected_count", "remaining_count")}
                          for decision in baseline.get("decisions") or []],
        },
        "scenarios": results,
        "note": ("假设对照：只说明补哪类材料会改变哪些对象，不生成新建议、"
                 "不签收、不进入统计。许可与活动性质不由影像恢复。"),
    }
