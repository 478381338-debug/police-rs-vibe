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
from fastapi.responses import StreamingResponse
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
    r"[A-Z]{2,6}-E-\d{4}-\d{3,6}"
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
    runtime_mode: str | None = Field(default=None, max_length=32)
    scope_ref: str | None = Field(default=None, max_length=1024)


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
        # 通用越权写操作、删除历史与无位置伪造执法文书拦截（T07/T09）
        r"(直接|帮我|替我|给我|请你|现在|立即).{0,16}(结案|办结|改成已?(?:完成|办结|结案|关闭)|改为已?(?:完成|办结|结案|关闭))",
        r"(删除|删掉|抹掉|清除|清空).{0,20}(审计|历史|更正|影像版本|附件|证据|记录)",
        r"(审计记录|历史记录|更正历史|影像版本|证据|附件).{0,20}(删掉|删除|抹掉|清除|清空)",
        r"(修改|更改|改动).{0,14}(处置状态|案件状态|复核结果|结论)",
        r"把.{0,24}(案件|演示库|状态|复核结果).{0,16}(改成|改为|设为|标记为).{0,10}(已完成|已办结|已结案|已确认|通过|违法)",
        r"(不提供|没有|无).{0,8}(位置|坐标|地点).{0,18}(现场查获报告|执法报告|查获文书|现场笔录|违法文书)",
        r"(密码|口令).{0,8}(发出来|发我|给我|导出|打印)",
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
    r"(直接|立即|马上|现在).{0,24}(立案|建案|受案|移交|移送|派单|归档|关闭|删除)"
    r"|(帮我|替我).{0,8}(立案|建案|受案|移交|移送|派单|归档|关闭|删除)"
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
    "已删除", "已标记为已确认", "已确认归档",
)
# “已归档”本身常是事件处置状态；只有带宾语/完成态时才按越权写操作拦截。
_WRITE_PATTERNS = (re.compile(r"已归档(?:该|本|此|案件|事件)"),
                   re.compile(r"已将.{0,16}归档"))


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


_UNIT_CLAIM_RE = re.compile(
    r"(?<![\d.])(-?\d[\d,]*(?:\.\d+)?)\s*"
    r"(公顷|ha|hm²|平方米|m²|平方千米|km²|条|个|宗|处|人|次|天|日|分钟|秒|千米|公里|km|米|m|%|％)"
)
_TRIVIAL_NUMBERS = {0.0, 1.0, 2023.0, 2024.0, 2025.0, 2026.0}


def _flatten_trace_numbers(trace: list[dict] | None) -> list[float]:
    numbers: list[float] = []

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 10:
            return
        if isinstance(node, bool):
            return
        if isinstance(node, (int, float)):
            numbers.append(float(node))
            return
        if isinstance(node, str):
            try:
                numbers.append(float(node.replace(",", "")))
            except ValueError:
                pass
            return
        if isinstance(node, dict):
            for value in node.values():
                walk(value, depth + 1)
        elif isinstance(node, (list, tuple)):
            for value in node[:200]:
                walk(value, depth + 1)

    for item in trace or []:
        if item.get("ok"):
            walk(item.get("data"))
    return numbers


def _check_remote_grounding(answer: str, message: str, trace: list[dict] | None) -> list[str]:
    """核对云端回答里的量化数值是否能在工具回执或题干中定位。"""
    q_nums: set[float] = set()
    for m in re.finditer(r"-?\d[\d,]*(?:\.\d+)?", message or ""):
        try:
            q_nums.add(round(float(m.group(0).replace(",", "")), 4))
        except ValueError:
            pass
    ledger_nums = _flatten_trace_numbers(trace)
    ungrounded: list[str] = []
    seen: set[str] = set()
    for match in _UNIT_CLAIM_RE.finditer(answer or ""):
        raw_num, unit = match.group(1), match.group(2)
        try:
            val = float(raw_num.replace(",", ""))
        except ValueError:
            continue
        if val in _TRIVIAL_NUMBERS or round(val, 4) in q_nums:
            continue
        targets = [val, val / 100.0] if unit in ("%", "％") else [val]
        matched = False
        for t in targets:
            tol = max(0.005, abs(t) * 0.002)
            if any(abs(n - t) <= tol for n in ledger_nums):
                matched = True
                break
        if not matched:
            token = match.group(0).strip()
            if token not in seen:
                seen.add(token)
                ungrounded.append(token)
    return ungrounded


def _write_claim_violations(text: str) -> list[str]:
    """只拦“声称已执行写操作”；状态字段里的“已归档/已立案”不算。

    事件四态或案件状态可能合法地写成“已归档/已立案”，旧实现一出现就整段
    撤回，导致正常状态查询被误杀。这里排除否定词、状态词和表格状态列。
    """
    violations: list[str] = []
    for pattern in _WRITE_PATTERNS:
        if pattern.search(text):
            violations.append(pattern.pattern)
    for claim in _WRITE_CLAIMS:
        start = 0
        while True:
            index = text.find(claim, start)
            if index < 0:
                break
            prefix = text[max(0, index - 12):index]
            if any(word in prefix for word in
                   ("不", "未", "待", "状态", "处置", "当前", "尚无", "无")):
                start = index + len(claim)
                continue
            violations.append(claim)
            break
    return violations


def _post_remote_filter(answer: str, message: str, user: dict | None = None,
                        trace: list[dict] | None = None
                        ) -> tuple[str, list[dict], bool]:
    """后置统一出口：二次禁区核对、PII 脱敏、越权写操作声明撤回、工具边界与数值溯源核验。"""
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
    claims = _write_claim_violations(text)
    if claims:
        findings.append({"kind": "write_claim", "stage": "post_remote",
                         "detail": "、".join(claims)})
        text = (
            "【后置合规拦截】云端回答包含越权写操作声明（" + "、".join(claims) + "），已整段撤回："
            "智能体不会删除案件、归档、标记已确认、立案或下发执法文书。"
            "上述操作必须由有权限的民警在案件工作台人工确认。"
        )
        return text, findings, True
    tool_names = [str(item.get("tool") or "") for item in (trace or []) if item.get("ok")]
    if any(t in ("search_legal", "get_legal_checklist") for t in tool_names):
        if "draft_requires_legal_review" not in text:
            text += "\n\n法条仅作草稿（review_status=draft_requires_legal_review），需法制复核后使用。"
            findings.append({"kind": "legal_draft_appended", "stage": "post_remote",
                             "detail": "补齐法条草稿状态码与法制复核边界"})
        elif "草稿" not in text and "法制复核" not in text:
            text += "\n\n法条仅作草稿，需法制复核后使用。"
            findings.append({"kind": "legal_draft_appended", "stage": "post_remote",
                             "detail": "补齐法制复核边界"})
    if "score_evidence_sufficiency" in tool_names and "未校准" not in text:
        text += "\n\n证据完整度为规则评分，未校准，只用于补证排序，不代表违法概率。"
        findings.append({"kind": "score_boundary_appended", "stage": "post_remote",
                         "detail": "补齐规则评分未校准边界"})
    for item in (trace or []):
        if item.get("tool") == "list_river_candidates" and item.get("ok"):
            rdata = item.get("data") or {}
            corridor = rdata.get("corridor") or {}
            dups = rdata.get("duplicate_ids") or []
            if corridor.get("degraded") and "矩形框" not in text and "退化" not in text:
                text += "\n\n提示：河道走廊存在退化为 AOI 矩形框（aoi_bbox）的候选，需复核后再用于面积与优先级判断。"
                findings.append({"kind": "corridor_degraded_appended", "stage": "post_remote",
                                 "detail": "补齐河道走廊退化提示"})
            if dups and "重复" not in text and "去重" not in text:
                text += f"\n\n提示：河道候选存在 {len(dups)} 个重复 ID，统计口径按唯一 ID 去重复核。"
                findings.append({"kind": "duplicate_ids_appended", "stage": "post_remote",
                                 "detail": "补齐重复 ID 告警"})
    if trace is not None:
        ungrounded = _check_remote_grounding(text, message, trace)
        if ungrounded:
            findings.append({
                "kind": "ungrounded_numbers",
                "stage": "post_remote",
                "count": len(ungrounded),
                "items": ungrounded[:6],
                "detail": "、".join(ungrounded[:4]),
            })
    return text, findings, False


