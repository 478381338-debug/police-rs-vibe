"""R5：用每题真实运行环境核对评测汇总行，冲突单列、缺凭据标未知。

历史评测把 `rows.environment` 统一写成 agentarts_runtime，导致本地回退题
被计入云端。本工具只读原始 answers（`runtime` / `execution_env`）重建环境
分档，不修改判分标准：
  - agentarts_remote → agentarts_runtime（远端）
  - local_multi → local_multi（本地）
  - local_fallback → fallback（回退）
用法：
  python scripts/reconcile_eval_env.py --eval outputs/.../cloud-eval-57-final.json \
      --out outputs/.../R5/engine_rows.json
"""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path


def environment_from_answer(answer: dict) -> tuple[str, str]:
    """返回（归一环境, 依据）。runtime 优先，其次 execution_env。"""
    runtime = str(answer.get("runtime") or "")
    execution = str(answer.get("execution_env") or "")
    if runtime == "local_fallback" or execution == "local_fallback":
        return "fallback", "runtime" if runtime else "execution_env"
    if runtime == "local_multi" or execution == "local_multi":
        return "local_multi", "runtime" if runtime else "execution_env"
    if runtime == "agentarts_remote" or execution in (
            "agentarts_runtime", "agentarts_studio_preview"):
        return "agentarts_runtime", "runtime" if runtime else "execution_env"
    return "unknown", "missing"


def reconcile(document: dict) -> dict:
    rows = {str(r["id"]): r for r in document.get("rows") or []}
    answers = document.get("answers") or {}
    grouped: dict[str, dict] = defaultdict(
        lambda: {"total": 0, "passed": 0})
    conflicts: list[dict] = []
    unknown: list[str] = []
    question_rows: list[dict] = []
    for qid, answer in answers.items():
        env, basis = environment_from_answer(answer)
        row = rows.get(qid) or {}
        if env == "unknown":
            unknown.append(qid)
        grouped[env]["total"] += 1
        passed = bool(row.get("pass"))
        if passed:
            grouped[env]["passed"] += 1
        row_env = str(row.get("environment") or "")
        if row_env and env != "unknown" and row_env != env:
            conflicts.append({"id": qid, "row_environment": row_env,
                              "answer_environment": env, "basis": basis})
        question_rows.append({
            "id": qid, "environment": env, "basis": basis,
            "row_environment": row_env, "passed": passed,
            "runtime": answer.get("runtime"),
            "execution_env": answer.get("execution_env"),
            "elapsed_s": answer.get("elapsed_s"),
        })
    total = len(answers)
    passed_total = sum(1 for a in answers if (rows.get(a) or {}).get("pass"))
    env_counts = {k: dict(v) for k, v in grouped.items()}
    return {
        "questions": total,
        "passed": passed_total,
        "by_environment": env_counts,
        "conflicts": conflicts,
        "unknown": unknown,
        "rows": sorted(question_rows, key=lambda r: r["id"]),
        "note": ("环境以每题 answers.runtime/execution_env 为唯一依据；"
                 "rows.environment 仅作对照，冲突单列，不用它覆盖真实运行环境。"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="评测环境汇总核对")
    parser.add_argument("--eval", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    report = reconcile(json.loads(args.eval.read_text(encoding="utf-8")))
    text = json.dumps(report, ensure_ascii=False, indent=1)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(json.dumps({"questions": report["questions"],
                      "passed": report["passed"],
                      "by_environment": report["by_environment"],
                      "conflicts": len(report["conflicts"]),
                      "unknown": report["unknown"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
