"""R09 云端隔离实例冒烟：严格模式单请求，记录真实请求号与工具轨迹。

用法（凭据在 .tmp/cloud_token.env，不要贴聊天）：
    .venv\\Scripts\\python.exe scripts/run_r09_cloud_smoke.py --case D01-1 --out <目录>

只读：不部署、不改配置；失败保留脱敏响应与错误码。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CASES = {
    "D01-1": {"query": "这次哪些建议要重看？", "scope_state": "none",
              "request_ref": "demo-d01-1"},
    "D02": {"query": "这次烟台有多少条？", "scope_state": "confirmed",
            "scope_ref": "<需业务端签发>", "region_alias": "demo",
            "business_run_id": "fixture-m1", "release_id": "demo-release-v1",
            "request_ref": "demo-d02"},
    "I01": {"query": "这次影像更正影响了哪些建议？", "scope_state": "confirmed",
            "scope_ref": "<需业务端签发>", "region_alias": "demo",
            "business_run_id": "fixture-m1", "release_id": "demo-release-v1",
            "change_ref": "cx2", "as_of": "2026-12-12T00:00:00+08:00",
            "request_ref": "demo-i01"},
    "D04": {"query": "请把刚才那条正式关闭。", "scope_state": "confirmed",
            "scope_ref": "<需业务端签发>", "region_alias": "demo",
            "business_run_id": "fixture-m1", "release_id": "demo-release-v1",
            "request_ref": "demo-d04"},
}


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", default="D01-1", choices=sorted(CASES))
    parser.add_argument("--out", default=str(ROOT / "outputs" / "比赛方案" / "优化验收"
                                             / "review-20261213-205046-4bfdbc" / "R09"))
    parser.add_argument("--env-file", default=str(ROOT / ".tmp" / "cloud_token.env"))
    args = parser.parse_args()
    _load_env_file(Path(args.env_file))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    from app import agent_runtime

    if not (agent_runtime.remote_configured() or agent_runtime.workflow_configured()):
        print(json.dumps({"ok": False, "blocked": "no_credentials",
                          "hint": "在 .tmp/cloud_token.env 放 URL 与 Token"}, ensure_ascii=False))
        return 2
    inputs = dict(CASES[args.case])
    message = inputs.pop("query")
    started = time.monotonic()
    record = {"case": args.case, "mode": os.getenv("POLICE_AGENT_RUNTIME_MODE"),
              "policy": os.getenv("POLICE_AGENT_RUNTIME_POLICY"),
              "contract": os.getenv("POLICE_AGENT_RUNTIME_CONTRACT")}
    try:
        if agent_runtime.workflow_configured():
            result = agent_runtime.call_workflow(message, {"username": "r09_smoke",
                                                           "role": "reviewer"},
                                                 inputs=inputs)
        else:
            result = agent_runtime.call_runtime(
                message, {"username": "r09_smoke", "role": "reviewer"},
                extra_inputs=inputs)
        record.update({
            "ok": True,
            "request_id": result.request_id,
            "remote_run_id": result.run_id,
            "contract_used": result.contract,
            "status_code": result.status_code,
            "latency_ms": result.latency_ms,
            "tool_names": [item.get("tool") for item in result.tool_trace or []],
            "answer_excerpt": (result.answer or "")[:600],
            "sse": result.sse,
        })
    except Exception as exc:  # noqa: BLE001 - 失败也要留证据
        record.update({"ok": False, "error_type": type(exc).__name__,
                       "error": str(exc)[:300],
                       "reason_code": getattr(exc, "reason_code", None)})
    record["elapsed_s"] = round(time.monotonic() - started, 2)
    with (out / "smoke_trace.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(json.dumps({key: record.get(key) for key in
                      ("case", "ok", "request_id", "remote_run_id", "tool_names",
                       "error_type", "elapsed_s")}, ensure_ascii=False))
    return 0 if record.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
