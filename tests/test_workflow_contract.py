"""S2：业务端序列化与工作流包绑定的本地预检。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from preflight_review_workflow import check_contract, check_package  # noqa: E402


def test_contract_inputs_are_non_empty_and_bounded():
    problems, summary = check_contract(
        ROOT / "deploy" / "agentarts" / "review_workflow_contract.json")
    assert problems == [], problems
    assert summary["ok"] is True
    assert summary["lengths"]["context_ref"] > 0
    assert summary["lengths"]["request_ref"] > 0
    assert summary["lengths"]["context_ref"] <= 80


def test_canonical_package_binds_both_refs():
    problems, summary = check_package(ROOT / "deploy" / "agentarts" / "workflow_nodes.json")
    assert problems == [], problems
    assert summary["tool_node"] == "N2"


def test_package_without_binding_is_rejected(tmp_path):
    package = json.loads((ROOT / "deploy" / "agentarts" / "workflow_nodes.json")
                         .read_text(encoding="utf-8"))
    node = next(item for item in package["nodes"] if item["id"] == "N2")
    node["args"]["request_ref"] = ""
    path = tmp_path / "workflow_nodes.json"
    path.write_text(json.dumps(package, ensure_ascii=False), encoding="utf-8")
    problems, _summary = check_package(path)
    assert "package_tool_arg_missing:request_ref" in problems
