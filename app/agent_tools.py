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

from app import arrival, cache, case_store, config, db, legal, storage, warning_store, yantai_api, yantai_release

MAX_ITEMS = 20
MAX_TEXT = 2000
MAX_RESULT_CHARS = 12000
# 与 agent_api._EVENT_RE 保持同一事件号口径：手工样区 + 12 月多源 NRT/河道/GEE 事件。
EVENT_ID_PATTERN = (
    r"^(?:(?:YT|HZ)-E-\d{4}-\d{3}"
    r"|RIV-[A-Z]{2,8}-\d{8}-\d{3,6}"
    r"|NRT-\d{8}-[A-Z]{2,12}-\d{3}"
    r"|GEE-[A-Z]-[A-Za-z0-9]{2,16}-\d{3,6}"
    r"|YT-(?:NRT|CAND|EV)-[A-Za-z0-9-]{4,24})$"
)
NEGATIVE_CASES_PATH = config.ROOT / "data" / "agent_knowledge" / "negative_cases.json"


class ToolError(Exception):
    """带标准错误码的工具异常。"""

    def __init__(self, code: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after = retry_after


def _om_get(url: str, params: dict, timeout: int = 8) -> dict:
    """共享长连接会话请求 Open-Meteo，减少重复 TLS 握手耗时。"""
    global _OM_SESSION
    session = _OM_SESSION
    if session is None:
        session = requests.Session()
        session.trust_env = False
        _OM_SESSION = session
    resp = session.get(url, params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json() or {}


_OM_SESSION: requests.Session | None = None


def _disk_cached(cache_name: str, ttl: float, fn: Callable[[], Any]) -> Any:
    """进程内缓存 + 磁盘 TTL 缓存（供天气/地形等跨重启稳定的外部只读接口）。"""
    hit = cache.get_json(f"agent:{cache_name}")
    if hit is not None:
        return hit
    path = config.DATA / "cache" / f"agent_{re.sub(r'[^A-Za-z0-9_.-]+', '_', cache_name)}.json"
    try:
        if path.is_file() and (time.time() - path.stat().st_mtime) <= ttl:
            value = json.loads(path.read_text(encoding="utf-8"))
            cache.set_json(f"agent:{cache_name}", value, max(1, int(ttl)))
            return value
    except (OSError, ValueError):
        pass
    value = fn()
    cache.set_json(f"agent:{cache_name}", value, max(1, int(ttl)))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return value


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
    # Open-Meteo 气象格网分辨率 ~1–11 km，按 0.01°（~1.1 km）对齐以复用缓存。
    key = f"weather:{lon:.2f}:{lat:.2f}:{days}"
    return _disk_cached(key, 1800, lambda: _weather_window(lon, lat, days))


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
        daily = _om_get(url, params, timeout=8).get("daily") or {}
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
        "earned": earned,
        "total_weight": total,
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
    key = f"terrain:{lon:.3f}:{lat:.3f}"
    return _disk_cached(key, 86400, lambda: _terrain_context(lon, lat))


def _terrain_context(lon: float, lat: float) -> dict:
    url = "https://api.open-meteo.com/v1/elevation"
    params = {
        "latitude": f"{lat},{lat + 0.01},{lat - 0.01},{lat},{lat}",
        "longitude": f"{lon},{lon},{lon},{lon + 0.01},{lon - 0.01}",
    }
    try:
        values = [float(x) for x in _om_get(url, params, timeout=8).get("elevation") or []]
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


def match_management_zones(lon: float, lat: float, geometry_wgs84: dict | None = None) -> dict:
    """L8 即插即用：有激活台账时做真实空间比对，无数据时明确不可用。"""
    from mining_watch import layer_features

    layers = layer_features.active_layers()
    info = layers.get("L8_permits_boundary")
    location = {"lon": lon, "lat": lat, "has_geometry": bool(geometry_wgs84)}
    if not info:
        return {
            "available": False,
            "location": location,
            "reason": "平台尚未接入采矿权、用地审批、生态红线、自然保护地数据（L8 未激活）。",
            "boundary": "不得把“没有数据”说成“没有矿权”，也不得据此判断合法/非法。",
        }
    from pathlib import Path

    directory = Path(info["dir"])
    permits = []
    redlines = []
    for filename, bucket in (("mining_permits.geojson", permits),
                             ("river_redline.geojson", redlines)):
        path = directory / filename
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        bucket.extend(payload.get("features") or [])
    if not permits and not redlines:
        return {
            "available": False,
            "location": location,
            "slot_version": info.get("version"),
            "reason": "L8 已激活，但尚未导入采矿许可/河道蓝线多边形。",
            "boundary": "没有多边形不等于没有许可；不得据此判断合法/非法。",
        }

    manifest = info.get("manifest") or {}
    markers = [str(manifest.get("source") or "")]
    for feature in permits + redlines:
        props = feature.get("properties") or {}
        markers.extend(str(props.get(key) or "") for key in ("_source", "source", "dataset"))
    marker_text = " ".join(markers).lower()
    data_source = "synthetic_demo" if ("synthetic" in marker_text or "demo" in marker_text) else "official"

    target_geom = geometry_wgs84 or {"type": "Point", "coordinates": [lon, lat]}
    try:
        from shapely.geometry import shape

        target = shape(target_geom)
        if target.is_empty:
            raise ValueError("空几何")
    except Exception as exc:  # noqa: BLE001 - 非法几何要明确报错，不静默当点处理
        raise ToolError("bad_request", f"geometry_wgs84 不是合法 GeoJSON：{exc}") from exc

    base = {
        "available": True,
        "location": location,
        "slot_version": info.get("version"),
        "data_source": data_source,
        "target_type": target.geom_type,
        "permit_count": len(permits),
        "redline_count": len(redlines),
        "boundary": "辅助空间比对；权属与许可以自然资源/水利部门正式批件为准，不据此作合法性结论。",
    }

    if target.geom_type == "Point":
        hits = []
        for kind, features in (("mining_permit", permits), ("river_redline", redlines)):
            for feature in features:
                try:
                    polygon = shape(feature.get("geometry") or {})
                except Exception:  # noqa: BLE001 - 单条坏几何跳过，不影响其他条目
                    continue
                if not polygon.is_valid:
                    polygon = polygon.buffer(0)
                if polygon.covers(target):
                    props = feature.get("properties") or {}
                    hits.append({
                        "kind": kind,
                        "name": props.get("name") or props.get("permit_id") or props.get("river"),
                        "permit_no": props.get("permit_no"),
                        "valid_from": props.get("valid_from") or props.get("start_date"),
                        "valid_to": props.get("valid_to") or props.get("valid_until")
                                    or props.get("expire_date"),
                    })
        return {**base, "hits": hits,
                "inside_permit": any(hit["kind"] == "mining_permit" for hit in hits),
                "in_river_redline": any(hit["kind"] == "river_redline" for hit in hits),
                "overlap_ratio": None, "outside_area_m2": None,
                "max_encroach_dist_m": None}

    match = layer_features._permit_match(
        {"geometry": target_geom, "observed_at": None}, layers) or {}
    return {**base, **match}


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


def _scoped_events(region: str, scope: str, run_id: str) -> list[dict]:
    """按冻结样区/当前生效发布/全历史三种口径取事件，供列表与统计分列。"""
    if run_id:
        return yantai_api._events(region, run=run_id)
    if scope == "all":
        return yantai_api._events(region)
    base = yantai_api._events(region, run="base")
    if scope == "curated":
        return base
    active_run_id = (yantai_release.latest() or {}).get("active_run_id")
    if not active_run_id:
        return base
    active = yantai_api._events(region, run=active_run_id)
    seen = {str(event.get("id") or "") for event in base}
    return base + [event for event in active if str(event.get("id") or "") not in seen]


def list_yantai_events(
    region: str | None = None,
    priority: str | None = None,
    domain: str | None = None,
    status: str | None = None,
    limit: int = MAX_ITEMS,
    scope: str = "active",
    run_id: str | None = None,
) -> dict:
    region = (region or "yantai").strip().lower()
    if region not in ("yantai", "hengzhou", "all"):
        raise ToolError("bad_request", "region 只能是 yantai、hengzhou 或 all")
    scope = (scope or "active").strip().lower()
    if scope not in ("active", "curated", "all"):
        raise ToolError("bad_request", "scope 只能是 active、curated 或 all")
    explicit_run = (run_id or "").strip()
    active_run_id = (yantai_release.latest() or {}).get("active_run_id")
    used_scope = "run" if explicit_run else scope
    cache_run = explicit_run or (active_run_id if scope == "active" else "") or ""
    events = _cached(
        f"yantai:events:{region}:{used_scope}:{cache_run}", 30,
        lambda: _scoped_events(region, scope, explicit_run),
    )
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
    return {
        "region": region,
        "total": len(events),
        "count": len(items),
        "items": items[:limit],
        "scope": used_scope,
        "run_id": explicit_run or None,
        "active_run_id": active_run_id,
        "truncated": len(items) > limit,
        "boundary": (
            "curated=仅试点冻结人工样区事件；active=冻结样区 + 当前生效发布（准实时）；"
            "all=全部历史运行。两类事件只能分列展示，禁止混算统计口径。"
        ),
    }


_EVENT_INDEX_CACHE: tuple[float, dict[str, dict]] = (0.0, {})


_INSAR_CONTEXT_CACHE: tuple[float, dict] = (0.0, {})


def _insar_context() -> dict:
    """读取 InSAR 源运行 manifest 的基线/单位/轨道，避免把 LOS 年化速率当垂直沉降。"""
    global _INSAR_CONTEXT_CACHE

    from pathlib import Path

    now = time.monotonic()
    expires, cached = _INSAR_CONTEXT_CACHE
    if cached and now < expires:
        return cached
    base = Path(config.DATA) / "yantai_cdse"
    context: dict = {}
    if base.is_dir():
        for path in sorted(base.glob("*/manifest.json"), reverse=True):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            insar = data.get("insar") or {}
            if not (insar.get("baseline_days") or insar.get("unit")):
                continue
            context = {
                "run_id": data.get("run_id"),
                "unit": insar.get("unit"),
                "baseline_days": insar.get("baseline_days"),
                "orbit_direction": insar.get("orbit_direction"),
                "relative_orbit": insar.get("relative_orbit"),
                "reference_date": insar.get("reference_date"),
                "caveat": insar.get("caveat") or (
                    "单轨 LOS 位移，不是垂直沉降；不能单独证明地下开采，需结合许可、历史与现场。"),
            }
            break
    _INSAR_CONTEXT_CACHE = (now + 300.0, context)
    return context


def get_yantai_event(event_id: str) -> dict:
    global _EVENT_INDEX_CACHE
    event_id = (event_id or "").strip().upper()
    if not event_id:
        raise ToolError("bad_request", "缺少 event_id")
    cache_key = f"yantai:event:{event_id}"
    cached_one = cache.get_json(f"agent:{cache_key}")
    if isinstance(cached_one, dict):
        return cached_one
    now = time.monotonic()
    exp, by_id = _EVENT_INDEX_CACHE
    if now >= exp or not by_id:
        events = yantai_api._events("all")
        by_id = {str(ev.get("id", "")).upper(): ev for ev in events if ev.get("id")}
        _EVENT_INDEX_CACHE = (now + 30.0, by_id)
    event = by_id.get(event_id)
    if event is None:
        # 缓存可能刚更新，强制刷新一次再判 not_found
        events = yantai_api._events("all")
        by_id = {str(ev.get("id", "")).upper(): ev for ev in events if ev.get("id")}
        _EVENT_INDEX_CACHE = (time.monotonic() + 30.0, by_id)
        event = by_id.get(event_id)
    if event is not None:
        summary = _event_summary(event, include_geometry=True)
        if summary.get("insar"):
            summary["insar_context"] = _insar_context()
        cache.set_json(f"agent:{cache_key}", summary, 30)
        return summary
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
        "corpus_total": len(legal.entries()),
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


# ---------------------------------------------------------------- 多源槽位/发布
_LAYER_EXPECTED_FIELDS: dict[str, tuple[str, ...]] = {
    "L2_dynamic_lulc": ("dw_crops_p50", "dw_bare_p50", "dw_trees_p50"),
    "L3_alphaearth_emb": ("ae_cosine_dist", "ae_mine_similarity"),
    "L4_sar_insar": ("vel_mm_yr", "coherence"),
    "L5_terrain_dem": ("slope_deg", "tpi"),
    "L6_history_night": ("viirs", "hist_bare_years"),
    "L7_highres_verify": ("highres", "sensor_gsd_m"),
    "L8_permits_boundary": ("mining_permits", "river_redline"),
}


def _layer_payload(entry: dict | None) -> tuple[int | None, set[str]]:
    """读取槽位首个数据文件的条目数与字段集合；缺失返回 (None, set())。"""
    if not entry:
        return None, set()
    from pathlib import Path

    for name in entry.get("files") or []:
        if name in ("manifest.json", "checksums.sha256"):
            continue
        path = Path(entry["directory"]) / name
        if path.suffix.lower() not in (".json", ".geojson") or not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if name.endswith(".geojson") or (isinstance(data, dict) and data.get("type") == "FeatureCollection"):
            features = data.get("features") if isinstance(data, dict) else None
            props = [f.get("properties") or {} for f in (features or []) if isinstance(f, dict)]
            fields = {str(k) for p in props for k, v in p.items() if v is not None}
            return len(features or []), fields
        if isinstance(data, list):
            fields = {str(k) for item in data[:50] if isinstance(item, dict)
                      for k, v in item.items() if v is not None}
            return len(data), fields
        if isinstance(data, dict):
            for key in ("items", "by_id", "aois"):
                value = data.get(key)
                if isinstance(value, dict):
                    rows = [v for v in value.values() if isinstance(v, dict)]
                    fields = {str(k) for row in rows[:50] for k, v in row.items() if v is not None}
                    return len(value), fields
                if isinstance(value, list):
                    fields = {str(k) for row in value[:50] if isinstance(row, dict)
                              for k, v in row.items() if v is not None}
                    return len(value), fields
    return None, set()


def get_layer_slot_status(slot_id: str | None = None) -> dict:
    """读取 L1–L8 槽位版本、对象数与缺失字段；缺失表示未取得，不补 0。"""
    from app import yantai_layers

    slot_ids = list(yantai_layers.SLOT_IDS)
    requested = (slot_id or "").strip()
    if requested:
        if requested in slot_ids:
            slot_ids = [requested]
        elif re.fullmatch(r"L[1-8]", requested, re.IGNORECASE):
            matched = [sid for sid in slot_ids if sid.startswith(requested.upper() + "_")]
            if not matched:
                raise ToolError("bad_request", f"未知槽位：{requested}")
            slot_ids = matched
        else:
            raise ToolError("bad_request", "slot_id 只能是 L1–L8 或完整槽位名")

    slots = []
    for sid in slot_ids:
        status = yantai_layers.slot_status(sid)
        entry = yantai_layers.active_entry(sid)
        count, fields = _layer_payload(entry)
        expected = _LAYER_EXPECTED_FIELDS.get(sid, ())
        present = [name for name in expected if name in fields]
        missing = [name for name in expected if name not in fields]
        slots.append({
            "slot_id": sid,
            "label": status.get("label"),
            "status": status.get("status"),
            "status_label": status.get("status_label"),
            "active_version": status.get("active_version"),
            "data_date": status.get("data_date"),
            "object_count": count,
            "present_fields": present,
            "missing_fields": missing,
            "limitations": (status.get("limitations") or [])[:3],
            "warnings": (status.get("warnings") or [])[:3],
            "versions": (status.get("versions") or [])[:3],
        })
    active_count = sum(1 for item in slots if item["status"] == "active")
    return {
        "slot_count": len(slots),
        "active_count": active_count,
        "slots": slots,
        "snapshot": yantai_layers.snapshot(),
        "boundary": "槽位缺失/字段缺失表示未取得，不补 0；字段齐全不等于可用，仍需门禁校验。",
    }


def get_active_release_diff(run_id: str | None = None, prev_run_id: str | None = None) -> dict:
    """对比当前生效发布与上一版事件集：新增/消失/优先级升降；无历史时诚实标 has_prev=false。"""
    active_run_id = (yantai_release.latest() or {}).get("active_run_id")
    target = (run_id or active_run_id or "").strip()
    if not target:
        return {
            "has_release": False,
            "active_run_id": None,
            "has_prev": False,
            "note": "尚无已发布版本。",
        }
    try:
        current = yantai_release.get_release(target)
    except (LookupError, ValueError) as exc:
        raise ToolError("not_found", str(exc)) from exc
    releases = yantai_release.list_releases(50)
    ids = [item.get("run_id") for item in releases]
    previous_id = (prev_run_id or "").strip()
    if not previous_id and target in ids:
        index = ids.index(target)
        previous_id = ids[index + 1] if index + 1 < len(ids) else ""
    previous = None
    if previous_id:
        try:
            previous = yantai_release.get_release(previous_id)
        except (LookupError, ValueError):
            previous = None
    cur_items = ((current.get("events") or {}).get("items") or [])
    prev_items = ((previous or {}).get("events") or {}).get("items") or []
    cur_map = {str(item.get("id")): item for item in cur_items if item.get("id")}
    prev_map = {str(item.get("id")): item for item in prev_items if item.get("id")}
    added = [key for key in cur_map if key not in prev_map]
    removed = [key for key in prev_map if key not in cur_map]
    rank = {"P1": 3, "P2": 2, "P3": 1, "Q": 0}
    upgraded, downgraded = [], []
    for key in (set(cur_map) & set(prev_map)):
        before = rank.get(str(prev_map[key].get("priority") or "Q"), 0)
        after = rank.get(str(cur_map[key].get("priority") or "Q"), 0)
        if after > before:
            upgraded.append(key)
        elif after < before:
            downgraded.append(key)
    manifest = current.get("manifest") or {}
    return {
        "has_release": True,
        "run_id": target,
        "active_run_id": active_run_id,
        "is_active": target == active_run_id,
        "has_prev": previous is not None,
        "prev_run_id": previous_id or None,
        "event_count": len(cur_map),
        "prev_event_count": len(prev_map) if previous is not None else None,
        "added_count": len(added),
        "removed_count": len(removed),
        "upgraded_count": len(upgraded),
        "downgraded_count": len(downgraded),
        "added": sorted(added)[:20],
        "removed": sorted(removed)[:20],
        "upgraded": sorted(upgraded)[:20],
        "downgraded": sorted(downgraded)[:20],
        "slot_snapshot": manifest.get("slot_snapshot") or {},
        "gate": {"ok": (current.get("gate") or {}).get("ok"),
                 "errors": (current.get("gate") or {}).get("errors") or []},
        "checksums_ok": current.get("checksums_ok"),
        "boundary": "diff 只比较事件集合与优先级；新增事件是变化线索，不是违法认定。无历史版本时不做推断。",
    }


def list_river_candidates(target: str | None = None, limit: int = 20) -> dict:
    """读取河道三目标候选摘要、CFAR/HAND 约束与白名单状态；不返回几何。"""
    from collections import Counter

    from app import river_api
    from fastapi import HTTPException

    target = (target or "").strip().lower() or None
    limit = max(1, min(int(limit or 20), 50))
    try:
        payload = river_api.candidates(target=target, limit=limit)
    except HTTPException as exc:
        raise ToolError("bad_request", str(exc.detail)) from exc
    status = river_api.status()
    whitelist = river_api.whitelist()
    raw_items = payload.get("items") or []
    id_counts = Counter(str((feature.get("properties") or {}).get("id") or "")
                        for feature in raw_items)
    duplicate_ids = sorted(key for key, value in id_counts.items() if key and value > 1)
    corridor_sources: Counter = Counter()
    spectral_out: list[dict] = []
    zero_valid: list[dict] = []
    for feature in raw_items:
        props = feature.get("properties") or {}
        observation = props.get("observation") or {}
        source = props.get("corridor_source") or observation.get("corridor_source") or "unrecorded"
        corridor_sources[str(source)] += 1
        metrics = props.get("metrics") or {}
        for key, physical_limit in (("delta_ndvi", 2.0), ("delta_bsi", 2.0), ("delta_ndbi", 2.0)):
            value = metrics.get(key)
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if abs(number) > physical_limit:
                spectral_out.append({"id": props.get("id"), "field": key,
                                     "value": number, "limit": physical_limit})
        valid_ratio = observation.get("valid_ratio")
        area_ha = props.get("area_ha")
        try:
            valid_number = float(valid_ratio)
            area_number = float(area_ha)
        except (TypeError, ValueError):
            continue
        if valid_number <= 0 and area_number > 0:
            zero_valid.append({"id": props.get("id"), "valid_ratio": valid_number,
                               "area_ha": area_number})
    corridor = {
        "sources": dict(corridor_sources),
        "degraded": corridor_sources.get("aoi_bbox", 0) > 0,
        "unverified": corridor_sources.get("unrecorded", 0) > 0,
    }
    warnings: list[str] = []
    if duplicate_ids:
        warnings.append(
            f"候选存在 {len(duplicate_ids)} 个重复 ID（如 {duplicate_ids[0]}），"
            "已按唯一 ID 去重展示；统计口径需按唯一 ID 复核")
    if corridor["degraded"]:
        warnings.append(
            f"河道走廊退化为 AOI 矩形框（aoi_bbox {corridor_sources['aoi_bbox']} 条），"
            "边界不是河道走廊，需复核后再用于面积与优先级判断")
    elif corridor["unverified"]:
        warnings.append("候选未记录 corridor_source，无法确认走廊是否为退化矩形框")
    if spectral_out:
        first = spectral_out[0]
        warnings.append(
            f"{len(spectral_out)} 条候选光谱指标越界（{first['id']} {first['field']}={first['value']}，"
            f"物理上限 ±{first['limit']}），禁止参与排序与处置分级")
    if zero_valid:
        first = zero_valid[0]
        warnings.append(
            f"{first['id']} 有效像元比例 {first['valid_ratio']} 但面积 {first['area_ha']} ha，"
            "属无效观测与面积矛盾，禁止给出处置等级")
    items = []
    seen_ids = set()
    for feature in raw_items:
        props = feature.get("properties") or {}
        candidate_id = props.get("id")
        if candidate_id in seen_ids:
            continue
        seen_ids.add(candidate_id)
        observation = props.get("observation") or {}
        compliance = props.get("compliance") or {}
        items.append({
            "id": props.get("id"),
            "target": props.get("target"),
            "subtype": props.get("subtype"),
            "tier": props.get("tier"),
            "area_ha": props.get("area_ha"),
            "center_lonlat": props.get("center_lonlat"),
            "observed_at": props.get("observed_at"),
            "rank_score": props.get("rank_score"),
            "observation_status": observation.get("observation_status"),
            "valid_ratio": observation.get("valid_ratio"),
            "compliance_status": compliance.get("status"),
        })
    return {
        "status": payload.get("status"),
        "run_id": payload.get("run_id") or status.get("run_id"),
        "as_of": payload.get("as_of") or status.get("as_of"),
        "count": payload.get("count"),
        "raw_count": len(raw_items),
        "unique_count": len(seen_ids),
        "duplicate_ids": duplicate_ids[:20],
        "duplicate_pairs": sum(value - 1 for value in id_counts.values() if value > 1),
        "counts": payload.get("counts") or status.get("counts"),
        "items": items,
        "corridor": corridor,
        "warnings": warnings,
        "constraints": {
            "cfar_pfa": 1e-4,
            "hand_max_m": 5.0,
            "note": "SAR 水面 CFAR 按 Pfa=1e-4；HAND≤5 m 用于低滩涂约束，无 HAND 时不强加。",
        },
        "whitelist": {
            "status": whitelist.get("status"),
            "count": whitelist.get("count"),
            "note": whitelist.get("note"),
        },
        "coverage_note": status.get("coverage_note"),
        "boundary": "候选是物理活动线索；rank_score 是未校准证据排序分，不是违法概率；合规需许可红线与现场核查。",
    }


def _harmonic_gate_status() -> dict:
    """Stage 2 谐波验收：递归发现报告 + 披露 dev 聚合降幅与 holdout 基线。

    原来的实现只看 `yantai_stage2/<dir>/report/report.json`，而实际报告在
    `<dir>/<date>/report/report.json`，于是磁盘有 39 份报告时仍返回 not_run，
    与 `MS04` 的审计要求直接矛盾（方案 2 第 3 步）。
    """
    from pathlib import Path

    base = Path(config.DATA) / "yantai_stage2"
    reports: list[dict] = []
    if base.is_dir():
        for path in sorted(base.rglob("report/report.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            relative = path.relative_to(base)
            parts = relative.parts
            # 两种目录布局：<date>/report/report.json 与
            # <run>/<date>/report/report.json；不能把 "report" 当日期。
            if len(parts) >= 4:
                run_dir, date = parts[0], parts[1]
            else:
                run_dir, date = parts[0], parts[0]
            checks = data.get("checks") or {}
            failed = [key for key, value in checks.items()
                      if isinstance(value, dict) and value.get("pass") is False]
            reports.append({
                "dir": run_dir,
                "date": date,
                "generated_at": data.get("generated_at"),
                "passed": not failed,
                "failed_checks": failed,
                "baseline_total": (data.get("baseline") or {}).get("total_count"),
            })

    aggregate: dict | None = None
    aggregate_path = base / "dev_nogate_aggregate" / "aggregate.json"
    if aggregate_path.is_file():
        try:
            raw = json.loads(aggregate_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        metrics = ((raw.get("metrics") or {}).get("net_area") or {})
        mean_drop = metrics.get("mean")
        target = 0.60
        aggregate = {
            "source": "dev_nogate_aggregate/aggregate.json",
            "dates": raw.get("dates") or [],
            "mean_net_area_drop": mean_drop,
            "min_net_area_drop": metrics.get("min"),
            "max_net_area_drop": metrics.get("max"),
            "target": target,
            "target_met": (mean_drop is not None and float(mean_drop) >= target),
            "worst": raw.get("worst") or {},
        }

    holdout_reports = [item for item in reports if "holdout" in item["dir"]]
    holdout_dirs = sorted({item["dir"] for item in holdout_reports})
    gate_holdouts = [item for item in holdout_reports if "nogate" in item["dir"]]
    holdout_baseline_zero = bool(gate_holdouts) and all(
        int(item.get("baseline_total") or 0) == 0 for item in gate_holdouts)
    holdout = {
        "dirs": holdout_dirs,
        "gate_dirs": sorted({item["dir"] for item in gate_holdouts}),
        "reports": len(holdout_reports),
        "baseline_zero": holdout_baseline_zero,
        "note": ("holdout_nogate 基线候选为 0，无法计算下降比例，不得当成已验证"
                 if holdout_baseline_zero else "holdout 基线可用"),
    }

    if not reports:
        return {"status": "not_run", "dates": [], "failing_checks": {},
                "reports": 0, "aggregate": aggregate, "holdout": holdout,
                "note": "尚无 Stage 2 验收报告；生产 NRT 默认回退 same_date_baseline。"}

    relevant = [item for item in reports
                if item["dir"].startswith(("dev_", "_dev_", "_nogate_", "holdout"))]
    failing = {
        f"{item['dir']}/{item['date']}": item["failed_checks"]
        for item in relevant if not item["passed"]
    }
    if aggregate is not None and not aggregate["target_met"]:
        status = "dev_only_below_target"
        note = (
            f"Stage 2 仅完成 dev 对照：dev_nogate_aggregate 平均净面积降幅 "
            f"{float(aggregate['mean_net_area_drop']):.2%}，未达到 "
            f"{aggregate['target']:.0%} 压降目标；holdout 基线为 0，无法计算下降比例。"
            "不得表述为已验证通过；生产 NRT 保持回退 same_date_baseline。")
    elif holdout_baseline_zero:
        status = "dev_only_below_target"
        note = ("Stage 2 仅有 dev 结果，holdout 基线为 0，无法计算下降比例；"
                "不得表述为已验证通过。")
    elif failing:
        status = "pending_tuning"
        note = ("谐波基线尚未通过 A/B 验收，生产 NRT 应保持 "
                "POLICE_YANTAI_DISABLE_HARMONIC=1 并回退 same_date_baseline。")
    else:
        status = "passed"
        note = "谐波基线已通过现有验收项。"
    return {
        "status": status,
        "dates": sorted({item["date"] for item in reports if item["date"]}),
        "reports": len(reports),
        "failing_checks": failing,
        "aggregate": aggregate,
        "holdout": holdout,
        "note": note,
    }


def get_model_gate_status() -> dict:
    """读取样本阶段门禁与 Stage 2 谐波验收状态；M0 明确禁止训练监督模型。"""
    from pathlib import Path
    from mining_watch import model_stage

    labels = Path(config.ROOT) / "data" / "yantai_samples" / "verified_labels.csv"
    report = model_stage.stage_report(labels)
    stage = report.get("stage")
    boundary_by_stage = {
        model_stage.M0: "M0 只允许物理机理与规则排序，严禁训练监督模型、严禁宣称准确率/F1；任何阶段都不输出违法概率。",
        model_stage.M1: ("M1 仅允许收缩原型与强 L2 正则逻辑回归及分层 Spatial Block CV（整 AOI 留出、每折正负兼备；未校准排序分，仅用于排序与难负样本压制）；"
                         "严禁黑盒分类、严禁宣称全市准确率/F1 或违法概率；已知点回顾性 AP 不得当作泛化能力，"
                         "out_of_known_sites AP 与 60 点位盲测是晋级前的必报项。"),
        model_stage.M2: "M2 与七族物理规则双轨并跑；严禁输出违法概率或替代人工现场复核。",
    }
    return {
        "sample_file": labels.relative_to(config.ROOT).as_posix() if labels.is_relative_to(config.ROOT) else labels.as_posix(),
        "stage": stage,
        "label": report.get("label"),
        "counts": report.get("counts"),
        "m2_gate": report.get("m2_gate"),
        "label_schema": report.get("label_schema"),
        "warnings": report.get("warnings"),
        "allowed_models": report.get("allowed_models"),
        "supervised_training_allowed": stage != model_stage.M0,
        "red_line": report.get("red_line"),
        "harmonic_gate": _harmonic_gate_status(),
        "boundary": boundary_by_stage.get(stage, boundary_by_stage[model_stage.M0]),
    }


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
        "description": "列出事件（默认烟台，可选横州或全部区域），默认 active=冻结样区+当前生效发布；可按 region/priority/domain/status 过滤。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "region": {"type": "string", "enum": ["yantai", "hengzhou", "all"], "default": "yantai", "description": "样区范围：yantai、hengzhou 或 all"},
                "priority": {"type": "string", "description": "P1/P2/P3/Q"},
                "domain": {"type": "string", "description": "领域过滤，如 mining、river、agriculture 等"},
                "status": {"type": "string", "description": "待排除/待补资料/无法判断等"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ITEMS, "default": MAX_ITEMS, "description": "返回最大条数"},
                "scope": {"type": "string", "enum": ["active", "curated", "all"], "default": "active", "description": "curated=冻结样区；active=冻结样区+当前生效发布；all=全历史"},
                "run_id": {"type": "string", "maxLength": 64, "description": "显式按某次运行过滤，优先级高于 scope"},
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
                "event_id": {"type": "string", "pattern": EVENT_ID_PATTERN, "description": "事件编号，如 YT-E-2026-001、RIV-ENC-20261203-0116 或 NRT-20261201-QIXIA-002"},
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
            "properties": {"event_id": {"type": "string", "pattern": EVENT_ID_PATTERN, "description": "事件编号，如 YT-E-2026-001、RIV-ENC-20261203-0116 或 NRT-20261201-QIXIA-002"}},
            "required": ["event_id"],
            "additionalProperties": False,
        },
        "fn": score_evidence_sufficiency,
    },
    "classify_disturbance": {
        "description": "对单条事件做规则版差异诊断：采矿候选/农田/建设/自然灾害/观测缺口，输出支持、反证、缺失和三态建议。",
        "inputSchema": {
            "type": "object",
            "properties": {"event_id": {"type": "string", "pattern": EVENT_ID_PATTERN, "description": "事件编号，如 YT-E-2026-001、RIV-ENC-20261203-0116 或 NRT-20261201-QIXIA-002"}},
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
        "description": "查询矿权/用地/红线/自然保护地（L8）：无激活台账时返回 available=false；有台账时做点/多边形空间比对。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lon": {"type": "number", "minimum": 73, "maximum": 135, "description": "经度"},
                "lat": {"type": "number", "minimum": 3, "maximum": 54, "description": "纬度"},
                "geometry_wgs84": {"type": "object", "description": "可选 GeoJSON 多边形；不传则按点查询"},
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
                "event_id": {"type": "string", "pattern": EVENT_ID_PATTERN, "description": "事件编号，如 YT-E-2026-001、RIV-ENC-20261203-0116 或 NRT-20261201-QIXIA-002"},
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
                "event_id": {"type": "string", "pattern": EVENT_ID_PATTERN, "description": "事件编号，如 YT-E-2026-001、RIV-ENC-20261203-0116 或 NRT-20261201-QIXIA-002"},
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
    "get_layer_slot_status": {
        "description": "读取 L1–L8 多源槽位的活跃版本、数据日期、对象数与缺失字段；缺失表示未取得，不补 0。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string", "maxLength": 32, "description": "可选：L1–L8 或完整槽位名，如 L5_terrain_dem"},
            },
            "additionalProperties": False,
        },
        "fn": get_layer_slot_status,
    },
    "get_active_release_diff": {
        "description": "对比当前生效发布与上一版的事件集合：新增/消失/优先级升降、槽位快照与门禁；无历史时标 has_prev=false。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string", "maxLength": 64, "description": "默认当前 active_run_id"},
                "prev_run_id": {"type": "string", "maxLength": 64, "description": "默认按发布时间取上一版"},
            },
            "additionalProperties": False,
        },
        "fn": get_active_release_diff,
    },
    "list_river_candidates": {
        "description": "读取河道三目标（采砂船/堆砂/侵占）候选摘要、CFAR/HAND 约束与白名单状态；不返回几何。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": ["sand", "encroach", "water_anomaly"], "description": "目标类型；不填返回全部"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20, "description": "返回条数上限"},
            },
            "additionalProperties": False,
        },
        "fn": list_river_candidates,
    },
    "get_model_gate_status": {
        "description": "读取样本阶段 M0/M1/M2、三层标签 schema、允许动作、M2 硬门禁逐条条件（总数/现地/独立片区正样本/盲测/时空留出）与 Stage 2 谐波验收状态。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "fn": get_model_gate_status,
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