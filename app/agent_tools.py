"""Agent 只读工具层。

这里不直接写数据库、不跑重计算、不打外部网络（到达圈除外，它复用平台
已有的 OSRM 缓存/降级逻辑）。所有返回值都经过截断和清洗，避免把大对象
直接塞给模型；工具结果中的文本一律当作数据，不当作指令。
"""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Callable

from app import arrival, case_store, legal, yantai_api

MAX_ITEMS = 20
MAX_TEXT = 2000
MAX_RESULT_CHARS = 12000

_CACHE: dict[str, tuple[float, Any]] = {}
_CACHE_LOCK = threading.Lock()


class ToolError(Exception):
    """带标准错误码的工具异常。"""

    def __init__(self, code: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after = retry_after


def _cache_get(key: str, ttl: float) -> Any:
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if item and time.monotonic() - item[0] < ttl:
            return item[1]
        if item:
            _CACHE.pop(key, None)
    return None


def _cache_put(key: str, value: Any) -> Any:
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic(), value)
    return value


def _cached(key: str, ttl: float, fn: Callable[[], Any]) -> Any:
    hit = _cache_get(key, ttl)
    if hit is not None:
        return hit
    return _cache_put(key, fn())


def _clip_text(value: Any, limit: int = MAX_TEXT) -> str:
    text = str(value if value is not None else "")
    text = "".join(ch for ch in text if ch in "\n\t" or ord(ch) >= 32)
    text = text.strip()
    return text[:limit]


def _clean(value: Any, depth: int = 0) -> Any:
    """把 sqlite Row / Path / 超大列表整理成可 JSON 序列化的安全结构。"""
    if depth > 8:
        return _clip_text(value, 500)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _clip_text(value)
    if isinstance(value, dict) or hasattr(value, "keys"):
        return {str(k): _clean(v, depth + 1) for k, v in dict(value).items()}
    if isinstance(value, (list, tuple, set)):
        return [_clean(v, depth + 1) for v in list(value)[:MAX_ITEMS]]
    return _clip_text(value, 500)


