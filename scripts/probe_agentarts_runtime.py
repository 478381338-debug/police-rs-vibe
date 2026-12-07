"""AgentArts Runtime 契约探针：确认 Endpoint、鉴权头与请求/响应字段。

用法（有 IAM Token 时）：
    set POLICE_AGENT_RUNTIME_MODE=agentarts_primary
    set POLICE_AGENT_RUNTIME_URL=https://<gateway>/runtimes/<name>/invocations?endpoint=Latest
    set POLICE_AGENT_RUNTIME_AUTH=iam
    set POLICE_AGENT_RUNTIME_TOKEN=<IAM X-Auth-Token>
    .venv\\Scripts\\python.exe scripts/probe_agentarts_runtime.py --question "YT-E-2026-001 现在是什么状态？"

只读探测：不写平台、不改配置；结果写到 outputs/比赛方案/方案4_运行时探针/。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import agent_runtime  # noqa: E402

USER = {"id": 0, "username": "runtime_probe", "role": "reviewer", "active": True}
OUT = ROOT / "outputs" / "比赛方案" / "方案4_运行时探针"


def main() -> int:
    parser = argparse.ArgumentParser(description="AgentArts Runtime 契约探针")
    parser.add_argument("--question", default="YT-E-2026-001 现在是什么状态？只使用工具事实。")
    parser.add_argument("--contract", default="", choices=["", *agent_runtime.CONTRACT_CHOICES],
                        help="留空按 auto 依次尝试 messages/inputs/query")
    parser.add_argument("--timeout", type=float, default=0.0, help="覆盖 POLICE_AGENT_RUNTIME_TIMEOUT")
    args = parser.parse_args()

    if args.contract:
        os.environ["POLICE_AGENT_RUNTIME_CONTRACT"] = args.contract
    if args.timeout:
        os.environ["POLICE_AGENT_RUNTIME_TIMEOUT"] = str(args.timeout)
    os.environ["POLICE_AGENT_RUNTIME_MODE"] = "agentarts_primary"

    report = {
        "ran_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "execution_env": agent_runtime.EXEC_RUNTIME,
        "runtime_mode": agent_runtime.runtime_mode(),
        "runtime_policy": agent_runtime.runtime_policy(),
        "contract_requested": agent_runtime.runtime_contract(),
        "timeout_s": agent_runtime.runtime_timeout_s(),
        "url_configured": bool((os.getenv("POLICE_AGENT_RUNTIME_URL") or "").strip()),
        "auth_type": None,
        "ok": False,
        "error": None,
        "result": None,
    }
    try:
        report["auth_type"] = agent_runtime.runtime_auth_type()
        result = agent_runtime.call_runtime(args.question, USER)
        report["ok"] = True
        report["result"] = {
            "contract": result.contract,
            "status_code": result.status_code,
            "run_id": result.run_id,
            "session_id": result.session_id,
            "latency_ms": result.latency_ms,
            "platform_latency_s": result.platform_latency_s,
            "tool_count": len(result.tool_trace),
            "tools": [item.get("tool") for item in result.tool_trace],
            "answer_chars": len(result.answer),
            "answer_preview": result.answer[:300],
        }
        report["execution_env"] = agent_runtime.EXEC_RUNTIME
    except agent_runtime.RuntimeCallError as exc:
        report["error"] = exc.to_dict()
        report["execution_env"] = agent_runtime.EXEC_STOPPED
    except Exception as exc:  # noqa: BLE001 - 探针要把失败原因落盘
        report["error"] = {"reason_code": "unexpected", "message": str(exc)}
        report["execution_env"] = agent_runtime.EXEC_STOPPED

    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    target = OUT / f"runtime_probe_{stamp}.json"
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\n证据文件：{target}")
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())