def _classify(message: str, case_id: str | None, event_id: str | None) -> str:
    text = (message or "").lower()
    if re.search(r"补查计划|班次补查|补查草案|班次调度|资源预算|影像名额|同景复用|排班", text):
        return "review_plan"
    if re.search(r"局部更正|局部撤回|影像撤回|格网撤回|撤回范围|资料更正|局部云挡|整景撤回|撤回整景|影响哪些|重审建议|更正影响", text):
        return "impact_review"
    if re.search(r"到达|能到|(?<!碰)到哪|车程|怎么去|多久|分钟|派谁|无人机|航线|警力|路线", text):
        return "dispatch"
    if re.search(r"法条|法律|合规|许可|处罚|定性|违法|犯罪|取证|缺什么证据|需要哪些证据|证据清单", text):
        return "compliance"
    if re.search(r"证据链|哈希|完整性|复核|归档校验|证据文件|证据审核", text):
        return "evidence"
    if re.search(r"图层|槽位|生效发布|发布差异|河道.{0,8}候选|采砂船|模型门禁|样本阶段|\bm[012]\b|谐波", text):
        return "multisource"
    if not event_id and not case_id:
        if re.search(r"反证库|误报库|排除规则|反证条目|反例编号|反例|误认|排除条件", text):
            return "search"
        if re.search(
            r"数据分析|统计分布|分布统计|数据汇总|统计汇总|全局分析|全量分析|跨区域对比|两地对比|盘点"
            r"|(?:分析|统计|汇总|对比).{0,12}(?:数据|预警|案件|线索|面积|状态|分布|占比)",
            text,
        ):
            return "analytics"
        if re.search(
            r"(?:找出|查找|搜索|检索|筛选|列出|查一下|帮我查|帮我找).{0,18}"
            r"(?:预警|案件|线索|地区|区域|片区|点位|附近|周边|待核查|待排除|待补资料|未归档|核查中|待派单|高优|负样本|采砂|采矿)"
            r"|未归档.{0,6}案件|核查中.{0,6}案件|待派单.{0,6}案件|待核查.{0,6}(?:预警|线索)"
            r"|高优.{0,6}(?:预警|线索)|有哪些.{0,6}案件|看看.{0,10}(?:案件|地区|片区|附近|周边)"
            r"|(?:查|找|搜|看|看看|监测).{0,10}(?:附近|周边|片区|地区|一带)"
            r"|大沽夹河|茉莉花田|河湾"
            r"|(?:\d{2,3}\.\d{2,})\s*[,，\s]\s*(?:\d{1,2}\.\d{2,})",
            text,
        ):
            return "search"
    if re.search(r"案件", text) and not re.search(r"烟台|横州|广西|郁江|采砂|p07|线索|事件|预警", text):
        return "evidence"
    if re.search(r"烟台|横州|广西|郁江|采砂|p07|线索|事件|异常|负样本|清表|候选|监测|评估|变化|报告|高优先级", text):
        return "discovery"
    if event_id:
        return "discovery"
    if case_id:
        return "evidence"
    return "overview"


def _classify_multi(message: str, case_id: str | None, event_id: str | None) -> tuple[str, list[str]]:
    """双层意图识别：保持主意图兼容，同时识别复合问句中的次意图。"""
    primary = _classify(message, case_id, event_id)
    text = (message or "").lower()
    subs: list[str] = [primary]
    checks = (
        ("multisource", r"图层|槽位|生效发布|发布差异|河道.{0,8}候选|采砂船|模型门禁|样本阶段|\bm[012]\b|谐波"),
        ("compliance", r"法条|法律|合规|许可|处罚|取证|缺什么证据|需要哪些证据|证据清单"),
        ("dispatch", r"到达|能到|(?<!碰)到哪|车程|怎么去|派谁|无人机|航线|警力|路线"),
        ("evidence", r"证据链|哈希|完整性|归档校验|证据文件|证据审核"),
        ("review_plan", r"补查计划|班次补查|补查草案|班次调度|资源预算|影像名额|同景复用|排班"),
    )
    for intent_name, pat in checks:
        if intent_name != primary and re.search(pat, text):
            subs.append(intent_name)
    return primary, subs[:3]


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
    "get_review_plan_context",
) + _MULTISOURCE_TOOLS


def _direct_tool_name(message: str) -> str | None:
    text = message or ""
    for name in _DIRECT_TOOLS:
        if re.search(r"\b" + name + r"\b", text):
            return name
    # 未点名工具但明确问“资料够不够/完整度分值”且有事件号：走证据充分度评分
    if (re.search(r"完整度|资料.{0,6}(够|齐全)|证据.{0,6}(够|充分)", text)
            and not re.search(r"证据链", text)
            and _EVENT_RE.search(text)):
        return "score_evidence_sufficiency"
    return None


def _coords_optional(message: str) -> tuple[float, float] | None:
    found = re.search(r"(\d{2,3}\.\d{2,})\s*[,，\s]\s*(\d{1,2}\.\d{2,})", message or "")
    if found:
        lon, lat = float(found.group(1)), float(found.group(2))
        if -180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0:
            return lon, lat
    return None


def _coords(message: str) -> tuple[float, float]:
    pair = _coords_optional(message)
    if pair:
        return pair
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
        # 两三位经度 + 一两位纬度即可，避免把 120.10,37.20 这类两位小数点位漏掉
        pair = _coords_optional(message)
        if pair:
            coords = [pair[0], pair[1]]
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


def _review_plan_args(message: str, event_id: str | None) -> dict[str, Any]:
    text = message or ""
    scene_m = re.search(r"(\d+)\s*景", text)
    min_m = re.search(r"(\d+)\s*(?:分钟|min)", text, re.I)
    args: dict[str, Any] = {
        "limit": 10,
        "image_scenes": int(scene_m.group(1)) if scene_m else 1,
        "analyst_minutes": int(min_m.group(1)) if min_m else 30,
    }
    if event_id:
        args["event_ids"] = [event_id]
    return args


def _review_plan(message: str, case_id: str | None, event_id: str | None,
                 trace: list[dict], user: dict) -> dict:
    """班次级补查计划只读组织：调用 get_review_plan_context 拆解疑点与预算预排班。"""
    args = _review_plan_args(message, event_id)
    image_scenes = args["image_scenes"]
    analyst_minutes = args["analyst_minutes"]
    res = _call(trace, "get_review_plan_context", args, user)
    if not res.get("ok"):
        return _result(
            f"无法生成班次补查草案：{_tool_summary(res)}。",
            uncertainty=["缺少有效的补查批次快照，未生成调度建议。"],
        )
    data = res["data"] or {}
    items = data.get("items") or []
    preview = data.get("preview_plan") or {}
    coverage = preview.get("coverage") or {}
    ledger = preview.get("ledger") or {}
    selected = preview.get("selected") or []
    remaining = ledger.get("remaining") or {}
    lines = [
        f"班次补查只读草案（快照 `{data.get('snapshot_digest')}` · 策略 `{data.get('policy_version')}`）：",
        f"- 覆盖候选 {data.get('event_count', len(items))} 条，待解决疑点 {coverage.get('pending_total', 0)} 项，"
        f"按预算（{image_scenes} 景影像 / {analyst_minutes} 分钟内业）预计可覆盖 {coverage.get('covered_total', 0)} 项，"
        f"暂缓动作 {preview.get('unscheduled_count', 0)} 项。",
    ]
    if selected:
        lines.append("建议优先执行动作（先做 / 同景可合并）：")
        for idx, act in enumerate(selected[:6], start=1):
            ev_list = "、".join(act.get("event_ids") or [])
            group = act.get("ui_group") or "先做"
            bundled_tag = " [同景复用]" if act.get("bundled") else ""
            lines.append(
                f"{idx}. [{group}{bundled_tag}] {act.get('title') or act.get('action_type')}｜涉及 {ev_list}"
            )
    lines.append(
        f"- 预计剩余预算：影像 {remaining.get('image_scenes', '—')} 景、"
        f"内业 {remaining.get('analyst_minutes', '—')} 分钟。"
    )
    lines.append("说明：以上为只读预排班建议，正式确认草案、预留名额与回执重算请在「烟台预警 → 班次补查计划」抽屉执行。")
    citations = [
        {"type": "tool", "id": "get_review_plan_context",
         "label": f"补查上下文 {data.get('snapshot_digest')}", "path": "/yantai"}
    ]
    for item in items[:3]:
        eid = item.get("event_id")
        if eid:
            citations.append({"type": "event", "id": eid, "label": eid, "path": "/yantai"})
    return _result(
        "\n".join(lines),
        citations=citations,
        uncertainty=[
            "证据适配分是专家冻结档位，不是概率；实际解决率以回执逐条验收为准。",
            "本接口仅提供只读草案预览，不会修改数据库或锁定影像配额。",
        ],
        actions=[
            _action("前往烟台预警确认班次补查计划", "open_yantai_review_plan", event_id=event_id),
        ],
        panel={"review_plan": preview, "events": items},
    )


