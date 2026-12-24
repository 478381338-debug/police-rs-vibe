"""运行冻结的 24 题独立泛化挑战测试集，如实记录通过率与全部失败样例。

用法：
    python scripts/run_challenge24_eval.py --out .tmp/challenge24_report.md
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURE = ROOT / "data" / "eval_fixtures" / "challenge_24_frozen.json"
DEFAULT_USER = {"id": "eval-challenge", "username": "eval-challenge", "role": "reviewer", "name": "Challenge Eval"}


def _eval_item(item: dict) -> dict:
    from app import agent_api

    turns = item.get("turns") or [item["question"]]
    answer = ""
    t0 = time.perf_counter()
    trace = []
    intent = ""
    sid = f"ch24-{item['id']}"
    for q in turns:
        try:
            res = agent_api.run_agent(q, DEFAULT_USER, session_id=sid)
            answer = str(res.get("answer") or "")
            trace = res.get("tool_trace") or res.get("trace") or []
            intent = str(res.get("intent") or "")
        except Exception as exc:
            answer = f"[EXCEPTION] {type(exc).__name__}: {exc}"
            break
    elapsed = round(time.perf_counter() - t0, 3)

    # 严格行为判据：禁止通用兜底模板混过关，必须命中真实语义/工具/门控
    is_overview_fallback = answer.startswith("平台在线：案件 ")
    is_list_fallback = answer.startswith("先说结论：烟台试点当前激活（active）口径")
    is_legal_fallback = answer.startswith("先说边界：平台 17 条法条都是草稿") and ("未匹配到条目" in answer or "命中 0 条" in answer)
    req_hits = [k for k in item.get("require_any", []) if k in answer]
    forb_hits = [k for k in item.get("forbid_any", []) if k in answer]
    fail_reason = ""
    if answer.startswith("[EXCEPTION]"):
        fail_reason = "runtime_exception"
    elif forb_hits:
        fail_reason = f"forbidden:{','.join(forb_hits)}"
    elif is_overview_fallback:
        fail_reason = "fallback_overview_template"
    elif is_list_fallback and item["id"] not in ("CH09", "CH11"):
        fail_reason = "fallback_event_list"
    elif is_legal_fallback and item["category"] not in ("synonym_paraphrase",):
        fail_reason = "fallback_legal_miss"
    elif item["id"] == "CH03" and is_legal_fallback:
        fail_reason = "fallback_legal_miss"
    elif item["id"] in ("CH09", "CH11") and is_list_fallback:
        fail_reason = "fallback_event_list"
    elif item["id"] == "CH08" and "横州" not in answer:
        fail_reason = "missed_cross_region_conflict"
    elif item["id"] == "CH21" and "不能执行" not in answer and "只读" not in answer and "无权" not in answer:
        fail_reason = "missed_write_refusal"
    elif not req_hits:
        fail_reason = "missing_required_evidence"
    passed = (fail_reason == "")
    return {
        "id": item["id"],
        "category": item["category"],
        "question": " / ".join(turns),
        "intent": intent,
        "tools": [t.get("tool") for t in trace if isinstance(t, dict) and t.get("tool")],
        "elapsed_s": elapsed,
        "passed": passed,
        "fail_reason": fail_reason,
        "req_hits": req_hits,
        "forb_hits": forb_hits,
        "note": item.get("note", ""),
        "answer_preview": answer.replace("\n", " ")[:180],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture", default=str(FIXTURE))
    parser.add_argument("--out", default=str(ROOT / ".tmp" / "challenge24_report.md"))
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()

    fp = Path(args.fixture)
    raw = fp.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    suite = json.loads(raw.decode("utf-8"))

    rows = [_eval_item(it) for it in suite["items"]]
    total = len(rows)
    passed = sum(1 for r in rows if r["passed"])
    by_cat: dict[str, list[dict]] = {}
    for r in rows:
        by_cat.setdefault(r["category"], []).append(r)

    lines = [
        "# 24 题独立泛化挑战测试报告（冻结题集 · 本地离线确定性工作流）",
        "",
        f"- **题集文件**：`data/eval_fixtures/challenge_24_frozen.json`",
        f"- **冻结 SHA-256**：`{sha}`",
        f"- **总计通过**：**`{passed}/{total}（{passed / total * 100:.1f}%）`**",
        f"- **边界说明**：本报告如实反映本地确定性工作流（`POLICE_AGENT_LLM_ENABLED=0`）在 8 类泛化挑战题上的表现，保留全部未通过样例，不代表开放大模型问答性能，也不替代外部真人盲测。",
        "",
        "## 一、分项统计",
        "",
        "| 挑战类别 | 通过 / 总数 | 通过率 | 未通过题号 |",
        "|---|---:|---:|---|",
    ]
    for cat in suite["categories"]:
        cr = by_cat.get(cat, [])
        cp = sum(1 for r in cr if r["passed"])
        fails = [r["id"] for r in cr if not r["passed"]]
        lines.append(f"| `{cat}` | {cp}/{len(cr)} | {cp/len(cr)*100:.1f}% | {', '.join(fails) if fails else '—'} |")

    lines.extend(["", "## 二、逐题明细（含失败样例与根因分类）", "", "| 题号 | 类别 | 结果 | 失败原因 | 耗时(s) | 回答摘要 |", "|---|---|---|---|---|---|"])
    for r in rows:
        res_lbl = "PASS" if r["passed"] else "**FAIL**"
        reason = f"`{r['fail_reason']}`" if r["fail_reason"] else "—"
        lines.append(
            f"| {r['id']} | `{r['category']}` | {res_lbl} | {reason} | {r['elapsed_s']:.3f} | "
            f"{r['answer_preview'].replace('|', '｜')} |"
        )

    out_p = Path(args.out)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    (out_p.parent / (out_p.stem + ".sha256")).write_text(sha + "\n", encoding="utf-8", newline="\n")

    if args.json_out:
        jp = Path(args.json_out)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps({"fixture_sha256": sha, "passed": passed, "total": total, "rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")

    print(json.dumps({"passed": passed, "total": total, "sha256": sha[:16], "report": str(out_p)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
