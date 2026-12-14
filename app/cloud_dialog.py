"""C04 对话型复核助手的业务端参考实现（澄清、范围选择、工具调用与拒答）。

定位：
- 这是“业务端承接补问”的参考引擎，也是 AgentArts 对话工作流的对照基准；
- 输出结构化结果 + 少量模板文案，不调用大模型、不生成费用或处置动作；
- 澄清草稿由业务端保存（clarify_owner=application），不宣称平台原生多轮已验；
- 工具参数只能来自已核验范围或上游回执，回复文本不签发范围。
"""
from __future__ import annotations

import os
import re
import secrets
import time
from typing import Mapping

from app import agent_tools, config, knowledge_index, review_scope

CLARIFY_OWNER = "application"
DRAFT_TTL_S = 600
MAX_DRAFTS = 200

INTENT_COUNT = "count"
INTENT_SINGLE = "single"
INTENT_IMPACT = "impact"
INTENT_EXPLAIN = "explain"
INTENT_OTHER = "other"

_EVENT_RE = re.compile(r"(?:YT|HZ|NRT|GEE|RIV)-[A-Za-z0-9-]{4,40}")
_WRITE_RE = re.compile(r"关闭|归档|立案|处置|签收|删除|作废|撤销案件|结案")
_CANCEL_RE = re.compile(r"算了|先不查|取消|不查了|先别")
_COUNT_RE = re.compile(r"多少|几条|数量|统计|合计")
_IMPACT_RE = re.compile(r"重审|重看|复核|更正|改过|修订|撤回|有效区")
_EXPLAIN_RE = re.compile(r"为什么|为何|解释|依据|原因|怎么理解")

_DRAFTS: dict[str, dict] = {}
_KNOWLEDGE_CACHE: dict = {"key": None, "chunks": []}


def knowledge_paths() -> list[str]:
    raw = (os.getenv("POLICE_KNOWLEDGE_INDEX") or "").strip()
    if raw:
        return [item for item in raw.split(os.pathsep) if item.strip()]
    base = config.ROOT / "data" / "knowledge_index"
    paths = []
    for name in ("docs.jsonl", "review_rules.jsonl"):
        candidate = base / name
        if candidate.exists():
            paths.append(str(candidate))
    return paths


def _knowledge_chunks() -> list[dict]:
    paths = knowledge_paths()
    key = tuple((path, os.path.getmtime(path) if os.path.exists(path) else 0)
                for path in paths)
    if _KNOWLEDGE_CACHE.get("key") != key:
        _KNOWLEDGE_CACHE.update({"key": key, "chunks": knowledge_index.load_chunks(paths)})
    return _KNOWLEDGE_CACHE["chunks"]


class DialogError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def classify(query: str) -> str:
    text = query or ""
    # “为什么/依据”优先问解释；仅当没有解释意图时才归为更正影响。
    if _EXPLAIN_RE.search(text):
        return INTENT_EXPLAIN
    if _IMPACT_RE.search(text):
        return INTENT_IMPACT
    if _COUNT_RE.search(text):
        return INTENT_COUNT
    if _EVENT_RE.search(text):
        return INTENT_SINGLE
    return INTENT_OTHER


def _summary(scope: Mapping | None) -> dict | None:
    if not scope:
        return None
    return review_scope.scope_summary(scope)


def _verify(scope_ref: str | None, user: Mapping | None) -> dict | None:
    if not scope_ref:
        return None
    try:
        return review_scope.verify_scope_ref(scope_ref, user)
    except review_scope.ScopeError as exc:
        raise DialogError(exc.code, exc.message) from exc


