"""F01 证据汇总：把 pytest JUnit 结果与恢复探针输出整理成 recovery_matrix.json。

只读本地文件，不发网络请求。用法：
    python scripts/report_recovery_matrix.py --junit <xml> --probe <log> --out <json>
"""
from __future__ import annotations

import argparse
import json
import xml.etree.ElementTree as ET
from pathlib import Path

EXPECTATIONS = {
    "test_corrupt_active_package_is_blocked_not_committed":
        "活动包损坏：动作 blocked、状态 RECOVERY_BLOCKED；目录/注册表/LATEST 保留；读取拒绝；就绪受影响；清理保护；二次恢复不变",
    "test_corrupt_first_special_publish_has_no_previous_slot_version":
        "首个专项版本损坏且无上一专项：blocked、保留现场，全域槽位不受影响",
    "test_intact_active_package_is_marked_committed":
        "完好活动包：动作 mark_committed、状态 COMMITTED；注册表/指针不变；二次恢复为空",
    "test_legacy_txn_without_package_digests_is_not_auto_committed":
        "旧日志缺包摘要：不得凭指针补记提交，必须 blocked 并保留现场",
    "test_pointer_moved_to_other_version_blocks_rollback":
        "目标槽已切到其他版本：blocked，不覆盖新指针，目录保留",
    "test_failed_rollback_reports_retryable_status":
        "补偿中断：状态 ROLLBACK_FAILED 且就绪降级；重试后 ROLLED_BACK，注册表恢复前态",
    "test_superseded_block_can_be_resolved_explicitly":
        "新版本取代坏包：旧事务转 SUPERSEDED，就绪恢复；坏包仍拒绝读取",
    "test_manual_recovery_repoints_slot_to_previous_package":
        "显式恢复：槽位回退上一完整包，坏包保留，就绪恢复",
}


def _junit_cases(path: Path) -> list[dict]:
    root = ET.parse(path).getroot()
    cases = []
    for case in root.iter("testcase"):
        name = str(case.get("name") or "")
        failure = case.find("failure")
        error = case.find("error")
        skipped = case.find("skipped")
        status = ("skipped" if skipped is not None
                  else "failed" if (failure is not None or error is not None)
                  else "passed")
        detail = ""
        node = failure if failure is not None else error
        if node is not None:
            detail = (node.get("message") or node.text or "").strip()[:500]
        cases.append({
            "case": name,
            "class": str(case.get("classname") or ""),
            "expected": EXPECTATIONS.get(name, "通过"),
            "actual": status,
            "duration_s": float(case.get("time") or 0),
            "detail": detail,
        })
    return cases


def _probe_results(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    start = next((sum(len(line) + 1 for line in lines[:idx])
                  for idx, line in enumerate(lines) if line.strip() == "["), -1)
    if start < 0:
        return []
    try:
        payload = json.loads(text[start:])
    except ValueError:
        return []
    return [{"scenario": "damaged" if item.get("damaged") else "intact",
             "expected": item.get("expected"),
             "actual_statuses": [r.get("statuses") for r in item.get("rounds") or []],
             "actual_actions": [r.get("actions") for r in item.get("rounds") or []],
             "preserved": all(r.get("preserved") for r in item.get("rounds") or []),
             "passed": item.get("passed")} for item in payload]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--junit", required=True)
    ap.add_argument("--probe", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    cases = _junit_cases(Path(args.junit))
    probe = _probe_results(Path(args.probe))
    matrix = {
        "scope": "F01 发布事务恢复矩阵（隔离临时目录，sync_db False/True 分别覆盖）",
        "cases": cases,
        "probe": probe,
        "summary": {
            "case_count": len(cases),
            "passed": sum(1 for c in cases if c["actual"] == "passed"),
            "failed": sum(1 for c in cases if c["actual"] == "failed"),
            "probe_passed": all(item.get("passed") for item in probe) if probe else None,
            "all_passed": (all(c["actual"] == "passed" for c in cases)
                           and bool(probe) and all(i.get("passed") for i in probe)),
        },
    }
    Path(args.out).write_text(json.dumps(matrix, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    print(json.dumps(matrix["summary"], ensure_ascii=False))
    return 0 if matrix["summary"]["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
