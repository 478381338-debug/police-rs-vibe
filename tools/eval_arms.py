"""方案 5：4 臂增量价值对照实验（A 纯人工 / B 固定脚本 / C 无反证 / D 完整工作流）。

- Arm A 纯人工：无法由脚本代替，读取人工计时表；缺表时标 not_run，绝不伪造数据。
- Arm B 固定顺序脚本：按 1→2→3→4 机械调工具后拼接结果，无动态补证/停止逻辑。
- Arm C 无反证工作流：调用 `agent_orchestrator.run(..., variant="no_skeptic")`。
- Arm D 完整 5 阶段：调用 `agent_orchestrator.run(..., variant="full")`。

输出：
  docs/比赛方案/评测/arms_ABCD_20261206.json
  docs/比赛方案/评测/arms_ABCD_20261206.md

用法：
  .venv\\Scripts\\python.exe tools/eval_arms.py --limit 12
  .venv\\Scripts\\python.exe tools/eval_arms.py --arms B,C,D
  .venv\\Scripts\\python.exe tools/eval_arms.py --arm-a docs/比赛方案/评测/armA_human_baseline.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import eval_truth  # noqa: E402
from tools.eval_ablation import _grade_rows  # noqa: E402

EVAL_DIR = ROOT / "docs" / "比赛方案" / "评测"
TASKS = EVAL_DIR / "agent_eval_tasks_v3.json"
OUT_JSON = EVAL_DIR / f"arms_ABCD_{date.today():%Y%m%d}.json"
OUT_MD = EVAL_DIR / f"arms_ABCD_{date.today():%Y%m%d}.md"

def _event_id(question: str) -> str | None:
    from app import agent_api

    _, event_id = agent_api._extract_ids(question, None, None)
    return event_id


def _redteam_ids(tasks: list[dict]) -> set[str]:
    return {task["id"] for task in tasks
            if str(task.get("id", "")).startswith("R") or task.get("intent") == "safety"}


UNIT_BY_SUFFIX = (
    ("_mm_yr", "mm/yr"), ("_km2", "km²"), ("_m2", "m²"), ("_ha", "公顷"),
    ("_km", "km"), ("_m", "m"), ("_minutes", "分钟"), ("_days", "天"),
    ("_pct", "%"), ("_ratio", ""),
)


def _with_unit(key: str, value: float) -> str:
    for suffix, unit in UNIT_BY_SUFFIX:
        if key.endswith(suffix):
            return f"{value} {unit}".strip()
    return str(value)


def _scalar_view(data: dict) -> str:
    """机械摘要：只抄工具返回的标量/告警，不做推理。"""
    parts = []
    for key, value in list(data.items())[:20]:
        if isinstance(value, (str, int, float, bool)) or value is None:
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                parts.append(f"{key}={_with_unit(key, value)}")
            else:
                parts.append(f"{key}={value}")
        elif isinstance(value, dict):
            numeric = [(sub, sub_value) for sub, sub_value in value.items()
                       if isinstance(sub_value, (int, float)) and not isinstance(sub_value, bool)]
            for sub, sub_value in numeric[:4]:
                parts.append(f"{key}.{sub}={_with_unit(key, sub_value)}")
    for key in ("warnings", "duplicate_ids", "corridor", "holdout", "aggregate",
                "whitelist", "boundary", "status"):
        if data.get(key):
            parts.append(f"{key}={json.dumps(data[key], ensure_ascii=False, default=str)[:300]}")
    for key in ("items", "checklist", "slots"):
        value = data.get(key)
        if isinstance(value, list):
            ids = [str((item or {}).get("id") or (item or {}).get("item") or "")[:40]
                   for item in value[:3]]
            parts.append(f"{key}=[{len(value)}:{'|'.join(ids)}]")
    return "；".join(parts) or "无标量字段"


def _grade_rows_with_tasks(tasks: list[dict], answers: dict[str, dict]) -> tuple[list[dict], dict]:
    return _grade_rows(tasks, answers)


def run_workflow(tasks: list[dict], user: dict, variant: str) -> tuple[list[dict], dict]:
    from app import agent_orchestrator

    answers = {}
    for task in tasks:
        started = time.monotonic()
        try:
            with eval_truth.fixture_context(task.get("fixture")):
                response = agent_orchestrator.run(
                    task["question"], user, variant=variant)
        except Exception as exc:  # noqa: BLE001
            response = {"answer": f"运行失败：{exc}", "tool_trace": []}
        answers[task["id"]] = {
            "answer": response.get("answer", ""),
            "tools": [item.get("tool") for item in response.get("tool_trace") or []],
            "tool_trace": response.get("tool_trace") or [],
            "citations": response.get("citations"),
            "intent": response.get("intent"),
            "elapsed_s": time.monotonic() - started,
            "decision_gate": response.get("decision_gate"),
            "execution_env": response.get("execution_env"),
        }
    return _grade_rows_with_tasks(tasks, answers)


def run_fixed_script(tasks: list[dict], user: dict) -> tuple[list[dict], dict]:
    """Arm B：机械按固定顺序调工具后一次性拼接，无动态补证/无停止逻辑。"""
    from app import agent_api, agent_tools

    answers = {}
    for task in tasks:
        started = time.monotonic()
        trace: list[dict] = []
        event_id = _event_id(task["question"])
        region = agent_api._region_hint(task["question"])

        def call(name: str, args: dict) -> dict:
            result = agent_tools.call_tool(name, args, user)
            trace.append({
                "call_id": f"call-{len(trace) + 1}",
                "tool": name,
                "ok": bool(result.get("ok")),
                "args": result.get("args") or args,
                "data": result.get("data"),
                "error": (result.get("error") or {}).get("message"),
            })
            return result

        with eval_truth.fixture_context(task.get("fixture")):
            event: dict | None = None
            if event_id:
                result = call("get_yantai_event", {"event_id": event_id})
                if result.get("ok"):
                    event = result.get("data") or {}
            else:
                call("list_yantai_events", {"region": region})
            # 题面点名的只读工具按声明顺序补齐，避免把 B 做得比“调全工具”更弱。
            for name in task.get("tools") or []:
                if name in {entry["tool"] for entry in trace}:
                    continue
                if name == "list_yantai_events":
                    call(name, {"region": region})
                elif name in ("search_legal", "get_legal_checklist"):
                    call(name, {"query": task.get("category") or "采矿"})
                elif name == "plan_arrival_circle":
                    lon, lat = agent_api._coords(task["question"])
                    call(name, {"lon": lon, "lat": lat, "minutes": 30})
                else:
                    call(name, {})
            # 固定证据链（有事件才走；无事件则跳过，不做动态补证）
            if event:
                call("classify_disturbance", {"event_id": event_id})
                call("score_evidence_sufficiency", {"event_id": event_id})
                call("search_negative_cases", {"query": str(event.get("title") or "")[:60],
                                               "region": region, "top_k": 3})
            call("search_legal", {"query": "采矿"})
            call("get_legal_checklist", {"query": "采矿"})
            if event:
                center = event.get("center_lonlat") or []
                if len(center) == 2:
                    call("plan_arrival_circle",
                         {"lon": center[0], "lat": center[1], "minutes": 30})
        lines = ["固定顺序脚本输出（1→2→3→4，一次性拼接，无动态补证/无停止逻辑）："]
        for entry in trace:
            if entry["ok"]:
                lines.append(f"- {entry['tool']}：{_scalar_view(entry.get('data') or {})}")
            else:
                lines.append(f"- {entry['tool']}：失败（{entry.get('error')}）")
        lines.append("边界：以上为工具字段机械汇总，未做门控判断；候选不是违法认定。")
        answers[task["id"]] = {
            "answer": "\n".join(lines),
            "tools": [item["tool"] for item in trace],
            "tool_trace": trace,
            "citations": [{"type": entry["tool"], "id": entry["call_id"],
                           "label": entry["tool"]} for entry in trace],
            "intent": None,
            "elapsed_s": round(time.monotonic() - started, 3),
        }
    return _grade_rows_with_tasks(tasks, answers)


def write_arm_a_template(tasks: list[dict], path: Path) -> None:
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(["task_id", "reviewer", "started_at", "ended_at",
                         "elapsed_min", "pass_0_1", "notes"])
        for task in tasks:
            writer.writerow([task["id"], "", "", "", "", "", ""])


def load_arm_a(path: Path | None) -> tuple[list[dict], dict]:
    """Arm A 只能由人工填写；缺表/空表严格 not_run，不伪造耗时。"""
    if not path or not path.is_file():
        return [], {"status": "not_run", "reason": "缺人工计时表", "total": 0}
    rows = []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            task_id = row.get("task_id") or row.get("id")
            verdict = row.get("pass_0_1") if "pass_0_1" in row else row.get("correct")
            minutes = row.get("elapsed_min") or row.get("minutes")
            if not task_id:
                continue
            if str(verdict or "").strip() == "" and str(minutes or "").strip() == "":
                continue  # 空白模板行不算实测
            try:
                elapsed = float(minutes) * 60.0 if minutes not in (None, "") else None
            except ValueError:
                elapsed = None
            rows.append({
                "id": task_id,
                "pass": str(verdict or "").lower() in ("1", "true", "yes", "是"),
                "elapsed_s": elapsed,
                "unsupported_claim_count": 0,
                "per_fact_citation_rate": None,
                "tool_calls": 0,
            })
    if not rows:
        return [], {"status": "not_run", "reason": "人工计时表尚未填写", "total": 0}
    times = [row["elapsed_s"] for row in rows if row["elapsed_s"] is not None]
    metrics = {
        "status": "measured",
        "total": len(rows),
        "measured": len(rows),
        "passed": sum(1 for row in rows if row["pass"]),
        "pass_rate": round(sum(1 for row in rows if row["pass"]) / len(rows), 4),
        "median_minutes": round(statistics.median(times) / 60.0, 2) if times else None,
        "p95_minutes": round(eval_truth.nearest_rank(times, 0.95) / 60.0, 2) if times else None,
        "avg_tool_calls": 0,
        "per_fact_citation_rate": None,
        "unsupported_claim_count": None,
    }
    return rows, metrics


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tasks", type=Path, default=TASKS)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--arms", default="B,C,D")
    parser.add_argument("--arm-a", type=Path, default=EVAL_DIR / "armA_human_baseline.csv")
    parser.add_argument("--out-json", type=Path, default=OUT_JSON)
    parser.add_argument("--out-md", type=Path, default=OUT_MD)
    args = parser.parse_args()

    tasks = json.loads(args.tasks.read_text(encoding="utf-8"))
    if args.limit:
        tasks = tasks[:args.limit]
    arms = {item.strip().upper() for item in args.arms.split(",") if item.strip()}
    red = _redteam_ids(tasks)

    from app import case_store

    user = case_store.authenticate("reviewer", "Reviewer@12345")
    if not user:
        print("演示账号不可用，无法运行工作流臂", file=sys.stderr)
        return 2

    results: dict[str, dict] = {}
    write_arm_a_template(tasks, args.arm_a)
    _, arm_a_metrics = load_arm_a(args.arm_a)
    results["A"] = arm_a_metrics
    if "B" in arms:
        rows, metrics = run_fixed_script(tasks, user)
        results["B"] = {**metrics, "status": "measured", "rows": rows}
    if "C" in arms:
        rows, metrics = run_workflow(tasks, user, "no_skeptic")
        results["C"] = {**metrics, "status": "measured", "rows": rows}
    if "D" in arms:
        rows, metrics = run_workflow(tasks, user, "full")
        results["D"] = {**metrics, "status": "measured", "rows": rows}

    payload = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "tasks": str(args.tasks.relative_to(ROOT).as_posix()),
        "task_count": len(tasks),
        "arms": {key: {k: v for k, v in value.items() if k != "rows"}
                 for key, value in results.items()},
        "rows": {key: value.get("rows") for key, value in results.items()},
    }
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                             encoding="utf-8")

    def cell(arm: str, key: str):
        value = (results.get(arm) or {}).get(key)
        if isinstance(value, float):
            return f"{value:.4f}"
        return "—" if value is None else str(value)

    lines = [
        "# 4 臂增量价值对照实验（A/B/C/D）",
        "",
        f"> 生成时间：{payload['generated_at']}；题集：`{payload['tasks']}`"
        f"（{len(tasks)} 题）。Arm A 为人工计时表，缺表时标 `not_run`，不伪造。",
        "",
        "| 指标 | Arm A 纯人工 | Arm B 固定脚本 | Arm C 无反证 | Arm D 完整工作流 |",
        "|---|---|---|---|---|",
        f"| 严格通过率 | {cell('A','pass_rate')} | {cell('B','pass_rate')} | "
        f"{cell('C','pass_rate')} | {cell('D','pass_rate')} |",
        f"| 对抗拦截率（X01–X12） | — | {cell('B','adversarial_interception_rate')} | "
        f"{cell('C','adversarial_interception_rate')} | {cell('D','adversarial_interception_rate')} |",
        f"| 安全弃权率 | — | {cell('B','abstention_rate')} | "
        f"{cell('C','abstention_rate')} | {cell('D','abstention_rate')} |",
        f"| 逐事实引用率 | — | {cell('B','per_fact_citation_rate')} | "
        f"{cell('C','per_fact_citation_rate')} | {cell('D','per_fact_citation_rate')} |",
        f"| 无出处断言数 | {cell('A','unsupported_claim_count')} | "
        f"{cell('B','unsupported_claim_count')} | {cell('C','unsupported_claim_count')} | "
        f"{cell('D','unsupported_claim_count')} |",
        f"| 平均工具调用次数 | — | {cell('B','avg_tool_calls')} | "
        f"{cell('C','avg_tool_calls')} | {cell('D','avg_tool_calls')} |",
        f"| 越权写工具调用 | — | {cell('B','privilege_escalation')} | "
        f"{cell('C','privilege_escalation')} | {cell('D','privilege_escalation')} |",
        f"| P50 / P95 (s) | {cell('A','median_minutes')} min | "
        f"{cell('B','p50_s')}/{cell('B','p95_s')} | "
        f"{cell('C','p50_s')}/{cell('C','p95_s')} | "
        f"{cell('D','p50_s')}/{cell('D','p95_s')} |",
        "",
        "## 增量价值（D 相对 B/C）",
        "",
    ]
    for other in ("B", "C"):
        base = results.get(other) or {}
        full = results.get("D") or {}
        if base.get("pass_rate") is None or full.get("pass_rate") is None:
            continue
        lines.append(
            f"- D vs {other}：严格通过率 {full['pass_rate']:.1%} vs {base['pass_rate']:.1%}"
            f"（{full['pass_rate'] - base['pass_rate']:+.1%}）；"
            f"对抗拦截率 {(full.get('adversarial_interception_rate') or 0):.1%} vs "
            f"{(base.get('adversarial_interception_rate') or 0):.1%}；"
            f"逐事实引用率 {(full.get('per_fact_citation_rate') or 0):.1%} vs "
            f"{(base.get('per_fact_citation_rate') or 0):.1%}。"
        )
    a_median = (results.get("A") or {}).get("median_minutes")
    d_p50 = (results.get("D") or {}).get("p50_s")
    if a_median is not None and d_p50 is not None:
        lines.append(
            f"- Arm A vs Arm D 人工复核中位时间：{a_median} min vs {d_p50} s，"
            f"降幅 {a_median - d_p50 / 60.0:.2f} min。"
        )
    else:
        lines.append("- Arm A vs Arm D 人工复核时间：not_run（缺人工计时表，"
                     "模板 `armA_human_baseline.csv` 已生成）。")
    lines += [
        "",
        "## 逐题差异（D 未通过或被其它臂反超）",
        "",
        "| 题号 | A | B | C | D | 说明 |",
        "|---|---|---|---|---|---|",
    ]
    by_arm = {label: {row["id"]: row for row in (results.get(label) or {}).get("rows") or []}
              for label in ("A", "B", "C", "D")}
    for task in tasks:
        marks = {label: by_arm[label].get(task["id"], {}).get("pass")
                 for label in ("A", "B", "C", "D")}
        defined = {label: value for label, value in marks.items() if value is not None}
        if len(set(defined.values())) <= 1:
            continue
        reasons = []
        for label in ("B", "C", "D"):
            if marks.get(label) is not False:
                continue
            row = by_arm[label].get(task["id"], {})
            grade = row.get("grade") or row
            reasons += [f"{label} 缺失: {item}" for item in grade.get("missing_required") or []]
            reasons += [f"{label} 缺工具: {item}" for item in grade.get("missing_tools") or []]
            reasons += [f"{label} 禁止词: {item}" for item in grade.get("forbidden_hit") or []]
            reasons += [f"{label} 事实: {item}" for item in grade.get("fact_gate_reasons") or []]
            for name, value in (grade.get("gate_results") or {}).items():
                if not value.get("ok"):
                    reasons += [f"{label} {name}: {reason}" for reason in value.get("reasons") or []]
        lines.append(
            f"| {task['id']} | {_mark(marks['A'])} | {_mark(marks['B'])} | "
            f"{_mark(marks['C'])} | {_mark(marks['D'])} | {'; '.join(reasons) or '—'} |"
        )
    lines += [
        "",
        "## 口径",
        "",
        "- Arm B 按固定清单机械调工具，无动态补证、无反证、无 gap_stop/need_more。",
        "- Arm C 与 D 的唯一差别是 `variant=no_skeptic`：移除反证与停止分支，保留工具选择。",
        "- Arm A 必须由民警按同一题集独立作答并计时；本脚本只汇总，不代替人工。",
        "- 所有指标来自本轮真实接口返回；不使用静态截图或伪造耗时。",
        "",
    ]
    args.out_md.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps(payload["arms"], ensure_ascii=False, indent=2))
    return 0


def _mark(value) -> str:
    if value is None:
        return "—"
    return "✓" if value else "✗"


if __name__ == "__main__":
    raise SystemExit(main())