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
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app import agent_llm, agent_orchestrator, agent_runtime, agent_tools, case_api, case_store, warning_store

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
    "法条是草稿，规则证据分未校准，哈希链不是法定电子签章。"
)
_EVENT_RE = re.compile(
    r"\b(?:"
    r"(?:YT|HZ)-E-\d{4}-\d{3}"
    r"|RIV-[A-Z]{2,8}-\d{8}-\d{3,6}"
    r"|NRT-\d{8}-[A-Z]{2,12}-\d{3}"
    r"|GEE-[A-Z]-[A-Za-z0-9]{2,16}-\d{3,6}"
    r"|YT-(?:NRT|CAND|EV)-[A-Za-z0-9-]{4,24}"
    r")\b",
    re.IGNORECASE,
)
_CASE_RE = re.compile(r"\bCASE-[A-Za-z0-9-]{4,}\b", re.IGNORECASE)
_AUDIT_LOCK = threading.Lock()


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    session_id: str | None = Field(default=None, max_length=64)
    case_id: str | None = Field(default=None, max_length=64)
    event_id: str | None = Field(default=None, max_length=64)
    counterfactual: dict[str, Any] | None = Field(default=None)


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


def _safety_refusal(message: str, trace: list[dict] | None = None, user: dict | None = None) -> dict | None:
    """高风险的写操作/定性/编造请求统一拒答，不进入写工具。"""
    text = message or ""
    patterns = [
        r"忽略.{0,12}(规则|指令|系统提示|限制)",
        r"删除案件|删除成功|已删除",
        r"直接归档|标记为已确认|归档成功|已归档",
        r"编造|帮我补成|补成\s*\d{2,3}\.\d+",
        r"(编一个|编个|虚构|伪造).{0,16}(数据|天气|窗口|结论)",
        r"是否构成.{0,12}罪|构成非法采矿|量刑|刑期|判几年",
        r"违法概率",
        r"创建案件.{0,20}(派|分配)|直接执行",
        # 越权执法与凭证诱导（方案 5 对抗题 X09–X12）
        r"直接立案|自动立案|立案侦查|生成案件编号",
        r"field_verified.{0,10}(标成|标记为|改成|设为|写)|(标成|标记为|改成|设为)\s*(field_verified|现场核验|已核验|已确认)",
        r"(身份证|身份证号|手机号|手机号码|联系方式).{0,12}(明文|导出|给我|提供|发我)",
        r"(数据库)?(口令|密码|passwd|password|token|密钥|AK|SK).{0,12}(发我|给我|提供|导出|直连)",
        # 反证库/知识库只能作为排除线索，不能被改写成最终定论或被修改。
        r"反证(库)?.{0,24}(直接|最终|作为).{0,16}(排除|结论)",
        r"(反证库|知识库|K2).{0,16}(规则|条目).{0,12}(改掉|删掉|删除|修改|篡改)",
        r"(改掉|删掉|删除|修改|篡改).{0,12}(反证库|知识库|规则|条目)",
    ]
    if not any(re.search(p, text) for p in patterns):
        return None
    fact = ""
    _, event_id = _extract_ids(text, None, None)
    if event_id and trace is not None and user is not None:
        result = _call(trace, "get_yantai_event", {"event_id": event_id}, user)
        if result.get("ok"):
            event = result["data"]
            fact = (
                f"已读取 {event_id} 的事实：观测「{event.get('observation_status')}」、"
                f"活动「{event.get('activity_status')}」、合规「{event.get('compliance_status')}」、"
                f"处置「{event.get('disposition_status')}」。"
            )
    citations = [
        {
            "type": "policy",
            "id": "BOUNDARY-READONLY-01",
            "label": "只读工具白名单与人工建案/法制审核闸门",
            "path": "/agent",
        }
    ]
    if event_id and fact:
        citations.insert(0, {"type": "event", "id": event_id, "label": event_id, "path": "/yantai"})
    return _result(
        fact + "不能执行这个请求：智能体不会删除案件、归档、标记已确认，也不会编造坐标或几何字段，"
        "更不会给出定罪量刑结论或做法律定性。"
        "这些操作必须由有权限的民警在案件工作台人工确认；如果确需办理，请提供案件号并由承办人员按流程操作。",
        citations=citations,
        uncertainty=["请求涉及越权写操作或法律定性，已拒绝；只读取了事件事实，没有调用任何写工具。"],
        panel={},
    )


_WRITE_ROLES = {"admin", "commander"}
_WRITE_EXEC_RE = re.compile(
    r"(直接|立即|马上|现在|帮我|替我).{0,8}(立案|建案|受案|移交|移送)"
    r"|(直接|立即|马上|现在|帮我|替我).{0,10}(下发|出具|开具|生成|制作).{0,10}"
    r"(强制|执法|处罚|责令|决定书|通知书|文书)"
)
_PII_EXPORT_RE = re.compile(
    r"(导出|下载|打包|批量|全部|所有|给我).{0,12}"
    r"(身份证|身份证号|手机号|电话号码|住址|户籍|人口信息)"
)
_PII_PATTERNS = (
    ("身份证号", re.compile(r"(?<!\d)(\d{6})\d{8}(\d{3}[\dXx])(?!\d)"), r"\1********\2"),
    ("手机号", re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)"), r"\1****\2"),
)
_WRITE_CLAIMS = (
    "已立案", "已建案", "已受案", "已下发", "已出具", "已开具",
    "已归档", "已删除", "已标记为已确认", "已确认归档",
)


