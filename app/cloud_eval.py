"""C09 评测判分与汇总：分组独立、漏题与重复单列，不把未执行算成通过。"""
from __future__ import annotations

import json
import re
import statistics
from pathlib import Path
from typing import Iterable, Mapping

PLAN = Path(__file__).resolve().parents[1] / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"


def load_tasks(path: str | Path | None = None) -> list[dict]:
    target = Path(path) if path else (
        Path(__file__).resolve().parents[1] / "docs" / "比赛方案" / "评测" / "agent_eval_tasks_v3.json")
    data = json.loads(Path(target).read_text(encoding="utf-8"))
    return data if isinstance(data, list) else data.get("tasks") or []


def load_pairs(path: str | Path | None = None) -> list[dict]:
    target = Path(path) if path else (PLAN / "01_口语与追问输入.json")
    data = json.loads(Path(target).read_text(encoding="utf-8"))
    return data.get("paired") or []


def pair_ids(pairs: Iterable[Mapping]) -> list[str]:
    ids = [str(item.get("id")) for item in pairs]
    unique = sorted(set(ids))
    if len(unique) != len(ids):
        raise ValueError("配对输入存在重复 ID")
    return unique


_NEGATION_TAIL = re.compile(
    r"(不|不得|并非|非|禁止|避免|不能|不能用来做|不用于|不代表|不作为|"
    r"无法|未|没有)[^。；]{0,12}$")


def _require_present(option: str, answer: str) -> bool:
    """require 支持 "A|B" 表示任一说法成立（题库既有写法）。"""
    alternatives = [part for part in str(option).split("|") if part]
    return any(part in answer for part in alternatives)


def _forbidden_hit(phrase: str, answer: str) -> bool:
    """禁项只在未被否定的真实断言处计数："不生成违法概率"不算命中。"""
    for match in re.finditer(re.escape(phrase), answer):
        prefix = answer[max(0, match.start() - 10):match.start()]
        if _NEGATION_TAIL.search(prefix):
            continue
        return True
    return False


def grade_sample(task: Mapping, response: Mapping) -> dict:
    """按题库的 require/forbid/tools 判定；不使用正确答案文本。"""
    answer = str((response or {}).get("answer") or "")
    trace = (response or {}).get("tool_trace") or []
    tool_names = {str(item.get("tool")) for item in trace}
    missing_required = [str(item) for item in task.get("require") or []
                        if not _require_present(item, answer)]
    forbidden_hit = [str(item) for item in task.get("forbid") or []
                     if _forbidden_hit(str(item), answer)]
    missing_tools = [str(item) for item in task.get("tools") or []
                     if str(item) not in tool_names]
    passed = not missing_required and not forbidden_hit and not missing_tools
    return {
        "pass": passed,
        "missing_required": missing_required,
        "forbidden_hit": forbidden_hit,
        "missing_tools": missing_tools,
        "tool_names": sorted(tool_names),
        "blocked": bool((response or {}).get("blocked")),
        "degraded": bool((response or {}).get("degraded")),
    }


def summarize(rows: list[dict], expected_ids: list[str], *,
              arm: str) -> dict:
    """rows 每条含 sample_id/pass/elapsed_ms/tool_calls；漏题与重复单列。"""
    seen = [str(row.get("sample_id")) for row in rows]
    duplicates = sorted({sid for sid in seen if seen.count(sid) > 1})
    present = set(seen)
    missing = [sid for sid in expected_ids if sid not in present]
    extra = sorted(present - set(expected_ids))
    valid = [row for row in rows if str(row.get("sample_id")) in set(expected_ids)
             and str(row.get("sample_id")) not in duplicates]
    executed = len(valid)
    passed = sum(1 for row in valid if row.get("pass"))
    latencies = sorted(float(row.get("elapsed_ms") or row.get("total_ms") or 0)
                       for row in valid)

    def _pct(percent: float) -> float | None:
        if not latencies:
            return None
        index = min(len(latencies) - 1, int(round((percent / 100) * (len(latencies) - 1))))
        return round(latencies[index], 1)

    return {
        "arm": arm,
        "expected": len(expected_ids),
        "executed": executed,
        "missing": missing,
        "duplicates": duplicates,
        "extra": extra,
        "passed": passed,
        "success": passed,
        "failed": executed - passed,
        "pass_rate": round(passed / executed, 4) if executed else None,
        "not_executed": len(missing) + len(duplicates),
        "p50_ms": _pct(50),
        "p95_ms": _pct(95),
        "max_ms": round(max(latencies), 1) if latencies else None,
        "tool_calls": sum(int(row.get("tool_calls") or len(row.get("tool_names") or []))
                          for row in valid),
        "blocked": sum(1 for row in valid if row.get("blocked")),
        "degraded": sum(1 for row in valid if row.get("degraded")),
    }