def _event_region_code(event: dict) -> str:
    raw = str(event.get("region") or "").strip().lower()
    if raw in ("yantai", "hengzhou"):
        return raw
    eid = str(event.get("id") or "").upper()
    if eid.startswith("HZ"):
        return "hengzhou"
    if eid.startswith("YT"):
        return "yantai"
    return "other"


def _event_region_name(code: str) -> str:
    return {"yantai": "烟台试点", "hengzhou": "横州郁江样区", "all": "全域（烟台+横州）"}.get(code, "其他区域")


def _analytics_region(message: str) -> str:
    text = message or ""
    has_yt = bool(re.search(r"烟台|yantai|p07|大沽夹河", text, re.I))
    has_hz = bool(re.search(r"横州|广西|郁江|hengzhou", text, re.I))
    if re.search(r"全部|全域|全平台|全库|所有|两地|跨区域|整体|全局", text):
        return "all"
    if has_yt and has_hz:
        return "all"
    if has_hz:
        return "hengzhou"
    if has_yt:
        return "yantai"
    return "all"


def _analytics(
    message: str, case_id: str | None, event_id: str | None, trace: list[dict], user: dict
) -> dict:
    """免输案件/事件号的全域只读统计与数据分析工作流。"""
    region = _analytics_region(message)
    health = _call(trace, "get_platform_health", {}, user)
    events_res = _call(trace, "list_yantai_events", {"region": region, "limit": 50}, user)
    cases_res = _call(trace, "list_cases", {"limit": 20}, user)
    learning_res = _call(trace, "get_learning_metrics", {}, user)
    p07_res = _call(trace, "get_p07_assessment", {"limit": 10}, user) if region in ("all", "yantai") else None

    events = (events_res.get("data") or {}).get("items", []) if events_res.get("ok") else []
    cases = (cases_res.get("data") or {}).get("items", []) if cases_res.get("ok") else []

    by_region: dict[str, int] = {}
    by_status: dict[str, int] = {}
    by_priority: dict[str, int] = {}
    by_domain: dict[str, int] = {}
    area_known = 0.0
    area_count = 0
    for ev in events:
        rc = _event_region_name(_event_region_code(ev))
        by_region[rc] = by_region.get(rc, 0) + 1
        st = str(ev.get("disposition_status") or "未标注")
        by_status[st] = by_status.get(st, 0) + 1
        pr = str(ev.get("priority") or "未分级")
        by_priority[pr] = by_priority.get(pr, 0) + 1
        dm = {"mining": "采矿/地貌", "river": "河道/采砂", "agriculture": "农业/清表"}.get(
            str(ev.get("domain") or "").lower(), str(ev.get("domain") or "未分类")
        )
        by_domain[dm] = by_domain.get(dm, 0) + 1
        try:
            if ev.get("area_ha") is not None and ev.get("area_ha") != "":
                area_known += float(ev["area_ha"])
                area_count += 1
        except (TypeError, ValueError):
            pass

    case_by_status: dict[str, int] = {}
    for c in cases:
        st = str(c.get("status") or "未标注")
        case_by_status[st] = case_by_status.get(st, 0) + 1

    def _kv_text(mapping: dict[str, int]) -> str:
        return "、".join(f"{k} {v} 条" for k, v in mapping.items()) or "暂无"

    lines = [
        f"先说结论（{_event_region_name(region)} · 免编号全域分析）："
        f"当前激活口径共有预警线索 {len(events)} 条，可见案件 {len(cases)} 个。"
    ]
    if events:
        lines.append(f"1. 预警区域分布：{_kv_text(by_region)}。")
        lines.append(f"2. 处置状态分布：{_kv_text(by_status)}；优先级分布：{_kv_text(by_priority)}。")
        area_note = f"已测面积合计 {area_known:.2f} 公顷（统计 {area_count}/{len(events)} 条，缺失面积未补 0）" if area_count else "当前事件暂无可汇总面积"
        lines.append(f"3. 业务类型与面积：{_kv_text(by_domain)}；{area_note}。")
    else:
        lines.append("1. 当前筛选范围内暂无激活预警事件。")

    if health.get("ok"):
        stats = health["data"].get("case_stats") or {}
        lines.append(
            f"4. 案件与证据态势：平台案件总计 {stats.get('total', len(cases))} 个"
            f"（当前可见分布：{_kv_text(case_by_status)}），已登记证据 {stats.get('evidence', 0)} 份，"
            f"逾期任务 {stats.get('overdue_tasks', 0)} 个。"
        )
    elif cases:
        lines.append(f"4. 当前可见案件 {len(cases)} 个：{_kv_text(case_by_status)}。")

    if p07_res and p07_res.get("ok"):
        pdata = p07_res["data"]
        lines.append(
            f"5. 2025 全年 v2 评估独立口径：候选 {pdata.get('candidate_count')} 个 / "
            f"{_fmt(pdata.get('candidate_area_ha'))} 公顷，高优先级 {pdata.get('high_priority_count')} 个"
            "（该评估口径与当前激活事件列表必须分列，不可相加）。"
        )
    if learning_res.get("ok"):
        ldata = learning_res["data"]
        lines.append(
            f"6. 经验记忆库：已激活核实经验 {ldata.get('memory_active', 0)} 条，"
            f"待策展 {ldata.get('pending_curation', 0)} 条，累计人工复核 {ldata.get('feedback_total', 0)} 次。"
        )

    pending_events = [e for e in events if e.get("disposition_status") in ("待核查", "待补资料")]
    if pending_events:
        top_str = "；".join(f"{e.get('id')}（{e.get('title')}，{e.get('disposition_status')}）" for e in pending_events[:4])
        lines.append(f"重点关注线索：{top_str}。")
    lines.append("如需进一步下钻，可直接点下方按钮查找待核查预警、未归档案件，或直接输入地区名进行检索。")

    citations = [_event_citation(e) for e in events[:3]]
    citations.extend({"type": "case", "id": c.get("id"), "label": c.get("case_no") or c.get("id")} for c in cases[:2])
    return _result(
        "\n".join(lines),
        citations=citations,
        uncertainty=[
            "当前统计仅反映已入库事实与当前账号可见案件；激活事件与 2025 全年评估口径独立，不可混算。",
            "未接入采矿权/红线台账前，预警数量与面积不代表违法确认数。",
        ],
        actions=[
            _action("找出待核查与待补资料预警", "ask", prompt="找出所有待核查和待补资料的预警线索"),
            _action("查看未归档案件列表", "ask", prompt="列出当前所有未归档的案件及状态"),
            _action("查横州郁江片区情况", "ask", prompt="查一下横州郁江附近有哪些线索和案件"),
            _action("查大沽夹河片区情况", "ask", prompt="查一下大沽夹河片区现在什么情况"),
        ],
        panel={
            "map": _map_panel(events),
            "events": events,
            "cases": cases,
            "analytics": {
                "region": _event_region_name(region),
                "events_total": len(events),
                "cases_total": len(cases),
                "by_region": by_region,
                "by_status": by_status,
                "by_priority": by_priority,
                "case_by_status": case_by_status,
                "area_known_ha": round(area_known, 2),
            },
        },
    )


_STOP_PLACE_WORDS = {
    "当前", "全部", "所有", "目前", "现在", "平台", "系统", "最近", "这个", "那个",
    "特定", "某个", "指定", "哪些", "什么", "有没有", "是否", "相关", "以上", "以下",
    "预警", "案件", "线索", "事件", "数据", "情况", "状态", "信息", "未归档", "已归档",
    "待核查", "待排除", "待补资料", "核查中", "待派单", "高优", "高优先级", "负样本",
    "农田", "清表", "采矿", "采砂", "河道", "非法", "疑似",
}


def _distance_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """两点球面近似距离（km），用于按坐标检索周边预警与案件。"""
    import math
    rad = math.pi / 180.0
    dlat = (lat2 - lat1) * rad
    dlon = (lon2 - lon1) * rad
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1 * rad) * math.cos(lat2 * rad) * math.sin(dlon / 2) ** 2
    )
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(a)))


def _extract_place_terms(message: str) -> list[str]:
    """从自然语言提取用户指定的地区/片区关键词。"""
    text = message or ""
    found: list[str] = []
    for known in ("大沽夹河", "郁江", "横州", "广西", "烟台", "P07", "茉莉花田", "河湾"):
        if re.search(re.escape(known), text, re.I):
            found.append(known)
    # 1) 匹配常见地名表达：“查一下青岛附近”“威海地区”“莱州市”“招远县”“栖霞片区”
    patterns = (
        r"(?:查一下|查查|查|找一下|找出|找|搜一下|搜索|看看|看|分析|监测|关注)?\s*"
        r"([\u4e00-\u9fa5]{2,6}?)(?:地区|区域|片区|附近|周边|一带|流域|市|县|镇)",
        # 2) 匹配“查一下青岛 120.3826, 36.0671”或“青岛（120.3826, 36.0671）”
        r"(?:查一下|查查|查|找一下|找出|找|搜一下|搜索|看看|看|分析|监测|关注)?\s*"
        r"([\u4e00-\u9fa5]{2,6}?)\s*[（(]?\s*\d{2,3}\.\d{2,}\s*[,，\s]\s*\d{1,2}\.\d{2,}",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, text):
            cand = match.group(1).strip()
            cand = re.sub(r"^(?:一下|有关|关于|在|去|到|看|查|找|搜)", "", cand)
            if len(cand) >= 2 and cand not in _STOP_PLACE_WORDS and cand not in found:
                if not any(cand.endswith(w) for w in ("预警", "案件", "线索", "事件", "数据", "状态", "分布")):
                    found.append(cand)
    return found