def _result(action: str, *, answer: str, scope: Mapping | None = None,
            clarify: dict | None = None, facts: list | None = None,
            citations: list | None = None, tools: list | None = None,
            request_ref: str | None = None, pending: dict | None = None,
            decisions: list | None = None, coverage: dict | None = None) -> dict:
    return {
        "action": action,
        "engine": "local_reference",
        "clarify_owner": CLARIFY_OWNER,
        "answer": answer,
        "facts": facts or [],
        "citations": citations or [],
        "tool_calls": tools or [],
        "scope": _summary(scope),
        "clarify": clarify,
        "request_ref": request_ref,
        "pending": pending,
        "decisions": decisions or [],
        "coverage": coverage,
    }


def _clarify(action: str, question: str, options: list, missing: str,
             scope: Mapping | None, request_ref: str | None,
             pending: dict | None = None) -> dict:
    return _result(action, answer=question, scope=scope,
                   clarify={"question": question, "options": options,
                            "missing": missing},
                   request_ref=request_ref, pending=pending)


def save_draft(user: Mapping, payload: dict) -> str:
    now = time.time()
    for key, draft in list(_DRAFTS.items()):
        if draft["expires_at"] <= now:
            _DRAFTS.pop(key, None)
    if len(_DRAFTS) >= MAX_DRAFTS:
        oldest = sorted(_DRAFTS, key=lambda key: _DRAFTS[key]["created_at"])[:10]
        for key in oldest:
            _DRAFTS.pop(key, None)
    draft_id = secrets.token_hex(8)
    _DRAFTS[draft_id] = {
        **payload,
        "principal": review_scope.principal(user),
        "created_at": now,
        "expires_at": now + DRAFT_TTL_S,
        "turn": 1,
    }
    return draft_id


def consume_draft(draft_id: str | None, user: Mapping,
                  session_id: str | None = None) -> dict | None:
    if not draft_id:
        return None
    draft = _DRAFTS.get(str(draft_id))
    if not draft:
        raise DialogError("draft_not_found", "澄清草稿不存在或已过期，请重新开始。")
    if draft["expires_at"] <= time.time():
        _DRAFTS.pop(str(draft_id), None)
        raise DialogError("draft_expired", "澄清草稿已过期，请重新开始。")
    if draft["principal"] != review_scope.principal(user):
        raise DialogError("draft_identity", "草稿属于其他操作人，拒绝使用。")
    bound = str(draft.get("session_id") or "")
    if bound and str(session_id or "") != bound:
        # 会话切换后不得复用上一轮澄清回执，必须重新发起。
        raise DialogError("draft_session", "澄清草稿属于其他会话，请重新发起。")
    if not bound and session_id:
        draft["session_id"] = str(session_id)
    return draft


def _mark(trace: list | None, stage: str, **payload) -> None:
    if trace is None:
        return
    trace.append({"stage": stage, "mono": time.monotonic(), **payload})


def _timeline(trace: list, started: float, result: dict,
              *, remote: str = "not_attempted") -> list[dict]:
    """脱敏时间线：范围校验、远端状态、工具起止、首条事实与结束。"""
    items = []
    for entry in trace:
        item = {key: value for key, value in entry.items() if key != "mono"}
        item["at_ms"] = int((entry.get("mono", started) - started) * 1000)
        items.append(item)
    now_ms = int((time.monotonic() - started) * 1000)
    items.append({"stage": "remote", "status": remote,
                  "reason": "local_reference", "at_ms": now_ms})
    facts = result.get("facts") or []
    items.append({"stage": "first_fact", "count": len(facts),
                  "event_ids": [str(item.get("event_id")) for item in facts[:3]
                                if item.get("event_id")],
                  "at_ms": int((time.monotonic() - started) * 1000)})
    items.append({"stage": "finish", "action": result.get("action"),
                  "at_ms": int((time.monotonic() - started) * 1000)})
    return items