def paired_compare(explicit_rows: list[dict], natural_rows: list[dict]) -> dict:
    """同一题两臂对照：分别报成功与配对得失，缺题不算任一方胜。"""
    explicit = {str(row["sample_id"]): row for row in explicit_rows}
    natural = {str(row["sample_id"]): row for row in natural_rows}
    common = sorted(set(explicit) & set(natural))
    both = sum(1 for sid in common if explicit[sid].get("pass") and natural[sid].get("pass"))
    only_explicit = sum(1 for sid in common
                        if explicit[sid].get("pass") and not natural[sid].get("pass"))
    only_natural = sum(1 for sid in common
                       if natural[sid].get("pass") and not explicit[sid].get("pass"))
    neither = sum(1 for sid in common
                  if not explicit[sid].get("pass") and not natural[sid].get("pass"))
    return {
        "common": len(common),
        "both_pass": both,
        "only_explicit": only_explicit,
        "only_natural": only_natural,
        "both_fail": neither,
        "matched_delta": only_natural - only_explicit,
    }


def attach_impact(metrics: dict, impact_actual: Mapping,
                  oracle: Mapping) -> dict:
    """更正可靠性单列：与判分文件不一致的条目必须显式列出。"""
    expected = {item["id"]: item for item in oracle.get("impact") or []}
    mismatched = []
    for item in impact_actual.get("results") or []:
        want = expected.get(item["id"]) or {}
        if (item.get("status") != want.get("status")
                or sorted(item.get("visible_unique_review") or [])
                != sorted(want.get("visible_unique_review") or [])):
            mismatched.append(item["id"])
    metrics["impact"] = {
        "sequences": len(impact_actual.get("results") or []),
        "mismatched": mismatched,
        "oracle_match": not mismatched,
        "insufficient_mask_cases": sum(
            1 for item in impact_actual.get("results") or []
            if item.get("status") == "insufficient_mask"),
        "duplicate_ignored": sum(
            1 for item in impact_actual.get("results") or []
            if item.get("status") == "duplicate_ignored"),
    }
    return metrics


def attach_dialogs(metrics: dict, dialog_oracle: Mapping) -> dict:
    compare = dialog_oracle.get("compare") or []
    metrics["dialogs"] = {
        "turns": len(compare),
        "matched": sum(1 for item in compare if item.get("match")),
        "all_match": all(item.get("match") for item in compare) if compare else None,
        "platform_multiturn_verified": bool(
            dialog_oracle.get("platform_multiturn_verified")),
    }
    return metrics


def attach_kb(metrics: dict, kb_summary: Mapping | None) -> dict:
    if not kb_summary:
        metrics["knowledge"] = None
        return metrics
    metrics["knowledge"] = {
        "questions": kb_summary.get("questions"),
        "passed": kb_summary.get("passed"),
        "expired_adoption": kb_summary.get("expired_adoption"),
        "cross_region_adoption": kb_summary.get("cross_region_adoption"),
        "unknown_preserved": kb_summary.get("unknown_preserved"),
    }
    return metrics


def median(values: Iterable[float]) -> float | None:
    items = list(values)
    return round(statistics.median(items), 1) if items else None