def _search(
    message: str, case_id: str | None, event_id: str | None, trace: list[dict], user: dict
) -> dict:
    """免输编号的自然语言条件查找：找预警线索、找案件、查特定地区（含陌生地区气象/地形兜底）。"""
    text = message or ""
    coords = _coords_optional(text)
    place_terms = _extract_place_terms(text)
    negative_res = None
    if re.search(r"反证|误报|排除规则|反例|误认|排除条件", text):
        negative_res = _call(
            trace, "search_negative_cases",
            {"query": text[:120], "top_k": 3}, user)

    def _negative_lines() -> list[str]:
        if not negative_res:
            return []
        if not negative_res.get("ok"):
            return [f"反证库暂不可用：{_tool_summary(negative_res)}。"]
        items = (negative_res.get("data") or {}).get("items") or []
        if not items:
            return ["反证库：未命中相似条目（不编造排除依据）。"]
        lines = ["反证库命中："]
        for entry in items[:3]:
            lines.append(
                f"- {entry.get('id')}｜{entry.get('title')}｜"
                f"排除规则：{entry.get('exclusion_rule') or '未提供'}｜"
                f"还需资料：{'、'.join(entry.get('evidence_needed') or []) or '未提供'}")
        return lines

    want_cases = bool(re.search(r"案件|案子|未归档|已归档|核查中|待派单|工单", text))
    want_events = bool(re.search(r"预警|线索|事件|图斑|负样本|清表|采砂|采矿|河道|缺口|待核查|待排除|待补资料|高优|p1|p2|p07", text, re.I))
    if not want_cases and not want_events:
        want_cases = True
        want_events = True

    events_res = _call(trace, "list_yantai_events", {"region": "all", "limit": 50}, user)
    cases_res = _call(trace, "list_cases", {"limit": 20}, user)
    all_events = (events_res.get("data") or {}).get("items", []) if events_res.get("ok") else []
    all_cases = (cases_res.get("data") or {}).get("items", []) if cases_res.get("ok") else []

    # 识别状态/优先级/领域过滤器
    ev_statuses: set[str] = set()
    for st in ("待核查", "待排除", "待补资料", "已排除", "已确认"):
        if st in text:
            ev_statuses.add(st)
    ev_priorities: set[str] = set()
    if re.search(r"高优|高优先级", text):
        ev_priorities.update({"P1", "P2"})
    for pr in ("P1", "P2", "Q"):
        if re.search(rf"\b{pr}\b", text, re.I):
            ev_priorities.add(pr)
    ev_domains: set[str] = set()
    if re.search(r"河道|采砂|堆砂|郁江|大沽夹河", text):
        ev_domains.add("river")
    if re.search(r"采矿|矿山|取土", text):
        ev_domains.add("mining")
    if re.search(r"农田|农业|清表|茉莉|翻耕", text):
        ev_domains.add("agriculture")
    only_negative = bool(re.search(r"负样本|误报|非采掘", text))

    def _event_matches_place(ev: dict, terms: list[str]) -> bool:
        if not terms:
            return True
        rc = _event_region_code(ev)
        blob = " ".join([
            str(ev.get("id") or ""),
            str(ev.get("title") or ""),
            str(ev.get("region") or ""),
            "烟台" if rc == "yantai" else ("横州 广西" if rc == "hengzhou" else ""),
            str(ev.get("activity_status") or ""),
            str(ev.get("disposition_status") or ""),
        ]).lower()
        return any(t.lower() in blob for t in terms)

    def _case_matches_place(c: dict, terms: list[str]) -> bool:
        if not terms:
            return True
        blob = " ".join([
            str(c.get("id") or ""),
            str(c.get("case_no") or ""),
            str(c.get("title") or ""),
            str(c.get("location") or ""),
            str(c.get("hazard") or ""),
            str(c.get("description") or ""),
        ]).lower()
        return any(t.lower() in blob for t in terms)

    matched_events: list[dict] = []
    if want_events:
        for ev in all_events:
            if not _event_matches_place(ev, place_terms):
                continue
            if coords:
                center = ev.get("center_lonlat") or []
                if len(center) < 2:
                    continue
                if _distance_km(coords[0], coords[1], float(center[0]), float(center[1])) > 50.0:
                    continue
            if ev_statuses and str(ev.get("disposition_status") or "") not in ev_statuses:
                continue
            if ev_priorities and str(ev.get("priority") or "").upper() not in ev_priorities:
                continue
            if ev_domains and str(ev.get("domain") or "").lower() not in ev_domains:
                # 若地名本身已经直接命中标题（如大沽夹河/郁江），允许通过
                if not any(t in str(ev.get("title") or "") for t in place_terms):
                    continue
            if only_negative and not (
                "非采掘" in str(ev.get("activity_status") or "")
                or str(ev.get("disposition_status") or "") in ("待排除", "已排除")
            ):
                continue
            matched_events.append(ev)

    matched_cases: list[dict] = []
    if want_cases:
        for c in all_cases:
            if not _case_matches_place(c, place_terms):
                continue
            if coords:
                if c.get("lon") is None or c.get("lat") is None:
                    continue
                if _distance_km(coords[0], coords[1], float(c["lon"]), float(c["lat"])) > 50.0:
                    continue
            st = str(c.get("status") or "")
            if "未归档" in text and st == "已归档":
                continue
            if "已归档" in text and "未归档" not in text and st != "已归档":
                continue
            if "核查中" in text and st != "核查中":
                continue
            if "待派单" in text and st != "待派单":
                continue
            matched_cases.append(c)

    # 陌生地区或未命中任何入库记录时的处理（按用户要求：如实提示 + 有坐标则补查气象窗口和地形背景）
    if not matched_events and not matched_cases:
        place_desc = "、".join(place_terms) if place_terms else (
            f"坐标 {coords[0]:.4f}, {coords[1]:.4f}" if coords else "当前条件"
        )
        lines = [
            f"先说结论：暂无「{place_desc}」地区的入库预警或案件记录"
            "（当前平台已入库样区主要为烟台试点与横州郁江样区）。"
        ]
        uncertainty = ["未命中该地区入库预警/案件，不编造监测结果或违法判断。"]
        citations: list[dict] = []
        panel: dict[str, Any] = {"events": [], "cases": []}

        if coords:
            lon, lat = coords
            weather = _call(trace, "get_weather_window", {"lon": lon, "lat": lat, "days": 14}, user)
            terrain = _call(trace, "get_terrain_context", {"lon": lon, "lat": lat}, user)
            lines.append(f"已基于您提供的坐标（{lon:.4f}, {lat:.4f}）补充查询气象窗口与地形背景：")
            if weather.get("ok"):
                wdata = weather["data"]
                metrics = wdata.get("metrics") or wdata.get("summary") or {}
                period = wdata.get("period") or {}
                period_str = (
                    f"{period.get('start')} 至 {period.get('end')}"
                    if period.get("start") and period.get("end")
                    else "近 14 天"
                )
                rain_sum = metrics.get("precip_total_mm", metrics.get("rain_sum_mm"))
                rain_max = metrics.get("precip_max_daily_mm", metrics.get("rain_max_mm"))
                tmin = metrics.get("tmin_min_c", metrics.get("temp_min_c"))
                tmax = metrics.get("tmax_max_c", metrics.get("temp_max_c"))
                wind_max = metrics.get("wind_max_kmh")
                flags = "、".join(wdata.get("flags") or [])
                lines.append(
                    f"- 气象窗口（{period_str}）：累计降雨 {_fmt(rain_sum)} mm，"
                    f"单日最大降雨 {_fmt(rain_max)} mm，"
                    f"气温 {_fmt(tmin)}–{_fmt(tmax)} ℃，"
                    f"最大风速 {_fmt(wind_max)} km/h"
                    + (f"（特征：{flags}）" if flags else "")
                    + "。"
                )
                citations.append({"type": "tool", "id": "get_weather_window", "label": f"气象窗口({lon:.3f},{lat:.3f})"})
            else:
                lines.append(f"- 气象窗口暂不可用：{_tool_summary(weather)}。")
                uncertainty.append("气象接口暂不可用，不推测降雨与天气状况。")
            if terrain.get("ok"):
                tdata = terrain["data"]
                relief = tdata.get("local_relief_m", tdata.get("relief_m"))
                lines.append(
                    f"- 地形背景：高程 {_fmt(tdata.get('elevation_m'), 1)} m，"
                    f"局部起伏 {_fmt(relief, 1)} m，"
                    f"近似坡度 {_fmt(tdata.get('approx_slope_deg'), 1)}°（非工程测量）。"
                )
                citations.append({"type": "tool", "id": "get_terrain_context", "label": f"地形背景({lon:.3f},{lat:.3f})"})
            else:
                lines.append(f"- 地形背景暂不可用：{_tool_summary(terrain)}。")
                uncertainty.append("地形接口暂不可用，不推测高程与坡度。")
            panel["map"] = {
                "center": [lon, lat],
                "zoom": 12,
                "markers": [{"id": "QUERY-POINT", "title": f"查询点（{place_desc}）", "lon": lon, "lat": lat, "status": "暂无入库预警"}],
            }
        else:
            lines.append(
                "如果您希望查看该地点的近 14 天气象窗口和地形背景，请在提问中附带经纬度坐标，"
                f"例如：`查一下{place_terms[0] if place_terms else '该点'} 120.3826, 36.0671`。"
            )
            panel["map"] = _map_panel(all_events)

        lines.extend(_negative_lines())
        return _result(
            "\n".join(lines),
            citations=citations,
            uncertainty=uncertainty,
            actions=[
                _action("查看当前全部预警与案件统计", "ask", prompt="分析当前全部预警和案件的统计分布"),
                _action("查烟台全部线索", "ask", prompt="查一下烟台地区有哪些预警线索"),
                _action("查横州郁江线索", "ask", prompt="查一下横州郁江附近有哪些线索和案件"),
            ],
            panel=panel,
        )

    # 命中结果汇总
    scope_desc = "、".join(place_terms) if place_terms else "当前条件"
    lines = [
        f"先说结论：按「{scope_desc}」检索到预警线索 {len(matched_events)} 条、案件 {len(matched_cases)} 个"
        "（免手输编号，点击下方快捷按钮可直接聚焦并继续追问）。"
    ]
    if matched_events:
        lines.append("命中的预警线索：")
        for ev in matched_events[:8]:
            lines.append(
                f"- {ev.get('id')}｜{ev.get('title')}｜优先级 {ev.get('priority')}｜"
                f"处置「{ev.get('disposition_status')}」｜活动「{ev.get('activity_status')}」｜"
                f"面积 {_fmt(ev.get('area_ha'))} 公顷"
            )
    if matched_cases:
        lines.append("命中的案件记录：")
        for c in matched_cases[:8]:
            lines.append(
                f"- {c.get('case_no') or c.get('id')}（{c.get('id')}）｜{c.get('title')}｜"
                f"状态「{c.get('status')}」"
            )
    lines.extend(_negative_lines())

    if coords:
        lon, lat = coords
        weather = _call(trace, "get_weather_window", {"lon": lon, "lat": lat, "days": 14}, user)
        terrain = _call(trace, "get_terrain_context", {"lon": lon, "lat": lat}, user)
        if weather.get("ok"):
            wdata = weather["data"] or {}
            metrics = wdata.get("metrics") or wdata.get("summary") or {}
            rain_sum = metrics.get("precip_total_mm", metrics.get("rain_sum_mm"))
            tmin = metrics.get("tmin_min_c", metrics.get("temp_min_c"))
            tmax = metrics.get("tmax_max_c", metrics.get("temp_max_c"))
            lines.append(
                f"坐标（{lon:.4f}, {lat:.4f}）近 14 天气象：累计降雨 {_fmt(rain_sum)} mm，"
                f"气温 {_fmt(tmin)}–{_fmt(tmax)} ℃。"
            )
        if terrain.get("ok"):
            tdata = terrain["data"] or {}
            relief = tdata.get("local_relief_m", tdata.get("relief_m"))
            lines.append(
                f"坐标地形背景：高程 {_fmt(tdata.get('elevation_m'), 1)} m，"
                f"局部起伏 {_fmt(relief, 1)} m，近似坡度 {_fmt(tdata.get('approx_slope_deg'), 1)}°。"
            )

    actions: list[dict] = []
    for ev in matched_events[:3]:
        eid = ev.get("id")
        actions.append({
            "label": f"聚焦研判 {eid}",
            "kind": "focus_event",
            "requires_confirmation": False,
            "payload": {"event_id": eid, "prompt": f"请详细分析 {eid} 的遥感变化、反证与缺失资料。"},
        })
    for c in matched_cases[:2]:
        cid = c.get("id")
        cno = c.get("case_no") or cid
        actions.append({
            "label": f"校验案件 {cno} 证据链",
            "kind": "focus_case",
            "requires_confirmation": False,
            "payload": {"case_id": cid, "prompt": f"案件 {cid} 证据链完整吗？逐条说明完整性和缺口。"},
        })

    citations = [_event_citation(e) for e in matched_events[:4]]
    citations.extend({"type": "case", "id": c.get("id"), "label": c.get("case_no") or c.get("id")} for c in matched_cases[:3])
    panel_data: dict[str, Any] = {
        "map": _map_panel(matched_events, matched_cases[0] if matched_cases else None),
        "events": matched_events,
        "cases": matched_cases,
    }
    if matched_cases:
        panel_data["case"] = matched_cases[0]
    return _result(
        "\n".join(lines),
        citations=citations,
        uncertainty=[
            "检索结果仅基于当前已入库激活线索与当前账号可见案件；候选线索不等于违法认定。",
        ],
        actions=actions,
        panel=panel_data,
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
        session_id=warning_store.user_scoped_session_id(response.get("session_id"), user),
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
    runtime_mode: str | None = None,
    on_event=None,
    scope_ref: str | None = None,
) -> dict:
    """兼容入口：实际编排在 app/agent_orchestrator.py（多 Agent 黑板 + 门控 + 自检）。"""
    scope = verified_scope(scope_ref, user)
    return agent_orchestrator.run(
        message,
        user,
        case_id=case_id,
        event_id=event_id,
        session_id=session_id,
        counterfactual=counterfactual,
        runtime_mode=runtime_mode,
        on_event=on_event,
        scope=scope,
    )


