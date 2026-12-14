"""T00 第 4 步：复现五个已知缺口，留下“改前实况”。

只读或写临时实例：
- 空更正结果被写成“可沿用 / 无须重审”；
- 用户范围引用被另一身份直接使用；
- 旧响应无服务端代次防护（无 flow_id/execution 关联字段）；
- model_ms 由总耗时相减得到；
- 云端无回执仍可能记为成功。

用法：python scripts/repro_agentarts_show_gaps.py --out <batch_dir>/repro_before.json
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FIXTURE = ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213" / "02_更正回放输入.json"


def _seed(tmp: Path):
    from app import material_impact

    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    store_path = tmp / "store.json"
    material_impact.seed_demo_store(fixture, store_path)
    store = material_impact.ImpactStore(store_path)
    return store


def gap_empty_results(tmp: Path) -> dict:
    store = _seed(tmp)
    cases = {}
    for change, visible in (("cx2", ["C"]), ("cx_unknown", ["A", "B"]),
                            ("cx_idle", ["A", "B", "C"])):
        impact = store.impact(change, visible_events=visible)
        cases[f"{change}:{','.join(visible)}"] = {
            "found": impact.get("found"),
            "status": impact.get("status"),
            "item_count": len(impact.get("items") or []),
            "review_event_ids": impact.get("review_event_ids"),
        }
    return {
        "gap": "空结果被误判为无影响",
        "cases": cases,
        "observed": "三种不同原因（未引用/掩膜未知/确实无相交）都返回 items=[]，"
                    "调用方无法区分；cloud_dialog 会写成“没有需要重审的建议”，"
                    "web/yantai-workspace.js 会写成“没有影响当前事件（可沿用）”。",
    }


def gap_scope_identity() -> dict:
    from app import review_scope

    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    user = {"id": 7, "username": "reviewer", "role": "reviewer"}
    demo_events = ROOT / "data" / "material_impact" / "demo_events.json"
    scope = review_scope.resolve_scope(
        user, region="demo", run_id=fixture.get("batch"),
        event_ids=[item["event_id"] for item in fixture["events"]],
        require_selection=True)
    issued = review_scope.issue_scope_ref(user, scope)
    results = {}
    for label, other in (("same_user", user),
                         ("other_user", {"id": 8, "username": "other", "role": "reviewer"}),
                         ("service_identity", {"username": "agent_service", "role": "service"})):
        try:
            review_scope.verify_scope_ref(issued["scope_ref"], other)
            results[label] = {"ok": True}
        except review_scope.ScopeError as exc:
            results[label] = {"ok": False, "code": exc.code}
    return {
        "gap": "用户范围凭据不能直接交给服务身份",
        "demo_events_exists": demo_events.exists(),
        "cases": results,
        "observed": "服务身份直接使用用户 scope_ref 被拒绝（scope_identity），"
                    "现有代码没有“一次执行的临时委托”入口，因此云端无法据此读取数据。",
    }


def gap_stale_response() -> dict:
    from app import cloud_dialog

    user = {"id": 7, "username": "reviewer", "role": "reviewer"}
    result = cloud_dialog.start_turn("这次哪些建议要重看？", user=user,
                                     request_ref="probe-req")
    keys = set(result)
    return {
        "gap": "旧响应没有服务端代次防护",
        "action": result.get("action"),
        "clarify": bool(result.get("clarify")),
        "has_flow_id": "flow_id" in keys,
        "has_execution_ref": any(key in keys for key in
                                 ("execution_id", "execution_ref", "scope_digest")),
        "keys": sorted(keys),
        "observed": "响应只有 action/draft_id 等字段，没有 flow_id、execution_id 与 "
                    "scope_digest；跨批次晚到响应只能靠前端自觉丢弃。",
    }


def gap_model_ms() -> dict:
    source = (ROOT / "app" / "agent_orchestrator.py").read_text(encoding="utf-8")
    marker = '"model_ms": max(0, total_latency_ms - tools_ms - remote_latency_ms)'
    found = marker in source
    example = {"total_ms": 1000, "tools_ms": 200, "remote_latency_ms": 0,
               "local_mode_no_model": True,
               "model_ms_computed": max(0, 1000 - 200 - 0)}
    return {
        "gap": "模型时长来源不明",
        "formula_present": found,
        "example": example,
        "observed": "model_ms 由总耗时相减得到；本地模式未调用模型时仍会得到非零值，"
                    "不能当作云端模型耗时。",
    }


def gap_cloud_without_receipt() -> dict:
    from app import agent_api, case_store, warning_store

    case_store.init_db()
    warning_store.init_db()
    response = {"answer": "已根据云端结果给出建议。", "execution_env": "agentarts_runtime",
                "session_id": "probe-session"}
    trace: list[dict] = []
    run_id = agent_api._record_run("probe", {"id": 7, "username": "reviewer", "role": "reviewer"},
                                   None, None, response, trace, 10)
    return {
        "gap": "云端无回执仍显示成功",
        "recorded_run_id": bool(run_id),
        "receipt_present": False,
        "status_rule": "succeeded 当回答非空且未 blocked/degraded/含失败文案",
        "observed": "没有工具回执或 Trace 关联时，_record_run 仍会记为 succeeded；"
                    "页面无法区分“云端真跑过”和“只是拿到了文本”。",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    tmp = Path(tempfile.mkdtemp(prefix="t00-repro-"))
    report = {
        "schema": "agentarts-show-repro.v1",
        "gaps": [
            gap_empty_results(tmp),
            gap_scope_identity(),
            gap_stale_response(),
            gap_model_ms(),
            gap_cloud_without_receipt(),
        ],
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"out": str(out), "gaps": len(report["gaps"])}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
