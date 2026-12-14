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
        "thinking_steps": list(result.get("thinking_steps") or []),
        # R4：判读卡必须能回查每条动态事实与未核验断言，不只给结论。
        "fact_records": [
            {k: item.get(k) for k in ("fact_id", "tool", "tool_call_id",
                                      "field_path", "value", "unit",
                                      "observed_at", "data_run_id",
                                      "source_group", "object_id",
                                      "pair_id", "version_id", "patch_id", "phase")}
            for item in (result.get("fact_records") or [])[:20]
            if isinstance(item, dict)
        ],
        "claim_audit": {
            k: (result.get("claim_audit") or {}).get(k)
            for k in ("checked", "supported", "unsupported", "provisional",
                      "sanitized_numbers")
        },
        "handoffs": [
            {
                "step_no": h.get("step_no"),
                "to_agent": h.get("to_agent"),
                "purpose": h.get("purpose"),
                "tools_called": h.get("tools_called") or [],
                "key_findings": (h.get("key_findings") or [])[:3],
                "decision_gate": h.get("decision_gate"),
                "elapsed_ms": h.get("elapsed_ms"),
            }
            for h in (result.get("handoffs") or [])
            if isinstance(h, dict)
        ],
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
    memory_items = [m for m in ((memories[0].get("items") or [])[:3] if memories else [])
                    if isinstance(m, dict)]
    verdicts = {m.get("verdict") for m in memory_items
                if m.get("source") == "episodic_memory"}
    conflict = "confirmed" in verdicts and "excluded" in verdicts
    return {
        **brief, "gate": gate, "reason": reason, "window": fact.get("window"),
        "counter": fact.get("counter_evidence") or [], "missing": fact.get("missing") or [],
        "actions": fact.get("recommended_actions") or [],
        "memories": [{k: m.get(k) for k in
                      ("id", "source", "title", "version", "verdict", "exclusion_rule")}
                     for m in memory_items],
        "memory_conflict": conflict,
        "memory_conflict_note": (
            "历史案例存在冲突（属实/排除均有命中），须以本批次影像与现地材料为准。"
            if conflict else None
        ),
        "decision_cards": ((result.get("structured_report") or {}).get("decision_cards")
                           or [])[:4],
        "allowed_actions": (["补资料"] if gate == "gap_stop"
                            else fact.get("recommended_actions") or []),
    }