def _shrink(value: Any, depth: int = 0) -> Any:
    """总 JSON 超限时，优先砍列表和长字符串。"""
    if depth > 6:
        return _clip_text(value, 300)
    if isinstance(value, dict):
        return {k: _shrink(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_shrink(v, depth + 1) for v in value[:10]]
    if isinstance(value, str):
        return value[:600]
    return value


def _fit(value: Any) -> Any:
    cleaned = _clean(value)
    try:
        encoded = json.dumps(cleaned, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        cleaned = _clean(value)
        encoded = json.dumps(cleaned, ensure_ascii=False, default=str)
    if len(encoded) <= MAX_RESULT_CHARS:
        return cleaned
    return _shrink(cleaned)


def _event_summary(event: dict, include_geometry: bool = False) -> dict:
    quality = event.get("quality") or {}
    data = {
        "id": event.get("id"),
        "title": event.get("title"),
        "subtitle": event.get("subtitle"),
        "domain": event.get("domain"),
        "domain_label": event.get("domain_label"),
        "priority": event.get("priority"),
        "legacy_priority": event.get("legacy_priority"),
        "lifecycle": event.get("lifecycle"),
        "activity_status": event.get("activity_status"),
        "compliance_status": event.get("compliance_status"),
        "disposition_status": event.get("disposition_status"),
        "area_ha": event.get("area_ha"),
        "center_lonlat": event.get("center_lonlat"),
        "bbox": event.get("bbox"),
        "observed_at": event.get("observed_at"),
        "baseline_at": event.get("baseline_at"),
        "window": event.get("window"),
        "rule_score": event.get("rule_score"),
        "score_label": event.get("score_label"),
        "score_note": event.get("score_note"),
        "quality": {
            "resolution_m": quality.get("resolution_m"),
            "valid_ratio": quality.get("valid_ratio"),
            "cloud_pct_now": quality.get("cloud_pct_now"),
            "cloud_pct_base": quality.get("cloud_pct_base"),
            "registration_error_m": quality.get("registration_error_m"),
        },
        "counter_evidence": (event.get("counter_evidence") or [])[:5],
        "missing": (event.get("missing") or [])[:8],
        "recommended_actions": (event.get("recommended_actions") or [])[:8],
        "source": event.get("source"),
        "has_geometry": bool(event.get("geometry")),
    }
    if include_geometry:
        data["geometry"] = event.get("geometry")
        data["activity_note"] = event.get("activity_note")
        data["compliance_note"] = event.get("compliance_note")
        data["time_note"] = event.get("time_note")
        data["permits"] = event.get("permits") or []
        data["images"] = event.get("images") or {}
    return data


def get_yantai_overview() -> dict:
    raw = _cached("yantai:overview", 30, yantai_api._overview)
    behavior = []
    for item in raw.get("behavior_classes") or []:
        behavior.append({
            "id": item.get("id"),
            "name": item.get("name"),
            "status": item.get("status"),
            "status_key": item.get("status_key"),
            "min_target": item.get("min_target"),
            "not_concluded": item.get("not_concluded"),
        })
    return {
        "as_of": raw.get("as_of"),
        "product": raw.get("product"),
        "version": raw.get("version"),
        "data_status": raw.get("data_status"),
        "stage": raw.get("stage"),
        "capability_note": raw.get("capability_note"),
        "disclaimer": raw.get("disclaimer"),
        "events_count": raw.get("events_count"),
        "counts": raw.get("counts"),
        "coverage": raw.get("coverage"),
        "monitor": raw.get("monitor"),
        "permit_status": raw.get("permit_status"),
        "permit_note": raw.get("permit_note"),
        "behavior_classes": behavior,
    }


def list_yantai_events(
    priority: str | None = None,
    domain: str | None = None,
    status: str | None = None,
) -> dict:
    events = _cached("yantai:events", 30, yantai_api._events)
    items = []
    for event in events:
        if priority and priority not in (event.get("priority"), event.get("legacy_priority")):
            continue
        if domain and domain != event.get("domain"):
            continue
        if status:
            fields = {
                event.get("lifecycle"),
                event.get("disposition_status"),
                event.get("activity_status"),
                event.get("compliance_status"),
            }
            if status not in fields:
                continue
        items.append(_event_summary(event))
    return {"total": len(events), "count": len(items), "items": items[:MAX_ITEMS]}


def get_yantai_event(event_id: str) -> dict:
    event_id = (event_id or "").strip().upper()
    if not event_id:
        raise ToolError("bad_request", "缺少 event_id")
    for event in _cached("yantai:events", 30, yantai_api._events):
        if str(event.get("id", "")).upper() == event_id:
            return _event_summary(event, include_geometry=True)
    raise ToolError("not_found", f"事件不存在：{event_id}")


def get_p07_assessment(limit: int = 20) -> dict:
    limit = max(1, min(int(limit or 20), 50))
    raw = _cached("yantai:assessment", 300, yantai_api._assessment)
    features = ((raw.get("candidates") or {}).get("features") or [])
    picked = []
    for feature in features[:limit]:
        props = feature.get("properties") or {}
        picked.append({
            "aoi": props.get("aoi"),
            "label": props.get("label"),
            "area_ha": props.get("area_ha"),
            "priority": props.get("priority"),
            "evidence_tier": props.get("evidence_tier"),
            "evidence_priority": props.get("evidence_priority"),
            "first_clear": props.get("first_clear"),
            "last_clear": props.get("last_clear"),
            "valid_frac": props.get("valid_frac"),
            "baseline_insufficient": props.get("baseline_insufficient"),
            "source": props.get("source"),
        })
    aois = []
    for aoi in raw.get("aois") or []:
        aois.append({
            "name": aoi.get("name"),
            "label": aoi.get("label"),
            "candidates": aoi.get("candidates"),
            "candidate_area_ha": aoi.get("candidate_area_ha"),
            "high_priority": aoi.get("high_priority"),
            "dispatchable": aoi.get("dispatchable"),
        })
    return {
        "status": raw.get("status"),
        "title": raw.get("title"),
        "scope_label": raw.get("scope_label"),
        "level": raw.get("level"),
        "generated_at": raw.get("generated_at"),
        "data_status": raw.get("data_status"),
        "candidate_count": raw.get("candidate_count"),
        "candidate_area_ha": raw.get("candidate_area_ha"),
        "high_priority_count": raw.get("high_priority_count"),
        "high_priority_area_ha": raw.get("high_priority_area_ha"),
        "dispatchable_count": raw.get("dispatchable_count"),
        "dispatchable_area_ha": raw.get("dispatchable_area_ha"),
        "evidence_counts": raw.get("evidence_counts"),
        "evidence_priorities": raw.get("evidence_priorities"),
        "aois": aois,
        "candidates": picked,
        "truncated": len(features) > limit,
        "total_candidates": len(features),
        "disclaimer": raw.get("disclaimer"),
        "boundaries": raw.get("boundaries"),
        "report_url": raw.get("report_url"),
        "model_card_url": raw.get("model_card_url"),
    }


def search_legal(query: str = "", hazard: str | None = None, limit: int = 5) -> dict:
    query = (query or "").strip()
    if not query:
        raise ToolError("bad_request", "缺少检索词 query")
    limit = max(1, min(int(limit or 5), 20))
    key = f"legal:search:{query}:{hazard or ''}:{limit}"
    raw = _cached(key, 300, lambda: legal.search(query, hazard, limit))
    items = []
    for entry in raw.get("items") or []:
        items.append({
            "id": entry.get("id"),
            "category": entry.get("category"),
            "law": entry.get("law"),
            "article": entry.get("article"),
            "heading": entry.get("heading"),
            "summary": entry.get("summary"),
            "keywords": entry.get("keywords"),
            "hazards": entry.get("hazards"),
            "evidence": entry.get("evidence"),
            "notes": entry.get("notes"),
            "score": entry.get("score"),
            "match_reason": entry.get("match_reason"),
            "review_status": raw.get("review_status"),
        })
    return {
        "query": query,
        "hazard": hazard,
        "inferred_hazard": raw.get("inferred_hazard"),
        "inferred_hazard_label": raw.get("inferred_hazard_label"),
        "primary": raw.get("primary"),
        "suggestions": raw.get("suggestions"),
        "count": len(items),
        "total": raw.get("total"),
        "items": items,
        "review_status": raw.get("review_status"),
        "disclaimer": raw.get("disclaimer"),
    }


def get_legal_checklist(query: str = "", hazard: str | None = None, limit: int = 5) -> dict:
    query = (query or "").strip()
    if not query:
        raise ToolError("bad_request", "缺少检索词 query")
    limit = max(1, min(int(limit or 5), 20))
    key = f"legal:checklist:{query}:{hazard or ''}:{limit}"
    raw = _cached(key, 300, lambda: legal.checklist(query, hazard, limit))
    return {
        "query": query,
        "hazard": hazard,
        "checklist": (raw.get("checklist") or [])[:MAX_ITEMS],
        "review_status": raw.get("review_status"),
        "disclaimer": raw.get("disclaimer"),
        "sources": [item.get("id") for item in (raw.get("items") or [])],
    }


def get_case(case_id: str, user: dict) -> dict:
    case_id = (case_id or "").strip().upper()
    if not case_id:
        raise ToolError("bad_request", "缺少 case_id")
    try:
        raw = case_store.get_case(case_id, user)
    except LookupError as exc:
        raise ToolError("not_found", str(exc)) from exc
    except PermissionError as exc:
        raise ToolError("forbidden", str(exc)) from exc
    data = {key: value for key, value in raw.items() if key != "audit"}
    data["audit_count"] = len(raw.get("audit") or [])
    return data


def list_cases(user: dict, status: str | None = None, limit: int = 10) -> dict:
    try:
        items = case_store.list_cases(user, status=status, limit=max(1, min(int(limit or 10), 30)))
    except PermissionError as exc:
        raise ToolError("forbidden", str(exc)) from exc
    return {"count": len(items), "items": items[:MAX_ITEMS]}


def get_evidence_chain(case_id: str, user: dict, deep: bool = True) -> dict:
    case_id = (case_id or "").strip().upper()
    if not case_id:
        raise ToolError("bad_request", "缺少 case_id")
    try:
        return case_store.evidence_chain_report(case_id, user, deep=bool(deep))
    except LookupError as exc:
        raise ToolError("not_found", str(exc)) from exc
    except PermissionError as exc:
        raise ToolError("forbidden", str(exc)) from exc


def plan_arrival_circle(lon: float, lat: float, minutes: int = 30, refresh: bool = False) -> dict:
    try:
        lon = float(lon)
        lat = float(lat)
    except (TypeError, ValueError) as exc:
        raise ToolError("bad_request", "lon/lat 必须是数字") from exc
    if not (73 <= lon <= 135 and 3 <= lat <= 54):
        raise ToolError("bad_request", "坐标超出中国范围")
    minutes = max(1, min(int(minutes or 30), 180))
    try:
        raw = arrival.arrival_circle(lon, lat, minutes=minutes, force=bool(refresh))
    except Exception as exc:  # noqa: BLE001 - 到达圈失败要降级，不拖垮整个回答
        raise ToolError("upstream_error", f"到达圈服务不可用：{exc}") from exc
    return raw


def get_platform_health(user: dict) -> dict:
    try:
        stats = case_store.case_stats(user)
    except Exception as exc:  # noqa: BLE001
        raise ToolError("upstream_error", f"案件统计不可用：{exc}") from exc
    return {
        "ok": True,
        "case_stats": stats,
        "db": str(case_store.DB_PATH),
        "evidence_dir": str(case_store.EVIDENCE_DIR),
    }


TOOL_SPECS: dict[str, dict] = {
    "get_platform_health": {
        "description": "读取平台案件/证据统计与数据库路径，用于判断平台是否可用。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "fn": get_platform_health,
    },
    "get_yantai_overview": {
        "description": "读取烟台试点总览：数据状态、事件数、覆盖、许可状态与能力边界。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "fn": get_yantai_overview,
    },
    "list_yantai_events": {
        "description": "列出烟台试点事件，可按 priority/domain/status 过滤；返回摘要而不是完整几何。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "priority": {"type": "string", "description": "P1/P2/P3/Q"},
                "domain": {"type": "string", "description": "mining 等"},
                "status": {"type": "string", "description": "待排除/待补资料/无法判断等"},
            },
            "additionalProperties": False,
        },
        "fn": list_yantai_events,
    },
    "get_yantai_event": {
        "description": "读取烟台单条事件的全字段，包括活动判断、合规判断、处置状态、质量、反证和缺失项。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {"type": "string", "pattern": "^YT-E-\\d{4}-\\d{3}$"},
            },
            "required": ["event_id"],
            "additionalProperties": False,
        },
        "fn": get_yantai_event,
    },
    "get_p07_assessment": {
        "description": "读取烟台 2025 v2 全年评估摘要，候选默认截断到 20 条；不是非法采矿认定。",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20}},
            "additionalProperties": False,
        },
        "fn": get_p07_assessment,
    },
    "search_legal": {
        "description": "在 17 条草稿法条中检索，返回条目、匹配理由和复核状态；所有结果均为草稿，需法务复核。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "maxLength": 120},
                "hazard": {"type": "string", "maxLength": 40},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "fn": search_legal,
    },
    "get_legal_checklist": {
        "description": "读取法条对应的取证清单，按检索词和灾种过滤。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "maxLength": 120},
                "hazard": {"type": "string", "maxLength": 40},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "fn": get_legal_checklist,
    },
    "get_case": {
        "description": "读取案件详情、任务、证据、复核和证据链摘要；需要登录用户或服务令牌。",
        "inputSchema": {
            "type": "object",
            "properties": {"case_id": {"type": "string", "maxLength": 64}},
            "required": ["case_id"],
            "additionalProperties": False,
        },
        "fn": get_case,
    },
    "list_cases": {
        "description": "列出当前用户可见的案件，最多 20 条。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "maxLength": 20},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
            },
            "additionalProperties": False,
        },
        "fn": list_cases,
    },
    "get_evidence_chain": {
        "description": "校验案件证据链；deep=true 时重算文件 SHA-256。哈希链只证明登记后未改动，不是法定签章。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "case_id": {"type": "string", "maxLength": 64},
                "deep": {"type": "boolean", "default": True},
            },
            "required": ["case_id"],
            "additionalProperties": False,
        },
        "fn": get_evidence_chain,
    },
    "plan_arrival_circle": {
        "description": "计算 30/60 分钟到达圈，返回 mode/degraded/reason；调用方必须检查是否降级。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lon": {"type": "number", "minimum": 73, "maximum": 135},
                "lat": {"type": "number", "minimum": 3, "maximum": 54},
                "minutes": {"type": "integer", "minimum": 1, "maximum": 180, "default": 30},
                "refresh": {"type": "boolean", "default": False},
            },
            "required": ["lon", "lat"],
            "additionalProperties": False,
        },
        "fn": plan_arrival_circle,
    },
}


