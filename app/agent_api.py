"""本地 Agent 工作流与 `/api/agent` 接口。

P0 不依赖任何模型：意图识别用规则，工具调用用白名单，回答用模板。
`app/agent_llm.py` 只是可选的改写层，默认关闭。这样即使没有 MaaS
额度，`/agent` 也能完整演示“工具轨迹 + 事实回答 + 不确定性”。
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app import agent_llm, agent_tools, case_api, case_store

router = APIRouter(prefix="/api/agent", tags=["agent"])

SERVICE_USER = {
    "id": 0,
    "username": "agent_service",
    "display_name": "智能体服务",
    "role": "reviewer",
    "active": True,
}
DISCLAIMER = (
    "本回答由平台工具结果生成，只用于办案辅助；候选不是违法认定，"
    "法条是草稿，规则评分未校准，哈希链不是法定电子签章。"
)
_EVENT_RE = re.compile(r"\bYT-E-\d{4}-\d{3}\b", re.IGNORECASE)
_CASE_RE = re.compile(r"\bCASE-[A-Za-z0-9-]{4,}\b", re.IGNORECASE)
_AUDIT_LOCK = threading.Lock()


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    session_id: str | None = Field(default=None, max_length=64)
    case_id: str | None = Field(default=None, max_length=64)
    event_id: str | None = Field(default=None, max_length=32)


class ToolIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)


def agent_auth(request: Request) -> dict:
    """服务令牌优先，其次复用案件工作台的人类会话。"""
    expected = os.getenv("POLICE_AGENT_TOKEN", "").strip()
    header = request.headers.get("authorization", "")
    if expected and header.lower().startswith("bearer "):
        token = header[7:].strip()
        if hmac.compare_digest(token, expected):
            return dict(SERVICE_USER)
    return case_api.current_user(request)


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _extract_ids(message: str, case_id: str | None, event_id: str | None) -> tuple[str | None, str | None]:
    case = (case_id or "").strip().upper() or None
    event = (event_id or "").strip().upper() or None
    if not case:
        found = _CASE_RE.search(message or "")
        case = found.group(0).upper() if found else None
    if not event:
        found = _EVENT_RE.search(message or "")
        event = found.group(0).upper() if found else None
    return case, event


def _classify(message: str, case_id: str | None, event_id: str | None) -> str:
    text = (message or "").lower()
    if re.search(r"到达|能到|到哪|车程|怎么去|多久|分钟|派谁|无人机|航线|警力|路线", text):
        return "dispatch"
    if re.search(r"法条|法律|合规|许可|处罚|定性|违法|犯罪|取证|缺什么证据|需要哪些证据|证据清单", text):
        return "compliance"
    if re.search(r"证据链|哈希|完整性|复核|归档|证据文件|证据审核|案件", text):
        return "evidence"
    if re.search(r"烟台|p07|线索|事件|异常|负样本|清表|候选|监测|评估|变化", text):
        return "discovery"
    if event_id:
        return "discovery"
    if case_id:
        return "evidence"
    return "overview"


def _tool_summary(result: dict) -> str:
    if not result.get("ok"):
        error = result.get("error") or {}
        return f"{error.get('code', 'error')}: {error.get('message', '工具失败')}"
    data = result.get("data") or {}
    if not isinstance(data, dict):
        return "成功"
    if "candidate_count" in data:
        return f"{data.get('candidate_count')} 个候选 / {data.get('candidate_area_ha')} ha"
    if "items" in data and isinstance(data.get("items"), list):
        return f"{len(data['items'])} 条记录"
    if "checklist" in data and isinstance(data.get("checklist"), list):
        return f"{len(data['checklist'])} 项取证清单"
    if "valid" in data and "chain" in data:
        return f"valid={data.get('valid')} / deep={data.get('deep')}"
    if "mode" in data:
        return f"{data.get('mode')} / degraded={data.get('degraded')}"
    if "case_stats" in data:
        stats = data.get("case_stats") or {}
        return f"案件 {stats.get('total', 0)} / 证据 {stats.get('evidence', 0)}"
    return "成功"


def _call(trace: list[dict], name: str, args: dict, user: dict) -> dict:
    result = agent_tools.call_tool(name, args, user)
    trace.append({
        "tool": name,
        "args": result.get("args", args),
        "ok": bool(result.get("ok")),
        "elapsed_ms": result.get("elapsed_ms", 0),
        "error": result.get("error"),
        "summary": _tool_summary(result),
        "data": result.get("data"),
    })
    return result


def _fmt(value: Any, digits: int = 2) -> str:
    if value is None or value == "":
        return "—"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def _event_citation(event: dict) -> dict:
    return {
        "type": "event",
        "id": event.get("id"),
        "label": event.get("title") or event.get("id"),
        "path": "/yantai",
    }


def _legal_citations(search_data: dict) -> list[dict]:
    citations = []
    for item in (search_data.get("items") or [])[:5]:
        citations.append({
            "type": "legal",
            "id": item.get("id"),
            "label": f"{item.get('law')} {item.get('article')}（{item.get('heading')}）",
            "review_status": search_data.get("review_status") or "draft_requires_legal_review",
            "path": "data/legal/knowledge_base.json",
        })
    return citations


def _map_panel(events: list[dict] | None = None, case: dict | None = None, arrival: dict | None = None) -> dict:
    markers = []
    for event in events or []:
        center = event.get("center_lonlat") or []
        if len(center) >= 2:
            markers.append({
                "id": event.get("id"),
                "title": event.get("title"),
                "lon": center[0],
                "lat": center[1],
                "status": event.get("disposition_status"),
            })
    if case and case.get("lon") is not None and case.get("lat") is not None:
        markers.append({
            "id": case.get("id"),
            "title": case.get("title"),
            "lon": case.get("lon"),
            "lat": case.get("lat"),
            "status": case.get("status"),
        })
    center = [markers[0]["lon"], markers[0]["lat"]] if markers else [120.222, 37.132]
    panel = {"center": center, "zoom": 12 if markers else 10, "markers": markers}
    if arrival:
        panel["arrival"] = {
            "center": arrival.get("center"),
            "radius_km": arrival.get("radius_km"),
            "mode": arrival.get("mode"),
            "degraded": arrival.get("degraded"),
            "polygon": arrival.get("polygon"),
        }
    return panel


def _action(label: str, kind: str, **payload: Any) -> dict:
    return {"label": label, "kind": kind, "requires_confirmation": True, "payload": payload}


def _result(
    answer: str,
    citations: list[dict] | None = None,
    uncertainty: list[str] | None = None,
    actions: list[dict] | None = None,
    panel: dict | None = None,
) -> dict:
    return {
        "answer": answer,
        "citations": citations or [],
        "uncertainty": uncertainty or [],
        "suggested_actions": actions or [],
        "panel": panel or {},
    }


def _discovery(message: str, case_id: str | None, event_id: str | None, trace: list[dict], user: dict) -> dict:
    if event_id:
        result = _call(trace, "get_yantai_event", {"event_id": event_id}, user)
        if not result.get("ok"):
            return _result(
                f"没有读到事件 {event_id}：{_tool_summary(result)}。请确认事件号，或先问“烟台有哪些事件”。",
                uncertainty=["事件不存在或工具不可用，未做任何推断。"],
                panel={"map": _map_panel()},
            )
        event = result["data"]
        lines = [
            f"先说结论：{event.get('id')} 当前处置状态是「{event.get('disposition_status')}」；"
            f"活动判断「{event.get('activity_status')}」，合规判断「{event.get('compliance_status')}」。",
            f"关键事实：面积 {_fmt(event.get('area_ha'))} 公顷；观测 {event.get('observed_at')}，"
            f"基线 {event.get('baseline_at')}；规则评分 {_fmt(event.get('rule_score'))}（未校准，不是违法概率）。",
        ]
        if event.get("has_geometry") is False:
            lines.append("这条事件的 geometry 为空，无法在地图上定位；只能作为“资料缺口”处理。")
        counter = event.get("counter_evidence") or []
        if counter:
            lines.append("反向证据：" + "；".join(str(item) for item in counter[:4]) + "。")
        missing = event.get("missing") or []
        if missing:
            lines.append("缺失项：" + "；".join(str(item) for item in missing[:6]) + "。")
        actions = event.get("recommended_actions") or []
        if actions:
            lines.append("平台建议：" + "；".join(str(item) for item in actions[:6]) + "。")
        if "非采掘" in str(event.get("activity_status")) or event.get("disposition_status") == "待排除":
            lines.append("这条是负样本：不要把“清表/裸化”写成“非法采矿”，除非后续拿到采矿证据。")
        uncertainty = []
        if "未校准" in str(event.get("score_label")) or "未校准" in str(event.get("score_note")):
            uncertainty.append("规则评分未校准，只用于排序，不代表违法概率。")
        quality = event.get("quality") or {}
        if quality.get("registration_error_m") in (None, "", "未评估"):
            uncertainty.append("影像配准误差未评估；10 m 分辨率看不到小硐口、台阶或机械。")
        if not event.get("permits"):
            uncertainty.append("未接入采矿权/用地审批/生态红线，合规状态不能自动判定。")
        return _result(
            "\n".join(lines),
            citations=[_event_citation(event), {"type": "model-card", "label": "烟台2025试点模型卡", "path": "docs/烟台2025试点模型卡.md"}],
            uncertainty=uncertainty,
            actions=[
                _action("建议补高分影像/现场照片", "review_event", event_id=event.get("id")),
                _action("建议核对采矿许可与用地审批", "check_permit", event_id=event.get("id")),
            ],
            panel={"map": _map_panel([event]), "events": [event]},
        )

    overview = _call(trace, "get_yantai_overview", {}, user)
    events_result = _call(trace, "list_yantai_events", {}, user)
    items = (events_result.get("data") or {}).get("items", []) if events_result.get("ok") else []
    if not events_result.get("ok"):
        return _result(
            f"烟台事件列表暂时不可用：{_tool_summary(events_result)}。",
            uncertainty=["没有工具结果，不编造事件。"],
            panel={"map": _map_panel()},
        )
    lines = [f"先说结论：平台烟台试点当前有 {len(items)} 条事件；先分清“活动判断/合规判断/处置状态”，再决定是否核查。"]
    for event in items:
        lines.append(
            f"- {event.get('id')}｜{event.get('title')}：处置「{event.get('disposition_status')}」，"
            f"活动「{event.get('activity_status')}」，面积 {_fmt(event.get('area_ha'))} 公顷，"
            f"优先级 {event.get('priority')}。"
        )
    negative = [e for e in items if e.get("disposition_status") == "待排除"]
    gaps = [e for e in items if e.get("disposition_status") == "待补资料" or e.get("activity_status") == "无法判断"]
    if negative:
        lines.append(f"其中 {len(negative)} 条是“待排除”负样本；负样本要主动讲，不要为了有案件而建案。")
    if gaps:
        lines.append(f"另有 {len(gaps)} 条是观测/资料缺口，不能给出活动结论。")
    lines.append("如果你要看法条或取证清单，继续问“这条涉及哪些法条、缺什么证据”。")
    uncertainty = [
        "规则评分未校准；10 m 分辨率漏小硐口；未接矿权/用地审批/红线。",
    ]
    if re.search(r"评估|候选|面积|多少|统计", message):
        assessment = _call(trace, "get_p07_assessment", {"limit": 20}, user)
        if assessment.get("ok"):
            data = assessment["data"]
            lines.append(
                f"补充：2025 v2 全年评估为 {data.get('candidate_count')} 个候选 / "
                f"{_fmt(data.get('candidate_area_ha'))} 公顷；候选不是非法采矿认定。"
            )
            uncertainty.append("v2 全年 68/363.28、模型卡 68/75.56、P07 43/24.0 是三套口径，不能混写。")
    return _result(
        "\n".join(lines),
        citations=[_event_citation(event) for event in items[:3]],
        uncertainty=uncertainty,
        actions=[
            _action("建议先看 YT-E-2026-002 的负样本证据", "review_event", event_id="YT-E-2026-002"),
            _action("建议补 YT-E-2026-003 的观测资料", "supplement", event_id="YT-E-2026-003"),
        ],
        panel={"map": _map_panel(items), "events": items},
    )


def _legal_query(message: str, event: dict | None) -> str:
    if "采砂" in message:
        return "采砂"
    if "采矿" in message or "盗采" in message:
        return "采矿"
    if "农田" in message or "清表" in message:
        return "农田清表"
    if event:
        title = str(event.get("title") or "")
        if "清表" in title or "裸化" in title:
            return "农田清表"
        return "采矿"
    text = re.sub(r"[？?，。,.！!：:；;]", " ", message).strip()
    return text[:80] or "采矿"


def _compliance(message: str, case_id: str | None, event_id: str | None, trace: list[dict], user: dict) -> dict:
    event = None
    if event_id:
        event_result = _call(trace, "get_yantai_event", {"event_id": event_id}, user)
        if event_result.get("ok"):
            event = event_result["data"]
    query = _legal_query(message, event)
    search = _call(trace, "search_legal", {"query": query, "limit": 5}, user)
    checklist = _call(trace, "get_legal_checklist", {"query": query, "limit": 5}, user)
    lines = [
        "先说边界：平台 17 条法条都是草稿（draft_requires_legal_review），只能做办案辅助，"
        "不能替代法制审核，也不能输出违法概率或“是否构成犯罪”的结论。",
    ]
    if event and ("非采掘" in str(event.get("activity_status")) or event.get("disposition_status") == "待排除"):
        lines.append(
            f"这条事件本身是负样本（{event.get('activity_status')}）；下面的法条只说明“如果出现采矿证据应查什么”，"
            "不能反过来给农田清表定性。"
        )
    if search.get("ok") and (search["data"].get("items") or []):
        lines.append("可参考的草稿法条：")
        for item in search["data"]["items"][:3]:
            lines.append(
                f"- {item.get('law')} {item.get('article')}（{item.get('heading')}）"
                f"——{item.get('match_reason') or '关键词匹配'}；草稿，需法制复核。"
            )
    else:
        lines.append("平台知识库没有匹配到条目；不补编法条，请法制部门提供现行文本。")
    if checklist.get("ok") and (checklist["data"].get("checklist") or []):
        lines.append("取证清单（平台草稿）：")
        for item in checklist["data"]["checklist"][:6]:
            sources = "、".join(item.get("sources") or [])
            lines.append(f"- {item.get('item')}" + (f"（来源：{sources}）" if sources else ""))
    if event:
        lines.append(f"当前事件的合规判断是「{event.get('compliance_status')}」；不能写成“违法/合法”的确定结论。")
        missing = event.get("missing") or []
        if missing:
            lines.append("还缺：" + "；".join(str(item) for item in missing[:6]) + "。")
    if event and event.get("compliance_status") == "不适用":
        lines.append("结论：活动判断已经否定了采掘变化，合规判断不适用；不要为了走流程硬套法条。")
    else:
        lines.append("结论：现在只能给“合规状态未评估/待补资料”，先补证据，再由法制部门复核。")
    citations = _legal_citations(search.get("data") or {})
    if event:
        citations.append(_event_citation(event))
    return _result(
        "\n".join(lines),
        citations=citations,
        uncertainty=[
            "法条为摘要草稿，没有逐条原文/出处/生效日期，引用前必须核对官方文本。",
            "未接采矿权、用地审批、生态红线，不能自动判断合法/违法。",
        ],
        actions=[
            _action("建议补采矿许可/用地审批查询", "check_permit", event_id=event_id),
            _action("建议补现场照片/GPS/矿产品记录", "supplement", event_id=event_id),
            _action("建议提交法制部门复核", "legal_review", event_id=event_id),
        ],
        panel={"legal": (search.get("data") or {}).get("items", []), "events": [event] if event else []},
    )


def _dispatch(message: str, case_id: str | None, event_id: str | None, trace: list[dict], user: dict) -> dict:
    event = None
    case = None
    uncertainty = []
    if event_id:
        event_result = _call(trace, "get_yantai_event", {"event_id": event_id}, user)
        if not event_result.get("ok"):
            return _result(
                f"没有读到事件 {event_id}：{_tool_summary(event_result)}。",
                uncertainty=["没有事件坐标，未计算到达圈。"],
                panel={"map": _map_panel()},
            )
        event = event_result["data"]
    elif case_id:
        case_result = _call(trace, "get_case", {"case_id": case_id}, user)
        if not case_result.get("ok"):
            return _result(
                f"没有读到案件 {case_id}：{_tool_summary(case_result)}。",
                uncertainty=["没有案件坐标，未计算到达圈。"],
                panel={"map": _map_panel()},
            )
        case = case_result["data"]

    coords = None
    if event and event.get("center_lonlat"):
        coords = event["center_lonlat"]
    elif case and case.get("lon") is not None and case.get("lat") is not None:
        coords = [case["lon"], case["lat"]]
    else:
        match = re.search(r"(\d{2,3}\.\d{3,})\D+(\d{1,2}\.\d{3,})", message)
        if match:
            coords = [float(match.group(1)), float(match.group(2))]
    if not coords:
        return _result(
            "没有可用的点位：请给事件号/案件号，或直接给经纬度（例如 120.222,37.132）。不要用默认点估算到达圈。",
            uncertainty=["没有坐标，未计算到达圈。"],
            panel={"map": _map_panel([event] if event else [], case)},
        )

    arrival = _call(trace, "plan_arrival_circle", {"lon": coords[0], "lat": coords[1], "minutes": 30}, user)
    if not arrival.get("ok"):
        return _result(
            f"到达圈服务暂时不可用：{_tool_summary(arrival)}。不要用直线距离冒充车行时间。",
            uncertainty=["OSRM/缓存不可用，未给出到达圈。"],
            panel={"map": _map_panel([event] if event else [], case)},
        )
    data = arrival["data"]
    radius = data.get("radius_km") or {}
    lines = [
        f"到达圈（30 分钟，{data.get('mode')}）：半径 min {_fmt(radius.get('min'))} km / "
        f"mean {_fmt(radius.get('mean'))} km / max {_fmt(radius.get('max'))} km；"
        f"有效方位 {data.get('valid_bearings')}/36，样本 {data.get('samples')}。"
    ]
    if data.get("degraded"):
        lines.append(f"这是降级结果：{data.get('reason')}。不能当作真实车行时间。")
        uncertainty.append("到达圈已降级，建议改用直线估算或现场问路。")
    cache = data.get("cache") or {}
    if cache.get("hit"):
        lines.append(f"结果来自缓存（{cache.get('age_s')} 秒前），可能不是实时路况。")
    lines.append("平台已有无人机航线规划页；本智能体不自动生成航线，也不承诺“航线可飞”。")
    lines.append("边界：到达圈是估算，未接实时路况、警力部署和道路封控。")
    return _result(
        "\n".join(lines),
        citations=[_event_citation(event)] if event else ([{"type": "case", "id": case.get("id"), "label": case.get("title")}] if case else []),
        uncertainty=uncertainty,
        actions=[
            _action("建议人工确认后派任务", "create_task", case_id=case_id, event_id=event_id),
            _action("建议补现场坐标/道路入口", "supplement", case_id=case_id, event_id=event_id),
        ],
        panel={"map": _map_panel([event] if event else [], case, data)},
    )


def _evidence(message: str, case_id: str | None, event_id: str | None, trace: list[dict], user: dict) -> dict:
    if not case_id:
        cases = _call(trace, "list_cases", {"limit": 10}, user)
        items = (cases.get("data") or {}).get("items", []) if cases.get("ok") else []
        if items:
            lines = ["当前可见案件："]
            for case in items[:10]:
                lines.append(f"- {case.get('case_no') or case.get('id')}｜{case.get('title')}｜{case.get('status')}")
            lines.append("请把案件号发给我，我再校验证据链；不要凭案件标题猜结论。")
            return _result(
                "\n".join(lines),
                citations=[{"type": "case", "id": c.get("id"), "label": c.get("case_no") or c.get("id")} for c in items[:5]],
                uncertainty=["未指定案件，未读取任何证据链。"],
                panel={"case": items[0] if items else None},
            )
        return _result(
            "当前没有可见案件。先在 `/workspace` 建案、上传证据，再回来让我校验证据链。",
            uncertainty=["没有案件数据，不能编造证据链。"],
            panel={},
        )
    case_result = _call(trace, "get_case", {"case_id": case_id}, user)
    if not case_result.get("ok"):
        return _result(
            f"没有读到案件 {case_id}：{_tool_summary(case_result)}。",
            uncertainty=["案件不存在或当前账号无权查看。"],
        )
    case = case_result["data"]
    chain_result = _call(trace, "get_evidence_chain", {"case_id": case_id, "deep": True}, user)
    evidence = case.get("evidence") or []
    lines = [
        f"案件 {case.get('case_no') or case.get('id')}（{case.get('title')}）当前状态：{case.get('status')}；"
        f"证据 {len(evidence)} 份；承办人 {case.get('assignee_name') or '未指派'}。",
    ]
    if chain_result.get("ok"):
        chain = chain_result["data"]
        lines.append(
            f"证据链：valid={chain.get('valid')}，deep={chain.get('deep')}，"
            f"链头 {((chain.get('chain') or {}).get('head') or '—')}，条数 {((chain.get('chain') or {}).get('count') or 0)}。"
        )
        broken = [item for item in (chain.get("items") or []) if item.get("file_ok") is False]
        if broken:
            lines.append(f"发现 {len(broken)} 条文件校验异常：")
            for item in broken[:5]:
                lines.append(f"- {item.get('evidence_id')}：{item.get('file_error') or '文件字节与登记哈希不一致'}")
        elif evidence:
            lines.append("逐条文件 SHA-256 与登记值一致；这只证明“登记后未改动”。")
    else:
        lines.append(f"证据链校验失败：{_tool_summary(chain_result)}。")
    verification = case.get("verification")
    if verification:
        lines.append(f"已有复核结论：{verification.get('verdict')}（{verification.get('verified_by_name') or '—'}）。")
    else:
        lines.append("尚无复核结论；复核只能由 reviewer/admin 在案件工作台提交。")
    gaps = []
    if not evidence:
        gaps.append("没有任何证据")
    if evidence and not any(ev.get("captured_at") for ev in evidence):
        gaps.append("证据缺少拍摄时间")
    if evidence and not any(ev.get("lon") is not None and ev.get("lat") is not None for ev in evidence):
        gaps.append("证据缺少 GPS 坐标")
    if not case.get("checkins"):
        gaps.append("没有到场/签到记录")
    if gaps:
        lines.append("证据缺口：" + "；".join(gaps) + "。")
    lines.append(
        "边界：哈希链只证明登记后文件未改动，不证明拍摄时间/地点/内容真实；"
        "它不是法定电子签章。复核建议只能是 confirmed / excluded / inconclusive，不能代替人工。"
    )
    return _result(
        "\n".join(lines),
        citations=[
            {"type": "case", "id": case.get("id"), "label": case.get("case_no") or case.get("id")},
            {"type": "evidence-chain", "id": case.get("id"), "label": "证据链校验"},
        ],
        uncertainty=["文件完整性 ≠ 证据真实性；未做现场笔录、见证人、鉴定等外部核验。"],
        actions=[
            _action("建议补现场 GPS/时间/见证人", "supplement", case_id=case.get("id")),
            _action("建议由 reviewer 提交复核结论", "record_verification", case_id=case.get("id")),
        ],
        panel={"case": case, "evidence": chain_result.get("data") if chain_result.get("ok") else None},
    )


def _overview(message: str, case_id: str | None, event_id: str | None, trace: list[dict], user: dict) -> dict:
    health = _call(trace, "get_platform_health", {}, user)
    overview = _call(trace, "get_yantai_overview", {}, user)
    events = _call(trace, "list_yantai_events", {}, user)
    lines = []
    if health.get("ok"):
        stats = health["data"].get("case_stats") or {}
        lines.append(
            f"平台在线：案件 {stats.get('total', 0)} 个，证据 {stats.get('evidence', 0)} 份，"
            f"逾期任务 {stats.get('overdue_tasks', 0)} 个。"
        )
    else:
        lines.append(f"案件统计暂时不可用：{_tool_summary(health)}。")
    if overview.get("ok"):
        data = overview["data"]
        lines.append(
            f"烟台试点：{data.get('events_count')} 条事件，数据状态「{data.get('data_status')}」，"
            f"阶段「{data.get('stage')}」。"
        )
        lines.append(str(data.get("disclaimer") or "候选不是违法认定。"))
    items = (events.get("data") or {}).get("items", []) if events.get("ok") else []
    if items:
        lines.append(f"当前 {len(items)} 条事件：" + "；".join(str(e.get("id")) for e in items) + "。")
        lines.append("建议从 P07 的负样本和观测缺口开始问，先看“平台敢说不知道”的部分。")
    lines.append("你可以问：P07 有哪些线索？这条涉及哪些法条、缺什么证据？这个点 30 分钟能到哪？案件证据链完整吗？")
    return _result(
        "\n".join(lines),
        citations=[_event_citation(e) for e in items[:3]],
        uncertainty=["平台数据包含真实 Sentinel-2 与演示案件；规则评分未校准，法条为草稿。"],
        actions=[
            _action("看烟台负样本", "ask", prompt="P07 有哪些线索？哪些是负样本？"),
            _action("看证据链", "ask", prompt="案件证据链完整吗？"),
        ],
        panel={"map": _map_panel(items), "events": items},
    )


def run_agent(
    message: str,
    user: dict,
    case_id: str | None = None,
    event_id: str | None = None,
    session_id: str | None = None,
) -> dict:
    message = (message or "").strip()
    if not message:
        raise ValueError("消息不能为空")
    case_id, event_id = _extract_ids(message, case_id, event_id)
    intent = _classify(message, case_id, event_id)
    trace: list[dict] = []
    handlers = {
        "discovery": _discovery,
        "compliance": _compliance,
        "dispatch": _dispatch,
        "evidence": _evidence,
        "overview": _overview,
    }
    try:
        out = handlers[intent](message, case_id, event_id, trace, user)
    except Exception as exc:  # noqa: BLE001 - 工作流异常要转成可读回答
        out = _result(
            f"工作流执行失败：{exc}。本次没有生成结论，请稍后重试。",
            uncertainty=["内部错误；没有工具结果时不编造。"],
        )
    response = {
        "session_id": session_id or uuid.uuid4().hex[:12],
        "intent": intent,
        "mode": "workflow",
        "answer": out["answer"],
        "citations": out.get("citations") or [],
        "uncertainty": out.get("uncertainty") or [],
        "suggested_actions": out.get("suggested_actions") or [],
        "panel": out.get("panel") or {},
        "tool_trace": trace,
        "context": {"case_id": case_id, "event_id": event_id},
        "as_of": _now(),
        "disclaimer": DISCLAIMER,
    }
    if agent_llm.enabled():
        refined = agent_llm.refine(message, response["answer"], [item.get("data") for item in trace])
        if refined:
            response["answer"] = refined
            response["mode"] = "workflow+llm"
        else:
            response["uncertainty"].append("模型改写未启用或失败，已使用工作流回答。")
    _audit({
        "at": response["as_of"],
        "session_id": response["session_id"],
        "user": user.get("username"),
        "role": user.get("role"),
        "message": message[:500],
        "intent": intent,
        "mode": response["mode"],
        "tools": [
            {"tool": item.get("tool"), "ok": item.get("ok"), "elapsed_ms": item.get("elapsed_ms")}
            for item in trace
        ],
        "answer_chars": len(response["answer"]),
    })
    return response


def _audit(record: dict) -> None:
    try:
        path = case_store.INSTANCE / "agent_audit.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with _AUDIT_LOCK:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError:
        # 审计失败不能阻断回答；P1 再接正式审计表。
        pass


@router.get("/me")
def me(user: dict = Depends(agent_auth)):
    return {
        "ok": True,
        "user": case_store.public_user(user),
        "tools": agent_tools.tool_schemas(),
        "llm_enabled": agent_llm.enabled(),
        "mode": "workflow+llm" if agent_llm.enabled() else "workflow",
        "disclaimer": DISCLAIMER,
    }


@router.get("/tools")
def tools(user: dict = Depends(agent_auth)):
    return {"ok": True, "tools": agent_tools.tool_schemas()}


@router.get("/openapi.json")
def openapi(request: Request):
    """给 AgentArts/OpenAPI 导入用的最小 schema；schema 本身不含数据，公开可读。"""
    proto = request.headers.get("x-forwarded-proto", "http").split(",")[0].strip()
    host = request.headers.get("host") or request.url.netloc
    base = f"{proto}://{host}"
    paths: dict[str, Any] = {}
    for name, spec in agent_tools.TOOL_SPECS.items():
        schema = spec.get("inputSchema") or {"type": "object", "properties": {}}
        paths[f"/api/agent/tools/{name}"] = {
            "post": {
                "operationId": name,
                "summary": spec["description"][:80],
                "description": spec["description"],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": schema}},
                },
                "responses": {
                    "200": {
                        "description": "工具结果",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    }
                },
            }
        }
    return {
        "openapi": "3.0.3",
        "info": {"title": "警务遥感 Agent Tools", "version": "0.1.0"},
        "servers": [{"url": base}],
        "paths": paths,
        "components": {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}},
        "security": [{"bearerAuth": []}],
    }


@router.post("/tools/{tool_name}")
def call_tool_by_path(
    tool_name: str,
    body: dict[str, Any] | None = None,
    user: dict = Depends(agent_auth),
):
    """OpenAPI 导入时每个工具一个独立路径；参数直接放在 body。"""
    if tool_name not in agent_tools.TOOL_SPECS:
        raise HTTPException(404, f"未知工具：{tool_name}")
    return agent_tools.call_tool(tool_name, body or {}, user)


@router.post("/tool")
def call_tool(body: ToolIn, user: dict = Depends(agent_auth)):
    """MCP Server 的统一工具入口；只接受注册表里的只读工具。"""
    if body.name not in agent_tools.TOOL_SPECS:
        raise HTTPException(404, f"未知工具：{body.name}")
    return agent_tools.call_tool(body.name, body.arguments, user)


@router.post("/chat")
async def chat(body: ChatIn, user: dict = Depends(agent_auth)):
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(run_agent, body.message, user, body.case_id, body.event_id, body.session_id),
            timeout=45,
        )
    except asyncio.TimeoutError as exc:
        raise HTTPException(504, "智能体执行超时；请缩小问题范围或稍后重试") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc