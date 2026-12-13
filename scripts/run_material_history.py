"""R02 历史摘要冻结与恢复重放：旧版本、旧事实、旧提醒与签收记录逐个对照。

用法：python scripts/run_material_history.py --out <目录>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import case_store, db, material_impact, warning_store  # noqa: E402

PLAN = ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     default=str).encode("utf-8")).hexdigest()


def _payload(change_id: str, fixture: dict, **overrides) -> dict:
    raw = next(item for item in fixture["corrections"] if item["id"] == change_id)
    payload = {
        **raw,
        "change_id": change_id,
        "from_version": raw.get("from_version", raw.get("from")),
        "to_version": raw.get("to_version", raw.get("to")),
        "reason": "valid_area", "source": "fixture", "region": "demo",
        "effective_at": fixture["as_of"], "available_at": fixture["as_of"],
    }
    payload.update(overrides)
    return payload


def _freeze(store: material_impact.ImpactStore) -> dict:
    return {
        "revisions": {key: _digest({
            "payload_digest": value.get("payload_digest"),
            "status": value.get("status"),
            "from_version": value.get("from_version"),
            "to_version": value.get("to_version"),
            "remove_valid": value.get("remove_valid"),
        }) for key, value in sorted(store.state["revisions"].items())},
        "alerts": {key: _digest({
            "event_id": value.get("event_id"), "fact_id": value.get("fact_id"),
            "support_status": value.get("support_status"),
            "plan_version": value.get("plan_version"),
            "requires_review": value.get("requires_review"),
        }) for key, value in sorted(store.state["alerts"].items())},
        "pointers": {key: {"version": value.get("version")}
                     for key, value in sorted(store.state["assets"].items())},
        "alert_count": len(store.state["alerts"]),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    fixture = json.loads((PLAN / "02_更正回放输入.json").read_text(encoding="utf-8"))
    index = material_impact.build_impact_index({
        "business_run_id": fixture["batch"], "region": "demo",
        "as_of": fixture["as_of"], "events": fixture["events"]})

    base_path = out / "history_store.json"
    if base_path.exists():
        base_path.unlink()
    store = material_impact.ImpactStore(base_path)
    store.ingest(_payload("cx2", fixture), index=index)
    baseline = _freeze(store)

    duplicate = store.ingest(_payload("cx2", fixture), index=index)
    after_duplicate = _freeze(store)

    order_path = out / "history_order_store.json"
    if order_path.exists():
        order_path.unlink()
    ordered = material_impact.ImpactStore(order_path)
    waiting = ordered.ingest(_payload("cx3", fixture), index=index)
    applied = ordered.ingest(_payload("cx2", fixture), index=index)
    after_order = _freeze(ordered)

    backup = out / "history_backup.json"
    shutil.copy2(base_path, backup)
    store.ingest(_payload("cx2copy", fixture), index=index)
    frozen_at_baseline = _freeze(store)
    shutil.copy2(backup, base_path)
    restored = material_impact.ImpactStore(base_path)
    after_restore = _freeze(restored)

    tmp = Path(tempfile.mkdtemp(prefix="history-ack-"))
    db.DB_PATH = tmp / "police.db"
    case_store.INSTANCE = tmp
    case_store.EVIDENCE_DIR = tmp / "evidence"
    case_store.init_db()
    warning_store.init_db()
    actor = {"id": 7, "username": "reviewer_a", "role": "reviewer"}
    first = warning_store.record_material_ack(
        change_id="cx2", event_id="B", decision="request_review", note=None,
        expected_version=0, idempotency_key="hist-key-1", actor=actor,
        region="demo", run_id="fixture-m1")
    again = warning_store.record_material_ack(
        change_id="cx2", event_id="B", decision="request_review", note=None,
        expected_version=0, idempotency_key="hist-key-1", actor=actor,
        region="demo", run_id="fixture-m1")
    fields = ("ack_id", "version", "decision", "request_digest")
    ack_digest = _digest({key: first["ack"][key] for key in fields})
    ack_digest_again = _digest({key: again["ack"][key] for key in fields})

    objects = []
    for key in sorted(baseline["revisions"]):
        objects.append({
            "object": f"revision:{key}",
            "before": baseline["revisions"][key],
            "after": after_duplicate["revisions"].get(key),
            "same": baseline["revisions"][key] == after_duplicate["revisions"].get(key),
            "version": restored.state["revisions"].get(key, {}).get("to_version"),
        })
    for key in sorted(baseline["alerts"]):
        objects.append({
            "object": f"alert:{key}",
            "before": baseline["alerts"][key],
            "after": after_duplicate["alerts"].get(key),
            "same": baseline["alerts"][key] == after_duplicate["alerts"].get(key),
        })
    result = {
        "schema": "material-history-v1",
        "objects": objects,
        "steps": {
            "duplicate": {"status": duplicate["status"],
                          "alert_count": after_duplicate["alert_count"]},
            "out_of_order": {"waiting": waiting["status"], "applied": applied["status"],
                             "reconciled": [item["change_id"]
                                            for item in applied.get("reconciled") or []],
                             "alert_count": after_order["alert_count"]},
            "restore": {"before_bad": frozen_at_baseline["alert_count"],
                        "after_restore": after_restore["alert_count"],
                        "pointers": after_restore["pointers"]},
        },
        "ack": {"first_digest": ack_digest, "retry_digest": ack_digest_again,
                "idempotent": ack_digest == ack_digest_again,
                "created_retry": again["created"]},
        "checks": {
            "history_unchanged": all(item["same"] for item in objects),
            "no_duplicate_alerts": baseline["alert_count"] == after_duplicate["alert_count"],
            "restore_matches_baseline": after_restore["alerts"] == baseline["alerts"],
            "no_lost_updates": after_order["alert_count"] >= baseline["alert_count"],
        },
    }
    (out / "history.json").write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    print(json.dumps(result["checks"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
