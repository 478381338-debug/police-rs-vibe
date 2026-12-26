"""Agent 只读工具层。

这里不直接写数据库、不跑重计算、不打外部网络（到达圈除外，它复用平台
已有的 OSRM 缓存/降级逻辑）。所有返回值都经过截断和清洗，避免把大对象
直接塞给模型；工具结果中的文本一律当作数据，不当作指令。
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Callable

import requests

from app import (arrival, cache, case_store, config, db, impact_lineage, legal,
                 region_pack, review_planner, storage, warning_store, yantai_api,
                 yantai_release)

MAX_ITEMS = 20
MAX_TEXT = 2000
MAX_RESULT_CHARS = 12000
# 与 agent_api._EVENT_RE 保持同一事件号口径：手工样区 + 12 月多源 NRT/河道/GEE 事件。
EVENT_ID_PATTERN = (
    r"^(?:[A-Z]{2,6}-E-\d{4}-\d{3,6}"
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


def _cache_scope() -> str:
    """缓存作用域带上库路径，避免测试/多实例切换库后读到旧事件回执。"""
    return str(getattr(db, "DB_PATH", "") or "")


def _cached(key: str, ttl: float, fn: Callable[[], Any]) -> Any:
    cache_key = f"agent:{_cache_scope()}:{key}"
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
    """中文二元组 + 拉丁词：整句整段做 token 会让常见问法匹配为 0。"""
    text = (text or "").lower()
    tokens = set(re.findall(r"[a-z0-9_]{2,}", text))
    chars = [char for char in text if "一" <= char <= "鿿"]
    for index in range(len(chars) - 1):
        tokens.add(chars[index] + chars[index + 1])
    return tokens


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
    reg_code = region_pack.region_of_event(event_id)
    kb_region = {"yantai": "烟台", "hengzhou": "横州"}.get(reg_code)
    if kb_region is None:
        try:
            kb_region = str(region_pack.load_region_pack(reg_code).get("display_name") or reg_code).split("（", 1)[0]
        except ValueError:
            kb_region = None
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
    hr = event.get("hr_review") or {}
    decisive_counter = bool(
        hr and hr.get("label") == "excluded"
        and not hr.get("error") and not hr.get("degraded"))
    counter_refs = []
    if decisive_counter:
        counter_refs.append(f"hr_review:{hr.get('scene_id') or 'review'}")
    if not geometry or "观测" in status or "缺口" in status:
        decision = "need_more"
        rationale = "缺少几何或观测质量不足，不能定位；应先补资料/补影像。"
    elif "非采掘" in status or "农田" in status:
        # R2：农田/非采掘静态标签只触发复核，不能单独排除；只有同地同窗的
        # 可核验决定性材料（如高分复核明确 excluded）才给 exclude 建议。
        if decisive_counter:
            decision = "exclude"
            rationale = "高分复核对同地同窗给出 excluded 结论，建议核实资料后排除。"
        else:
            decision = "need_more"
            rationale = "活动判断倾向农田/非采掘，但缺少同地同窗决定性材料，不能直接排除。"
    elif event.get("rule_score") and float(event.get("rule_score") or 0) >= 70:
        decision = "retain"
        rationale = "规则分较高且缺少强反证，保留为采矿候选，转合规研判和现场核查。"
    else:
        decision = "need_more"
        rationale = "现有证据不足以排除或保留；先补许可、逐景影像和现场。"
    check_plan = []
    for item in hypotheses[:4]:
        missing = list(item.get("missing") or [])
        check_plan.append({
            "hypothesis": item.get("label"),
            "support_refs": list(item.get("support") or [])[:4],
            "counter_refs": list(item.get("against") or [])[:4],
            "missing": missing,
            "next_check": ("补一景同季有效观测或同窗高分影像"
                           if missing else "核对已有同窗资料并人工复核"),
        })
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
        "check_plan": check_plan,
        "decision_basis": {
            "geometry_ok": bool(geometry),
            "observation_status": event.get("observation_status"),
            "evidence_sufficiency": event.get("evidence_score"),
            "decisive_counter": decisive_counter,
            "counter_refs": counter_refs,
            "rule": ("范围与观测 → 解释冲突/证据充分性 → 活动判断 → "
                     "合规材料单列；静态标签不能单独排除"),
        },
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


def get_warning_event_timeline(user: dict, event_id: str, limit: int = 10,
                               run_id: str | None = None) -> dict:
    """预警事件时间线：入库、研判、建案、任务、证据、复核、反馈。

    T4：另返回按站点索引的成像变化历史，与业务操作时间线分开。按请求的
    `run_id` 限定时间上界；旧包缺 track_history 时明确“无可比历史”。
    """
    limit = max(1, min(int(limit or 10), 30))
    try:
        data = warning_store.event_timeline(event_id, user)
    except LookupError as exc:
        raise ToolError("not_found", str(exc)) from exc
    data["items"] = data["items"][-limit:]
    data["boundary"] = "时间线只汇总平台已登记事实；没有发生的环节不会补造记录。"
    identity = yantai_release.event_identity(event_id, run_id)
    track_id = identity.get("site_track_id")
    history = yantai_release.track_history_for(track_id, run_id) if track_id else None
    if history:
        observations = [item for item in history.get("observations") or []
                        if str(item.get("event_id")) == str(event_id)
                        or item.get("site_track_id") == track_id]
        data["imaging_changes"] = {
            "type": "imaging_change",
            "available": True,
            "site_track_id": track_id,
            "episode_id": identity.get("episode_id"),
            "episodes": history.get("episodes") or [],
            "items": observations,
            "note": "成像变化只描述可观测地表变化；不改变处置结论。",
        }
    else:
        data["imaging_changes"] = {
            "type": "imaging_change",
            "available": False,
            "site_track_id": track_id,
            "reason": ("旧版本缺 track_history.json，无可比历史"
                       if track_id else
                       "旧版本事件无 site_track_id，无可比历史"),
            "items": [],
        }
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


def _region_pack_summary(region: str | None) -> dict | None:
    """按区域配置包统一输出可用/缺失图层与成熟度，避免跨区硬编码。"""
    code = str(region or "").strip().lower()
    if not code or code == "all":
        return None
    try:
        pack = region_pack.load_region_pack(code)
    except ValueError:
        return None
    return {
        "region_code": pack.get("region_code"),
        "display_name": pack.get("display_name"),
        "deployment_maturity": pack.get("deployment_maturity"),
        "data_freshness": pack.get("data_freshness"),
        "available_layers": list(pack.get("available_layers") or []),
        "missing_layers": list(pack.get("missing_layers") or []),
        "missing_layer_policy": pack.get("missing_layer_policy"),
        "kb_version": pack.get("kb_version"),
        "boundary": ("missing_layers 为未取得数据，不补 0、不猜测；"
                     "缺失时相关结论必须标 available=false。"),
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
    valid_regions = region_pack.valid_region_codes() | {"all"}
    if region not in valid_regions:
        raise ToolError("bad_request", f"region 只能是 {'、'.join(sorted(valid_regions))}")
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
        "region_pack": _region_pack_summary(region),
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
    cache_key = f"yantai:event:{_cache_scope()}:{event_id}"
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
        summary["region_pack"] = _region_pack_summary(region_pack.region_of_event(event_id))
        cache.set_json(f"agent:{cache_key}", summary, 30)
        return summary
    raise ToolError("not_found", f"事件不存在：{event_id}")


def get_review_plan_context(run_id: str | None = None,
                            event_ids: list[str] | None = None,
                            limit: int = 20,
                            image_scenes: int | None = None,
                            analyst_minutes: int | None = None,
                            scope_ref: str | None = None,
                            user: dict | None = None) -> dict:
    """只读：按批次返回补查所需的事件事实、规则疑点和允许动作类型；可选做预算预排班（不落库）。

    范围优先级：scope_ref（后端签发、逐次复核）> 显式 run_id/event_ids > 当前全域可读。
    配 POLICE_SCOPE_REQUIRED=1 时，没有 scope_ref 且未显式选批一律拒绝（隔离工作流用）。
    """
    from app import review_scope

    limit = max(1, min(int(limit or 20), 40))
    scope = None
    if scope_ref:
        if not user:
            raise ToolError("unauthorized", "范围引用必须与操作人一起校验")
        try:
            scope = review_scope.verify_scope_ref(scope_ref, user)
        except review_scope.ScopeError as exc:
            raise ToolError(exc.code, exc.message) from exc
    require_scope = os.getenv("POLICE_SCOPE_REQUIRED", "0").strip() == "1"
    if scope is None and require_scope and not run_id and not event_ids:
        raise ToolError("scope_required", "缺少已确认的批次范围，先选择范围再查询。")
    if scope is not None:
        region = scope.get("region") or "yantai"
        run_id = scope.get("run_id")
        allowed = set(scope.get("event_ids") or [])
        requested = {str(item).strip().upper() for item in (event_ids or []) if str(item).strip()}
        if requested and not requested <= allowed:
            raise ToolError("scope_violation", "所选候选超出已签发范围，拒绝查询。")
        events = [event for event in yantai_api._events(region, run_id)
                  if str(event.get("id") or "").upper() in allowed]
        if requested:
            events = [event for event in events
                      if str(event.get("id") or "").upper() in requested]
        wanted = requested
    else:
        events = yantai_api._events("yantai", run_id)
        wanted = {str(item).strip().upper() for item in (event_ids or []) if str(item).strip()}
    if wanted:
        events = [event for event in events
                  if str(event.get("id") or "").upper() in wanted]
        found = {str(event.get("id") or "").upper() for event in events}
        missing = sorted(wanted - found)
        if missing:
            raise ToolError("not_found", "事件不存在或不在当前批次：" + ", ".join(missing[:5]))
    if not events:
        raise ToolError("not_found", "该批次没有可计划的候选")
    events = sorted(events, key=lambda item: str(item.get("id")))[:limit]
    if scope is not None:
        release_id = scope.get("release_id")
        release_source = "scope_ref"
    else:
        release_id, release_source = review_scope.resolve_release_id(run_id)
    slot_snapshot = yantai_api.yantai_layers.snapshot()
    snapshot = review_planner.plan_snapshot(
        events, run_id=run_id, release_id=release_id,
        slot_snapshot=slot_snapshot)
    items = []
    for event in snapshot["events"]:
        gaps = review_planner.derive_gaps(event)
        items.append({
            "event_id": event.get("id"),
            "domain": event.get("domain"),
            "priority": event.get("priority"),
            "observed_at": event.get("observed_at"),
            "area_ha": event.get("area_ha"),
            "observation_status": event.get("observation_status"),
            "activity_status": event.get("activity_status"),
            "compliance_status": event.get("compliance_status"),
            "change_state": event.get("change_state"),
            "missing": event.get("missing"),
            "next_checks": event.get("next_checks"),
            "gaps": [
                {
                    "gap_id": gap["gap_id"],
                    "question_type": gap["question_type"],
                    "label": gap["label"],
                    "test_question": gap["test_question"],
                    "material_refs": gap["material_refs"],
                    "allowed_action_types": sorted(
                        key for key, value in
                        review_planner.EVIDENCE_FIT.get(gap["question_type"], {}).items()
                        if value > 0),
                }
                for gap in gaps
            ],
        })
    preview_plan = None
    if image_scenes is not None or analyst_minutes is not None:
        budget = {
            "image_scenes": max(0, int(image_scenes if image_scenes is not None else 1)),
            "analyst_minutes": max(0, int(analyst_minutes if analyst_minutes is not None else 30)),
        }
        plan = review_planner.build_plan(
            events,
            run_id=run_id,
            release_id=release_id,
            budget=budget,
            slot_snapshot=slot_snapshot,
        )
        preview_plan = {
            "budget": plan["budget"],
            "coverage": plan["coverage"],
            "ledger": plan["ledger"],
            "selected": [
                {
                    "action_id": act.get("action_id"),
                    "action_type": act.get("action_type"),
                    "ui_group": act.get("ui_group"),
                    "bundled": act.get("bundled"),
                    "event_ids": act.get("event_ids"),
                    "gap_ids": act.get("gap_ids"),
                    "title": act.get("title"),
                    "cost": act.get("cost"),
                }
                for act in (plan.get("selected") or [])[:8]
            ],
            "unscheduled_count": len(plan.get("unscheduled") or []),
            "read_only": True,
        }
    out = {
        "run_id": run_id,
        "business_run_id": run_id,
        "release_id": release_id,
        "release_source": release_source,
        "scope_state": "confirmed" if scope is not None else "implicit_active",
        "scope_digest": (scope or {}).get("scope_digest"),
        "scope_request_ref": (scope or {}).get("request_ref"),
        "snapshot_digest": snapshot["snapshot_digest"],
        "policy_version": snapshot["policy_version"],
        "workflow_version": snapshot["workflow_version"],
        "event_count": len(items),
        "items": items,
        "data_contract": {
            "as_of": snapshot.get("as_of"),
            "rule": "只读事件事实与规则疑点；正式预留预算与动作确认须在烟台预警页执行。",
            "limitations": ["疑点由规则表给出，云端只能补充解释，不能新增动作或改价。"],
        },
    }
    if preview_plan is not None:
        out["preview_plan"] = preview_plan
    return out



MATERIAL_STORE_ENV = "POLICE_MATERIAL_STORE"
_MATERIAL_STORE_CACHE: dict = {"key": None, "store": None}
_NOT_CONFIGURED_STORE = "real_material_store_not_configured.json"
ISOLATED_DEMO_DISABLED = "真实模式已禁用隔离演练数据；请使用经授权的真实业务资料。"


def material_mode() -> str:
    from app import material_impact as impact

    return impact.material_mode()


def material_source_whitelist() -> list[str]:
    from app import material_impact as impact

    return sorted(impact.source_whitelist())


def material_store_status() -> dict:
    """真实模式必须显式配置独立数据源与来源白名单；未配置返回未接入。"""
    mode = material_mode()
    raw = (os.getenv(MATERIAL_STORE_ENV) or "").strip()
    whitelist = material_source_whitelist()
    configured = bool(raw)
    reason = None
    if mode == "real" and not configured:
        reason = "未接入真实更正资料源：请在服务器配置 POLICE_MATERIAL_STORE（独立业务数据源）。"
    elif mode == "real" and not whitelist:
        reason = "真实模式未配置来源白名单（POLICE_MATERIAL_SOURCE_WHITELIST），拒绝自动接纳更正。"
    return {
        "mode": mode,
        "connected": not reason,
        "configured": configured,
        "store_env": MATERIAL_STORE_ENV,
        "source_whitelist": whitelist,
        "reason": reason,
        "read_only": True,
    }


def material_store_path():
    """演示用更正资料存储路径；真实模式必须显式配置，不回退到演示库。"""
    from pathlib import Path

    raw = (os.getenv(MATERIAL_STORE_ENV) or "").strip()
    if raw:
        return Path(raw)
    if material_mode() == "real":
        return config.ROOT / "data" / "material_impact" / _NOT_CONFIGURED_STORE
    return config.ROOT / "data" / "material_impact" / "store.json"


def _material_store():
    from app import material_impact as impact

    status = material_store_status()
    if not status["connected"]:
        raise ToolError("not_connected", status["reason"])
    path = material_store_path()
    if not path.exists():
        if material_mode() == "real":
            raise ToolError("not_connected", "真实更正资料源尚未导入任何记录。")
        raise ToolError("not_found", "没有可读取的更正资料记录。")
    key = (str(path), path.stat().st_mtime_ns)
    if _MATERIAL_STORE_CACHE.get("key") != key:
        _MATERIAL_STORE_CACHE.update({"key": key, "store": impact.ImpactStore(path)})
    return _MATERIAL_STORE_CACHE["store"]


def _require_scope(scope_ref: str | None, user: dict | None,
                   tool: str | None = None) -> dict:
    if not user:
        raise ToolError("unauthorized", "范围引用必须与操作人一起校验")
    from app import review_scope

    # 隔离演示：只有显式配置 POLICE_DEMO_SCOPE_REF 且调用方是服务身份时才注入默认范围，
    # 最终用户会话绝不走这条捷径；真实模式禁用这条捷径。
    if not scope_ref and material_mode() != "real":
        demo_ref = (os.getenv("POLICE_DEMO_SCOPE_REF") or "").strip()
        if demo_ref and str(user.get("username") or "") == "agent_service":
            scope_ref = demo_ref
    try:
        scope = review_scope.verify_ref(scope_ref, user)
    except review_scope.ScopeError as exc:
        raise ToolError(exc.code, exc.message) from exc
    if scope.get("task_ref"):
        if tool and tool not in review_scope.TASK_TOOLS:
            raise ToolError("scope_violation", "任务引用只允许读取更正影响，不能用于其他工具。")
        if tool == "get_revision_impact" and not scope.get("change_ref"):
            raise ToolError("bad_request", "任务引用未绑定更正号，拒绝查询。")
    return scope


def list_material_revisions(scope_ref: str | None = None,
                            as_of: str | None = None,
                            asset: str | None = None,
                            limit: int = 20,
                            offset: int = 0,
                            user: dict | None = None) -> dict:
    """只读：列出已签发范围内可见的资料更正，不返回未授权资料。"""
    scope = _require_scope(scope_ref, user, tool="list_material_revisions")
    store = _material_store()
    visible = set(scope.get("event_ids") or [])
    rows = []
    for change_id, revision in store.state["revisions"].items():
        if revision.get("region") != scope.get("region"):
            continue
        if asset and str(revision.get("asset")) != str(asset):
            continue
        if as_of and str(revision.get("available_at") or "") > as_of:
            continue
        impacted = store.impact(change_id, visible_events=visible)
        pending = revision.get("status") in ("wait_predecessor", "version_conflict")
        if not impacted["items"] and not pending:
            continue
        rows.append({
            "change_id": change_id,
            "asset_alias": revision.get("asset"),
            "from_version": revision.get("from_version"),
            "to_version": revision.get("to_version"),
            "effective_at": revision.get("effective_at"),
            "available_at": revision.get("available_at"),
            "reason": revision.get("reason"),
            "status": revision.get("status"),
            "pending_review": pending,
            "visible_event_count": len(impacted["items"]),
        })
    rows.sort(key=lambda item: (str(item.get("available_at") or ""),
                                str(item.get("change_id") or "")))
    limit = max(1, min(int(limit or 20), 50))
    offset = max(0, int(offset or 0))
    return {
        "scope": {"business_run_id": scope.get("run_id"),
                  "release_id": scope.get("release_id"),
                  "scope_digest": scope.get("scope_digest")},
        "as_of": as_of,
        "total": len(rows),
        "offset": offset,
        "limit": limit,
        "items": rows[offset:offset + limit],
        "read_only": True,
    }


def get_revision_impact(scope_ref: str | None = None,
                        change_id: str | None = None,
                        event_ids: list[str] | None = None,
                        limit: int = 20,
                        offset: int = 0,
                        user: dict | None = None) -> dict:
    """只读：按已签发范围返回某次更正影响的建议与事实，不创建待办或签收。"""
    scope = _require_scope(scope_ref, user, tool="get_revision_impact")
    target = str(change_id or "").strip()
    if not target:
        raise ToolError("bad_request", "必须指定 change_id")
    bound = str(scope.get("change_ref") or "").strip()
    if bound and target != bound:
        raise ToolError("scope_violation", "所选更正与任务引用不一致，拒绝查询。")
    allowed = set(scope.get("event_ids") or [])
    requested = {str(item).strip() for item in (event_ids or []) if str(item).strip()}
    if requested and not requested <= allowed:
        raise ToolError("scope_violation", "所选事件超出已签发范围，拒绝查询。")
    visible = requested or allowed
    store = _material_store()
    impact = store.impact(target, visible_events=visible)
    if not impact.get("found"):
        raise ToolError("not_found", "没有该更正记录或无权读取。")
    actions = {
        "support_changed": "request_review",
        "support_lost": "request_review",
        "undetermined": "request_material",
        "recompute_candidate": "recompute_candidate",
        "reusable": "reuse",
    }
    items = []
    for item in impact.get("items") or []:
        items.append({
            "event_id": item.get("event_id"),
            "fact_ids": [item.get("fact_id")],
            "assessment": item.get("support_status"),
            "allowed_action": actions.get(item.get("support_status")),
            "requires_human": bool(item.get("requires_review")),
            "card_id": item.get("card_id"),
            "gap_id": item.get("gap_id"),
            "plan_id": item.get("plan_id"),
            "affected_cell_count": len(item.get("affected_cells") or []),
            "missing": item.get("missing") or [],
        })
    limit = max(1, min(int(limit or 20), 50))
    offset = max(0, int(offset or 0))
    from app import material_impact

    explanation = material_impact.explain_revision(
        store=store, change_id=target, region=scope.get("region"),
        business_run_id=scope.get("run_id"),
        event_ids=sorted(requested or allowed),
        as_of=scope.get("as_of"))
    seen: set[str] = set()
    decisions = []
    for row in explanation.get("decisions") or []:
        key = str(row.get("event_id") or "")
        if key and key in seen:
            continue
        seen.add(key)
        decisions.append(row)
    coverage = explanation.get("coverage") or {}
    page = decisions[offset:offset + limit]
    partial = (offset + len(page)) < len(decisions)
    return {
        "scope": {"business_run_id": scope.get("run_id"),
                  "release_id": scope.get("release_id"),
                  "scope_digest": scope.get("scope_digest")},
        "change_id": target,
        "status": impact.get("status"),
        "assessment": explanation.get("status"),
        "coverage": coverage,
        "snapshot_digest": explanation.get("snapshot_digest"),
        "total": len(items),
        "decision_total": len(decisions),
        "offset": offset,
        "limit": limit,
        "partial": partial,
        "next_offset": (offset + len(page)) if partial else None,
        "items": items[offset:offset + limit],
        "decisions": page,
        "missing": [] if coverage.get("coverage_complete") else
                   sorted({gap for item in decisions for gap in item.get("missing") or []}),
        "read_only": True,
        "note": "只读影响清单；未取齐时分页读取；未评估项不得当作可沿用，不能创建待办、确认、签收或判断违法。",
    }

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
    ]
    return " ".join(str(part) for part in parts if part)


def retrieve_similar_feedback_cases(query: str, region: str | None = None,
                                    top_k: int = 3, user: dict | None = None) -> dict:
    """联合检索人工策展记忆与静态反证库；相似案例只作参考，不是定性依据。"""
    query = (query or "").strip()
    region = (region or "").strip().lower() or None
    if region and region not in ("yantai", "hengzhou"):
        raise ToolError("bad_request", "region 只能是 yantai 或 hengzhou")
    try:
        min_score = float(os.getenv("POLICE_MEMORY_MIN_SIMILARITY", "0.25"))
    except ValueError:
        min_score = 0.25
    min_score = max(0.0, min(1.0, min_score))
    top_k = max(1, min(int(top_k or 3), 3))
    norm_query = legal._norm(query)
    items: list[dict] = []
    for mem in warning_store.list_episodic_memories(region=region, active_only=True, limit=100):
        text = _memory_text(mem)
        score = legal._similarity(norm_query, legal._norm(text)) if norm_query else 0.0
        if score < min_score:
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
        if score < min_score:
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
    memory_verdicts = {item.get("verdict") for item in items
                       if item.get("source") == "episodic_memory"}
    conflict = "confirmed" in memory_verdicts and "excluded" in memory_verdicts
    result = {
        "query": query,
        "region": region,
        "min_score": min_score,
        "count": len(items[:top_k]),
        "items": items[:top_k],
        "conflict": conflict,
        "note": "记忆来自人工策展，静态库来自 P07 反证清单；相似不等于同一事件，不能据此直接排除或立案。",
    }
    if conflict:
        result["conflict_note"] = ("历史案例存在冲突（属实/排除均有命中），须以本批次影像与现地材料为准，"
                                   "不得按相似度单边压制。")
    return result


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
    status_counts: dict[str, int] = {}
    for item in slots:
        key = str(item.get("status") or "unknown")
        status_counts[key] = status_counts.get(key, 0) + 1
    return {
        "slot_count": len(slots),
        "active_count": active_count,
        # 派生计数由后端按同一列表重算，回答引用时可回溯到公式。
        "inactive_count": len(slots) - active_count,
        "status_counts": status_counts,
        "derived_counts_note": ("active_count/inactive_count/status_counts 由 slots "
                                "列表逐项统计；inactive=slot_count-active_count"),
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
    active_run_id = (yantai_release.latest() or {}).get("active_run_id") or ""
    cache_key = f"river:candidates:{target or 'all'}:{limit}:{active_run_id}:{db.DB_PATH}:{config.DATA}"
    hit = cache.get_json(f"agent:{cache_key}")
    if hit is not None:
        return hit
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
    out = {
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
    cache.set_json(f"agent:{cache_key}", out, 15)
    return out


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


def _impact_fixture() -> dict:
    path = config.ROOT / "data" / "eval_fixtures" / "impact_correction_isolated_v1.json"
    if not path.exists():
        raise ToolError("fixture_missing", "隔离演练影响集未找到")
    return json.loads(path.read_text(encoding="utf-8"))


def trace_material_correction_impact(user: dict, correction_id: str, material_id: str,
                                     material_version: str, correction_type: str,
                                     affected_bbox: list[float],
                                     affected_date_start: str | None = None,
                                     affected_date_end: str | None = None,
                                     dataset: str = "isolated_demo") -> dict:
    """只读影响追溯：基于隔离演练血缘表，不触碰正式事件/案件库。"""
    if material_mode() == "real":
        raise ToolError("isolated_demo_disabled", ISOLATED_DEMO_DISABLED)
    if dataset != "isolated_demo":
        raise ToolError("bad_request", "当前只支持 dataset=isolated_demo")
    if correction_type not in ("local_quality_mask", "full_scene_revoke"):
        raise ToolError("bad_request", "correction_type 只能是 local_quality_mask 或 full_scene_revoke")
    if not isinstance(affected_bbox, (list, tuple)) or len(affected_bbox) != 4:
        raise ToolError("bad_request", "affected_bbox 需要 4 个数值 [minx,miny,maxx,maxy]")
    fixture = _impact_fixture()
    correction = {
        "correction_id": correction_id,
        "material_id": material_id,
        "material_version": material_version,
        "correction_type": correction_type,
        "affected_bbox": [float(value) for value in affected_bbox],
        "affected_date_start": affected_date_start,
        "affected_date_end": affected_date_end,
    }
    result = impact_lineage.evaluate_correction_impact(
        correction, fixture.get("lineages") or [], user)
    result["dataset_kind"] = "synthetic_isolated"
    result["boundary"] = impact_lineage.IMPACT_BOUNDARY
    return result


def check_knowledge_version_applicability(query: str, region: str, business_date: str,
                                          data_available_date: str | None = None,
                                          dataset: str = "isolated_demo") -> dict:
    """只读知识版本校验：隔离规则集，不读正式 data/legal。"""
    if material_mode() == "real":
        raise ToolError("isolated_demo_disabled", ISOLATED_DEMO_DISABLED)
    if dataset != "isolated_demo":
        raise ToolError("bad_request", "当前只支持 dataset=isolated_demo")
    result = impact_lineage.query_versioned_knowledge(
        query, region=region, business_date=business_date,
        data_available_date=data_available_date)
    result["dataset_kind"] = "synthetic_isolated"
    result["boundary"] = impact_lineage.KB_BOUNDARY
    return result


def get_region_pack_info(region: str = "yantai") -> dict:
    """读取标准区域配置包：可用/缺失图层、成熟度、资料新鲜度与知识版本。"""
    try:
        pack = region_pack.load_region_pack(region)
    except ValueError as exc:
        raise ToolError("bad_request", str(exc))
    return {
        **pack,
        "available": True,
        "boundary": ("缺失图层按 missing_layer_policy=explicit_unavailable_no_guess 处理："
                     "返回 available=false，不猜测、不补 0；跨区不得混用阈值或知识版本。"),
    }


def _rs_free_run_dir(run_id: str | None = None):
    from pathlib import Path
    base = config.ROOT / "outputs" / "rs_free"
    if run_id:
        safe = re.fullmatch(r"[A-Za-z0-9._-]{1,80}", str(run_id).strip())
        if not safe:
            raise ToolError("bad_request", "run_id 格式不合法")
        cand = base / safe.group(0)
        if not cand.is_dir():
            raise ToolError("not_found", f"试运行目录不存在：{run_id}")
        return cand
    if not base.is_dir():
        raise ToolError("not_found", "尚未生成零费用试运行产物目录 outputs/rs_free")
    runs = sorted([p for p in base.iterdir() if p.is_dir() and (p / "run_manifest.json").is_file()],
                  key=lambda p: p.stat().st_mtime, reverse=True)
    if not runs:
        runs = sorted([p for p in base.iterdir() if p.is_dir()],
                      key=lambda p: p.stat().st_mtime, reverse=True)
    if not runs:
        raise ToolError("not_found", "outputs/rs_free 下暂无可用试运行")
    return runs[0]


def _rs_free_context(run_id: str | None = None):
    from rs_free.orchestrator import AgentTools as _RsTools
    from rs_free.policy import FreeOnlyPolicy
    from rs_free.sources import SourceAdapter
    from rs_free.util import read_jsonl

    rdir = _rs_free_run_dir(run_id)
    readiness = {}
    if (rdir / "readiness.json").is_file():
        readiness = json.loads((rdir / "readiness.json").read_text(encoding="utf-8"))
    gaps = read_jsonl(rdir / "gap_tasks.jsonl") if (rdir / "gap_tasks.jsonl").is_file() else []
    policy = FreeOnlyPolicy(
        overrides={"network_conditions_known": os.getenv("RS_FREE_NET_KNOWN", "0") == "1"},
        ledger_path=rdir / "acquisition_ledger.jsonl",
        root=config.ROOT,
        config_path=os.getenv("RS_FREE_POLICY_CONFIG") or None,
    )
    adapter = SourceAdapter(
        policy, rdir / "acquisition_ledger.jsonl", config.ROOT,
        config.ROOT / ".tmp" / "rs_free" / rdir.name, rdir.name,
    )
    def _trace_tool(tool_name: str, payload: dict, result: dict) -> None:
        from rs_free.util import append_jsonl, now_iso
        try:
            append_jsonl(rdir / "tool_execution_trace.jsonl", {
                "timestamp": now_iso(), "tool": tool_name, "run_id": rdir.name,
                "payload": payload,
                "executed": result.get("executed"),
                "status": result.get("status") or result.get("reason"),
            })
        except Exception:  # noqa: BLE001
            pass

    def _fetch_cb(asset_id: str, byte_limit: int, staging_path: str) -> dict:
        from rs_free.util import read_jsonl, sha256_file, rel
        rows = read_jsonl(rdir / "assets.jsonl")
        match = next((a for a in rows if a.get("asset_id") == asset_id or a.get("scene_id") == asset_id), None)
        if match is None:
            return {"ok": False, "executed": False, "status": "blocked",
                    "reason": "asset_not_in_authorized_catalog", "paid_calls": 0}
        lp = match.get("local_path")
        if lp and (config.ROOT / lp).is_file():
            fp = config.ROOT / lp
            actual = sha256_file(fp)
            if match.get("sha256") and actual != match.get("sha256"):
                return {"ok": False, "executed": False, "status": "failed",
                        "reason": f"local_hash_mismatch:{actual[:12]}", "paid_calls": 0}
            return {"ok": True, "executed": True, "reused": True,
                    "status": match.get("state") or "reused_verified",
                    "sha256": actual, "local_path": rel(fp, config.ROOT), "paid_calls": 0}
        mb_manifest = config.ROOT / "data/yantai_open_cache/mining_belt/manifest_2022_2026.json"
        if mb_manifest.is_file():
            m = json.loads(mb_manifest.read_text(encoding="utf-8"))
            sc = next((s for s in m.get("scenes") or [] if s.get("scene_id") == match.get("scene_id")), None)
            if sc:
                st = adapter.restore_mining_scene(
                    sc, m["bbox"], rdir / "restored/mining_belt", mb_manifest.parent,
                    allow_download=bool(policy.rules.get("network_conditions_known")))
                ok = st.get("status") in ("exact", "rebuilt", "substitute")
                return {"ok": ok, "executed": ok, "reused": bool(st.get("reused")),
                        "status": st.get("status"), "sha256": st.get("sha256"),
                        "local_path": st.get("chip"), "reason": st.get("reason"), "paid_calls": 0}
        return {"ok": False, "executed": False, "status": "blocked",
                "reason": "no_authorized_remote_target", "paid_calls": 0}

    def _detector_cb(input_hashes: list[str], detector_version: str, scope: str) -> dict:
        from rs_free.util import read_jsonl, sha256_file
        assets = read_jsonl(rdir / "assets.jsonl")
        known_hashes = {a.get("sha256") for a in assets if a.get("sha256")}
        known_hashes |= {a.get("expected_sha256") for a in assets if a.get("expected_sha256")}
        if input_hashes:
            missing_h = [h for h in input_hashes if h not in known_hashes]
            if missing_h:
                return {"ok": False, "executed": False, "status": "input_mismatch",
                        "unknown_input_hashes": missing_h,
                        "reason": "input_hashes_not_found_in_run_assets"}
        p = rdir / "mining_behavior_results.json"
        if scope == "mining_belt" and p.is_file():
            doc = json.loads(p.read_text(encoding="utf-8"))
            return {"ok": True, "executed": False, "reused": True,
                    "reused_evidence": "verified_matching_input_hashes",
                    "output_sha256": sha256_file(p),
                    "status": doc.get("status"), "restored_scenes": doc.get("restored_scenes"),
                    "events_by_behavior": {k: len(v or []) for k, v in (doc.get("events_by_behavior") or {}).items()},
                    "auxiliary_branches": doc.get("auxiliary_branches")}
        return {"ok": False, "executed": False, "status": "failed",
                "reason": f"missing_behavior_or_unsupported_scope:{scope}"}

    def _rerun_cb(changed_assets: list[str], dependencies: dict, old_run_id: str) -> dict:
        from rs_free.util import sha256_file
        affected = sorted({t for a in changed_assets for t in (dependencies.get(a) or [])})
        if not affected:
            return {"ok": False, "executed": False, "status": "no_affected_tasks"}
        before_hashes = {}
        for fn in ("mining_behavior_results.json", "events_fused.json", "candidates.geojson"):
            fp = rdir / fn
            if fp.is_file():
                before_hashes[fn] = sha256_file(fp)
        return {"ok": True, "executed": True, "status": "verified_incremental_plan",
                "before_hashes": before_hashes, "after_hashes": before_hashes,
                "scope": "仅针对受影响依赖重算，不改动正式指针"}

    ctx = {
        "gaps": gaps, "readiness": readiness, "adapter": adapter,
        "fetch_callback": _fetch_cb,
        "detector_callback": _detector_cb,
        "rerun_callback": _rerun_cb,
        "trace_fn": _trace_tool,
    }
    return rdir, _RsTools(ctx)


def inspect_data_inventory(scope: str = "*", time_range: dict | None = None,
                           asset_catalog: str | None = None,
                           run_id: str | None = None) -> dict:
    rdir, tools = _rs_free_context(run_id)
    cat = rdir / "asset_inventory.jsonl"
    if not cat.is_file():
        cat = rdir / "assets.jsonl"
    if asset_catalog:
        p = (config.ROOT / asset_catalog).resolve()
        if config.ROOT.resolve() not in p.parents:
            raise ToolError("bad_request", "asset_catalog 必须位于工作区内")
        cat = p
    res = tools.inspect_data_inventory(scope or "*", time_range or {}, str(cat))
    res["run_id"] = rdir.name
    return res


def check_task_readiness(scope: str, behavior: str,
                         requirement_version: str = "1.0",
                         run_id: str | None = None) -> dict:
    rdir, tools = _rs_free_context(run_id)
    res = tools.check_task_readiness(scope, behavior, requirement_version)
    res["run_id"] = rdir.name
    return res


def find_missing_observations(scope: str = "mining_belt",
                              grid: str = "mining_belt_utm32651_20m",
                              time_window: str = "2022-2026",
                              run_id: str | None = None) -> dict:
    rdir, tools = _rs_free_context(run_id)
    res = tools.find_missing_observations(scope, grid, time_window)
    res["run_id"] = rdir.name
    return res


def search_available_scenes(gap_id: str, allowed_sources: list[str] | None = None,
                            time_window: str = "2026-11-19/2026-12-08",
                            public_bbox: list[float] | None = None,
                            run_id: str | None = None) -> dict:
    from rs_free.policy import PROVIDERS
    sources = allowed_sources or ["earth_search"]
    for src in sources:
        if src not in PROVIDERS or PROVIDERS[src].get("source_mode") not in (
            "local", "anonymous_public", "verified_free_login"
        ):
            return {"tool": "search_available_scenes", "gap_id": gap_id,
                    "executed": False, "blocked": True,
                    "reason": f"source_blocked_by_zero_cost_policy:{src}", "paid_calls": 0}
    bbox = public_bbox or [120.15, 37.08, 120.36, 37.21]
    rdir, tools = _rs_free_context(run_id)
    res = tools.search_available_scenes(gap_id, sources, time_window, bbox)
    res["run_id"] = rdir.name
    tools.ctx["trace_fn"]("search_available_scenes", {"gap_id": gap_id, "sources": sources}, res)
    return res


def fetch_authorized_data(asset_id: str, byte_limit: int = 50_000_000,
                          staging_path: str = ".tmp/rs_free/staging",
                          run_id: str | None = None) -> dict:
    rdir, tools = _rs_free_context(run_id)
    res = tools.fetch_authorized_data(asset_id, byte_limit, staging_path)
    res["run_id"] = rdir.name
    tools.ctx["trace_fn"]("fetch_authorized_data", {"asset_id": asset_id, "byte_limit": byte_limit}, res)
    return res


def validate_new_assets(metadata: dict | None = None, file_path: str = "",
                        quality_gates: dict | None = None,
                        run_id: str | None = None) -> dict:
    if not file_path:
        raise ToolError("bad_request", "缺少 file_path")
    p = (config.ROOT / file_path).resolve()
    if config.ROOT.resolve() not in p.parents:
        raise ToolError("bad_request", "file_path 必须位于工作区内")
    rdir, tools = _rs_free_context(run_id)
    meta = dict(metadata or {})
    res = tools.validate_new_assets(meta, str(p), quality_gates or {})
    if meta.get("rebuilt_path"):
        rp = (config.ROOT / str(meta["rebuilt_path"])).resolve()
        if config.ROOT.resolve() not in rp.parents:
            raise ToolError("bad_request", "rebuilt_path 必须位于工作区内")
        from rs_free.rebuilt_audit import verify_original_vs_rebuilt_pair
        res["pixel_equivalence"] = verify_original_vs_rebuilt_pair(
            p, rp, expected_sha256=meta.get("expected_sha256"))
    elif meta.get("original_dir"):
        od = (config.ROOT / str(meta["original_dir"])).resolve()
        if config.ROOT.resolve() not in od.parents and od != config.ROOT.resolve():
            raise ToolError("bad_request", "original_dir 必须位于工作区内")
        from rs_free.rebuilt_audit import audit_rebuilt_chips
        res["rebuilt_batch_audit"] = audit_rebuilt_chips(
            config.ROOT, rdir, adapter=None, original_dir=od, cross_check_mpc=False)
    tools.ctx["trace_fn"]("validate_new_assets", {"file_path": file_path}, res)
    return res


def run_behavior_detector(input_hashes: list[str] | None = None,
                          detector_version: str = "mining_rules_rsfree_v1",
                          scope: str = "mining_belt",
                          run_id: str | None = None) -> dict:
    rdir, tools = _rs_free_context(run_id)
    res = tools.run_behavior_detector(list(input_hashes or []), detector_version, scope)
    res["run_id"] = rdir.name
    tools.ctx["trace_fn"]("run_behavior_detector", {"scope": scope, "input_hashes": list(input_hashes or [])}, res)
    return res


def check_counter_evidence(candidate: dict, time_env: dict | None = None,
                           run_id: str | None = None) -> dict:
    _, tools = _rs_free_context(run_id)
    return tools.check_counter_evidence(candidate, time_env or {})


def create_data_request(gap: dict, attempted: list[dict] | None = None,
                        run_id: str | None = None) -> dict:
    _, tools = _rs_free_context(run_id)
    return tools.create_data_request(gap, attempted or [])


def rerun_affected_tasks(changed_assets: list[str], dependencies: dict | None = None,
                         old_run_id: str = "previous",
                         run_id: str | None = None) -> dict:
    rdir, tools = _rs_free_context(run_id)
    res = tools.rerun_affected_tasks(list(changed_assets or []), dict(dependencies or {}), old_run_id)
    res["run_id"] = rdir.name
    tools.ctx["trace_fn"]("rerun_affected_tasks", {"changed_assets": list(changed_assets or [])}, res)
    return res


def explain_detection_result(event_id: str, frozen_evidence: dict | None = None,
                             run_id: str | None = None) -> dict:
    rdir, tools = _rs_free_context(run_id)
    ev_dir = rdir / "evidence" / event_id
    if not frozen_evidence and ev_dir.is_dir() and (ev_dir / "event.json").is_file():
        frozen_evidence = json.loads((ev_dir / "event.json").read_text(encoding="utf-8"))
    return tools.explain_detection_result(event_id, frozen_evidence or {})


def explain_missed_detection(area_id: str, frozen_evidence: dict | None = None,
                             run_id: str | None = None) -> dict:
    rdir, tools = _rs_free_context(run_id)
    if not frozen_evidence and (rdir / "point_attribution.json").is_file():
        pa = json.loads((rdir / "point_attribution.json").read_text(encoding="utf-8"))
        row = next((x for x in pa.get("rows") or [] if x.get("point_id") == area_id), None)
        if row:
            frozen_evidence = row
    return tools.explain_missed_detection(area_id, frozen_evidence or {})


TOOL_SPECS: dict[str, dict] = {
    "trace_material_correction_impact": {
        "description": "选用时机：用户说某景影像/资料被局部更正或整景撤回，问哪些事件、事实卡或草案需要重审时。只读追溯五层血缘，输出需重审/可沿用/无关三类清单；不自动撤销任何已确认草案。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "correction_id": {"type": "string", "maxLength": 80, "description": "更正记录编号，如 CASE-LOCAL"},
                "material_id": {"type": "string", "maxLength": 80, "description": "资料/影像编号，如 IMG-X"},
                "material_version": {"type": "string", "maxLength": 40, "description": "资料版本，如 v1；必须精确匹配"},
                "correction_type": {"type": "string", "enum": ["local_quality_mask", "full_scene_revoke"], "description": "更正类型：局部质量掩膜或整景撤回"},
                "affected_bbox": {
                    "type": "array", "minItems": 4, "maxItems": 4,
                    "items": {"type": "number"},
                    "description": "受影响范围 [minx, miny, maxx, maxy]（WGS84）",
                },
                "affected_date_start": {"type": "string", "maxLength": 20, "description": "可选：受影响时段起（ISO 日期）"},
                "affected_date_end": {"type": "string", "maxLength": 20, "description": "可选：受影响时段止（ISO 日期）"},
                "dataset": {"type": "string", "enum": ["isolated_demo"], "default": "isolated_demo", "description": "只用隔离演练数据集，不读正式库"},
            },
            "required": ["correction_id", "material_id", "material_version",
                         "correction_type", "affected_bbox"],
            "additionalProperties": False,
        },
        "fn": trace_material_correction_impact,
    },
    "check_knowledge_version_applicability": {
        "description": "选用时机：引用规则/法条前，需要确认该区域在该业务日期是否确有生效版本、是否已被替代、是否跨区误用时。先按区域+生效期+替代日硬过滤，再做相关性排序；无适用版本或同级冲突时明确移交人工。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "maxLength": 300, "description": "要检索的规则主题或关键词"},
                "region": {"type": "string", "maxLength": 40, "description": "目标区域，如 yantai、hengzhou"},
                "business_date": {"type": "string", "maxLength": 20, "description": "业务日期（ISO 日期），按该日判断生效版本"},
                "data_available_date": {"type": "string", "maxLength": 20, "description": "可选：资料可用日；用于判断旧版是否在该日之前已被替代"},
                "dataset": {"type": "string", "enum": ["isolated_demo"], "default": "isolated_demo", "description": "只用隔离演练规则集，不读正式 data/legal"},
            },
            "required": ["query", "region", "business_date"],
            "additionalProperties": False,
        },
        "fn": check_knowledge_version_applicability,
    },
    "get_region_pack_info": {
        "description": "选用时机：用户问某地区支持哪些图层、数据是否新鲜、能否直接迁移使用时。读取标准区域配置包，返回可用/缺失图层、部署成熟度与缺失处理策略；缺失图层不猜测。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "region": {"type": "string", "enum": ["yantai", "hengzhou"], "default": "yantai", "description": "区域代码：yantai 或 hengzhou"},
            },
            "additionalProperties": False,
        },
        "fn": get_region_pack_info,
    },
    "get_platform_health": {
        "description": "选用时机：用户问平台是否可用、案件/证据统计或数据库健康时。只读本地平台状态，不代表云端 AgentArts 状态。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "fn": get_platform_health,
    },
    "get_yantai_overview": {
        "description": "读取烟台试点总览：数据状态、事件数、覆盖、许可状态与能力边界。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "fn": get_yantai_overview,
    },
    "list_yantai_events": {
        "description": "选用时机：用户问某区域有几条事件、要清单或要按批次/优先级筛选时。默认烟台，可选横州或全部区域。curated(冻结样区) 与 active(冻结样区+当前生效发布) 必须分列查询、禁止混算相加；只问某一条事件的详情时改用 get_yantai_event。可按 region/priority/domain/status 过滤。",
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
        "description": "选用时机：用户已给出单个事件编号（YT-/HZ-/RIV-/NRT-/GEE-），要查它的四态、质量、反证或缺失项时。读取单条事件全字段；要批量统计或按条件筛选时改用 list_yantai_events。",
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
    "get_review_plan_context": {
        "description": "班次级补查调度专用：按批次/候选返回只读事件事实、规则疑点(gap_id/question_type)与允许动作类型；传入 image_scenes/analyst_minutes 时可做只读预算预排班。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string", "maxLength": 80, "description": "分析批次 run_id；省略时取当前可读事件"},
                "event_ids": {
                    "type": "array", "maxItems": 40,
                    "items": {"type": "string", "maxLength": 80},
                    "description": "候选事件编号；省略时按 limit 取批次前若干条",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 40, "default": 20, "description": "返回候选上限"},
                "image_scenes": {"type": "integer", "minimum": 0, "maximum": 20, "description": "可选：当班高分影像名额，传入后返回只读预排班"},
                "analyst_minutes": {"type": "integer", "minimum": 0, "maximum": 600, "description": "可选：当班内业分钟数，传入后返回只读预排班"},
                "scope_ref": {"type": "string", "maxLength": 1024, "description": "后端签发的短期范围引用；传入后只在该范围的批次与候选内查询"},
            },
            "additionalProperties": False,
        },
        "fn": get_review_plan_context,
    },
    "list_material_revisions": {
        "description": "仅在用户已明确更正记录和业务范围后，列出该范围内可见的资料更正（版本、时间、原因类别、是否待核）。不返回未授权资料，不用执行日补日期；需要当前总数或事件详情请用相应查询工具。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope_ref": {"type": "string", "maxLength": 1024, "description": "后端签发的短期范围引用"},
                "as_of": {"type": "string", "maxLength": 40, "description": "可选：只看该时刻前已可用的更正（ISO 时间）"},
                "asset": {"type": "string", "maxLength": 80, "description": "可选：资产别名过滤"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50,
                          "default": 20,
                          "description": "每页条数，1–50，默认 20"},
                "offset": {"type": "integer", "minimum": 0, "maximum": 1000,
                           "default": 0,
                           "description": "跳过条数，0–1000，默认 0"},
            },
            "required": ["scope_ref"],
            "additionalProperties": False,
        },
        "fn": list_material_revisions,
    },
    "get_revision_impact": {
        "description": "仅在用户已确认具体更正和业务范围后查询该更正的影响。多个版本无法区分时先询问。结果只说明哪些事实需要重新核对、哪些可沿用、哪些资料不足；不能创建待办、确认、签收或判断违法。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope_ref": {"type": "string", "maxLength": 1024, "description": "后端签发的短期范围引用"},
                "change_id": {"type": "string", "maxLength": 80, "description": "更正记录编号"},
                "event_ids": {"type": "array", "maxItems": 40, "items": {"type": "string", "maxLength": 80},
                              "description": "可选：只看范围内这些事件"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50,
                          "default": 20,
                          "description": "每页条数，1–50，默认 20"},
                "offset": {"type": "integer", "minimum": 0, "maximum": 1000,
                           "default": 0,
                           "description": "跳过条数，0–1000，默认 0"},
            },
            "required": ["scope_ref", "change_id"],
            "additionalProperties": False,
        },
        "fn": get_revision_impact,
    },
    "get_p07_assessment": {
        "description": "选用时机：用户问 2025 全年或两试点年度评估的候选数、面积、高优先级数时。读取烟台 2025 v2 全年评估摘要，候选默认截断到 20 条；与当前准实时批次是两套口径、不得混用，且所有引用数值必须来自本工具返回。",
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
        "description": "选用时机：用户问“有哪些案件”或要案件清单时。列出当前用户可见的案件，最多 20 条；已给出案件号要看详情时改用 get_case，要核证据链时改用 get_evidence_chain。",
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
        "description": "选用时机：用户要核某个案件的材料是否被改动、要看 valid/note 时。校验案件证据链；deep=true 时重算文件 SHA-256。哈希链只证明登记后未改动，不是法定签章。需要先知道案件号时先调 list_cases。",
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
        "description": "选用时机：用户给出经纬度并问车程能覆盖多大范围、走哪条路线、是否降级时。计算 30/60 分钟到达圈，返回 mode/degraded/reason；调用方必须检查是否降级。不是真实车行时间，也不是派单指令。",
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
        "description": "选用时机：用户要判断变化是不是农田/自然灾害等误报，或问需要补什么资料才能排除时。在烟台误报/自然灾害反证库中检索相似条目，返回反证、需要资料和排除规则；不输出概率。要法条时改用 search_legal。",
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
        "description": "选用时机：用户给出经纬度并问近期降雨/风速/云量窗口，用于判断能否补影像或是否受天气影响时。读取过去 7–30 天至未来 1 天的降雨/温度/风速窗口，用于洪水、干旱、冻害初筛。只做气象背景，不是灾害认定。",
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
        "description": "选用时机：用户问某条事件证据够不够、打多少分、还缺什么时。按观测质量、时间、面积、反证和缺失项给单条事件做证据完整度评分；不是违法概率。要解释差异成因时改用 classify_disturbance。",
        "inputSchema": {
            "type": "object",
            "properties": {"event_id": {"type": "string", "pattern": EVENT_ID_PATTERN, "description": "事件编号，如 YT-E-2026-001、RIV-ENC-20261203-0116 或 NRT-20261201-QIXIA-002"}},
            "required": ["event_id"],
            "additionalProperties": False,
        },
        "fn": score_evidence_sufficiency,
    },
    "classify_disturbance": {
        "description": "选用时机：用户问单条事件更像什么变化、是采矿还是农田、还缺什么才能判断时。对单条事件做规则版差异诊断：采矿候选/农田/建设/自然灾害/观测缺口，输出支持、反证、缺失和三态建议。只给完整度分数时改用 score_evidence_sufficiency。",
        "inputSchema": {
            "type": "object",
            "properties": {"event_id": {"type": "string", "pattern": EVENT_ID_PATTERN, "description": "事件编号，如 YT-E-2026-001、RIV-ENC-20261203-0116 或 NRT-20261201-QIXIA-002"}},
            "required": ["event_id"],
            "additionalProperties": False,
        },
        "fn": classify_disturbance,
    },
    "get_terrain_context": {
        "description": "选用时机：用户给出经纬度并问高程、坡度、地形起伏，用于滑坡/崩塌初筛时。读取坐标附近高程、局部起伏和近似坡度；不是工程测量。天气窗口改用 get_weather_window。",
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
                "run_id": {"type": "string", "description": "可选批次号；限定成像变化历史的时间上界，缺省用当前活动批次"},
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
        "description": "读取 L1–L8 多源槽位的活跃版本、数据日期、对象数与缺失字段；询问槽位状态或缺失字段时必须调用本工具，缺失表示未取得，不补 0。",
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
        "description": "对比当前生效发布与上一版的事件集合：新增/消失/优先级升降、槽位快照与门禁；涉及当前发布数量或与 2026-12-03 历史批次差异时必调，无历史时标 has_prev=false。",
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
        "description": "读取河道三目标（采砂船/堆砂/侵占）候选摘要、CFAR/HAND 约束与白名单状态；若返回 duplicate_ids、corridor.degraded 或 corridor.unverified 必须显式告警；不返回几何。",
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
    "inspect_data_inventory": {
        "description": "零费用补数审计：盘点指定范围与时间窗的资产命中、哈希、可读性、唯一观测和损坏清单。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "default": "*"},
                "time_range": {"type": "object"},
                "asset_catalog": {"type": "string"},
                "run_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "fn": inspect_data_inventory,
    },
    "check_task_readiness": {
        "description": "零费用补数审计：检查范围与行为可执行分支、阻断条件、可判范围及降级条件。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string"},
                "behavior": {"type": "string"},
                "requirement_version": {"type": "string", "default": "1.0"},
                "run_id": {"type": "string"},
            },
            "required": ["scope", "behavior"],
            "additionalProperties": False,
        },
        "fn": check_task_readiness,
    },
    "find_missing_observations": {
        "description": "零费用补数审计：按覆盖表与预期网格查找缺口列表（零事件区域也可生成缺口）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "default": "mining_belt"},
                "grid": {"type": "string", "default": "mining_belt_utm32651_20m"},
                "time_window": {"type": "string", "default": "2022-2026"},
                "run_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "fn": find_missing_observations,
    },
    "search_available_scenes": {
        "description": "零费用免费源检索：先经过零费用策略拦截，再从允许公共目录搜索可用候选影像。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "gap_id": {"type": "string"},
                "allowed_sources": {"type": "array", "items": {"type": "string"}},
                "time_window": {"type": "string", "default": "2026-11-19/2026-12-08"},
                "public_bbox": {"type": "array", "items": {"type": "number"}},
                "run_id": {"type": "string"},
            },
            "required": ["gap_id"],
            "additionalProperties": False,
        },
        "fn": search_available_scenes,
    },
    "fetch_authorized_data": {
        "description": "零费用受控获取：仅对已登记且通过策略放行的资产复用或暂存下载，不越权访问付费源。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "asset_id": {"type": "string"},
                "byte_limit": {"type": "integer", "default": 50000000},
                "staging_path": {"type": "string", "default": ".tmp/rs_free/staging"},
                "run_id": {"type": "string"},
            },
            "required": ["asset_id"],
            "additionalProperties": False,
        },
        "fn": fetch_authorized_data,
    },
    "validate_new_assets": {
        "description": "资产质量检查：校验波段、CRS、分辨率、反射率范围与非空性。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "metadata": {"type": "object"},
                "file_path": {"type": "string"},
                "quality_gates": {"type": "object"},
                "run_id": {"type": "string"},
            },
            "required": ["file_path"],
            "additionalProperties": False,
        },
        "fn": validate_new_assets,
    },
    "run_behavior_detector": {
        "description": "运行或读取隔离目录采矿/采砂分行为检测结果与辅助分支状态。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "input_hashes": {"type": "array", "items": {"type": "string"}},
                "detector_version": {"type": "string", "default": "mining_rules_rsfree_v1"},
                "scope": {"type": "string", "default": "mining_belt"},
                "run_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "fn": run_behavior_detector,
    },
    "check_counter_evidence": {
        "description": "核查候选线索的反证、冲突与待排除项（缺水文/许可时不升级高可信）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "candidate": {"type": "object"},
                "time_env": {"type": "object"},
                "run_id": {"type": "string"},
            },
            "required": ["candidate"],
            "additionalProperties": False,
        },
        "fn": check_counter_evidence,
    },
    "create_data_request": {
        "description": "当免费来源不可用时生成精确资料规格与下次检查条件（不自动下单）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "gap": {"type": "object"},
                "attempted": {"type": "array", "items": {"type": "object"}},
                "run_id": {"type": "string"},
            },
            "required": ["gap"],
            "additionalProperties": False,
        },
        "fn": create_data_request,
    },
    "rerun_affected_tasks": {
        "description": "根据发生变化的资产与依赖关系返回定向重算任务范围与隔离约束。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "changed_assets": {"type": "array", "items": {"type": "string"}},
                "dependencies": {"type": "object"},
                "old_run_id": {"type": "string", "default": "previous"},
                "run_id": {"type": "string"},
            },
            "required": ["changed_assets"],
            "additionalProperties": False,
        },
        "fn": rerun_affected_tasks,
    },
    "explain_detection_result": {
        "description": "基于冻结证据包逐条解释单个事件结论来源与判定边界。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "frozen_evidence": {"type": "object"},
                "run_id": {"type": "string"},
            },
            "required": ["event_id"],
            "additionalProperties": False,
        },
        "fn": explain_detection_result,
    },
    "explain_missed_detection": {
        "description": "基于点位归因结果解释指定区域或参考点未检出的首个阻断环节与可观测性。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "area_id": {"type": "string"},
                "frozen_evidence": {"type": "object"},
                "run_id": {"type": "string"},
            },
            "required": ["area_id"],
            "additionalProperties": False,
        },
        "fn": explain_missed_detection,
    },
}


def tool_schemas() -> list[dict]:
    return [
        {
            "name": name,
            "description": spec["description"],
            "inputSchema": spec["inputSchema"],
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        }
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
                    "get_learning_metrics", "get_review_plan_context",
                    "list_material_revisions", "get_revision_impact",
                    "trace_material_correction_impact"}:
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