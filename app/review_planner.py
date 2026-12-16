"""班次补查计划：固定快照 → 疑点 → 共享动作 → 预算调度 → 回执重排。

本模块只做确定性计算，不认证、不写库；身份、版本与事务在
``app.yantai_api`` 和 ``app.warning_store`` 中处理。模型（AgentArts）只
补充疑点组织与解释，动作、报价、预算和验收条件都由这里的规则表与后台
校验决定，模型不生成报价，也不下许可结论。
"""
from __future__ import annotations

import hashlib
import json
import math
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable

POLICY_VERSION = "review-policy-2026-12-09.1"
WORKFLOW_VERSION = "review-workflow-2026-12-09.1"

RESOURCE_KEYS = ("image_scenes", "analyst_minutes", "field_hours")
RESOURCE_LABELS = {
    "image_scenes": "影像名额（景）",
    "analyst_minutes": "内业判读（分钟）",
    "field_hours": "外业（小时）",
}
SOURCE_CLASSES = (
    "live_return",
    "historical_observation",
    "public_register_excerpt",
    "controlled_fixture",
)
GAP_STATUSES = ("pending", "resolved", "unresolved", "needs_review")

GAP_TYPES: dict[str, dict[str, Any]] = {
    "observation_gap": {
        "label": "缺测或时间冲突",
        "factor": 1.2,
        "question": "当期是否存在可用的有效观测？缺测是云遮挡、时相不匹配还是覆盖不足？",
        "hypotheses": ["云遮挡", "时相不匹配", "覆盖不足"],
    },
    "permit_status": {
        "label": "许可边界或有效期不足",
        "factor": 1.15,
        "question": "该图斑是否落在有效采矿权/用地/环评边界内，证照是否在有效期内？",
        "hypotheses": ["无许可", "许可过期", "许可范围不含本图斑"],
    },
    "baseline_confusion": {
        "label": "旧坑本底与新增扰动",
        "factor": 1.0,
        "question": "该裸化是否是历史旧坑的既有迹地，本期是否出现边界外扩或新增台阶？",
        "hypotheses": ["历史旧坑本底", "本期新增扰动"],
    },
    "activity_nature": {
        "label": "采挖与工程清表混淆",
        "factor": 1.0,
        "question": "新增裸化是露天采挖、工程清表，还是合法施工/农业作业？",
        "hypotheses": ["露天采挖", "工程清表", "农业或施工扰动"],
    },
}

PRIORITY_WEIGHT = {"P1": 1.0, "P2": 0.8, "P3": 0.55, "Q": 0.3}

# 证据适配分：动作对疑点的区分能力，由专家规则预先给定，评测前冻结。
# 分档只用于排序，实际解决率由独立回执验收，不当作概率。
EVIDENCE_FIT: dict[str, dict[str, float]] = {
    "observation_gap": {"highres_tasking": 0.65, "wait_observation": 0.0},
    "permit_status": {"permit_ledger": 0.9, "field_verification": 0.4},
    "baseline_confusion": {
        "archive_observation": 0.85,
        "highres_tasking": 0.7,
        "field_verification": 0.85,
    },
    "activity_nature": {
        "highres_tasking": 0.85,
        "existing_observation": 0.55,
        "archive_observation": 0.6,
        "field_verification": 0.9,
    },
}

ACTION_TYPES: dict[str, dict[str, Any]] = {
    "existing_observation": {
        "label": "复用已有观测",
        "source_class": "historical_observation",
        "minutes_per_candidate": 8,
        "expected_finding": "已有景的拍摄日期、有效覆盖与可判读边界；覆盖不足或日期不可核验时不作为正式回执。",
        "acceptance_checks": ["captured_at", "valid_coverage", "quality_ok"],
    },
    "archive_observation": {
        "label": "回放历史影像",
        "source_class": "historical_observation",
        "minutes_per_candidate": 6,
        "expected_finding": "历史景能否看到旧坑边界及其拍摄日期；仅作历史观测，不当作当期活动证据。",
        "acceptance_checks": ["captured_at", "valid_coverage", "baseline_boundary"],
    },
    "highres_tasking": {
        "label": "高分定向成像",
        "source_class": "controlled_fixture",
        "minutes_per_candidate": 8,
        "expected_finding": "新增边界、台阶、堆场与入场道路等形态；报价为估计值，正式采购另走授权流程。",
        "acceptance_checks": ["captured_at", "valid_coverage", "gsd_le_1m", "registration_ok"],
    },
    "permit_ledger": {
        "label": "授权台账核对",
        "source_class": "public_register_excerpt",
        "minutes_per_candidate": 10,
        "expected_finding": "证号、适用区域、有效期与获准边界；无法配对的保持“许可待核”，不下行政结论。",
        "acceptance_checks": ["document_no", "valid_period", "boundary_version", "event_match"],
    },
    "wait_observation": {
        "label": "登记待观测",
        "source_class": "controlled_fixture",
        "minutes_per_candidate": 0,
        "expected_finding": "当前无有效资料，登记待观测；不消耗影像名额，不计作已完成。",
        "acceptance_checks": ["pending_observation"],
    },
    "field_verification": {
        "label": "现场核查",
        "source_class": "live_return",
        "minutes_per_candidate": 15,
        "expected_finding": "现场照片、笔录与定位；用于回答机械作业性质，不替代许可核对。",
        "acceptance_checks": ["actor_id", "captured_at", "location"],
    },
}

MAX_BUNDLE = 8
MAX_EVENTS = 60
MAX_ACTIONS = 600

# 成本权重严格为正；影像名额是硬上限，权重低于内业分钟，
# 以免“多查一条台账”挤掉一份可覆盖多图斑的同景影像。
COST_WEIGHT = {"image_scenes": 0.15, "analyst_minutes": 1.0, "field_hours": 1.0}


