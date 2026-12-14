"""AgentArts Runtime 客户端：执行环境枚举、协议适配、鉴权与错误分类。

设计边界：
1. 只在 `agentarts_primary` / `agentarts_studio` 模式下被调用；失败时由编排器
   按 `strict_cloud_only` / `demo_with_visible_fallback` 策略决定停机还是显式回退。
2. 协议契约不写死：`POLICE_AGENT_RUNTIME_CONTRACT` 可指定 messages / inputs /
   query / studio；`auto` 仅在 400/415/422 这类参数契约错误时切换候选，不重试
   401/403/429/5xx，也不吞掉超时。
3. 只记录状态码、契约名和平台 run_id；不记录令牌、签名或请求头。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# ---------------------------------------------------------------- 执行环境枚举

EXEC_RUNTIME = "agentarts_runtime"
EXEC_STUDIO = "agentarts_studio_preview"
EXEC_LOCAL = "local_multi"
EXEC_STOPPED = "stopped_fail_safe"
EXECUTION_ENVS = (EXEC_RUNTIME, EXEC_STUDIO, EXEC_LOCAL, EXEC_STOPPED)

MODE_LOCAL = "local_multi"
MODE_RUNTIME = "agentarts_primary"
MODE_STUDIO = "agentarts_studio"
RUNTIME_MODES = (MODE_LOCAL, MODE_RUNTIME, MODE_STUDIO)

POLICY_DEMO = "demo_with_visible_fallback"
POLICY_STRICT = "strict_cloud_only"
RUNTIME_POLICIES = (POLICY_DEMO, POLICY_STRICT)

CONTRACT_AUTO = "auto"
CONTRACT_CHOICES = ("auto", "messages", "inputs", "query", "studio")

_MODE_ALIASES = {
    "agentarts_primary": MODE_RUNTIME,
    "agentarts_runtime": MODE_RUNTIME,
    "agentarts_studio": MODE_STUDIO,
    "agentarts_studio_preview": MODE_STUDIO,
    "local_multi": MODE_LOCAL,
    "local": MODE_LOCAL,
}

DISCOVERED_CONTRACTS: dict[str, str] = {}


class RuntimeCallError(RuntimeError):
    """远端调用失败；reason_code 用于前端与审计的显式状态码。"""

    reason_code = "runtime_error"

    def __init__(self, message: str, *, status_code: int | None = None,
                 reason_code: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        if reason_code:
            self.reason_code = reason_code

    def to_dict(self) -> dict:
        return {
            "reason_code": self.reason_code,
            "status_code": self.status_code,
            "message": str(self),
        }


class RuntimeAuthError(RuntimeCallError):
    reason_code = "auth_error"


class RuntimeTimeoutError(RuntimeCallError):
    reason_code = "timeout"


class RuntimeConnectionError(RuntimeCallError):
    reason_code = "connect_error"


class RuntimeProtocolError(RuntimeCallError):
    reason_code = "protocol_error"


class RuntimeConfigError(RuntimeCallError):
    reason_code = "config_missing"


@dataclass
class RemoteResult:
    answer: str
    tool_trace: list[dict] = field(default_factory=list)
    session_id: str | None = None
    run_id: str | None = None
    trace_id: str | None = None
    task_id: str | None = None
    status_code: int = 200
    contract: str = ""
    latency_ms: int = 0
    platform_latency_s: float | None = None
    sse: bool = False
    thinking_steps: list[dict] = field(default_factory=list)
    extra: dict = field(default_factory=dict)
    request_id: str | None = None

    def to_dict(self) -> dict:
        data = dict(self.extra)
        data.update({
            "answer": self.answer,
            "tool_trace": self.tool_trace,
            "session_id": self.session_id,
            "run_id": self.run_id,
            "trace_id": self.trace_id,
            "task_id": self.task_id,
            "status_code": self.status_code,
            "contract": self.contract,
            "latency_ms": self.latency_ms,
            "platform_latency_s": self.platform_latency_s,
            "sse": self.sse,
            "thinking_steps": self.thinking_steps,
            "request_id": self.request_id,
        })
        return data


# ---------------------------------------------------------------- 配置解析

def normalize_mode(raw: str | None) -> str | None:
    text = (raw or "").strip().lower()
    if not text:
        return None
    return _MODE_ALIASES.get(text)


def runtime_mode() -> str:
    raw = (os.getenv("POLICE_AGENT_RUNTIME_MODE") or MODE_LOCAL).strip().lower()
    return _MODE_ALIASES.get(raw, MODE_LOCAL)


def remote_configured() -> bool:
    """检查华为云 AgentArts Runtime 所需 URL 与鉴权凭据是否已就绪（不暴露密钥）。"""
    url = (os.getenv("POLICE_AGENT_RUNTIME_URL") or "").strip()
    if not url:
        return False
    auth_type = (os.getenv("POLICE_AGENT_RUNTIME_AUTH") or "bearer").strip().lower()
    if auth_type in ("aksk", "v11"):
        ak = (os.getenv("POLICE_AGENT_RUNTIME_AK") or os.getenv("HUAWEICLOUD_SDK_AK") or "").strip()
        sk = (os.getenv("POLICE_AGENT_RUNTIME_SK") or os.getenv("HUAWEICLOUD_SDK_SK") or "").strip()
        return bool(ak and sk)
    if auth_type in ("bearer", "iam"):
        return bool((os.getenv("POLICE_AGENT_RUNTIME_TOKEN") or "").strip())
    return False


def execution_env_for_mode(mode: str | None = None) -> str:
    mode = mode or runtime_mode()
    if mode == MODE_RUNTIME:
        return EXEC_RUNTIME
    if mode == MODE_STUDIO:
        return EXEC_STUDIO
    return EXEC_LOCAL


def runtime_policy() -> str:
    raw = (os.getenv("POLICE_AGENT_RUNTIME_POLICY") or POLICY_DEMO).strip().lower()
    return raw if raw in RUNTIME_POLICIES else POLICY_DEMO


def runtime_contract() -> str:
    raw = (os.getenv("POLICE_AGENT_RUNTIME_CONTRACT") or CONTRACT_AUTO).strip().lower()
    return raw if raw in CONTRACT_CHOICES else CONTRACT_AUTO


def outer_chat_timeout_s() -> float:
    try:
        value = float(os.getenv("POLICE_AGENT_CHAT_TIMEOUT_S", "45"))
    except ValueError:
        value = 45.0
    return max(10.0, value)


def runtime_health_summary() -> dict:
    """非敏感运行时摘要：不含远端 URL、凭据或租户标识。"""
    mode = runtime_mode()
    return {
        "mode": mode,
        "execution_env": execution_env_for_mode(mode),
        "policy": runtime_policy(),
        "timeout_s": outer_chat_timeout_s(),
        "remote_configured": remote_configured(),
    }


def runtime_timeout_s() -> float:
    """远端超时严格低于 /chat 外层 wait_for，预留 5 s 做兜底与序列化。"""
    try:
        value = float(os.getenv("POLICE_AGENT_RUNTIME_TIMEOUT", "40"))
    except ValueError:
        value = 40.0
    ceiling = max(5.0, outer_chat_timeout_s() - 5.0)
    return min(max(1.0, value), ceiling)


def runtime_base_url() -> str:
    base = (os.getenv("POLICE_AGENT_RUNTIME_URL") or "").strip()
    if not base:
        raise RuntimeConfigError("未配置 POLICE_AGENT_RUNTIME_URL")
    if "/runtimes/" in base and "invocations" in base:
        return base
    path = (os.getenv("POLICE_AGENT_RUNTIME_PATH") or "").strip()
    if path:
        return base.rstrip("/") + (path if path.startswith("/") else "/" + path)
    if runtime_mode() == MODE_STUDIO:
        return base
    parts = urllib.parse.urlsplit(base)
    if parts.path not in ("", "/"):
        return base
    return base.rstrip("/") + "/chat"


def runtime_auth_type() -> str:
    auth_type = (os.getenv("POLICE_AGENT_RUNTIME_AUTH") or "bearer").strip().lower()
    if auth_type not in ("bearer", "iam", "aksk", "v11"):
        raise RuntimeConfigError(f"不支持的 POLICE_AGENT_RUNTIME_AUTH：{auth_type}")
    return auth_type


def runtime_v11_region() -> str:
    return (os.getenv("POLICE_AGENT_RUNTIME_REGION") or os.getenv("HUAWEICLOUD_SDK_REGION") or "cn-southwest-2").strip()


def runtime_v11_service() -> str:
    return (os.getenv("POLICE_AGENT_RUNTIME_V11_SERVICE") or "agentarts").strip()


# ---------------------------------------------------------------- 鉴权与签名

def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac_sha256_hex(key: str, text: str) -> str:
    return hmac.new(key.encode("utf-8"), text.encode("utf-8"), hashlib.sha256).hexdigest()


def sign_hwc_sdk_hmac_sha256(method: str, url: str, headers: dict[str, str],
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


def _hkdf_der_key_sha256(ak: str, sk: str, info: str) -> bytes:
    """Huawei Cloud V11 HKDF-SHA256 派生签名密钥（纯标准库实现）。"""
    prk = hmac.new(ak.encode("utf-8"), sk.encode("utf-8"), hashlib.sha256).digest()
    okm = hmac.new(prk, info.encode("utf-8") + b"\x01", hashlib.sha256).digest()
    return okm.hex().encode("utf-8")


def sign_hwc_v11_hmac_sha256(method: str, url: str, headers: dict[str, str],
                                 ak: str, sk: str, *, region: str = "cn-southwest-2",
                                 service: str = "agentarts") -> dict[str, str]:
    """华为云 AgentArts 运行时数据面 V11-HMAC-SHA256 签名（不签 body，规范 URI 带尾部斜杠）。"""
    parts = urllib.parse.urlsplit(url)
    headers = dict(headers)
    now = datetime.now(timezone.utc)
    sdk_date = headers.setdefault("X-Sdk-Date", now.strftime("%Y%m%dT%H%M%SZ"))
    headers.setdefault("Host", parts.netloc)
    headers["X-Sdk-Content-Sha256"] = "UNSIGNED-PAYLOAD"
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
    if not canonical_uri.endswith("/"):
        canonical_uri += "/"
    canonical_request = "\n".join([
        method.upper(),
        canonical_uri,
        canonical_query,
        canonical_headers,
        signed_headers,
        "UNSIGNED-PAYLOAD",
    ])
    info = f"{sdk_date[:8]}/{region}/{service}"
    string_to_sign = "\n".join([
        "V11-HMAC-SHA256",
        sdk_date,
        info,
        _sha256_hex(canonical_request.encode("utf-8")),
    ])
    dkey = _hkdf_der_key_sha256(ak, sk, info)
    signature = hmac.new(dkey, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    headers["Authorization"] = (
        f"V11-HMAC-SHA256 Credential={ak}/{info}, SignedHeaders={signed_headers}, "
        f"Signature={signature}"
    )
    return headers


def _apply_auth(headers: dict[str, str], body: bytes, url: str) -> dict[str, str]:
    auth_type = runtime_auth_type()
    if auth_type in ("aksk", "v11"):
        ak = (os.getenv("POLICE_AGENT_RUNTIME_AK") or os.getenv("HUAWEICLOUD_SDK_AK") or "").strip()
        sk = (os.getenv("POLICE_AGENT_RUNTIME_SK") or os.getenv("HUAWEICLOUD_SDK_SK") or "").strip()
        if not ak or not sk:
            raise RuntimeConfigError("aksk/v11 模式缺少 POLICE_AGENT_RUNTIME_AK/SK")
        use_v11 = (auth_type == "v11"
                   or os.getenv("POLICE_AGENT_RUNTIME_SIGNER", "").strip().lower() == "v11"
                   or "huaweicloud-agentarts.com" in url)
        if use_v11:
            return sign_hwc_v11_hmac_sha256(
                "POST", url, headers, ak, sk,
                region=runtime_v11_region(), service=runtime_v11_service(),
            )
        project_id = (os.getenv("POLICE_AGENT_RUNTIME_PROJECT_ID") or os.getenv("HUAWEICLOUD_PROJECT_ID") or "").strip()
        if project_id:
            headers["X-Project-Id"] = project_id
        return sign_hwc_sdk_hmac_sha256("POST", url, headers, body, ak, sk)
    token = (os.getenv("POLICE_AGENT_RUNTIME_TOKEN") or os.getenv("POLICE_AGENT_TOKEN") or "").strip()
    if token:
        headers["X-Auth-Token" if auth_type == "iam" else "Authorization"] = (
            token if auth_type == "iam" else f"Bearer {token}"
        )
    return headers


# ---------------------------------------------------------------- 载荷契约

WORKFLOW_INPUT_KEYS = frozenset({
    "query", "scope_ref", "scope_state", "region_alias", "business_run_id",
    "release_id", "change_ref", "as_of", "request_ref", "context_ref",
})


def workflow_configured() -> bool:
    """独立工作流端点是否配置（与普通 chat 端点分开，避免串用契约）。"""
    return bool((os.getenv("POLICE_AGENT_RUNTIME_WORKFLOW_URL") or "").strip())


def workflow_url() -> str:
    url = (os.getenv("POLICE_AGENT_RUNTIME_WORKFLOW_URL") or "").strip()
    if not url:
        raise RuntimeConfigError("未配置 POLICE_AGENT_RUNTIME_WORKFLOW_URL")
    return url


def workflow_contract() -> str:
    raw = (os.getenv("POLICE_AGENT_RUNTIME_WORKFLOW_CONTRACT") or "inputs").strip().lower()
    return raw if raw in CONTRACT_CHOICES else "inputs"


def _payload(contract: str, message: str, user: dict, case_id: str | None,
             event_id: str | None, session_id: str | None,
             extra_inputs: dict | None = None) -> dict:
    metadata = {
        "case_id": case_id,
        "event_id": event_id,
        "user": {"username": (user or {}).get("username"), "role": (user or {}).get("role")},
    }
    if contract == "messages":
        return {
            "messages": [{"role": "user", "content": message}],
            "stream": False,
            "session_id": session_id,
            "metadata": metadata,
        }
    if contract == "inputs":
        inputs = {"query": message}
        for key, value in (extra_inputs or {}).items():
            if key in WORKFLOW_INPUT_KEYS and value is not None:
                inputs[key] = value
        return {"inputs": inputs}
    if contract == "query":
        payload = {
            "query": message,
            "session_id": session_id,
            "stream": False,
            **{key: value for key, value in metadata.items() if value},
        }
        return payload
    if contract == "studio":
        return {"query": message, "files": []}
    raise RuntimeConfigError(f"未知 Runtime 契约：{contract}")


def _candidate_contracts() -> list[str]:
    explicit = runtime_contract()
    if explicit != CONTRACT_AUTO:
        return [explicit]
    if runtime_mode() == MODE_STUDIO:
        return ["studio"]
    cached = DISCOVERED_CONTRACTS.get(runtime_base_url())
    if cached:
        return [cached]
    return ["messages", "inputs", "query"]


# ---------------------------------------------------------------- 响应解析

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


def _first_text(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _tool_name(item: Any) -> str | None:
    if isinstance(item, str) and item.strip():
        return item.strip()
    if not isinstance(item, dict):
        return None
    for key in ("tool", "tool_name", "name", "operationId"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


_RECEIPT_META = {"tool", "tool_name", "name", "operationId", "ok", "error",
                 "args", "arguments", "content", "event", "type"}


def _receipt_data(source: dict) -> Any:
    for key in ("data", "output"):
        if isinstance(source.get(key), (dict, list)):
            return source[key]
    if isinstance(source.get("result"), (dict, list)):
        return source["result"]
    payload = {key: value for key, value in source.items() if key not in _RECEIPT_META}
    return payload or None


def _collect_tool(item: Any) -> dict | None:
    """归一化工具回执：工具名可从 content 或 content.result 两层取，
    缺省 ok 且无 error 视为成功，data/result/output 统一落到 data。"""
    if isinstance(item, str) and item.strip():
        return {"tool": item.strip()}
    if not isinstance(item, dict):
        return None
    content = item.get("content") if isinstance(item.get("content"), dict) else item
    result = content.get("result") if isinstance(content.get("result"), dict) else None
    name = _tool_name(result) or _tool_name(content) or _tool_name(item)
    if not name:
        return None
    error = ((result or {}).get("error") or content.get("error")
             or item.get("error") or None)
    ok_value = ((result or {}).get("ok") if "ok" in (result or {}) else
                content.get("ok") if "ok" in content else item.get("ok"))
    receipt: dict[str, Any] = {
        "tool": name,
        "ok": bool(ok_value) if isinstance(ok_value, bool) else not error,
    }
    args = ((result or {}).get("args") or (result or {}).get("arguments")
            or content.get("args") or content.get("arguments"))
    if isinstance(args, dict):
        receipt["args"] = args
    data = _receipt_data(result) if result else _receipt_data(content)
    if data is not None:
        receipt["data"] = data
    if error:
        receipt["error"] = error
    return receipt


# ---------------------------------------------------------------- 云端思考过程

_TOOL_STAGE = {
    "get_yantai_event": "scout",
    "list_yantai_events": "scout",
    "get_yantai_overview": "scout",
    "get_p07_assessment": "scout",
    "get_warning_event_timeline": "scout",
    "get_review_plan_context": "orchestrator",
    "get_layer_slot_status": "multisource",
    "get_active_release_diff": "multisource",
    "list_river_candidates": "multisource",
    "get_model_gate_status": "multisource",
    "classify_disturbance": "skeptic",
    "score_evidence_sufficiency": "skeptic",
    "search_negative_cases": "skeptic",
    "get_weather_window": "skeptic",
    "get_terrain_context": "skeptic",
    "retrieve_similar_feedback_cases": "skeptic",
    "search_legal": "jurist",
    "get_legal_checklist": "jurist",
    "match_management_zones": "jurist",
    "plan_arrival_circle": "inspector",
    "get_case": "inspector",
    "list_cases": "inspector",
    "get_evidence_chain": "inspector",
    "get_warning_event_case_status": "inspector",
    "get_review_feedback": "inspector",
    "get_platform_health": "orchestrator",
    "get_agent_run_trace": "orchestrator",
    "get_learning_metrics": "orchestrator",
    "list_material_revisions": "orchestrator",
    "get_revision_impact": "orchestrator",
}

_COT_TAG_RE = re.compile(r"<think[^>]*>(.*?)</think[^>]*>", re.IGNORECASE | re.DOTALL)
_REASONING_KEYS = ("reasoning_content", "reasoning", "thought", "thinking", "agent_thought")


def _reasoning_text(source: dict) -> str:
    for key in _REASONING_KEYS:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            inner = _first_text(value.get("content"), value.get("text"), value.get("summary"))
            if inner:
                return inner
    return ""


def _receipt_finding(receipt: dict) -> str:
    from app.agent_thinking import tool_label

    if not receipt.get("ok"):
        return f"{tool_label(receipt.get('tool'))}未成功返回"
    data = receipt.get("data")
    if isinstance(data, dict):
        items = data.get("items")
        if isinstance(items, list):
            return f"{tool_label(receipt.get('tool'))}返回 {len(items)} 条记录"
        if data.get("total") is not None:
            return f"{tool_label(receipt.get('tool'))}共 {data.get('total')} 条"
    if isinstance(data, list):
        return f"{tool_label(receipt.get('tool'))}返回 {len(data)} 条记录"
    return f"{tool_label(receipt.get('tool'))}已返回结果"


def _cloud_thinking(reasoning_parts: list[str], tool_trace: list[dict]) -> list[dict]:
    """把云端推理片段与插件节点归一化为 thinking_steps（source=cloud_reasoning）。"""
    from app.agent_thinking import STAGE_LABELS, tool_label

    steps: list[dict] = []
    reasoning = " ".join(part.strip() for part in reasoning_parts if part.strip())
    if reasoning:
        steps.append({
            "step_id": "cloud-thought-1",
            "stage": "intent",
            "stage_label": STAGE_LABELS["intent"],
            "status": "done",
            "title": "理解问题并拆解任务",
            "thought": reasoning[:800],
            "finding": "",
            "decision": "",
            "tools": [],
            "elapsed_ms": 0,
            "source": "cloud_reasoning",
        })
    for index, receipt in enumerate(tool_trace[:12], start=1):
        tool = str(receipt.get("tool") or "")
        stage = _TOOL_STAGE.get(tool, "critic")
        steps.append({
            "step_id": f"cloud-tool-{index}",
            "stage": stage,
            "stage_label": STAGE_LABELS.get(stage, stage),
            "status": "done" if receipt.get("ok") else "blocked",
            "title": f"调用{tool_label(tool)}",
            "thought": "",
            "finding": _receipt_finding(receipt),
            "decision": "",
            "tools": [tool_label(tool)],
            "elapsed_ms": receipt.get("elapsed_ms") or 0,
            "source": "cloud_reasoning",
        })
    return steps


class _SseAccumulator:
    """增量聚合 AgentArts/OpenAI SSE 行，可选实时回调云端思考与工具事件。"""

    def __init__(self, on_event=None):
        self.summary_parts: list[str] = []
        self.answer_parts: list[str] = []
        self.reasoning_parts: list[str] = []
        self.tool_trace: list[dict] = []
        self.session_id: str | None = None
        self.run_id: str | None = None
        self.trace_id: str | None = None
        self.task_id: str | None = None
        self.platform_latency: float | None = None
        self.errors: list[str] = []
        self.on_event = on_event
        self._intent_started = False
        self._intent_ended = False

    def _emit(self, kind: str, payload: dict) -> None:
        if not self.on_event:
            return
        try:
            self.on_event(kind, payload)
        except Exception:  # noqa: BLE001 - 流式回调异常不能中断解析
            pass

    def _ensure_intent_started(self, thought: str = "") -> None:
        if not self._intent_started:
            self._intent_started = True
            self._emit("cloud_intent_start", {"thought": thought[:300]})

    def _ensure_intent_ended(self) -> None:
        if self._intent_started and not self._intent_ended:
            self._intent_ended = True
            text = " ".join(part.strip() for part in self.reasoning_parts if part.strip())
            self._emit("cloud_intent_end", {"thought": text[:800]})

    def feed_line(self, raw_line: str) -> None:
        line = (raw_line or "").strip()
        if not line.startswith("data:"):
            return
        chunk = line[len("data:"):].strip()
        if not chunk or chunk == "[DONE]":
            return
        try:
            payload = json.loads(chunk)
        except ValueError:
            return
        self.feed_payload(payload)

    def feed_payload(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        event = str(payload.get("event") or payload.get("type") or data.get("event") or "").lower()
        for source in (payload, data):
            self.run_id = source.get("run_id") or self.run_id
            self.trace_id = source.get("trace_id") or self.trace_id
            self.task_id = source.get("task_id") or self.task_id
            self.session_id = (source.get("session_id") or source.get("conversation_id")
                               or self.session_id)
        reasoning = _reasoning_text(data) or _reasoning_text(payload)
        if reasoning:
            self.reasoning_parts.append(reasoning)
            self._ensure_intent_started(reasoning)
        if event == "error":
            err_obj = data.get("error")
            if isinstance(err_obj, dict):
                message = data.get("message") or err_obj.get("message") or err_obj.get("code")
            else:
                message = data.get("message") or payload.get("message") or err_obj
            self.errors.append(str(message or "SSE error"))
            return
        if event == "statistic_data":
            latency = data.get("latency") if isinstance(data.get("latency"), dict) else {}
            value = latency.get("overall") or latency.get("total") or data.get("latency")
            if isinstance(value, (int, float)):
                self.platform_latency = float(value)
            return
        if event in ("plugin_begin", "plugin_start"):
            self._ensure_intent_started()
            self._ensure_intent_ended()
            candidate = (data.get("content") if isinstance(data.get("content"), dict)
                         else payload.get("content") if isinstance(payload.get("content"), dict)
                         else data)
            tool = _tool_name(candidate) or _tool_name(data) or _tool_name(payload) or ""
            stage = _TOOL_STAGE.get(tool, "scout")
            self._emit("cloud_tool_start", {"stage": stage, "tool": tool})
            return
        if event == "plugin_end":
            self._ensure_intent_started()
            self._ensure_intent_ended()
            candidate = (data.get("content") if isinstance(data.get("content"), dict)
                         else payload.get("content") if isinstance(payload.get("content"), dict)
                         else data)
            collected = _collect_tool(candidate)
            if collected:
                self.tool_trace.append(collected)
                stage = _TOOL_STAGE.get(str(collected.get("tool") or ""), "scout")
                self._emit("cloud_tool_end", {"stage": stage, "receipt": collected})
            return
        if event in ("start", "ping", "heartbeat", "done", "function_call_end"):
            return
        if event in ("reasoning", "thinking", "thought", "agent_thought", "reasoning_content"):
            return
        if event == "summary_response" and isinstance(data.get("content"), str):
            self._ensure_intent_ended()
            text_chunk = data["content"].strip()
            if text_chunk:
                self.summary_parts.append(text_chunk)
            return
        answer = _first_text(data.get("answer"), data.get("output"),
                             data.get("result") if isinstance(data.get("result"), str) else None)
        if not answer and isinstance(data.get("content"), str):
            answer = data["content"]
        if answer:
            cot = _COT_TAG_RE.findall(answer)
            if cot:
                self.reasoning_parts.extend(part.strip() for part in cot if part.strip())
                answer = _COT_TAG_RE.sub("", answer).strip()
            if answer:
                self._ensure_intent_ended()
                self.answer_parts.append(answer)
            return
        choices = data.get("choices") or []
        if choices:
            choice = choices[0] or {}
            delta = (choice.get("delta") or {})
            message = (choice.get("message") or {})
            for field in _REASONING_KEYS:
                value = delta.get(field) or message.get(field)
                if isinstance(value, str) and value.strip():
                    self.reasoning_parts.append(value.strip())
                    self._ensure_intent_started(value.strip())
            piece = _first_text(delta.get("content"), message.get("content"))
            if piece:
                self._ensure_intent_ended()
                self.answer_parts.append(piece)
        calls = data.get("tool_trace") or data.get("tools")
        if isinstance(calls, list):
            for call in calls:
                collected = _collect_tool(call)
                if collected:
                    self.tool_trace.append(collected)
                    stage = _TOOL_STAGE.get(str(collected.get("tool") or ""), "scout")
                    self._emit("cloud_tool_end", {"stage": stage, "receipt": collected})

    def finalize(self) -> dict:
        self._ensure_intent_ended()
        final_answer = (
            "\n\n".join(self.summary_parts).strip()
            if self.summary_parts
            else "".join(self.answer_parts).strip()
        )
        if not final_answer:
            if self.errors:
                raise RuntimeProtocolError("SSE 返回错误：" + "；".join(self.errors[:3]))
            raise RuntimeProtocolError("SSE 响应缺少 answer 内容")
        deduped: list[dict] = []
        seen: set[str] = set()
        for item in self.tool_trace:
            key = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
            if key not in seen:
                seen.add(key)
                deduped.append(item)
        return {
            "answer": final_answer,
            "tool_trace": deduped,
            "thinking_steps": _cloud_thinking(self.reasoning_parts, deduped),
            "session_id": self.session_id,
            "run_id": self.run_id,
            "trace_id": self.trace_id,
            "task_id": self.task_id,
            "platform_latency_s": self.platform_latency,
        }


def parse_sse_response(text: str, on_event=None) -> dict:
    """聚合 AgentArts/OpenAI 两类 SSE：answer、tool_trace、run_id 与平台耗时。"""
    acc = _SseAccumulator(on_event=on_event)
    for raw_line in (text or "").splitlines():
        acc.feed_line(raw_line)
    return acc.finalize()


def parse_json_response(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise RuntimeProtocolError(f"云端响应不是合法 JSON：{exc}") from exc
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    if not isinstance(data, dict):
        raise RuntimeProtocolError("云端响应不是 JSON 对象")
    answer = _first_text(
        data.get("answer"),
        data.get("output") if isinstance(data.get("output"), str) else None,
        data.get("result") if isinstance(data.get("result"), str) else None,
        data.get("content") if isinstance(data.get("content"), str) else None,
    )
    if not answer:
        # 兼容 {"result": {"answer": ...}} / {"output": {"text": ...}} 这类包一层的结果。
        for key in ("result", "output", "data"):
            nested = data.get(key)
            if not isinstance(nested, dict):
                continue
            answer = _first_text(nested.get("answer"), nested.get("output"),
                                 nested.get("content"), nested.get("text"))
            if answer:
                break
    if not answer:
        choices = data.get("choices") or []
        if choices:
            message = (choices[0] or {}).get("message") or {}
            answer = _first_text(message.get("content"))
    if not answer:
        raise RuntimeProtocolError("云端响应缺少 answer 字段")
    calls = data.get("tool_trace") or data.get("tools") or []
    tool_trace = [item for item in (_collect_tool(call) for call in calls) if item] \
        if isinstance(calls, list) else []
    reasoning_parts: list[str] = []
    for source in (data, data.get("result") if isinstance(data.get("result"), dict) else {},
                   data.get("output") if isinstance(data.get("output"), dict) else {}):
        if not isinstance(source, dict):
            continue
        value = _reasoning_text(source)
        if value:
            reasoning_parts.append(value)
    latency = data.get("latency")
    if isinstance(data.get("latency"), dict):
        latency = data["latency"].get("overall") or data["latency"].get("total")
    extra_keys = ("citations", "uncertainty", "suggested_actions", "panel",
                  "decision_gate", "gate", "intent", "mode", "structured_report",
                  "blackboard", "uncertainty_notes", "entities",
                  "change_ref", "request_ref", "items", "missing", "review")
    extra = {key: data[key] for key in extra_keys if key in data}
    return {
        "answer": answer,
        "tool_trace": tool_trace,
        "thinking_steps": _cloud_thinking(reasoning_parts, tool_trace),
        "session_id": data.get("session_id") or data.get("conversation_id"),
        "run_id": data.get("run_id"),
        "trace_id": data.get("trace_id"),
        "task_id": data.get("task_id"),
        "platform_latency_s": float(latency) if isinstance(latency, (int, float)) else None,
        "extra": extra,
    }


def _http_error(exc: urllib.error.HTTPError) -> RuntimeCallError:
    try:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
    except Exception:  # noqa: BLE001 - 错误体只是辅助信息
        detail = ""
    message = f"HTTP {exc.code}" + (f"：{detail}" if detail else "")
    if exc.code in (401, 403):
        return RuntimeAuthError(message, status_code=exc.code,
                                reason_code=f"auth_{exc.code}")
    if exc.code == 429:
        return RuntimeCallError(message, status_code=exc.code, reason_code="rate_limited")
    if exc.code >= 500:
        return RuntimeCallError(message, status_code=exc.code, reason_code=f"http_{exc.code}")
    return RuntimeProtocolError(message, status_code=exc.code,
                                reason_code=f"http_{exc.code}")


def _hw_session_id(session_id: str | None) -> str:
    """AgentArts 要求 x-hw-agentarts-session-id 为 1–32 位小写字母/数字/连字符。"""
    import re

    cleaned = re.sub(r"[^a-z0-9-]", "", str(session_id or "").lower())[:32]
    return cleaned or uuid.uuid4().hex


def _call_once(url: str, contract: str, message: str, user: dict, case_id: str | None,
               event_id: str | None, session_id: str | None, timeout: float,
               on_event=None, extra_inputs: dict | None = None) -> RemoteResult:
    started = time.monotonic()
    payload = _payload(contract, message, user, case_id, event_id, session_id,
                       extra_inputs=extra_inputs)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "x-hw-agentarts-session-id": _hw_session_id(session_id),
    }
    if runtime_auth_type() in ("aksk", "v11"):
        parts = urllib.parse.urlsplit(url)
        headers["Host"] = parts.netloc
        headers["X-Sdk-Date"] = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    headers = _apply_auth(headers, body, url)
    headers.setdefault("X-Request-Id", uuid.uuid4().hex)
    request_id = headers["X-Request-Id"]
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    sse = False
    parsed: dict | None = None
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status is None:
                getcode = getattr(response, "getcode", None)
                status = getcode() if callable(getcode) else 200
            status = int(status or 200)
            content_type = str(response.headers.get("Content-Type") or "").lower()
            if on_event is not None and "text/event-stream" in content_type and hasattr(response, "readline"):
                sse = True
                acc = _SseAccumulator(on_event=on_event)
                while True:
                    chunk = response.readline()
                    if not chunk:
                        break
                    acc.feed_line(chunk.decode("utf-8", errors="replace"))
                parsed = acc.finalize()
            else:
                raw = response.read()
    except urllib.error.HTTPError as exc:
        raise _http_error(exc) from exc
    except (socket.timeout, TimeoutError) as exc:
        raise RuntimeTimeoutError(f"云端 Runtime 超过 {timeout:.0f}s 未返回",
                                  reason_code="timeout") from exc
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise RuntimeTimeoutError(f"云端 Runtime 超过 {timeout:.0f}s 未返回",
                                      reason_code="timeout") from exc
        raise RuntimeConnectionError(f"云端 Runtime 连接失败：{reason}",
                                     reason_code="connect_error") from exc
    except OSError as exc:
        raise RuntimeConnectionError(f"云端 Runtime 连接失败：{exc}",
                                     reason_code="connect_error") from exc
    if parsed is None:
        text = raw.decode("utf-8", errors="replace")
        sse = "text/event-stream" in content_type or text.lstrip().startswith("data:")
        parsed = parse_sse_response(text, on_event=on_event) if sse else parse_json_response(text)
    return RemoteResult(
        answer=parsed["answer"],
        tool_trace=parsed.get("tool_trace") or [],
        session_id=parsed.get("session_id") or session_id,
        run_id=parsed.get("run_id"),
        trace_id=parsed.get("trace_id"),
        task_id=parsed.get("task_id"),
        status_code=status,
        contract=contract,
        latency_ms=int((time.monotonic() - started) * 1000),
        platform_latency_s=parsed.get("platform_latency_s"),
        sse=sse,
        thinking_steps=parsed.get("thinking_steps") or [],
        extra=parsed.get("extra") or {},
        request_id=request_id,
    )


def call_runtime(message: str, user: dict, case_id: str | None = None,
                 event_id: str | None = None, session_id: str | None = None,
                 on_event=None, extra_inputs: dict | None = None) -> RemoteResult:
    """按候选契约调用远端；仅参数契约错误时切换，鉴权/超时不重试。"""
    url = runtime_base_url()
    timeout = runtime_timeout_s()
    contracts = _candidate_contracts()
    last_error: RuntimeCallError | None = None
    for contract in contracts:
        try:
            result = _call_once(url, contract, message, user, case_id, event_id,
                                session_id, timeout, on_event=on_event,
                                extra_inputs=extra_inputs)
            if runtime_contract() == CONTRACT_AUTO:
                DISCOVERED_CONTRACTS[url] = contract
            return result
        except RuntimeProtocolError as exc:
            if len(contracts) > 1 and exc.status_code in (400, 415, 422):
                last_error = exc
                continue
            raise
    raise last_error or RuntimeProtocolError("没有可用的 Runtime 契约")


def call_workflow(message: str, user: dict, *, inputs: dict | None = None,
                  session_id: str | None = None, on_event=None) -> RemoteResult:
    """调用独立的对话型工作流端点；只接受白名单 inputs，不影响主应用契约。"""
    return _call_once(
        workflow_url(), workflow_contract(), message, user, None, None,
        session_id, runtime_timeout_s(), on_event=on_event,
        extra_inputs=dict(inputs or {}, query=message),
    )
