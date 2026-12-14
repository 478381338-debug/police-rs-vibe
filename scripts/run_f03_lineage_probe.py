"""F03 分层血缘探针：同一标准化输入对比纯函数 / 工具 / MCP / 编排四层。

只用隔离夹具 `data/eval_fixtures/impact_correction_isolated_v1.json`；
不读正式事件/案件库，不发网络请求。输出 lineage.json。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import agent_orchestrator, agent_tools, impact_lineage, mcp_core  # noqa: E402

FIXTURE = ROOT / "data/eval_fixtures/impact_correction_isolated_v1.json"
REVIEWER = {"id": 7, "username": "reviewer_a", "role": "reviewer", "active": True}
OFFICER = {"id": 8, "username": "officer_a", "role": "officer", "active": True}
CASE = {
    "correction_id": "CASE-LOCAL",
    "material_id": "IMG-X",
    "material_version": "v1",
    "correction_type": "local_quality_mask",
    "affected_bbox": [120.1, 36.9, 120.3, 37.1],
    "affected_date_start": "2026-01-01",
    "affected_date_end": "2026-02-28",
    "dataset": "isolated_demo",
}


def _digest(value) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sets(payload: dict) -> dict:
    return {
        "affected": sorted(str(item.get("event_id")) for item in payload.get("affected") or []),
        "referenced_unaffected": sorted(
            str(item.get("event_id")) for item in payload.get("referenced_unaffected") or []),
        "unrelated": sorted(str(item.get("event_id")) for item in payload.get("unrelated") or []),
        "denied_visible": int((payload.get("counts") or {}).get("denied_visible") or 0),
        "history_preserved": payload.get("history_preserved"),
        "auto_revoke_allowed": payload.get("auto_revoke_allowed"),
    }


def _timed(func, *args, **kwargs):
    started = time.monotonic()
    try:
        return func(*args, **kwargs), None, int((time.monotonic() - started) * 1000)
    except Exception as exc:  # noqa: BLE001 - 记录层间分歧
        return None, f"{type(exc).__name__}:{exc}", int((time.monotonic() - started) * 1000)


def run(out: Path) -> dict:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    layers: list[dict] = []

    pure, error, ms = _timed(
        impact_lineage.evaluate_correction_impact,
        {key: value for key, value in CASE.items() if key != "dataset"},
        fixture["lineages"], REVIEWER, None)
    layers.append({"layer": "pure_function",
                   "entry": "impact_lineage.evaluate_correction_impact",
                   "ok": pure is not None, "error": error, "elapsed_ms": ms,
                   "sets": _sets(pure or {}), "result_digest": _digest(_sets(pure or {}))})

    tool_args = {key: value for key, value in CASE.items()}
    tool, error, ms = _timed(agent_tools.call_tool,
                             "trace_material_correction_impact", tool_args, REVIEWER)
    data = (tool or {}).get("data") or {}
    layers.append({"layer": "tool",
                   "entry": "agent_tools.call_tool",
                   "ok": bool((tool or {}).get("ok")), "error": error,
                   "tool_error": ((tool or {}).get("error") or {}).get("code"),
                   "elapsed_ms": ms, "sets": _sets(data),
                   "dataset_kind": data.get("dataset_kind"),
                   "result_digest": _digest(_sets(data))})

    response, error, ms = _timed(
        mcp_core.handle_jsonrpc,
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "trace_material_correction_impact",
                    "arguments": tool_args}},
        user=REVIEWER)
    mcp_data: dict = {}
    mcp_error = None
    try:
        payload = response[0] if isinstance(response, tuple) else response
        if isinstance(payload, list) and payload:
            payload = payload[0]
        result = (payload or {}).get("result") or {}
        if result.get("isError"):
            mcp_error = "isError"
        text = (result.get("content") or [{}])[0].get("text") or "{}"
        mcp_data = json.loads(text)
        if isinstance(mcp_data.get("data"), dict):
            mcp_data = mcp_data["data"]
    except (ValueError, IndexError, AttributeError, TypeError):
        mcp_error = mcp_error or "unparsed_content"
    layers.append({"layer": "mcp",
                   "entry": "mcp_core.handle_jsonrpc",
                   "ok": bool(mcp_data) and not mcp_error, "error": error or mcp_error,
                   "elapsed_ms": ms, "sets": _sets(mcp_data),
                   "result_digest": _digest(_sets(mcp_data))})

    workflow, error, ms = _timed(
        agent_orchestrator.run,
        "IMG-X v1 南部做了局部云挡更正，哪些事件需要重审？", REVIEWER,
        runtime_mode="local_multi")
    tools = [str(item.get("tool")) for item in (workflow or {}).get("tool_trace") or []]
    answer = str((workflow or {}).get("answer") or "")
    sets = {name: sorted({token for token in ("SYN-YT-A", "SYN-YT-B", "SYN-YT-C")
                          if token in answer})
            for name in ("mentioned",)}
    layers.append({"layer": "workflow",
                   "entry": "agent_orchestrator.run(local_multi)",
                   "ok": "trace_material_correction_impact" in tools,
                   "error": error, "elapsed_ms": ms,
                   "tools": tools, "mentioned": sets["mentioned"],
                   "boundary_in_answer": "不自动撤销" in answer,
                   "answer_head": answer[:160]})

    denied, error, ms = _timed(agent_tools.call_tool,
                               "trace_material_correction_impact", tool_args, OFFICER)
    denied_data = (denied or {}).get("data") or {}
    layers.append({"layer": "rbac_officer",
                   "entry": "agent_tools.call_tool(officer)",
                   "ok": bool(denied_data.get("counts", {}).get("denied_visible")),
                   "error": error, "elapsed_ms": ms,
                   "sets": _sets(denied_data),
                   "leaked_ids": sorted(
                       str(item.get("event_id")) for key in
                       ("affected", "referenced_unaffected", "unrelated")
                       for item in denied_data.get(key) or [])})

    missing, error, ms = _timed(agent_tools.call_tool,
                                "trace_material_correction_impact",
                                {"material_id": "IMG-X"}, REVIEWER)
    layers.append({"layer": "missing_args",
                   "entry": "agent_tools.call_tool(partial)",
                   "ok": not (missing or {}).get("ok"),
                   "error": error,
                   "tool_error": ((missing or {}).get("error") or {}).get("code"),
                   "elapsed_ms": ms, "sets": _sets({})})

    expected = {"affected": ["SYN-YT-B"], "referenced_unaffected": ["SYN-YT-A"],
                "unrelated": ["SYN-YT-C"], "denied_visible": 0,
                "history_preserved": True, "auto_revoke_allowed": False}
    comparison = []
    for layer in layers[:3]:
        comparison.append({"layer": layer["layer"],
                           "matches_expected": layer.get("sets") == expected,
                           "sets": layer.get("sets")})
    first_divergence = next((item["layer"] for item in comparison
                             if not item["matches_expected"]), None)
    result = {
        "run_id": "fix-20261214-135336-f96cc8",
        "fixture": str(FIXTURE.relative_to(ROOT)).replace("\\", "/"),
        "fixture_sha256": hashlib.sha256(FIXTURE.read_bytes()).hexdigest(),
        "normalized_input": CASE,
        "input_digest": _digest(CASE),
        "identity": "reviewer (role=reviewer); rbac case uses officer",
        "affected_dates": [CASE["affected_date_start"], CASE["affected_date_end"]],
        "expected_sets": expected,
        "layers": layers,
        "comparison": comparison,
        "first_divergence": first_divergence,
        "all_core_layers_match": first_divergence is None,
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "lineage.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps({key: result[key] for key in
                      ("all_core_layers_match", "first_divergence")},
                     ensure_ascii=False))
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    result = run(Path(args.out))
    return 0 if result["all_core_layers_match"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
