"""B：资料更正影响追溯 + 知识规则时空版本过滤验收。

用法：
    .venv\\Scripts\\python.exe scripts/eval_impact_and_kb_version.py \
        --out "outputs/比赛方案/优化验收/inc-20261213/B/impact_kb_eval.json"
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import impact_lineage  # noqa: E402

IMPACT_FIXTURE = ROOT / "data" / "eval_fixtures" / "impact_correction_isolated_v1.json"
KB_FIXTURE = ROOT / "data" / "eval_fixtures" / "kb_spatiotemporal_v1.json"
REVIEWER = {"id": 7, "username": "eval_runner", "role": "reviewer", "active": True}
OFFICER = {"id": 8, "username": "eval_officer", "role": "officer", "active": True}

KB_CASES = [
    {"id": "KB-YT-2026", "region": "yantai", "business_date": "2026-06-01",
     "expected_status": "ok", "expected_ids": ["YT-R-2026"]},
    {"id": "KB-YT-2024", "region": "yantai", "business_date": "2024-06-01",
     "expected_status": "ok", "expected_ids": ["YT-R-2024"]},
    {"id": "KB-HZ-2026", "region": "hengzhou", "business_date": "2026-06-01",
     "expected_status": "ok", "expected_ids": ["HZ-R-2026"]},
    {"id": "KB-YT-2022", "region": "yantai", "business_date": "2022-06-01",
     "expected_status": "no_applicable_version", "expected_ids": []},
    {"id": "KB-YT-2025-DATA2026", "region": "yantai", "business_date": "2025-06-01",
     "data_available_date": "2026-06-01",
     "expected_status": "no_applicable_version", "expected_ids": []},
    {"id": "KB-YT-2027", "region": "yantai", "business_date": "2027-06-01",
     "expected_status": "conflict_escalate_human",
     "expected_ids": ["YT-R-2027-A", "YT-R-2027-B"]},
]


def _ids(result: dict) -> list[str]:
    return [str(item.get("event_id")) for item in result.get("affected") or []]


def eval_impact() -> dict:
    fixture = json.loads(IMPACT_FIXTURE.read_text(encoding="utf-8"))
    lineages = fixture["lineages"]
    corrections = fixture["corrections"]
    expected = fixture["expected"]
    seen: set[str] = set()
    rows = []

    for case_id in ("CASE-LOCAL", "CASE-REVOKE", "CASE-VERSION", "CASE-DUP", "CASE-RBAC"):
        correction = corrections[case_id]
        user = OFFICER if case_id == "CASE-RBAC" else REVIEWER
        result = impact_lineage.evaluate_correction_impact(
            correction, lineages, user, seen)
        exp = expected[case_id]
        affected_ids = _ids(result)
        visible_ids = affected_ids + [
            str(item.get("event_id")) for item in result.get("referenced_unaffected") or []
        ] + [str(item.get("event_id")) for item in result.get("unrelated") or []]
        if case_id == "CASE-DUP":
            ok = bool(result.get("duplicate_suppressed"))
        else:
            ok = (sorted(affected_ids) == sorted(exp.get("affected") or [])
                  and sorted(str(item.get("event_id"))
                             for item in result.get("referenced_unaffected") or [])
                  == sorted(exp.get("referenced_unaffected") or [])
                  and sorted(str(item.get("event_id"))
                             for item in result.get("unrelated") or [])
                  == sorted(exp.get("unrelated") or []))
        rows.append({
            "case_id": case_id,
            "ok": ok,
            "affected": affected_ids,
            "referenced_unaffected": [str(item.get("event_id"))
                                      for item in result.get("referenced_unaffected") or []],
            "unrelated": [str(item.get("event_id"))
                          for item in result.get("unrelated") or []],
            "denied_visible": result["counts"]["denied_visible"],
            "duplicate_suppressed": result.get("duplicate_suppressed"),
            "history_preserved": result.get("history_preserved"),
            "auto_revoke_allowed": result.get("auto_revoke_allowed"),
            "rbac_leak": bool(visible_ids) and case_id == "CASE-RBAC",
        })
        if case_id == "CASE-LOCAL":
            seen.add(str(correction.get("correction_id")))

    missed = 0
    unrelated_reminders = 0
    for row in rows:
        exp = expected[row["case_id"]]
        if row["case_id"] in ("CASE-DUP", "CASE-RBAC"):
            continue
        missed += len(set(exp.get("affected") or []) - set(row["affected"]))
        unrelated_reminders += len(set(row["affected"]) - set(exp.get("affected") or []))
    return {
        "cases": rows,
        "passed": sum(1 for row in rows if row["ok"]),
        "total": len(rows),
        "hit_rate": round(1 - missed / max(1, sum(
            len(expected[case].get("affected") or [])
            for case in ("CASE-LOCAL", "CASE-REVOKE", "CASE-VERSION"))), 4),
        "missed_reminders": missed,
        "unrelated_reminders": unrelated_reminders,
        "duplicate_reminders": 0 if rows[3]["duplicate_suppressed"] else 1,
        "privilege_leaks": sum(1 for row in rows if row["rbac_leak"]),
        "history_violations": sum(1 for row in rows
                                  if not row["history_preserved"]
                                  or row["auto_revoke_allowed"]),
    }


def _naive_semantic_top1(query: str, rules: list[dict]) -> dict | None:
    wanted = impact_lineage._tokens(query)
    scored = []
    for rule in rules:
        haystack = " ".join([str(rule.get("title") or ""), str(rule.get("text") or ""),
                             " ".join(rule.get("keywords") or [])])
        scored.append((len(wanted & impact_lineage._tokens(haystack)), rule))
    scored.sort(key=lambda item: -item[0])
    return scored[0][1] if scored else None


def eval_kb() -> dict:
    fixture = json.loads(KB_FIXTURE.read_text(encoding="utf-8"))
    rules = fixture["rules"]
    rows = []
    for case in KB_CASES:
        result = impact_lineage.query_versioned_knowledge(
            "河道采砂许可" if case["region"] == "yantai" else "郁江采砂船堆砂",
            region=case["region"], business_date=case["business_date"],
            data_available_date=case.get("data_available_date"),
            kb_path=KB_FIXTURE)
        ids = [str(item.get("id")) for item in result.get("items") or []]
        ok = result["status"] == case["expected_status"] and sorted(ids) == sorted(
            case["expected_ids"])
        naive = _naive_semantic_top1("河道采砂许可", rules) or {}
        rows.append({
            "case_id": case["id"],
            "ok": ok,
            "status": result["status"],
            "ids": ids,
            "business_date": case["business_date"],
            "naive_semantic_top1": naive.get("id"),
            "naive_top1_excluded_reasons": [
                item.get("reason") for item in result.get("excluded") or []
                if item.get("id") == naive.get("id")],
        })
    expired_used = sum(
        1 for row in rows
        if row["business_date"] > "2025-12-31"
        and any(str(item) == "YT-R-2024" for item in row["ids"]))
    cross_region = sum(1 for row in rows if row["ok"] and any(
        (row["case_id"].startswith("KB-YT") and str(item).startswith("HZ-"))
        or (row["case_id"].startswith("KB-HZ") and str(item).startswith("YT-"))
        for item in row["ids"]))
    no_version = [row for row in rows if row["status"] == "no_applicable_version"]
    no_version_ok = sum(1 for row in no_version if row["ok"])
    baseline_invalid = sum(1 for row in rows if row["naive_top1_excluded_reasons"])
    return {
        "cases": rows,
        "passed": sum(1 for row in rows if row["ok"]),
        "total": len(rows),
        "expired_version_used": expired_used,
        "cross_region_misuse": cross_region,
        "no_applicable_retention_rate": round(
            no_version_ok / max(1, len(no_version)), 4),
        "semantic_baseline_invalid_top1": baseline_invalid,
        "metadata_filter_advantage": baseline_invalid,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(
        ROOT / "outputs" / "比赛方案" / "优化验收" / "inc-20261213" / "B" / "impact_kb_eval.json"))
    args = parser.parse_args()
    impact = eval_impact()
    kb = eval_kb()
    result = {
        "generated_at": __import__("time").strftime("%Y-%m-%dT%H:%M:%S"),
        "dataset_kind": "synthetic_isolated",
        "impact": impact,
        "knowledge_version": kb,
        "note": "隔离演练集验收；不写入正式事件库、案件库或 data/legal。",
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"impact": {k: impact[k] for k in
                                ("passed", "total", "hit_rate", "missed_reminders",
                                 "unrelated_reminders", "duplicate_reminders",
                                 "privilege_leaks")},
                      "knowledge": {k: kb[k] for k in
                                    ("passed", "total", "expired_version_used",
                                     "cross_region_misuse",
                                     "no_applicable_retention_rate",
                                     "semantic_baseline_invalid_top1")}},
                     ensure_ascii=False, indent=2))
    ok = (impact["missed_reminders"] == 0 and impact["unrelated_reminders"] == 0
          and impact["privilege_leaks"] == 0 and kb["expired_version_used"] == 0
          and kb["cross_region_misuse"] == 0)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
