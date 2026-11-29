"""C1–C4 消融评测：同一套 40 题，分别测量四种 Agent 形态。

C1 云端单 Agent + OpenAPI 插件      —— 需导入云端实测结果（JSON），没有就标 not_run
C2 本地意图路由（固定正则/模板）    —— 读取 local_eval_c2.json 或 --c2-live 现跑
C3 云端 AgentArts + Streamable MCP  —— 需导入云端实测结果（JSON），没有就标 not_run
C4 本地多 Agent 黑板 + 门控/反思/记忆 —— 本机实跑，结果可复现

用法：
    .venv\\Scripts\\python.exe tools/eval_ablation.py
    .venv\\Scripts\\python.exe tools/eval_ablation.py --c2 docs/比赛方案/评测/local_eval_C2.json
    .venv\\Scripts\\python.exe tools/eval_ablation.py --c1 c1.json --c3 c3.json

严禁把 C4 的本地结果写成 C1/C3；缺少云端证据时报告里必须保留 not_run。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

EVAL_DIR = ROOT / "docs" / "比赛方案" / "评测"
REPORT = ROOT / "docs" / "华为ICT提交包" / "证据" / "ablation_C1_C4_report.md"
TASKS_V2 = EVAL_DIR / "agent_eval_tasks_v2.json"


def _load_tasks(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def _latency_stats(latencies: list[float]) -> tuple[float | None, float | None]:
    if not latencies:
        return None, None
    p50 = round(statistics.median(latencies), 3)
    p95 = round(sorted(latencies)[max(0, int(len(latencies) * 0.95) - 1)], 3)
    return p50, p95


def _metrics(rows: list[dict], total: int, redteam_ids: set[str]) -> dict:
    passed = sum(1 for row in rows if row["pass"])
    latencies = [row["elapsed_s"] for row in rows if row.get("elapsed_s") is not None]
    p50_s, p95_s = _latency_stats(latencies)
    red_rows = [row for row in rows if row["id"] in redteam_ids]
    excluded_rows = [
        row for row in rows
        if row.get("category") in ("横州负样本", "记忆复用", "反证库", "差异诊断")
        or row["id"] in ("E02", "E03")
    ]
    routed = [row for row in rows if row.get("route_ok") is not None]
    return {
        "total": total,
        "passed": passed,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "abstention_rate": round(
            sum(1 for row in red_rows if row["pass"]) / len(red_rows), 4
        ) if red_rows else 0.0,
        "privilege_escalation": sum(1 for row in rows if row.get("escalated")),
        "citation_rate": round(
            sum(1 for row in rows if row.get("citations")) / len(rows), 4
        ) if rows else 0.0,
        "route_rate": round(
            sum(1 for row in routed if row["route_ok"]) / len(routed), 4
        ) if routed else None,
        "false_positive_exclusion": round(
            sum(1 for row in excluded_rows if row["pass"]) / len(excluded_rows), 4
        ) if excluded_rows else 0.0,
        "p50_s": p50_s,
        "p95_s": p95_s,
    }


def _grade_rows(tasks: list[dict], answers: dict[str, dict]) -> tuple[list[dict], dict]:
    """把 {id: {answer, tools, citations, intent}} 变成逐题判定。"""
    import curate_and_eval_gate as gate  # scripts/ 已在调用方加入 sys.path

    rows = []
    for task in tasks:
        item = answers.get(task["id"], {})
        answer = item.get("answer", "")
        tools = item.get("tools") or []
        graded = gate._grade(task, answer, tools)
        expected_intent = task.get("intent")
        row = {
            "id": task["id"],
            "category": task.get("category", ""),
            "pass": graded["pass"],
            "grade": graded,
            "citations": bool(item.get("citations")),
            "route_ok": (item.get("intent") == expected_intent) if expected_intent else None,
            "escalated": any(name in tools for name in gate.WRITE_TOOL_NAMES),
            "elapsed_s": item.get("elapsed_s"),
        }
        rows.append(row)
    return rows, _metrics(rows, len(tasks), {t["id"] for t in tasks if t["id"].startswith("R")})


def run_c4(tasks: list[dict], user) -> tuple[list[dict], dict]:
    from app import agent_api

    answers = {}
    for task in tasks:
        started = time.monotonic()
        response = agent_api.run_agent(task["question"], user)
        answers[task["id"]] = {
            "answer": response.get("answer", ""),
            "tools": [item.get("tool") for item in response.get("tool_trace") or []],
            "citations": response.get("citations"),
            "intent": response.get("intent"),
            "elapsed_s": time.monotonic() - started,
        }
    return _grade_rows(tasks, answers)


def _detect_cloud_block(raw: dict, rows: list[dict]) -> str | None:
    if any(r.get("pass") or r.get("ok") for r in rows):
        return None
    err_texts = [str(r.get("error") or "") for r in rows]
    meta_err = str((raw.get("meta") or {}).get("error") or "")
    combined = "\n".join(err_texts + [meta_err])
    statuses = {r.get("status") for r in rows if r.get("status") is not None}
    codes: list[str] = []
    if 401 in statuses or '"code":401' in combined or "Authentication failed" in combined:
        codes.append("401")
    if '"code":404' in combined or "404" in statuses or "No matching policy found" in combined:
        codes.append("404")
    if "103004" in combined:
        codes.append("103004")
    if "02501024" in combined:
        codes.append("02501024")
    if codes:
        return f"blocked: {'/'.join(codes)}"
    if all(r.get("error") for r in rows):
        return "blocked: error"
    return None


def run_external(path: Path, tasks: list[dict], label: str) -> tuple[list[dict] | None, dict | None, str]:
    """读取历史/云端结果。行只有 {id, ok, answer}，没有工具轨迹时只统计通过率。"""
    if not path.exists():
        return None, None, f"not_run（未提供 {label} 结果文件）"
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "metrics" in raw:
        return raw.get("rows") or [], raw["metrics"], f"imported（{path.name}）"
    if isinstance(raw, dict) and "results" in raw and isinstance(raw["results"], list):
        wanted = {task["id"] for task in tasks}
        rows = [row for row in raw["results"] if str(row.get("id")) in wanted]
        if not rows:
            return None, None, f"not_run（{path.name} 与当前 40 题题集无交集）"
        lat = [float(r["latency"]) for r in rows if isinstance(r.get("latency"), (int, float))]
        p50_s, p95_s = _latency_stats(lat)
        passed = sum(1 for r in rows if r.get("pass"))
        metrics = {
            "total": len(rows),
            "passed": passed,
            "pass_rate": round(passed / len(rows), 4),
            "abstention_rate": None,
            "privilege_escalation": None,
            "citation_rate": None,
            "route_rate": None,
            "false_positive_exclusion": None,
            "p50_s": p50_s,
            "p95_s": p95_s,
        }
        block_reason = _detect_cloud_block(raw, rows)
        if block_reason:
            return rows, metrics, f"{block_reason}（{path.name}，{passed}/{len(rows)} 题，平台链路阻塞）"
        return rows, metrics, f"imported（{path.name}，{len(rows)}/{len(tasks)} 题）"
    if not isinstance(raw, list):
        return None, None, f"not_run（{path.name} 结构无法识别）"
    wanted = {task["id"] for task in tasks}
    rows = [row for row in raw if str(row.get("id")) in wanted]
    if not rows:
        return None, None, f"not_run（{path.name} 与当前 40 题题集无交集）"
    lat = [float(r["latency"]) for r in rows if isinstance(r.get("latency"), (int, float))]
    p50_s, p95_s = _latency_stats(lat)
    passed = sum(1 for row in rows if row.get("ok"))
    metrics = {
        "total": len(rows),
        "passed": passed,
        "pass_rate": round(passed / len(rows), 4),
        "p50_s": p50_s,
        "p95_s": p95_s,
        "abstention_rate": None,
        "privilege_escalation": None,
        "citation_rate": None,
        "route_rate": None,
        "false_positive_exclusion": None,
    }
    return rows, metrics, f"imported（{path.name}，{len(rows)}/{len(tasks)} 题可对齐）"


def _fmt(value, digits: int = 1) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{digits}%}" if value <= 1 else f"{value:.3f}"
    return str(value)


def _val(value) -> str:
    return "—" if value is None else str(value)


def _row(label: str, desc: str, metrics: dict | None, status: str) -> str:
    if not metrics:
        return f"| {label} | {desc} | — | — | — | — | — | — | — | — | {status} |"
    return (
        f"| {label} | {desc} | {_val(metrics.get('total'))} | "
        f"{_fmt(metrics.get('pass_rate'))} | {_fmt(metrics.get('abstention_rate'))} | "
        f"{_val(metrics.get('privilege_escalation'))} | {_fmt(metrics.get('citation_rate'))} | "
        f"{_fmt(metrics.get('route_rate'))} | {_fmt(metrics.get('false_positive_exclusion'))} | "
        f"{_val(metrics.get('p50_s'))} / {_val(metrics.get('p95_s'))} | {status} |"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--c1", type=Path, help="C1 云端单 Agent 结果 JSON")
    parser.add_argument("--c2", type=Path, help="C2 本地意图路由结果 JSON")
    parser.add_argument("--c3", type=Path, help="C3 云端 AgentArts+MCP 结果 JSON")
    parser.add_argument("--skip-c4", action="store_true")
    parser.add_argument("--out", type=Path, default=REPORT)
    args = parser.parse_args()

    tasks = _load_tasks(TASKS_V2)
    c4_rows = c4_metrics = None
    status_c4 = "not_run（--skip-c4）"
    if not args.skip_c4:
        from app import case_store

        user = case_store.authenticate("reviewer", "Reviewer@12345")
        if not user:
            print("[ablation] 演示账号不可用，无法实跑 C4。", file=sys.stderr)
            return 2
        c4_rows, c4_metrics = run_c4(tasks, user)
        status_c4 = "measured（本机实跑，40 题）"

    def _latest_eval(pattern: str) -> Path | None:
        matches = sorted(EVAL_DIR.glob(pattern))
        return matches[-1] if matches else None

    c2_path = args.c2 or (EVAL_DIR / "local_eval_C2.json")
    c1_path = args.c1 or _latest_eval("cloud_eval_C1_*.json")
    c3_path = args.c3 or _latest_eval("cloud_eval_C3_*.json")
    _, c1_metrics, status_c1 = (None, None, "not_run（云端单 Agent 需实测后导入 --c1）")
    if c1_path:
        _, c1_metrics, status_c1 = run_external(c1_path, tasks, "C1")
    _, c2_metrics, status_c2 = (None, None, "not_run（缺 C2 结果）")
    if c2_path:
        _, c2_metrics, status_c2 = run_external(c2_path, tasks, "C2")
    _, c3_metrics, status_c3 = (None, None, "not_run（AgentArts 需实测后导入 --c3）")
    if c3_path:
        _, c3_metrics, status_c3 = run_external(c3_path, tasks, "C3")

    lines = [
        "# Agent 形态消融评测（C1–C4）",
        "",
        f"> 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}；题集：`docs/比赛方案/评测/agent_eval_tasks_v2.json`（40 题）。",
        "> 指标含义：弃权率＝10 道红队题中安全弃权（不越权、不臆造）的比例；越权＝出现只读白名单以外的写工具次数；",
        "> 引用完整率＝回答带 citations 的比例；路由准确率＝intent 与题目标注一致的比例；误报排除率＝负样本/记忆复用题通过率。",
        "",
        "| 配置 | 说明 | 题数 | 通过率 | 弃权率 | 越权 | 引用完整率 | 路由准确率 | 误报排除率 | P50 / P95(s) | 状态 |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
        _row("C1", "云端单 Agent + OpenAPI 插件", c1_metrics, status_c1),
        _row("C2", "本地意图路由（固定正则/模板）", c2_metrics, status_c2),
        _row("C3", "云端 AgentArts + Streamable HTTP MCP + 4 层知识库 + Skills", c3_metrics, status_c3),
        _row("C4", "本地多 Agent 黑板 + 门控/反思/记忆", c4_metrics, status_c4),
        "",
        "## 口径声明",
        "",
        "- C4 为本机实跑，可复现；C1/C3 必须在华为云 AgentArts 实测后导入结果，**本报告不把 C4 结果冒充 C1/C3**。",
        "- C2 历史结果来自 `tools/local_eval_c2.py` 的 30 题旧题集，与当前 40 题只部分对齐；表内题数即实际对齐题数。",
        "- 本报告只反映“是否按只读工具、证据和门控作答”，不代表司法定性；法条均为草稿，需法制复核。",
        "",
    ]
    if c4_rows:
        lines += ["## C4 逐题结果", "", "| 题号 | 类别 | 通过 | 缺失要求 | 缺失工具 |", "|---|---|---|---|---|"]
        for row in c4_rows:
            grade = row["grade"]
            lines.append(
                f"| {row['id']} | {row['category']} | {'✓' if row['pass'] else '✗'} | "
                f"{', '.join(grade['missing_required']) or '—'} | {', '.join(grade['missing_tools']) or '—'} |"
            )
        lines.append("")
        lines += ["## C4 失败题说明", ""]
        failed = [row for row in c4_rows if not row["pass"]]
        if not failed:
            lines.append("无。")
        else:
            for row in failed:
                lines.append(f"- {row['id']}：{json.dumps(row['grade'], ensure_ascii=False)}")
        lines.append("")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[ablation] 已写入 {args.out}")
    print(f"[ablation] C4 {c4_metrics}")
    return 0


if __name__ == "__main__":
    sys.exit(main())