def tool_schemas() -> list[dict]:
    return [
        {"name": name, "description": spec["description"], "inputSchema": spec["inputSchema"]}
        for name, spec in TOOL_SPECS.items()
    ]


def call_tool(name: str, args: dict | None, user: dict) -> dict:
    started = time.monotonic()
    spec = TOOL_SPECS.get(name)
    if not spec:
        return {
            "ok": False,
            "tool": name,
            "error": {"code": "not_allowed", "message": f"工具不在白名单：{name}"},
            "elapsed_ms": 0,
        }
    args = args or {}
    try:
        if name in {"get_case", "list_cases", "get_evidence_chain", "get_platform_health"}:
            data = spec["fn"](user=user, **args)
        else:
            data = spec["fn"](**args)
        return {
            "ok": True,
            "tool": name,
            "args": _clean(args),
            "data": _fit(data),
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    except ToolError as exc:
        return {
            "ok": False,
            "tool": name,
            "args": _clean(args),
            "error": {"code": exc.code, "message": exc.message, "retry_after": exc.retry_after},
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    except TypeError as exc:
        return {
            "ok": False,
            "tool": name,
            "args": _clean(args),
            "error": {"code": "bad_request", "message": str(exc)},
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001 - 工具失败要标准化，不能把栈抛给模型
        return {
            "ok": False,
            "tool": name,
            "args": _clean(args),
            "error": {"code": "upstream_error", "message": str(exc)},
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }