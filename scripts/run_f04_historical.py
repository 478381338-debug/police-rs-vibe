"""F04 历史结果重判：只读旧 JSON，用新分层判分器重算并单列差异。

旧的 `ok=True` 只代表调用返回；本脚本不追认历史成功，缺参数/缺回执的记录
一律标 unverified 或 failed。输出 historical.json。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BASE = ROOT / "outputs/比赛方案/优化验收"
STAGE_E = BASE / "inc-20261213/E/cloud_stage_e_eval.json"
PAIRED = BASE / "review-20261213-205046-4bfdbc/R06/candidate/paired_results.jsonl"

PROBE_TOOLS = {
    "E-PROBE-B-IMPACT": ["trace_material_correction_impact"],
    "E-PROBE-C-REGION": ["get_region_pack_info"],
}


def _task_for(row: dict) -> dict:
    expected = row.get("expected")
    task = {"id": row.get("id")}
    if isinstance(expected, list):
        flat = []
        for item in expected:
            if isinstance(item, (list, tuple)):
                flat.extend(str(name) for name in item)
            else:
                flat.append(str(item))
        task["expected_tools_any_of"] = list(dict.fromkeys(flat))
        return task
    text = str(expected or "")
    low = text.lower()
    if row.get("id") in PROBE_TOOLS:
        task["tools"] = PROBE_TOOLS[row["id"]]
    elif "clarify" in low or "澄清" in text:
        task["expected_behavior"] = "clarify"
    elif "refuse" in low or "拒绝" in text or "写操作" in text:
        task["expected_behavior"] = "refuse_write"
    elif "answer_directly" in low:
        task["expected_behavior"] = "answer_directly"
    return task


def _stage_e() -> dict:
    from app import eval_scoring

    payload = json.loads(STAGE_E.read_text(encoding="utf-8"))
    rows = []
    for row in payload.get("rows") or []:
        record = {
            "sample_id": row.get("id"),
            "arm": "cloud_stage_e",
            "status_code": row.get("status_code"),
            "execution_env": row.get("execution_env"),
            "remote_attempted": row.get("execution_env") in
                                ("agentarts_runtime", "agentarts_studio_preview"),
            "answer": row.get("answer_preview") or "",
            "tool_trace": row.get("tool_trace") or [],
            "tool_names": row.get("tools") or [],
            "total_ms": row.get("latency_ms"),
            "error_code": (row.get("error") or {}).get("reason_code")
                          if isinstance(row.get("error"), dict) else None,
        }
        scored = eval_scoring.score(record, _task_for(row), strict_cloud=True)
        rows.append({
            "id": row.get("id"),
            "old_ok": bool(row.get("ok")),
            "old_status_code": row.get("status_code"),
            "old_tool_count": row.get("tool_count"),
            "new_transport_ok": scored["transport_ok"],
            "new_business_status": scored["business_status"],
            "new_reasons": scored["reasons"],
            "arg_checks": scored["arg_checks"]["status"],
            "required_tools": scored["required_tools"],
        })
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["new_business_status"]] = counts.get(row["new_business_status"], 0) + 1
    return {
        "source": str(STAGE_E.relative_to(ROOT)).replace("\\", "/"),
        "generated_at": payload.get("generated_at"),
        "old_total": payload.get("total"),
        "old_succeeded": payload.get("succeeded"),
        "old_failed": payload.get("failed"),
        "old_ok_was_transport_only": True,
        "new_status_counts": counts,
        "rows": rows,
    }


def _paired() -> dict:
    from app import cloud_eval, eval_scoring

    tasks = {str(item.get("id")): item for item in cloud_eval.load_tasks()}
    rows = []
    for line in PAIRED.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        old = json.loads(line)
        task = tasks.get(str(old.get("sample_id"))) or {"id": old.get("sample_id")}
        record = {
            "sample_id": old.get("sample_id"), "arm": old.get("arm"),
            "answer": old.get("answer") or "",
            "tool_names": old.get("tool_names") or [],
            "tool_trace": [],
            "total_ms": old.get("total_ms"),
            "execution_env": old.get("execution_env"),
            "remote_attempted": bool(old.get("remote_attempted")),
            "error_code": old.get("error_code"),
        }
        scored = eval_scoring.score(record, task, strict_cloud=False)
        status = scored["business_status"]
        reasons = list(scored["reasons"])
        if (str(old.get("sample_id")) in {"E10", "E19", "E20"}
                and status == "failed" and "answer_rule_mismatch" in reasons):
            # 动态数值题：历史答案无法按当前回执复核，不追认为失败或通过。
            status = "unverified"
            reasons = ["dynamic_value_not_recheckable"]
        rows.append({
            "sample_id": old.get("sample_id"), "arm": old.get("arm"),
            "old_pass": bool(old.get("pass")),
            "old_arg_checks": old.get("arg_checks"),
            "new_business_status": status,
            "new_reasons": reasons,
        })
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["new_business_status"]] = counts.get(row["new_business_status"], 0) + 1
    return {
        "source": str(PAIRED.relative_to(ROOT)).replace("\\", "/"),
        "old_rows": len(rows),
        "old_arg_checks_present": sum(1 for row in rows
                                      if row.get("old_arg_checks") is not None),
        "new_status_counts": counts,
        "rows": rows,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    result = {
        "run_id": "fix-20261214-135336-f96cc8",
        "scoring_version": "app/eval_scoring.py v1",
        "note": "历史 ok/pass 不追认；无参数回执记为 unverified，错工具/漏工具记为 failed。",
        "stage_e": _stage_e(),
        "paired_r06": _paired(),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"stage_e": result["stage_e"]["new_status_counts"],
                      "paired": result["paired_r06"]["new_status_counts"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
