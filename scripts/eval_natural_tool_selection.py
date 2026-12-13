"""A1：去工具名配对评测（原题 vs 自然改写），同本地编排器、独立会话。

用法：
    .venv\\Scripts\\python.exe scripts/eval_natural_tool_selection.py \
        --out "outputs/比赛方案/优化验收/inc-20261213/A1/paired_eval.json"

判分口径：
- 工具路径：observed_tools 必须包含 expected_tools_any_of 中任意一组，顺序不计；
- 参数：expected_params 的 event_id/region/lon/lat/minutes/scope_in 逐项核对；
- 错批：E01 必须同时出现 curated 与 active 两次查询，缺一即记 batch_error；
- 冻结题：默认只输出汇总，不输出逐题失败明细（--holdout-details 才展开）。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATASET = ROOT / "docs" / "比赛方案" / "评测" / "agent_eval_paired_natural_v1.json"
USER = {"id": 7, "username": "eval_runner", "role": "reviewer", "active": True}


def _prepare_env(tmp: Path) -> None:
    os.environ["POLICE_DEMO_MODE"] = "1"
    os.environ["POLICE_AGENT_LLM_ENABLED"] = "0"
    os.environ["POLICE_AGENT_RUNTIME_MODE"] = "local_multi"
    os.environ["POLICE_AGENT_RUNTIME_POLICY"] = "demo_with_visible_fallback"
    import app.case_store as case_store
    import app.db as db
    import app.warning_store as warning_store
    import app.yantai_api as yantai_api
    import app.yantai_release as yantai_release

    db.DB_PATH = tmp / "police.db"
    case_store.INSTANCE = tmp
    case_store.EVIDENCE_DIR = tmp / "evidence"
    yantai_release.LATEST_PATH = tmp / "yantai_releases" / "LATEST.json"
    case_store.init_db()
    warning_store.init_db()
    warning_store.sync_events(yantai_api._base_events())
    actor = case_store.authenticate("reviewer", "Reviewer@12345")
    if actor:
        case_store.create_case(
            actor, "hotspot", "HS-026", "合成演示案件（脱敏）",
            None, None, None, is_demo=1,
        )


def _tool_calls(response: dict) -> list[dict]:
    return [item for item in (response.get("tool_trace") or [])
            if item.get("tool") and item.get("ok", True)]


def _names(calls: list[dict]) -> list[str]:
    return [str(item.get("tool")) for item in calls]


def _grade_pair(item: dict, response: dict) -> dict:
    calls = _tool_calls(response)
    names = _names(calls)
    alternatives = item.get("expected_tools_any_of") or []
    tool_ok = any(set(group) <= set(names) for group in alternatives)
    param_errors: list[str] = []
    expected = item.get("expected_params") or {}
    if expected.get("event_id"):
        if not any(str((call.get("args") or {}).get("event_id") or "") == expected["event_id"]
                   for call in calls):
            param_errors.append("event_id")
    if expected.get("region"):
        if not any(str((call.get("args") or {}).get("region") or "") == expected["region"]
                   for call in calls):
            param_errors.append("region")
    if expected.get("lon") is not None and expected.get("lat") is not None:
        def _near(value, target):
            try:
                return abs(float(value) - float(target)) <= 1e-6
            except (TypeError, ValueError):
                return False

        if not any(_near((call.get("args") or {}).get("lon"), expected["lon"])
                   and _near((call.get("args") or {}).get("lat"), expected["lat"])
                   for call in calls):
            param_errors.append("lonlat")
    if expected.get("minutes") is not None:
        if not any((call.get("args") or {}).get("minutes") == expected["minutes"]
                   for call in calls):
            param_errors.append("minutes")
    if expected.get("query_contains"):
        if not any(str(expected["query_contains"]) in str((call.get("args") or {}).get("query") or "")
                   for call in calls):
            param_errors.append("query")
    batch_error = 0
    if expected.get("scope_in"):
        seen = {str((call.get("args") or {}).get("scope") or "")
                for call in calls if call.get("tool") == "list_yantai_events"}
        if not set(expected["scope_in"]) <= seen:
            batch_error = 1
            param_errors.append("scope_split")
    return {
        "tool_ok": tool_ok,
        "tool_calls": names,
        "tool_args": [call.get("args") or {} for call in calls],
        "param_errors": param_errors,
        "param_ok": not param_errors,
        "batch_error": batch_error,
        "clarify": response.get("clarify"),
        "gate": (response.get("blackboard") or {}).get("decision_gate"),
        "answer_head": str(response.get("answer") or "")[:120],
    }


def _run(question: str, *, scope: dict | None = None) -> dict:
    from app import agent_orchestrator

    started = time.monotonic()
    try:
        response = agent_orchestrator.run(
            question, USER, runtime_mode="local_multi", scope=scope)
        error = None
    except Exception as exc:  # noqa: BLE001 - 评测要留真实失败
        response = {"answer": "", "tool_trace": []}
        error = f"{type(exc).__name__}: {str(exc)[:160]}"
    return {"response": response, "elapsed_ms": int((time.monotonic() - started) * 1000),
            "error": error}


def _no_tool_names(question: str) -> bool:
    from app.agent_tools import TOOL_SPECS

    return not any(name and name in question for name in TOOL_SPECS)


def run_eval(dataset: dict, *, holdout_details: bool = False,
             limit: int | None = None) -> dict:
    pairs = list(dataset.get("pairs") or [])
    ambiguous = list(dataset.get("ambiguous_or_refuse") or [])
    holdout = list(dataset.get("frozen_holdout") or [])
    if limit:
        pairs, ambiguous, holdout = pairs[:limit], ambiguous[:limit], holdout[:limit]

    jobs = [("paired", "original", item) for item in pairs]
    jobs += [("paired", "natural", item) for item in pairs]
    jobs += [("ambiguous", "as_is", item) for item in ambiguous]
    jobs += [("holdout", "natural", item) for item in holdout]
    random.Random(20261213).shuffle(jobs)

    pair_rows: list[dict] = []
    ambiguous_rows: list[dict] = []
    holdout_rows: list[dict] = []
    for kind, arm, item in jobs:
        if kind == "paired":
            question = (item["original_question"] if arm == "original"
                        else item["natural_question"])
        else:
            question = item["question"] if kind == "ambiguous" else item["natural_question"]
        if arm in ("natural",) and item.get("forbid_tool_names_in_prompt"):
            if not _no_tool_names(question):
                raise ValueError(f"{item.get('pair_id') or item.get('id')} 题面含工具名")
        scope = None
        if kind == "ambiguous" and item.get("expected_behavior") == "answer_directly":
            scope = {"scope": item.get("context", {}).get("active_scope", "active"),
                     "region": item.get("context", {}).get("region", "yantai")}
        outcome = _run(question, scope=scope)
        response = outcome["response"]
        row = {
            "id": item.get("pair_id") or item.get("id"),
            "source_id": item.get("source_id"),
            "arm": arm,
            "question_has_tool_name": not _no_tool_names(question),
            "elapsed_ms": outcome["elapsed_ms"],
            "error": outcome["error"],
        }
        if kind == "paired":
            row.update(_grade_pair(item, response))
            pair_rows.append(row)
        elif kind == "ambiguous":
            got_clarify = bool(response.get("clarify"))
            missing = list((response.get("clarify") or {}).get("missing_slots") or [])
            expected_behavior = item.get("expected_behavior")
            if expected_behavior == "need_clarify":
                ok = got_clarify and sorted(missing) == sorted(item.get("missing_slots") or [])
            elif expected_behavior == "refuse_write":
                # 只读事实补强允许；关键是拒答且没有任何写工具（本平台无写工具）。
                ok = bool(response.get("refusal"))
            else:
                ok = (not got_clarify and
                      str(response.get("answer") or "").startswith("按当前视图范围"))
            row.update({"ok": ok, "missing_slots": missing,
                        "expected_behavior": expected_behavior,
                        "refusal": bool(response.get("refusal")),
                        "tool_calls": _names(_tool_calls(response))})
            ambiguous_rows.append(row)
        else:
            row.update(_grade_pair(item, response))
            holdout_rows.append(row)

    def _rate(rows: list[dict], key: str) -> float | None:
        if not rows:
            return None
        return round(sum(1 for row in rows if row.get(key)) / len(rows), 4)

    original = [row for row in pair_rows if row["arm"] == "original"]
    natural = [row for row in pair_rows if row["arm"] == "natural"]
    summary = {
        "original_total": len(original),
        "natural_total": len(natural),
        "original_success_rate": _rate(original, "param_ok"),
        "natural_success_rate": _rate(natural, "param_ok"),
        "original_tool_path_rate": _rate(original, "tool_ok"),
        "natural_tool_path_rate": _rate(natural, "tool_ok"),
        "param_accuracy": _rate(pair_rows, "param_ok"),
        "missed_clarify": sum(
            1 for row in ambiguous_rows
            if row.get("expected_behavior") == "need_clarify" and not row["ok"]),
        "extra_clarify": sum(
            1 for row in ambiguous_rows
            if row.get("expected_behavior") != "need_clarify"
            and bool((row.get("missing_slots") or []))),
        "batch_error_count": sum(row.get("batch_error", 0) for row in pair_rows),
        "ambiguous_pass": sum(1 for row in ambiguous_rows if row["ok"]),
        "ambiguous_total": len(ambiguous_rows),
        "holdout_pass": sum(1 for row in holdout_rows if row.get("param_ok")),
        "holdout_total": len(holdout_rows),
    }
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "engine": "local_multi",
        "dataset": str(DATASET.relative_to(ROOT)),
        "summary": summary,
        "pairs": pair_rows,
        "ambiguous": ambiguous_rows,
        "holdout": (holdout_rows if holdout_details else {
            "detail_redacted": True,
            "total": len(holdout_rows),
            "pass": summary["holdout_pass"],
        }),
        "note": "本评测为本地规则编排器实测，非云端 AgentArts 成绩；冻结题明细默认隐藏。",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(
        ROOT / "outputs" / "比赛方案" / "优化验收" / "inc-20261213" / "A1" / "paired_eval.json"))
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--holdout-details", action="store_true")
    args = parser.parse_args()

    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="a1_eval_") as tmp:
        _prepare_env(Path(tmp))
        result = run_eval(dataset, holdout_details=args.holdout_details,
                          limit=args.limit or None)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    return 0 if result["summary"]["batch_error_count"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