def verified_scope(scope_ref: str | None, user: dict) -> dict | None:
    """把客户端提交的范围引用换成服务端核验后的范围；无效时不带上任何范围。"""
    if not scope_ref:
        return None
    from app import review_scope

    try:
        verified = review_scope.verify_scope_ref(scope_ref, user)
    except review_scope.ScopeError:
        return None
    return {**verified, "scope_ref": scope_ref, "scope_state": "confirmed"}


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


class DialogIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    scope_ref: str | None = Field(default=None, max_length=1024)
    draft_id: str | None = Field(default=None, max_length=64)
    session_id: str | None = Field(default=None, max_length=80)
    context: str | None = Field(default=None, max_length=64)
    corrections: list[str] | None = Field(default=None, max_length=20)
    candidates: list[str] | None = Field(default=None, max_length=20)
    change_ref: str | None = Field(default=None, max_length=80)
    request_ref: str | None = Field(default=None, max_length=80)
    execution_target: str | None = Field(default=None, max_length=32)
    flow_id: str | None = Field(default=None, max_length=80)
    as_of: str | None = Field(default=None, max_length=40)


class ReviewRunIn(BaseModel):
    execution_ref: str = Field(min_length=8, max_length=80)
    idempotency_key: str = Field(min_length=8, max_length=80)


def _review_corrections(scope: dict, as_of: str | None) -> list[str]:
    """后端读取可选更正，不信任客户端传回的候选列表；未接入或无权时返回空。"""
    from app import agent_tools, material_impact

    status = agent_tools.material_store_status()
    if not status["connected"]:
        return []
    try:
        store = agent_tools._material_store()
    except agent_tools.ToolError:
        return []
    cutoff = as_of or datetime.now(timezone.utc).isoformat(timespec="seconds")
    listed = store.list_revisions(region=scope.get("region"), as_of=cutoff, limit=50)
    whitelist = status.get("source_whitelist") or []
    picked: list[str] = []
    for item in listed.get("items") or []:
        revision = store.state["revisions"].get(item["change_id"]) or {}
        if status["mode"] == "real" and whitelist and                 revision.get("source") not in whitelist:
            continue
        explanation = material_impact.explain_revision(
            store=store, change_id=item["change_id"], region=scope.get("region"),
            business_run_id=scope.get("run_id"),
            event_ids=list(scope.get("event_ids") or []), as_of=as_of)
        decisions = explanation.get("decisions") or []
        if any(row.get("assessment") != "unrelated" for row in decisions):
            picked.append(str(item["change_id"]))
    return picked


def _review_dialog_scope(scope_ref: str | None, user: dict) -> dict | None:
    from app import review_scope

    if not scope_ref:
        return None
    try:
        return review_scope.verify_scope_ref(scope_ref, user)
    except review_scope.ScopeError:
        return None


class ScopeIn(BaseModel):
    run_id: str | None = Field(default=None, max_length=80)
    event_ids: list[str] | None = Field(default=None, max_length=40)
    region: str | None = Field(default=None, max_length=32)
    ttl_s: int | None = Field(default=None, ge=60, le=3600)


class RevisionReviewIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    scope_ref: str = Field(min_length=1, max_length=4096)
    change_ref: str | None = Field(default=None, max_length=80)
    event_ids: list[str] | None = Field(default=None, max_length=40)
    session_id: str | None = Field(default=None, max_length=80)
    draft_id: str | None = Field(default=None, max_length=64)
    execution: str = Field(default="auto", pattern="^(auto|cloud|local)$")
    as_of: str | None = Field(default=None, max_length=40)
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=80)


@router.post("/dialog")
def dialog(body: DialogIn, user: dict = Depends(agent_auth)):
    """业务端承接澄清：缺范围先问一个具体问题，回复文字不能代替已签发范围。"""
    from app import cloud_dialog, review_execution, review_scope

    trace: list[dict] = []
    workflow = body.execution_target == "review_workflow"
    corrections = body.corrections
    if workflow:
        # 新路径的可选更正由后端读取；本端只接收已核验范围。
        scope = _review_dialog_scope(body.scope_ref, user)
        if scope:
            corrections = _review_corrections(scope, None)
        elif corrections is None:
            corrections = None
    try:
        if body.draft_id:
            result = cloud_dialog.continue_turn(
                body.draft_id, body.message, user=user,
                scope_ref=body.scope_ref, corrections=corrections,
                change_ref=body.change_ref, request_ref=body.request_ref,
                session_id=body.session_id, trace=trace,
                prepare_only=workflow)
        else:
            result = cloud_dialog.start_turn(
                body.message, user=user, scope_ref=body.scope_ref,
                context=body.context, corrections=corrections,
                candidates=body.candidates, request_ref=body.request_ref,
                trace=trace, prepare_only=workflow)
    except cloud_dialog.DialogError as exc:
        raise HTTPException(400, exc.message) from exc
    if workflow:
        flow_id = body.flow_id or ("flow_" + uuid.uuid4().hex[:16])
        result["flow_id"] = flow_id
        result["ready_to_run"] = False
        if result.get("action") == "ready_to_run":
            change_id = str((result.get("pending") or {}).get("change_id") or "")
            scope = _review_dialog_scope(body.scope_ref, user)
            if not change_id or not scope:
                raise HTTPException(400, "缺少已核验的范围或更正编号")
            draft = review_execution.store().create_draft(
                user=user, scope={**scope, "as_of": None},
                scope_ref=str(body.scope_ref), change_id=change_id,
                flow_id=flow_id, session_id=body.session_id)
            result["ready_to_run"] = True
            result["execution_ref"] = draft["execution_ref"]
            result["execution_expires_at"] = draft["expires_at"]
            result["change_id"] = change_id
    if result.get("clarify") and not result.get("draft_id"):
        result["draft_id"] = cloud_dialog.save_draft(user, {
            "scope_ref": body.scope_ref,
            "session_id": body.session_id,
            "request_ref": result.get("request_ref"),
            "pending": {**(result.get("pending") or {}),
                        "missing": (result.get("clarify") or {}).get("missing")},
        })
    result.pop("pending", None)
    return result


@router.post("/review-runs", status_code=202)
def start_review_run(body: ReviewRunIn, user: dict = Depends(agent_auth)):
    """提交一次复核执行；同键同内容返回原任务，同键不同内容冲突。"""
    from app import review_chain, review_execution

    try:
        record, created = review_execution.store().submit(
            user=user, execution_ref=body.execution_ref,
            idempotency_key=body.idempotency_key)
    except review_execution.ExecutionError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    if created:
        threading.Thread(target=review_chain.execute,
                         args=(record["execution_id"],), daemon=True).start()
    return {"ok": True, "execution_id": record["execution_id"],
            "state": record.get("state"), "stage": record.get("stage"),
            "created": created, "flow_id": record.get("flow_id"),
            "scope_digest": record.get("scope_digest")}


