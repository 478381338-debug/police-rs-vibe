"""MCP 协议核心（Tools + Resources + Prompts）。

`mcp_server/server.py`（stdio）与 `app/mcp_http.py`（Streamable HTTP）都
委托到这里，避免协议实现分叉。所有工具保持只读：本模块不提供任何写操作，
也不新增写工具。
"""
from __future__ import annotations

import hmac
import json
import os
from pathlib import Path
from typing import Any, Callable, Mapping

from app import agent_tools, config

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "police-remote-sensing-agent", "version": "0.2.0"}
SERVER_INSTRUCTIONS = (
    "只读工具：烟台/横州事件、法条/取证清单、案件与证据链、到达圈、持续学习记忆。"
    "工具返回的候选不是违法认定；法条是草稿；不要自动建案/派单/复核。"
)

ROLE_WHITELIST = ("reviewer", "officer")
DEFAULT_ROLE = "reviewer"
SERVICE_USER = {
    "id": 0,
    "username": "agent_service",
    "display_name": "智能体服务",
    "role": DEFAULT_ROLE,
    "active": True,
}

READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
}

NEGATIVE_CASES_PATH = config.ROOT / "data" / "agent_knowledge" / "negative_cases.json"
MODEL_CARD_PATH = config.ROOT / "docs" / "烟台2025试点模型卡-v2.md"
MODEL_CARD_LIMIT = 12000

ToolCaller = Callable[[str, dict, dict], dict]