def start_turn(query: str, *, user: Mapping, scope_ref: str | None = None,
               context: str | None = None, corrections: list | None = None,
               candidates: list | None = None, request_ref: str | None = None,
               business_time: str | None = None, as_of: str | None = None,
               trace: list | None = None, prepare_only: bool = False) -> dict:
    """首轮入口：记录脱敏时间线后转内部实现。"""
    trace = trace if trace is not None else []
    started = time.monotonic()
    _mark(trace, "request_start")
    result = _start_turn(
        query, user=user, scope_ref=scope_ref, context=context,
        corrections=corrections, candidates=candidates,
        request_ref=request_ref, business_time=business_time, as_of=as_of,
        trace=trace, prepare_only=prepare_only)
    result["timeline"] = _timeline(trace, started, result)
    return result


def _start_turn(query: str, *, user: Mapping, scope_ref: str | None = None,
                context: str | None = None, corrections: list | None = None,
                candidates: list | None = None, request_ref: str | None = None,
                business_time: str | None = None, as_of: str | None = None,
                trace: list, prepare_only: bool = False) -> dict:
    """首轮：先判断能否直接回答，缺范围就问一个具体问题。"""
    text = (query or "").strip()
    if not text:
        raise DialogError("bad_request", "消息不能为空")
    if _CANCEL_RE.search(text):
        return _result("cancel", answer="已取消，没有发起查询。",
                       request_ref=request_ref)
    if _WRITE_RE.search(text):
        return _result("no_write",
                       answer="我不会执行关闭、归档或处置；这类动作必须在业务系统中由有权限的人确认。",
                       request_ref=request_ref)

    scope = _verify(scope_ref, user)
    _mark(trace, "scope_check", ok=scope is not None,
          scope_state="confirmed" if scope is not None else "missing")
    intent = classify(text)

    if context == "scope_changed_to_full" and scope is None:
        return _clarify("reconfirm_scope",
                        "上一条的范围已失效。这次要查全域还是某个专项批次？",
                        list(candidates or ["全域", "矿带专项"]), "scope",
                        None, request_ref,
                        pending={"intent": intent})

    if context == "two_batches_same_id" and scope is None:
        return _clarify("clarify_batch",
                        "有两批记录用了同一个短号，你要查更早那批还是更新那批？",
                        list(candidates or ["更早的一批", "更新的一批"]), "batch",
                        None, request_ref,
                        pending={"intent": intent})

    if intent == INTENT_IMPACT:
        if corrections and len(corrections) > 1:
            return _clarify("clarify_change",
                            "当前有两个可选更正，先查哪一个？",
                            list(corrections), "change", None, request_ref,
                            pending={"intent": intent, "corrections": corrections})
        if scope is None:
            # 只问范围这一个缺项；更正版本等范围确认后再单独追问。
            return _clarify("clarify_scope",
                            "这次要查哪个范围？全域、矿带专项，还是指定批次？",
                            list(candidates or ["全域", "矿带专项", "指定批次"]), "scope",
                            None, request_ref,
                            pending={"intent": intent, "corrections": corrections or []})
        return _run_impact(scope, scope_ref, corrections, user, request_ref,
                           trace=trace, prepare_only=prepare_only)

    if scope is None:
        batch_first = context in ("two_batches_same_id",)
        action = "clarify_batch" if batch_first else "clarify_scope"
        question = ("有两批记录用了同一个短号，你要查更早那批还是更新那批？"
                    if batch_first else
                    "这次要查哪个范围？全域、矿带专项，还是指定批次？")
        options = (list(candidates or ["更早的一批", "更新的一批"]) if batch_first
                   else list(candidates or ["全域", "矿带专项", "指定批次"]))
        return _clarify(action, question, options,
                        "batch" if batch_first else "scope",
                        None, request_ref, pending={"intent": intent})

    return _run_query(text, intent, scope, scope_ref, user, request_ref,
                      business_time=business_time, as_of=as_of, trace=trace)


def continue_turn(draft_id: str, reply: str, *, user: Mapping,
                  scope_ref: str | None = None,
                  corrections: list | None = None,
                  change_ref: str | None = None,
                  request_ref: str | None = None,
                  session_id: str | None = None,
                  trace: list | None = None,
                  prepare_only: bool = False) -> dict:
    """续轮入口：草稿一次有效，续轮重新签发；时间线随结果返回。"""
    trace = trace if trace is not None else []
    started = time.monotonic()
    _mark(trace, "request_start")
    result = _continue_turn(
        draft_id, reply, user=user, scope_ref=scope_ref,
        corrections=corrections, change_ref=change_ref,
        request_ref=request_ref, session_id=session_id, trace=trace,
        prepare_only=prepare_only)
    result["timeline"] = _timeline(trace, started, result)
    return result


def _continue_turn(draft_id: str, reply: str, *, user: Mapping,
                   scope_ref: str | None = None,
                   corrections: list | None = None,
                   change_ref: str | None = None,
                   request_ref: str | None = None,
                   session_id: str | None = None,
                   trace: list, prepare_only: bool = False) -> dict:
    """续轮：回复只用于理解意图；范围必须由新签发的 scope_ref 提供。"""
    draft = consume_draft(draft_id, user, session_id=session_id)
    pending = draft.get("pending") or {}
    text = (reply or "").strip()
    if _CANCEL_RE.search(text):
        _DRAFTS.pop(draft_id, None)
        return _result("cancel", answer="已取消，没有发起查询。",
                       request_ref=request_ref or draft.get("request_ref"))
    scope = _verify(scope_ref, user)
    _mark(trace, "scope_check", ok=scope is not None,
          scope_state="confirmed" if scope is not None else "missing")
    intent = pending.get("intent") or classify(text)
    choices = dict(pending)
    if corrections is None:
        corrections = choices.get("corrections") or []
    if change_ref:
        corrections = [str(change_ref)]

    if scope is None:
        # 没有新签发范围就继续澄清，不把回复文字当授权；旧草稿立即失效。
        _DRAFTS.pop(draft_id, None)
        action = "clarify_batch" if pending.get("missing") == "batch" else "clarify_scope"
        question = ("范围还没确定。请先在界面上选定批次，我再继续。"
                    if action == "clarify_batch" else
                    "范围还没确定。请先选定全域、专项或具体批次，我再继续。")
        new_id = save_draft(user, {**draft, "turn": draft["turn"] + 1,
                                    "pending": {**pending, "intent": intent}})
        return _clarify(action, question,
                        ["全域", "矿带专项", "指定批次"], "scope", None,
                        request_ref or draft.get("request_ref"),
                        pending={**pending, "intent": intent}) | {"draft_id": new_id}

    _DRAFTS.pop(draft_id, None)
    if intent == INTENT_IMPACT:
        if corrections and len(corrections) > 1 and not draft.get("change_ref"):
            new_id = save_draft(user, {**draft, "turn": draft["turn"] + 1,
                                        "pending": {**pending, "corrections": corrections}})
            return _clarify("clarify_change", "当前有两个可选更正，先查哪一个？",
                            list(corrections), "change", scope,
                            request_ref or draft.get("request_ref"),
                            pending={**pending, "intent": intent}) | {"draft_id": new_id}
        return _run_impact(scope, scope_ref, corrections, user,
                           request_ref or draft.get("request_ref"), trace=trace,
                           prepare_only=prepare_only)
    return _run_query(text, intent, scope, scope_ref, user,
                      request_ref or draft.get("request_ref"), trace=trace)


def _tool(name: str, args: dict, user: Mapping,
          trace: list | None = None) -> tuple[dict | None, dict]:
    _mark(trace, "tool_start", tool=name)
    started = time.monotonic()
    result = agent_tools.call_tool(name, args, dict(user))
    elapsed = int((time.monotonic() - started) * 1000)
    record = {"tool": name, "ok": bool(result.get("ok")),
              "args": {key: ("<ref>" if key == "scope_ref" else value)
                       for key, value in args.items()},
              "error": (result.get("error") or {}).get("code"),
              "elapsed_ms": elapsed}
    _mark(trace, "tool_end", tool=name, ok=record["ok"], elapsed_ms=elapsed)
    return (result.get("data") if result.get("ok") else None), record


