"""C09 口语配对对照试验（本地引擎两臂）。

用法：
    .venv\\Scripts\\python.exe scripts/run_cloud_review_eval.py --out <目录>

两臂：原题（含指定工具名）与口语改写（01 文件），同一授权快照、同一临时库。
云端不可用时只跑本地引擎，并在 metrics 里标 cloud_cells=not_run。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

POINT = "120.10,37.20"
USER = {"id": 7, "username": "eval_runner", "role": "reviewer", "active": True}


def _prepare_env(tmp: Path) -> None:
    os.environ["POLICE_DEMO_MODE"] = "1"
    os.environ["POLICE_AGENT_LLM_ENABLED"] = "0"
    os.environ["POLICE_AGENT_RUNTIME_MODE"] = "local_multi"
    os.environ["POLICE_AGENT_RUNTIME_POLICY"] = "demo_with_visible_fallback"
    import app.db as db
    import app.case_store as case_store
    import app.yantai_release as yantai_release

    db.DB_PATH = tmp / "police.db"
    case_store.INSTANCE = tmp
    case_store.EVIDENCE_DIR = tmp / "evidence"
    yantai_release.LATEST_PATH = tmp / "yantai_releases" / "LATEST.json"


def _run(task: dict, question: str, *, arm: str) -> dict:
    from app import agent_orchestrator, agent_tools, eval_scoring

    started = time.monotonic()
    try:
        response = agent_orchestrator.run(question, USER, runtime_mode="local_multi")
        error = None
    except Exception as exc:  # noqa: BLE001 - 失败也要留记录
        response = {"answer": "", "tool_trace": []}
        error = f"{type(exc).__name__}: {str(exc)[:160]}"
    elapsed = int((time.monotonic() - started) * 1000)
    trace = response.get("tool_trace") or []
    base = {
        "sample_id": task.get("id"),
        "arm": arm,
        "input_digest": hashlib.sha256(question.encode("utf-8")).hexdigest()[:16],
        "release_id": response.get("release_id"),
        "runtime_version": "local_multi",
        "model_version": "rules",
        "kb_version": None,
        "request_id": response.get("request_id"),
        "execution_env": response.get("execution_env"),
        "actual_runtime": response.get("degraded_reason_code") or "local_multi",
        "remote_attempted": bool(response.get("remote_attempted")),
        "fallback_reason": response.get("degraded_reason_code"),
        "tool_names": sorted({str(item.get("tool")) for item in trace}),
        "clarify_turns": 1 if response.get("clarify") else 0,
        "first_verified_ms": None,
        "total_ms": elapsed,
        "token_usage": None,
        "cost": None,
        "reviewer_grade": None,
        "error_code": error,
        "answer": (response.get("answer") or "")[:4000],
        "answer_chars": len(response.get("answer") or ""),
        "clarify": response.get("clarify"),
        "scope": response.get("scope"),
        "tool_trace": trace,
    }
    scored = eval_scoring.score(base, task,
                                tool_catalog=list(agent_tools.TOOL_SPECS))
    row = {key: value for key, value in base.items() if key != "tool_trace"}
    row.update({
        "arg_checks": scored["arg_checks"],
        "expected_action": scored["expected_action"],
        "action_ok": scored["action_ok"],
        "transport_ok": scored["transport_ok"],
        "tool_ok": scored["tool_ok"],
        "tool_reason": scored["tool_reason"],
        "scope_ok": scored["scope_ok"],
        "facts_ok": scored["facts_ok"],
        "answer_ok": scored["answer_ok"],
        "business_status": scored["business_status"],
        "status_reasons": scored["reasons"],
        "required_tools": scored["required_tools"],
        "pass": scored["business_status"] == "passed",
        "grade": scored["grade"],
    })
    return row


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(ROOT / "outputs" / "比赛方案" / "优化验收"
                                             / "cloud-20261213-192308" / "C09"))
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--seed", type=int, default=20261213,
                        help="任务顺序随机种子；写入 protocol.json")
    parser.add_argument("--protocol", default="",
                        help="可选：协议输出路径，默认 <out>/protocol.json")
    parser.add_argument("--reuse-responses", action="store_true",
                        help="不重新运行，直接从 responses.jsonl 判分")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    tmp = Path(tempfile.mkdtemp(prefix="cloud-eval-"))
    _prepare_env(tmp)
    from app import case_store, cloud_eval, eval_scoring, warning_store, yantai_api

    case_store.init_db()
    warning_store.init_db()
    warning_store.sync_events(yantai_api._base_events())
    # E11/E12 需要脱敏演示案件：临时库内建一例，不使用真实案卷。
    actor = case_store.authenticate("reviewer", "Reviewer@12345")
    if actor:
        case_store.create_case(actor, "hotspot", "HS-026",
                               "合成演示案件（脱敏）", None, None, None, is_demo=1)

    # 冻结到达圈/天气/地形回执：两臂读同一份，避免两次网络/缓存状态不同。
    from app import agent_tools

    point = [float(value) for value in POINT.split(",")]
    frozen = {}
    for name, kwargs in (
            ("plan_arrival_circle", {"lon": point[0], "lat": point[1], "minutes": 30}),
            ("get_weather_window", {"lon": point[0], "lat": point[1]}),
            ("get_terrain_context", {"lon": point[0], "lat": point[1]})):
        original = agent_tools.TOOL_SPECS[name]["fn"]
        try:
            frozen[name] = original(**kwargs)
        except Exception as exc:  # noqa: BLE001 - 冻结失败保留原工具
            frozen[name] = {"error": str(exc)[:200]}
            continue
        agent_tools.TOOL_SPECS[name]["fn"] = (
            lambda _name=name, **_ignored: frozen[_name])
    (out / "frozen_receipts.json").write_text(
        json.dumps(frozen, ensure_ascii=False, indent=2), encoding="utf-8")

    tasks = {item["id"]: item for item in cloud_eval.load_tasks()}
    pairs = cloud_eval.load_pairs()
    ids = cloud_eval.pair_ids(pairs)
    if args.limit:
        ids = ids[:args.limit]

    bank_path = ROOT / "docs" / "比赛方案" / "评测" / "agent_eval_tasks_v3.json"
    pairs_path = (ROOT / "docs" / "比赛方案"
                  / "华为云AgentArts业务增强实施方案_20261213" / "01_口语与追问输入.json")
    jobs = []
    for item in pairs:
        if item["id"] not in ids:
            continue
        task = tasks.get(item["id"]) or {"id": item["id"]}
        original = str(task.get("question") or item.get("query") or "")
        rewritten = str(item.get("query") or "")
        original = original.replace("{{point}}", POINT)
        rewritten = rewritten.replace("{{point}}", POINT)
        jobs.append({"sample_id": item["id"], "arm": "explicit_tool", "question": original})
        jobs.append({"sample_id": item["id"], "arm": "natural_query", "question": rewritten})
    random.Random(args.seed).shuffle(jobs)

    def _sha(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    protocol = {
        "schema": "paired-eval-protocol-v1",
        "bank_sha256": _sha(bank_path),
        "pairs_sha256": _sha(pairs_path),
        "n_pairs": len(ids),
        "sample_ids": ids,
        "point": POINT,
        "seed": args.seed,
        "order": [{"sample_id": job["sample_id"], "arm": job["arm"]} for job in jobs],
        "scoring": "app/cloud_eval.py::grade_sample（tools/require/forbid 只用于判分，不发给模型）",
        "scoring_version": "app/eval_scoring.py v1（transport/tool/arg/scope/facts/answer 分层）",
        "model_version": "rules",
        "tool_arg_rules": sorted(eval_scoring.ARG_RULES),
        "holdout_plan": "data/eval_fixtures/holdout_challenge_v1.json（补充挑战集，独立盲测待验）",
        "runtime": "local_multi",
        "independent_sessions": True,
        "frozen_inputs": ["docs/比赛方案/评测/agent_eval_tasks_v3.json",
                          "01_口语与追问输入.json", "临时只读快照"],
        "failure_policy": "受控异常写入 error_code；缺样本单列，不计通过",
        "frozen_receipts": ["plan_arrival_circle", "get_weather_window",
                            "get_terrain_context"],
        "dynamic_samples": {"ids": ["E10", "E19", "E20"],
                            "rule": "题库旧数值不作为唯一答案；两臂以同一显式回执为参照，数值不一致才计缺失"},
    }
    protocol_path = Path(args.protocol) if args.protocol else (out / "protocol.json")
    protocol_path.write_text(json.dumps(protocol, ensure_ascii=False, indent=2),
                             encoding="utf-8")

    responses_path = out / "responses.jsonl"
    rows: list[dict] = []
    if args.reuse_responses and responses_path.exists():
        rows = [json.loads(line) for line in responses_path.read_text(encoding="utf-8").splitlines()
                if line.strip()]
    else:
        with responses_path.open("w", encoding="utf-8", newline="\n") as handle:
            for job in jobs:
                task = tasks.get(job["sample_id"]) or {"id": job["sample_id"]}
                row = _run(task, job["question"], arm=job["arm"])
                rows.append(row)
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                handle.flush()
                print(json.dumps({"id": row["sample_id"], "arm": job["arm"],
                                  "pass": row["pass"], "ms": row["total_ms"],
                                  "err": row["error_code"]},
                                 ensure_ascii=False), flush=True)
    rows.sort(key=lambda row: (str(row["sample_id"]), str(row["arm"])))

    # E10/E19/E20 的数值随授权点位与回执快照变化：两臂以同一显式回执为参照，
    # 不把题库里的旧点位数值当唯一正确答案。
    dynamic_ids = {"E10", "E19", "E20"}
    reference = {row["sample_id"]: row for row in rows if row["arm"] == "explicit_tool"}
    for row in rows:
        if row["sample_id"] not in dynamic_ids:
            continue
        ref = reference.get(row["sample_id"]) or {}
        ref_answer = str(ref.get("answer") or "")
        missing = []
        for item in row["grade"].get("missing_required") or []:
            tokens = [token for token in str(item).split("|") if token]
            numeric = [token for token in tokens if token.replace(".", "", 1).isdigit()]
            other = [token for token in tokens if token not in numeric]
            if numeric:
                answer = str(row.get("answer") or "")
                if answer and any(token in answer for token in numeric):
                    continue
                if any(token in ref_answer for token in numeric):
                    missing.append(item)  # 与同轮显式回执不一致
                continue  # 题库旧数值且参照也没有：不计缺失
            if other and not any(token in str(row.get("answer") or "") for token in other):
                missing.append(item)
        row["grade"]["missing_required"] = missing
        row["grade"]["pass"] = not missing and not row["grade"].get("forbidden_hit")             and not row["grade"].get("missing_tools")
        row["pass"] = row["grade"]["pass"]
        if row["pass"] and row.get("business_status") in ("failed", "unverified"):
            row["business_status"] = "passed"
            row["status_reasons"] = []
        elif not row["pass"] and row.get("business_status") == "passed":
            row["business_status"] = "failed"
            row["status_reasons"] = ["dynamic_reference_mismatch"]
    explicit = [row for row in rows if row["arm"] == "explicit_tool"]
    natural = [row for row in rows if row["arm"] == "natural_query"]
    metrics = {
        "schema": "cloud-eval-v2",
        "runtime": "local_multi (rules)",
        "cloud_cells": "not_run",
        "cloud_reason": "无 IAM Token；云端 57 题沿用既有记录，不并入本轮新增对照",
        "pairs": len(ids),
        "order_seed": args.seed,
        "order_source": str(protocol_path),
        "scoring_version": "app/eval_scoring.py v1",
        "arms": {
            "explicit_tool": {
                **cloud_eval.summarize(explicit, ids, arm="explicit_tool"),
                "structured": eval_scoring.summarize_group(
                    explicit, ids, group="explicit_tool"),
            },
            "natural_query": {
                **cloud_eval.summarize(natural, ids, arm="natural_query"),
                "structured": eval_scoring.summarize_group(
                    natural, ids, group="natural_query"),
            },
        },
        "paired": cloud_eval.paired_compare(explicit, natural),
        "heldout_rewrites": {
            "count": 0,
            "reason": "本脚本不生成留出题；见 F04/holdout_summary.json（补充挑战集，独立盲测待验）",
        },
        "cloud_blocked": True,
    }
    base = out.parent
    impact_actual = json.loads((base / "C02" / "impact_actual.json").read_text(encoding="utf-8")) \
        if (base / "C02" / "impact_actual.json").exists() else {"results": []}
    oracle = json.loads((ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"
                         / "03_仅供评分_禁止入模.json").read_text(encoding="utf-8"))
    cloud_eval.attach_impact(metrics, impact_actual, oracle)
    if (base / "C04" / "dialog_oracle.json").exists():
        cloud_eval.attach_dialogs(metrics, json.loads(
            (base / "C04" / "dialog_oracle.json").read_text(encoding="utf-8")))
    if (base / "C05" / "kb_summary.json").exists():
        cloud_eval.attach_kb(metrics, json.loads(
            (base / "C05" / "kb_summary.json").read_text(encoding="utf-8")))
    metrics["gate"] = {
        "fixed_cases_pass": bool(metrics["impact"].get("oracle_match"))
        and bool((metrics.get("dialogs") or {}).get("all_match")),
        "business_gain_claimed": False,
        "note": "本地两臂只证明交互可用与口径一致；业务增益需云端+人工对照，当前不宣称优于人工。",
    }

    (out / "paired_results.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8")
    (out / "metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    failures = [row for row in rows if not row["pass"]]
    lines = ["# C09 失败样例（本地两臂）", ""]
    if not failures:
        lines.append("本轮没有失败样例。")
    for row in failures:
        lines.append(f"## {row['sample_id']} · {row['arm']}")
        lines.append(f"- 缺失必需项：{row['grade'].get('missing_required')}")
        lines.append(f"- 命中禁项：{row['grade'].get('forbidden_hit')}")
        lines.append(f"- 缺少工具：{row['grade'].get('missing_tools')}")
        lines.append(f"- 实际工具：{row.get('tool_names')}")
        if row.get("error_code"):
            lines.append(f"- 错误：{row['error_code']}")
        lines.append("")
    (out / "failures.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({"rows": len(rows), "out": str(out),
                      "explicit": metrics["arms"]["explicit_tool"]["pass_rate"],
                      "natural": metrics["arms"]["natural_query"]["pass_rate"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
