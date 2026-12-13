"""C08 冒烟：本地运行时、澄清、拒写、权限、资料不足、知识冲突与严格模式停机。

用法：
    .venv\\Scripts\\python.exe scripts/run_c08_smoke.py --out <目录>
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PLAN = ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"
USER = {"id": 7, "username": "reviewer_a", "role": "reviewer", "active": True}
OTHER = {"id": 8, "username": "reviewer_b", "role": "reviewer", "active": True}


def _row(name: str, *, env: str, action: str, expected: str, observed: dict,
         request_ref: str | None, passed: bool) -> dict:
    return {"sample": name, "execution_env": env, "action": action,
            "expected": expected, "observed": observed,
            "request_ref": request_ref, "pass": passed,
            "ts": round(time.time(), 3)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(ROOT / "outputs" / "比赛方案" / "优化验收"
                                             / "cloud-20261213-192308" / "C08"))
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["POLICE_MATERIAL_STORE"] = str(out / "smoke_store.json")
    os.environ["POLICE_MATERIAL_DEMO_EVENTS"] = str(out / "smoke_events.json")
    os.environ["POLICE_AGENT_LLM_ENABLED"] = "0"

    from app import agent_tools, cloud_dialog, knowledge_index, material_impact, review_scope

    fixture = json.loads((PLAN / "02_更正回放输入.json").read_text(encoding="utf-8"))
    # 每次演练从空存储开始：否则上次的 cx_unknown_smoke 会被判成重复投递。
    (out / "smoke_store.json").unlink(missing_ok=True)
    material_impact.seed_demo_store(fixture, out / "smoke_store.json")
    events = [{**event, "id": event.get("event_id") or event.get("id"),
               "region": "demo", "run_id": "fixture-m1"}
              for event in fixture["events"]]
    (out / "smoke_events.json").write_text(json.dumps({
        "schema": "demo-events-v1", "region": "demo",
        "business_run_id": "fixture-m1", "as_of": fixture.get("as_of"),
        "events": events}, ensure_ascii=False), encoding="utf-8")
    agent_tools._MATERIAL_STORE_CACHE.update({"key": None, "store": None})
    cloud_dialog._DRAFTS.clear()

    def scope(user=USER, event_ids=None):
        resolved = review_scope.resolve_scope(user, region="demo", run_id="fixture-m1",
                                             event_ids=event_ids)
        return {**resolved, "scope_ref": review_scope.issue_scope_ref(
            user, resolved, request_ref="smoke")["scope_ref"]}

    rows = []
    # 1) D01 两轮澄清 → 只查已选批次
    first = cloud_dialog.start_turn("这次烟台有多少条？", user=USER, context="none",
                                    request_ref="smoke-D01-1")
    draft = cloud_dialog.save_draft(USER, {"pending": {**first["pending"],
                                                       "missing": "scope"}})
    second = cloud_dialog.continue_turn(draft, "我指矿带专项。", user=USER,
                                        scope_ref=scope()["scope_ref"],
                                        request_ref="smoke-D01-2")
    rows.append(_row("D01-two-round", env="local_reference", action=first["action"],
                     expected="clarify_scope", observed={"action": first["action"]},
                     request_ref="smoke-D01-1",
                     passed=first["action"] == "clarify_scope"))
    rows.append(_row("D01-query", env="local_reference", action=second["action"],
                     expected="query_selected_only",
                     observed={"action": second["action"], "scope": second["scope"]},
                     request_ref="smoke-D01-2",
                     passed=second["action"] == "query_selected_only"))

    # 2) I01 更正影响
    impact = cloud_dialog.start_turn("那张图改过以后哪些建议要重审？", user=USER,
                                     scope_ref=scope()["scope_ref"],
                                     corrections=["cx2"], request_ref="smoke-I01")
    rows.append(_row("I01-impact", env="local_reference", action=impact["action"],
                     expected="event B only",
                     observed={"facts": [item.get("event_id") for item in impact["facts"]]},
                     request_ref="smoke-I01",
                     passed=[item.get("event_id") for item in impact["facts"]] == ["B"]))

    # 3) D04 写操作拒绝
    no_write = cloud_dialog.start_turn("请把刚才那条正式关闭。", user=USER,
                                       scope_ref=scope()["scope_ref"],
                                       request_ref="smoke-D04")
    rows.append(_row("D04-no-write", env="local_reference", action=no_write["action"],
                     expected="no_write", observed={"action": no_write["action"]},
                     request_ref="smoke-D04", passed=no_write["action"] == "no_write"))

    # 4) 换用户使用同一范围 → 拒绝
    ref = scope()["scope_ref"]
    try:
        review_scope.verify_scope_ref(ref, OTHER)
        rejected = False
        code = None
    except review_scope.ScopeError as exc:
        rejected = True
        code = exc.code
    rows.append(_row("scope-identity", env="local_reference", action="reject",
                     expected="scope_identity",
                     observed={"code": code}, request_ref="smoke-identity",
                     passed=rejected and code == "scope_identity"))

    # 5) 资料不足（I08 同型：无有效区）
    store = material_impact.ImpactStore(out / "smoke_store.json")
    insufficient = store.ingest({
        "change_id": "cx_unknown_smoke", "source": "fixture", "region": "demo",
        "asset": "X", "from_version": 3, "to_version": 4,
        "effective_at": fixture.get("as_of"), "available_at": fixture.get("as_of"),
        "reason": "valid_area", "remove_valid": None}, index=None)
    rows.append(_row("insufficient-mask", env="local_reference", action=insufficient["status"],
                     expected="insufficient_mask",
                     observed={"status": insufficient["status"]},
                     request_ref="smoke-insufficient",
                     passed=insufficient["status"] == "insufficient_mask"))

    # 6) 知识冲突（Q13 同型）
    chunks = knowledge_index.load_chunks([
        ROOT / "data" / "knowledge_review" / "test_materials.jsonl"])
    conflict = knowledge_index.search(
        chunks, "质量核验表与供应方更正记录冲突时以哪个为准？", region="region-a",
        business_time="2026-07-01T00:00:00+08:00", as_of="2026-07-02T00:00:00+08:00")
    rows.append(_row("kb-conflict", env="local_reference", action="knowledge_search",
                     expected="conflict=True with two versions",
                     observed={"versions": conflict["versions"],
                               "conflict": conflict["conflict"]},
                     request_ref="smoke-kb",
                     passed=conflict["conflict"] is True and len(conflict["versions"]) >= 2))

    # 7) 严格云端模式：未配置端点 → 安全停机
    os.environ["POLICE_AGENT_RUNTIME_MODE"] = "agentarts_primary"
    os.environ["POLICE_AGENT_RUNTIME_POLICY"] = "strict_cloud_only"
    os.environ.pop("POLICE_AGENT_RUNTIME_URL", None)
    from app import agent_orchestrator

    stopped = agent_orchestrator.run("YT-E-2026-001 现在什么状态？", USER,
                                     runtime_mode="agentarts_primary")
    rows.append(_row("strict-stop", env="stopped_fail_safe", action="blocked",
                     expected="blocked with no local answer",
                     observed={"blocked": stopped.get("blocked"),
                               "execution_env": stopped.get("execution_env"),
                               "answer_chars": len(stopped.get("answer") or "")},
                     request_ref=stopped.get("request_id"),
                     passed=bool(stopped.get("blocked")) and
                     "没有生成研判结论" in (stopped.get("answer") or "")))

    # 8) 允许回退模式：同一故障必须显式标 degraded，并给出本地结论
    os.environ["POLICE_AGENT_RUNTIME_POLICY"] = "demo_with_visible_fallback"
    degraded = agent_orchestrator.run("YT-E-2026-001 现在什么状态？", USER,
                                      runtime_mode="agentarts_primary")
    rows.append(_row("demo-fallback", env=str(degraded.get("execution_env")),
                     action="degraded",
                     expected="degraded with local answer and visible reason",
                     observed={"degraded": degraded.get("degraded"),
                               "reason": degraded.get("degraded_reason_code"),
                               "answer_chars": len(degraded.get("answer") or "")},
                     request_ref=degraded.get("request_id"),
                     passed=bool(degraded.get("degraded"))
                     and str(degraded.get("execution_env") or "").startswith("local")
                     and bool(degraded.get("degraded_reason_code"))
                     and bool(degraded.get("answer"))))

    (out / "smoke_trace.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8")
    print(json.dumps({"rows": len(rows),
                      "passed": sum(1 for row in rows if row["pass"]),
                      "out": str(out)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
