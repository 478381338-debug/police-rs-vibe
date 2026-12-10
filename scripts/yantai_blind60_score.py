"""60 点位×时相双盲评分 CLI（方案 3 第 2 步）。

标注锁定后，算法组一次性提交 `blind_60_scores.csv`（blind_id,score），运行：
  .venv/Scripts/python.exe scripts/yantai_blind60_score.py \\
    --scores data/yantai_samples/blind60/review/blind_60_scores.csv

评分只认任务表里的 `label`，不读取模型训练样本；任务表含 stratum/score/rank
等盲测禁止字段时整批作废。`--write-evidence` 会把盲测/留出结论写入 M2 证据文件，
但不会替代 total>=100、field_verified>=30、独立正样本>=30% 的样本门禁。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import blind_eval  # noqa: E402

BLIND = ROOT / "data" / "yantai_samples" / "blind60"
DEFAULT_TASKS = BLIND / "review" / "blind_60_tasks.csv"
DEFAULT_KEY = BLIND / "admin" / "blind_60_answer_key.csv"
DEFAULT_SCORES = BLIND / "review" / "blind_60_scores.csv"
DEFAULT_OUT = BLIND / "eval" / "blind60_eval_20261206.json"
DEFAULT_EVIDENCE = ROOT / "data" / "yantai_samples" / "m2_gate_evidence.json"


def _fmt(value, digits=4):
    if value is None:
        return "null"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def render_markdown(report: dict) -> str:
    o = report.get("overall", {})
    lines = [
        "# 60 点位×时相双盲评测报告",
        "",
        f"- 批次任务数：`{report.get('n_tasks', 0)}`；已复核：`{o.get('n_reviewed', 0)}`；"
        f"可用标注：`{o.get('n_labeled', 0)}`；"
        f"正/负/不确定：`{o.get('n_positives', 0)}`/`{o.get('n_negatives', 0)}`/`{o.get('n_uncertain', 0)}`",
        f"- 使用模型分数：`{report.get('scores_used', 0)}` 条",
        f"- 结论：**{'通过' if report.get('passed') else '未通过'}**",
        "",
        "## 总指标（未校准排序分，不是违法概率）",
        "",
        "| 指标 | 值 |",
        "|---|---|",
        f"| P@5 | {_fmt(o.get('p_at_5'))} |",
        f"| P@20 | {_fmt(o.get('p_at_20'))} |",
        f"| R@20 | {_fmt(o.get('r_at_20'))} |",
        f"| AP | {_fmt(o.get('ap'))} |",
        f"| FP/100 km²（Top-20） | {_fmt(o.get('fp_per_100km2'), 2)} |",
        f"| 中位处置耗时（分钟） | {_fmt(o.get('median_minutes'), 1)} |",
        f"| 中位 IoU | {_fmt(o.get('median_iou'), 3)} |",
        f"| 相对基线耗时降幅 | {_fmt(report.get('median_reduction_pct'), 1)}% |",
        "",
        "## 通过条件",
        "",
        "| 条件 | 结果 |",
        "|---|---|",
    ]
    for name, ok in (report.get("conditions") or {}).items():
        lines.append(f"| `{name}` | {'PASS' if ok else 'FAIL'} |")
    warnings = report.get("warnings") or []
    if warnings:
        lines += ["", "## 告警", ""]
        lines += [f"- {w}" for w in warnings]
    for group_name in ("by_stratum", "by_phase"):
        lines += ["", f"## 分组：{group_name}", "",
                  "| 组 | 已标注 | 正 | 负 | P@20 | R@20 | AP | FP/100km² |",
                  "|---|---|---|---|---|---|---|---|"]
        for name, g in (report.get(group_name) or {}).items():
            lines.append(
                f"| `{name}` | {g.get('n_labeled', 0)} | {g.get('n_positives', 0)} | "
                f"{g.get('n_negatives', 0)} | {_fmt(g.get('p_at_20'))} | "
                f"{_fmt(g.get('r_at_20'))} | {_fmt(g.get('ap'))} | "
                f"{_fmt(g.get('fp_per_100km2'), 2)} |")
    hold = report.get("spatial_holdout", {})
    temp = report.get("temporal_holdout", {})
    lines += ["", "## 时空留出", "",
              f"- 空间留出（qixia）：已标注 `{hold.get('n_labeled', 0)}`，"
              f"AP `{_fmt(hold.get('ap'))}`，R@20 `{_fmt(hold.get('r_at_20'))}`",
              f"- 未来时间留出（P2 目标期 2026）：已标注 `{temp.get('n_labeled', 0)}`，"
              f"AP `{_fmt(temp.get('ap'))}`，R@20 `{_fmt(temp.get('r_at_20'))}`",
              "", "> 目视盲测不替代现地/无人机核查；`field_verified=0` 时不得称 M2。"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="60 点位×时相双盲评分")
    parser.add_argument("--tasks", type=Path, default=DEFAULT_TASKS)
    parser.add_argument("--key", type=Path, default=DEFAULT_KEY)
    parser.add_argument("--scores", type=Path, default=DEFAULT_SCORES)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--threshold", type=float, default=None,
                        help="可选固定阈值口径；缺省用 Top-20 口径计 FP")
    parser.add_argument("--baseline-minutes", type=float, default=None,
                        help="纯人工阅图中位耗时基线（分钟），用于提效对照")
    parser.add_argument("--reference-r20", type=float, default=None,
                        help="可选：历史已知矿点 R@20，仅附表参考，默认不作硬门槛")
    parser.add_argument("--old-scores", type=Path, default=None,
                        help="同批盲测的旧版分数表；给出后做同集配对 A/B（P@20 不降、R@20 降幅<=5pp、误报密度降>=25%%）")
    parser.add_argument("--recall-positives", type=int, default=0,
                        help="独立正样本总数（外业/核验集），>0 时启用分级召回门禁")
    parser.add_argument("--recall-hits", type=int, default=0,
                        help="独立正样本命中数")
    parser.add_argument("--recall-unobservable", type=int, default=0,
                        help="观测盲区样本数（不计入召回分母）")
    parser.add_argument("--recall-missed-min-area", type=int, default=0,
                        help="可观测且面积>=0.5 ha 的漏检件数")
    parser.add_argument("--min-labeled", type=int, default=60)
    parser.add_argument("--min-positives", type=int, default=10)
    parser.add_argument("--write-evidence", action="store_true",
                        help="把盲测/留出结论写入 m2_gate_evidence.json")
    parser.add_argument("--evidence", type=Path, default=DEFAULT_EVIDENCE)
    args = parser.parse_args(argv)

    if not args.tasks.is_file():
        print(f"任务表不存在：{args.tasks}", file=sys.stderr)
        return 2
    if not args.key.is_file():
        print(f"答案键不存在：{args.key}", file=sys.stderr)
        return 2
    if not args.scores.is_file():
        print(f"模型分数表不存在：{args.scores}（标注锁定后再提交）", file=sys.stderr)
        return 2

    recall = None
    if args.recall_positives > 0:
        recall = blind_eval.recall_gate(
            args.recall_positives, args.recall_hits,
            n_unobservable=args.recall_unobservable,
            missed_ge_min_area=args.recall_missed_min_area)
    report = blind_eval.evaluate_blind(
        args.tasks, args.key, args.scores, threshold=args.threshold,
        baseline_minutes=args.baseline_minutes, reference_r20=args.reference_r20,
        min_labeled=args.min_labeled, min_positives=args.min_positives,
        recall=recall)
    if args.old_scores is not None:
        if not args.old_scores.is_file():
            print(f"旧版分数表不存在：{args.old_scores}", file=sys.stderr)
            return 2
        old = blind_eval.evaluate_blind(
            args.tasks, args.key, args.old_scores, threshold=args.threshold,
            reference_r20=None, min_labeled=args.min_labeled,
            min_positives=args.min_positives)
        blind_eval.attach_ab(report, blind_eval.evaluate_ab(report, old))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    report["report_path"] = str(args.out.relative_to(ROOT)) if args.out.is_relative_to(ROOT) else str(args.out)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path = args.out.with_suffix(".md")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    if args.write_evidence:
        report["evidence"] = blind_eval.write_evidence(report, args.evidence)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "passed": report.get("passed"),
        "conditions": report.get("conditions"),
        "warnings": report.get("warnings"),
        "n_labeled": report.get("overall", {}).get("n_labeled"),
        "n_reviewed": report.get("overall", {}).get("n_reviewed"),
        "report": str(args.out),
        "markdown": str(md_path),
    }, ensure_ascii=False, indent=2))
    if (report.get("overall", {}).get("n_reviewed") or 0) < args.min_labeled:
        return 2
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())