class PlanError(ValueError):
    """计划参数或状态不合法。"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def stable_digest(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _short(value: str, length: int = 10) -> str:
    return hashlib.sha1(str(value).encode("utf-8")).hexdigest()[:length]


def _today() -> date:
    return datetime.now(timezone.utc).date()


def parse_deadline(value: str | None, *, default_days: int = 7) -> str:
    if not value:
        return (_today() + timedelta(days=default_days)).isoformat()
    text = str(value).strip()
    try:
        parsed = date.fromisoformat(text[:10])
    except ValueError as exc:
        raise PlanError("期限必须是 YYYY-MM-DD") from exc
    if parsed < _today():
        raise PlanError("期限不能早于今天")
    return parsed.isoformat()


def normalize_budget(raw: dict | None) -> dict[str, float]:
    """预算只接受有限非负数值；影像名额/内业分钟必须是整数。

    S1：显式 0 保留为 0，不回落到默认名额；拒绝 NaN、无穷、负值和整数项小数。
    """
    raw = raw or {}

    def _number(key: str, default: float, *, integer: bool,
                high: float) -> float:
        value = raw.get(key, default)
        if isinstance(value, bool):
            raise PlanError(f"{key} 必须是数值，不接受布尔值")
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise PlanError("预算必须是数值") from exc
        if not math.isfinite(number) or number < 0:
            raise PlanError(f"{key} 必须是有限非负数")
        if integer and abs(number - round(number)) > 1e-9:
            raise PlanError(f"{key} 必须是整数")
        if number > high:
            raise PlanError(f"{key} 超出允许范围 0–{high:g}")
        return int(round(number)) if integer else round(number, 2)

    return {
        "image_scenes": _number("image_scenes", 1, integer=True, high=50),
        "analyst_minutes": _number("analyst_minutes", 30, integer=True, high=480),
        "field_hours": _number("field_hours", 0, integer=False, high=24),
    }


def _float(value: Any, default: float | None = None) -> float | None:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _trim_event(event: dict) -> dict:
    """快照只保留复算所需字段，避免把聊天或个人信息写进计划。

    B4：重复裁剪（先 plan_snapshot、再 build_plan）不能丢字段。旧实现对
    已裁剪事件再算 `len(permits)` 会把 permit_count 抹成 0，凭空生成许可
    疑点；这里优先沿用已有 permit_count，来源、质量与缺项原样保留。
    """
    quality = event.get("quality") or {}
    images = event.get("images") or {}
    corroboration = event.get("corroboration") or {}
    permit_count = event.get("permit_count")
    if permit_count is None:
        permit_count = len(event.get("permits") or [])
    try:
        permit_count = int(permit_count)
    except (TypeError, ValueError):
        permit_count = 0
    return {
        "id": event.get("id"),
        "run_id": event.get("run_id"),
        "aoi": event.get("aoi"),
        "domain": event.get("domain"),
        "domain_label": event.get("domain_label"),
        "source": event.get("source"),
        "source_type": event.get("source_type"),
        "priority": event.get("priority"),
        "observed_at": event.get("observed_at"),
        "window": event.get("window"),
        "window_start": event.get("window_start"),
        "window_end": event.get("window_end"),
        "baseline_at": event.get("baseline_at"),
        "baseline_end": event.get("baseline_end"),
        "observation_status": event.get("observation_status"),
        "activity_status": event.get("activity_status"),
        "compliance_status": event.get("compliance_status"),
        "change_state": event.get("change_state"),
        "decision_gate": event.get("decision_gate"),
        "area_ha": event.get("area_ha"),
        "center_lonlat": event.get("center_lonlat"),
        "bbox": event.get("bbox"),
        "evidence_tier": event.get("evidence_tier"),
        "evidence_score": event.get("evidence_score"),
        "permit_count": permit_count,
        "quality": {
            key: quality.get(key) for key in
            ("resolution_m", "valid_ratio", "valid_dates_count", "baseline_insufficient",
             "registration_error_m", "cloud_pct_now")
            if key in quality
        },
        "images": {
            "status": images.get("status"),
            "scene_ids": list(images.get("scene_ids") or [])[:4],
            "scene_date": images.get("scene_date"),
            "gap_reason": images.get("gap_reason"),
        },
        "missing": list((corroboration.get("missing") or event.get("missing") or [])),
        "next_checks": list((corroboration.get("next_checks") or event.get("next_checks") or [])),
    }


def freeze_snapshot(
    events: Iterable[dict],
    *,
    run_id: str | None,
    release_id: str | None,
    slot_snapshot: dict | None = None,
) -> dict:
    """冻结本班次输入；相同事件集合与槽位版本得到相同 digest。"""
    trimmed = [_trim_event(event) for event in events]
    trimmed = [item for item in trimmed if item.get("id")]
    trimmed.sort(key=lambda item: str(item["id"]))
    if not trimmed:
        raise PlanError("批次内没有可计划的事件")
    if len(trimmed) > MAX_EVENTS:
        raise PlanError(f"单次计划最多 {MAX_EVENTS} 条候选")
    slots = slot_snapshot or {}
    core = {
        "run_id": run_id,
        "release_id": release_id,
        "policy_version": POLICY_VERSION,
        "workflow_version": WORKFLOW_VERSION,
        "layer_snapshot": slots,
        "events": trimmed,
    }
    return {
        **core,
        "snapshot_digest": stable_digest(core),
        "event_count": len(trimmed),
        "as_of": max((str(item.get("observed_at") or "") for item in trimmed), default=None),
        "created_at": now_iso(),
    }


# ------------------------------------------------------------------ gaps
def _aoi_key(event: dict) -> str:
    """AOI 分组键：优先事件自带 aoi，其次从事件号解析，最后按中心点聚类。"""
    raw = str(event.get("aoi") or "").strip().lower()
    if raw:
        return raw
    event_id = str(event.get("id") or "")
    parts = event_id.split("-")
    if event_id.startswith("GEE-") and len(parts) >= 3:
        return parts[2].lower()
    if event_id.startswith("NRT-") and len(parts) >= 3:
        return parts[2].lower()
    if event_id.startswith("RIV-") and len(parts) >= 2:
        return parts[1].lower()
    center = event.get("center_lonlat")
    if isinstance(center, (list, tuple)) and len(center) == 2:
        return f"{round(float(center[0]), 1)}_{round(float(center[1]), 1)}"
    return "yantai"


def _bbox_union(events: Iterable[dict]) -> list[float] | None:
    boxes = []
    for event in events:
        bbox = event.get("bbox")
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            try:
                boxes.append([float(v) for v in bbox])
            except (TypeError, ValueError):
                continue
    if not boxes:
        return None
    return [
        round(min(b[0] for b in boxes), 6),
        round(min(b[1] for b in boxes), 6),
        round(max(b[2] for b in boxes), 6),
        round(max(b[3] for b in boxes), 6),
    ]


def _as_bbox(value: Any) -> list[float] | None:
    if isinstance(value, (list, tuple)) and len(value) == 4:
        try:
            return [float(v) for v in value]
        except (TypeError, ValueError):
            return None
    return None


_PERMIT_CODES = {"F14", "F15"}
_PERMIT_WORDS = ("许可", "采矿权", "采矿许可", "用地", "环评", "证照", "permit")


def _permit_missing(missing: Iterable[Any]) -> bool:
    """许可缺口的编码/中文名统一识别（F14/F15 与名称写法等价）。"""
    for item in missing:
        text = str(item or "")
        if text.strip().upper() in _PERMIT_CODES:
            return True
        if any(word in text.lower() for word in _PERMIT_WORDS):
            return True
    return False


_MINING_SOURCE_HINTS = ("quarry", "mining", "open_watch", "采石", "矿山", "矿带")


def effective_domain(event: dict) -> str:
    """B4：保留原 domain，仅把确属矿带的 land 事件映射到 mining。

    矿带发布包历史上把 domain 写成 land，导致 activity_nature 疑点整类丢失；
    但普通 land 事件（工程施工、设施）不能强行判为矿业。判据只看来源/场景
    标识，不看标题文字。
    """
    domain = str(event.get("domain") or "")
    if domain in {"mining", "river"}:
        return domain
    if domain == "land":
        tokens = " ".join(str(event.get(key) or "") for key in
                          ("source", "source_type", "scene_type", "id", "aoi")).lower()
        if any(hint in tokens for hint in _MINING_SOURCE_HINTS):
            return "mining"
    return domain or "mining"


def derive_gaps(event: dict, *, start_index: int = 1) -> list[dict]:
    """按事件字段拆出独立疑点；每个疑点有自己的问题、假设和资料引用。"""
    event_id = str(event.get("id"))
    priority = str(event.get("priority") or "Q")
    weight_base = PRIORITY_WEIGHT.get(priority, 0.3)
    quality = event.get("quality") or {}
    images = event.get("images") or {}
    corroboration = event.get("corroboration") or {}
    missing = set(corroboration.get("missing") or event.get("missing") or [])
    valid_ratio = _float(quality.get("valid_ratio"))
    gaps: list[dict] = []
    # R3：真实批次、可引用的影像/台账/基线清单随疑点冻结；模型只能引用
    # 清单内条目，缺失占位（images:missing）不作为已存在材料。
    real_run_id = str(event.get("run_id") or "")
    scene_ids = sorted({str(s) for s in (images.get("scene_ids")
                                         or event.get("scene_ids") or []) if s})
    ref_scope = {
        "event_id": event_id,
        "run_id": real_run_id,
        "images": scene_ids,
        "ledger": sorted(_LEDGER_KEYS),
        "baseline": sorted({str(event.get("baseline_at"))[:10]}
                           if event.get("baseline_at") else set()),
        "field": [str(f) for f in (event.get("field_records") or []) if f],
    }

    def add(gap_type: str, question: str, hypotheses: list[str],
            refs: list[str]) -> dict:
        spec = GAP_TYPES[gap_type]
        gaps.append({
            "gap_id": f"GAP-{event_id}-{start_index + len(gaps):02d}",
            "event_id": event_id,
            "priority": priority,
            "question_type": gap_type,
            "label": spec["label"],
            "test_question": question,
            "hypotheses": hypotheses,
            "material_refs": refs,
            "ref_scope": dict(ref_scope),
            "status": "pending",
            "resolved_by": None,
            "weight": round(min(1.2, weight_base * float(spec["factor"])), 4),
        })
        return gaps[-1]

    observation_gap = (
        str(event.get("observation_status") or "") in {"gap", "gap_no_corridor"}
        or str(images.get("status") or "") == "gap"
        or (valid_ratio is not None and valid_ratio < 0.9)
        or not event.get("bbox")
    )
    refs = [f"event:{event_id}"]
    if real_run_id:
        refs.append(f"run:{real_run_id}")
    if observation_gap:
        gap_refs = list(refs)
        reason = str(images.get("gap_reason") or "missing")
        if reason in scene_ids:
            gap_refs.append(f"images:{reason}")
        gap = add(
            "observation_gap",
            GAP_TYPES["observation_gap"]["question"],
            GAP_TYPES["observation_gap"]["hypotheses"],
            gap_refs,
        )
        if reason not in scene_ids:
            gap["missing_refs"] = ["images:missing"]

    compliance = str(event.get("compliance_status") or "")
    permit_missing = _permit_missing(missing) or int(event.get("permit_count") or 0) == 0
    if "暂不评估" in compliance or "待核" in compliance or permit_missing:
        add(
            "permit_status",
            GAP_TYPES["permit_status"]["question"],
            GAP_TYPES["permit_status"]["hypotheses"],
            refs + ["ledger:mining_rights", "ledger:land_use", "ledger:eia"],
        )

    baseline_insufficient = quality.get("baseline_insufficient")
    if str(event.get("change_state") or "") == "归属未知" or baseline_insufficient is True:
        add(
            "baseline_confusion",
            GAP_TYPES["baseline_confusion"]["question"],
            GAP_TYPES["baseline_confusion"]["hypotheses"],
            refs + [f"baseline:{event.get('baseline_at')}"],
        )

    domain = effective_domain(event)
    activity = str(event.get("activity_status") or "")
    if domain in {"mining", "river"} or "待" in activity:
        add(
            "activity_nature",
            GAP_TYPES["activity_nature"]["question"],
            GAP_TYPES["activity_nature"]["hypotheses"],
            refs + ["imagery:current", "field:optional"],
        )
    return gaps


# ---------------------------------------------------------------- assets
def _scene_assets(events: list[dict]) -> list[dict]:
    groups: dict[str, list[dict]] = {}
    dates: dict[str, str] = {}
    for event in events:
        images = event.get("images") or {}
        for scene_id in images.get("scene_ids") or []:
            groups.setdefault(str(scene_id), []).append(event)
            if images.get("scene_date"):
                dates[str(scene_id)] = str(images["scene_date"])
    assets = []
    for scene_id, covered in sorted(groups.items()):
        bbox = _bbox_union(covered)
        gsd = next((float((e.get("quality") or {}).get("resolution_m"))
                    for e in covered if (e.get("quality") or {}).get("resolution_m")), 10.0)
        assets.append({
            "asset_id": f"scene:{scene_id}",
            "kind": "existing_scene",
            "label": f"已有景 {scene_id[-18:]}",
            "provider": "Sentinel-2 / 现有观测",
            "source_class": "historical_observation",
            "gsd_m": gsd,
            "capture_date": dates.get(scene_id) or covered[0].get("observed_at"),
            "available_from": None,
            "footprint": {"bbox": bbox, "crs": "EPSG:4326"},
            "rights_scope": "yantai_demo",
            "image_cost": 0,
            "quote_status": "confirmed",
            "covers": sorted(str(e["id"]) for e in covered),
        })
    return assets


def _aoi_groups(events: list[dict]) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for event in events:
        groups.setdefault(_aoi_key(event), []).append(event)
    return groups


def build_assets(events: list[dict], slot_snapshot: dict | None) -> dict[str, dict]:
    """建立场景目录：已有景、槽位回放、高分任务、台账与现场。"""
    slots = slot_snapshot or {}
    l1 = slots.get("L1_optical_change") or {}
    l1_version = l1.get("version")
    l1_date = l1.get("data_date")
    assets: dict[str, dict] = {}

    for asset in _scene_assets(events):
        assets[asset["asset_id"]] = asset

    for aoi, covered in sorted(_aoi_groups(events).items()):
        bbox = _bbox_union(covered)
        if l1_version:
            assets[f"slot:L1_optical_change:{l1_version}:{aoi}"] = {
                "asset_id": f"slot:L1_optical_change:{l1_version}:{aoi}",
                "kind": "slot_replay",
                "label": f"{aoi} · L1 前期影像回放",
                "provider": "GEE/CDSE 槽位版本",
                "source_class": "historical_observation",
                "gsd_m": 10.0,
                "capture_date": l1_date,
                "available_from": None,
                "footprint": {"bbox": bbox, "crs": "EPSG:4326",
                              "mask_version": l1_version},
                "rights_scope": "yantai_demo",
                "image_cost": 0,
                "quote_status": "confirmed",
                "covers": sorted(str(e["id"]) for e in covered),
            }
        available = (_today() + timedelta(days=2)).isoformat()
        assets[f"tasking:gf2:{aoi}"] = {
            "asset_id": f"tasking:gf2:{aoi}",
            "kind": "highres_tasking",
            "label": f"{aoi} · 高分定向成像（估报价）",
            "provider": "高分专项（GF-2 级）",
            "source_class": "controlled_fixture",
            "gsd_m": 0.8,
            "capture_date": None,
            "available_from": available,
            "footprint": {"bbox": bbox, "crs": "EPSG:4326",
                          "mask_version": "aoi_envelope_v1"},
            "rights_scope": "yantai_demo",
            "image_cost": 1,
            "quote_status": "estimated",
            "covers": sorted(str(e["id"]) for e in covered),
        }
        assets[f"field:{aoi}"] = {
            "asset_id": f"field:{aoi}",
            "kind": "field_verification",
            "label": f"{aoi} · 现场核查",
            "provider": "属地核查",
            "source_class": "live_return",
            "gsd_m": None,
            "capture_date": None,
            "available_from": (_today() + timedelta(days=1)).isoformat(),
            "footprint": {"bbox": bbox, "crs": "EPSG:4326"},
            "rights_scope": "yantai_demo",
            "image_cost": 0,
            "quote_status": "confirmed",
            "covers": sorted(str(e["id"]) for e in covered),
        }

    assets["wait:batch"] = {
        "asset_id": "wait:batch",
        "kind": "wait_observation",
        "label": "本批待观测登记",
        "provider": "系统登记",
        "source_class": "controlled_fixture",
        "gsd_m": None,
        "capture_date": None,
        "available_from": None,
        "footprint": {"bbox": None, "crs": "EPSG:4326"},
        "rights_scope": "yantai_demo",
        "image_cost": 0,
        "quote_status": "confirmed",
        "covers": [str(e["id"]) for e in events],
    }

    assets["ledger:yantai:permits"] = {
        "asset_id": "ledger:yantai:permits",
        "kind": "permit_ledger",
        "label": "烟台采矿权/用地/环评授权台账",
        "provider": "发证机关公开结果或授权台账",
        "source_class": "public_register_excerpt",
        "gsd_m": None,
        "capture_date": None,
        "available_from": None,
        "footprint": {"bbox": None, "crs": "EPSG:4326"},
        "rights_scope": "authorized_query_only",
        "image_cost": 0,
        "quote_status": "pending",
        "covers": [str(e["id"]) for e in events],
    }
    return assets


def _asset_for_gap(gap: dict, assets: dict[str, dict], events_by_id: dict[str, dict]) -> list[tuple[str, dict]]:
    """疑点 → 可用动作类型与资产。动作与来源均来自白名单，不接受模型自由生成。"""
    gap_type = gap["question_type"]
    event = events_by_id.get(gap["event_id"]) or {}
    aoi = _aoi_key(event)
    out: list[tuple[str, dict]] = []
    ledger = assets.get("ledger:yantai:permits")
    if gap_type == "permit_status" and ledger:
        out.append(("permit_ledger", ledger))
    if gap_type in {"observation_gap", "activity_nature", "baseline_confusion"}:
        tasking = assets.get(f"tasking:gf2:{aoi}")
        if tasking:
            out.append(("highres_tasking", tasking))
        wait = assets.get("wait:batch")
        if gap_type == "observation_gap" and wait:
            out.append(("wait_observation", wait))
    if gap_type == "baseline_confusion":
        for asset in assets.values():
            if asset["kind"] == "slot_replay" and event["id"] in asset["covers"]:
                out.append(("archive_observation", asset))
                break
    if gap_type == "activity_nature":
        for scene in assets.values():
            if scene["kind"] == "existing_scene" and event["id"] in scene["covers"]:
                out.append(("existing_observation", scene))
        for asset in assets.values():
            if asset["kind"] == "slot_replay" and event["id"] in asset["covers"]:
                out.append(("archive_observation", asset))
                break
    if gap_type in {"permit_status", "activity_nature", "baseline_confusion"}:
        field = assets.get(f"field:{aoi}")
        if field:
            out.append(("field_verification", field))
    return out


def compose_actions(
    gaps: list[dict],
    assets: dict[str, dict],
    events_by_id: dict[str, dict],
    *,
    deadline: str,
) -> list[dict]:
    """把疑点组合成单件与同景前缀包；每景最多 8 个包。"""
    groups: dict[tuple[str, str], list[dict]] = {}
    for gap in gaps:
        for action_type, asset in _asset_for_gap(gap, assets, events_by_id):
            groups.setdefault((action_type, asset["asset_id"]), []).append(gap)

    actions: list[dict] = []
    for (action_type, asset_id), linked in sorted(groups.items()):
        asset = assets[asset_id]
        spec = ACTION_TYPES[action_type]
        if action_type == "permit_ledger":
            # 台账可共享读取，但逐疑点仍独立核验，因此不打包。
            for gap in sorted(linked, key=lambda g: (-g["weight"], g["gap_id"])):
                actions.append(_make_action(
                    action_type, asset, [gap], deadline,
                    minutes=spec["minutes_per_candidate"],
                    field_hours=0,
                ))
            continue
        if action_type == "wait_observation":
            for gap in sorted(linked, key=lambda g: (-g["weight"], g["gap_id"])):
                actions.append(_make_action(
                    action_type, asset, [gap], deadline,
                    minutes=0, field_hours=0, prerequisite=True,
                ))
            continue
        # 同组候选按业务权重、期限和稳定 ID 排序；先按事件聚合，
        # 再取前缀，避免同一事件的两个疑点被当成两个候选重复占用名额。
        by_event: dict[str, list[dict]] = {}
        for gap in linked:
            by_event.setdefault(gap["event_id"], []).append(gap)
        members = sorted(
            (
                {
                    "event_id": event_id,
                    "gaps": sorted(event_gaps, key=lambda g: g["gap_id"]),
                    "weight": round(sum(float(g["weight"]) for g in event_gaps), 4),
                }
                for event_id, event_gaps in by_event.items()
            ),
            key=lambda item: (-item["weight"], item["event_id"]),
        )
        limit = min(MAX_BUNDLE, len(members))
        for count in range(1, limit + 1):
            subset = members[:count]
            picked = [gap for member in subset for gap in member["gaps"]]
            minutes = spec["minutes_per_candidate"] * len(subset)
            field_hours = 2.0 * len(subset) if action_type == "field_verification" else 0
            actions.append(_make_action(
                action_type, asset, picked, deadline,
                minutes=minutes, field_hours=field_hours,
            ))
    # 稳定排序 + 上限，避免病态输入把计划撑爆。
    actions.sort(key=lambda a: (a["type"], a["asset_key"], a["action_id"]))
    return actions[:MAX_ACTIONS]


def _make_action(
    action_type: str,
    asset: dict,
    gaps: list[dict],
    deadline: str,
    *,
    minutes: float,
    field_hours: float,
    prerequisite: bool = False,
) -> dict:
    spec = ACTION_TYPES[action_type]
    gap_ids = [gap["gap_id"] for gap in gaps]
    event_ids = sorted({gap["event_id"] for gap in gaps})
    fit = {gap_id: EVIDENCE_FIT.get(gap["question_type"], {}).get(action_type, 0.0)
           for gap_id, gap in zip(gap_ids, gaps)}
    action_id = (f"ACT-{action_type}-{_short(asset['asset_id'])}-"
                 f"{len(gap_ids):02d}-{_short('|'.join(gap_ids), 6)}")
    return {
        "action_id": action_id,
        "type": action_type,
        "label": f"{spec['label']} · {asset['label']}",
        "asset_key": asset["asset_id"],
        "asset": {
            "kind": asset["kind"],
            "provider": asset["provider"],
            "source_class": asset["source_class"],
            "gsd_m": asset["gsd_m"],
            "capture_date": asset["capture_date"],
            "available_from": asset["available_from"],
            "footprint": asset["footprint"],
            "quote_status": asset["quote_status"],
            "rights_scope": asset["rights_scope"],
            "covers": asset["covers"],
        },
        "gap_links": gap_ids,
        "event_ids": event_ids,
        "requires_action_ids": [],
        "resource_quote": {
            "image_scenes": float(asset["image_cost"] if not prerequisite else 0),
            "analyst_minutes": float(minutes),
            "field_hours": float(field_hours),
        },
        "deadline": deadline,
        "arrival_at": asset.get("available_from") or deadline,
        "acceptance_checks": list(spec["acceptance_checks"]),
        "expected_finding": spec["expected_finding"],
        "source_class": asset["source_class"],
        "evidence_fit": fit,
        "prerequisite": prerequisite,
        "bundled": len(event_ids) > 1,
    }


# --------------------------------------------------------------- schedule
def _incremental_quote(action: dict, acquired: set[str]) -> dict[str, float]:
    quote = dict(action["resource_quote"])
    if action["asset_key"] in acquired:
        quote["image_scenes"] = 0.0
    return quote


def _gain(action: dict, coverage: dict[str, float], gaps: dict[str, dict]) -> float:
    total = 0.0
    for gap_id in action["gap_links"]:
        gap = gaps.get(gap_id)
        if not gap:
            continue
        fit = float(action["evidence_fit"].get(gap_id) or 0.0)
        total += float(gap["weight"]) * max(0.0, fit - float(coverage.get(gap_id, 0.0)))
    return round(total, 6)


def _within_budget(quote: dict[str, float], remaining: dict[str, float]) -> tuple[bool, list[str]]:
    blockers = []
    for key in RESOURCE_KEYS:
        need = float(quote.get(key) or 0.0)
        have = float(remaining.get(key) or 0.0)
        if need > 0 and have <= 0:
            blockers.append(f"budget_zero:{key}")
        elif need > have + 1e-9:
            blockers.append(f"over_budget:{key}")
    return (not blockers, blockers)


def _scalar_cost(quote: dict[str, float], budget: dict[str, float]) -> float:
    total = 0.0
    for key in RESOURCE_KEYS:
        need = float(quote.get(key) or 0.0)
        if need <= 0:
            continue
        cap = max(float(budget.get(key) or 0.0), 1.0)
        total += COST_WEIGHT[key] * need / cap
    return total


def _deadline_ok(action: dict, deadline: str) -> bool:
    arrival = str(action.get("arrival_at") or deadline)[:10]
    try:
        return date.fromisoformat(arrival) <= date.fromisoformat(deadline[:10])
    except ValueError:
        return True


def _subset_optimum(actions: list[dict], gaps: dict[str, dict],
                    budget: dict[str, float], deadline: str,
                    limit: int = 12) -> dict | None:
    """S3：候选 ≤12 时枚举合法组合，作为贪心的离线上界（非在线求解器）。"""
    candidates = [a for a in actions if not a.get("prerequisite")]
    if not candidates or len(candidates) > limit:
        return None
    weights = {gap_id: float(gap["weight"]) for gap_id, gap in gaps.items()}
    best_gain = -1.0
    best_mask = 0
    for mask in range(1 << len(candidates)):
        minutes = 0.0
        field = 0.0
        assets: set[str] = set()
        fits: dict[str, float] = {}
        ok = True
        for index, action in enumerate(candidates):
            if not mask >> index & 1:
                continue
            if not _deadline_ok(action, deadline):
                ok = False
                break
            quote = action["resource_quote"]
            minutes += float(quote.get("analyst_minutes") or 0)
            field += float(quote.get("field_hours") or 0)
            if float(quote.get("image_scenes") or 0) > 0:
                assets.add(action["asset_key"])
            if any(rid not in {
                candidates[j]["action_id"] for j in range(len(candidates))
                if mask >> j & 1
            } for rid in action.get("requires_action_ids") or []):
                ok = False
                break
            for gap_id in action["gap_links"]:
                fits[gap_id] = max(fits.get(gap_id, 0.0),
                                   float(action["evidence_fit"].get(gap_id) or 0))
        if not ok:
            continue
        if minutes > float(budget.get("analyst_minutes") or 0) + 1e-9:
            continue
        if field > float(budget.get("field_hours") or 0) + 1e-9:
            continue
        if len(assets) > float(budget.get("image_scenes") or 0) + 1e-9:
            continue
        gain = sum(weights.get(gap_id, 0.0) * fit
                   for gap_id, fit in fits.items())
        if gain > best_gain + 1e-9:
            best_gain = gain
            best_mask = mask
    chosen = [candidates[i]["action_id"] for i in range(len(candidates))
              if best_mask >> i & 1]
    return {"compared": True, "gain": round(best_gain, 6),
            "action_ids": chosen, "candidates": len(candidates)}


def schedule(
    actions: list[dict],
    gaps: list[dict],
    budget: dict[str, float],
    deadline: str,
) -> dict:
    """贪心近似：先零成本高收益，再按收益/成本；并列按期限与稳定 ID。"""
    gaps_by_id = {gap["gap_id"]: gap for gap in gaps}
    coverage = {gap["gap_id"]: 0.0 for gap in gaps}
    remaining = {key: float(budget.get(key) or 0.0) for key in RESOURCE_KEYS}
    acquired: set[str] = set()
    selected: list[dict] = []
    ledger: list[dict] = []
    prerequisites = [a for a in actions if a.get("prerequisite")]
    candidates = [a for a in actions if not a.get("prerequisite")]
    chosen: set[str] = set()

    def _commit(action: dict, quote: dict[str, float], gain: float,
                reason: str) -> None:
        chosen.add(action["action_id"])
        if float(quote.get("image_scenes") or 0) > 0:
            acquired.add(action["asset_key"])
        for key in RESOURCE_KEYS:
            remaining[key] = round(remaining[key] - float(quote.get(key) or 0.0), 6)
        for gap_id in action["gap_links"]:
            fit = float(action["evidence_fit"].get(gap_id) or 0.0)
            coverage[gap_id] = max(coverage.get(gap_id, 0.0), min(1.0, fit))
        ledger.append({
            "action_id": action["action_id"],
            "asset_key": action["asset_key"],
            "reserved": dict(quote),
            "gain": round(gain, 4),
            "reason": reason,
            "reused_asset": action["asset_key"] in acquired
            and float(action["resource_quote"].get("image_scenes") or 0) > 0
            and float(quote.get("image_scenes") or 0) == 0,
            "remaining_after": dict(remaining),
            "sequence": len(selected) + 1,
        })
        selected.append(action)

    while True:
        feasible = []
        for action in candidates:
            if action["action_id"] in chosen:
                continue
            if not _deadline_ok(action, deadline):
                continue
            if any(rid not in chosen
                   for rid in action.get("requires_action_ids") or []):
                continue
            quote = _incremental_quote(action, acquired)
            ok, _blockers = _within_budget(quote, remaining)
            if not ok:
                continue
            gain = _gain(action, coverage, gaps_by_id)
            if gain <= 0:
                continue
            feasible.append({
                "action": action,
                "quote": quote,
                "gain": gain,
                "cost": _scalar_cost(quote, budget),
            })
        if not feasible:
            break
        free = [item for item in feasible
                if all(float(item["quote"].get(key) or 0.0) <= 0 for key in RESOURCE_KEYS)]
        if free:
            pick = sorted(free, key=lambda item: (
                -item["gain"], item["action"]["deadline"],
                item["action"]["action_id"]))[0]
            reason = "zero_cost"
        else:
            positive = [item for item in feasible if item["cost"] > 0]
            if not positive:
                break
            pick = sorted(positive, key=lambda item: (
                -(item["gain"] / item["cost"]), item["action"]["deadline"],
                item["action"]["action_id"]))[0]
            reason = "benefit_cost"
        _commit(pick["action"], pick["quote"], pick["gain"], reason)

    # S3：小规模候选给出精确上界；贪心明显落后时改用该可行解（严格限时、
    # 无新求解器依赖）。候选超过 12 个只报告不可枚举，不改选择。
    optimal = _subset_optimum(candidates, gaps_by_id, budget, deadline)
    greedy_gain = round(sum(float(gaps_by_id[g]["weight"]) * value
                            for g, value in coverage.items()), 6)
    if optimal and optimal["gain"] > greedy_gain + 1e-6:
        keep = set(optimal["action_ids"])
        selected.clear()
        ledger.clear()
        chosen.clear()
        acquired.clear()
        coverage = {gap["gap_id"]: 0.0 for gap in gaps}
        remaining = {key: float(budget.get(key) or 0.0) for key in RESOURCE_KEYS}
        for action in candidates:
            if action["action_id"] not in keep:
                continue
            quote = _incremental_quote(action, acquired)
            gain = _gain(action, coverage, gaps_by_id)
            _commit(action, quote, gain, "subset_optimum")
        coverage = {gap["gap_id"]: coverage.get(gap["gap_id"], 0.0)
                    for gap in gaps}

    unscheduled = []
    for action in candidates:
        if action["action_id"] in chosen:
            continue
        quote = _incremental_quote(action, acquired)
        ok, blockers = _within_budget(quote, remaining)
        if not _deadline_ok(action, deadline):
            reason = ["deadline"]
        elif any(rid not in chosen
                 for rid in action.get("requires_action_ids") or []):
            reason = ["prerequisite_unmet"]
        elif _gain(action, coverage, gaps_by_id) <= 0:
            reason = ["covered_or_no_gain"]
        elif not ok:
            reason = blockers
        else:
            reason = ["not_reached"]
        unscheduled.append({
            "action_id": action["action_id"],
            "label": action["label"],
            "event_ids": action["event_ids"],
            "reason": reason,
        })
    reserved = {key: round(float(budget.get(key) or 0.0) - remaining[key], 6)
                for key in RESOURCE_KEYS}
    return {
        "selected": selected,
        "prerequisites": prerequisites,
        "unscheduled": unscheduled,
        "coverage": coverage,
        "ledger": {
            "entries": ledger,
            "reserved": reserved,
            "remaining": remaining,
            "acquired_assets": sorted(acquired),
            "shared_savings": sum(1 for item in ledger if item.get("reused_asset")),
            "optimal_bound": optimal or {"compared": False,
                                         "reason": "候选超过 12 个，不枚举"},
        },
    }


# ------------------------------------------------------------------- plan
def build_plan(
    events: list[dict],
    *,
    run_id: str | None,
    release_id: str | None,
    budget: dict,
    deadline: str | None = None,
    slot_snapshot: dict | None = None,
    resolved_gap_ids: Iterable[str] = (),
    plan_id: str | None = None,
    created_by: str | None = None,
    agent: dict | None = None,
    gap_overrides: dict[str, dict] | None = None,
    request_clock: str | None = None,
) -> dict:
    """生成可复算的计划；相同快照、预算与规则得到相同选择。

    `gap_overrides` 只允许覆盖已校验的说明性字段（问题文本、材料引用等），
    用于生成“经建议校验”的对照草案；动作、报价与预算仍由规则决定。
    """
    normalized = normalize_budget(budget)
    deadline_text = parse_deadline(deadline)
    snapshot = freeze_snapshot(
        events, run_id=run_id, release_id=release_id, slot_snapshot=slot_snapshot)
    resolved = {str(gap_id) for gap_id in resolved_gap_ids}
    events_by_id = {str(item["id"]): item for item in snapshot["events"]}

    gaps: list[dict] = []
    overrides = gap_overrides or {}
    allowed_override = {"test_question", "expected_finding", "next_if_positive",
                        "next_if_negative", "material_refs"}
    for event in snapshot["events"]:
        gate = str(event.get("decision_gate") or "")
        if not gate and str(event.get("observation_status") or "") in {
                "gap", "gap_no_corridor"}:
            gate = "gap_stop"
        for gap in derive_gaps(event):
            override = overrides.get(str(gap["gap_id"])) or {}
            for key in allowed_override:
                if key in override:
                    gap[key] = override[key]
            if gap["gap_id"] in resolved:
                gap["status"] = "resolved"
                gap["resolved_by"] = "previous_receipt"
            elif gate == "exclude":
                # R4：exclude 不自动派单；保留疑点与原因供人工复核。
                gap["status"] = "blocked_gate"
                gap["gate_reason"] = "exclude 建议不自动派单，需人工撤回或确认"
            elif gate == "gap_stop" and gap["question_type"] != "observation_gap":
                # R4：观测缺口只允许补观测类资料，不做活动定性或合规追查。
                gap["status"] = "blocked_gate"
                gap["gate_reason"] = "gap_stop 仅允许补有效观测"
            gaps.append(gap)
    pending = [gap for gap in gaps if gap["status"] == "pending"]

    assets = build_assets(snapshot["events"], slot_snapshot)
    actions = compose_actions(pending, assets, events_by_id, deadline=deadline_text)
    result = schedule(actions, pending, normalized, deadline_text)

    selected_ids = {action["action_id"] for action in result["selected"]}
    selected = []
    for rank, action in enumerate(result["selected"], start=1):
        enriched = dict(action)
        enriched["selection_rank"] = rank
        enriched["ui_group"] = "可合并" if action["bundled"] else "先做"
        selected.append(enriched)
    for action in actions:
        if action["action_id"] in selected_ids:
            continue
        enriched = dict(action)
        enriched["ui_group"] = "暂缓"
        enriched["selection_rank"] = None

    covered_ids = {gap_id for gap_id, value in result["coverage"].items() if value > 0}
    uncovered = [gap["gap_id"] for gap in pending if gap["gap_id"] not in covered_ids]
    by_event: dict[str, dict] = {}
    for gap in gaps:
        row = by_event.setdefault(str(gap.get("event_id") or ""), {
            "event_id": gap.get("event_id"),
            "gap_total": 0,
            "resolved": 0,
            "planned": 0,
            "pending": 0,
            "blocked": 0,
        })
        row["gap_total"] += 1
        status = gap.get("status")
        if status == "resolved":
            row["resolved"] += 1
        elif status == "blocked_gate":
            row["blocked"] += 1
        elif gap["gap_id"] in covered_ids:
            row["planned"] += 1
        else:
            row["pending"] += 1
    for row in by_event.values():
        row["state_label"] = ("已补齐" if row["resolved"] >= row["gap_total"]
                              else "部分补齐" if row["resolved"]
                              else "仍缺")
    payload = {
        "plan_id": plan_id or f"RP-{_today():%Y%m%d}-{uuid.uuid4().hex[:10]}",
        "run_id": run_id,
        "release_id": release_id,
        "snapshot_digest": snapshot["snapshot_digest"],
        "policy_version": POLICY_VERSION,
        "workflow_version": WORKFLOW_VERSION,
        "version": 1,
        "status": "draft",
        "created_at": now_iso(),
        "request_clock": request_clock or now_iso(),
        "deadline_timezone": "local",
        "created_by": created_by,
        "budget": normalized,
        "deadline": deadline_text,
        "resolved_gap_ids": sorted(resolved),
        "snapshot_summary": {
            "event_count": snapshot["event_count"],
            "as_of": snapshot["as_of"],
            "layer_snapshot": snapshot["layer_snapshot"],
        },
        "gaps": gaps,
        "actions": actions,
        "selected": selected,
        "prerequisite": result["prerequisites"],
        "unscheduled": result["unscheduled"],
        "ledger": result["ledger"],
        "coverage": {
            "gap_total": len(gaps),
            "pending_total": len(pending),
            "blocked_gate_total": sum(1 for gap in gaps
                                      if gap["status"] == "blocked_gate"),
            "covered_total": len(covered_ids),
            "uncovered_gap_ids": uncovered,
            "by_event": sorted(by_event.values(),
                               key=lambda row: str(row.get("event_id") or "")),
        },
        "agent": agent or {"mode": "rules", "degraded": False,
                           "reason": "使用本地规则表生成疑点；未调用云端模型。"},
        "data_contract": {
            "as_of": snapshot["as_of"],
            "run_id": run_id,
            "snapshot_digest": snapshot["snapshot_digest"],
            "policy_version": POLICY_VERSION,
            "workflow_version": WORKFLOW_VERSION,
            "rule": "计划只排序补查动作，不认定违法；预算和来源由后台校验。",
            "limitations": [
                "证据适配分是专家档位，不是概率；实际解决率以独立回执为准。",
                "高分任务当前用 AOI 包络模拟，占演示名额，不代表正式采购报价。",
                "未取得许可台账时，合规状态保持“许可待核”。",
            ],
        },
    }
    return payload


def plan_snapshot(events: list[dict], *, run_id: str | None, release_id: str | None,
                  slot_snapshot: dict | None = None) -> dict:
    return freeze_snapshot(
        events, run_id=run_id, release_id=release_id, slot_snapshot=slot_snapshot)


# ---------------------------------------------------------------- receipts
def validate_receipt(plan: dict, receipt: dict) -> dict:
    """校验回执字段和来源；采集日期不能由发布版本时间代替。"""
    action_id = str(receipt.get("action_id") or "")
    action = next((a for a in plan.get("selected") or []
                   if a["action_id"] == action_id), None)
    if action is None:
        raise PlanError("回执动作不在本计划已确认的动作内")
    source_class = str(receipt.get("source_class") or "")
    if source_class not in SOURCE_CLASSES:
        raise PlanError("source_class 不在允许枚举内")
    allowed = set(action.get("acceptance_checks") or [])
    if action["type"] in {"existing_observation", "archive_observation", "highres_tasking"}:
        if source_class not in {"historical_observation", "live_return", "controlled_fixture"}:
            raise PlanError("影像回执的来源类别不匹配")
        if not receipt.get("captured_at"):
            raise PlanError("影像回执必须填写拍摄日期 captured_at，不能用发布版本时间代替")
    outcomes_raw = receipt.get("outcomes_by_gap") or {}
    if not isinstance(outcomes_raw, dict) or not outcomes_raw:
        raise PlanError("回执必须逐疑点给出 outcomes_by_gap")
    outcomes: dict[str, str] = {}
    for gap_id, status in outcomes_raw.items():
        if gap_id not in action["gap_links"]:
            raise PlanError(f"疑点 {gap_id} 不属于该动作")
        if status not in {"resolved", "unresolved", "needs_review"}:
            raise PlanError("疑点结果只能是 resolved/unresolved/needs_review")
        outcomes[gap_id] = status
    actual_raw = receipt.get("actual_resources") or {}
    actual: dict[str, float] = {}
    for key in RESOURCE_KEYS:
        value = actual_raw.get(key)
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise PlanError(f"实际用量 {key} 必须是数值") from exc
        if number < 0:
            raise PlanError("实际用量不能为负")
        actual[key] = number
    # S4：实际用量允许超过预留，但必须保留原值、差额与待人工处置标记；
    # 计划预算本身仍按报价硬约束，不因回执超支而放宽。
    over_quote = {}
    for key in RESOURCE_KEYS:
        quote = float(action["resource_quote"].get(key) or 0)
        if actual.get(key, 0.0) > quote + 1e-9:
            over_quote[key] = round(actual[key] - quote, 4)
    evidence_version = str(receipt.get("evidence_version") or "").strip()
    if not evidence_version:
        raise PlanError("回执必须带 evidence_version")
    return {
        "action_id": action_id,
        "action": action,
        "evidence_version": evidence_version,
        "source_class": source_class,
        "captured_at": receipt.get("captured_at"),
        "provider_date": receipt.get("provider_date"),
        "outcomes_by_gap": outcomes,
        "actual_resources": actual,
        "over_quote": over_quote,
        "overrun_status": "pending_human_review" if over_quote else None,
        "note": str(receipt.get("note") or "")[:1000],
        "acceptance_checks": sorted(allowed),
    }


def apply_receipt(
    plan: dict,
    events: list[dict],
    receipts: list[dict],
    receipt: dict,
    *,
    budget: dict,
    deadline: str | None,
    slot_snapshot: dict | None = None,
) -> dict:
    """追加一次回执并按剩余疑点与剩余预算生成新版本。"""
    clean = validate_receipt(plan, receipt)
    existing = {(r["action_id"], r["evidence_version"]) for r in receipts}
    if (clean["action_id"], clean["evidence_version"]) in existing:
        raise PlanError("同一动作与证据版本的回执已存在")
    all_receipts = receipts + [clean]

    status_by_gap: dict[str, str] = {}
    for item in all_receipts:
        for gap_id, status in item["outcomes_by_gap"].items():
            if status == "resolved":
                status_by_gap[gap_id] = "resolved"
            elif gap_id not in status_by_gap:
                status_by_gap[gap_id] = status
    resolved_ids = {gap_id for gap_id, status in status_by_gap.items() if status == "resolved"}

    spent = {key: 0.0 for key in RESOURCE_KEYS}
    image_by_asset: dict[str, float] = {}
    for item in all_receipts:
        action = item["action"]
        for key in RESOURCE_KEYS:
            value = float(item["actual_resources"].get(key) or 0.0)
            if key == "image_scenes":
                image_by_asset[action["asset_key"]] = max(
                    image_by_asset.get(action["asset_key"], 0.0), value)
            else:
                spent[key] += value
    spent["image_scenes"] = sum(image_by_asset.values())
    raw_balance = {key: float(budget.get(key) or 0.0) - spent[key]
                   for key in RESOURCE_KEYS}
    # S4：超支保留负余额并暂停新增耗费动作；不能把负值截成 0 后继续派单。
    spending_paused = any(value < -1e-9 for value in raw_balance.values())
    remaining = {key: max(0.0, value) for key, value in raw_balance.items()}
    for key in ("image_scenes", "analyst_minutes"):
        remaining[key] = int(round(remaining[key]))

    new_plan = build_plan(
        events,
        run_id=plan.get("run_id"),
        release_id=plan.get("release_id"),
        budget=remaining,
        deadline=deadline or plan.get("deadline"),
        slot_snapshot=slot_snapshot,
        resolved_gap_ids=resolved_ids,
        plan_id=plan["plan_id"],
        created_by=plan.get("created_by"),
        agent=plan.get("agent"),
    )
    new_plan["version"] = int(plan.get("version") or 1) + 1
    new_plan["parent_version"] = int(plan.get("version") or 1)
    new_plan["status"] = "draft" if new_plan["coverage"]["pending_total"] else "closed"
    new_plan["confirmed"] = None
    new_plan["receipts_summary"] = [
        {
            "action_id": item["action_id"],
            "evidence_version": item["evidence_version"],
            "source_class": item["source_class"],
            "captured_at": item.get("captured_at"),
            "provider_date": item.get("provider_date"),
            "outcomes_by_gap": item["outcomes_by_gap"],
            "actual_resources": item["actual_resources"],
        }
        for item in all_receipts
    ]
    new_plan["gaps"] = _apply_gap_status(new_plan["gaps"], status_by_gap)
    new_plan["spent"] = {key: round(spent[key], 4) for key in RESOURCE_KEYS}
    new_plan["balance"] = {key: round(raw_balance[key], 4)
                           for key in RESOURCE_KEYS}
    new_plan["spending_paused"] = spending_paused
    overruns = [{"action_id": item["action_id"],
                 "evidence_version": item["evidence_version"],
                 "over_quote": item.get("over_quote") or {},
                 "status": item.get("overrun_status")}
                for item in all_receipts if item.get("over_quote")]
    new_plan["receipt_overruns"] = overruns
    new_plan["pending_human_review"] = bool(overruns) or spending_paused
    if spending_paused:
        new_plan["status"] = "draft"
        new_plan["notes"] = list(new_plan.get("notes") or []) + [
            "实际支出超过计划预算，余额为负；已暂停新增耗费动作，等待人工处置。"]
    return new_plan


def _apply_gap_status(gaps: list[dict], status_by_gap: dict[str, str]) -> list[dict]:
    out = []
    for gap in gaps:
        status = status_by_gap.get(gap["gap_id"])
        if status:
            gap = dict(gap)
            gap["status"] = status
            gap["resolved_by"] = "receipt" if status == "resolved" else gap.get("resolved_by")
        out.append(gap)
    return out


def replay(snapshot: dict, *, budget: dict, deadline: str | None,
           resolved_gap_ids: Iterable[str] = ()) -> dict:
    """从同一快照与规则重放选择，供审计比对。"""
    events = snapshot.get("events") or []
    return build_plan(
        events,
        run_id=snapshot.get("run_id"),
        release_id=snapshot.get("release_id"),
        budget=budget,
        deadline=deadline,
        slot_snapshot=snapshot.get("layer_snapshot"),
        resolved_gap_ids=resolved_gap_ids,
        plan_id=snapshot.get("plan_id"),
    )


_REF_PREFIXES = ("event:", "run:", "images:", "ledger:", "baseline:",
                 "imagery:", "field:", "kb:")
_LEDGER_KEYS = ("mining_rights", "land_use", "eia")
_AGENT_ALLOWED_FIELDS = {"gap_id", "event_id", "question_type", "test_question",
                         "material_refs", "expected_finding",
                         "next_if_positive", "next_if_negative",
                         "abstain_reason", "support_refs", "counter_refs",
                         "missing"}


def _valid_refs(refs: Any, event: dict) -> tuple[list[str], int]:
    """R3：引用必须回查到当前对象已冻结的真实条目。

    只接受 `ref_scope` 内的 event/run/images/ledger/baseline/field；
    URL、跨事件、跨批次、缺失占位与未知前缀一律拒绝。
    """
    if not isinstance(refs, list):
        return [], 0
    accepted: list[str] = []
    rejected = 0
    scope = event.get("ref_scope") if isinstance(event.get("ref_scope"), dict) else {}
    event_id = str(event.get("event_id") or scope.get("event_id") or "")
    run_id = str(event.get("run_id") or scope.get("run_id") or "")
    allowed_images = {str(s) for s in (scope.get("images") or [])}
    allowed_ledger = {str(s) for s in (scope.get("ledger") or _LEDGER_KEYS)}
    allowed_baseline = {str(s) for s in (scope.get("baseline") or [])}
    allowed_field = {str(s) for s in (scope.get("field") or [])}
    for raw in refs:
        text = str(raw or "").strip()
        if not text or len(text) > 160 or text.startswith(("http://", "https://")):
            rejected += 1
            continue
        prefix = next((p for p in _REF_PREFIXES if text.startswith(p)), None)
        if prefix is None:
            rejected += 1
            continue
        payload = text[len(prefix):]
        if not payload:
            rejected += 1
            continue
        if prefix == "event:":
            ok = payload == event_id
        elif prefix == "run:":
            ok = bool(run_id) and payload == run_id
        elif prefix in ("images:", "imagery:"):
            # 缺失占位不是已存在材料；只有真实场景号可回查。
            ok = payload in allowed_images
        elif prefix == "ledger:":
            ok = payload in allowed_ledger
        elif prefix == "baseline:":
            ok = payload in allowed_baseline
        elif prefix == "field:":
            ok = payload in allowed_field
        else:  # kb：静态知识库条目，由知识库侧校验存在性
            ok = True
        if not ok:
            rejected += 1
            continue
        accepted.append(text)
    return accepted, rejected


def _agent_text(value: Any, limit: int = 500) -> str | None:
    """R3：只接受字符串说明，拒绝结构化注入；超长截断。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("说明字段必须是字符串")
    return value.strip()[:limit]


def merge_agent_gaps(rule_gaps: list[dict], agent_payload: Any,
                     event_ids: set[str]) -> tuple[list[dict], dict]:
    """合并云端疑点解释：先验后改，无依据建议不得改写规则项。

    R3（2026-12-13）顺序：绑定范围 → 校验结构 → 校验本条新引用 →
    形成临时补丁 → 判定接纳 → 一次合并 → 登记 seen。

    - 声明了 material_refs 但全部无效：整条拒绝，不占 seen，原文不变；
    - 空数组/null/非数组：显式拒绝，不转入旧格式兼容；
    - 有效与无效混合：只并入合法引用，保留原文字，标 partial；
    - 完全缺 material_refs 的旧消息：另存 suggestion_text 并标
      legacy_unverified，不作为事实或调度输入；
    - 全部合法：仅应用白名单说明字段并并入合法引用。
    """
    report = {"accepted": 0, "ignored": 0, "reason": None,
              "legacy_unverified": 0, "partial": 0,
              "rejected": {"invalid": 0, "unknown_gap_id": 0,
                           "event_mismatch": 0, "question_type_mismatch": 0,
                           "cross_batch": 0, "ambiguous": 0, "duplicate": 0,
                           "invalid_refs": 0, "empty_refs": 0,
                           "all_refs_invalid": 0, "invalid_fields": 0,
                           "rejected_fields": 0}}
    items = agent_payload
    if isinstance(agent_payload, dict):
        items = agent_payload.get("gaps") or agent_payload.get("items")
    if not isinstance(items, list):
        return rule_gaps, {**report, "reason": "云端未返回结构化 gaps"}
    by_id = {str(gap["gap_id"]): gap for gap in rule_gaps}
    by_pair: dict[tuple[str, str], list[dict]] = {}
    for gap in rule_gaps:
        by_pair.setdefault((str(gap["event_id"]), str(gap["question_type"])),
                           []).append(gap)
    seen: set[str] = set()

    def reject(reason: str) -> None:
        report["ignored"] += 1
        report["rejected"][reason] = report["rejected"].get(reason, 0) + 1

    for item in items:
        if not isinstance(item, dict):
            reject("invalid")
            continue
        # 1) 绑定范围
        gap = None
        gap_id = str(item.get("gap_id") or "")
        event_id = str(item.get("event_id") or "")
        gap_type = str(item.get("question_type") or "")
        if gap_id:
            gap = by_id.get(gap_id)
            if gap is None:
                reject("unknown_gap_id")
                continue
            if event_id and event_id != str(gap["event_id"]):
                reject("event_mismatch")
                continue
            if gap_type and gap_type != str(gap["question_type"]):
                reject("question_type_mismatch")
                continue
            claimed_run = str(item.get("run_id") or "")
            scope_run = str((gap.get("ref_scope") or {}).get("run_id")
                            or gap.get("run_id") or "")
            if claimed_run and claimed_run != scope_run:
                reject("cross_batch")
                continue
        else:
            if event_id not in event_ids:
                reject("cross_batch" if event_id else "invalid")
                continue
            candidates = by_pair.get((event_id, gap_type), [])
            if not candidates:
                reject("unknown_gap_id")
                continue
            if len(candidates) > 1:
                reject("ambiguous")
                continue
            gap = candidates[0]
            claimed_run = str(item.get("run_id") or "")
            scope_run = str((gap.get("ref_scope") or {}).get("run_id")
                            or gap.get("run_id") or "")
            if claimed_run and claimed_run != scope_run:
                reject("cross_batch")
                continue
        if str(gap["event_id"]) not in event_ids:
            reject("cross_batch")
            continue
        if str(gap["gap_id"]) in seen:
            reject("duplicate")
            continue

        # 2) 结构校验
        extra_fields = {str(k) for k in item} - _AGENT_ALLOWED_FIELDS
        if extra_fields:
            report["rejected"]["rejected_fields"] += len(extra_fields)
        patch: dict[str, Any] = {}
        try:
            for key in ("test_question", "expected_finding",
                        "next_if_positive", "next_if_negative"):
                text = _agent_text(item.get(key))
                if text:
                    patch[key] = text
        except ValueError:
            reject("invalid_fields")
            continue

        # 3) 引用校验（只看本条新引用）
        if "material_refs" not in item:
            # 旧协议：文字只作展示建议，不改规则项、不占事实依据。
            seen.add(str(gap["gap_id"]))
            if patch.get("test_question"):
                gap["suggestion_text"] = patch["test_question"]
            gap["legacy_unverified"] = True
            report["accepted"] += 1
            report["legacy_unverified"] += 1
            continue
        refs = item.get("material_refs")
        if not isinstance(refs, list):
            reject("empty_refs")
            continue
        if not refs:
            reject("empty_refs")
            continue
        accepted_refs, rejected_refs = _valid_refs(refs, gap)
        report["rejected"]["invalid_refs"] += rejected_refs
        if not accepted_refs:
            # 4) 全部无效：整条拒绝，seen 不占位，规则项逐字段不变。
            report["ignored"] += 1
            report["rejected"]["all_refs_invalid"] += 1
            continue

        # 5) 判定：混合只并入合法引用并保留原文；全合法才应用说明字段。
        seen.add(str(gap["gap_id"]))
        if rejected_refs:
            report["partial"] += 1
            gap["suggestion_text"] = patch.pop("test_question", None) or                 patch.get("expected_finding")
            gap["legacy_unverified"] = True
        else:
            gap.update(patch)
        gap["material_refs"] = sorted(set(gap.get("material_refs") or []) |
                                      set(accepted_refs))[:12]
        gap["material_refs_source"] = "agent"
        report["accepted"] += 1
    return rule_gaps, report


def replay_signature(plan: dict) -> dict:
    """S4：回放只比较确定性字段，排除运行时间与随机请求 ID。"""
    selected = plan.get("selected") or []
    ledger = plan.get("ledger") or {}
    return {
        "sequence": [a["action_id"] for a in selected],
        "quotes": {a["action_id"]: dict(a.get("resource_quote") or {})
                   for a in selected},
        "shared_assets": sorted({a["asset_key"] for a in selected
                                 if float((a.get("resource_quote") or {})
                                          .get("image_scenes") or 0) > 0}),
        "remaining": dict(ledger.get("remaining") or {}),
        "reserved": dict(ledger.get("reserved") or {}),
        "unresolved": sorted((plan.get("coverage") or {}).get("uncovered_gap_ids")
                             or []),
        "snapshot_digest": plan.get("snapshot_digest"),
        "policy_version": plan.get("policy_version"),
        "workflow_version": plan.get("workflow_version"),
        "budget": dict(plan.get("budget") or {}),
        "deadline": plan.get("deadline"),
    }


def compare_replay(target: dict, replayed: dict) -> dict:
    expected = replay_signature(target)
    actual = replay_signature(replayed)
    diffs = [key for key in expected if expected[key] != actual[key]]
    return {
        "match": not diffs,
        "diff_fields": diffs,
        "expected": expected,
        "actual": actual,
        "note": ("回放比较所选次序、逐项费用、共享资产、剩余预算、未解决疑点、"
                 "快照摘要与策略版本；不含运行时间或随机请求 ID。"),
    }


def compare_selection(base_plan: dict, advice_plan: dict) -> dict:
    """S2：规则草案与经校验建议草案的动作差异；默认只展示，不自动改派。"""
    base_ids = [a["action_id"] for a in base_plan.get("selected") or []]
    advice_ids = [a["action_id"] for a in advice_plan.get("selected") or []]
    added = [action_id for action_id in advice_ids if action_id not in base_ids]
    removed = [action_id for action_id in base_ids if action_id not in advice_ids]
    order_changed = (not added and not removed and base_ids != advice_ids)
    return {
        "action_changed": bool(added or removed),
        "order_changed": order_changed,
        "added": added,
        "removed": removed,
        "base_selected": base_ids,
        "advice_selected": advice_ids,
        "reason": ("仅说明性建议，未改变动作" if not (added or removed or order_changed)
                   else "建议导致动作差异，需人工确认后才生效"),
        "display_default": "rules",
    }


def request_agent_gaps(events: list[dict], user: dict) -> tuple[Any, dict]:
    """可选的 AgentArts 疑点组织；任何失败都退回规则表，不阻塞计划生成。"""
    from app import agent_runtime

    if not agent_runtime.remote_configured():
        return None, {"mode": "rules", "degraded": True,
                      "reason": "AgentArts 未配置，使用本地规则表。"}
    lines = []
    for event in events[:MAX_EVENTS]:
        lines.append(
            f"- {event.get('id')}｜{event.get('domain')}｜{event.get('priority')}｜"
            f"观测 {event.get('observation_status')}｜活动 {event.get('activity_status')}｜"
            f"合规 {event.get('compliance_status')}｜变化状态 {event.get('change_state')}"
        )
    message = (
        "你是矿区遥感线索补查的研判助手。只根据下列事件摘要，按白名单疑点类型"
        "（observation_gap、permit_status、baseline_confusion、activity_nature）"
        "输出 JSON：{\"gaps\":[{\"event_id\",\"question_type\",\"test_question\","
        "\"material_refs\",\"expected_finding\",\"next_if_positive\",\"next_if_negative\"}]}。"
        "不得生成动作报价、许可结论或违法概率；资料不足时保留疑点并说明。事件摘要：\n"
        + "\n".join(lines)
    )
    try:
        if agent_runtime.workflow_configured():
            result = agent_runtime.call_workflow(message, user)
            channel = "workflow"
        else:
            result = agent_runtime.call_runtime(message, user)
            channel = "runtime"
        text = (result.answer or "").strip()
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None, {"mode": "agentarts", "degraded": True,
                          "reason": "云端未返回 JSON，使用本地规则表。",
                          "run_id": result.run_id}
        payload = json.loads(text[start:end + 1])
        return payload, {"mode": "agentarts", "degraded": False,
                         "channel": channel,
                         "run_id": result.run_id,
                         "request_id": result.request_id,
                         "latency_ms": result.latency_ms,
                         "workflow_version": WORKFLOW_VERSION}
    except Exception as exc:  # noqa: BLE001 - 云端失败必须退回本地规则
        return None, {"mode": "agentarts", "degraded": True,
                      "reason": f"云端调用失败，已退回规则表：{str(exc)[:200]}"}


def derive_aoi_gaps(
    scope_id: str,
    coverage_row: dict | None = None,
    existing_gaps: list[dict] | None = None,
) -> list[dict]:
    """T08 AOI 级缺口与阶段分离生成（允许 event_id=None，无候选也能报缺）。"""
    out: list[dict] = []
    cov = dict(coverage_row or {})
    if cov.get("status") in ("gap", "degraded", "not_run") or not cov:
        out.append({
            "gap_id": f"AOI-GAP-{scope_id}",
            "scope_id": scope_id,
            "event_id": None,
            "question_type": "observation_gap",
            "reason": cov.get("skip_reason") or cov.get("reason") or "missing_or_degraded_aoi_coverage",
            "status": "pending",
            "stages": {
                "data_arrived": False,
                "qc_passed": False,
                "recomputed": False,
                "conclusion_confirmed": False,
            },
        })
    for g in existing_gaps or []:
        if g.get("scope_id") == scope_id:
            st = g.get("acquisition_state") or "detected"
            out.append({
                "gap_id": g.get("gap_id"),
                "scope_id": scope_id,
                "event_id": g.get("event_id"),
                "question_type": g.get("role") or "observation_gap",
                "reason": g.get("reason"),
                "status": g.get("status", "pending"),
                "stages": {
                    "data_arrived": st in ("downloading", "validating", "reanalyzing", "resolved"),
                    "qc_passed": st in ("validating", "reanalyzing", "resolved"),
                    "recomputed": st in ("reanalyzing", "resolved"),
                    "conclusion_confirmed": st == "resolved",
                },
            })
    return out