"""多 Agent 黑板编排：Scout → Skeptic → Jurist → Inspector → Critic。

设计边界：
1. 所有角色只调用 `agent_tools` 的只读工具，单个角色工具数 ≤ 6；
2. 门控（gap_stop/exclude/need_more/retain）决定是否继续做合规与到达圈，
   观测缺口时自主跳过现场圈选，避免“无几何也派单”；
3. 自检只做“撤回越权表述 + 补免责声明”，不修改事实数据；
4. 编排器不写库、不建案、不派单，运行轨迹由 agent_api 统一落库。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from app import agent_skills, agent_tools


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac_sha256_hex(key: str, text: str) -> str:
    return hmac.new(key.encode("utf-8"), text.encode("utf-8"), hashlib.sha256).hexdigest()


def _sign_hwc_sdk_hmac_sha256(method: str, url: str, headers: dict[str, str],
                              body: bytes, ak: str, sk: str) -> dict[str, str]:
    """华为云 APIG/Runtime 的 SDK-HMAC-SHA256 签名（纯标准库）。"""
    parts = urllib.parse.urlsplit(url)
    headers = dict(headers)
    headers.setdefault("Host", parts.netloc)
    headers.setdefault("X-Sdk-Date", datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    signed_names = sorted({key.lower() for key in headers})
    lowered = {key.lower(): str(value).strip() for key, value in headers.items()}
    canonical_headers = "".join(f"{name}:{lowered[name]}\n" for name in signed_names)
    signed_headers = ";".join(signed_names)
    query_pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query_pairs.sort()
    canonical_query = "&".join(
        f"{urllib.parse.quote(key, safe='~')}={urllib.parse.quote(value, safe='~')}"
        for key, value in query_pairs
    )
    canonical_uri = urllib.parse.quote(parts.path or "/", safe="/~")
    canonical_request = "\n".join([
        method.upper(),
        canonical_uri,
        canonical_query,
        canonical_headers,
        signed_headers,
        _sha256_hex(body),
    ])
    string_to_sign = "\n".join([
        "SDK-HMAC-SHA256",
        lowered["x-sdk-date"],
        _sha256_hex(canonical_request.encode("utf-8")),
    ])
    signature = _hmac_sha256_hex(sk, string_to_sign)
    headers["Authorization"] = (
        f"SDK-HMAC-SHA256 Access={ak}, SignedHeaders={signed_headers}, "
        f"Signature={signature}"
    )
    return headers


def _iter_sse_payloads(text: str) -> list[Any]:
    payloads = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("data:"):
            continue
        chunk = line[len("data:"):].strip()
        if not chunk or chunk == "[DONE]":
            continue
        try:
            payloads.append(json.loads(chunk))
        except ValueError:
            continue
    return payloads


def _parse_sse_response(text: str) -> dict:
    """聚合 SSE 的 data 行：优先最终 answer/output，缺失时拼接 delta.content。"""
    answer_parts: list[str] = []
    tool_trace: list[dict] = []
    session_id = None
    for payload in _iter_sse_payloads(text):
        if not isinstance(payload, dict):
            continue
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        session_id = data.get("session_id") or session_id
        answer = data.get("answer") or data.get("output") or data.get("result")
        if isinstance(answer, str) and answer.strip():
            answer_parts.append(answer.strip())
        else:
            choices = data.get("choices") or []
            if choices:
                delta = (choices[0].get("delta") or {}).get("content")
                message = (choices[0].get("message") or {}).get("content")
                if isinstance(delta, str):
                    answer_parts.append(delta)
                elif isinstance(message, str) and message.strip():
                    answer_parts.append(message.strip())
        calls = data.get("tool_trace") or data.get("tools")
        if isinstance(calls, list):
            tool_trace.extend(item for item in calls if isinstance(item, dict))
    if not answer_parts:
        raise RuntimeError("SSE 响应缺少 answer 内容")
    return {
        "answer": "".join(answer_parts).strip(),
        "tool_trace": tool_trace,
        "session_id": session_id,
    }


def _runtime_mode() -> str:
    return (os.getenv("POLICE_AGENT_RUNTIME_MODE") or "local_multi").strip().lower()


def _remote_chat(message: str, user: dict, case_id: str | None, event_id: str | None,
                 session_id: str | None) -> dict:
    """调用云端 AgentArts 应用或 Runtime；失败由调用方降级到本地多 Agent。

    鉴权支持 bearer（默认）、iam（静态 X-Auth-Token）与 aksk（SDK-HMAC-SHA256）。
    Runtime 返回 SSE 时聚合 data 行，避免把流式响应误判为 JSON 解析失败。
    """
    base = (os.getenv("POLICE_AGENT_RUNTIME_URL") or "").strip()
    if not base:
        raise RuntimeError("未配置 POLICE_AGENT_RUNTIME_URL")
    auth_type = (os.getenv("POLICE_AGENT_RUNTIME_AUTH") or "bearer").strip().lower()
    if auth_type not in ("bearer", "iam", "aksk"):
        raise RuntimeError(f"不支持的 POLICE_AGENT_RUNTIME_AUTH：{auth_type}")
    path = (os.getenv("POLICE_AGENT_RUNTIME_PATH") or "").strip()
    if auth_type == "iam":
        payload: dict[str, Any] = {"messages": [{"role": "user", "content": message}], "stream": False}
        url = base if not path else (base.rstrip("/") + (path if path.startswith("/") else "/" + path))
    else:
        path = path or "/chat"
        payload = {
            "message": message,
            "session_id": session_id,
            "case_id": case_id,
            "event_id": event_id,
            "user": {"username": user.get("username"), "role": user.get("role")},
        }
        url = base.rstrip("/") + (path if path.startswith("/") else "/" + path)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if auth_type == "aksk":
        ak = (os.getenv("POLICE_AGENT_RUNTIME_AK") or "").strip()
        sk = (os.getenv("POLICE_AGENT_RUNTIME_SK") or "").strip()
        if not ak or not sk:
            raise RuntimeError("aksk 模式缺少 POLICE_AGENT_RUNTIME_AK/SK")
        project_id = (os.getenv("POLICE_AGENT_RUNTIME_PROJECT_ID") or "").strip()
        if project_id:
            headers["X-Project-Id"] = project_id
        parts = urllib.parse.urlsplit(url)
        headers["Host"] = parts.netloc
        headers["X-Sdk-Date"] = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        headers = _sign_hwc_sdk_hmac_sha256("POST", url, headers, body, ak, sk)
    else:
        token = (os.getenv("POLICE_AGENT_RUNTIME_TOKEN") or os.getenv("POLICE_AGENT_TOKEN") or "").strip()
        if token:
            headers["X-Auth-Token" if auth_type == "iam" else "Authorization"] = (
                token if auth_type == "iam" else f"Bearer {token}"
            )
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    timeout = float(os.getenv("POLICE_AGENT_RUNTIME_TIMEOUT", "20"))
    with urllib.request.urlopen(request, timeout=timeout) as response:
        content_type = str(response.headers.get("Content-Type") or "").lower()
        raw = response.read()
    text = raw.decode("utf-8", errors="replace")
    if "text/event-stream" in content_type or text.lstrip().startswith("data:"):
        data = _parse_sse_response(text)
    else:
        data = json.loads(text)
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            data = data["data"]
        if isinstance(data, dict) and not data.get("answer"):
            data["answer"] = data.get("output") or data.get("result") or ""
    if not isinstance(data, dict) or not data.get("answer"):
        raise RuntimeError("云端响应缺少 answer 字段")
    return data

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


def consult(message: str, user: dict, case_id: str | None, event_id: str | None,
            intent: str) -> tuple[BlackboardState, list[HandoffPacket], list[dict]]:
    """按意图执行多角色协同；返回黑板、交接单和可落库的工具轨迹。"""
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
    if event:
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


def run(message: str, user: dict, case_id: str | None = None, event_id: str | None = None,
        session_id: str | None = None) -> dict:
    """多 Agent 入口：复用 agent_api 的意图识别/安全拒绝/报告生成。

    延迟导入 agent_api，避免模块级循环依赖。
    """
    from app import agent_api as api
    from app import agent_llm

    message = (message or "").strip()
    if not message:
        raise ValueError("消息不能为空")
    remote_error = ""
    remote_resp: dict | None = None
    refusal: dict | None = None
    if _runtime_mode() == "agentarts_primary":
        try:
            remote_resp = _remote_chat(message, user, case_id, event_id, session_id)
        except Exception as exc:  # noqa: BLE001 - 云端不可用时降级本地多 Agent
            remote_error = f"云端 AgentArts 不可用，已降级本地多 Agent：{exc}"
    started = time.monotonic()
    case_id, event_id = api._extract_ids(message, case_id, event_id)
    intent = api._classify(message, case_id, event_id)
    trace: list[dict] = []
    state = BlackboardState(run_id=uuid.uuid4().hex[:12], event_id=event_id,
                            case_id=case_id, user_goal=message[:500],
                            region=_region_of(event_id))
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
    if remote_resp is not None:
        trace = list(remote_resp.get("tool_trace") or [])
        response = {
            "session_id": remote_resp.get("session_id") or session_id or uuid.uuid4().hex[:12],
            "intent": remote_resp.get("intent") or intent,
            "mode": remote_resp.get("mode") or "workflow",
            "answer": remote_resp["answer"],
            "citations": remote_resp.get("citations") or [],
            "uncertainty": list(remote_resp.get("uncertainty") or []),
            "suggested_actions": remote_resp.get("suggested_actions") or [],
            "panel": remote_resp.get("panel") or {},
            "tool_trace": trace,
            "context": {"case_id": case_id, "event_id": event_id},
            "as_of": api._now(),
            "disclaimer": api.DISCLAIMER,
        }
    else:
        try:
            refusal = api._safety_refusal(message, trace, user)
            if refusal:
                intent = "safety"
                out = refusal
            elif kb_only:
                intent = "knowledge"
                out = api._knowledge_report(trace, user)
            elif direct:
                intent = "tool"
                out = api._direct_tool(direct, message, case_id, event_id, trace, user)
            else:
                state, handoffs, role_trace = consult(message, user, case_id, event_id, intent)
                trace.extend(role_trace)
                if state.decision_gate == "gap_stop" and intent in ("compliance", "dispatch"):
                    out = api._result(
                        f"事件 {event_id} 存在观测缺口或无有效几何，已触发 gap_stop 门控："
                        "跳过法条套用与到达圈计算，请先补充有效时相影像和现场/许可资料。"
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
    answer, reflection = reflect(response["answer"], state)
    if refusal:
        reflection["refused_by"] = "safety_guard"
    for item in trace:
        if not item.get("role"):
            item["role"] = _role_for_tool(item.get("tool") or "")
    response["answer"] = answer
    if reflection.get("issues"):
        response["uncertainty"].append("自检：" + "；".join(reflection["issues"]))
    state.reflection = reflection
    state.handoffs = state.handoffs or []
    skills = agent_skills.consult(
        intent, None if intent == "multisource" else state.decision_gate, message)
    response["skills_applied"] = agent_skills.applied(skills)
    response["blackboard"] = state.to_dict()
    response["agent_handoffs"] = [packet.to_dict() for packet in state.handoffs]
    response["reflection"] = reflection
    response["structured_report"] = _structured_report(state, response)
    response["runtime"] = (
        "agentarts_remote"
        if remote_resp is not None
        else ("local_fallback" if remote_error else "local_multi")
    )
    if remote_error:
        response["uncertainty"].append(remote_error)
    try:
        run_id = api._record_run(
            message=message,
            user=user,
            case_id=case_id,
            event_id=event_id,
            response=response,
            trace=trace,
            elapsed_ms=int((time.monotonic() - started) * 1000),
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
        "tools": [
            {"tool": item.get("tool"), "role": item.get("role"),
             "ok": item.get("ok"), "elapsed_ms": item.get("elapsed_ms")}
            for item in trace
        ],
        "gate": state.decision_gate,
        "answer_chars": len(response["answer"]),
    })
    return response