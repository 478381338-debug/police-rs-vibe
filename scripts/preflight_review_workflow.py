"""S2 预检：核对业务端序列化与 AgentArts 工作流包的变量绑定。

不访问云端，不打印引用原文；只检查字段是否存在、长度与绑定关系。

用法：
    .venv\\Scripts\\python.exe scripts/preflight_review_workflow.py
    .venv\\Scripts\\python.exe scripts/preflight_review_workflow.py \\
        --package outputs/.../T03_workflow_package/workflow_nodes.json

退出码 0 表示本地契约一致；非 0 表示发送前就会丢字段，先修包/映射再上云。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DEFAULT_CONTRACT = ROOT / "deploy" / "agentarts" / "review_workflow_contract.json"


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def check_contract(path: Path) -> tuple[list[str], dict]:
    from app import agent_runtime, review_chain

    contract = load_json(path)
    problems: list[str] = []
    record = {
        "region": "yantai",
        "business_run_id": "batch-preflight",
        "release_id": "release-preflight",
        "change_id": "change-preflight",
        "as_of": "2026-12-12T00:00:00+08:00",
    }
    context_ref = "ctx_" + "a" * 40
    request_ref = "req-" + "b" * 24
    inputs = review_chain._cloud_inputs(record, context_ref, request_ref)
    payload = agent_runtime._payload(
        "inputs", "这次更正影响哪些建议？",
        {"username": "preflight", "role": "reviewer"}, None, None, None,
        extra_inputs=inputs)
    sent = payload.get("inputs") or {}
    for key in contract.get("start_inputs") or []:
        if key not in sent:
            problems.append(f"missing_input:{key}")
    for key in contract.get("required_non_empty") or []:
        value = str(sent.get(key) or "").strip()
        if not value:
            problems.append(f"empty_input:{key}")
        limit = int(contract.get("max_length") or 0)
        if limit and len(value) > limit:
            problems.append(f"too_long:{key}")
    if sent.get("scope_ref") and sent.get("context_ref") and \
            sent["scope_ref"] != sent["context_ref"]:
        problems.append("scope_ref_not_task_ref")
    summary = {
        "contract": str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path),
        "inputs": sorted(sent),
        "lengths": {key: len(str(value)) for key, value in sent.items()
                    if isinstance(value, str)},
        "ok": not problems,
        "problems": problems,
    }
    return problems, summary


def check_package(path: Path) -> tuple[list[str], dict]:
    """核对控制台导入包：开始节点字段与 MCP 节点是否真的绑定这两个变量。"""
    package = load_json(path)
    problems: list[str] = []
    start = package.get("start_node") or {}
    start_inputs = [str(item) for item in start.get("inputs") or []]
    for key in ("context_ref", "request_ref", "change_ref", "as_of", "scope_state"):
        if key not in start_inputs:
            problems.append(f"package_start_missing:{key}")
    mcp_node = next((item for item in package.get("nodes") or []
                     if item.get("type") in ("mcp", "http_request") and
                     "review_revision_facts" in (item.get("tool_by_branch") or {}).values()),
                    None)
    if mcp_node is None:
        problems.append("package_tool_node_missing:review_revision_facts")
    else:
        args = mcp_node.get("args") or {}
        for key in ("context_ref", "request_ref"):
            binding = str(args.get(key) or "")
            if not binding:
                problems.append(f"package_tool_arg_missing:{key}")
            elif "${N0." not in binding:
                problems.append(f"package_tool_arg_not_bound:{key}")
    return problems, {
        "package": str(path), "start_inputs": start_inputs,
        "tool_node": mcp_node.get("id") if mcp_node else None,
        "ok": not problems, "problems": problems,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--contract", default=str(DEFAULT_CONTRACT))
    parser.add_argument("--package", default="")
    args = parser.parse_args()
    problems, summary = check_contract(Path(args.contract))
    results = [summary]
    if args.package:
        package_problems, package_summary = check_package(Path(args.package))
        problems += package_problems
        results.append(package_summary)
    print(json.dumps({"ok": not problems, "results": results,
                      "problems": problems}, ensure_ascii=False))
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
