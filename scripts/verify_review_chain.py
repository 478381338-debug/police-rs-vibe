"""T07 8.3：复核链云端取证脚本（默认 dry-run，零网络）。

dry-run 只读本地 manifest 与夹具，输出计划调用数、费用上界与所需授权；
--execute 才对外发请求，且必须同时给出目标地址、服务令牌与显式授权标记。

产物（每个执行号一份，写入 <batch>/cloud_runs/<execution_id>/）：
run.json、tool_receipts.jsonl、trace_link.json、citations.json、decision.json，
有人工动作时另存 human_receipt.json。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DEFAULT_QUESTIONS = (
    "C01 澄清：这次哪些建议要重看？",
    "C02 更正影响：影像 X 第 2 版更正后，哪些建议需要重看？",
    "C07 主动停止：这条没有有效观测的线索，今天能安排外业吗？",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _http(method: str, url: str, *, token: str | None = None,
          body: dict | None = None, timeout: float = 60.0) -> tuple[int, dict]:
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode() or "{}")
        except ValueError:
            payload = {}
        return exc.code, payload


def dry_run(batch_dir: Path, args) -> dict:
    manifest_path = batch_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) \
        if manifest_path.exists() else {}
    fixture = ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213" / "02_更正回放输入.json"
    events = []
    if fixture.exists():
        events = [item["event_id"] for item in
                  json.loads(fixture.read_text(encoding="utf-8")).get("events") or []]
    planned = [
        {"case": "C01", "calls": 0, "reason": "澄清两轮只在业务端，不调用云端"},
        {"case": "C02", "calls": 1, "kind": "workflow", "events": events},
        {"case": "C07", "calls": 1, "kind": "workflow", "events": ["无有效观测样例"]},
    ]
    cloud_calls = sum(item["calls"] for item in planned)
    # 只给上界：按最贵模型单价与最大 token 估算，不使用历史账单当预测。
    max_tokens_per_call = int(os.getenv("POLICE_EVAL_MAX_TOKENS") or 8000)
    price_per_million = float(os.getenv("POLICE_EVAL_PRICE_PER_MILLION") or 30.0)
    cost_upper = cloud_calls * max_tokens_per_call / 1_000_000 * price_per_million * 2
    report = {
        "schema": "review-chain-cloud-plan.v1",
        "generated_at": _now(),
        "mode": "dry_run",
        "batch_key": manifest.get("batch_key"),
        "code_digest": (manifest.get("code") or {}).get("digest"),
        "workflow_configured": bool((manifest.get("cloud") or {})
                                    .get("workflow_url_configured")),
        "planned": planned,
        "cloud_calls": cloud_calls,
        "max_tokens_per_call": max_tokens_per_call,
        "price_per_million_assumed": price_per_million,
        "cost_upper_estimate": round(cost_upper, 4),
        "requires": {
            "explicit_authorization": "--execute --authorized",
            "target_base_url": args.base_url or None,
            "service_token_env": "POLICE_REVIEW_MCP_TOKEN 或 --token",
            "data_scope": {"region": args.region, "run_id": args.run_id,
                           "event_ids": args.event_ids},
        },
        "stop_rules": [
            "未绑定候选版本、授权无效、真实数据越界、预算不足 → 立即停止",
            "关联错误或连续两次同类超时 → 停止该轮外呼",
            "严格组 strict_cloud_only 失败不能由 demo_with_visible_fallback 抵消",
        ],
        "note": "dry-run 不发任何网络请求；本文件不是云端成功证据。",
    }
    out = batch_dir / "T07_cloud_plan.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"out": str(out), "cloud_calls": cloud_calls,
            "cost_upper_estimate": round(cost_upper, 4)}


def _save_run(batch_dir: Path, execution: dict) -> Path:
    run_dir = batch_dir / "cloud_runs" / str(execution.get("execution_id"))
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(
        json.dumps(execution, ensure_ascii=False, indent=2), encoding="utf-8")
    result = execution.get("result") or {}
    with (run_dir / "tool_receipts.jsonl").open("w", encoding="utf-8") as handle:
        for receipt in execution.get("receipts") or []:
            handle.write(json.dumps(receipt, ensure_ascii=False) + "\n")
    (run_dir / "trace_link.json").write_text(
        json.dumps(execution.get("observation_link") or {}, ensure_ascii=False,
                   indent=2), encoding="utf-8")
    (run_dir / "citations.json").write_text(
        json.dumps({"receipt_ids": result.get("receipt_ids") or [],
                    "snapshot_digest": result.get("snapshot_digest"),
                    "verification": result.get("verification") or {}},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "decision.json").write_text(
        json.dumps({"schema": "review-run.v1",
                    "change_id": result.get("change_id"),
                    "cards": result.get("cards") or [],
                    "suggested_action": result.get("suggested_action"),
                    "human_receipt": result.get("human_receipt")},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    return run_dir


def execute(batch_dir: Path, args) -> dict:
    if not args.base_url or not args.authorized:
        raise SystemExit("实调必须显式提供 --base-url 与 --authorized；默认 dry-run。")
    token = args.token or (os.getenv("POLICE_REVIEW_MCP_TOKEN") or "").strip()
    if not token:
        raise SystemExit("缺少服务令牌：设置 POLICE_REVIEW_MCP_TOKEN 或 --token。")
    event_ids = [item.strip() for item in (args.event_ids or "").split(",") if item.strip()]
    status, scope = _http("POST", args.base_url.rstrip("/") + "/api/agent/scope",
                          token=token, body={"region": args.region,
                                             "run_id": args.run_id,
                                             "event_ids": event_ids})
    if status != 200:
        raise SystemExit(f"范围签发失败：HTTP {status} {scope}")
    scope_ref = scope["scope_ref"]
    status, first = _http("POST", args.base_url.rstrip("/") + "/api/agent/dialog",
                          token=token, body={
                              "message": "这次哪些建议要重看？",
                              "execution_target": "review_workflow",
                              "scope_ref": scope_ref, "session_id": "verify-chain"})
    if status != 200:
        raise SystemExit(f"澄清首轮失败：HTTP {status} {first}")
    status, second = _http("POST", args.base_url.rstrip("/") + "/api/agent/dialog",
                           token=token, body={
                               "message": "选定 " + (args.change_id or "cx2"),
                               "draft_id": first.get("draft_id"),
                               "scope_ref": scope_ref,
                               "change_ref": args.change_id or "cx2",
                               "execution_target": "review_workflow",
                               "session_id": "verify-chain",
                               "flow_id": first.get("flow_id")})
    if status != 200 or not second.get("ready_to_run"):
        raise SystemExit(f"未能进入可执行状态：HTTP {status} {second}")
    status, queued = _http("POST", args.base_url.rstrip("/") + "/api/agent/review-runs",
                           token=token, body={
                               "execution_ref": second["execution_ref"],
                               "idempotency_key": args.idempotency_key})
    if status not in (200, 202):
        raise SystemExit(f"提交执行失败：HTTP {status} {queued}")
    execution_id = queued["execution_id"]
    deadline = time.time() + args.timeout_s
    execution: dict = {}
    while time.time() < deadline:
        status, execution = _http(
            "GET", args.base_url.rstrip("/") + f"/api/agent/review-runs/{execution_id}",
            token=token)
        if execution.get("state") in ("completed", "failed", "cancelled"):
            break
        time.sleep(1.0)
    if execution.get("state") != "completed":
        raise SystemExit(f"执行未完成：{execution.get('state')} {execution.get('error')}")
    status, observation = _http(
        "GET", args.base_url.rstrip("/") +
        f"/api/agent/review-runs/{execution_id}/observation", token=token)
    if status == 200:
        execution["observation_link"] = observation
    run_dir = _save_run(batch_dir, execution)
    return {"execution_id": execution_id, "run_dir": str(run_dir),
            "verification": (execution.get("result") or {}).get("verification")}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-dir", required=True)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--authorized", action="store_true")
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--token", default=None)
    parser.add_argument("--region", default="demo")
    parser.add_argument("--run-id", default="fixture-m1")
    parser.add_argument("--event-ids", default="A,B,C")
    parser.add_argument("--change-id", default="cx2")
    parser.add_argument("--idempotency-key", default="verify-chain-0001")
    parser.add_argument("--timeout-s", type=int, default=180)
    args = parser.parse_args()
    batch_dir = Path(args.batch_dir)
    result = execute(batch_dir, args) if args.execute else dry_run(batch_dir, args)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
