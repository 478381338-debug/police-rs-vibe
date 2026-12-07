"""从本次工具回执生成可交接的判读卡。只保留事件字段，不共享聊天全文。"""


def make_brief(event: dict, result: dict) -> dict:
    trace = result.get("tool_trace") or []
    event_id = event["id"]
    batch = event.get("run_id")

    def outputs(tool):
        return [t["data"] for t in trace if t.get("tool") == tool and t.get("ok") is True
                and isinstance(t.get("data"), dict)]

    fact = next((d for d in outputs("get_yantai_event")
                 if d.get("id") == event_id and batch and d.get("run_id") == batch), None)
    brief = {
        "event_id": event_id, "source_run_id": batch, "agent_run_id": result.get("agent_run_id"),
        "generated_at": result.get("as_of"), "execution_env": result.get("execution_env"),
        "degraded": bool(result.get("degraded")), "gate": "unverified",
        "tools": list(dict.fromkeys(t["tool"] for t in trace if isinstance(t.get("tool"), str))),
    }
    if result.get("blocked"):
        return {**brief, "gate": "stopped", "reason": "云端调用已停止，未生成判读。"}
    if not fact or result.get("refusal") or result.get("post_filter"):
        return {**brief, "reason": "未取得与本事件、分析批次匹配的有效工具回执，或回答被安全检查拦截。"}
    classification = next((d for d in outputs("classify_disturbance")
                           if d.get("event_id") == event_id), {})
    gate = classification.get("decision")
    if event.get("observation_status") == "gap" or not event.get("geometry"):
        gate, reason = "gap_stop", "当前观测或几何缺失。请先补有效时相影像与定位资料。"
    elif gate in ("exclude", "retain", "need_more"):
        reason = classification.get("rationale")
    else:
        gate, reason = "need_more", "已核对事件，未取得本事件的分类回执。请人工核对变化原因。"
    memories = outputs("retrieve_similar_feedback_cases")
    return {
        **brief, "gate": gate, "reason": reason, "window": fact.get("window"),
        "counter": fact.get("counter_evidence") or [], "missing": fact.get("missing") or [],
        "actions": fact.get("recommended_actions") or [],
        "memories": [{k: m.get(k) for k in ("id", "source", "title", "version")}
                     for m in ((memories[0].get("items") or [])[:3] if memories else [])
                     if isinstance(m, dict)],
    }
