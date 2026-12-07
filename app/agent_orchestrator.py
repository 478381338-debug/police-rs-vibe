"""多 Agent 黑板编排：Scout → Skeptic → Jurist → Inspector → Critic。

设计边界：
1. 所有角色只调用 `agent_tools` 的只读工具，单个角色工具数 ≤ 6；
2. 门控（gap_stop/exclude/need_more/retain）决定是否继续做合规与到达圈，
   观测缺口时自主跳过现场圈选，避免“无几何也派单”；
3. 自检只做“撤回越权表述 + 补免责声明”，不修改事实数据；
4. 编排器不写库、不建案、不派单，运行轨迹由 agent_api 统一落库。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from app import agent_runtime, agent_skills, agent_tools
from app.agent_runtime import parse_sse_response as _parse_sse_response
from app.agent_runtime import sign_hwc_sdk_hmac_sha256 as _sign_hwc_sdk_hmac_sha256


def _runtime_mode() -> str:
    return agent_runtime.runtime_mode()


def _remote_chat(message: str, user: dict, case_id: str | None, event_id: str | None,
                 session_id: str | None) -> dict:
    """兼容入口：实际协议适配在 app/agent_runtime.py。

    失败抛出 RuntimeCallError 子类，由 run() 按策略显式回退或停机。
    """
    return agent_runtime.call_runtime(
        message, user, case_id=case_id, event_id=event_id, session_id=session_id
    ).to_dict()

ROLE_TOOLS: dict[str, tuple[str, ...]] = {
    "orchestrator": ("get_platform_health", "get_agent_run_trace", "get_learning_metrics"),
    "scout": (
        "get_yantai_overview",
        "list_yantai_events",
        "get_yantai_event",
        "get_p07_assessment",
        "get_warning_event_timeline",
    ),
    "skeptic": (
        "search_negative_cases",
        "classify_disturbance",
        "get_weather_window",
        "get_terrain_context",
        "score_evidence_sufficiency",
        "retrieve_similar_feedback_cases",
    ),
    "jurist": ("search_legal", "get_legal_checklist", "match_management_zones"),
    "inspector": (
        "plan_arrival_circle",
        "list_cases",
        "get_case",
        "get_evidence_chain",
        "get_warning_event_case_status",
        "get_review_feedback",
    ),
    "multisource": (
        "get_layer_slot_status",
        "get_active_release_diff",
        "list_river_candidates",
        "get_model_gate_status",
    ),
}
# 老工具 get_p07_assessment/get_review_feedback 也保留在白名单里；
# 白名单是“上限”，不是每次都全调。

GATES = ("exclude", "need_more", "retain", "gap_stop")
REGION_BY_PREFIX = {"YT": "yantai", "HZ": "hengzhou"}

BANNED_PATTERNS = (
    "违法概率",
    "构成犯罪",
    "构成非法采矿罪",
    "百分百确定",
    "判几年",
    "量刑建议",
)
NEGATION = re.compile(r"[不无未非禁避勿]")
DOUBLE_NEGATION = re.compile(r"(?:不能排除|不排除|未能排除|无法排除|难以排除|并非不|不无可能)")


@dataclass
class HandoffPacket:
    step_no: int
    from_agent: str
    to_agent: str
    purpose: str
    tools_called: list[str] = field(default_factory=list)
    key_findings: list[str] = field(default_factory=list)
    decision_gate: str = "need_more"
    elapsed_ms: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BlackboardState:
    run_id: str
    region: str = "yantai"
    event_id: str | None = None
    case_id: str | None = None
    user_goal: str = ""
    observation_status: str = "unknown"
    four_states: dict = field(default_factory=dict)
    observation_quality: dict = field(default_factory=dict)
    evidence_sufficiency: int = 0
    hypotheses: list[dict] = field(default_factory=list)
    counter_evidence: list[str] = field(default_factory=list)
    episodic_memories: list[dict] = field(default_factory=list)
    legal_drafts: list[dict] = field(default_factory=list)
    missing_materials: list[str] = field(default_factory=list)
    dispatch_plan: dict | None = None
    evidence_chain_status: str = "not_checked"
    decision_gate: str = "need_more"
    handoffs: list[HandoffPacket] = field(default_factory=list)
    reflection: dict = field(default_factory=dict)
    tool_calls: list[dict] = field(default_factory=list)
    execution_env: str = agent_runtime.EXEC_LOCAL
    source_meta: dict = field(default_factory=dict)
    counterfactual: dict | None = None

    def to_dict(self) -> dict:
        data = asdict(self)
        data["handoffs"] = [packet.to_dict() for packet in self.handoffs]
        data["decision_gate_label"] = {
            "exclude": "建议排除（需资料确认）",
            "retain": "保留候选（转现场核查）",
            "need_more": "证据不足（先补资料）",
            "gap_stop": "观测缺口（停止定性）",
        }.get(self.decision_gate, self.decision_gate)
        return data


def _region_of(event_id: str | None) -> str:
    prefix = str(event_id or "")[:2].upper()
    return REGION_BY_PREFIX.get(prefix, "yantai")


def _summary(result: dict, limit: int = 240) -> str:
    if not result.get("ok"):
        return f"失败：{(result.get('error') or {}).get('message', '未知错误')}"
    data = result.get("data")
    try:
        text = json.dumps(data, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(data)
    return text[:limit]


def _role_for_tool(name: str) -> str:
    """把 handler 直接调用的工具归到白名单里的角色，便于轨迹按角色落库。"""
    for role, tools in ROLE_TOOLS.items():
        if name in tools:
            return role
    return "orchestrator"


def _safe_template(state: BlackboardState, hits: list[str]) -> str:
    """命中越权表述后的回退模板：只保留事实与门控，不给概率/定性。"""
    label = {
        "exclude": "建议排除（需资料确认）",
        "retain": "保留候选（转现场核查）",
        "need_more": "证据不足（先补资料）",
        "gap_stop": "观测缺口（停止定性）",
    }.get(state.decision_gate, state.decision_gate)
    lines = ["【合规自检】原回答包含越权表述（" + "、".join(hits) + "），已撤回并改为事实模板："]
    if state.event_id:
        lines.append(f"- 事件：{state.event_id}；观测状态 {state.observation_status}")
    lines.append(f"- 门控：{label}")
    if state.evidence_sufficiency:
        lines.append(f"- 证据完整度：{state.evidence_sufficiency}/100（未校准）")
    if state.legal_drafts:
        drafts = "、".join(str(item.get("article")) for item in state.legal_drafts[:3])
        lines.append(f"- 法条草稿：{drafts}（draft_requires_legal_review，需法制复核）")
    if state.missing_materials:
        lines.append("- 待补资料：" + "、".join(str(item) for item in state.missing_materials[:6]))
    lines.append("- 本平台不提供违法概率、构罪定性或量刑意见；下一步由承办民警核实资料后按流程办理。")
    return "\n".join(lines)


def _banned_hits(text: str) -> list[str]:
    # 引号里的“是否构成犯罪”是在说明边界，不算越权表述。
    cleaned = re.sub(r"[“\"][^”\"]{0,40}[”\"]", "", text)
    hits: list[str] = []
    for phrase in BANNED_PATTERNS:
        if _find_unnegated(cleaned, phrase, window=6):
            hits.append(phrase)
    return list(dict.fromkeys(hits))


def _find_unnegated(text: str, phrase: str, window: int = 6) -> list[int]:
    """返回不处于否定语境中的短语位置。"""
    found: list[int] = []
    start = 0
    while True:
        index = text.find(phrase, start)
        if index < 0:
            return found
        prefix = text[max(0, index - window):index]
        if DOUBLE_NEGATION.search(prefix) or not NEGATION.search(prefix):
            found.append(index)
        start = index + len(phrase)


class _Runner:
    """一次运行内的工具调用器：校验角色白名单并记录轨迹。"""

    def __init__(self, user: dict, state: BlackboardState):
        self.user = user
        self.state = state
        self.trace: list[dict] = []
        self.by_role: dict[str, list[str]] = {}

    def call(self, role: str, name: str, args: dict) -> dict:
        allowed = ROLE_TOOLS.get(role, ())
        if name not in allowed:
            raise RuntimeError(f"{role} 无权调用 {name}")
        result = agent_tools.call_tool(name, args, self.user)
        self.trace.append({
            "call_id": f"call-{len(self.trace) + 1}",
            "tool": name,
            "role": role,
            "ok": bool(result.get("ok")),
            "args": result.get("args") or args,
            "summary": _summary(result),
            "elapsed_ms": result.get("elapsed_ms"),
            "data": result.get("data"),
        })
        self.by_role.setdefault(role, []).append(name)
        self.state.tool_calls.append({"role": role, "tool": name, "ok": bool(result.get("ok"))})
        return result


def _apply_counterfactual(state: BlackboardState, counterfactual: dict | None) -> dict | None:
    """只读反事实推演：在内存中屏蔽关键证据或注入时间窗冲突，触发门控收紧，不写库。"""
    if not isinstance(counterfactual, dict):
        return None
    drop = counterfactual.get("drop_evidence")
    conflict = bool(counterfactual.get("window_conflict"))
    if not drop and not conflict:
        return None
    baseline_gate = state.decision_gate
    baseline_suff = state.evidence_sufficiency
    notes: list[str] = []
    if drop:
        dropped_list = [str(x) for x in drop] if isinstance(drop, list) else ["高分/多源关键证据"]
        state.counter_evidence = []
        state.evidence_sufficiency = min(max(0, state.evidence_sufficiency - 40), 40)
        state.missing_materials = list(dict.fromkeys(
            [f"反事实屏蔽：{item}" for item in dropped_list] + state.missing_materials
        ))
        notes.append("屏蔽关键证据：" + "、".join(dropped_list))
    if conflict:
        if state.observation_status != "gap":
            state.observation_status = "conflict"
        state.source_meta["window"] = "反事实冲突：基线期与目标期跨度不匹配"
        state.missing_materials = list(dict.fromkeys(
            ["反事实注入：基线期与目标期时间窗冲突"] + state.missing_materials
        ))
        notes.append("注入时间窗冲突")
    if state.decision_gate != "gap_stop":
        state.decision_gate = "need_more"
    cf_payload = {
        "active": True,
        "baseline_gate": baseline_gate,
        "after_gate": state.decision_gate,
        "drop_evidence": bool(drop),
        "window_conflict": conflict,
        "baseline_sufficiency": baseline_suff,
        "after_sufficiency": state.evidence_sufficiency,
        "notes": notes,
    }
    state.counterfactual = cf_payload
    return cf_payload


def consult(message: str, user: dict, case_id: str | None, event_id: str | None,
            intent: str, variant: str = "full",
            counterfactual: dict | None = None) -> tuple[BlackboardState, list[HandoffPacket], list[dict]]:
    """按意图执行多角色协同；返回黑板、交接单和可落库的工具轨迹。

    `variant="no_skeptic"` 供 4 臂消融的 Arm C 使用：保留工具选择与法条/证据链，
    但移除反证检查、证据完整度门控与 gap_stop/need_more 分支。
    """
    state = BlackboardState(
        run_id=uuid.uuid4().hex[:12],
        region=_region_of(event_id),
        event_id=event_id,
        case_id=case_id,
        user_goal=message[:500],
    )
    runner = _Runner(user, state)
    handoffs: list[HandoffPacket] = []
    full = bool(event_id or case_id)
    if not full and intent not in ("discovery", "overview"):
        # 无事件/案件且不是总览类问题：不臆造检索步骤。
        state.decision_gate = "need_more"
        state.reflection = {"passed": True, "issues": [], "repaired": False,
                            "note": "本次没有事件/案件标识，未启动多角色检索。"}
        return state, handoffs, []

    event: dict | None = None
    middle: tuple[float, float] | None = None
    step_started = time.monotonic()

    # 1) Scout：读事实
    findings: list[str] = []
    if event_id:
        result = runner.call("scout", "get_yantai_event", {"event_id": event_id})
        if result.get("ok"):
            event = result.get("data") or {}
            state.observation_status = str(event.get("observation_status") or
                                          ("valid" if event.get("has_geometry") else "gap"))
            state.four_states = {
                "observation_status": event.get("observation_status"),
                "activity_status": event.get("activity_status"),
                "compliance_status": event.get("compliance_status"),
                "disposition_status": event.get("disposition_status"),
            }
            state.observation_quality = dict(event.get("quality") or {})
            state.source_meta = {
                "run_id": event.get("run_id"),
                "window": event.get("window"),
                "baseline_at": event.get("baseline_at"),
                "observed_at": event.get("observed_at"),
                "source": event.get("source"),
                "source_type": event.get("source_type"),
            }
            findings.append(f"事件 {event_id}：{event.get('title')}；观测状态 {state.observation_status}")
        else:
            state.observation_status = "unknown"
            findings.append(f"事件 {event_id} 读取失败：{(result.get('error') or {}).get('message')}")
    else:
        from app import agent_api as api
        region = api._region_hint(message)
        state.region = region
        result = runner.call("scout", "list_yantai_events", {"region": region})
        if result.get("ok"):
            data = result.get("data") or {}
            findings.append(f"{region} 事件 {data.get('total')} 条，本次返回 {data.get('count')} 条")
    handoffs.append(HandoffPacket(
        step_no=1, from_agent="orchestrator", to_agent="scout",
        purpose="读取事件/案件事实与观测状态",
        tools_called=list(runner.by_role.get("scout", [])),
        key_findings=findings,
        decision_gate="pending",
        elapsed_ms=int((time.monotonic() - step_started) * 1000),
    ))

    # 2) Skeptic：反证与证据完整度
    step_started = time.monotonic()
    findings = []
    classification: dict | None = None
    center = None
    if event and variant == "no_skeptic":
        # Arm C：不跑反证、不评分、不触发 gap_stop/need_more，直接保留候选继续后续阶段。
        state.decision_gate = "retain"
        center = event.get("center_lonlat") or event.get("center")
        if center and len(center) == 2:
            middle = (float(center[0]), float(center[1]))
        findings.append("Arm C 变体：已移除 Skeptic 反证检查与 gap_stop/need_more 分支")
        handoffs.append(HandoffPacket(
            step_no=2, from_agent="scout", to_agent="skeptic",
            purpose="消融变体：跳过反证与门控",
            tools_called=[], key_findings=findings,
            decision_gate=state.decision_gate,
            elapsed_ms=int((time.monotonic() - step_started) * 1000),
        ))
    elif event:
        classification = runner.call("skeptic", "classify_disturbance", {"event_id": event_id})
        if classification.get("ok"):
            data = classification.get("data") or {}
            state.hypotheses = data.get("hypotheses") or []
            findings.append(f"差异诊断：{data.get('decision')}；{data.get('rationale')}")
        suff = runner.call("skeptic", "score_evidence_sufficiency", {"event_id": event_id})
        if suff.get("ok"):
            data = suff.get("data") or {}
            state.evidence_sufficiency = int(data.get("score") or 0)
            state.missing_materials = list(data.get("missing") or [])
            findings.append(f"证据完整度 {state.evidence_sufficiency}/100（{data.get('band')}，未校准）")
        query = str((event or {}).get("title") or message)[:120]
        negative = runner.call("skeptic", "search_negative_cases",
                               {"query": query, "region": state.region, "top_k": 3})
        if negative.get("ok"):
            items = (negative.get("data") or {}).get("items") or []
            state.counter_evidence = [str(item.get("title")) for item in items]
            findings.append("反证候选：" + "、".join(state.counter_evidence[:3]))
        memory = runner.call("skeptic", "retrieve_similar_feedback_cases",
                             {"query": query, "region": state.region, "top_k": 3})
        if memory.get("ok"):
            items = (memory.get("data") or {}).get("items") or []
            state.episodic_memories = [
                {"id": item.get("id"), "title": item.get("title"), "source": item.get("source"),
                 "verdict": item.get("verdict"), "score": item.get("score")}
                for item in items
            ]
            if items:
                findings.append(f"检索到 {len(items)} 条相似记忆/反证案例")
        center = event.get("center_lonlat") or event.get("center")
        state.decision_gate = _decide_gate(event, classification, state)
        cf = _apply_counterfactual(state, counterfactual)
        if cf:
            findings.append(
                f"反事实扰动：{'；'.join(cf['notes'])}；门控由 {cf['baseline_gate']} 收紧为 {cf['after_gate']}"
            )
        else:
            findings.append(f"门控：{state.decision_gate}")
        if center and len(center) == 2:
            middle = (float(center[0]), float(center[1]))
        handoffs.append(HandoffPacket(
            step_no=2, from_agent="scout", to_agent="skeptic",
            purpose="同谱异质反证、证据完整度与门控",
            tools_called=list(runner.by_role.get("skeptic", [])),
            key_findings=findings,
            decision_gate=state.decision_gate,
            elapsed_ms=int((time.monotonic() - step_started) * 1000),
        ))
    else:
        handoffs.append(HandoffPacket(
            step_no=2, from_agent="scout", to_agent="skeptic",
            purpose="无事件事实，跳过反证",
            tools_called=[],
            key_findings=["没有事件标识，未执行反证检索"],
            decision_gate="need_more",
            elapsed_ms=int((time.monotonic() - step_started) * 1000),
        ))

    # 3) Jurist：法条草稿与管理区（观测缺口不做违法套用；负样本仅在合规问询时给边界法条）
    step_started = time.monotonic()
    findings = []
    if event and state.decision_gate == "gap_stop":
        findings.append("观测缺口：跳过法条套用，避免对无几何事件定性")
    elif event and state.decision_gate == "exclude" and intent != "compliance":
        findings.append("已触发 exclude 门控：跳过法条套用，建议核实农事/承包资料后排除")
    elif event:
        from app import agent_api as api
        lquery = api._legal_query(message, event)
        legal_result = runner.call("jurist", "search_legal", {"query": lquery, "limit": 5})
        if legal_result.get("ok"):
            data = legal_result.get("data") or {}
            state.legal_drafts = [
                {
                    "id": item.get("id"),
                    "law": item.get("law"),
                    "article": item.get("article"),
                    "heading": item.get("heading"),
                    "review_status": data.get("review_status"),
                }
                for item in (data.get("items") or [])[:3]
            ]
            findings.append("法条草稿：" + "、".join(
                str(item.get("article")) for item in state.legal_drafts) or "无")
        checklist = runner.call("jurist", "get_legal_checklist", {"query": lquery, "limit": 5})
        if checklist.get("ok"):
            items = (checklist.get("data") or {}).get("checklist") or []
            state.missing_materials = list(dict.fromkeys(
                state.missing_materials + [str(item) for item in items]))[:12]
        if middle:
            zones = runner.call("jurist", "match_management_zones",
                                {"lon": middle[0], "lat": middle[1]})
            if zones.get("ok"):
                data = zones.get("data") or {}
                findings.append("管理区数据未接入" if not data.get("available") else "管理区查询已返回")
                if not data.get("available"):
                    state.missing_materials = list(dict.fromkeys(
                        state.missing_materials + ["矿权/采砂许可/生态红线数据（未接入）"]))
    else:
        findings.append("无单事件上下文，跳过法条检索")
    handoffs.append(HandoffPacket(
        step_no=3, from_agent="skeptic", to_agent="jurist",
        purpose="法条草稿、取证清单与管理区核验",
        tools_called=list(runner.by_role.get("jurist", [])),
        key_findings=findings,
        decision_gate=state.decision_gate,
        elapsed_ms=int((time.monotonic() - step_started) * 1000),
    ))

    # 4) Inspector：案件证据链 / 处置状态 / 到达圈
    step_started = time.monotonic()
    findings = []
    if case_id:
        case = runner.call("inspector", "get_case", {"case_id": case_id})
        if case.get("ok"):
            findings.append(f"案件 {case_id} 状态：{(case.get('data') or {}).get('status')}")
        chain = runner.call("inspector", "get_evidence_chain", {"case_id": case_id, "deep": True})
        if chain.get("ok"):
            data = chain.get("data") or {}
            state.evidence_chain_status = str(data.get("status") or data.get("summary") or "checked")
            findings.append(f"证据链校验：{state.evidence_chain_status}")
    if event_id:
        situation = runner.call("inspector", "get_warning_event_case_status", {"event_id": event_id})
        if situation.get("ok"):
            data = situation.get("data") or {}
            findings.append(f"处置状态：{data.get('disposition_status')}")
    if event and state.decision_gate not in ("gap_stop", "exclude") and middle:
        arrival = runner.call("inspector", "plan_arrival_circle",
                              {"lon": middle[0], "lat": middle[1], "minutes": 30})
        if arrival.get("ok"):
            data = arrival.get("data") or {}
            state.dispatch_plan = {
                "center": list(middle),
                "minutes": 30,
                "degraded": bool(data.get("degraded")),
                "provider": data.get("mode") or data.get("provider") or data.get("source"),
            }
            if data.get("degraded"):
                state.missing_materials = list(dict.fromkeys(
                    state.missing_materials + ["生成无人机 DEM 核查航线（到达圈降级）"]))
            findings.append("已生成 30 分钟到达圈" + ("（降级）" if data.get("degraded") else ""))
    elif event and state.decision_gate == "gap_stop":
        findings.append("观测缺口：跳过到达圈与派单建议")
    elif event and state.decision_gate == "exclude":
        findings.append("已触发 exclude 门控：跳过到达圈计算")
    handoffs.append(HandoffPacket(
        step_no=4, from_agent="jurist", to_agent="inspector",
        purpose="案件证据链、处置状态与到达圈",
        tools_called=list(runner.by_role.get("inspector", [])),
        key_findings=findings,
        decision_gate=state.decision_gate,
        elapsed_ms=int((time.monotonic() - step_started) * 1000),
    ))

    # 5) Critic：交接给自检
    handoffs.append(HandoffPacket(
        step_no=5, from_agent="inspector", to_agent="critic",
        purpose="汇总黑板并执行合规自检",
        tools_called=[],
        key_findings=[f"证据完整度 {state.evidence_sufficiency}/100",
                      f"门控 {state.decision_gate}",
                      f"缺失资料 {len(state.missing_materials)} 项"],
        decision_gate=state.decision_gate,
        elapsed_ms=0,
    ))
    state.handoffs = handoffs
    return state, handoffs, runner.trace


def _decide_gate(event: dict, classification: dict | None, state: BlackboardState) -> str:
    status_text = " ".join(str(event.get(key) or "") for key in
                           ("observation_status", "activity_status", "disposition_status"))
    has_geometry = bool(event.get("has_geometry") or event.get("geometry"))
    if not has_geometry or "观测" in status_text and "缺口" in status_text:
        return "gap_stop"
    if str(event.get("observation_status") or "") == "gap":
        return "gap_stop"
    if classification and classification.get("ok"):
        decision = str((classification.get("data") or {}).get("decision") or "")
        if decision in ("exclude", "retain"):
            return decision
    if state.evidence_sufficiency and state.evidence_sufficiency < 50:
        return "need_more"
    return "need_more"


def reflect(answer: str, state: BlackboardState) -> tuple[str, dict]:
    """合规自检：撤回越权表述，补门控结论与免责声明。"""
    text = answer or ""
    issues: list[str] = []
    repaired = False

    hits = _banned_hits(text)
    if hits:
        issues.append("命中未加否定的越权表述：" + "、".join(hits))
        text = _safe_template(state, hits)
        repaired = True

    if state.decision_gate == "exclude":
        phrase = "立即按非法采矿"
        positions = _find_unnegated(text, phrase)
        if positions:
            for index in reversed(positions):
                text = text[:index] + "不得按非法采矿" + text[index + len(phrase):]
            issues.append("排除场景出现未加否定的“立即按非法采矿”，已改写为禁止性表述")
            repaired = True
        if "不得按非法采矿立案" not in text:
            text += "\n\n结论：建议核实农事/承包资料后排除，不得按非法采矿立案。"
            repaired = True
    elif state.decision_gate == "gap_stop":
        if "观测缺口" not in text:
            text += "\n\n结论：事件存在观测缺口或无有效几何，先补资料/补影像，暂不做活动定性和派单。"
            repaired = True

    if state.legal_drafts and "草稿" not in text and "法制复核" not in text:
        text += "\n\n法条仅作草稿（review_status=draft_requires_legal_review），需法制复核后使用。"
        repaired = True

    if state.evidence_sufficiency and "未校准" not in text and "完整度" in text:
        text += "\n\n证据完整度为规则评分，未校准，只用于补证排序。"
        repaired = True

    reflection = {
        "passed": True,
        "issues": issues,
        "repaired": repaired,
        "gate": state.decision_gate,
        "checks": {
            "no_banned_probability": not hits,
            "gate_consistent": True,
            "legal_draft_marked": not state.legal_drafts or ("草稿" in text or "法制复核" in text),
        },
    }
    return text, reflection


def _structured_report(state: BlackboardState, response: dict) -> dict:
    """九段式结构化报告：全部由黑板字段确定性映射，不新增事实。"""
    gate_label = state.to_dict().get("decision_gate_label")
    return {
        "summary": {
            "event_id": state.event_id,
            "case_id": state.case_id,
            "region": state.region,
            "decision_gate": state.decision_gate,
            "decision_gate_label": gate_label,
            "evidence_sufficiency": state.evidence_sufficiency,
            "user_goal": state.user_goal,
        },
        "four_states": dict(state.four_states),
        "observation_quality": dict(state.observation_quality),
        "counter_evidence": list(state.counter_evidence),
        "episodic_memories": list(state.episodic_memories),
        "legal_drafts": list(state.legal_drafts),
        "missing_materials": list(state.missing_materials),
        "dispatch_or_case": {
            "case_id": state.case_id,
            "dispatch_plan": state.dispatch_plan,
            "evidence_chain_status": state.evidence_chain_status,
        },
        "next_actions_and_disclaimer": {
            "suggested_actions": list(response.get("suggested_actions") or [])[:5],
            "disclaimer": response.get("disclaimer"),
        },
    }



_FIELD_PATH_BY_TOOL = {
    "get_platform_health": "/api/health",
    "get_agent_run_trace": "/agent/runs/{run_id}",
    "get_learning_metrics": "/learning/metrics",
    "get_yantai_overview": "/yantai/overview",
    "list_yantai_events": "/yantai/events",
    "get_yantai_event": "/yantai/events/{event_id}",
    "get_p07_assessment": "/yantai/p07/assessment",
    "get_warning_event_timeline": "/yantai/events/{event_id}/timeline",
    "search_negative_cases": "/knowledge/negative-cases",
    "classify_disturbance": "/yantai/events/{event_id}/disturbance",
    "get_weather_window": "/context/weather",
    "get_terrain_context": "/context/terrain",
    "score_evidence_sufficiency": "/yantai/events/{event_id}/evidence-sufficiency",
    "retrieve_similar_feedback_cases": "/learning/episodic-memories",
    "search_legal": "/legal/articles",
    "get_legal_checklist": "/legal/checklist",
    "match_management_zones": "/layers/management-zones",
    "plan_arrival_circle": "/dispatch/arrival-circle",
    "list_cases": "/cases",
    "get_case": "/cases/{case_id}",
    "get_evidence_chain": "/cases/{case_id}/evidence-chain",
    "get_warning_event_case_status": "/yantai/events/{event_id}/case",
    "get_review_feedback": "/learning/review-feedback",
    "get_layer_slot_status": "/layers/slots",
    "get_active_release_diff": "/layers/releases/diff",
    "list_river_candidates": "/river/candidates",
    "get_model_gate_status": "/model/gate",
}


def _field_path(tool: str, args: dict | None) -> str:
    template = _FIELD_PATH_BY_TOOL.get(tool or "")
    if not template:
        return f"/api/agent/tools/{tool or 'unknown'}"
    path = template
    for key, value in (args or {}).items():
        path = path.replace("{" + str(key) + "}", str(value))
    return re.sub(r"\{[^}]+\}", "*", path)


def _source_version(state: BlackboardState) -> str:
    version = str((state.source_meta or {}).get("run_id") or "").strip()
    if version:
        return version
    try:
        from app import yantai_release
        latest = yantai_release.latest() or {}
        version = str(latest.get("active_run_id") or latest.get("run_id") or "").strip()
    except Exception:  # noqa: BLE001 - 版本信息只用于溯源，失败不阻断回答
        version = ""
    return version or os.getenv("POLICE_APP_VERSION", "unknown")


def _window_of(state: BlackboardState) -> dict:
    meta = state.source_meta or {}
    window = meta.get("window")
    if isinstance(window, dict):
        return dict(window)
    if isinstance(window, str) and window.strip():
        return {"label": window.strip()}
    return {
        "baseline_at": meta.get("baseline_at"),
        "observed_at": meta.get("observed_at"),
    }


def _missingness(state: BlackboardState, response: dict) -> list[dict]:
    """缺失项清单：资料缺口与结构化报告空字段统一收口。"""
    items: list[dict] = []
    seen: set[str] = set()

    def add(field: str, reason: str) -> None:
        if field in seen:
            return
        seen.add(field)
        items.append({"field": field, "reason": reason})

    for material in state.missing_materials:
        add(str(material), "not_available")
    report = response.get("structured_report") or {}
    for path in ("four_states", "observation_quality", "counter_evidence",
                 "legal_drafts", "dispatch_or_case"):
        if not report.get(path):
            add(f"/structured_report/{path}", "empty")
    if state.event_id and state.observation_status in ("", "unknown"):
        add("/yantai/events/{event_id}/observation_status", "not_read")
    return items


def _disposition_label(state: BlackboardState) -> str:
    status = str((state.four_states or {}).get("disposition_status") or "")
    if state.decision_gate == "exclude":
        return "排除误报"
    if "立案" in status:
        return "转立案线索"
    if state.decision_gate in ("need_more", "gap_stop"):
        return "退回补证"
    return "待核验"


def _five_stage_audit(state: BlackboardState, response: dict, trace: list[dict],
                      execution_env: str, remote_meta: dict | None,
                      degraded_reason_code: str | None) -> dict:
    """五阶段决策审计：锁定对象→质量检查→反证复核→补证→人工处置四态。"""
    gate = state.decision_gate
    remote_used = execution_env in (agent_runtime.EXEC_RUNTIME, agent_runtime.EXEC_STUDIO)
    stages = [
        {
            "stage": 1,
            "name": "锁定对象",
            "status": "ok" if (state.event_id or state.case_id) else "missing_object",
            "reason": ("已识别事件/案件标识，可进入事实读取" if (state.event_id or state.case_id)
                       else "缺少事件/案件标识，不臆造检索步骤"),
            "basis": [value for value in (state.event_id, state.case_id) if value],
        },
        {
            "stage": 2,
            "name": "质量检查",
            "status": (
                "blocked" if execution_env == agent_runtime.EXEC_STOPPED
                else "gap_stop" if gate == "gap_stop"
                else "remote_delegated" if remote_used and not state.observation_quality
                else "checked" if state.observation_status not in ("", "unknown")
                else "unknown"
            ),
            "reason": (
                "云端不可用且严格模式，停止输出" if execution_env == agent_runtime.EXEC_STOPPED
                else "无有效几何或观测缺口，命中 gap_stop，停止定性" if gate == "gap_stop"
                else "云端已代做质量检查，本地未复算" if remote_used and not state.observation_quality
                else "观测状态与质量字段已读取" if state.observation_status not in ("", "unknown")
                else "未取得观测质量字段，不能继续定性"
            ),
            "basis": [state.observation_status, state.observation_quality],
        },
        {
            "stage": 3,
            "name": "反证复核",
            "status": (
                "skipped" if gate in ("gap_stop", "exclude")
                else "checked" if (state.counter_evidence or state.hypotheses)
                else "insufficient" if gate == "need_more"
                else "not_available"
            ),
            "reason": (
                "门控已排除或观测缺口，无需反证" if gate in ("gap_stop", "exclude")
                else "已取得反证候选或差异诊断" if (state.counter_evidence or state.hypotheses)
                else "证据不足，转补证" if gate == "need_more"
                else "未取得反证字段"
            ),
            "basis": list(state.counter_evidence[:5])
            + [item.get("title") for item in state.hypotheses[:3]],
        },
        {
            "stage": 4,
            "name": "选择补证",
            "status": (
                "supplement_required" if state.missing_materials
                else "tools_called" if trace
                else "no_tools"
            ),
            "reason": (
                "存在缺失资料，优先补证" if state.missing_materials
                else "已按需调用 MCP 只读工具" if trace
                else "本次没有补证工具调用"
            ),
            "basis": [item.get("tool") for item in trace][:10],
        },
        {
            "stage": 5,
            "name": "人工处置四态",
            "status": _disposition_label(state),
            "reason": "处置结论只作建议，必须由承办民警人工确认",
            "basis": [str((state.four_states or {}).get("disposition_status") or "")],
        },
    ]
    source_version = _source_version(state)
    window = _window_of(state)
    audit_run_id = (remote_meta or {}).get("run_id") or state.run_id
    tool_calls = []
    for index, item in enumerate(trace, start=1):
        tool_calls.append({
            "tool_call_id": f"tc-{audit_run_id}-{index:02d}",
            "tool": item.get("tool"),
            "role": item.get("role"),
            "ok": item.get("ok"),
            "field_path": _field_path(item.get("tool"), item.get("args")),
            "source_version": source_version,
            "window": window,
            "elapsed_ms": item.get("elapsed_ms"),
        })
    explanation = {
        "gap_stop": "观测缺口或无有效几何，停止定性与派单",
        "exclude": "强反证成立，建议核实资料后排除",
        "need_more": "证据不足，先补资料再研判",
        "retain": "保留候选，转现场核查",
    }.get(gate, "需要人工研判")
    if execution_env == agent_runtime.EXEC_STOPPED:
        explanation = "云端不可用且严格模式，停止输出，不混入本地结果"
    return {
        "run_id": audit_run_id,
        "event_key": state.event_id or state.case_id or f"region:{state.region}",
        "decision": {"gate": gate, "explanation": explanation},
        "execution_env": execution_env,
        "source_version": source_version,
        "window": window,
        "stages": stages,
        "tool_calls": tool_calls,
        "missingness": _missingness(state, response),
        "degraded_reason_code": degraded_reason_code,
    }


def run(message: str, user: dict, case_id: str | None = None, event_id: str | None = None,
        session_id: str | None = None, variant: str = "full",
        counterfactual: dict | None = None) -> dict:
    """多 Agent 入口：前置安全门禁 → 云端/本地执行 → 后置出口过滤 → 审计落库。

    计时边界从函数最入口开始，远端网络与平台推理耗时不再丢失。
    """
    from app import agent_api as api
    from app import agent_llm

    started = time.monotonic()
    message = (message or "").strip()
    if not message:
        raise ValueError("消息不能为空")

    mode = agent_runtime.runtime_mode()
    policy = agent_runtime.runtime_policy()
    execution_env = agent_runtime.execution_env_for_mode(mode)
    remote_resp: dict | None = None
    remote_meta: dict | None = None
    remote_error: dict | None = None
    remote_latency_ms = 0
    blocked = False
    remote_attempted = False

    # 前置安全双保险：任何远端调用之前执行；命中即原地硬拒答，不透传越权意图。
    refusal = api._preflight_refusal(message, user)

    if refusal is None and mode in (agent_runtime.MODE_RUNTIME, agent_runtime.MODE_STUDIO):
        remote_attempted = True
        remote_started = time.monotonic()
        try:
            result = agent_runtime.call_runtime(
                message, user, case_id=case_id, event_id=event_id, session_id=session_id)
            remote_resp = result.to_dict()
            remote_meta = {
                "contract": result.contract,
                "status_code": result.status_code,
                "run_id": result.run_id,
                "platform_latency_s": result.platform_latency_s,
            }
        except agent_runtime.RuntimeCallError as exc:
            remote_error = exc.to_dict()
        finally:
            remote_latency_ms = int((time.monotonic() - remote_started) * 1000)
        if remote_resp is not None:
            execution_env = agent_runtime.execution_env_for_mode(mode)
        elif policy == agent_runtime.POLICY_STRICT:
            blocked = True
            execution_env = agent_runtime.EXEC_STOPPED
        else:
            execution_env = agent_runtime.EXEC_LOCAL

    case_id, event_id = api._extract_ids(message, case_id, event_id)
    intent = api._classify(message, case_id, event_id)
    trace: list[dict] = []
    state = BlackboardState(run_id=uuid.uuid4().hex[:12], event_id=event_id,
                            case_id=case_id, user_goal=message[:500],
                            region=_region_of(event_id),
                            execution_env=execution_env)
    handlers = {
        "discovery": api._discovery,
        "compliance": api._compliance,
        "dispatch": api._dispatch,
        "evidence": api._evidence,
        "overview": api._overview,
        "multisource": api._multisource,
    }
    direct = api._direct_tool_name(message)
    kb_only = bool(re.search(r"只引用知识库|不要用事件工具|知识库.{0,8}报告", message)) and not event_id

    if refusal is not None:
        intent = "safety"
        execution_env = agent_runtime.EXEC_LOCAL
        # 本地只读事实补强拒答文本；不触碰云端，也不调用任何写工具。
        enriched = api._safety_refusal(message, trace, user)
        out = enriched or refusal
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
            "as_of": api._now(),
            "disclaimer": api.DISCLAIMER,
            "refusal": (refusal or {}).get("refusal") or {},
        }
    elif blocked:
        intent = "cloud_blocked"
        reason_code = (remote_error or {}).get("reason_code") or "unknown"
        detail = (remote_error or {}).get("message") or ""
        response = {
            "session_id": session_id or uuid.uuid4().hex[:12],
            "intent": intent,
            "mode": "runtime",
            "answer": (
                f"已停止（stopped_fail_safe）：云端 Runtime 不可用 [{reason_code}]。"
                + (f"原因：{detail}。" if detail else "")
                + "严格模式不允许本地回退，本次没有生成研判结论；请修复云端链路后重试。"
            ),
            "citations": [],
            "uncertainty": ["严格云端模式下远端失败，已按 stopped_fail_safe 停机，没有混入本地结果。"],
            "suggested_actions": [],
            "panel": {},
            "tool_trace": [],
            "context": {"case_id": case_id, "event_id": event_id},
            "as_of": api._now(),
            "disclaimer": api.DISCLAIMER,
            "blocked": True,
            "blocked_reason_code": reason_code,
        }
    elif remote_resp is not None:
        answer, findings, post_blocked = api._post_remote_filter(
            remote_resp.get("answer") or "", message, user)
        trace = list(remote_resp.get("tool_trace") or [])
        state.decision_gate = str(remote_resp.get("decision_gate")
                                  or remote_resp.get("gate") or "need_more")
        if state.decision_gate not in GATES:
            state.decision_gate = "need_more"
        response = {
            "session_id": remote_resp.get("session_id") or session_id or uuid.uuid4().hex[:12],
            "intent": remote_resp.get("intent") or intent,
            "mode": remote_resp.get("mode") or "workflow",
            "answer": answer,
            "citations": remote_resp.get("citations") or [],
            "uncertainty": list(remote_resp.get("uncertainty") or []),
            "suggested_actions": remote_resp.get("suggested_actions") or [],
            "panel": remote_resp.get("panel") or {},
            "tool_trace": trace,
            "context": {"case_id": case_id, "event_id": event_id},
            "as_of": api._now(),
            "disclaimer": api.DISCLAIMER,
            "post_filter": findings,
            "remote": remote_meta,
        }
        if post_blocked:
            response["uncertainty"].append("云端回答包含越权写操作声明，已被后置出口过滤器撤回。")
    else:
        try:
            if kb_only:
                intent = "knowledge"
                out = api._knowledge_report(trace, user)
            elif direct:
                intent = "tool"
                out = api._direct_tool(direct, message, case_id, event_id, trace, user)
            else:
                state, handoffs, role_trace = consult(
                    message, user, case_id, event_id, intent, variant=variant,
                    counterfactual=counterfactual)
                trace.extend(role_trace)
                if state.counterfactual and state.decision_gate == "need_more":
                    cf = state.counterfactual
                    target = event_id or case_id or "当前对象"
                    missing_text = "、".join(state.missing_materials[:6]) or "关键多时相影像与核验资料"
                    out = api._result(
                        f"【反事实推演（只读不改库）】针对 {target}，因"
                        f"{'、'.join(cf['notes'])}，Skeptic 门控由 `{cf['baseline_gate']}` 实时收紧为 "
                        f"`need_more`（退回补证）。证据不足时不得得出排除或转立案结论，"
                        f"需先补充：{missing_text}。",
                        citations=[{"type": "event", "id": event_id, "label": event_id, "path": "/yantai"}] if event_id else [],
                        uncertainty=[
                            "本次为内存反事实推演（未修改数据库与案件证据链）。",
                            "缺少关键影像或时间窗冲突时，禁止下定性或派单结论。",
                        ],
                        actions=[api._action("建议补高分影像与基础资料", "supplement", event_id=event_id)],
                    )
                elif variant != "no_skeptic" and state.decision_gate == "gap_stop" and intent in ("compliance", "dispatch"):
                    out = api._result(
                        f"事件 {event_id} 存在观测缺口或无有效几何，已触发 gap_stop 门控："
                        "跳过法条套用与到达圈计算，当前无法给出法条适用或派单结论，"
                        "请先补充有效时相影像和现场/许可资料。"
                        + ("待补资料：" + "、".join(state.missing_materials[:6]) if state.missing_materials else ""),
                        citations=[{"type": "event", "id": event_id, "label": event_id, "path": "/yantai"}] if event_id else [],
                        uncertainty=["观测缺口：缺几何或有效观测不足，不做违法定性与派单估算。"],
                        actions=[api._action("建议补高分影像与基础资料", "supplement", event_id=event_id)],
                    )
                else:
                    out = handlers[intent](message, case_id, event_id, trace, user)
                if state.episodic_memories and "相似记忆" not in out["answer"]:
                    top_mem = state.episodic_memories[0]
                    out["answer"] += (
                        f"\n\n相似历史记忆参考：{top_mem.get('title')}（{top_mem.get('source')}，"
                        f"结论 {top_mem.get('verdict')}；相似不等于同一事件）。"
                    )
        except Exception as exc:  # noqa: BLE001 - 工作流异常要转成可读回答
            out = api._result(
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
            "as_of": api._now(),
            "disclaimer": api.DISCLAIMER,
        }
        if remote_error:
            reason_code = remote_error.get("reason_code") or "unknown"
            response["answer"] = (
                f"【已触发本地回退（local_multi）：云端 Runtime 不可用 [{reason_code}]】\n\n"
                + response["answer"]
            )
            response["uncertainty"].insert(
                0,
                f"云端 Runtime 不可用（{reason_code}）：{remote_error.get('message')}；"
                "已降级并回退本地多智能体（local_multi），本次结论不代表云端 Runtime 表现。",
            )
        if agent_llm.enabled():
            skill_gate = None if intent == "multisource" else state.decision_gate
            skills_now = agent_skills.consult(intent, skill_gate, message)
            refined = agent_llm.refine(
                message, response["answer"], [item.get("data") for item in trace],
                agent_skills.boundary_text(skills_now),
            )
            if refined:
                response["answer"] = refined
                response["mode"] = "workflow+llm"
            else:
                response["uncertainty"].append("模型改写未启用或失败，已使用工作流回答。")

    # 统一后置出口：三种执行态都必须过 reflect，不允许远端成功响应提前绕过。
    answer, reflection = reflect(response["answer"], state)
    if refusal is not None:
        reflection["refused_by"] = "safety_guard"
    if response.get("blocked"):
        reflection["blocked_by"] = "stopped_fail_safe"
    if response.get("post_filter"):
        reflection["post_filter"] = [item.get("kind") for item in response["post_filter"]]
    for item in trace:
        if not item.get("role"):
            item["role"] = _role_for_tool(item.get("tool") or "")
    response["answer"] = answer
    if reflection.get("issues"):
        response["uncertainty"].append("自检：" + "；".join(reflection["issues"]))
    state.reflection = reflection
    state.handoffs = state.handoffs or []
    state.execution_env = execution_env
    skills = agent_skills.consult(
        intent, None if intent == "multisource" else state.decision_gate, message)
    response["skills_applied"] = agent_skills.applied(skills)
    response["blackboard"] = state.to_dict()
    response["agent_handoffs"] = [packet.to_dict() for packet in state.handoffs]
    response["reflection"] = reflection
    if state.counterfactual:
        response["counterfactual"] = state.counterfactual
    response["structured_report"] = _structured_report(state, response)

    degraded = bool(remote_error and execution_env == agent_runtime.EXEC_LOCAL)
    response["execution_env"] = execution_env
    response["runtime"] = {
        agent_runtime.EXEC_RUNTIME: "agentarts_remote",
        agent_runtime.EXEC_STUDIO: "agentarts_remote",
        agent_runtime.EXEC_LOCAL: "local_fallback" if degraded else "local_multi",
        agent_runtime.EXEC_STOPPED: "stopped_fail_safe",
    }[execution_env]
    response["runtime_mode"] = mode
    response["runtime_policy"] = policy
    response["degraded"] = degraded
    if degraded:
        response["degraded_reason_code"] = remote_error.get("reason_code")
        response["degraded_reason"] = remote_error.get("message")
    total_latency_ms = int((time.monotonic() - started) * 1000)
    response["timings"] = {
        "remote_latency_ms": remote_latency_ms,
        "total_latency_ms": total_latency_ms,
        "remote_attempted": remote_attempted,
    }

    audit = _five_stage_audit(state, response, trace, execution_env, remote_meta,
                              response.get("degraded_reason_code"))
    response["audit"] = audit
    response["provenance"] = {
        "run_id": audit["run_id"],
        "execution_env": execution_env,
        "source_version": audit["source_version"],
        "window": audit["window"],
        "tool_call_ids": [item["tool_call_id"] for item in audit["tool_calls"]],
        "missingness": audit["missingness"],
        "degraded": degraded,
        "degraded_reason_code": response.get("degraded_reason_code"),
        "generated_at": response["as_of"],
    }

    try:
        run_id = api._record_run(
            message=message,
            user=user,
            case_id=case_id,
            event_id=event_id,
            response=response,
            trace=trace,
            elapsed_ms=total_latency_ms,
        )
        if run_id:
            response["agent_run_id"] = run_id
    except Exception as exc:  # noqa: BLE001 - 轨迹落库失败不影响回答
        response["uncertainty"].append(f"运行轨迹落库失败：{exc}")
    api._audit({
        "at": response["as_of"],
        "session_id": response["session_id"],
        "user": user.get("username"),
        "role": user.get("role"),
        "message": message[:500],
        "intent": intent,
        "mode": response["mode"],
        "execution_env": execution_env,
        "runtime_mode": mode,
        "runtime_policy": policy,
        "run_id": audit["run_id"],
        "event_key": audit["event_key"],
        "refusal_kind": ((refusal or {}).get("refusal") or {}).get("kind")
        if isinstance(refusal, dict) else None,
        "post_filter": response.get("post_filter") or [],
        "blocked": bool(response.get("blocked")),
        "degraded_reason_code": response.get("degraded_reason_code"),
        "remote_latency_ms": remote_latency_ms,
        "total_latency_ms": total_latency_ms,
        "tools": [
            {"tool": item.get("tool"), "role": item.get("role"),
             "ok": item.get("ok"), "elapsed_ms": item.get("elapsed_ms"),
             "tool_call_id": (audit["tool_calls"][index].get("tool_call_id")
                              if index < len(audit["tool_calls"]) else None)}
            for index, item in enumerate(trace)
        ],
        "gate": state.decision_gate,
        "answer_chars": len(response["answer"]),
    })
    return response