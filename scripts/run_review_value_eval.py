"""T08：同题技术对照（整景筛选 vs 逐格求交）。

只读冻结夹具，不调用模型：
- 整景法：凡使用同一资产的对象都提醒重看；
- 逐格法：T01 explain_revision 的实际交集结果；
- 多提醒数 = 整景集合 − 逐格应重看集合（排除待补与无关）；
- 漏提醒 = 独立应复核集合 − 逐格实际集合（真漏检核验，区别于早先只比较 per_cell − whole）；
- 误提醒/待补差异 = (逐格实际集合 − 独立应复核集合) 与 待补集合逐组比对；
- 资料不足（掩膜未知/缺映射）单列，既不算可沿用也不算漏提醒。

产物：<batch>/T08_technical_compare.json 与 .csv
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FIXTURE = (ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"
           / "02_更正回放输入.json")
CASES = ("cx2", "cx3", "cy2", "cx_unknown", "revokeX")
VISIBLE = ("A", "B", "C")


def _load() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _expected_sets(events: list[dict], asset: str, remove_valid: list[str] | None,
                   withdraw: bool) -> tuple[set[str], set[str]]:
    """按四条合成规则独立计算应复核与待补对象集合，避免仅用 whole-scene 掩盖漏报。"""
    expected_review: set[str] = set()
    expected_pending: set[str] = set()
    removed = set(remove_valid or [])
    for ev in events:
        if ev.get("asset") != asset:
            continue
        eid = str(ev["event_id"])
        if withdraw:
            expected_review.add(eid)
        elif remove_valid is None:
            expected_pending.add(eid)
        elif set(ev.get("cells") or []) & removed:
            expected_review.add(eid)
    return expected_review, expected_pending


def evaluate(store_root: Path) -> dict:
    from app import material_impact

    fixture = _load()
    material_impact.seed_demo_store(fixture, store_root / "store.json")
    assets = {item["event_id"]: item["asset"] for item in fixture["events"]}
    corrections = {item["id"]: item for item in fixture["corrections"]}
    main_store_path = store_root / "store.json"
    rows = []
    per_case = {}
    for change_id in CASES:
        correction = corrections[change_id]
        path = main_store_path if change_id in ("cx2", "cx3", "cy2") else \
            store_root / "scenarios" / f"{change_id}.json"
        store = material_impact.ImpactStore(path)
        explanation = material_impact.explain_revision(
            store=store, change_id=change_id, region="demo",
            business_run_id="fixture-m1", event_ids=list(VISIBLE))
        decisions = {item["event_id"]: item for item in explanation["decisions"]}
        asset = correction.get("asset")
        whole = {event for event, event_asset in assets.items() if event_asset == asset}
        per_cell = {event for event, item in decisions.items()
                    if item["assessment"] in ("support_lost", "support_changed")}
        unknown = {event for event, item in decisions.items()
                   if item["assessment"] in ("undetermined", "blocked")}
        unrelated = {event for event, item in decisions.items()
                     if item["assessment"] == "unrelated"}
        expected_review, expected_pending = _expected_sets(
            fixture["events"], str(asset), correction.get("remove_valid"),
            bool(correction.get("withdraw")))
        over = sorted((whole - per_cell) - unknown - unrelated)
        missed = sorted(expected_review - per_cell)
        extra = sorted(per_cell - expected_review)
        pending_mismatch = sorted((expected_pending - unknown) | (unknown - expected_pending))
        row = {
            "case": change_id,
            "asset": asset,
            "whole_scene_review": sorted(whole),
            "per_cell_review": sorted(per_cell),
            "expected_review": sorted(expected_review),
            "insufficient": sorted(unknown),
            "unrelated": sorted(unrelated),
            "over_reminders": over,
            "missed_reminders": missed,
            "extra_reminders": extra,
            "pending_mismatch": pending_mismatch,
            "over_count": len(over),
            "missed_count": len(missed),
            "extra_count": len(extra),
            "pending_mismatch_count": len(pending_mismatch),
            "per_cell_detail": {
                event: {
                    "assessment": item["assessment"],
                    "affected": item["affected_count"],
                    "used": item["used_count"],
                    "remaining": item["remaining_count"],
                } for event, item in sorted(decisions.items())
            },
        }
        rows.append(row)
        per_case[change_id] = row

    # 累计：先 cx2 后 cx3（B 未处置），只统计这两次更正自身的待办。
    store = material_impact.ImpactStore(main_store_path)
    cumulative_per_cell: set[str] = set()
    for change_id in ("cx2", "cx3"):
        explanation = material_impact.explain_revision(
            store=store, change_id=change_id, region="demo",
            business_run_id="fixture-m1", event_ids=list(VISIBLE))
        cumulative_per_cell |= {item["event_id"] for item in explanation["decisions"]
                                if item["assessment"] in ("support_lost",
                                                           "support_changed")}
    cumulative_per_cell = sorted(cumulative_per_cell)
    cumulative_whole = sorted({"A", "B"})
    summary = {
        "schema": "review-value-compare.v2",
        "cases": rows,
        "cumulative": {
            "scenario": "先 cx2 后 cx3，B 未处置",
            "whole_scene_review": cumulative_whole,
            "per_cell_review": cumulative_per_cell,
            "over_count": len(set(cumulative_whole) - set(cumulative_per_cell)),
            "missed_count": len(set(cumulative_per_cell) - set(cumulative_whole)),
        },
        "totals": {
            "cases": len(rows),
            "over_reminders": sum(row["over_count"] for row in rows),
            "missed_reminders": sum(row["missed_count"] for row in rows),
            "insufficient_events": sum(len(row["insufficient"]) for row in rows),
        },
        "extended_20": _evaluate_extended_20(store_root / "ext20"),
        "boundaries": [
            "合成 20 米格网，仅比较方法差异，不外推全市准确率。",
            "逐格法结果只说明本次更正是否改变原依据，不评价建议本身对错。",
            "资料不足单列，不并入可沿用或漏提醒。",
            "人机对照需要真实复核人员与独立裁定，本轮未开展。",
        ],
    }
    return summary


def _evaluate_extended_20(root: Path) -> dict:
    """20 场景扩充对照（整景法 vs 逐格法）：覆盖局部撤销、零交集沿用、整景撤回、掩膜缺失与多批隔离。"""
    from app import material_impact

    root.mkdir(parents=True, exist_ok=True)
    events = [
        {"event_id": "E1", "asset": "X", "cells": ["x1", "x2"], "version": 1, "fact_id": "f-E1", "card_id": "c-E1", "gap_id": "g-E1", "plan_id": "p-E1"},
        {"event_id": "E2", "asset": "X", "cells": ["x3", "x4"], "version": 1, "fact_id": "f-E2", "card_id": "c-E2", "gap_id": "g-E2", "plan_id": "p-E2"},
        {"event_id": "E3", "asset": "X", "cells": ["x5", "x6"], "version": 1, "fact_id": "f-E3", "card_id": "c-E3", "gap_id": "g-E3", "plan_id": "p-E3"},
        {"event_id": "E4", "asset": "X", "cells": ["x2", "x3", "x7"], "version": 1, "fact_id": "f-E4", "card_id": "c-E4", "gap_id": "g-E4", "plan_id": "p-E4"},
        {"event_id": "E5", "asset": "Y", "cells": ["y1", "y2"], "version": 1, "fact_id": "f-E5", "card_id": "c-E5", "gap_id": "g-E5", "plan_id": "p-E5"},
        {"event_id": "E6", "asset": "Y", "cells": ["y3", "y4"], "version": 1, "fact_id": "f-E6", "card_id": "c-E6", "gap_id": "g-E6", "plan_id": "p-E6"},
    ]
    visible = [item["event_id"] for item in events]
    assets = {item["event_id"]: item["asset"] for item in events}
    index = material_impact.build_impact_index({
        "business_run_id": "fixture-ext20",
        "region": "demo",
        "as_of": "2026-12-14T00:00:00+08:00",
        "events": events,
    })
    scenarios_spec = [
        ("S01_part_x1", "X", ["x1"], False, "局部单格撤销"),
        ("S02_part_x3", "X", ["x3"], False, "跨对象重叠格撤销"),
        ("S03_part_x4", "X", ["x4"], False, "单对象局部撤销"),
        ("S04_part_x5x6", "X", ["x5", "x6"], False, "局部双格全失效"),
        ("S05_part_x7", "X", ["x7"], False, "边缘单格撤销"),
        ("S06_idle_x8x9", "X", ["x8", "x9"], False, "同景未引用格撤销"),
        ("S07_part_x1x4", "X", ["x1", "x4"], False, "离散双格撤销"),
        ("S08_part_x2", "X", ["x2"], False, "邻接双对象格撤销"),
        ("S09_part_x6", "X", ["x6"], False, "单格局部撤销"),
        ("S10_part_x2x5", "X", ["x2", "x5"], False, "跨块三对象格撤销"),
        ("S11_part_y1", "Y", ["y1"], False, "副景局部单格撤销"),
        ("S12_part_y3y4", "Y", ["y3", "y4"], False, "副景双格撤销"),
        ("S13_idle_y5", "Y", ["y5"], False, "副景未引用格撤销"),
        ("S14_part_y2", "Y", ["y2"], False, "副景单格撤销"),
        ("S15_withdraw_X", "X", None, True, "主景整景撤回"),
        ("S16_withdraw_Y", "Y", None, True, "副景整景撤回"),
        ("S17_unknown_X", "X", None, False, "主景掩膜缺失"),
        ("S18_unknown_Y", "Y", None, False, "副景掩膜缺失"),
        ("S19_prefix_cross", "X", ["y1", "y2"], False, "跨景前缀格不误求交"),
        ("S20_part_x1x2x3", "X", ["x1", "x2", "x3"], False, "多对象连续区域撤销"),
    ]
    rows = []
    for idx, (cid, asset, remove_valid, withdraw, desc) in enumerate(scenarios_spec, start=1):
        spath = root / f"{cid}.json"
        if spath.exists():
            spath.unlink()
        store = material_impact.ImpactStore(spath)
        payload = {
            "change_id": cid,
            "asset": asset,
            "from_version": 1,
            "to_version": 2,
            "reason": "valid_area",
            "source": "fixture",
            "region": "demo",
            "effective_at": "2026-12-14T00:00:00+08:00",
            "available_at": "2026-12-14T00:00:00+08:00",
            "withdraw": withdraw,
            "remove_valid": remove_valid,
        }
        store.ingest(payload, index=index)
        store.save()
        explanation = material_impact.explain_revision(
            store=store, change_id=cid, region="demo",
            business_run_id="fixture-ext20", event_ids=visible)
        decisions = {item["event_id"]: item for item in explanation["decisions"]}
        whole = {e for e, a in assets.items() if a == asset}
        per_cell = {e for e, item in decisions.items()
                    if item["assessment"] in ("support_lost", "support_changed")}
        unknown = {e for e, item in decisions.items()
                   if item["assessment"] in ("undetermined", "blocked")}
        unrelated = {e for e, item in decisions.items()
                     if item["assessment"] == "unrelated"}
        expected_review, expected_pending = _expected_sets(
            events, asset, remove_valid, withdraw)
        over = sorted((whole - per_cell) - unknown - unrelated)
        missed = sorted(expected_review - per_cell)
        extra = sorted(per_cell - expected_review)
        pending_mismatch = sorted((expected_pending - unknown) | (unknown - expected_pending))
        rows.append({
            "seq": idx,
            "case": cid,
            "desc": desc,
            "asset": asset,
            "whole_scene_count": len(whole),
            "per_cell_count": len(per_cell),
            "insufficient_count": len(unknown),
            "over_count": len(over),
            "missed_count": len(missed),
            "extra_count": len(extra),
            "pending_mismatch_count": len(pending_mismatch),
            "whole_scene_review": sorted(whole),
            "per_cell_review": sorted(per_cell),
            "expected_review": sorted(expected_review),
            "insufficient": sorted(unknown),
            "over_reminders": over,
            "missed_reminders": missed,
            "extra_reminders": extra,
            "pending_mismatch": pending_mismatch,
        })

    whole_total = sum(r["whole_scene_count"] for r in rows)
    per_cell_total = sum(r["per_cell_count"] for r in rows)
    over_total = sum(r["over_count"] for r in rows)
    missed_total = sum(r["missed_count"] for r in rows)
    extra_total = sum(r["extra_count"] for r in rows)
    pending_mismatch_total = sum(r["pending_mismatch_count"] for r in rows)
    insufficient_total = sum(r["insufficient_count"] for r in rows)
    known_whole = whole_total - insufficient_total
    reduction_rate = round(over_total / known_whole, 4) if known_whole else 0.0
    return {
        "schema": "review-value-compare-20.v1",
        "scenarios": rows,
        "totals": {
            "scenario_count": len(rows),
            "whole_scene_reminders_total": whole_total,
            "per_cell_reminders_total": per_cell_total,
            "insufficient_held_total": insufficient_total,
            "over_reminders_eliminated": over_total,
            "missed_reminders": missed_total,
            "extra_reminders": extra_total,
            "pending_mismatch_total": pending_mismatch_total,
            "over_reminder_reduction_rate_on_known_masks": reduction_rate,
        },
    }


def write_reports(batch_dir: Path, summary: dict) -> dict:
    batch_dir.mkdir(parents=True, exist_ok=True)
    json_path = batch_dir / "T08_technical_compare.json"
    json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    csv_path = batch_dir / "T08_technical_compare.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["case", "asset", "whole_scene", "per_cell",
                         "insufficient", "over_reminders", "missed_reminders"])
        for row in summary["cases"]:
            writer.writerow([row["case"], row["asset"],
                             "|".join(row["whole_scene_review"]),
                             "|".join(row["per_cell_review"]),
                             "|".join(row["insufficient"]),
                             row["over_count"], row["missed_count"]])
    ext = summary.get("extended_20") or {}
    ext_csv_path = batch_dir / "T08_technical_compare_20.csv"
    with ext_csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["seq", "case", "desc", "asset", "whole_scene_count",
                         "per_cell_count", "insufficient_count", "over_reminders", "missed_reminders"])
        for row in ext.get("scenarios") or []:
            writer.writerow([row["seq"], row["case"], row["desc"], row["asset"],
                             row["whole_scene_count"], row["per_cell_count"],
                             row["insufficient_count"], row["over_count"], row["missed_count"]])
    return {"json": str(json_path), "csv": str(csv_path), "csv_20": str(ext_csv_path)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-dir", required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="t08-") as tmp:
        summary = evaluate(Path(tmp))
    paths = write_reports(Path(args.batch_dir), summary)
    print(json.dumps({**paths, "totals": summary["totals"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