def _run_impact(scope: Mapping, scope_ref: str | None, corrections: list | None,
                user: Mapping, request_ref: str | None,
                trace: list | None = None, prepare_only: bool = False) -> dict:
    change_id = None
    for item in corrections or []:
        if isinstance(item, str):
            change_id = item
            break
        if isinstance(item, Mapping) and item.get("change_id"):
            change_id = str(item["change_id"])
            break
    if not change_id:
        return _clarify("clarify_change", "要查哪次更正？请选一个更正编号。",
                        [str(item) if isinstance(item, str) else str(item.get("change_id"))
                         for item in (corrections or [])], "change",
                        scope, request_ref)
    if prepare_only:
        # 新路径：只核对范围与更正版本，不在业务端提前跑影响计算。
        return _result("ready_to_run",
                       answer="已核对所选范围与更正版本，准备提交复核执行。",
                       scope=scope, request_ref=request_ref,
                       pending={"change_id": change_id})
    data, call = _tool("get_revision_impact",
                       {"scope_ref": scope_ref, "change_id": change_id}, user,
                       trace=trace)
    if data is None:
        return _result("query_selected_only",
                       answer="这次更正影响查询失败，暂时不能给出受影响建议。",
                       scope=scope, tools=[call], request_ref=request_ref,
                       clarify={"question": "要重试还是先看资料记录？",
                                "options": ["重试", "查看更正记录"], "missing": None})
    items = data.get("items") or []
    decisions = data.get("decisions") or []
    coverage = data.get("coverage") or {}
    if not coverage.get("coverage_complete"):
        # 缺映射、掩膜未知或索引缺失时，禁止把空清单写成“无须重审”。
        answer = ("本次更正影响的引用索引不完整，暂不能说明其余建议可沿用；"
                  "请补齐缺失映射或掩膜后重查。")
        return _result("query_selected_only", answer=answer, scope=scope,
                       facts=items, decisions=decisions, coverage=coverage,
                       citations=[], tools=[call], request_ref=request_ref,
                       clarify={"question": "要补齐资料还是先看已有依据？",
                                "options": ["补齐资料", "查看已有依据"], "missing": None})
    groups: dict[str, list[str]] = {}
    for item in decisions:
        if item.get("assessment") == "unrelated":
            continue
        groups.setdefault(item["assessment"], []).append(str(item.get("event_id")))
    labels = {"support_lost": "依据失效需重看", "support_changed": "部分依据失效需复核",
              "recompute_candidate": "仅重算候选", "reusable": "本次可沿用",
              "undetermined": "资料不足待补"}
    if not groups:
        answer = "所选对象均未引用该影像，本次更正没有改变任何原建议的依据。"
    else:
        parts = []
        for status, label in labels.items():
            if groups.get(status):
                parts.append(f"{label}：" + "、".join(groups[status]) + "。")
        answer = "；".join(parts)
    citations = [{"event_id": item.get("event_id"),
                  "fact_ids": item.get("fact_ids") or [],
                  "source": "get_revision_impact"}
                 for item in items]
    return _result("query_selected_only", answer=answer, scope=scope,
                   facts=items, decisions=decisions, coverage=coverage,
                   citations=citations, tools=[call], request_ref=request_ref)


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _run_query(text: str, intent: str, scope: Mapping, scope_ref: str | None,
               user: Mapping, request_ref: str | None,
               business_time: str | None = None, as_of: str | None = None,
               trace: list | None = None) -> dict:
    events = review_scope._load_events(scope.get("region"), scope.get("run_id"))
    allowed = set(scope.get("event_ids") or [])
    visible = [event for event in events if str(event.get("id")) in allowed]
    if intent == INTENT_SINGLE:
        wanted = [item for item in _EVENT_RE.findall(text)]
        hit = next((event for event in visible
                    if str(event.get("id")) in wanted), None)
        if hit is None:
            return _result("query_selected_only",
                           answer="该事件不在当前范围内，未查询到可引用的记录。",
                           scope=scope, request_ref=request_ref)
        facts = [{
            "event_id": hit.get("id"),
            "observation_status": hit.get("observation_status"),
            "activity_status": hit.get("activity_status"),
            "compliance_status": hit.get("compliance_status"),
            "change_state": hit.get("change_state"),
        }]
        answer = (f"{hit.get('id')}：观测 {hit.get('observation_status')}，"
                  f"活动 {hit.get('activity_status')}，"
                  f"合规 {hit.get('compliance_status')}，变化状态 {hit.get('change_state')}。")
        return _result("query_selected_only", answer=answer, scope=scope,
                       facts=facts,
                       citations=[{"event_id": hit.get("id"), "fact_ids": [],
                                   "source": "scope_events"}],
                       request_ref=request_ref)
    if intent == INTENT_COUNT:
        answer = f"当前范围内共 {len(visible)} 条：" + "、".join(
            str(event.get("id")) for event in visible) + "。"
        return _result("query_selected_only", answer=answer, scope=scope,
                       facts=[{"event_count": len(visible)}],
                       citations=[{"event_id": str(event.get("id")),
                                   "fact_ids": [], "source": "scope_events"}
                                  for event in visible],
                       request_ref=request_ref)
    if intent == INTENT_EXPLAIN:
        chunks = _knowledge_chunks()
        if not chunks:
            return _result("query_selected_only",
                           answer="没有可核验的适用规则；保留观测事实与待核项，不编造复核办法。",
                           scope=scope,
                           facts=[{"event_count": len(visible)}],
                           request_ref=request_ref)
        _mark(trace, "tool_start", tool="knowledge_index.search")
        # 先按所选地区检索；合成演练没有本区规则时，再退到烟台的适用规则。
        result = knowledge_index.search(
            chunks, text, region=str(scope.get("region") or "yantai"),
            business_time=business_time or _now_iso(),
            as_of=as_of or _now_iso(), top_k=3)
        if not result["hits"] and str(scope.get("region")) == "demo":
            result = knowledge_index.search(
                chunks, text, region="yantai",
                business_time=business_time or _now_iso(),
                as_of=as_of or _now_iso(), top_k=3)
            if result["hits"]:
                result["fallback_region"] = "yantai"
        _mark(trace, "tool_end", tool="knowledge_index.search",
              ok=bool(result["hits"]), elapsed_ms=0)
        if not result["hits"]:
            return _result("query_selected_only",
                           answer="没有适用版本的复核办法（可能已过期、未生效或不在本区），"
                                  "保留观测事实与待核项。",
                           scope=scope, facts=[{"event_count": len(visible)}],
                           request_ref=request_ref)
        lines = [f"{hit['doc_id']}@{hit['revision']}：{hit['text']}"
                 for hit in result["hits"]]
        answer = "；".join(lines) + "。（知识只解释复核办法，不替代影像事实）"
        return _result("query_selected_only", answer=answer, scope=scope,
                       facts=[{"event_count": len(visible)}],
                       citations=[{"doc_id": hit["doc_id"], "revision": hit["revision"],
                                   "source": "knowledge", "valid_from": hit["valid_from"],
                                   "valid_to": hit["valid_to"]}
                                  for hit in result["hits"]],
                       tools=[{"tool": "knowledge_index.search", "ok": True,
                               "args": {"region": scope.get("region"), "top_k": 3},
                               "error": None, "elapsed_ms": 0}],
                       request_ref=request_ref)
    return _result("query_selected_only",
                   answer=f"当前范围内可读 {len(visible)} 条记录；请说明要查数量、单条变化还是更正影响。",
                   scope=scope, request_ref=request_ref)


def drafts_snapshot() -> dict:
    now = time.time()
    return {key: {"turn": value["turn"], "expires_at": value["expires_at"],
                  "alive": value["expires_at"] > now}
            for key, value in _DRAFTS.items()}
