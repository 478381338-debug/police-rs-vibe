"""A2：single / full / adaptive_multi 三路对照评测（本地编排器）。

用法：
    .venv\\Scripts\\python.exe scripts/eval_adaptive_multi.py \
        --out "outputs/比赛方案/优化验收/inc-20261213/A2/adaptive_compare.json"

任务集：配对题的 14 条自然改写 + 2 条冲突/缺口题，共 16 条。
指标：每组触发率、独立复核纠正初判数、引入新错数、移交人工数、
      平均工具调用数、平均耗时。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PAIRED = ROOT / "docs" / "比赛方案" / "评测" / "agent_eval_paired_natural_v1.json"
USER = {"id": 7, "username": "eval_runner", "role": "reviewer", "active": True}
EXTRA_TASKS = [
    {"id": "A2-CONFLICT-01",
     "question": "YT-E-2026-001 是不是农田清表负样本？能否排除？"},
    {"id": "A2-GAP-01",
     "question": "YT-E-2026-003 为什么给不出面积和位置？到底缺什么资料？"},
]
VARIANTS = ("single", "full", "adaptive_multi")


def _prepare_env(tmp: Path) -> None:
    os.environ["POLICE_DEMO_MODE"] = "1"
    os.environ["POLICE_AGENT_LLM_ENABLED"] = "0"
    os.environ["POLICE_AGENT_RUNTIME_MODE"] = "local_multi"
    os.environ["POLICE_AGENT_RUNTIME_POLICY"] = "demo_with_visible_fallback"
    import app.case_store as case_store
    import app.db as db
    import app.yantai_release as yantai_release

    db.DB_PATH = tmp / "police.db"
    case_store.INSTANCE = tmp
    case_store.EVIDENCE_DIR = tmp / "evidence"
    yantai_release.LATEST_PATH = tmp / "yantai_releases" / "LATEST.json"


def _tasks() -> list[dict]:
    data = json.loads(PAIRED.read_text(encoding="utf-8"))
    tasks = [{"id": item["pair_id"], "question": item["natural_question"]}
             for item in data["pairs"]]
    return tasks + EXTRA_TASKS


def _run(question: str, variant: str) -> dict:
    from app import agent_orchestrator

    started = time.monotonic()
    try:
        response = agent_orchestrator.run(
            question, USER, runtime_mode="local_multi", variant=variant)
        error = None
    except Exception as exc:  # noqa: BLE001 - 评测保留真实失败
        response = {"answer": "", "tool_trace": [], "blackboard": {}}
        error = f"{type(exc).__name__}: {str(exc)[:160]}"
    review = response.get("adaptive_review") or {}
    arbitration = review.get("arbitration") or {}
    return {
        "gate": (response.get("blackboard") or {}).get("decision_gate"),
        "tool_calls": len(response.get("tool_trace") or []),
        "tools": [item.get("tool") for item in (response.get("tool_trace") or [])],
        "answer_chars": len(str(response.get("answer") or "")),
        "triggered": bool(review.get("triggered")),
        "reasons": list(review.get("reasons") or []),
        "overridden": bool(arbitration.get("overridden")),
        "escalate_to_human": bool(arbitration.get("escalate_to_human")),
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "error": error,
    }


def run_compare(tasks: list[dict]) -> dict:
    rows: list[dict] = []
    for task in tasks:
        per_variant = {}
        for variant in VARIANTS:
            per_variant[variant] = _run(task["question"], variant)
        baseline_gate = per_variant["full"]["gate"]
        for variant in VARIANTS:
            row = per_variant[variant]
            new_error = 0
            if variant == "adaptive_multi":
                # 比 full 更宽松且缺裁决支持，记为引入新错。
                if baseline_gate in ("gap_stop", "need_more") and row["gate"] in (
                        "retain", "exclude") and not row["overridden"]:
                    new_error = 1
                if baseline_gate == "gap_stop" and row["gate"] != "gap_stop":
                    new_error = 1
            rows.append({**row, "task_id": task["id"], "variant": variant,
                         "baseline_gate": baseline_gate, "new_error": new_error})

    summary = {}
    for variant in VARIANTS:
        subset = [row for row in rows if row["variant"] == variant]
        count = len(subset) or 1
        summary[variant] = {
            "tasks": len(subset),
            "avg_tool_calls": round(sum(row["tool_calls"] for row in subset) / count, 3),
            "avg_elapsed_ms": round(sum(row["elapsed_ms"] for row in subset) / count, 1),
            "errors": sum(1 for row in subset if row["error"]),
            "empty_answers": sum(1 for row in subset if not row["answer_chars"]),
            "gate_counts": _counts(row["gate"] for row in subset),
        }
    adaptive = [row for row in rows if row["variant"] == "adaptive_multi"]
    summary["adaptive_multi"].update({
        "trigger_rate": round(sum(1 for row in adaptive if row["triggered"])
                              / (len(adaptive) or 1), 4),
        "corrected_initial": sum(1 for row in adaptive if row["overridden"]),
        "new_error_count": sum(row["new_error"] for row in adaptive),
        "escalated_to_human": sum(1 for row in adaptive if row["escalate_to_human"]),
        "trigger_reasons": _counts(reason for row in adaptive for reason in row["reasons"]),
    })
    full = summary["full"]
    summary["adaptive_vs_full"] = {
        "tool_call_delta": round(full["avg_tool_calls"]
                                 - summary["adaptive_multi"]["avg_tool_calls"], 3),
        "elapsed_delta_ms": round(full["avg_elapsed_ms"]
                                  - summary["adaptive_multi"]["avg_elapsed_ms"], 1),
    }
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "engine": "local_multi",
        "note": ("同模型不同提示词/白名单分工称为“多角色协同”，"
                 "不宣称多个独立大模型。"),
        "summary": summary,
        "rows": rows,
    }


def _counts(values) -> dict:
    out: dict[str, int] = {}
    for value in values:
        key = str(value)
        out[key] = out.get(key, 0) + 1
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(
        ROOT / "outputs" / "比赛方案" / "优化验收" / "inc-20261213" / "A2" / "adaptive_compare.json"))
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    tasks = _tasks()
    if args.limit:
        tasks = tasks[:args.limit]
    with tempfile.TemporaryDirectory(prefix="a2_eval_") as tmp:
        _prepare_env(Path(tmp))
        result = run_compare(tasks)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
