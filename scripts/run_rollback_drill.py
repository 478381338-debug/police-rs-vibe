"""R07 本回滚演练：临时库中冻结影响、提醒、计划与回执，恢复后逐项比对。

用法：python scripts/run_rollback_drill.py --out <目录>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import case_store, db, material_impact, review_planner, warning_store  # noqa: E402

PLAN = ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     default=str).encode("utf-8")).hexdigest()


def _payload(change_id: str, fixture: dict) -> dict:
    raw = next(item for item in fixture["corrections"] if item["id"] == change_id)
    return {
        **raw,
        "change_id": change_id,
        "from_version": raw.get("from_version", raw.get("from")),
        "to_version": raw.get("to_version", raw.get("to")),
        "reason": "valid_area", "source": "fixture", "region": "demo",
        "effective_at": fixture["as_of"], "available_at": fixture["as_of"],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    fixture = json.loads((PLAN / "02_更正回放输入.json").read_text(encoding="utf-8"))
    events = fixture["events"]
    index = material_impact.build_impact_index({
        "business_run_id": fixture["batch"], "region": "demo",
        "as_of": fixture["as_of"], "events": events})
    tmp = Path(tempfile.mkdtemp(prefix="rollback-"))
    db.DB_PATH = tmp / "police.db"
    case_store.INSTANCE = tmp
    case_store.EVIDENCE_DIR = tmp / "evidence"
    case_store.init_db()
    warning_store.init_db()

    store_path = out / "rollback_store.json"
    if store_path.exists():
        store_path.unlink()
    store = material_impact.ImpactStore(store_path)
    store.ingest(_payload("cx2", fixture), index=index)

    plan_events = [{
        **event, "id": event.get("id") or event.get("event_id"),
        "domain": "mining", "priority": "P1",
        "observed_at": fixture["as_of"][:10],
        "area_ha": 1.0, "observation_status": "ok",
        "activity_status": "变化线索（待核）",
        "compliance_status": "暂不评估（资料未取得）",
        "change_state": "归属未知",
        "window": "2025-01-01 至 2026-12-12",
        "quality": {"resolution_m": 10, "valid_ratio": 0.5},
        "images": {"status": "ok", "scene_ids": [], "scene_date": None},
        "corroboration": {"missing": []}, "next_checks": [],
    } for event in events]
    plan = review_planner.build_plan(
        plan_events, run_id="fixture-m1", release_id="demo-release-v1",
        budget={"image_scenes": 1, "analyst_minutes": 30, "field_hours": 0})
    actor = {"id": 7, "username": "reviewer_a", "role": "reviewer"}
    first = warning_store.record_material_ack(
        change_id="cx2", event_id="B", decision="request_review", note=None,
        expected_version=0, idempotency_key="drill-key-1", actor=actor,
        region="demo", run_id="fixture-m1")

    def freeze() -> dict:
        return {
            "i01": store.impact("cx2", visible_events={"A", "B", "C"})["review_event_ids"],
            "alerts": len(store.state["alerts"]),
            "revisions": sorted(store.state["revisions"]),
            "plan_digest": plan.get("snapshot_digest"),
            "plan_actions": [item.get("action_id") for item in plan.get("selected") or []],
            "acks": [(row["ack_id"], row["version"])
                     for row in warning_store.list_material_acks(change_id="cx2")],
        }

    baseline = freeze()
    backup = out / "rollback_backup.json"
    shutil.copy2(store_path, backup)

    # 注入无效更正 + 复核超时（未配置云端 → unresolved）
    store.ingest({**_payload("cx_unknown", fixture), "from_version": 2, "to_version": 3},
                 index=index)
    from app import dispute_review

    timeout_review = dispute_review.reviewer_cloud(
        {"facts": [{"event_id": "B"}], "evidence": {"impact_status": "support_changed"}},
        actor)
    polluted = freeze()

    # 暂停新提醒：停止接纳并以备份覆盖
    shutil.copy2(backup, store_path)
    restored = material_impact.ImpactStore(store_path)
    store = restored
    replay = review_planner.build_plan(
        plan_events, run_id="fixture-m1", release_id="demo-release-v1",
        budget={"image_scenes": 1, "analyst_minutes": 30, "field_hours": 0})
    after = freeze()
    # 重复签收：原样重试必须仍只有一条
    retry = warning_store.record_material_ack(
        change_id="cx2", event_id="B", decision="request_review", note=None,
        expected_version=0, idempotency_key="drill-key-1", actor=actor,
        region="demo", run_id="fixture-m1")

    result = {
        "schema": "rollback-drill-v1",
        "scope": "local_only（临时 SQLite 与本地材料库；云端回滚未演练）",
        "baseline": baseline,
        "polluted": polluted,
        "after_restore": after,
        "checks": {
            "impact_unchanged": baseline["i01"] == after["i01"],
            "alerts_unchanged": baseline["alerts"] == after["alerts"],
            "revisions_restored": baseline["revisions"] == after["revisions"],
            "plan_replay_stable": baseline["plan_digest"] == after["plan_digest"]
            and replay.get("snapshot_digest") == baseline["plan_digest"],
            "no_duplicate_acks": len(after["acks"]) == len(baseline["acks"]) == 1,
            "ack_retry_idempotent": retry["created"] is False,
        },
        "timeout_review": {"status": timeout_review.get("status"),
                          "engine": timeout_review.get("engine")},
        "stop_conditions": [
            "影响集合或提醒数变化 → 停止新提醒接纳并恢复备份",
            "计划摘要变化 → 停止回放，检查 policy/workflow 版本",
            "出现重复签收 → 停止写入并核对幂等键",
        ],
        "elapsed_s": round(time.monotonic() - started, 2),
    }
    (out / "rollback_check.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result["checks"], ensure_ascii=False))
    return 0 if all(result["checks"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