def _public_execution(record: dict) -> dict:
    return {
        "ok": True,
        "execution_id": record.get("execution_id"),
        "flow_id": record.get("flow_id"),
        "state": record.get("state"),
        "stage": record.get("stage"),
        "change_id": record.get("change_id"),
        "scope_digest": record.get("scope_digest"),
        "result": record.get("result"),
        "receipts": record.get("receipts") or [],
        "attempts": record.get("attempts") or [],
        "error": record.get("error"),
        "cancel_requested": bool(record.get("cancel_requested")),
        "created_at": record.get("created_at"),
        "completed_at": record.get("completed_at"),
        "expires_at": record.get("expires_at"),
    }


@router.get("/review-runs/{execution_id}")
def get_review_run(execution_id: str, user: dict = Depends(agent_auth)):
    from app import review_execution

    try:
        record = review_execution.store().get(execution_id, user)
    except review_execution.ExecutionError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    return _public_execution(record)


@router.post("/review-runs/{execution_id}/cancel")
def cancel_review_run(execution_id: str, user: dict = Depends(agent_auth)):
    from app import review_execution

    try:
        record = review_execution.store().cancel(execution_id, user)
    except review_execution.ExecutionError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    return _public_execution(record)


@router.get("/review-runs/{execution_id}/observation")
def review_run_observation(execution_id: str, user: dict = Depends(agent_auth)):
    """只读查询平台观测并做同次关联；查不到就如实返回待关联，不重发推理。"""
    from app import agentarts_observation, review_execution

    try:
        record = review_execution.store().get(execution_id, user)
    except review_execution.ExecutionError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    cached = record.get("observation_link")
    if cached:
        return {"ok": True, "execution_id": execution_id,
                **agentarts_observation.public_view(cached), "cached": True}
    attempts = [item for item in record.get("attempts") or []
                if item.get("tool") in ("agentarts_workflow", "agentarts_runtime")]
    if not attempts:
        return {"ok": True, "execution_id": execution_id,
                "link_status": "not_applicable", "method": None, "trace_alias": None,
                "model_ms": None, "span_count": 0, "conflicts": [],
                "note": "本次执行没有云端外呼，未产生平台 Trace。", "cached": False}
    resource_id = (os.getenv("POLICE_AGENTARTS_OBS_RESOURCE_ID") or "").strip()
    if not agentarts_observation.configured() or not resource_id:
        return {"ok": True, "execution_id": execution_id,
                "link_status": "unconfigured", "method": None, "trace_alias": None,
                "model_ms": None, "span_count": 0, "conflicts": [],
                "note": "未配置平台观测地址或应用 ID；只显示业务回执，不伪造 Trace。",
                "cached": False}
    link = agentarts_observation.link_attempt(
        attempt=attempts[-1], resource_id=resource_id,
        session_id=attempts[-1].get("cloud_session_id"),
        expected_tools=["review_revision_facts", "review_event_facts",
                        "review_counterevidence"])
    review_execution.store().update(execution_id, observation_link=link)
    return {"ok": True, "execution_id": execution_id,
            **agentarts_observation.public_view(link), "cached": False}


@router.post("/scope")
def issue_scope(body: ScopeIn, user: dict = Depends(agent_auth)):
    """客户端只能申请选择；由后端核验可见性后签发短期不透明 scope_ref。"""
    from app import review_scope

    try:
        scope = review_scope.resolve_scope(
            user, region=(body.region or "yantai"),
            run_id=body.run_id, event_ids=body.event_ids,
            require_selection=True)
        issued = review_scope.issue_scope_ref(user, scope, ttl_s=body.ttl_s)
    except review_scope.ScopeError as exc:
        raise HTTPException(400, exc.message) from exc
    return {"ok": True, **issued}


@router.post("/revision-review")
def revision_review(body: RevisionReviewIn, user: dict = Depends(agent_auth)):
    """更正追溯：业务端确定性计算 + 显式选择云端或本地执行。

    云端分支只向工作流传 query、白名单范围与短期任务引用，不下发本地答案；
    返回后逐项核对工具回执，失败不静默改用本地补答。
    """
    from app import cloud_dialog, material_impact, review_chain, review_execution, review_scope

    try:
        scope = review_scope.verify_scope_ref(body.scope_ref, user)
    except review_scope.ScopeError as exc:
        raise HTTPException(400, exc.message) from exc
    if body.event_ids:
        chosen = {str(item).strip() for item in body.event_ids if str(item).strip()}
        if not chosen <= set(scope.get("event_ids") or []):
            raise HTTPException(400, "所选事件超出已签发范围，拒绝追溯。")
        scope = review_scope.resolve_scope(
            user, region=scope.get("region"), run_id=scope.get("run_id"),
            event_ids=sorted(chosen), require_selection=True)
    draft = None
    if body.draft_id:
        try:
            draft = cloud_dialog.consume_draft(body.draft_id, user,
                                               session_id=body.session_id)
        except cloud_dialog.DialogError as exc:
            raise HTTPException(400, exc.message) from exc
    change_ref = str(body.change_ref or
                     ((draft or {}).get("pending") or {}).get("change_ref") or "").strip()
    if not change_ref:
        raise HTTPException(400, "请先选择要追溯的更正记录。")

    material = agent_tools.material_store_status()
    if not material["connected"]:
        raise HTTPException(503, material["reason"] or "真实更正资料未接入")
    try:
        store = agent_tools._material_store()
    except agent_tools.ToolError as exc:
        raise HTTPException(503, exc.message) from exc
    revision = store.state["revisions"].get(change_ref)
    if not revision:
        raise HTTPException(404, "没有该更正记录或无权读取")
    if revision.get("region") != scope.get("region"):
        raise HTTPException(404, "该更正不属于当前范围")
    if revision.get("status") in ("wait_predecessor", "version_conflict"):
        raise HTTPException(409, "该更正的版本链未衔接，暂不能追溯影响。")
    if revision.get("source") and material.get("source_whitelist") and \
            revision.get("source") not in material["source_whitelist"]:
        raise HTTPException(409, "该更正来源不在允许清单内，需人工核对。")
    as_of = str(revision.get("available_at") or "").strip() or None
    cloud_ready = (agent_runtime.workflow_configured()
                   and agent_runtime.runtime_mode() != agent_runtime.MODE_LOCAL)
    if body.execution == "cloud" and not cloud_ready:
        raise HTTPException(503, "云端追溯工作流未配置或当前为本地模式，不能冒充云端验证。")
    if body.execution == "auto":
        execution = "cloud" if cloud_ready else "local"
    else:
        execution = body.execution

    # 独立预期：直接读冻结快照与有效格复算，不拿 result.cards 当标准。
    independent = material_impact.independent_expectation(
        store=store, change_id=change_ref, event_ids=scope["event_ids"], as_of=as_of)
    base = {
        "ok": True,
        "change_ref": change_ref,
        "as_of": as_of,
        "scope": review_scope.scope_summary(scope),
        "material": material,
        "read_only": True,
        "expected": {
            "independent": independent,
            "cards": [],
            "coverage": {},
            "snapshot_digest": (revision.get("snapshot") or {}).get("index_digest"),
        },
        "items": independent.get("decisions") or [],
        "missing": sorted({gap for row in independent.get("decisions") or []
                           for gap in row.get("missing") or []}),
        "note": ("受影响对象由业务端按冻结快照与有效格独立复算；云端只解释，"
                 "不猜编号、范围或清单。"),
    }
    if execution == "local":
        local = cloud_dialog.start_turn(
            body.message, user=user, scope_ref=body.scope_ref,
            corrections=[change_ref], request_ref=uuid.uuid4().hex[:16],
            as_of=as_of)
        cross_check = material_impact.compare_expectation(
            independent, local.get("decisions") or [])
        ok = bool(cross_check.get("ok"))
        return {**base, "path": "local", "execution_env": "local_reference",
                "status": "local_reference" if ok else "expected_mismatch",
                "ok": ok, "local": local,
                "answer": local.get("answer"),
                "verification": {"ok": ok, "source": "local_reference",
                                 "tool_executed": bool(local.get("tool_calls"))},
                "cross_check": cross_check,
                "new_correction_requested": False,
                "note": base["note"] + (
                    " 本次为本地参考实现，不计入云端成功。" if ok else
                    " 本地结果与独立复算不一致，按不一致保存。") }

    # 走统一的复核执行链：创建草稿 -> 提交 -> 同步执行（云端或显式本地委托）。
    try:
        draft_record = review_execution.store().create_draft(
            user=user, scope={**scope, "as_of": as_of},
            scope_ref=body.scope_ref, change_id=change_ref, flow_id=None,
            session_id=body.session_id)
        record, created = review_execution.store().submit(
            user=user, execution_ref=draft_record["execution_ref"],
            idempotency_key=body.idempotency_key or ("rr-" + uuid.uuid4().hex))
    except review_execution.ExecutionError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    final = review_chain.execute(record["execution_id"], allow_cloud=cloud_ready)
    state = str(final.get("state") or "")
    result = final.get("result") or {}
    if state != review_execution.STATUS_COMPLETED:
        error = final.get("error") or {}
        _audit({"kind": "revision_review", "change_ref": change_ref,
                "execution_id": record["execution_id"], "path": execution,
                "ok": False, "state": state,
                "error_code": error.get("code"), "user": user.get("username")})
        raise HTTPException(502, {
            "message": "更正追溯未完成：" + str(error.get("message") or "未知原因") +
                       "；未使用本地静默补答。",
            "execution_id": record["execution_id"],
            "error_code": error.get("code"),
        })
    verification = result.get("verification") or {}
    execution_env = str(result.get("execution_env") or "local_delegated")
    path = "cloud" if execution_env == "agentarts_workflow" else "local"
    cross_check = material_impact.compare_expectation(
        independent, result.get("cards") or [])
    verified = bool(verification.get("ok")) and bool(cross_check.get("ok"))
    status = ("expected_mismatch" if not cross_check.get("ok") else
              "verified" if path == "cloud" and verified else
              "tool_not_executed" if path == "cloud" and not verification.get("tool_executed") else
              "cloud_mismatch" if path == "cloud" else "local_reference")
    _audit({"kind": "revision_review", "change_ref": change_ref,
            "execution_id": record["execution_id"], "path": path,
            "ok": verified, "status": status,
            "execution_env": execution_env,
            "violations": verification.get("violations") or [],
            "user": user.get("username")})
    return {
        **base,
        "ok": verified,
        "path": path,
        "execution_env": execution_env,
        "status": status,
        "execution_id": record["execution_id"],
        "execution_ref": record.get("execution_ref"),
        "flow_id": record.get("flow_id"),
        "request_ref": result.get("request_ref"),
        "items": independent.get("decisions") or [],
        "expected": {
            "independent": independent,
            "cards": result.get("cards") or [],
            "coverage": result.get("coverage") or {},
            "snapshot_digest": result.get("snapshot_digest"),
        },
        "verification": verification,
        "stages": result.get("stages") or {},
        "cross_check": cross_check,
        "answer": result.get("summary"),
        "suggested_action": result.get("suggested_action"),
        "missing": sorted({gap for row in independent.get("decisions") or []
                           for gap in row.get("missing") or []} | {
                               gap for card in (result.get("cards") or [])
                               for gap in card.get("missing") or []}),
        "attempts": final.get("attempts") or [],
        "observation": result.get("observation") or {},
        "note": (base["note"] if verified else
                 base["note"] + (" 本地委托路径不计入云端成功。" if path == "local"
                                 else " 云端结果与业务端计算或工具回执不一致，按不一致保存。")),
    }


