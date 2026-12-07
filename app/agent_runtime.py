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
    status_code: int = 200
    contract: str = ""
    latency_ms: int = 0
    platform_latency_s: float | None = None
    sse: bool = False
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        data = dict(self.extra)
        data.update({
            "answer": self.answer,
            "tool_trace": self.tool_trace,
            "session_id": self.session_id,
            "run_id": self.run_id,
            "status_code": self.status_code,
            "contract": self.contract,
            "latency_ms": self.latency_ms,
            "platform_latency_s": self.platform_latency_s,
            "sse": self.sse,
        })
        return data


# ---------------------------------------------------------------- 配置解析

def runtime_mode() -> str:
    raw = (os.getenv("POLICE_AGENT_RUNTIME_MODE") or MODE_LOCAL).strip().lower()
    return _MODE_ALIASES.get(raw, MODE_LOCAL)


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

def _payload(contract: str, message: str, user: dict, case_id: str | None,
             event_id: str | None, session_id: str | None) -> dict:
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
        return {"inputs": {"query": message}}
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


def _collect_tool(item: Any) -> dict | None:
    name = _tool_name(item)
    if not name:
        return None
    if isinstance(item, dict):
        return {"tool": name, **{k: v for k, v in item.items() if k not in ("tool", "tool_name", "name")}}
    return {"tool": name}


def parse_sse_response(text: str) -> dict:
    """聚合 AgentArts/OpenAI 两类 SSE：answer、tool_trace、run_id 与平台耗时。"""
    summary_parts: list[str] = []
    answer_parts: list[str] = []
    tool_trace: list[dict] = []
    session_id = None
    run_id = None
    platform_latency: float | None = None
    errors: list[str] = []
    for payload in _iter_sse_payloads(text):
        if not isinstance(payload, dict):
            continue
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        event = str(payload.get("event") or payload.get("type") or data.get("event") or "").lower()
        for source in (payload, data):
            run_id = source.get("run_id") or source.get("trace_id") or source.get("task_id") or run_id
            session_id = (source.get("session_id") or source.get("conversation_id")
                          or session_id)
        if event == "error":
            err_obj = data.get("error")
            if isinstance(err_obj, dict):
                message = data.get("message") or err_obj.get("message") or err_obj.get("code")
            else:
                message = data.get("message") or payload.get("message") or err_obj
            errors.append(str(message or "SSE error"))
            continue
        if event == "statistic_data":
            latency = data.get("latency") if isinstance(data.get("latency"), dict) else {}
            value = latency.get("overall") or latency.get("total") or data.get("latency")
            if isinstance(value, (int, float)):
                platform_latency = float(value)
            continue
        if event == "plugin_end":
            content = (data.get("content") if isinstance(data.get("content"), dict)
                       else payload.get("content") if isinstance(payload.get("content"), dict)
                       else {})
            result = (content.get("result") if isinstance(content.get("result"), dict)
                      else data.get("result") if isinstance(data.get("result"), dict)
                      else content or data)
            collected = _collect_tool(result)
            if collected:
                tool_trace.append(collected)
            continue
        if event in ("plugin_begin", "plugin_start", "start", "ping", "heartbeat", "done", "function_call_end"):
            continue
        if event == "summary_response" and isinstance(data.get("content"), str):
            text_chunk = data["content"].strip()
            if text_chunk:
                summary_parts.append(text_chunk)
            continue
        answer = _first_text(data.get("answer"), data.get("output"),
                             data.get("result") if isinstance(data.get("result"), str) else None)
        if not answer and isinstance(data.get("content"), str):
            answer = data["content"]
        if answer:
            answer_parts.append(answer)
            continue
        choices = data.get("choices") or []
        if choices:
            choice = choices[0] or {}
            delta = (choice.get("delta") or {}).get("content")
            message = (choice.get("message") or {}).get("content")
            piece = _first_text(delta, message)
            if piece:
                answer_parts.append(piece)
        calls = data.get("tool_trace") or data.get("tools")
        if isinstance(calls, list):
            tool_trace.extend(item for item in (_collect_tool(call) for call in calls) if item)
    final_answer = "\n\n".join(summary_parts).strip() if summary_parts else "".join(answer_parts).strip()
    if not final_answer:
        if errors:
            raise RuntimeProtocolError("SSE 返回错误：" + "；".join(errors[:3]))
        raise RuntimeProtocolError("SSE 响应缺少 answer 内容")
    deduped: list[dict] = []
    seen: set[str] = set()
    for item in tool_trace:
        key = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    return {
        "answer": final_answer,
        "tool_trace": deduped,
        "session_id": session_id,
        "run_id": run_id,
        "platform_latency_s": platform_latency,
    }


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
    latency = data.get("latency")
    if isinstance(data.get("latency"), dict):
        latency = data["latency"].get("overall") or data["latency"].get("total")
    extra_keys = ("citations", "uncertainty", "suggested_actions", "panel",
                  "decision_gate", "gate", "intent", "mode", "structured_report",
                  "blackboard", "uncertainty_notes")
    extra = {key: data[key] for key in extra_keys if key in data}
    return {
        "answer": answer,
        "tool_trace": tool_trace,
        "session_id": data.get("session_id") or data.get("conversation_id"),
        "run_id": data.get("run_id") or data.get("trace_id") or data.get("task_id"),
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
               event_id: str | None, session_id: str | None, timeout: float) -> RemoteResult:
    started = time.monotonic()
    payload = _payload(contract, message, user, case_id, event_id, session_id)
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
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status is None:
                getcode = getattr(response, "getcode", None)
                status = getcode() if callable(getcode) else 200
            status = int(status or 200)
            content_type = str(response.headers.get("Content-Type") or "").lower()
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
    text = raw.decode("utf-8", errors="replace")
    sse = "text/event-stream" in content_type or text.lstrip().startswith("data:")
    parsed = parse_sse_response(text) if sse else parse_json_response(text)
    return RemoteResult(
        answer=parsed["answer"],
        tool_trace=parsed.get("tool_trace") or [],
        session_id=parsed.get("session_id") or session_id,
        run_id=parsed.get("run_id"),
        status_code=status,
        contract=contract,
        latency_ms=int((time.monotonic() - started) * 1000),
        platform_latency_s=parsed.get("platform_latency_s"),
        sse=sse,
        extra=parsed.get("extra") or {},
    )


def call_runtime(message: str, user: dict, case_id: str | None = None,
                 event_id: str | None = None, session_id: str | None = None) -> RemoteResult:
    """按候选契约调用远端；仅参数契约错误时切换，鉴权/超时不重试。"""
    url = runtime_base_url()
    timeout = runtime_timeout_s()
    contracts = _candidate_contracts()
    last_error: RuntimeCallError | None = None
    for contract in contracts:
        try:
            result = _call_once(url, contract, message, user, case_id, event_id,
                                session_id, timeout)
            if runtime_contract() == CONTRACT_AUTO:
                DISCOVERED_CONTRACTS[url] = contract
            return result
        except RuntimeProtocolError as exc:
            if len(contracts) > 1 and exc.status_code in (400, 415, 422):
                last_error = exc
                continue
            raise
    raise last_error or RuntimeProtocolError("没有可用的 Runtime 契约")