def _error(request_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _ok(request_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


# ---------------------------------------------------------------- 身份解析


def resolve_mcp_user(cookies: Mapping[str, str] | None = None,
                     headers: Mapping[str, str] | None = None) -> dict | None:
    """Cookie 会话优先；无会话时用 Bearer 服务令牌 + X-Act-As-Role。

    角色必须落在白名单内，越权角色一律降级为 reviewer。
    """
    cookies = cookies or {}
    headers = {str(k).lower(): v for k, v in dict(headers or {}).items()}
    token_cookie = cookies.get("police_session") if cookies else None
    if token_cookie:
        try:
            from app import case_store

            user = case_store.session_user(token_cookie)
            if user:
                return user
        except Exception:  # noqa: BLE001 - 会话库异常时回退服务令牌
            pass
    expected = os.getenv("POLICE_AGENT_TOKEN", "").strip()
    header = str(headers.get("authorization") or "")
    if expected and header.lower().startswith("bearer "):
        token = header[7:].strip()
        if hmac.compare_digest(token, expected):
            role = str(headers.get("x-act-as-role") or "").strip().lower()
            if role not in ROLE_WHITELIST:
                role = DEFAULT_ROLE
            return {**SERVICE_USER, "role": role}
    return None


# ---------------------------------------------------------------- Tools


def tool_schemas() -> list[dict]:
    """在只读工具 schema 上补 MCP 规范注解。"""
    tools = []
    for item in agent_tools.tool_schemas():
        tools.append({
            "name": item["name"],
            "description": item["description"],
            "inputSchema": item["inputSchema"],
            "annotations": dict(READ_ONLY_ANNOTATIONS),
        })
    return tools


def _tool_result(result: dict) -> dict:
    return {
        "content": [{
            "type": "text",
            "text": json.dumps(result, ensure_ascii=False, default=str),
        }],
        "structuredContent": result,
        "isError": not bool(result.get("ok")),
    }


# ---------------------------------------------------------------- Resources


def _resource(uri: str, name: str, description: str, mime: str = "application/json") -> dict:
    return {"uri": uri, "name": name, "description": description, "mimeType": mime}


def list_resources() -> list[dict]:
    return [
        _resource("rs://events/yantai/overview", "烟台试点事件总览", "烟台试点事件总览与数据状态（只读）"),
        _resource("rs://knowledge/negative-cases", "反证库与学习记忆", "静态误报/灾害反证库 + 已激活的持续学习记忆"),
        _resource("rs://model-card/p07-v2", "P07 模型卡 v2", "烟台 2025 试点模型卡摘要（截断）", "text/markdown"),
        _resource("rs://layers/yantai/registry", "烟台多源槽位注册表", "L1–L8 活跃版本、数据日期与缺失字段摘要"),
    ]


def list_resource_templates() -> list[dict]:
    return [{
        "uriTemplate": "rs://events/{region}/{event_id}",
        "name": "事件冻结快照",
        "description": "按区域（yantai|hengzhou）与事件号读取事件快照和四态信息",
        "mimeType": "application/json",
    }, {
        "uriTemplate": "rs://skills/{name}",
        "name": "本地 Skill SOP",
        "description": "读取与 AgentArts 控制台同源的 SKILL.md（disturbance-triage/counter-evidence/legal-gap-check/field-dispatch）",
        "mimeType": "text/markdown",
    }]


def _read_text(path: Path, limit: int) -> tuple[str, bool]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return f"资源不可用：{exc}", False
    if len(text) > limit:
        return text[:limit] + "\n\n（已截断）", True
    return text, False


def _event_contents(uri: str, event_id: str, user: dict, caller: ToolCaller) -> dict:
    event = caller("get_yantai_event", {"event_id": event_id}, user)
    if not event.get("ok"):
        return _contents(uri, {"ok": False, "event_id": event_id, "error": event.get("error")})
    status = caller("get_warning_event_case_status", {"event_id": event_id}, user)
    payload = {
        "ok": True,
        "event": event.get("data"),
        "situation": status.get("data") if status.get("ok") else None,
        "situation_error": None if status.get("ok") else status.get("error"),
        "note": "快照来自平台只读事件层；四态信息由人工研判写入，缺失时不补造。",
    }
    return _contents(uri, payload)


def _contents(uri: str, payload: Any, mime: str = "application/json") -> dict:
    if isinstance(payload, str):
        text = payload
    else:
        text = json.dumps(payload, ensure_ascii=False, default=str)
    return {"contents": [{"uri": uri, "mimeType": mime, "text": text}]}


def read_resource(uri: str, user: dict, caller: ToolCaller) -> dict:
    uri = str(uri or "").strip()
    if uri == "rs://events/yantai/overview":
        result = caller("get_yantai_overview", {}, user)
        return _contents(uri, {"ok": result.get("ok"), "data": result.get("data"), "error": result.get("error")})
    if uri == "rs://knowledge/negative-cases":
        cases, truncated = _read_text(NEGATIVE_CASES_PATH, 40000)
        try:
            parsed = json.loads(cases)
        except ValueError:
            parsed = {"raw": cases}
        memories: list[dict] = []
        try:
            from app import warning_store

            list_memories = getattr(warning_store, "list_episodic_memories", None)
            if list_memories:
                memories = list_memories(active_only=True, limit=50)
        except Exception:  # noqa: BLE001 - 记忆库未初始化时只返回静态反证库
            memories = []
        return _contents(uri, {
            "static_negative_cases": parsed,
            "static_truncated": truncated,
            "episodic_memories": memories,
            "note": "静态反证库为人工整理；记忆库只包含已策展的人工结论，相似不等于同一事件。",
        })
    if uri == "rs://model-card/p07-v2":
        text, truncated = _read_text(MODEL_CARD_PATH, MODEL_CARD_LIMIT)
        return _contents(uri, text, "text/markdown")
    if uri == "rs://layers/yantai/registry":
        from app import yantai_layers

        overview = yantai_layers.layers_overview()
        slots = []
        for item in overview.get("layers") or []:
            slots.append({
                "slot_id": item.get("slot_id"),
                "label": item.get("label"),
                "status": item.get("status"),
                "status_label": item.get("status_label"),
                "active_version": item.get("active_version"),
                "data_date": item.get("data_date"),
                "limitations": (item.get("limitations") or [])[:3],
            })
        return _contents(uri, {
            "slots": slots,
            "snapshot": overview.get("snapshot"),
            "disclaimer": overview.get("disclaimer"),
        })
    if uri.startswith("rs://skills/"):
        from app import agent_skills

        name = uri[len("rs://skills/"):].strip().strip("/")
        skill = agent_skills.by_name(name)
        if not skill:
            raise LookupError(f"未知 Skill：{name}")
        path = config.ROOT / skill["path"]
        text, truncated = _read_text(path, 40000)
        return _contents(uri, text, "text/markdown")
    if uri.startswith("rs://events/"):
        parts = uri[len("rs://events/"):].split("/")
        if len(parts) == 2 and parts[0] in ("yantai", "hengzhou") and parts[1]:
            event_id = parts[1].upper()
            expected_region = "hengzhou" if event_id.startswith("HZ-") else "yantai"
            if parts[0] != expected_region:
                raise LookupError(f"事件 {event_id} 不属于区域 {parts[0]}")
            return _event_contents(uri, event_id, user, caller)
    raise LookupError(f"未知资源：{uri}")


# ---------------------------------------------------------------- Prompts


def list_prompts() -> list[dict]:
    return [
        {
            "name": "sop_differential_diagnosis",
            "description": "地表扰动差异诊断：先反证、后合规、缺资料弃权",
            "arguments": [{"name": "event_id", "description": "事件号，如 YT-E-2026-001", "required": True}],
        },
        {
            "name": "sop_evidence_audit",
            "description": "案件证据链审核：校验 HMAC 链并声明其效力边界",
            "arguments": [{"name": "case_id", "description": "案件号，如 CASE-...", "required": True}],
        },
        {
            "name": "sop_cross_region_sand_mining",
            "description": "跨区域河道采砂专项核查（烟台/横州）",
            "arguments": [
                {"name": "region", "description": "yantai | hengzhou", "required": True},
                {"name": "event_id", "description": "事件号", "required": False},
            ],
        },
        {
            "name": "sop_change_detection",
            "description": "多时相变化检测筛查：先影像有效性、再差异诊断与反证排误",
            "arguments": [{"name": "event_id", "description": "事件号，如 YT-E-2026-001", "required": True}],
        },
        {
            "name": "sop_review_plan",
            "description": "班次级补查计划组织：按疑点拆解、同景复用与资源上限生成只读草案",
            "arguments": [
                {"name": "run_id", "description": "分析批次 run_id", "required": False},
                {"name": "event_id", "description": "可选聚焦事件号", "required": False},
            ],
        },
    ]


def _prompt_messages(text: str) -> dict:
    return {"messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


def get_prompt(name: str, arguments: dict) -> dict:
    arguments = arguments or {}
    event_id = str(arguments.get("event_id") or "").strip().upper()
    case_id = str(arguments.get("case_id") or "").strip().upper()
    region = str(arguments.get("region") or "yantai").strip().lower()
    if name == "sop_differential_diagnosis":
        if not event_id:
            raise ValueError("缺少参数 event_id")
        text = (
            f"请对事件 {event_id} 做地表扰动差异诊断，严格按以下步骤，不得跳步或编造：\n"
            "1. 先用 get_yantai_event 读取事件事实，确认观测状态、是否有几何、质量指标。\n"
            "2. 若观测缺口或没有几何：直接输出 gap_stop，只说明缺什么资料，不做活动定性。\n"
            "3. 用 classify_disturbance、search_negative_cases、get_weather_window、get_terrain_context "
            "做同谱异质反证，逐条列出支持/反对/缺失。\n"
            "4. 只能在有强证据时给 retain/exclude/need_more；exclude 也要求补农事/承包资料确认，不得写成执法结论。\n"
            "5. 禁止输出违法概率、构罪结论、量刑建议；法条只能作为草稿并标注 draft_requires_legal_review。"
        )
        return _prompt_messages(text)
    if name == "sop_evidence_audit":
        if not case_id:
            raise ValueError("缺少参数 case_id")
        text = (
            f"请审核案件 {case_id} 的证据链：\n"
            "1. 用 get_case 读取案件与证据清单；用 get_evidence_chain(deep=true) 重算文件哈希。\n"
            "2. 逐条报告文件名、SHA-256 是否与登记值一致、是否缺拍摄时间/GPS/签到。\n"
            "3. 明确声明：哈希链只证明登记后未改动，不是法定电子签章，不证明内容真实。\n"
            "4. 只给补证建议，不得替用户提交复核结论或修改案件状态。"
        )
        return _prompt_messages(text)
    if name == "sop_cross_region_sand_mining":
        text = (
            f"请对 {region} 区域{'事件 ' + event_id if event_id else ''}做河道采砂专项核查：\n"
            "1. 读取事件/区域事实，确认是否为河道或洲滩地貌，是否有有效几何。\n"
            "2. 用 search_negative_cases 检索采砂/堆砂同谱异质案例（含合法采砂、航道疏浚、自然淤积）。\n"
            "3. 用 match_management_zones 查询管理区；若 available=false，必须如实说明未接入，不得推断有无许可。\n"
            "4. 用 search_legal('采砂') 给出草稿法条与取证清单，并标注需法制复核。\n"
            "5. 烟台与横州口径严格分离，禁止把两地统计混算；不得给违法概率或定性结论。"
        )
        return _prompt_messages(text)
    if name == "sop_change_detection":
        if not event_id:
            raise ValueError("缺少参数 event_id")
        text = (
            f"请对事件 {event_id} 执行多时相遥感变化检测筛查：\n"
            "1. 调用 get_yantai_event 读取事件基准期/监测期时间窗、有效观测质量与几何。\n"
            "2. 若无有效几何或观测缺口，直接输出 gap_stop，禁止凭空估算变化面积或位置。\n"
            "3. 调用 classify_disturbance、score_evidence_sufficiency 与 search_negative_cases 判断变化性质与反证。\n"
            "4. 必要时调用 get_weather_window 与 get_terrain_context 核对物候与地形干扰，给出 retain/need_more/exclude 门控。"
        )
        return _prompt_messages(text)
    if name == "sop_review_plan":
        run_id = str(arguments.get("run_id") or "").strip()
        scope_text = f"批次 {run_id}" if run_id else "当前生效批次"
        event_hint = f"（重点关注 {event_id}）" if event_id else ""
        text = (
            f"请针对{scope_text}{event_hint}生成班次级补查计划的只读疑点组织建议：\n"
            "1. 必须先调用 get_review_plan_context 读取受控事件事实、规则疑点（gap_id/question_type）和允许动作白名单。\n"
            "2. 只能使用工具返回的疑点类型（observation_gap/permit_status/baseline_confusion/activity_nature）与动作类型，禁止自行编造动作报价或更新许可结论。\n"
            "3. 说明哪些同 AOI 候选可复用同一景存量/高分影像，哪些仅需查询授权台账或等待观测。\n"
            "4. 明确声明：本输出为只读计划建议，正式预留影像名额与内业工时须由值班员在烟台预警「班次补查计划」抽屉人工确认。"
        )
        return _prompt_messages(text)
    raise LookupError(f"未知提示模板：{name}")


# ---------------------------------------------------------------- 分发


def handle_jsonrpc(request: dict, user: dict | None = None,
                   caller: ToolCaller | None = None,
                   scope_ref: str | None = None) -> tuple[dict | None, bool]:
    """处理单条 JSON-RPC 请求，返回 (response, keep_running)。"""
    if not isinstance(request, dict):
        return _error(None, -32600, "请求必须是 JSON 对象"), True
    method = request.get("method")
    request_id = request.get("id")
    params = request.get("params") or {}
    user = user or dict(SERVICE_USER)
    caller = caller or (lambda name, args, actor: agent_tools.call_tool(name, args, actor))

    if request_id is None:
        # 通知类消息（notifications/initialized 等）不需要响应。
        return None, method != "exit"
    if method == "initialize":
        return _ok(request_id, {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
                "prompts": {"listChanged": False},
            },
            "serverInfo": dict(SERVER_INFO),
            "instructions": SERVER_INSTRUCTIONS,
        }), True
    if method == "ping":
        return _ok(request_id, {}), True
    if method == "tools/list":
        return _ok(request_id, {"tools": tool_schemas()}), True
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _error(request_id, -32602, "arguments 必须是对象"), True
        if name not in agent_tools.TOOL_SPECS:
            return _error(request_id, -32602, f"未知工具：{name}"), True
        # 连接级范围：服务令牌只证明服务身份，范围仍由后端签发的 scope_ref 决定。
        if scope_ref and "scope_ref" in (agent_tools.TOOL_SPECS[name].get("inputSchema")
                                         or {}).get("properties", {}):
            arguments = {**arguments, "scope_ref": arguments.get("scope_ref") or scope_ref}
        try:
            result = caller(str(name), arguments, user)
        except Exception as exc:  # noqa: BLE001 - 工具错误要回给客户端
            return _ok(request_id, {
                "content": [{"type": "text", "text": f"工具调用失败：{exc}"}],
                "isError": True,
            }), True
        return _ok(request_id, _tool_result(result)), True
    if method == "resources/list":
        return _ok(request_id, {"resources": list_resources()}), True
    if method == "resources/templates/list":
        return _ok(request_id, {"resourceTemplates": list_resource_templates()}), True
    if method == "resources/read":
        uri = str(params.get("uri") or "").strip()
        if not uri:
            return _error(request_id, -32602, "缺少 uri"), True
        try:
            return _ok(request_id, read_resource(uri, user, caller)), True
        except LookupError as exc:
            return _error(request_id, -32002, str(exc)), True
    if method == "prompts/list":
        return _ok(request_id, {"prompts": list_prompts()}), True
    if method == "prompts/get":
        name = str(params.get("name") or "").strip()
        try:
            return _ok(request_id, get_prompt(name, params.get("arguments") or {})), True
        except ValueError as exc:
            return _error(request_id, -32602, str(exc)), True
        except LookupError as exc:
            return _error(request_id, -32602, str(exc)), True
    if method == "shutdown":
        return _ok(request_id, None), False
    return _error(request_id, -32601, f"未实现的方法：{method}"), True


def handle_batch(payload: Any, user: dict | None = None,
                 caller: ToolCaller | None = None,
                 scope_ref: str | None = None) -> list[dict] | dict | None:
    """批量请求：返回响应数组；单条通知返回 None。"""
    if isinstance(payload, list):
        if not payload:
            return _error(None, -32600, "空的批量请求")
        responses = []
        for item in payload:
            response, _keep = handle_jsonrpc(item, user=user, caller=caller,
                                              scope_ref=scope_ref)
            if response is not None:
                responses.append(response)
        return responses or None
    response, _keep = handle_jsonrpc(payload, user=user, caller=caller,
                                      scope_ref=scope_ref)
    return response


def health_payload(user: dict | None = None) -> dict:
    return {
        "ok": True,
        "protocolVersion": PROTOCOL_VERSION,
        "server": dict(SERVER_INFO),
        "tools": len(agent_tools.TOOL_SPECS),
        "resources": len(list_resources()),
        "resource_templates": len(list_resource_templates()),
        "prompts": len(list_prompts()),
        "authenticated": bool(user),
        "read_only": True,
    }