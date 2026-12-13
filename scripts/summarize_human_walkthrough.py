"""D2：专家走查回执零外推汇总。

用法：
    .venv\\Scripts\\python.exe scripts/summarize_human_walkthrough.py \
        [--receipts <目录>] [--out <json>] [--dry-run]

硬约束：
- 任意分母为 0 → 指标为 null，并标 status=insufficient_sample；
- 无回执时只输出空模板，绝不伪造数据；
- 人机更快但最终错误更多时，efficiency_claim_blocked=true。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RECEIPTS = ROOT / "outputs" / "比赛方案" / "赛题2增量优化_20261213" / "walkthrough_receipts"
DEFAULT_OUT = (ROOT / "outputs" / "比赛方案" / "优化验收" / "inc-20261213" / "D"
               / "human_walkthrough_summary.json")
REQUIRED = ("participant_id", "identity_category", "case_id",
            "manual_minutes", "assisted_minutes", "initial_correct", "final_correct")


def _load_receipts(directory: Path) -> tuple[list[dict], list[str]]:
    receipts: list[dict] = []
    skipped: list[str] = []
    if not directory.exists():
        return receipts, skipped
    for path in sorted(directory.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            skipped.append(f"{path.name}: {exc}")
            continue
        items = payload if isinstance(payload, list) else [payload]
        for index, item in enumerate(items):
            if not isinstance(item, dict) or any(key not in item for key in REQUIRED):
                skipped.append(f"{path.name}[{index}]: 缺少必需字段")
                continue
            receipts.append(item)
    return receipts, skipped


def _rate(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def _mean(values: list[float]) -> float | None:
    return round(statistics.mean(values), 2) if values else None


def summarize(receipts: list[dict]) -> dict:
    manual = [float(item["manual_minutes"]) for item in receipts]
    assisted = [float(item["assisted_minutes"]) for item in receipts]
    initial_wrong = [item for item in receipts if not item["initial_correct"]]
    initial_correct = [item for item in receipts if item["initial_correct"]]
    wrong_advice = [item for item in receipts if item.get("ai_suggestion_wrong") is True]
    adopted_wrong = [item for item in receipts
                     if item.get("adopted_wrong_advice") is True]

    manual_mean = _mean(manual)
    assisted_mean = _mean(assisted)
    initial_error_rate = _rate(len(initial_wrong), len(receipts))
    final_error_rate = _rate(
        sum(1 for item in receipts if not item["final_correct"]), len(receipts))
    corrected = _rate(sum(1 for item in initial_wrong if item["final_correct"]),
                      len(initial_wrong))
    worsened = _rate(sum(1 for item in initial_correct if not item["final_correct"]),
                     len(initial_correct))
    adoption = _rate(len(adopted_wrong), len(wrong_advice))
    blocked = bool(manual_mean is not None and assisted_mean is not None
                   and assisted_mean < manual_mean
                   and initial_error_rate is not None and final_error_rate is not None
                   and final_error_rate > initial_error_rate)
    status = "ok" if receipts else "insufficient_sample"
    return {
        "status": status,
        "receipt_count": len(receipts),
        "participant_count": len({str(item["participant_id"]) for item in receipts}),
        "case_count": len({str(item["case_id"]) for item in receipts}),
        "mean_manual_minutes": manual_mean,
        "mean_assisted_minutes": assisted_mean,
        "initial_error_rate": initial_error_rate,
        "final_error_rate": final_error_rate,
        "corrected_after_wrong_rate": corrected,
        "worsened_after_correct_rate": worsened,
        "wrong_advice_adoption_rate": adoption,
        "efficiency_claim_blocked": blocked,
        "claims": {
            "time_saving": ("supported" if (manual_mean is not None and assisted_mean is not None
                                            and assisted_mean < manual_mean)
                            else "not_supported"),
            "accuracy_improvement": ("supported" if (initial_error_rate is not None
                                                     and final_error_rate is not None
                                                     and final_error_rate < initial_error_rate)
                                     else "not_supported"),
        },
        "note": "分母为 0 的指标输出 null；未做显著性检验，不外推总体。",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--receipts", default=str(DEFAULT_RECEIPTS))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--dry-run", action="store_true",
                        help="不写文件，只打印汇总")
    args = parser.parse_args()

    receipts, skipped = _load_receipts(Path(args.receipts))
    summary = summarize(receipts)
    summary["skipped_files"] = skipped
    summary["receipts_dir"] = str(Path(args.receipts))
    if not receipts:
        summary["template"] = True
        summary["message"] = "未发现回执：输出空汇总模板，所有指标为 null，禁止伪造。"
    payload = json.dumps(summary, ensure_ascii=False, indent=2)
    print(payload)
    if args.dry_run:
        return 0
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(payload, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
