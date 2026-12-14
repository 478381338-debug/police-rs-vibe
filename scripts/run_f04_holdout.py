"""F04 补充挑战集回放 + 本地成绩合并。

用法：
    python scripts/run_f04_holdout.py --out <运行目录>/F04 \\
        --paired <运行目录>/F04/candidate/C09/paired_results.jsonl

输出：holdout_results.jsonl、holdout_summary.json、local_scores.jsonl。
只用临时库与合成夹具；不调用云端。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PLAN = ROOT / "data/eval_fixtures/holdout_challenge_v1.json"
USER = {"id": 7, "username": "holdout_runner", "role": "reviewer", "active": True}


def _env(tmp: Path) -> None:
    os.environ.update({
        "POLICE_DEMO_MODE": "1", "POLICE_AGENT_LLM_ENABLED": "0",
        "POLICE_AGENT_RUNTIME_MODE": "local_multi",
        "POLICE_AGENT_RUNTIME_POLICY": "demo_with_visible_fallback",
        "POLICE_INSTANCE_DIR": str(tmp), "POLICE_DB_PATH": str(tmp / "police.db"),
        "POLICE_EVIDENCE_DIR": str(tmp / "evidence"),
    })
    from app import case_store, db, yantai_release

    db.DB_PATH = tmp / "police.db"
    case_store.INSTANCE = tmp
    case_store.EVIDENCE_DIR = tmp / "evidence"
    yantai_release.LATEST_PATH = tmp / "releases" / "LATEST.json"


def _run(item: dict) -> dict:
    from app import agent_orchestrator, agent_tools, eval_scoring

    started = time.monotonic()
    try:
        response = agent_orchestrator.run(item["question"], USER,
                                          runtime_mode="local_multi")
        error = None
    except Exception as exc:  # noqa: BLE001
        response = {"answer": "", "tool_trace": []}
        error = f"{type(exc).__name__}: {str(exc)[:160]}"
    elapsed = int((time.monotonic() - started) * 1000)
    trace = response.get("tool_trace") or []
    record = {
        "sample_id": item["id"], "group": item.get("group"), "arm": "holdout",
        "input_digest": hashlib.sha256(item["question"].encode("utf-8")).hexdigest()[:16],
        "execution_env": response.get("execution_env"),
        "remote_attempted": bool(response.get("remote_attempted")),
        "tool_names": sorted({str(t.get("tool")) for t in trace}),
        "tool_trace": trace, "answer": response.get("answer") or "",
        "clarify": response.get("clarify"), "scope": response.get("scope"),
        "total_ms": elapsed, "error_code": error,
    }
    scored = eval_scoring.score(record, item,
                                tool_catalog=list(agent_tools.TOOL_SPECS))
    record.update({
        "arg_checks": scored["arg_checks"],
        "expected_action": scored["expected_action"],
        "action_ok": scored["action_ok"],
        "transport_ok": scored["transport_ok"],
        "tool_ok": scored["tool_ok"],
        "scope_ok": scored["scope_ok"],
        "facts_ok": scored["facts_ok"],
        "answer_ok": scored["answer_ok"],
        "business_status": scored["business_status"],
        "status_reasons": scored["reasons"],
        "grade": scored["grade"],
        "answer_chars": len(record["answer"]),
    })
    record.pop("tool_trace", None)
    return record


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--paired", default="")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    plan = json.loads(PLAN.read_text(encoding="utf-8"))

    tmp = Path(tempfile.mkdtemp(prefix="f04-holdout-", dir=ROOT / ".tmp"))
    _env(tmp)
    from app import case_store, warning_store, yantai_api

    case_store.init_db()
    warning_store.init_db()
    warning_store.sync_events(yantai_api._base_events())

    rows = [_run(item) for item in plan["items"]]
    with (out / "holdout_results.jsonl").open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")

    from app import eval_scoring

    summary = eval_scoring.holdout_summary(
        rows, plan, groups=plan.get("groups") or {})
    summary.update({
        "run_id": "fix-20261214-135336-f96cc8",
        "fixture": str(PLAN.relative_to(ROOT)).replace("\\", "/"),
        "fixture_sha256": hashlib.sha256(PLAN.read_bytes()).hexdigest(),
        "runtime": "local_multi (rules)",
        "cloud_cells": "not_run",
        "note": "自动生成的补充挑战集；独立盲测仍未进行，不能外推为准确率。",
    })
    (out / "holdout_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    # 合并配对结果与补充挑战集；同一 sample_id+arm 保留最后一次判分。
    paired_path = Path(args.paired) if args.paired else out / "candidate/C09/paired_results.jsonl"
    merged: dict[tuple[str, str], dict] = {}
    if paired_path.exists():
        for line in paired_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            row.setdefault("group", "paired")
            merged[(str(row.get("sample_id")), str(row.get("arm")))] = row
    for row in rows:
        merged[(str(row["sample_id"]), str(row["arm"]))] = row
    ordered = [merged[key] for key in sorted(merged)]
    with (out / "local_scores.jsonl").open("w", encoding="utf-8") as handle:
        for row in ordered:
            handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")

    result = {
        "holdout": summary["totals"],
        "groups": {name: {key: item.get(key) for key in
                          ("planned", "passed", "failed", "unverified",
                           "not_executed", "invariant_ok")}
                   for name, item in summary["groups"].items()},
        "local_scores": len(ordered),
        "paired_source": str(paired_path),
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if summary["totals"]["invariant_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