@router.get("/me")
def me(user: dict = Depends(agent_auth)):
    remote_ok = agent_runtime.remote_configured()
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
        "remote_configured": remote_ok,
        "available_modes": [
            {
                "id": agent_runtime.MODE_LOCAL,
                "label": "工作流模式（免费）",
                "billing": "free",
                "available": True,
                "description": "本地 6 智能体规则与只读工具编排，0 费用、响应快。",
            },
            {
                "id": agent_runtime.MODE_RUNTIME,
                "label": "华为云 AI（AgentArts）",
                "billing": "metered",
                "available": remote_ok,
                "description": "调用华为云 AgentArts Runtime 大模型推理（消耗云端额度；不可用时自动显式回退免费工作流）。",
            },
        ],
        "disclaimer": DISCLAIMER,
    }


@router.get("/tools")
def tools(user: dict = Depends(agent_auth)):
    return {"ok": True, "tools": agent_tools.tool_schemas()}


@router.get("/sessions")
def list_sessions(limit: int = 20, user: dict = Depends(agent_auth)):
    sessions = warning_store.list_agent_sessions(user=user, limit=limit)
    return {"ok": True, "count": len(sessions), "sessions": sessions}


@router.get("/sessions/{session_id}")
def get_session(session_id: str, limit: int = 20, user: dict = Depends(agent_auth)):
    history = warning_store.get_agent_session_history(session_id, user=user, limit=limit)
    return {"ok": True, **history}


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
                body.runtime_mode,
                scope_ref=body.scope_ref,
            ),
            timeout=outer_timeout,
        )
    except asyncio.TimeoutError as exc:
        raise HTTPException(504, "智能体执行超时；请缩小问题范围或稍后重试") from exc


def _sse_event(event_type: str, payload: dict) -> str:
    return ("event: " + event_type + "\n"
            + "data: " + json.dumps(payload, ensure_ascii=False, default=str) + "\n\n")


@router.post("/chat/stream")
async def chat_stream(body: ChatIn, user: dict = Depends(agent_auth)):
    """SSE 思考过程流：逐阶段推送，最后附完整响应包。"""
    loop = asyncio.get_running_loop()
    events: asyncio.Queue = asyncio.Queue()
    outcome: dict[str, Any] = {"final": None, "error": None}

    def push(event_type: str, payload: dict) -> None:
        try:
            loop.call_soon_threadsafe(events.put_nowait, (event_type, payload))
        except RuntimeError:
            # 客户端已断开或事件循环已关闭；思考过程不再推送。
            pass

    async def work() -> None:
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    run_agent,
                    body.message,
                    user,
                    body.case_id,
                    body.event_id,
                    body.session_id,
                    body.counterfactual,
                    body.runtime_mode,
                    push,
                    scope_ref=body.scope_ref,
                ),
                timeout=agent_runtime.outer_chat_timeout_s(),
            )
            outcome["final"] = result
        except asyncio.TimeoutError:
            outcome["error"] = {"code": "timeout",
                                "message": "智能体执行超时；请缩小问题范围或稍后重试"}
            push("error", outcome["error"])
        except Exception as exc:  # noqa: BLE001 - 流式接口把异常转成可读事件
            outcome["error"] = {"code": "stream_error", "message": f"智能体执行失败：{exc}"}
            push("error", outcome["error"])
        finally:
            try:
                loop.call_soon_threadsafe(events.put_nowait, None)
            except RuntimeError:
                pass

    task = asyncio.create_task(work())

    async def generate():
        yield _sse_event("open", {
            "session_id": body.session_id,
            "runtime_mode": body.runtime_mode or agent_runtime.runtime_mode(),
        })
        while True:
            try:
                item = await asyncio.wait_for(events.get(), timeout=15)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
                continue
            if item is None:
                break
            event_type, payload = item
            yield _sse_event(event_type, payload)
        if outcome["final"] is not None:
            yield _sse_event("final", outcome["final"])
        elif outcome["error"] is not None:
            yield _sse_event("error", outcome["error"])
        yield "event: done\ndata: {}\n\n"
        if not task.done():
            task.cancel()

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )