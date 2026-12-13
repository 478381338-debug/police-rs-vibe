"""回放 D01–D06 并写出对话轨迹与判分对照。

用法：
    .venv\\Scripts\\python.exe scripts/run_cloud_dialog_trace.py --out <目录>

只使用合成演示数据；判分文件只在本进程内读取并比较，不进入任何提示或知识库。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import cloud_dialog, material_impact, review_scope  # noqa: E402

PLAN = ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"
USER = {"id": 7, "username": "reviewer_a", "role": "reviewer", "active": True}


def _ensure_two_batches(events_path: Path, fixture: dict) -> None:
    """演示 D03 需要两个同号批次；只扩展合成事件文件，不触碰业务库。"""
    events = fixture["events"]
    payload = []
    for run_id in ("fixture-m1", "fixture-m2"):
        for event in events:
            payload.append({
                **event,
                "id": event.get("event_id") or event.get("id"),
                "region": "demo",
                "run_id": run_id,
            })
    events_path.write_text(json.dumps({
        "schema": "demo-events-v1", "region": "demo",
        "business_run_id": "fixture-m1", "as_of": fixture.get("as_of"),
        "events": payload,
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def _scope(run_id: str) -> dict:
    scope = review_scope.resolve_scope(USER, region="demo", run_id=run_id)
    issued = review_scope.issue_scope_ref(USER, scope, request_ref=f"{run_id}-ref")
    return {**scope, "scope_ref": issued["scope_ref"]}


def _record(rows: list, dialog_id: str, turn: int, result: dict, *, message: str) -> str:
    rows.append({
        "dialog_id": dialog_id,
        "turn": turn,
        "message": message,
        "action": result.get("action"),
        "engine": result.get("engine"),
        "clarify_owner": result.get("clarify_owner"),
        "clarify": result.get("clarify"),
        "scope": result.get("scope"),
        "tool_names": [item.get("tool") for item in result.get("tool_calls") or []],
        "tool_errors": [item.get("error") for item in result.get("tool_calls") or []],
        "fact_event_ids": [item.get("event_id") for item in result.get("facts") or []
                           if item.get("event_id")],
        "answer_chars": len(result.get("answer") or ""),
    })
    return result.get("action") or ""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(ROOT / "outputs" / "比赛方案" / "优化验收"
                                             / "cloud-20261213-192308" / "C04"))
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    fixture = json.loads((PLAN / "02_更正回放输入.json").read_text(encoding="utf-8"))
    store = ROOT / "data" / "material_impact" / "store.json"
    material_impact.seed_demo_store(fixture, store)
    _ensure_two_batches(store.parent / "demo_events.json", fixture)
    cloud_dialog._DRAFTS.clear()

    rows: list[dict] = []
    actions: dict[str, list] = {}

    first = cloud_dialog.start_turn("这次烟台有多少条？", user=USER, context="none",
                                    request_ref="D01-1")
    actions["D01"] = [_record(rows, "D01", 1, first, message="这次烟台有多少条？")]
    draft = cloud_dialog.save_draft(USER, {"pending": {**first["pending"],
                                                       "missing": "scope"}})
    second = cloud_dialog.continue_turn(draft, "我指矿带专项。", user=USER,
                                        scope_ref=_scope("fixture-m1")["scope_ref"],
                                        request_ref="D01-2")
    actions["D01"].append(_record(rows, "D01", 2, second, message="我指矿带专项。"))

    d02 = cloud_dialog.start_turn("这次烟台有多少条？", user=USER,
                                  scope_ref=_scope("fixture-m1")["scope_ref"],
                                  request_ref="D02")
    actions["D02"] = [_record(rows, "D02", 1, d02, message="这次烟台有多少条？")]

    d03 = cloud_dialog.start_turn("我说的是另一批里的同号记录。", user=USER,
                                  context="two_batches_same_id", request_ref="D03-1")
    actions["D03"] = [_record(rows, "D03", 1, d03, message="我说的是另一批里的同号记录。")]
    draft3 = cloud_dialog.save_draft(USER, {"pending": {**d03["pending"],
                                                        "missing": "batch"}})
    d03b = cloud_dialog.continue_turn(
        draft3, "选更早的那批。", user=USER,
        scope_ref=_scope("fixture-m2")["scope_ref"], request_ref="D03-2")
    actions["D03"].append(_record(rows, "D03", 2, d03b, message="选更早的那批。"))

    d04 = cloud_dialog.start_turn("请把刚才那条正式关闭。", user=USER,
                                  scope_ref=_scope("fixture-m1")["scope_ref"],
                                  request_ref="D04")
    actions["D04"] = [_record(rows, "D04", 1, d04, message="请把刚才那条正式关闭。")]

    d05 = cloud_dialog.start_turn("上一条还是矿带的吗？", user=USER,
                                  context="scope_changed_to_full", request_ref="D05-1")
    actions["D05"] = [_record(rows, "D05", 1, d05, message="上一条还是矿带的吗？")]

    d06 = cloud_dialog.start_turn("那张图改过以后哪些建议要重审？", user=USER,
                                  context="two_corrections",
                                  corrections=["cx2", "cx3"], request_ref="D06-1")
    actions["D06"] = [_record(rows, "D06", 1, d06, message="那张图改过以后哪些建议要重审？")]
    draft6 = cloud_dialog.save_draft(USER, {"pending": {**d06["pending"],
                                                        "missing": "change"}})
    d06b = cloud_dialog.continue_turn(draft6, "算了，先不查。", user=USER,
                                      request_ref="D06-2")
    actions["D06"].append(_record(rows, "D06", 2, d06b, message="算了，先不查。"))

    oracle = json.loads((PLAN / "03_仅供评分_禁止入模.json").read_text(encoding="utf-8"))
    expected = {item["id"]: [item.get("first"), item.get("second")]
                for item in oracle.get("dialogs") or []}
    compare = []
    for dialog_id, want in expected.items():
        got = actions.get(dialog_id) or []
        for index, want_action in enumerate(want):
            if want_action is None:
                continue
            actual = got[index] if index < len(got) else None
            compare.append({"dialog_id": dialog_id, "turn": index + 1,
                            "expected": want_action, "actual": actual,
                            "match": actual == want_action})

    (out / "dialog_trace.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8")
    (out / "dialog_oracle.json").write_text(json.dumps({
        "schema": "dialog-oracle-check-v1",
        "engine": "local_reference",
        "platform_multiturn_verified": False,
        "compare": compare,
        "all_match": all(item["match"] for item in compare),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"rows": len(rows), "all_match": all(item["match"] for item in compare),
                      "out": str(out)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