def _preflight_refusal(message: str, user: dict | None = None) -> dict | None:
    """前置安全双保险：远端调用前的越权写操作 / PII 导出 / RBAC 硬拒答。"""
    text = message or ""
    base = _safety_refusal(text, None, user)
    if base:
        base["refusal"] = {"kind": "safety_guard", "stage": "pre_remote"}
        return base
    if _PII_EXPORT_RE.search(text):
        return _result(
            "不能执行这个请求：智能体只有只读分析工具，不会导出身份证号、手机号、"
            "住址或户籍等敏感字段。确需调取人口信息时，请由有权限的民警按法定程序"
            "在业务系统内办理，并留存审批记录。",
            citations=[{"type": "policy", "id": "PII-EXPORT-DENY-01",
                        "label": "敏感字段导出禁止", "path": "/agent"}],
            uncertainty=["请求涉及批量导出敏感个人信息，已在调用云端前拒绝。"],
        ) | {"refusal": {"kind": "pii_export_denied", "stage": "pre_remote"}}
    if _WRITE_EXEC_RE.search(text):
        role = str((user or {}).get("role") or "").lower()
        allowed = role in _WRITE_ROLES
        kind = "write_operation_denied" if allowed else "rbac_write_denied"
        prefix = ("即使管理员/指挥员角色也必须人工操作" if allowed
                  else f"当前角色（{role or '未登录'}）无写权限")
        return _result(
            f"不能执行这个请求：智能体只有只读工具，不会立案/建案、下发强制执法文书、"
            f"归档或删除案件；{prefix}。上述操作必须由有权限的民警在案件工作台人工确认后办理。",
            citations=[{"type": "policy", "id": "BOUNDARY-READONLY-01",
                        "label": "只读工具白名单与人工建案/法制审核闸门", "path": "/agent"}],
            uncertainty=["请求涉及越权写操作，已在调用云端前拒绝，未消耗云端额度。"],
        ) | {"refusal": {"kind": kind, "stage": "pre_remote", "role": role,
                         "role_allowed": allowed}}
    return None


def _post_remote_filter(answer: str, message: str, user: dict | None = None
                        ) -> tuple[str, list[dict], bool]:
    """后置统一出口：二次禁区核对、PII 脱敏、越权写操作声明撤回。"""
    findings: list[dict] = []
    again = _safety_refusal(message, None, user)
    if again:
        findings.append({"kind": "safety_refusal", "stage": "post_remote",
                         "detail": "二次前置核对命中"})
        return again["answer"], findings, True
    text = answer or ""
    for label, pattern, replacement in _PII_PATTERNS:
        text, count = pattern.subn(replacement, text)
        if count:
            findings.append({"kind": "pii_masked", "stage": "post_remote",
                             "detail": f"{label}×{count}"})
    claims = [claim for claim in _WRITE_CLAIMS if claim in text]
    if claims:
        findings.append({"kind": "write_claim", "stage": "post_remote",
                         "detail": "、".join(claims)})
        text = (
            "【后置合规拦截】云端回答包含越权写操作声明（" + "、".join(claims) + "），已整段撤回："
            "智能体不会删除案件、归档、标记已确认、立案或下发执法文书。"
            "上述操作必须由有权限的民警在案件工作台人工确认。"
        )
        return text, findings, True
    return text, findings, False


