"""F05 回滚演练：坏包隔离 → 显式回退上一完整版本，核对回执与队列。

只用临时目录、临时 SQLite；不触达正式库或生产发布目录。输出 rollback.json。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FULL = "yt-nrt-20261214-190000-cdse"
BELT_OLD = "yt-nrt-20261214-191000-openw"
BELT_BAD = "yt-nrt-20261214-192000-openw"


def _candidate(event_id: str) -> dict:
    return {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [
        [[120.2, 37.2], [120.21, 37.2], [120.21, 37.21], [120.2, 37.21], [120.2, 37.2]]]},
        "properties": {"id": event_id, "area_m2_utm32651": 5000.0, "area_ha": 0.5}}


def _event(event_id: str) -> dict:
    return {"id": event_id, "domain": "land", "observation_status": "valid",
            "activity_status": "变化线索（待核）", "compliance_status": "许可待核",
            "disposition_status": "待研判", "priority": "P2", "area_ha": 3.0,
            "confirmed_date": "2026-11-20", "geometry": _candidate(event_id)["geometry"]}


def run(out: Path) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="f05-rollback-", dir=ROOT / ".tmp"))
    os.environ.update({
        "POLICE_INSTANCE_DIR": str(tmp), "POLICE_DB_PATH": str(tmp / "police.db"),
        "POLICE_EVIDENCE_DIR": str(tmp / "evidence"),
        "YANTAI_RELEASE_DIR": str(tmp / "releases"),
        "YANTAI_SITE_TRACKS": str(tmp / "site_tracks.json"),
        "POLICE_DEMO_MODE": "1", "POLICE_AGENT_LLM_ENABLED": "0",
        "POLICE_AGENT_RUNTIME_MODE": "local_multi",
    })
    from app import case_store, warning_store, yantai_release

    case_store.init_db()
    warning_store.init_db()

    def publish(run_id: str, trigger: str) -> dict:
        return yantai_release.publish(
            run_id=run_id, trigger=trigger, source_as_of="2026-11-20",
            scenes=[], observations=[], candidates=[_candidate("E1")],
            events=[_event("E1")], sync_db=True)

    steps: list[dict] = []
    steps.append({"step": "publish_full", "ok": publish(FULL, "cdse")["ok"]})
    steps.append({"step": "publish_belt_old", "ok": publish(BELT_OLD, "open-watch-manual")["ok"]})

    with case_store.write_conn() as conn:
        conn.execute(
            "INSERT INTO material_review_acks(ack_id, change_id, event_id, decision,"
            " note, version, idempotency_key, actor_id, actor_name, expected_version,"
            " request_digest, region, run_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("ACK-DRILL-1", "CASE-LOCAL", "E1", "reuse", "演练回执", 2,
             "idem-drill-1", 7, "reviewer_a", 1, "digest", "yantai", BELT_OLD,
             "2026-12-14T00:00:00+08:00"))
    ack_before = _ack_rows()

    original = yantai_release._write_txn

    def crash(txn):
        if txn.get("status") == "COMMITTED" and txn.get("run_id") == BELT_BAD:
            raise SystemExit("模拟断电：指针已切、日志未写")
        return original(txn)

    yantai_release._write_txn = crash
    try:
        publish(BELT_BAD, "open-watch-manual")
    except SystemExit:
        pass
    finally:
        yantai_release._write_txn = original

    bad_dir = yantai_release.RELEASE_BASE / BELT_BAD
    (bad_dir / "events_snapshot.json").write_text("{}", encoding="utf-8")
    actions = yantai_release.recover_incomplete_transactions()
    blocked_status = next((t.get("status") for t in yantai_release._pending_txns()
                           if t.get("run_id") == BELT_BAD), None)
    steps.append({"step": "recover_blocked", "actions": actions,
                  "status": blocked_status,
                  "bad_dir_preserved": bad_dir.is_dir()})

    report = yantai_release.recover_release_slot(
        yantai_release.SLOT_MINING_BELT, actor={"username": "admin"},
        reason="F05 回滚演练：复核坏包后回退")
    ack_after = _ack_rows()
    slots = yantai_release.status()["slots"]
    db_rows = _db_rows()
    again = yantai_release.recover_incomplete_transactions()
    steps.append({"step": "recover_slot", "ok": report.get("ok"),
                  "target": report.get("target_run_id"),
                  "superseded": report.get("superseded_run_id"),
                  "health_ok": (report.get("health") or {}).get("ok")})
    steps.append({"step": "second_recovery", "actions": again,
                  "blocked_read": yantai_release.is_release_blocked(BELT_BAD),
                  "bad_dir_preserved": bad_dir.is_dir()})

    result = {
        "run_id": "fix-20261214-135336-f96cc8",
        "scenario": "坏包隔离 -> 显式回退上一完整版本 -> 回执/队列/指针复核",
        "steps": steps,
        "slot_active": slots.get(yantai_release.SLOT_MINING_BELT, {}).get("active_run_id"),
        "full_slot_active": slots.get(yantai_release.SLOT_FULL_LAND, {}).get("active_run_id"),
        "ack_before": ack_before,
        "ack_after": ack_after,
        "ack_preserved": ack_before == ack_after and bool(ack_before),
        "db_rows": db_rows,
        "db_note": "回滚只切展示指针，不回滚数据库历史；两批运行行均保留，队列按活动批次读取。",
        "bad_read_blocked": yantai_release.is_release_blocked(BELT_BAD),
        "bad_dir_preserved": bad_dir.is_dir(),
        "health_ok": yantai_release.release_health()["ok"],
    }
    result["passed"] = bool(
        result["slot_active"] == BELT_OLD
        and result["full_slot_active"] == FULL
        and result["ack_preserved"]
        and result["bad_read_blocked"]
        and result["bad_dir_preserved"]
        and result["health_ok"]
        and again == [])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: result[key] for key in
                      ("passed", "slot_active", "ack_preserved",
                       "bad_read_blocked", "health_ok")}, ensure_ascii=False))
    return result


def _ack_rows() -> list[dict]:
    from app import case_store

    with case_store.read_conn() as conn:
        rows = conn.execute(
            "SELECT ack_id, change_id, event_id, decision, version, run_id"
            " FROM material_review_acks ORDER BY ack_id").fetchall()
    return [dict(row) for row in rows]


def _db_rows() -> dict:
    from app import case_store

    with case_store.read_conn() as conn:
        runs = [dict(row) for row in conn.execute(
            "SELECT run_id, candidate_count FROM warning_runs ORDER BY run_id").fetchall()]
    return {"warning_runs": runs}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    result = run(Path(args.out))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
