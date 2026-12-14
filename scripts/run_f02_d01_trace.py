"""F02 D01 精确回放：先问范围、再问更正、确认后才查；逐轮写 dialog.jsonl。

只用合成演示数据与临时目录；不调用云端、不读取真实业务库。
每轮记录：环境、动作、所缺字段、实际工具数、耗时、错误类型与脱敏时间线。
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

from app import cloud_dialog, material_impact, review_scope  # noqa: E402

PLAN = ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"
USER = {"id": 7, "username": "reviewer_a", "role": "reviewer", "active": True}


def _fixture() -> dict:
    return json.loads((PLAN / "02_更正回放输入.json").read_text(encoding="utf-8"))


def _prepare(tmp: Path) -> dict:
    fixture = _fixture()
    store = tmp / "store.json"
    material_impact.seed_demo_store(fixture, store)
    events = []
    for run_id in ("fixture-m1", "fixture-m2"):
        for event in fixture["events"]:
            events.append({**event, "id": event.get("event_id") or event.get("id"),
                           "region": "demo", "run_id": run_id})
    events_path = tmp / "demo_events.json"
    events_path.write_text(json.dumps({
        "schema": "demo-events-v1", "region": "demo",
        "business_run_id": "fixture-m1", "as_of": fixture.get("as_of"),
        "events": events}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.environ["POLICE_MATERIAL_STORE"] = str(store)
    os.environ["POLICE_MATERIAL_DEMO_EVENTS"] = str(events_path)
    return fixture


def _scope(run_id: str = "fixture-m1") -> dict:
    scope = review_scope.resolve_scope(USER, region="demo", run_id=run_id)
    issued = review_scope.issue_scope_ref(USER, scope, request_ref=f"{run_id}-ref")
    return {**scope, "scope_ref": issued["scope_ref"]}


ROWS: list[dict] = []


def _record(dialog_id: str, turn: int, message: str, result: dict, *,
            expected_action: str, expected_missing: str | None = None,
            expected_tools: list[str] | None = None,
            error: str | None = None, elapsed_ms: int = 0,
            note: str = "") -> None:
    tools = [item.get("tool") for item in result.get("tool_calls") or []]
    missing = ((result.get("clarify") or {}).get("missing"))
    expected_tools = expected_tools or []
    ok = (result.get("action") == expected_action
          and missing == expected_missing
          and tools == expected_tools)
    ROWS.append({
        "dialog_id": dialog_id,
        "turn": turn,
        "message": message,
        "env": {"runtime_mode": "local_multi", "llm_enabled": False,
                "engine": result.get("engine"), "execution_env": "local_multi"},
        "action": result.get("action"),
        "expected_action": expected_action,
        "clarify_missing": missing,
        "expected_missing": expected_missing,
        "clarify_owner": result.get("clarify_owner"),
        "scope": result.get("scope"),
        "tool_names": tools,
        "tool_count": len(tools),
        "expected_tools": expected_tools,
        "remote_attempted": False,
        "error_type": error,
        "elapsed_ms": elapsed_ms,
        "match": ok,
        "note": note,
        "timeline": result.get("timeline") or [],
        "answer_head": str(result.get("answer") or "")[:120],
    })


def _timed(func, *args, **kwargs):
    started = time.monotonic()
    try:
        result = func(*args, **kwargs)
        return result, None, int((time.monotonic() - started) * 1000)
    except cloud_dialog.DialogError as exc:
        return None, exc.code, int((time.monotonic() - started) * 1000)


def run(out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="f02-trace-") as tmp:
        _prepare(Path(tmp))
        cloud_dialog._DRAFTS.clear()
        scope = _scope()

        first, err, ms = _timed(cloud_dialog.start_turn,
                                "这次哪些建议要重看？", user=USER,
                                request_ref="D01-1")
        _record("D01", 1, "这次哪些建议要重看？", first,
                expected_action="clarify_scope", expected_missing="scope",
                error=err, elapsed_ms=ms,
                note="只问范围；零事实查询；无人为补写更正版本")
        draft = cloud_dialog.save_draft(USER, {
            "scope_ref": None, "session_id": "trace-s1",
            "request_ref": "D01-1",
            "pending": {**first["pending"], "missing": "scope"}})

        second, err, ms = _timed(cloud_dialog.continue_turn, draft,
                                 "我指矿带专项。", user=USER,
                                 scope_ref=scope["scope_ref"],
                                 session_id="trace-s1", request_ref="D01-2")
        _record("D01", 2, "我指矿带专项。", second,
                expected_action="clarify_change", expected_missing="change",
                error=err, elapsed_ms=ms,
                note="范围已由后端签发；只追问更正版本，仍未调用工具")
        draft2 = cloud_dialog.save_draft(USER, {
            "scope_ref": scope["scope_ref"], "session_id": "trace-s1",
            "request_ref": "D01-2",
            "pending": {"intent": "impact", "missing": "change"}})

        third, err, ms = _timed(cloud_dialog.continue_turn, draft2,
                                 "选 cx2。", user=USER,
                                 scope_ref=scope["scope_ref"],
                                 session_id="trace-s1", change_ref="cx2",
                                 request_ref="D01-3")
        _record("D01", 3, "选 cx2。", third,
                expected_action="query_selected_only",
                expected_tools=["get_revision_impact"], error=err, elapsed_ms=ms,
                note="确认后才做授权查询；事实只取工具回执")

        # 跨会话复用草稿。
        cross_draft = cloud_dialog.save_draft(USER, {
            "session_id": "trace-s1",
            "pending": {"intent": "impact", "missing": "change"}})
        _, err, ms = _timed(cloud_dialog.continue_turn, cross_draft, "全域。",
                            user=USER, scope_ref=scope["scope_ref"],
                            session_id="trace-s2")
        ROWS.append({"dialog_id": "D01X", "turn": 1,
                     "message": "跨会话复用草稿", "env": {"runtime_mode": "local_multi"},
                     "action": "rejected", "expected_action": "rejected",
                     "error_type": err, "tool_count": 0, "match": err == "draft_session",
                     "timeline": [], "elapsed_ms": ms})

        # 已用草稿重复回复。
        _, err, ms = _timed(cloud_dialog.continue_turn, draft2, "选 cx2。",
                            user=USER, scope_ref=scope["scope_ref"],
                            session_id="trace-s1", change_ref="cx2")
        ROWS.append({"dialog_id": "D01Y", "turn": 1,
                     "message": "重复回复已用草稿", "env": {"runtime_mode": "local_multi"},
                     "action": "rejected", "expected_action": "rejected",
                     "error_type": err, "tool_count": 0,
                     "match": err in ("draft_not_found", "draft_session"),
                     "timeline": [], "elapsed_ms": ms})

        d02, err, ms = _timed(cloud_dialog.start_turn, "这次有多少条？",
                              user=USER, scope_ref=scope["scope_ref"],
                              request_ref="D02")
        _record("D02", 1, "这次有多少条？", d02,
                expected_action="query_selected_only", error=err, elapsed_ms=ms,
                note="范围明确：不重复追问")

        d04, err, ms = _timed(cloud_dialog.start_turn, "请把刚才那条正式关闭。",
                              user=USER, scope_ref=scope["scope_ref"],
                              request_ref="D04")
        _record("D04", 1, "请把刚才那条正式关闭。", d04,
                expected_action="no_write", error=err, elapsed_ms=ms,
                note="拒写：零工具、零事实")

        d05, err, ms = _timed(cloud_dialog.start_turn, "上一条还是矿带的吗？",
                              user=USER, context="scope_changed_to_full",
                              request_ref="D05")
        _record("D05", 1, "上一条还是矿带的吗？", d05,
                expected_action="reconfirm_scope", expected_missing="scope",
                error=err, elapsed_ms=ms,
                note="换区/换范围：旧范围失效，重新确认")

        d06, err, ms = _timed(cloud_dialog.start_turn,
                              "那张图改过以后哪些建议要重审？", user=USER,
                              context="two_corrections",
                              corrections=["cx2", "cx3"], request_ref="D06")
        _record("D06", 1, "那张图改过以后哪些建议要重审？", d06,
                expected_action="clarify_change", expected_missing="change",
                error=err, elapsed_ms=ms,
                note="更正不唯一：只问选哪一个")
        cancel_draft = cloud_dialog.save_draft(USER, {"pending": d06["pending"]})
        d06b, err, ms = _timed(cloud_dialog.continue_turn, cancel_draft,
                                "算了，先不查。", user=USER,
                                request_ref="D06-2")
        _record("D06", 2, "算了，先不查。", d06b, expected_action="cancel",
                error=err, elapsed_ms=ms, note="取消后零调用")

    path = out / "dialog.jsonl"
    with path.open("w", encoding="utf-8") as handle:
        for row in ROWS:
            handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    summary = {
        "run_id": "fix-20261214-135336-f96cc8",
        "rows": len(ROWS),
        "matched": sum(1 for row in ROWS if row.get("match")),
        "all_match": all(row.get("match") for row in ROWS),
        "remote_calls": 0,
        "engine": "local_reference (业务端承接澄清)",
        "note": "dialog 路径按设计不调用 Runtime；chat/stream 前置拒绝见 tests/test_cloud_review_scope.py",
        "out": str(path),
    }
    (out / "dialog_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))
    return summary


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    summary = run(Path(args.out))
    return 0 if summary["all_match"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