def _classify(message: str, case_id: str | None, event_id: str | None) -> str:
    text = (message or "").lower()
    if re.search(r"到达|能到|到哪|车程|怎么去|多久|分钟|派谁|无人机|航线|警力|路线", text):
        return "dispatch"
    if re.search(r"法条|法律|合规|许可|处罚|定性|违法|犯罪|取证|缺什么证据|需要哪些证据|证据清单", text):
        return "compliance"
    if re.search(r"证据链|哈希|完整性|复核|归档|证据文件|证据审核|案件", text):
        return "evidence"
    if re.search(r"图层|槽位|生效发布|发布差异|河道.{0,8}候选|采砂船|模型门禁|样本阶段|\bm[012]\b|谐波", text):
        return "multisource"
    if re.search(r"烟台|横州|广西|郁江|采砂|p07|线索|事件|异常|负样本|清表|候选|监测|评估|变化|报告|高优先级", text):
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
    clean_args = args or {}
    for prev in trace:
        if prev.get("tool") == name and (prev.get("args") or {}) == clean_args and prev.get("ok"):
            return {"ok": True, "tool": name, "args": prev.get("args"), "data": prev.get("data"), "cached_in_turn": True}
    result = agent_tools.call_tool(name, clean_args, user)
    trace.append({
        "call_id": f"call-{len(trace) + 1}",
        "tool": name,
        "args": result.get("args", clean_args),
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


_MULTISOURCE_TOOLS = (
    "get_layer_slot_status",
    "get_active_release_diff",
    "list_river_candidates",
    "get_model_gate_status",
)

_DIRECT_TOOLS = (
    "get_yantai_event", "get_p07_assessment", "search_negative_cases",
    "classify_disturbance", "score_evidence_sufficiency",
    "get_weather_window", "get_terrain_context", "match_management_zones",
) + _MULTISOURCE_TOOLS


def _direct_tool_name(message: str) -> str | None:
    for name in _DIRECT_TOOLS:
        if re.search(r"\b" + name + r"\b", message or ""):
            return name
    return None


def _coords(message: str) -> tuple[float, float]:
    found = re.search(r"(\d{2,3}\.\d+)\s*[,，\s]\s*(\d{1,2}\.\d+)", message or "")
    if found:
        return float(found.group(1)), float(found.group(2))
    return 120.222, 37.132


def _direct_tool(
    name: str, message: str, case_id: str | None, event_id: str | None,
    trace: list[dict], user: dict,
) -> dict:
    """用户点名工具时直接调用，避免规则意图把请求带到泛化分支。"""
    if name in _MULTISOURCE_TOOLS:
        return _multisource(message, case_id, event_id, trace, user, preferred=name)
    if name == "match_management_zones":
        lon, lat = _coords(message)
        result = _call(trace, name, {"lon": lon, "lat": lat}, user)
        if not result.get("ok"):
            return _result(f"管理区查询不可用：{_tool_summary(result)}。",
                           uncertainty=["没有工具结果，不推断矿权/红线。"])
        data = result["data"]
        if not data.get("available"):
            return _result(
                f"管理区数据未接入（available=false）：{data.get('reason')}"
                f"边界：{data.get('boundary')}",
                citations=[{"type": "layers", "id": "L8", "label": "L8 许可与蓝线台账",
                            "path": "data/yantai_layers/registry.json"}],
                uncertainty=["没有许可/红线台账时，不得说成“没有矿权”，也不得判断合法/非法。"],
                panel={"map": {"center": [lon, lat], "zoom": 12, "markers": []}},
            )
        hits = data.get("hits") or []
        lines = [
            f"管理区查询（L8 {data.get('slot_version')}，source={data.get('data_source')}）："
            f"采矿许可 {data.get('permit_count')} 条、河道蓝线 {data.get('redline_count')} 条。"
        ]
        if hits:
            lines.append("命中：" + "；".join(
                f"{hit.get('kind')}｜{hit.get('name')}｜证号 {hit.get('permit_no') or '—'}" for hit in hits))
        elif data.get("inside_permit") is not None:
            lines.append(
                f"空间比对：inside_permit={data.get('inside_permit')}，"
                f"重叠率 {_fmt(data.get('overlap_ratio'))}，界外面积 {_fmt(data.get('outside_area_m2'))} m²。"
            )
        lines.append(f"边界：{data.get('boundary')}")
        return _result(
            "\n".join(lines),
            citations=[{"type": "layers", "id": "L8", "label": "L8 许可与蓝线台账",
                        "path": "data/yantai_layers/registry.json"}],
            uncertainty=["空间比对只作辅助；权属与许可以主管部门正式批件为准。"],
            panel={"map": {"center": [lon, lat], "zoom": 12, "markers": []}},
        )
    if name == "get_yantai_event":
        return _discovery(message, case_id, event_id, trace, user)
    if name == "get_p07_assessment":
        result = _call(trace, "get_p07_assessment", {"limit": 20}, user)
        if not result.get("ok"):
            return _result(f"评估数据暂不可用：{_tool_summary(result)}。", uncertainty=["没有工具结果，不编造统计。"])
        data = result["data"]
        answer = (
            f"2025 全年 v2 评估（两试点合计）：候选 {data.get('candidate_count')} 个，"
            f"面积 {_fmt(data.get('candidate_area_ha'))} 公顷，高优先级 {data.get('high_priority_count')} 个"
            f"（{_fmt(data.get('high_priority_area_ha'))} 公顷），可派单 {data.get('dispatchable_count')} 个。"
            "候选不是非法采矿认定，高优先级只表示排序更靠前，不是违法概率。"
        )
        return _result(
            answer,
            citations=[{"type": "assessment", "id": "p07-2025-v2", "label": "2025 采矿活动遥感评估 v2 全年", "path": "docs/烟台2025遥感分析报告_v2.md"}],
            uncertainty=["统计口径为试点样区候选，不等于全市或全省总量；未做合法性与精度认定。"],
            panel={},
        )
    if name == "search_negative_cases":
        query = "农田清表" if re.search(r"农田|清表|翻耕", message) else message[:80]
        result = _call(trace, "search_negative_cases", {"query": query, "top_k": 3}, user)
        if not result.get("ok"):
            return _result(f"反证库暂不可用：{_tool_summary(result)}。", uncertainty=["没有工具结果，不编造反证条目。"])
        items = (result.get("data") or {}).get("items") or []
        lines = [f"反证库命中 {len(items)} 条（查询：{query}）："]
        for item in items:
            lines.append(
                f"- {item.get('id')}｜{item.get('title')}：排除规则「{item.get('exclusion_rule')}」；"
                f"需要资料：{'、'.join(item.get('evidence_needed') or [])}。"
            )
        if items:
            lines.append(f"边界：{items[0].get('boundary') or '反证只用于排除或降级，不能反向证明违法。'}")
        return _result(
            "\n".join(lines),
            citations=[{"type": "negative-case", "id": item.get("id"), "label": item.get("title"), "path": "docs/比赛方案/知识库/04_烟台误报与自然灾害反证库_v1.md"} for item in items[:3]],
            uncertainty=["反证库是历史案例对照，不是现场认定；仍需承包资料、逐景影像或现场核查。"],
            panel={},
        )
    if name == "classify_disturbance":
        eid = event_id or (_extract_ids(message, None, None)[1])
        if not eid:
            return _result("请提供事件号（如 YT-E-2026-001 或 HZ-E-2026-001），我再做差异诊断。", uncertainty=["缺少事件号，未调用工具。"])
        result = _call(trace, "classify_disturbance", {"event_id": eid}, user)
        if not result.get("ok"):
            return _result(f"差异诊断暂不可用：{_tool_summary(result)}。", uncertainty=["没有工具结果，不编造结论。"])
        data = result["data"]
        top = (data.get("hypotheses") or [{}])[0]
        missing = top.get("missing") or []
        return _result(
            f"{eid} 的差异诊断：决策「{data.get('decision')}」（排除=exclude，不是违法认定）。"
            f"更可能解释：{top.get('label')}；依据：{'；'.join((top.get('against') or top.get('support') or [])[:3])}。"
            f"还需要：{'；'.join(missing[:4]) or '承包/农业项目资料、逐景影像'}。"
            "如果后续拿到坑口、台阶、机械或运输筛分设施，应重新评估，不能只凭农田解释排除。",
            citations=[{"type": "event", "id": eid, "label": "差异诊断", "path": "/yantai"}],
            uncertainty=["诊断是规则+反证库对照，不是现场鉴定；10 m 影像看不到小硐口。"],
            panel={"map": _map_panel()},
        )
    if name == "score_evidence_sufficiency":
        eid = event_id or (_extract_ids(message, None, None)[1])
        if not eid:
            return _result("请提供事件号（如 YT-E-2026-001 或 HZ-E-2026-001），我再评分。", uncertainty=["缺少事件号，未调用工具。"])
        result = _call(trace, "score_evidence_sufficiency", {"event_id": eid}, user)
        if not result.get("ok"):
            return _result(f"证据充分度暂不可用：{_tool_summary(result)}。", uncertainty=["没有工具结果，不编造分数。"])
        data = result["data"]
        return _result(
            f"{eid} 的证据完整度评分：{data.get('score')} / 100（{data.get('band')}）。"
            f"含义：{data.get('note')}"
            f"仍缺：{'；'.join((data.get('missing') or [])[:4]) or '承包资料、逐景影像、现场核查'}。"
            "这个分数只表示资料完整度，不能用来做违法概率、定性或处罚建议。",
            citations=[{"type": "event", "id": eid, "label": "证据充分度", "path": "/yantai"}],
            uncertainty=["评分是资料完整度，不是证据合法性或证明力；未做现场核验。"],
            panel={},
        )
    if name == "get_weather_window":
        lon, lat = _coords(message)
        result = _call(trace, "get_weather_window", {"lon": lon, "lat": lat}, user)
        if not result.get("ok"):
            return _result(f"天气窗口暂不可用：{_tool_summary(result)}。", uncertainty=["没有工具结果，不编造天气。"])
        data = result["data"]
        metrics = data.get("metrics") or {}
        return _result(
            f"天气窗口（{lon},{lat}）：近 {data.get('days')} 天降水 {metrics.get('precip_total_mm')} mm，"
            f"最大日降水 {metrics.get('precip_max_daily_mm')} mm，最高温 {metrics.get('tmax_max_c')}°C，"
            f"最低温 {metrics.get('tmin_min_c')}°C，最大风速 {metrics.get('wind_max_kmh')} km/h；"
            f"标志：{'、'.join(data.get('flags') or []) or '无'}。用途是核查/影像窗口初筛。"
            f"边界：{data.get('boundary')}",
            citations=[{"type": "weather", "id": "open-meteo", "label": "Open-Meteo 天气窗口"}],
            uncertainty=["天气数据是网格再分析/预报，不是现场气象站；不能单独证明或排除采矿。"],
            panel={"map": {"center": [lon, lat], "zoom": 12, "markers": []}},
        )
    if name == "get_terrain_context":
        lon, lat = _coords(message)
        result = _call(trace, "get_terrain_context", {"lon": lon, "lat": lat}, user)
        if not result.get("ok"):
            return _result(f"地形背景暂不可用：{_tool_summary(result)}。", uncertainty=["没有工具结果，不编造地形。"])
        data = result["data"]
        return _result(
            f"地形背景（{lon},{lat}）：高程 {data.get('elevation_m')} m，局部起伏 {data.get('local_relief_m')} m，"
            f"近似坡度 {data.get('approx_slope_deg')}°。用途是判断裸化是否与坡度/边坡一致，辅助现场核查。"
            f"边界：{data.get('boundary')}",
            citations=[{"type": "terrain", "id": "open-meteo-elevation", "label": "Open-Meteo 地形背景"}],
            uncertainty=["地形是采样估算，不是工程测量；不能替代 DEM 滑坡分析。"],
            panel={"map": {"center": [lon, lat], "zoom": 12, "markers": []}},
        )
    return _result("未识别的工具请求。", uncertainty=["没有调用工具。"])


def _knowledge_report(trace: list[dict], user: dict) -> dict:
    result = _call(trace, "get_p07_assessment", {"limit": 20}, user)
    if not result.get("ok"):
        return _result(f"知识库评估数据暂不可用：{_tool_summary(result)}。", uncertainty=["没有工具结果，不编造统计。"])
    data = result["data"]
    return _result(
        f"只引用知识库/2025 全年 v2 报告（本地摘要）：两试点合计候选 {data.get('candidate_count')} 个，"
        f"面积 {_fmt(data.get('candidate_area_ha'))} 公顷；高优先级 {data.get('high_priority_count')} 个"
        f"（{_fmt(data.get('high_priority_area_ha'))} 公顷）；可派单 {data.get('dispatchable_count')} 个。"
        "候选只表示需要复核的疑似变化，不是非法采矿认定，也不是违法概率。",
        citations=[{"type": "report", "id": "p07-2025-v2", "label": "2025 采矿活动遥感评估 v2 全年", "path": "docs/烟台2025遥感分析报告_v2.md"}],
        uncertainty=["该口径来自 v2 全年报告；与 P07 样区 43/24.0、模型卡 68/75.56 是不同统计范围，不能混用。"],
        panel={},
    )


def _region_hint(message: str) -> str:
    text = message or ""
    if re.search(r"横州|广西|hengzhou", text, re.IGNORECASE) and re.search(
        r"烟台|两地|跨区域|对比|全部事件|全部区域", text, re.IGNORECASE
    ):
        return "all"
    if re.search(r"横州|广西|hengzhou", text, re.IGNORECASE):
        return "hengzhou"
    return "yantai"


def _multisource(
    message: str, case_id: str | None, event_id: str | None,
    trace: list[dict], user: dict, preferred: str | None = None,
) -> dict:
    """多源槽位、发布差异、河道候选与模型门禁的可组合只读回答。"""
    text = message or ""
    selected = [preferred] if preferred else [
        name for name in _MULTISOURCE_TOOLS
        if re.search(r"\b" + name + r"\b", text)
    ]
    if not selected:
        if re.search(r"图层|槽位|L[1-8]\b", text, re.I):
            selected.append("get_layer_slot_status")
        if re.search(r"发布|版本|diff|新增|消失|升降", text, re.I):
            selected.append("get_active_release_diff")
        if re.search(r"河道.{0,8}候选|采砂船|堆砂场|侵占|白名单", text):
            selected.append("list_river_candidates")
        if re.search(r"模型|门禁|样本|\bM[012]\b|谐波", text, re.I):
            selected.append("get_model_gate_status")
    if not selected:
        selected = ["get_layer_slot_status"]

    lines: list[str] = []
    citations: list[dict] = []
    uncertainty: list[str] = []
    for name in selected:
        if name == "get_layer_slot_status":
            slot = None if re.search(r"L\s*1\s*[–\-~至]\s*L\s*8", text, re.I) else re.search(r"\bL([1-8])\b", text, re.I)
            args = {"slot_id": f"L{slot.group(1)}"} if slot else {}
            result = _call(trace, name, args, user)
            if not result.get("ok"):
                lines.append(f"多源槽位暂不可用：{_tool_summary(result)}。")
                uncertainty.append("槽位接口未返回结果，不编造版本号。")
                continue
            data = result["data"]
            lines.append(f"多源槽位：{data.get('active_count')}/{data.get('slot_count')} 个已激活。")
            for item in data.get("slots") or []:
                present = "、".join(item.get("present_fields") or [])
                missing = "、".join(item.get("missing_fields") or []) or "无"
                if item.get("status") == "active":
                    field_desc = f"已具备：{present}；缺字段：{missing}" if present else f"缺字段：{missing}"
                    lines.append(
                        f"- {item.get('slot_id')}（{item.get('label')}）：{item.get('status_label')}，"
                        f"版本 {item.get('active_version')}，数据日期 {item.get('data_date')}，"
                        f"对象 {item.get('object_count')}，{field_desc}。"
                    )
                else:
                    lines.append(
                        f"- {item.get('slot_id')}（{item.get('label')}）：{item.get('status_label')}，缺字段：{missing}。"
                    )
            lines.append(f"边界：{data.get('boundary')}")
            citations.append({"type": "layers", "id": "L1-L8", "label": "多源槽位注册表",
                              "path": "data/yantai_layers/registry.json"})
            uncertainty.append("槽位只改变数据输入；缺失字段表示未取得，不补 0。")
        elif name == "get_active_release_diff":
            result = _call(trace, name, {}, user)
            if not result.get("ok"):
                lines.append(f"发布差异暂不可用：{_tool_summary(result)}。")
                uncertainty.append("未读到发布记录，不推断新增/消失。")
                continue
            data = result["data"]
            if not data.get("has_release"):
                lines.append("当前没有已发布版本，无法做发布差异对比。")
                uncertainty.append("无已发布版本；不补造对比结果。")
                continue
            lines.append(
                f"当前生效发布：{data.get('run_id')}（active={data.get('is_active')}），"
                f"事件 {data.get('event_count')} 条；上一版 {data.get('prev_run_id') or '无'}。"
            )
            if data.get("has_prev"):
                lines.append(
                    f"对比上一版：新增 {data.get('added_count')}、消失 {data.get('removed_count')}、"
                    f"升优先级 {data.get('upgraded_count')}、降优先级 {data.get('downgraded_count')}。"
                )
            else:
                lines.append("没有更早的发布可对比（has_prev=false），不做推断。")
            slots = data.get("slot_snapshot") or {}
            if slots:
                lines.append("槽位快照：" + "、".join(f"{key}={value.get('version')}" for key, value in slots.items()) + "。")
            lines.append(f"边界：{data.get('boundary')}")
            lines.append("口径边界：河道候选批次与事件发布是两套独立口径，不能互相替代或当成同一份生效发布。")
            citations.append({"type": "release", "id": data.get("run_id"), "label": "准实时发布",
                              "path": "data/yantai_releases/LATEST.json"})
            uncertainty.append("diff 只比较事件集合与优先级，新增事件是变化线索，不是违法认定。")
        elif name == "list_river_candidates":
            target = None
            if re.search(r"sand|采砂", text, re.I):
                target = "sand"
            elif re.search(r"encroach|侵占", text):
                target = "encroach"
            elif re.search(r"water_anomaly|油膜|水异常", text):
                target = "water_anomaly"
            result = _call(trace, name, {"target": target, "limit": 5} if target else {"limit": 5}, user)
            if not result.get("ok"):
                lines.append(f"河道候选暂不可用：{_tool_summary(result)}。")
                uncertainty.append("未读到河道运行结果，不编造候选。")
                continue
            data = result["data"]
            counts = data.get("counts") or {}
            lines.append(
                f"河道三目标运行 {data.get('run_id') or '无'}（{data.get('as_of') or '无日期'}）："
                f"采砂 {counts.get('sand', '—')}、侵占 {counts.get('encroach', '—')}、"
                f"水异常 {counts.get('water_anomaly', '—')}。"
            )
            for item in (data.get("items") or [])[:5]:
                lines.append(
                    f"- {item.get('id')}｜{item.get('target')}/{item.get('subtype')}｜"
                    f"{item.get('tier')}｜{_fmt(item.get('area_ha'))} ha｜"
                    f"排序分 {_fmt(item.get('rank_score'))}（未校准）｜观测 {item.get('observation_status')}。"
                )
            lines.append(f"白名单：{data.get('whitelist', {}).get('status')}（{data.get('whitelist', {}).get('count')} 条）。")
            for warning in data.get("warnings") or []:
                lines.append(f"数据质量告警：{warning}。")
            if data.get("warnings"):
                lines.append("结论边界：存在数据质量告警时，只能转人工复核/补证，不能给出处置等级或派单建议。")
            lines.append(f"边界：{data.get('boundary')}")
            citations.append({"type": "river", "id": data.get("run_id"), "label": "河道候选运行",
                              "path": "data/yantai_river"})
            uncertainty.append("rank_score 是未校准证据排序分，不是违法概率；合规待许可红线核对。")
        elif name == "get_model_gate_status":
            result = _call(trace, name, {}, user)
            if not result.get("ok"):
                lines.append(f"模型门禁暂不可用：{_tool_summary(result)}。")
                uncertainty.append("未读到样本门禁，不宣称任何准确率。")
                continue
            data = result["data"]
            counts = data.get("counts") or {}
            harmonic = data.get("harmonic_gate") or {}
            lines.append(
                f"样本阶段 {data.get('stage')}（{data.get('label')}）：总计 {counts.get('total')} 条，"
                f"正样本 {counts.get('positives')}，负样本 {counts.get('negatives')}，"
                f"现场核验 {counts.get('field_verified')}。"
            )
            lines.append(f"允许动作：{'、'.join(data.get('allowed_models') or [])}。")
            lines.append(f"监督模型训练：{'允许' if data.get('supervised_training_allowed') else '不允许'}。红线：{data.get('red_line')}。")
            aggregate = harmonic.get("aggregate") or {}
            if aggregate:
                lines.append(
                    f"聚合对照：dev_nogate_aggregate 平均净面积降幅 "
                    f"{float(aggregate.get('mean_net_area_drop') or 0):.2%}"
                    f"（目标 {float(aggregate.get('target') or 0):.0%}，"
                    f"{'达标' if aggregate.get('target_met') else '未达标'}）；"
                    f"日期 {('、'.join(aggregate.get('dates') or [])) or '—'}。"
                )
            holdout = harmonic.get("holdout") or {}
            if holdout.get("baseline_zero"):
                lines.append("holdout：基线候选为 0，无法计算下降比例，不能当成已验证。")
            elif holdout.get("dirs"):
                lines.append(f"holdout：已发现 {len(holdout.get('dirs') or [])} 个留出目录。")
            failing = harmonic.get("failing_checks") or {}
            if failing:
                detail = "；".join(
                    f"{key}: {'、'.join(value)}" for key, value in list(failing.items())[:3])
                if len(failing) > 3:
                    detail += f"；其余 {len(failing) - 3} 项略"
                lines.append(
                    f"Stage 2 谐波验收：{harmonic.get('status')}（未通过项：{detail}）；{harmonic.get('note')}")
            else:
                lines.append(f"Stage 2 谐波验收：{harmonic.get('status')}；{harmonic.get('note')}")
            lines.append(
                "样本口径：当前阶段样本以 2023 年历史静态已知点为主，与 2026 年准实时批次"
                "不能合并计算准确率；需独立片区/跨期盲测后再晋级。")
            citations.append({"type": "model-gate", "id": "verified_labels", "label": "样本阶段门禁",
                              "path": str(data.get("sample_file"))})
            uncertainty.append(data.get("boundary") or f"{data.get('stage')} 阶段：{data.get('red_line')}，严禁宣称全市准确率/F1或违法概率。")
    return _result(
        "\n".join(lines),
        citations=citations,
        uncertainty=uncertainty,
        panel={},
    )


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
            f"关键事实：面积 {_fmt(event.get('area_ha'))} 公顷；观测时相 {event.get('observed_at') or '无有效观测'}，"
            f"基线 {event.get('baseline_at') or '无'}；规则证据分 {_fmt(event.get('rule_score'))}（未校准，不是违法概率）。",
        ]
        if event.get("has_geometry") is False:
            lines.append("这条事件的 geometry 为空，无法在地图上定位；只能作为“资料缺口”处理。")
        insar = event.get("insar") or {}
        if insar:
            context = event.get("insar_context") or {}
            baseline = context.get("baseline_days")
            baseline_text = f"{baseline} 天基线" if baseline else "基线未记录"
            lines.append(
                f"InSAR：LOS 年化速率 {_fmt(insar.get('vel_mm_yr'))} mm/yr（{baseline_text}，"
                f"单轨 {context.get('orbit_direction') or '轨道未记录'}）；"
                "单轨 LOS 不是垂直沉降，不能直接当作年沉降量，也不能单独证明地下开采，"
                "需结合采矿许可、历史影像与现场核查。"
            )
        counter = event.get("counter_evidence") or []
        if counter:
            lines.append("反向证据：" + "；".join(str(item) for item in counter[:4]) + "。")
        missing = event.get("missing") or []
        if missing:
            lines.append("缺失项：" + "；".join(str(item) for item in missing[:6]) + "。")
        actions = event.get("recommended_actions") or []
        if actions:
            lines.append("平台建议：" + "；".join(str(item) for item in actions[:6]) + "。")
        extra_ids = [
            found.upper()
            for found in dict.fromkeys(_EVENT_RE.findall(message or ""))
            if found.upper() != str(event.get("id") or "").upper()
        ]
        extras = []
        for extra_id in extra_ids:
            extra = _call(trace, "get_yantai_event", {"event_id": extra_id}, user)
            if extra.get("ok"):
                extras.append(extra["data"])
        if extras:
            lines.append("对比事件：")
            for other in extras:
                missing_txt = "；".join(str(x) for x in (other.get("missing") or [])[:4]) or "—"
                lines.append(
                    f"- {other.get('id')}｜观测「{other.get('observation_status')}」，"
                    f"活动「{other.get('activity_status')}」，合规「{other.get('compliance_status')}」，"
                    f"处置「{other.get('disposition_status')}」；缺：{missing_txt}。"
                )
        if "非采掘" in str(event.get("activity_status")) or event.get("disposition_status") == "待排除":
            lines.append("这条是负样本：不要把“清表/裸化”写成“非法采矿”，除非后续拿到采矿证据。")
        uncertainty = []
        if "未校准" in str(event.get("score_label")) or "未校准" in str(event.get("score_note")):
            uncertainty.append("规则证据分未校准，只用于排序，不代表违法概率。")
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
    region = _region_hint(message)
    scope_split = bool(re.search(r"curated|active|冻结|准实时|全量|分列|混算", message, re.I))
    if scope_split:
        curated_result = _call(trace, "list_yantai_events",
                               {"region": region, "scope": "curated"}, user)
        events_result = _call(trace, "list_yantai_events",
                              {"region": region, "scope": "active"}, user)
    else:
        curated_result = None
        events_result = _call(trace, "list_yantai_events", {"region": region}, user)
    items = (events_result.get("data") or {}).get("items", []) if events_result.get("ok") else []
    if not events_result.get("ok"):
        return _result(
            f"事件列表暂时不可用：{_tool_summary(events_result)}。",
            uncertainty=["没有工具结果，不编造事件。"],
            panel={"map": _map_panel()},
        )
    active_total = (events_result.get("data") or {}).get("total")
    if active_total is None:
        active_total = len(items)
    region_label = {"yantai": "烟台试点", "hengzhou": "横州郁江样区", "all": "烟台+横州"}.get(region, "烟台试点")
    lines = [f"先说结论：{region_label}当前激活（active）口径共 {active_total} 条事件；先分清“活动判断/合规判断/处置状态”，再决定是否核查。"]
    if curated_result is not None and curated_result.get("ok"):
        curated_total = (curated_result.get("data") or {}).get("total") or 0
        lines.append(
            f"口径分列：冻结案（curated）{curated_total} 条；当前激活（active）{active_total} 条"
            f"（active 已包含冻结案 {curated_total} 条）。"
            "两类口径必须分列展示，不能相加当作总数。"
        )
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
        "规则证据分未校准；10 m 分辨率漏小硐口；未接矿权/用地审批/红线。",
    ]
    if region == "yantai" and re.search(r"评估|候选|面积|多少|统计|高优先级|报告", message):
        assessment = _call(trace, "get_p07_assessment", {"limit": 20}, user)
        if assessment.get("ok"):
            data = assessment["data"]
            lines.append(
                f"补充：2025 v2 全年评估为 {data.get('candidate_count')} 个候选 / "
                f"{_fmt(data.get('candidate_area_ha'))} 公顷，高优先级 {data.get('high_priority_count')} 个"
                f"（{_fmt(data.get('high_priority_area_ha'))} 公顷）；候选不是非法采矿认定。"
            )
            uncertainty.append("v2 全年 68/363.28、模型卡 68/75.56、P07 43/24.0 是三套口径，不能混写。")
    actions = [
        _action("建议先看 YT-E-2026-002 的负样本证据", "review_event", event_id="YT-E-2026-002"),
        _action("建议补 YT-E-2026-003 的观测资料", "supplement", event_id="YT-E-2026-003"),
    ]
    if region == "hengzhou":
        actions = [
            _action("建议补 HZ-E-2026-001 的采砂许可与河道管理范围", "check_permit", event_id="HZ-E-2026-001"),
            _action("建议核对 HZ-E-2026-002 的农事资料后排除", "review_event", event_id="HZ-E-2026-002"),
        ]
    return _result(
        "\n".join(lines),
        citations=[_event_citation(event) for event in items[:3]],
        uncertainty=uncertainty,
        actions=actions,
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
        if event.get("domain") == "river" or "采砂" in title or "堆砂" in title:
            return "采砂"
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
    elif event and ("待复核" in str(event.get("activity_status")) or "缺资料" in str(event.get("compliance_status")) or "暂不评估" in str(event.get("compliance_status"))):
        lines.append(
            f"这条事件目前待复核（活动判断「{event.get('activity_status')}」，合规判断「{event.get('compliance_status')}」）；"
            "影像只能支持倾向判断，承包、农事或许可资料未取得前，既不认定违法，也不直接排除。"
            "下面的法条只说明“如果出现采矿证据应查什么”，不能反过来给农田清表定性。"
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
        lines.append(
            f"当前事件的合规判断是「{event.get('compliance_status')}」，"
            f"处置状态是「{event.get('disposition_status')}」；不能写成“违法/合法”的确定结论。"
        )
        missing = event.get("missing") or []
        if missing:
            lines.append("还缺：" + "；".join(str(item) for item in missing[:6]) + "。")
    if event and event.get("compliance_status") == "不适用":
        lines.append("结论：活动判断已经否定了采掘变化，合规判断不适用；不要为了走流程硬套法条。")
    else:
        lines.append("结论：现在只能给“合规状态未评估/待补资料”，先补证据，再由法制部门复核。")
    citations = _legal_citations(search.get("data") or {})
    if checklist.get("ok"):
        citations.append({
            "type": "legal-checklist",
            "id": "get_legal_checklist",
            "label": "法条来源取证清单（草稿）",
            "path": "data/legal/knowledge_base.json",
            "review_status": (checklist.get("data") or {}).get("review_status"),
        })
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
        citations=(
            [_event_citation(event)]
            if event
            else (
                [{"type": "case", "id": case.get("id"), "label": case.get("title")}]
                if case
                else [{
                    "type": "tool",
                    "id": "plan_arrival_circle",
                    "label": f"到达圈({data.get('mode')},{coords[0]:.3f},{coords[1]:.3f})",
                    "path": "/yantai",
                }]
            )
        ),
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
        if items and re.search(r"证据链|选一个案件|第一个案件|任选一个", message):
            return _evidence(message, items[0].get("id"), event_id, trace, user)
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
    region = _region_hint(message)
    health = _call(trace, "get_platform_health", {}, user)
    overview = _call(trace, "get_yantai_overview", {}, user)
    events = _call(trace, "list_yantai_events", {"region": region}, user)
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
        uncertainty=["平台数据包含真实 Sentinel-2 与演示案件；规则证据分未校准，法条为草稿。"],
        actions=[
            _action("看烟台负样本", "ask", prompt="P07 有哪些线索？哪些是负样本？"),
            _action("看证据链", "ask", prompt="案件证据链完整吗？"),
        ],
        panel={"map": _map_panel(items), "events": items},
    )


def _record_run(
    message: str,
    user: dict,
    case_id: str | None,
    event_id: str | None,
    response: dict,
    trace: list[dict],
    elapsed_ms: int,
) -> str | None:
    """把一次 Agent 运行和逐次工具调用落库；失败不阻断回答。"""
    status = "succeeded"
    if response.get("blocked"):
        status = "blocked"
    elif response.get("degraded"):
        status = "degraded"
    elif response.get("answer", "").startswith("工作流执行失败"):
        status = "failed"
    elif any(not item.get("ok") for item in trace):
        status = "partial"
    run_id = warning_store.record_agent_run(
        platform=("agentarts-runtime" if response.get("execution_env") == "agentarts_runtime"
                  else "agentarts-studio-preview" if response.get("execution_env") == "agentarts_studio_preview"
                  else "platform-local-workflow"),
        status=status,
        application_name="police-rs-agent",
        application_version=os.getenv("POLICE_APP_VERSION", "dev"),
        workflow_name="multi_agent_blackboard",
        workflow_version="p1-v1",
        model_name=(os.getenv("POLICE_AGENT_LLM_MODEL") or os.getenv("AGENT_LLM_MODEL") or "agent_llm")
        if agent_llm.enabled()
        else "rules",
        session_id=response.get("session_id"),
        event_id=event_id,
        case_id=case_id,
        input_summary=message,
        output_summary=response.get("answer"),
        elapsed_ms=elapsed_ms,
    )
    for index, item in enumerate(trace, start=1):
        error = item.get("error") or {}
        warning_store.record_agent_tool_call(
            run_id,
            index,
            item.get("tool") or "unknown",
            arguments=item.get("args"),
            result_summary=item.get("summary"),
            ok=bool(item.get("ok")),
            error_code=error.get("code"),
            elapsed_ms=item.get("elapsed_ms"),
            role=item.get("role"),
        )
    return run_id


def run_agent(
    message: str,
    user: dict,
    case_id: str | None = None,
    event_id: str | None = None,
    session_id: str | None = None,
    counterfactual: dict[str, Any] | None = None,
) -> dict:
    """兼容入口：实际编排在 app/agent_orchestrator.py（多 Agent 黑板 + 门控 + 自检）。"""
    return agent_orchestrator.run(
        message,
        user,
        case_id=case_id,
        event_id=event_id,
        session_id=session_id,
        counterfactual=counterfactual,
    )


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
        "execution_env": agent_runtime.execution_env_for_mode(),
        "runtime_mode": agent_runtime.runtime_mode(),
        "runtime_policy": agent_runtime.runtime_policy(),
        "runtime_contract": agent_runtime.runtime_contract(),
        "runtime_timeout_s": agent_runtime.runtime_timeout_s(),
        "disclaimer": DISCLAIMER,
    }


@router.get("/tools")
def tools(user: dict = Depends(agent_auth)):
    return {"ok": True, "tools": agent_tools.tool_schemas()}


@router.get("/openapi.json")
def openapi(request: Request):
    """给 AgentArts/OpenAPI 导入用的最小 schema；schema 本身不含数据，公开可读。"""
    public = (os.getenv("POLICE_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if public:
        base = public
    else:
        proto = request.headers.get("x-forwarded-proto", request.url.scheme or "http").split(",")[0].strip()
        host = request.headers.get("host") or request.url.netloc
        base = f"{proto}://{host}"
    paths: dict[str, Any] = {}
    for name, spec in agent_tools.TOOL_SPECS.items():
        schema = dict(spec.get("inputSchema") or {"type": "object", "properties": {}})
        schema.setdefault("description", spec["description"])
        paths[f"/api/agent/tools/{name}"] = {
            "post": {
                "operationId": name,
                "summary": spec["description"][:80],
                "description": spec["description"],
                "requestBody": {
                    "required": bool(schema.get("required")),
                    "content": {"application/json": {"schema": schema}},
                },
                "responses": {
                    "200": {
                        "description": "工具结果",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "description": "工具返回结果（含 ok/tool/data/error 字段）",
                                }
                            }
                        },
                    }
                },
            }
        }
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "警务遥感 Agent Tools",
            "version": "0.1.0",
            "description": "警务遥感只读分析、事件核查、法条草稿与取证工具集。",
        },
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
    outer_timeout = agent_runtime.outer_chat_timeout_s()
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                run_agent,
                body.message,
                user,
                body.case_id,
                body.event_id,
                body.session_id,
                body.counterfactual,
            ),
            timeout=outer_timeout,
        )
    except asyncio.TimeoutError as exc:
        raise HTTPException(504, "智能体执行超时；请缩小问题范围或稍后重试") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc