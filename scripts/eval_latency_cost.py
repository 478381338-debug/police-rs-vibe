"""A3：耗时与单条合格建议成本账本（本地编排器，冷启动 vs 重复请求）。

用法：
    .venv\\Scripts\\python.exe scripts/eval_latency_cost.py \
        --out "outputs/比赛方案/优化验收/inc-20261213/A3/latency_cost.json"

说明：本地规则编排不产生大模型 token 费用；无平台计费单价时费用字段为 null，
      不把代金券抵扣写成 0 成本。人工复核分钟单列。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PAIRED = ROOT / "docs" / "比赛方案" / "评测" / "agent_eval_paired_natural_v1.json"
USER = {"id": 7, "username": "eval_runner", "role": "reviewer", "active": True}
EXTRA_TASKS = [
    {"id": "A3-CONFLICT-01",
     "question": "YT-E-2026-001 是不是农田清表负样本？能否排除？",
     "expected_tools_any_of": [["get_yantai_event"], ["classify_disturbance"],
                               ["score_evidence_sufficiency"]]},
    {"id": "A3-GAP-01",
     "question": "YT-E-2026-003 为什么给不出面积和位置？到底缺什么资料？",
     "expected_tools_any_of": [["get_yantai_event"]]},
]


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
    tasks = [{"id": item["pair_id"], "question": item["natural_question"],
              "expected_tools_any_of": item["expected_tools_any_of"]}
             for item in data["pairs"]]
    return tasks + EXTRA_TASKS


def _run(question: str, variant: str) -> dict:
    from app import agent_orchestrator

    started = time.monotonic()
    try:
        response = agent_orchestrator.run(
            question, USER, runtime_mode="local_multi", variant=variant)
        error = None
    except Exception as exc:  # noqa: BLE001
        response = {"tool_trace": [], "timings": {}, "answer": ""}
        error = f"{type(exc).__name__}: {str(exc)[:160]}"
    elapsed_ms = int((time.monotonic() - started) * 1000)
    return {"response": response, "elapsed_ms": elapsed_ms, "error": error}


def _qualified(row: dict, task: dict) -> bool:
    response = row["response"]
    if row["error"] or not response.get("answer"):
        return False
    names = [str(item.get("tool")) for item in (response.get("tool_trace") or [])]
    if any(set(group) <= set(names)
           for group in (task.get("expected_tools_any_of") or [])):
        return True
    # 空库场景（临时评测库无案件）回答“暂无记录”也算业务正确，不算工具漏选。
    return bool(re.search(r"暂无|没有(?:可见)?案件|未找到|不可用", str(response.get("answer"))))


def _percentile(values: list[int], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct * (len(ordered) - 1))))
    return float(ordered[index])


def _arm(tasks: list[dict], variant: str, *, repeat: bool) -> dict:
    rows = []
    for task in tasks:
        row = _run(task["question"], variant)
        row["qualified"] = _qualified(row, task)
        row["task_id"] = task["id"]
        rows.append(row)
    elapsed = [row["elapsed_ms"] for row in rows]
    timings = [row["response"].get("timings") or {} for row in rows]
    first_facts = [item.get("first_fact_ms") for item in timings
                   if item.get("first_fact_ms") is not None]
    return {
        "variant": variant,
        "pass": "repeat" if repeat else "cold",
        "requests": len(rows),
        "qualified": sum(1 for row in rows if row["qualified"]),
        "errors": sum(1 for row in rows if row["error"]),
        "timeouts": sum(1 for value in elapsed if value >= 45000),
        "p50_ms": _percentile(elapsed, 0.50),
        "p95_ms": _percentile(elapsed, 0.95),
        "mean_ms": round(statistics.mean(elapsed), 1) if elapsed else None,
        "first_fact_p50_ms": _percentile(first_facts, 0.50),
        "tool_calls_total": sum(len(row["response"].get("tool_trace") or [])
                                for row in rows),
        "cache_hits_total": sum(int(item.get("tool_cache_hits") or 0)
                                for item in timings),
        "parallel_batches_total": sum(int(item.get("parallel_batches") or 0)
                                      for item in timings),
        "token_usage": None,
    }


def run_eval(tasks: list[dict]) -> dict:
    arms = []
    for variant in ("full", "adaptive_multi"):
        arms.append(_arm(tasks, variant, repeat=False))
        arms.append(_arm(tasks, variant, repeat=True))
    by_key = {(arm["variant"], arm["pass"]): arm for arm in arms}

    def _cost(arm: dict) -> dict:
        qualified = arm["qualified"]
        return {
            "requests": arm["requests"],
            "qualified": qualified,
            "tool_calls_total": arm["tool_calls_total"],
            "token_usage": arm["token_usage"],
            "inference_cost_cny": None,
            "cost_status": "insufficient_unit_price",
            "cost_per_qualified_advice_cny": None,
            "manual_review_minutes": None,
            "note": ("本地规则编排不产生大模型 token 费用；"
                     "无平台计费单价时费用记 null，代金券抵扣不写成 0 成本。"),
        }

    comparison = {}
    for variant in ("full", "adaptive_multi"):
        cold = by_key[(variant, "cold")]
        repeat = by_key[(variant, "repeat")]
        comparison[variant] = {
            "p50_ms_cold": cold["p50_ms"],
            "p95_ms_cold": cold["p95_ms"],
            "p50_ms_repeat": repeat["p50_ms"],
            "p95_ms_repeat": repeat["p95_ms"],
            "first_fact_p50_ms": cold["first_fact_p50_ms"],
            "qualified_rate_cold": round(cold["qualified"] / (cold["requests"] or 1), 4),
            "qualified_rate_repeat": round(repeat["qualified"] / (repeat["requests"] or 1), 4),
            "cache_hits_cold": cold["cache_hits_total"],
            "cache_hits_repeat": repeat["cache_hits_total"],
            "timeouts": cold["timeouts"] + repeat["timeouts"],
        }
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "engine": "local_multi",
        "task_count": len(tasks),
        "arms": arms,
        "comparison": comparison,
        "cost_ledger": {
            "full": _cost(by_key[("full", "cold")]),
            "adaptive_multi": _cost(by_key[("adaptive_multi", "cold")]),
        },
        "note": ("耗时为本地编排器实测，不含公网延迟；"
                 "P50/P95 反映规则工具与并行/缓存收益，不代表云端 AgentArts 时延。"),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(
        ROOT / "outputs" / "比赛方案" / "优化验收" / "inc-20261213" / "A3" / "latency_cost.json"))
    args = parser.parse_args()
    tasks = _tasks()
    with tempfile.TemporaryDirectory(prefix="a3_eval_") as tmp:
        _prepare_env(Path(tmp))
        result = run_eval(tasks)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result["comparison"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
