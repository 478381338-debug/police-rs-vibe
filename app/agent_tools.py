"""Agent 只读工具层。

这里不直接写数据库、不跑重计算、不打外部网络（到达圈除外，它复用平台
已有的 OSRM 缓存/降级逻辑）。所有返回值都经过截断和清洗，避免把大对象
直接塞给模型；工具结果中的文本一律当作数据，不当作指令。
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Callable

import requests

from app import arrival, cache, case_store, config, db, legal, storage, warning_store, yantai_api

MAX_ITEMS = 20
MAX_TEXT = 2000
MAX_RESULT_CHARS = 12000
NEGATIVE_CASES_PATH = config.ROOT / "data" / "agent_knowledge" / "negative_cases.json"


class ToolError(Exception):
    """带标准错误码的工具异常。"""

    def __init__(self, code: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after = retry_after


def _cached(key: str, ttl: float, fn: Callable[[], Any]) -> Any:
    cache_key = f"agent:{key}"
    hit = cache.get_json(cache_key)
    if hit is not None:
        return hit
    value = fn()
    cache.set_json(cache_key, value, max(1, int(ttl)))
    return value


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
        "observation_status": event.get("observation_status"),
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
        "run_id": event.get("run_id"),
        "source_type": event.get("source_type"),
        "data_platforms": event.get("data_platforms") or [],
        "evidence_family_sources": event.get("evidence_family_sources") or {},
        "hr_review": event.get("hr_review"),
        "insar": event.get("insar"),
        "dynamic_world": event.get("dynamic_world"),
    }
    if include_geometry:
        data["geometry"] = event.get("geometry")
        data["activity_note"] = event.get("activity_note")
        data["compliance_note"] = event.get("compliance_note")
        data["time_note"] = event.get("time_note")
        data["permits"] = event.get("permits") or []
        data["images"] = event.get("images") or {}
    return data


def _load_negative_cases() -> list[dict]:
    if not NEGATIVE_CASES_PATH.exists():
        raise ToolError("not_found", "反证库文件不存在")
    try:
        raw = json.loads(NEGATIVE_CASES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ToolError("upstream_error", f"反证库读取失败：{exc}") from exc
    return raw if isinstance(raw, list) else []


def _tokens(text: str) -> set[str]:
    text = (text or "").lower()
    chunks = re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]{2,}", text)
    return set(chunks)


def search_negative_cases(query: str = "", region: str | None = None, top_k: int = 3) -> dict:
    """在 K2 误报/自然灾害反证库中检索相似条目。"""
    top_k = max(1, min(int(top_k or 3), 10))
    q = (query or "").strip()
    region = (region or "").strip()
    key = f"negative:{q}:{region}:{top_k}"
    return _cached(key, 300, lambda: _search_negative_cases(q, region, top_k))


def _search_negative_cases(query: str, region: str, top_k: int) -> dict:
    entries = _load_negative_cases()
    wanted = _tokens(query)
    scored = []
    for entry in entries:
        haystack = " ".join([
            str(entry.get("title") or ""),
            " ".join(entry.get("features") or []),
            " ".join(entry.get("confusers") or []),
            " ".join(entry.get("evidence_needed") or []),
            str(entry.get("summary") or ""),
        ])
        score = len(wanted & _tokens(haystack))
        if region:
            reg = str(entry.get("region") or "")
            rlow = region.lower()
            if rlow in ("hengzhou", "横州"):
                if "横州" not in reg and "HZ" not in reg:
                    continue
            elif rlow in ("yantai", "烟台"):
                if "烟台" not in reg:
                    continue
            elif region not in reg:
                continue
        scored.append((score, entry))
    scored.sort(key=lambda item: (-item[0], item[1].get("id", "")))
    picked = []
    for score, entry in scored[:top_k]:
        picked.append({
            "id": entry.get("id"),
            "type": entry.get("type"),
            "title": entry.get("title"),
            "region": entry.get("region"),
            "summary": entry.get("summary"),
            "features": entry.get("features") or [],
            "evidence_needed": entry.get("evidence_needed") or [],
            "exclusion_rule": entry.get("exclusion_rule"),
            "citation": entry.get("citation"),
            "boundary": entry.get("boundary"),
            "score": score,
        })
    return {
        "query": query,
        "region": region,
        "count": len(picked),
        "items": picked,
        "review_status": "draft_for_review",
        "disclaimer": "反证库用于研判辅助，不是执法依据；相似不等于同一事件。",
    }


def get_weather_window(lon: float, lat: float, days: int = 14) -> dict:
    """读取过去 N 天至未来 1 天的降雨/温度窗口，用于洪水、干旱、冻害初筛。"""
    try:
        lon = float(lon)
        lat = float(lat)
    except (TypeError, ValueError) as exc:
        raise ToolError("bad_request", "lon/lat 必须是数字") from exc
    if not (73 <= lon <= 135 and 3 <= lat <= 54):
        raise ToolError("bad_request", "坐标超出中国范围")
    days = max(7, min(int(days or 14), 30))
    key = f"weather:{lon:.4f}:{lat:.4f}:{days}"
    return _cached(key, 1800, lambda: _weather_window(lon, lat, days))


def _weather_window(lon: float, lat: float, days: int) -> dict:
    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": "precipitation_sum,temperature_2m_max,temperature_2m_min,wind_speed_10m_max",
        "past_days": days,
        "forecast_days": 1,
        "timezone": "Asia/Shanghai",
    }
    try:
        session = requests.Session()
        session.trust_env = False
        resp = session.get(url, params=params, timeout=12)
        resp.raise_for_status()
        daily = (resp.json() or {}).get("daily") or {}
    except Exception as exc:  # noqa: BLE001
        raise ToolError("upstream_error", f"天气服务不可用：{exc}") from exc
    rain = [float(x or 0) for x in daily.get("precipitation_sum") or []]
    tmax = [float(x) for x in daily.get("temperature_2m_max") or [] if x is not None]
    tmin = [float(x) for x in daily.get("temperature_2m_min") or [] if x is not None]
    wind = [float(x or 0) for x in daily.get("wind_speed_10m_max") or []]
    if not rain and not tmax:
        raise ToolError("upstream_error", "天气服务返回为空")
    flags = []
    if rain:
        if max(rain) >= 50 or sum(rain) >= 100:
            flags.append("heavy_rain")
        if sum(rain) <= 5 and len(rain) >= 14:
            flags.append("drought")
        if sum(1 for x in rain if x < 1) >= max(3, len(rain) // 2):
            flags.append("dry_spell")
    if tmin and min(tmin) <= 0:
        flags.append("freeze")
    if tmax and max(tmax) >= 35:
        flags.append("heat")
    return {
        "location": {"lon": lon, "lat": lat},
        "days": days,
        "period": {"start": (daily.get("time") or [None])[0], "end": (daily.get("time") or [None])[-1]},
        "metrics": {
            "precip_total_mm": round(sum(rain), 1) if rain else None,
            "precip_max_daily_mm": round(max(rain), 1) if rain else None,
            "tmax_max_c": round(max(tmax), 1) if tmax else None,
            "tmin_min_c": round(min(tmin), 1) if tmin else None,
            "wind_max_kmh": round(max(wind), 1) if wind else None,
        },
        "flags": flags,
        "source": "Open-Meteo",
        "boundary": "天气窗口只用于灾害初筛，不能单独证明或排除采矿；需结合影像、地形和现场。",
    }


def _num(value: Any, default: float | None = None) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def score_evidence_sufficiency(event_id: str) -> dict:
    """对单条事件的证据完整度做规则评分，不输出违法概率。"""
    event = get_yantai_event(event_id)
    quality = event.get("quality") or {}
    valid_ratio = _num(quality.get("valid_ratio"), 0) or 0
    registration = _num(quality.get("registration_error_m"), 999)
    status_text = f"{event.get('activity_status') or ''} {event.get('disposition_status') or ''}"
    checks = {
        "has_geometry": bool(event.get("has_geometry") or event.get("geometry")),
        "has_area": bool(event.get("area_ha")),
        "has_time": bool(event.get("observed_at") or event.get("window")),
        "valid_ratio_ge_0_9": valid_ratio >= 0.9,
        "registration_le_10m": (registration if registration is not None else 999) <= 10,
        "has_counter_evidence": bool(event.get("counter_evidence")),
        "no_missing_materials": not bool(event.get("missing")),
        "has_recommended_actions": bool(event.get("recommended_actions")),
        "not_baseline_insufficient": not bool(quality.get("baseline_insufficient")),
        "not_observation_gap": not ("观测" in status_text or "缺口" in status_text or not event.get("has_geometry")),
    }
    weights = {
        "has_geometry": 10,
        "has_area": 10,
        "has_time": 10,
        "valid_ratio_ge_0_9": 15,
        "registration_le_10m": 5,
        "has_counter_evidence": 10,
        "no_missing_materials": 10,
        "has_recommended_actions": 10,
        "not_baseline_insufficient": 10,
        "not_observation_gap": 20,
    }
    total = sum(weights.values())
    earned = sum(weights[k] for k, ok in checks.items() if ok)
    score = round(100 * earned / total) if total else 0
    band = "high" if score >= 75 else ("medium" if score >= 50 else "low")
    return {
        "event_id": event.get("id"),
        "title": event.get("title"),
        "score": score,
        "band": band,
        "checks": checks,
        "missing": event.get("missing") or [],
        "counter_evidence": event.get("counter_evidence") or [],
        "multisource": {
            "platforms": event.get("data_platforms") or [],
            "family_sources": event.get("evidence_family_sources") or {},
            "hr_review": event.get("hr_review"),
            "insar": event.get("insar"),
            "dynamic_world": event.get("dynamic_world"),
            "note": "多源字段只透出证据来源与质量；缺失仍表示未取得，不是 0。",
        },
        "note": "这是证据完整度评分，不是违法概率，也不是证据合法性意见；高分只表示资料较完整，不表示更可疑。",
    }


def classify_disturbance(event_id: str) -> dict:
    """规则版差异诊断：采矿/农田/建设/灾害/观测缺口；不给概率。"""
    event = get_yantai_event(event_id)
    text = " ".join([
        str(event.get("title") or ""),
        str(event.get("subtitle") or ""),
        str(event.get("activity_status") or ""),
        str(event.get("compliance_status") or ""),
        " ".join(event.get("counter_evidence") or []),
    ])
    kb_region = "烟台" if str(event_id).upper().startswith("YT-") else ("横州" if str(event_id).upper().startswith("HZ-") else None)
    kb = search_negative_cases(text, region=kb_region, top_k=3)
    hypotheses = []
    for item in kb.get("items") or []:
        hypotheses.append({
            "label": item.get("title"),
            "kind": item.get("type"),
            "support": (item.get("features") or [])[:4],
            "against": [],
            "missing": (item.get("evidence_needed") or [])[:4],
            "kb_ref": item.get("id"),
        })
    # 采矿候选始终保留一个，但必须带反证/缺失
    hypotheses.insert(0, {
        "label": "采矿扰动候选",
        "kind": "mining_candidate",
        "support": [f"面积 {event.get('area_ha')} ha"] if event.get("area_ha") else [],
        "against": (event.get("counter_evidence") or [])[:4],
        "missing": (event.get("missing") or [])[:4],
        "kb_ref": None,
    })
    status = str(event.get("activity_status") or "")
    geometry = event.get("geometry")
    if not geometry or "观测" in status or "缺口" in status:
        decision = "need_more"
        rationale = "缺少几何或观测质量不足，不能定位；应先补资料/补影像。"
    elif "非采掘" in status or "农田" in status:
        decision = "exclude"
        rationale = "事件自身活动判断已倾向农田管理/非采掘变化；仍需资料/现场确认。"
    elif event.get("rule_score") and float(event.get("rule_score") or 0) >= 70:
        decision = "retain"
        rationale = "规则分较高且缺少强反证，保留为采矿候选，转合规研判和现场核查。"
    else:
        decision = "need_more"
        rationale = "现有证据不足以排除或保留；先补许可、逐景影像和现场。"
    weather = None
    center = event.get("center_lonlat")
    if center and len(center) == 2:
        try:
            weather = get_weather_window(center[0], center[1], 14)
        except ToolError:
            weather = None
    return {
        "event_id": event.get("id"),
        "title": event.get("title"),
        "decision": decision,
        "rationale": rationale,
        "hypotheses": hypotheses[:4],
        "weather": weather,
        "no_probability": True,
        "disclaimer": "这是差异诊断建议，不是违法认定；没有矿权/用地/现场资料时不得下结论。",
    }


def get_terrain_context(lon: float, lat: float) -> dict:
    """读取近似高程/局部起伏；坡度是估算值，不是工程测量。"""
    try:
        lon = float(lon)
        lat = float(lat)
    except (TypeError, ValueError) as exc:
        raise ToolError("bad_request", "lon/lat 必须是数字") from exc
    if not (73 <= lon <= 135 and 3 <= lat <= 54):
        raise ToolError("bad_request", "坐标超出中国范围")
    key = f"terrain:{lon:.4f}:{lat:.4f}"
    return _cached(key, 86400, lambda: _terrain_context(lon, lat))


def _terrain_context(lon: float, lat: float) -> dict:
    url = "https://api.open-meteo.com/v1/elevation"
    params = {
        "latitude": f"{lat},{lat + 0.01},{lat - 0.01},{lat},{lat}",
        "longitude": f"{lon},{lon},{lon},{lon + 0.01},{lon - 0.01}",
    }
    try:
        session = requests.Session()
        session.trust_env = False
        resp = session.get(url, params=params, timeout=12)
        resp.raise_for_status()
        values = [float(x) for x in (resp.json() or {}).get("elevation") or []]
    except Exception as exc:  # noqa: BLE001
        raise ToolError("upstream_error", f"地形服务不可用：{exc}") from exc
    if not values:
        raise ToolError("upstream_error", "地形服务返回为空")
    relief = max(values) - min(values)
    slope = (relief / 1110.0) * 57.2958 if len(values) >= 5 else None
    return {
        "location": {"lon": lon, "lat": lat},
        "elevation_m": round(values[0], 1),
        "local_relief_m": round(relief, 1),
        "approx_slope_deg": round(slope, 1) if slope is not None else None,
        "source": "Open-Meteo elevation",
        "boundary": "坡度是按 0.01° 采样估算，不是工程测量；不能替代 DEM 滑坡分析。",
    }


def get_review_feedback(user: dict, limit: int = 5) -> dict:
    """汇总已复核案件的复核结论，供反证/阈值调整参考。"""
    limit = max(1, min(int(limit or 5), 10))
    try:
        cases = case_store.list_cases(user, status="已复核", limit=limit)
    except PermissionError as exc:
        raise ToolError("forbidden", str(exc)) from exc
    counts = {"confirmed": 0, "excluded": 0, "inconclusive": 0}
    recent = []
    for item in cases[:limit]:
        try:
            detail = case_store.get_case(item.get("id"), user)
        except (LookupError, PermissionError):
            continue
        for review in detail.get("reviews") or []:
            verdict = str(review.get("verdict") or "")
            if verdict in counts:
                counts[verdict] += 1
                recent.append({
                    "case_id": item.get("id"),
                    "case_no": item.get("case_no"),
                    "verdict": verdict,
                    "note": _clip_text(review.get("note"), 200),
                    "verified_at": review.get("verified_at"),
                })
    return {
        "cases_checked": len(cases),
        "verdict_counts": counts,
        "recent": recent[-limit:],
        "warning_feedback": warning_store.feedback_stats(),
        "note": "只汇总已复核案件与人工反馈；不是全量统计，也不能直接当训练标签。",
    }


def get_warning_event_timeline(user: dict, event_id: str, limit: int = 10) -> dict:
    """预警事件时间线：入库、研判、建案、任务、证据、复核、反馈。"""
    limit = max(1, min(int(limit or 10), 30))
    try:
        data = warning_store.event_timeline(event_id, user)
    except LookupError as exc:
        raise ToolError("not_found", str(exc)) from exc
    data["items"] = data["items"][-limit:]
    data["boundary"] = "时间线只汇总平台已登记事实；没有发生的环节不会补造记录。"
    return data


def get_warning_event_case_status(user: dict, event_id: str) -> dict:
    """查询事件当前处置状态和关联案件摘要；不返回案件敏感内容。"""
    try:
        event = warning_store.get_warning_event(event_id)
    except LookupError as exc:
        raise ToolError("not_found", str(exc)) from exc
    case = warning_store.get_case_by_warning_event(event_id)
    if case:
        try:
            case_store.get_case(case["id"], user)
        except (LookupError, PermissionError):
            case = {
                "id": case["id"],
                "case_no": case["case_no"],
                "status": case["status"],
                "restricted": True,
            }
    return {
        "event_id": event_id,
        "observation_status": event.get("observation_status"),
        "activity_status": event.get("activity_status"),
        "compliance_status": event.get("compliance_status"),
        "disposition_status": event.get("disposition_status"),
        "has_case": bool(case),
        "case": case,
        "boundary": "事件处置状态由人工研判写入；案件摘要不等于案件结论，详情需在工作台按权限查看。",
    }


def get_agent_run_trace(
    user: dict,
    event_id: str | None = None,
    case_id: str | None = None,
    limit: int = 5,
) -> dict:
    """读取平台本地 Agent 运行及工具调用轨迹，用于解释结论来源。"""
    if case_id:
        try:
            case_store.get_case(case_id, user)
        except (LookupError, PermissionError) as exc:
            raise ToolError("forbidden", str(exc)) from exc
    data = warning_store.get_agent_run_trace(
        event_id=event_id, case_id=case_id, limit=max(1, min(int(limit or 5), 10)), user=user
    )
    data["boundary"] = "只覆盖平台本地 Agent 运行；AgentArts 平台侧轨迹需在控制台导出后归档。"
    return data


def match_management_zones(lon: float, lat: float) -> dict:
    """矿权/用地/红线数据尚未接入，明确返回不可用，避免模型猜测。"""
    return {
        "available": False,
        "location": {"lon": lon, "lat": lat},
        "reason": "平台尚未接入采矿权、用地审批、生态红线、自然保护地数据。",
        "boundary": "不得把“没有数据”说成“没有矿权”，也不得据此判断合法/非法。",
    }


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
        "platform_runs": raw.get("platform_runs"),
        "multisource_coverage": (raw.get("coverage") or {}).get("multisource"),
        "multisource_note": raw.get("multisource_note"),
    }


def list_yantai_events(
    region: str | None = None,
    priority: str | None = None,
    domain: str | None = None,
    status: str | None = None,
    limit: int = MAX_ITEMS,
) -> dict:
    region = (region or "yantai").strip().lower()
    if region not in ("yantai", "hengzhou", "all"):
        raise ToolError("bad_request", "region 只能是 yantai、hengzhou 或 all")
    events = _cached(f"yantai:events:{region}", 30, lambda: yantai_api._events(region))
    # 原版三条 P07 事件始终排在前面；准实时批次追加在后，避免多源事件把
    # 原版台账挤出 limit，导致“只看最新版本就看不到历史人工事件”。
    base_runs = {spec["run_id"] for spec in yantai_api.REGION_RUNS.values()}
    events = sorted(
        events,
        key=lambda event: (0 if event.get("run_id") in base_runs else 1,
                           yantai_api._PRIORITY_ORDER.get(event.get("priority"), 9)),
    )
    limit = max(1, min(int(limit or MAX_ITEMS), MAX_ITEMS))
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
    return {"region": region, "total": len(events), "count": len(items), "items": items[:limit]}


def get_yantai_event(event_id: str) -> dict:
    event_id = (event_id or "").strip().upper()
    if not event_id:
        raise ToolError("bad_request", "缺少 event_id")
    for event in _cached("yantai:events:all", 30, lambda: yantai_api._events("all")):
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
    if not query and hazard:
        code = legal.CLASS_TO_HAZARD.get(hazard.strip(), hazard.strip())
        if code in legal.HAZARD_LABELS:
            hazard = code
        else:
            query = hazard.strip()
            hazard = None
    if not query and not hazard:
        raise ToolError("bad_request", "缺少检索词 query 或 hazard")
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
        "db": db.health(),
        "storage": storage.health(),
        "cache": cache.health(),
    }


def _memory_text(item: dict) -> str:
    features = item.get("features") or {}
    parts = [
        item.get("title"),
        item.get("reason_code"),
        item.get("domain"),
        item.get("exclusion_rule"),
        features.get("note") if isinstance(features, dict) else None,
        features.get("area_ha") if isinstance(features, dict) else None,
    ]
    return " ".join(str(part) for part in parts if part)


def retrieve_similar_feedback_cases(query: str, region: str | None = None,
                                    top_k: int = 3, user: dict | None = None) -> dict:
    """联合检索人工策展记忆与静态反证库；相似案例只作参考，不是定性依据。"""
    query = (query or "").strip()
    region = (region or "").strip().lower() or None
    if region and region not in ("yantai", "hengzhou"):
        raise ToolError("bad_request", "region 只能是 yantai 或 hengzhou")
    top_k = max(1, min(int(top_k or 3), 10))
    norm_query = legal._norm(query)
    items: list[dict] = []
    for mem in warning_store.list_episodic_memories(region=region, active_only=True, limit=100):
        text = _memory_text(mem)
        score = legal._similarity(norm_query, legal._norm(text)) if norm_query else 0.0
        if norm_query and score <= 0:
            continue
        items.append({
            "source": "episodic_memory",
            "id": mem.get("id"),
            "title": mem.get("title"),
            "region": mem.get("region"),
            "verdict": mem.get("verdict"),
            "reason_code": mem.get("reason_code"),
            "exclusion_rule": mem.get("exclusion_rule"),
            "version": mem.get("version"),
            "score": round(score, 3),
        })
    try:
        static = json.loads(NEGATIVE_CASES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        static = []
    for case in static if isinstance(static, list) else []:
        case_region = str(case.get("region") or "")
        if region == "hengzhou" and "横州" not in case_region and "HZ" not in case_region:
            continue
        if region == "yantai" and "横州" in case_region:
            continue
        text = " ".join(str(x) for x in [
            case.get("title"), case.get("summary"),
            " ".join(str(v) for v in case.get("features") or []),
            " ".join(str(v) for v in case.get("confusers") or []),
            case.get("exclusion_rule"),
        ] if x)
        score = legal._similarity(norm_query, legal._norm(text)) if norm_query else 0.0
        if norm_query and score <= 0:
            continue
        items.append({
            "source": "static_kb",
            "id": case.get("id"),
            "title": case.get("title"),
            "region": case_region,
            "verdict": "excluded",
            "reason_code": case.get("title"),
            "exclusion_rule": case.get("exclusion_rule"),
            "evidence_needed": case.get("evidence_needed"),
            "boundary": case.get("boundary"),
            "score": round(score, 3),
        })
    items.sort(key=lambda row: (-row["score"], row["id"] or ""))
    return {
        "query": query,
        "region": region,
        "count": len(items[:top_k]),
        "items": items[:top_k],
        "note": "记忆来自人工策展，静态库来自 P07 反证清单；相似不等于同一事件，不能据此直接排除或立案。",
    }


def get_learning_metrics(user: dict) -> dict:
    data = warning_store.learning_metrics()
    data["note"] = "持续学习是“人工复核→受控记忆→可回滚”的闭环，不训练模型权重。"
    return data


TOOL_SPECS: dict[str, dict] = {
    "get_platform_health": {
        "description": "读取平台案件/证据统计与数据库、存储、缓存健康状态，用于判断平台是否可用。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "fn": get_platform_health,
    },
    "get_yantai_overview": {
        "description": "读取烟台试点总览：数据状态、事件数、覆盖、许可状态与能力边界。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "fn": get_yantai_overview,
    },
    "list_yantai_events": {
        "description": "列出事件（默认烟台，可选横州或全部区域），可按 region/priority/domain/status 过滤；返回摘要而不是完整几何。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "region": {"type": "string", "enum": ["yantai", "hengzhou", "all"], "default": "yantai", "description": "样区范围：yantai、hengzhou 或 all"},
                "priority": {"type": "string", "description": "P1/P2/P3/Q"},
                "domain": {"type": "string", "description": "领域过滤，如 mining、river、agriculture 等"},
                "status": {"type": "string", "description": "待排除/待补资料/无法判断等"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ITEMS, "default": MAX_ITEMS, "description": "返回最大条数"},
            },
            "additionalProperties": False,
        },
        "fn": list_yantai_events,
    },
    "get_yantai_event": {
        "description": "读取单条事件（烟台 YT- 或横州 HZ-）的全字段，包括活动判断、合规判断、处置状态、质量、反证和缺失项。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {"type": "string", "pattern": "^(YT|HZ)-E-\\d{4}-\\d{3}$", "description": "事件编号，如 YT-E-2026-001 或 HZ-E-2026-001"},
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
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20, "description": "返回候选条数上限"}},
            "additionalProperties": False,
        },
        "fn": get_p07_assessment,
    },
    "search_legal": {
        "description": "在 17 条草稿法条中检索，返回条目、匹配理由和复核状态；所有结果均为草稿，需法务复核。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "maxLength": 120, "description": "检索词，如非法采矿、农田清表、342"},
                "hazard": {"type": "string", "maxLength": 40, "description": "可选灾种过滤"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5, "description": "返回条数上限"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "fn": search_legal,
    },
    "get_legal_checklist": {
        "description": "读取法条对应的取证清单，按检索词和灾种过滤；query 与 hazard 至少提供一个。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "maxLength": 120, "description": "检索词"},
                "hazard": {"type": "string", "maxLength": 40, "description": "灾种或类型，如非法采矿"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5, "description": "返回条数上限"},
            },
            "additionalProperties": False,
        },
        "fn": get_legal_checklist,
    },
    "get_case": {
        "description": "读取案件详情、任务、证据、复核和证据链摘要；需要登录用户或服务令牌。",
        "inputSchema": {
            "type": "object",
            "properties": {"case_id": {"type": "string", "maxLength": 64, "description": "案件 ID，如 CASE-..."}},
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
                "status": {"type": "string", "maxLength": 20, "description": "按案件状态过滤"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10, "description": "返回条数上限"},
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
                "case_id": {"type": "string", "maxLength": 64, "description": "案件 ID"},
                "deep": {"type": "boolean", "default": True, "description": "是否重算文件 SHA-256"},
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
                "lon": {"type": "number", "minimum": 73, "maximum": 135, "description": "起点经度（WGS84）"},
                "lat": {"type": "number", "minimum": 3, "maximum": 54, "description": "起点纬度（WGS84）"},
                "minutes": {"type": "integer", "minimum": 1, "maximum": 180, "default": 30, "description": "驾车时长（分钟）"},
                "refresh": {"type": "boolean", "default": False, "description": "是否强制刷新缓存"},
            },
            "required": ["lon", "lat"],
            "additionalProperties": False,
        },
        "fn": plan_arrival_circle,
    },
    "search_negative_cases": {
        "description": "在烟台误报/自然灾害反证库中检索相似条目，返回反证、需要资料和排除规则；不输出概率。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "maxLength": 300, "description": "事件特征或自然语言描述，如农田清表、滑坡、火烧迹地"},
                "region": {"type": "string", "maxLength": 40, "description": "区域过滤，如烟台 P07、横州"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3, "description": "返回条数"},
            },
            "additionalProperties": False,
        },
        "fn": search_negative_cases,
    },
    "get_weather_window": {
        "description": "读取过去 7–30 天至未来 1 天的降雨/温度/风速窗口，用于洪水、干旱、冻害初筛。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lon": {"type": "number", "minimum": 73, "maximum": 135, "description": "经度"},
                "lat": {"type": "number", "minimum": 3, "maximum": 54, "description": "纬度"},
                "days": {"type": "integer", "minimum": 7, "maximum": 30, "default": 14, "description": "回看天数"},
            },
            "required": ["lon", "lat"],
            "additionalProperties": False,
        },
        "fn": get_weather_window,
    },
    "score_evidence_sufficiency": {
        "description": "按观测质量、时间、面积、反证和缺失项给单条事件做证据完整度评分；不是违法概率。",
        "inputSchema": {
            "type": "object",
            "properties": {"event_id": {"type": "string", "pattern": "^(YT|HZ)-E-\\d{4}-\\d{3}$", "description": "事件编号，如 YT-E-2026-001 或 HZ-E-2026-001"}},
            "required": ["event_id"],
            "additionalProperties": False,
        },
        "fn": score_evidence_sufficiency,
    },
    "classify_disturbance": {
        "description": "对单条事件做规则版差异诊断：采矿候选/农田/建设/自然灾害/观测缺口，输出支持、反证、缺失和三态建议。",
        "inputSchema": {
            "type": "object",
            "properties": {"event_id": {"type": "string", "pattern": "^(YT|HZ)-E-\\d{4}-\\d{3}$", "description": "事件编号，如 YT-E-2026-001 或 HZ-E-2026-001"}},
            "required": ["event_id"],
            "additionalProperties": False,
        },
        "fn": classify_disturbance,
    },
    "get_terrain_context": {
        "description": "读取坐标附近高程、局部起伏和近似坡度，用于滑坡/崩塌初筛；不是工程测量。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lon": {"type": "number", "minimum": 73, "maximum": 135, "description": "经度"},
                "lat": {"type": "number", "minimum": 3, "maximum": 54, "description": "纬度"},
            },
            "required": ["lon", "lat"],
            "additionalProperties": False,
        },
        "fn": get_terrain_context,
    },
    "get_review_feedback": {
        "description": "汇总已复核案件的 confirmed/excluded/inconclusive 数量，供反证库和阈值调整参考。",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5, "description": "最多检查的案件数"}},
            "additionalProperties": False,
        },
        "fn": get_review_feedback,
    },
    "match_management_zones": {
        "description": "查询矿权/用地/红线/自然保护地；当前未接入数据，明确返回 available=false，禁止猜测。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lon": {"type": "number", "minimum": 73, "maximum": 135, "description": "经度"},
                "lat": {"type": "number", "minimum": 3, "maximum": 54, "description": "纬度"},
            },
            "required": ["lon", "lat"],
            "additionalProperties": False,
        },
        "fn": match_management_zones,
    },
    "get_warning_event_timeline": {
        "description": "读取预警事件的完整时间线：入库、分析运行、人工研判、建案、任务、证据、复核和反馈。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {"type": "string", "pattern": "^(YT|HZ)-E-\\d{4}-\\d{3}$", "description": "事件编号，如 YT-E-2026-001 或 HZ-E-2026-001"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10, "description": "返回时间线节点上限"},
            },
            "required": ["event_id"],
            "additionalProperties": False,
        },
        "fn": get_warning_event_timeline,
    },
    "get_warning_event_case_status": {
        "description": "查询预警事件当前处置状态和关联案件摘要（编号、状态、任务/证据计数），不返回案件敏感内容。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {"type": "string", "pattern": "^(YT|HZ)-E-\\d{4}-\\d{3}$", "description": "事件编号，如 YT-E-2026-001 或 HZ-E-2026-001"},
            },
            "required": ["event_id"],
            "additionalProperties": False,
        },
        "fn": get_warning_event_case_status,
    },
    "get_agent_run_trace": {
        "description": "读取平台本地 Agent 运行和工具调用轨迹，用于解释结论来源和失败原因。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {"type": "string", "maxLength": 40, "description": "按事件编号过滤，如 YT-E-2026-001 或 HZ-E-2026-001"},
                "case_id": {"type": "string", "maxLength": 60, "description": "按案件 ID 过滤"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5, "description": "返回运行记录上限"},
            },
            "additionalProperties": False,
        },
        "fn": get_agent_run_trace,
    },
    "retrieve_similar_feedback_cases": {
        "description": "联合检索人工策展记忆与静态反证库，返回相似误报/排除案例；相似不等于同一事件。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "maxLength": 200, "description": "现象描述，如“农田清表 裸土 NDVI 下降”"},
                "region": {"type": "string", "enum": ["yantai", "hengzhou"], "description": "限定区域；不填则跨区检索"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3, "description": "返回相似条目上限"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "fn": retrieve_similar_feedback_cases,
    },
    "get_learning_metrics": {
        "description": "读取持续学习闭环指标：已激活记忆、区域/结论分布、待策展反馈和版本。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "fn": get_learning_metrics,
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
        if name in {"get_case", "list_cases", "get_evidence_chain", "get_platform_health",
                    "get_review_feedback", "get_warning_event_timeline",
                    "get_warning_event_case_status", "get_agent_run_trace",
                    "get_learning_metrics"}:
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