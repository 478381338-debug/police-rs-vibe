"""B1/B2：资料更正影响追溯与知识规则时空版本前置过滤（只读、确定性）。

边界：
1. 只读血缘分析，不修改已确认历史草案、不自动撤销任何对象；
2. 所有演练数据来自 `data/eval_fixtures/`，显式标记 `synthetic_isolated`；
3. 无权查看的对象不进入返回清单与计数；
4. 同名不同版本必须精确匹配，避免误报。
"""
from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Any

DEFAULT_IMPACT_FIXTURE = (Path(__file__).resolve().parents[1]
                          / "data" / "eval_fixtures" / "impact_correction_isolated_v1.json")
DEFAULT_KB_FIXTURE = (Path(__file__).resolve().parents[1]
                      / "data" / "eval_fixtures" / "kb_spatiotemporal_v1.json")

IMPACT_BOUNDARY = (
    "基于隔离演练集的只读影响分析：只说明哪些对象需要重新核对、哪些可沿用，"
    "不自动撤销已确认草案，不创建待办、不改变案件状态。"
)
KB_BOUNDARY = (
    "基于隔离演练规则集的只读版本校验：不引用过期或邻区条文作为依据；"
    "无适用版本或同级冲突时移交人工，不猜测。"
)


def _bbox_intersects(a: list[float] | None, b: list[float] | None) -> bool:
    if not a or not b or len(a) < 4 or len(b) < 4:
        return False
    return (max(float(a[0]), float(b[0])) < min(float(a[2]), float(b[2]))
            and max(float(a[1]), float(b[1])) < min(float(a[3]), float(b[3])))


def _date_overlap(window: dict | None, start: str | None, end: str | None) -> bool:
    if not isinstance(window, dict) or not start or not end:
        return False
    try:
        w_start = date.fromisoformat(str(window.get("start"))[:10])
        w_end = date.fromisoformat(str(window.get("end"))[:10])
        c_start = date.fromisoformat(str(start)[:10])
        c_end = date.fromisoformat(str(end)[:10])
    except ValueError:
        return False
    return max(w_start, c_start) <= min(w_end, c_end)


def _roles_of(user: dict | None) -> set[str]:
    role = str((user or {}).get("role") or "").strip().lower()
    return {role} if role else set()


def evaluate_correction_impact(
    correction: dict,
    lineage_records: list[dict],
    user: dict,
    seen_correction_ids: set[str] | None = None,
) -> dict:
    """五步确定性影响分析：幂等 → 权限 → 版本精确匹配 → 几何/日期相交 → 历史不可变。"""
    correction = dict(correction or {})
    correction_id = str(correction.get("correction_id") or "")
    seen = seen_correction_ids if seen_correction_ids is not None else set()
    if correction_id and correction_id in seen:
        return {
            "correction_id": correction_id,
            "duplicate_suppressed": True,
            "counts": {"affected_must_review": 0, "referenced_unaffected": 0,
                       "unrelated": 0, "denied_visible": 0},
            "affected": [],
            "referenced_unaffected": [],
            "unrelated": [],
            "history_preserved": True,
            "auto_revoke_allowed": False,
            "boundary": IMPACT_BOUNDARY,
        }

    roles = _roles_of(user)
    visible: list[dict] = []
    denied = 0
    for record in lineage_records or []:
        visible_roles = {str(item).lower() for item in (record.get("visible_roles") or [])}
        if visible_roles and not (roles & visible_roles):
            denied += 1
            continue
        visible.append(record)

    material_id = str(correction.get("material_id") or "")
    material_version = str(correction.get("material_version") or "")
    correction_type = str(correction.get("correction_type") or "local_quality_mask")
    affected_bbox = correction.get("affected_bbox")
    affected_start = correction.get("affected_date_start")
    affected_end = correction.get("affected_date_end")

    affected: list[dict] = []
    referenced_unaffected: list[dict] = []
    unrelated: list[dict] = []
    for record in visible:
        same_material = (str(record.get("material_id") or "") == material_id)
        same_version = (str(record.get("material_version") or "") == material_version)
        item = {
            "record_id": record.get("record_id"),
            "event_id": record.get("event_id"),
            "fact_id": record.get("fact_id"),
            "draft_version": record.get("draft_version"),
            "draft_status": record.get("draft_status"),
            "material_id": record.get("material_id"),
            "material_version": record.get("material_version"),
            "previous_human_note": record.get("previous_human_note"),
        }
        if not (same_material and same_version):
            unrelated.append({**item, "reason": "未引用该资料版本"})
            continue
        if correction_type == "full_scene_revoke":
            affected.append({**item, "reason": "整景撤回：引用该版本即需重审"})
            continue
        if _bbox_intersects(record.get("used_bbox"), affected_bbox) and _date_overlap(
                record.get("used_date_window"), affected_start, affected_end):
            affected.append({**item, "reason": "更正区域与使用范围相交，需重审"})
        else:
            referenced_unaffected.append({**item, "reason": "引用该版本但未落在更正区域/时段"})

    return {
        "correction_id": correction_id,
        "duplicate_suppressed": False,
        "correction_type": correction_type,
        "material_id": material_id,
        "material_version": material_version,
        "counts": {
            "affected_must_review": len(affected),
            "referenced_unaffected": len(referenced_unaffected),
            "unrelated": len(unrelated),
            "denied_visible": denied,
        },
        "affected": affected,
        "referenced_unaffected": referenced_unaffected,
        "unrelated": unrelated,
        "history_preserved": True,
        "auto_revoke_allowed": False,
        "dataset_kind": "synthetic_isolated",
        "boundary": IMPACT_BOUNDARY,
    }


def _load_kb(kb_path: Path | None) -> dict:
    path = Path(kb_path or DEFAULT_KB_FIXTURE)
    return json.loads(path.read_text(encoding="utf-8"))


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_]{2,}", str(text or "")))


def query_versioned_knowledge(
    query: str,
    *,
    region: str,
    business_date: str,
    data_available_date: str | None = None,
    kb_path: Path | None = None,
) -> dict:
    """先做元数据硬过滤（区域 + 生效期 + 替代可用日），再对合法候选做相关性排序。"""
    document = _load_kb(kb_path)
    rules = list(document.get("rules") or [])
    try:
        business = date.fromisoformat(str(business_date)[:10])
    except ValueError:
        return {
            "status": "invalid_business_date",
            "query": query,
            "region": region,
            "business_date": business_date,
            "items": [],
            "excluded": [],
            "boundary": KB_BOUNDARY,
        }
    available = None
    if data_available_date:
        try:
            available = date.fromisoformat(str(data_available_date)[:10])
        except ValueError:
            available = None

    excluded: list[dict] = []
    candidates: list[dict] = []
    for rule in rules:
        rule_region = str(rule.get("region") or "")
        if rule_region != region:
            excluded.append({"id": rule.get("id"), "reason": "region_mismatch"})
            continue
        try:
            start = date.fromisoformat(str(rule.get("effective_from"))[:10])
            end = date.fromisoformat(str(rule.get("effective_to"))[:10])
        except ValueError:
            excluded.append({"id": rule.get("id"), "reason": "invalid_effective_range"})
            continue
        if not (start <= business <= end):
            excluded.append({"id": rule.get("id"), "reason": "outside_effective_range"})
            continue
        superseded_by = rule.get("superseded_by")
        if superseded_by:
            superseded_at = rule.get("superseded_at")
            reference = available or business
            if not superseded_at:
                excluded.append({"id": rule.get("id"), "reason": "superseded"})
                continue
            try:
                superseded_date = date.fromisoformat(str(superseded_at)[:10])
            except ValueError:
                excluded.append({"id": rule.get("id"), "reason": "invalid_superseded_date"})
                continue
            if superseded_date <= reference:
                excluded.append({"id": rule.get("id"),
                                 "reason": "superseded_before_data_available"})
                continue
        candidates.append(dict(rule))

    if not candidates:
        return {
            "status": "no_applicable_version",
            "query": query,
            "region": region,
            "business_date": business_date,
            "items": [],
            "excluded": excluded,
            "boundary": KB_BOUNDARY,
        }

    if len(candidates) > 1:
        return {
            "status": "conflict_escalate_human",
            "query": query,
            "region": region,
            "business_date": business_date,
            "items": [
                {"id": rule.get("id"), "version": rule.get("version"),
                 "title": rule.get("title"), "text": rule.get("text")}
                for rule in candidates
            ],
            "conflict_ids": [rule.get("id") for rule in candidates],
            "excluded": excluded,
            "boundary": KB_BOUNDARY,
        }

    wanted = _tokens(query)
    ranked = sorted(
        candidates,
        key=lambda rule: -len(wanted & _tokens(" ".join([
            str(rule.get("title") or ""), str(rule.get("text") or ""),
            " ".join(rule.get("keywords") or []),
        ]))),
    )
    return {
        "status": "ok",
        "query": query,
        "region": region,
        "business_date": business_date,
        "data_available_date": data_available_date,
        "items": [
            {"id": rule.get("id"), "version": rule.get("version"),
             "title": rule.get("title"), "text": rule.get("text"),
             "effective_from": rule.get("effective_from"),
             "effective_to": rule.get("effective_to"),
             "superseded_by": rule.get("superseded_by")}
            for rule in ranked
        ],
        "excluded": excluded,
        "boundary": KB_BOUNDARY,
    }
