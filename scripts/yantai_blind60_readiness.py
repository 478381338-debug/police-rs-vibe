"""blind60 双盲标注就绪检查（不替代人工标注）。

检查：60 条任务、180 张切片、双人模板/仲裁模板、评分脚本与冻结分数文件。
输出 `data/yantai_samples/blind60/READINESS.json`，并打印可执行命令。
不会把任何人工结论或 M2 门禁写成通过。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_blind60_readiness.py
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "data" / "yantai_samples" / "blind60"


def _count(pattern: str) -> int:
    return len(list(BASE.glob(pattern)))


def main() -> None:
    manifest = json.loads((BASE / "manifest.json").read_text(encoding="utf-8"))
    checks = {
        "tasks_geojson": (BASE / "admin" / "blind_60_tasks.geojson").is_file(),
        "tasks_csv": (BASE / "review" / "blind_60_tasks.csv").is_file(),
        "answer_key": (BASE / "admin" / "blind_60_answer_key.csv").is_file(),
        "chips": _count("chips/*.png"),
        "scores_template": (BASE / "review" / "blind_60_scores_template.csv").is_file(),
        "reconciliation_template":
            (BASE / "review" / "blind_60_reconciliation_template.csv").is_file(),
        "protocol": (BASE / "review" / "README_双人背靠背标注.md").is_file(),
    }
    n_tasks = int(manifest.get("n_tasks") or 0)
    ready = (checks["tasks_geojson"] and checks["tasks_csv"]
             and checks["answer_key"] and checks["chips"] >= n_tasks * 3
             and checks["scores_template"] and checks["reconciliation_template"]
             and checks["protocol"])
    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "batch_id": manifest.get("batch_id"),
        "n_tasks": n_tasks,
        "checks": checks,
        "ready_for_human_labeling": ready,
        "human_labels_present": False,
        "m2_gate_passed": False,
        "note": ("本文件只证明标注包齐全，不代表已完成盲标或通过 M2。"
                 "真值键在 admin 下，解译员只看 review/tasks 与 chips。"),
        "commands": [
            "解译员 A：按 review/blind_60_tasks.csv 顺序看图，"
            "填 review/blind_60_scores_template.csv（另存为 scores_A.csv）",
            "解译员 B：独立填 scores_B.csv，不得看 A 的结果与 admin 答案键",
            "第 3 人仲裁：用 blind_60_reconciliation_template.csv 合议分歧",
            ".venv\\Scripts\\python.exe scripts/yantai_blind60_score.py "
            "--scores-A ... --scores-B ... --write-evidence",
        ],
    }
    (BASE / "READINESS.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()