"""F07 云端证据整理：把探针 JSON 转成 trace/results/metrics/failures。

只读本地 JSON；不调用云端。输出不含完整端点、Token、AK/SK。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

INSTANCE = "agent-arts-5b4128… (旧应用 Runtime；v3-iso bb46d8b5 两次超时)"


def _load(path: Path) -> dict:
    raw = path.read_bytes()
    for encoding in ("utf-8", "utf-8-sig", "gbk"):
        try:
            return json.loads(raw.decode(encoding))
        except (UnicodeDecodeError, ValueError):
            continue
    raise SystemExit(f"无法解析 {path}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", required=True)
    ap.add_argument("--d01", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    out = Path(args.out)
    probe = _load(Path(args.probe))
    d01 = _load(Path(args.d01))

    results = []
    for row in probe.get("rows") or []:
        results.append({
            "id": row.get("id"),
            "question": row.get("question"),
            "instance": INSTANCE,
            "status_code": row.get("status_code"),
            "transport_ok": bool(row.get("transport_ok")),
            "execution_env": row.get("execution_env"),
            "business_status": row.get("business_status"),
            "reasons": row.get("business_reasons") or [],
            "tool_names": row.get("tools") or [],
            "tool_required": row.get("tool_required") or [],
            "arg_checks_status": (row.get("arg_checks") or {}).get("status"),
            "latency_ms": row.get("latency_ms"),
            "platform_latency_s": row.get("platform_latency_s"),
            "answer_head": (row.get("answer_preview") or "")[:240],
        })
    d01_result = {
        "id": "CLOUD-D01-IMPACT",
        "question": "这次哪些建议要重看？",
        "instance": INSTANCE,
        "status_code": d01.get("status_code"),
        "transport_ok": bool(d01.get("ok")),
        "execution_env": "agentarts_runtime",
        "business_status": "failed",
        "reasons": ["clarify_scope_missing：先追问更正编号/资料版本，未先确认批次范围"],
        "tool_names": d01.get("tools") or [],
        "tool_required": [],
        "arg_checks_status": "not_applicable",
        "latency_ms": d01.get("latency_ms"),
        "platform_latency_s": d01.get("platform_latency_s"),
        "answer_head": (d01.get("answer_head") or "")[:240],
    }
    results.append(d01_result)

    trace = [{
        "call_id": f"f07-{index:02d}",
        "sample_id": item["id"],
        "instance": INSTANCE,
        "host_digest": probe.get("target", {}).get("digest"),
        "status_code": item["status_code"],
        "transport_ok": item["transport_ok"],
        "execution_env": item["execution_env"],
        "tools": item["tool_names"],
        "tool_count": len(item["tool_names"]),
        "latency_ms": item["latency_ms"],
        "platform_latency_s": item["platform_latency_s"],
        "business_status": item["business_status"],
    } for index, item in enumerate(results, 1)]

    latencies = sorted(float(item["latency_ms"] or 0) for item in results)
    passed = sum(1 for item in results if item["business_status"] == "passed")
    failed = [item for item in results if item["business_status"] != "passed"]
    metrics = {
        "run_id": "fix-20261214-135336-f96cc8",
        "instance": INSTANCE,
        "instance_note": "不是 v3-iso 候选；v3-iso Runtime 两次超时，未获得回执",
        "mode": "strict_cloud_only",
        "calls": len(results),
        "transport_ok": sum(1 for item in results if item["transport_ok"]),
        "passed": passed,
        "failed": len(failed),
        "pass_rate": round(passed / len(results), 4),
        "p50_ms": latencies[len(latencies) // 2],
        "p95_ms": latencies[min(len(latencies) - 1, int(round(0.95 * (len(latencies) - 1))))],
        "max_ms": max(latencies),
        "tools_used": sorted({tool for item in results for tool in item["tool_names"]}),
        "published_instance": "not_deployed",
        "cost_cny": None,
        "cost_reason": "无单价与账单视图",
    }

    failures = [f"# F07 云端探针失败与限制（{INSTANCE}）", ""]
    for item in failed:
        failures.append(f"## {item['id']}")
        failures.append(f"- 状态：{item['business_status']}")
        failures.append(f"- 原因：{item['reasons']}")
        failures.append(f"- 工具：{item['tool_names']}")
        failures.append(f"- 回答：{item['answer_head'][:160]}")
        failures.append("")
    failures.extend([
        "## v3-iso 候选不可达",
        "- `agent-arts-bb46d8b5…` 30s/40s 两次超时，停止重试；未获得候选实例回执。",
        "- 本文件所有结果来自旧应用 Runtime，不能当作候选或发布实例成绩。",
        "",
        "## 发布实例",
        "- 未部署；无 Latest 调用证据。",
    ])

    out.mkdir(parents=True, exist_ok=True)
    with (out / "trace.jsonl").open("w", encoding="utf-8") as handle:
        for row in trace:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    with (out / "results.jsonl").open("w", encoding="utf-8") as handle:
        for row in results:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    (out / "metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    (out / "failures.md").write_text("\n".join(failures), encoding="utf-8")
    print(json.dumps({"calls": len(results), "passed": passed, "failed": len(failed),
                      "metrics": str(out / "metrics.json")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
