"""F09 既有人工走查回执复核：完整性、重复、时长合理性与正确率。

只读 `outputs/比赛方案/赛题2增量优化_20261213/walkthrough_receipts`，
输出 historical_analysis.json。不外推总体，不把模拟写成真实岗位。
"""
from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RECEIPTS = (ROOT / "outputs/比赛方案/赛题2增量优化_20261213"
            / "walkthrough_receipts")
CASES = [f"W{index:02d}" for index in range(1, 7)]
REQUIRED = ("participant_id", "case_id", "manual_minutes", "assisted_minutes",
            "initial_correct", "final_correct", "accepted_ai")


def run(out: Path) -> dict:
    rows: list[dict] = []
    files = []
    for path in sorted(RECEIPTS.glob("walkthrough_*.json")):
        if "template" in path.name:
            continue
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        files.append(path.name)
        rows.extend(payload if isinstance(payload, list) else payload.get("receipts") or [])
    keys = [(str(row.get("participant_id")), str(row.get("case_id"))) for row in rows]
    duplicates = sorted({key for key, count in Counter(keys).items() if count > 1})
    participants = sorted({key[0] for key in keys})
    missing = [{"participant_id": pid,
                "missing_cases": [case for case in CASES
                                  if (pid, case) not in set(keys)]}
               for pid in participants]
    missing_fields = [
        {"participant_id": row.get("participant_id"), "case_id": row.get("case_id"),
         "missing": [field for field in REQUIRED if row.get(field) in (None, "")]}
        for row in rows
        if any(row.get(field) in (None, "") for field in REQUIRED)
    ]
    identity = Counter(str(row.get("identity_category") or "unknown") for row in rows)
    manual = [float(row["manual_minutes"]) for row in rows]
    assisted = [float(row["assisted_minutes"]) for row in rows]
    initial_wrong = [row for row in rows if not row.get("initial_correct")]
    final_wrong = [row for row in rows if not row.get("final_correct")]
    corrected = sum(1 for row in rows
                    if not row.get("initial_correct") and row.get("final_correct"))
    worsened = sum(1 for row in rows
                   if row.get("initial_correct") and not row.get("final_correct"))
    accepted = sum(1 for row in rows if row.get("accepted_ai"))
    adopted_wrong = sum(1 for row in rows if row.get("adopted_wrong_advice"))

    def _median(values: list[float]) -> float | None:
        return round(statistics.median(values), 3) if values else None

    per_participant = {}
    for pid in participants:
        items = [row for row in rows if str(row.get("participant_id")) == pid]
        per_participant[pid] = {
            "receipts": len(items),
            "identity_category": sorted({str(row.get("identity_category") or "unknown")
                                         for row in items}),
            "initial_error_rate": round(
                sum(1 for row in items if not row.get("initial_correct")) / len(items), 4),
            "final_error_rate": round(
                sum(1 for row in items if not row.get("final_correct")) / len(items), 4),
            "median_manual_minutes": _median([float(row["manual_minutes"]) for row in items]),
            "median_assisted_minutes": _median([float(row["assisted_minutes"]) for row in items]),
        }
    implausible = [row for row in rows
                   if float(row.get("manual_minutes") or 0) < 0.5
                   or float(row.get("assisted_minutes") or 0) < 0.5]
    result = {
        "source_dir": str(RECEIPTS.relative_to(ROOT)).replace("\\", "/"),
        "files": files,
        "receipts": len(rows),
        "participants": participants,
        "cases_expected_per_participant": len(CASES),
        "duplicates": [{"participant_id": pid, "case_id": cid} for pid, cid in duplicates],
        "missing_cases": [item for item in missing if item["missing_cases"]],
        "missing_required_fields": missing_fields,
        "identity_categories": dict(identity),
        "timing": {
            "mean_manual_minutes": round(statistics.mean(manual), 3) if manual else None,
            "mean_assisted_minutes": round(statistics.mean(assisted), 3) if assisted else None,
            "median_manual_minutes": _median(manual),
            "median_assisted_minutes": _median(assisted),
            "descriptive_ratio": round(statistics.mean(manual) / statistics.mean(assisted), 2)
            if assisted and statistics.mean(assisted) else None,
            "implausible_count": len(implausible),
            "implausible_rule": "人工或辅助耗时 < 0.5 分钟（30 秒）视为不符合真实阅读+判断",
        },
        "accuracy": {
            "initial_errors": len(initial_wrong),
            "final_errors": len(final_wrong),
            "initial_error_rate": round(len(initial_wrong) / len(rows), 4) if rows else None,
            "final_error_rate": round(len(final_wrong) / len(rows), 4) if rows else None,
            "corrected_after_wrong": corrected,
            "worsened_after_correct": worsened,
            "accepted_ai": accepted,
            "adopted_wrong_advice": adopted_wrong,
        },
        "per_participant": per_participant,
        "conclusions": {
            "accuracy_improvement": "not_supported",
            "time_saving": "descriptive_only_not_extrapolable",
            "reason": ("18 条回执完整且无重复，但初判与终判错误率相同；"
                       "绝大多数场次耗时不足 30 秒，更像表单填写而非真实业务判断；"
                       "参与者身份仅为自报类别，无独立观察员/裁定人记录。"),
            "fit_for_competition_claim": False,
        },
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"receipts": len(rows), "duplicates": len(duplicates),
                      "implausible": len(implausible),
                      "accuracy": result["conclusions"]["accuracy_improvement"]},
                     ensure_ascii=False))
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    run(Path(args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
