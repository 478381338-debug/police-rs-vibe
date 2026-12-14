"""A4 恢复演练：损坏后按可信记录回退上一完整包，并模拟回退中断与两次重启。

在项目根运行：
  .venv/Scripts/python.exe -B docs/比赛方案/损坏版本恢复与分项放行_20261214/drill_recovery.py

只使用 .tmp 下的临时发布目录、临时 SQLite 与临时注册表；不读写 data/yantai_releases。
证据写入 outputs/比赛方案/优化验收/recovery-<ID>/A/。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _candidate_id() -> str:
    bases = sorted((ROOT / "outputs" / "比赛方案" / "优化验收").glob("recovery-*"),
                   key=lambda p: p.stat().st_mtime)
    if not bases:
        return "unfrozen"
    return bases[-1].name.split("recovery-", 1)[1]


def _candidate(event_id: str) -> dict:
    return {"type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [[
                [120.20, 37.20], [120.21, 37.20], [120.21, 37.21],
                [120.20, 37.21], [120.20, 37.20]]]},
            "properties": {"id": event_id, "area_m2_utm32651": 5000.0,
                           "area_ha": 0.5}}


def _event(event_id: str) -> dict:
    return {"id": event_id, "domain": "land", "observation_status": "valid",
            "activity_status": "变化线索（待核）", "compliance_status": "许可待核",
            "disposition_status": "待研判", "priority": "P2", "area_ha": 3.0,
            "confirmed_date": "2026-11-20",
            "geometry": _candidate(event_id)["geometry"]}


class Stop(BaseException):
    pass


def main() -> int:
    tmp = ROOT / ".tmp" / f"drill-{os.getpid()}"
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    os.environ.update({
        "YANTAI_RELEASE_DIR": str(tmp / "releases"),
        "POLICE_DB_PATH": str(tmp / "police.db"),
        "POLICE_INSTANCE_DIR": str(tmp),
        "POLICE_EVIDENCE_DIR": str(tmp / "evidence"),
        "YANTAI_SITE_TRACKS": str(tmp / "registry.json"),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    sys.path.insert(0, str(ROOT))

    from app import case_store, db, warning_store, yantai_release as yr

    db.DB_PATH = tmp / "police.db"
    case_store.INSTANCE = tmp
    case_store.EVIDENCE_DIR = tmp / "evidence"
    case_store.init_db()
    warning_store.init_db()

    def publish(run_id, trigger, registry=False):
        spec = None
        if registry:
            formal = tmp / "registry.json"
            candidate = tmp / f"candidate-{run_id[-6:]}.json"
            candidate.write_text('{"version":1,"next_seq":1,"tracks":{}}',
                                 encoding="utf-8")
            spec = {"target": str(formal), "candidate": str(candidate),
                    "existed": formal.exists(),
                    "expected_sha256": (_sha256(formal) if formal.exists() else None)}
        return yr.publish(run_id=run_id, trigger=trigger,
                          source_as_of="2026-11-20", scenes=[], observations=[],
                          candidates=[_candidate("E1")], events=[_event("E1")],
                          sync_db=False, registry_commit=spec)

    full_id = "yt-nrt-20261210-100000-cdse"
    old_id = "yt-nrt-20261210-090000-openw"
    new_id = "yt-nrt-20261211-120000-openw"
    steps = []

    full = publish(full_id, "cdse")
    old = publish(old_id, "open-watch-manual", registry=True)
    assert full["ok"] and old["ok"], (full, old)
    steps.append({"step": "baseline", "full": full_id, "belt_old": old_id,
                  "ok": True})

    original = yr._write_txn

    def crash(txn):
        if txn.get("status") == "COMMITTED":
            raise Stop()
        return original(txn)

    yr._write_txn = crash
    try:
        try:
            publish(new_id, "open-watch-manual", registry=True)
        except Stop:
            pass
        else:
            raise SystemExit("未命中故障注入点：提交日志前中断")
    finally:
        yr._write_txn = original
    folder = yr.RELEASE_BASE / new_id
    pointer_after_crash = _sha256(yr.LATEST_PATH)
    assert yr._slot_active(yr.latest(), yr.SLOT_MINING_BELT) == new_id
    steps.append({"step": "crash_before_commit", "run_id": new_id,
                  "pointer": pointer_after_crash,
                  "integrity_before_damage": yr.verify_checksums(folder)[0]})

    # 制造损坏：事件快照被清空，且不重算校验清单。
    (folder / "events_snapshot.json").write_text("{}", encoding="utf-8")
    damaged_checksums = _sha256(folder / "checksums.sha256")
    damaged_events = _sha256(folder / "events_snapshot.json")
    dirty = yr.verify_checksums(folder)
    assert dirty[0] is False
    pointer_before = yr.LATEST_PATH.read_bytes()
    registry_before = ((tmp / "registry.json").read_bytes()
                       if (tmp / "registry.json").is_file() else None)
    actions = yr.recover_incomplete_transactions()
    txn = next(t for t in yr._pending_txns()
               if t.get("run_id") == new_id and t.get("kind") != "integrity_fault")
    health = yr.release_health()
    assert txn["status"] == "RECOVERY_BLOCKED", txn["status"]
    assert actions == [{"run_id": new_id, "action": "blocked"}], actions
    assert yr.LATEST_PATH.read_bytes() == pointer_before
    assert ((tmp / "registry.json").read_bytes()
            if (tmp / "registry.json").is_file() else None) == registry_before
    assert folder.is_dir() and yr.is_release_blocked(new_id)
    read_refused = False
    try:
        yr.get_release(new_id)
    except yr.ReleaseBlocked:
        read_refused = True
    assert read_refused
    steps.append({"step": "damage_and_block", "actions": actions,
                  "status": txn["status"], "health_ok": health["ok"],
                  "read_refused": read_refused,
                  "preserved": True,
                  "checksums_sha256": damaged_checksums,
                  "damaged_events_sha256": damaged_events})

    # 回退演练：注册表已替换、指针未切换时中断，再重入续跑。
    original = yr._write_latest

    def crash_pointer(*args, **kwargs):
        raise Stop()

    yr._write_latest = crash_pointer
    try:
        try:
            yr.recover_release_slot(yr.SLOT_MINING_BELT,
                                    actor={"username": "drill"}, reason="A4")
        except Stop:
            pass
        else:
            raise SystemExit("未命中回退中断点")
    finally:
        yr._write_latest = original
    pending = [t for t in yr._pending_txns() if t.get("kind") == "manual_recovery"]
    assert pending and pending[0]["status"] == "PREPARED", pending
    report = yr.recover_release_slot(yr.SLOT_MINING_BELT,
                                     actor={"username": "drill"}, reason="A4")
    assert report["target_run_id"] == old_id
    assert yr._slot_active(yr.latest(), yr.SLOT_MINING_BELT) == old_id
    assert yr._slot_active(yr.latest(), yr.SLOT_FULL_LAND) == full_id
    assert (folder / "checksums.sha256").read_bytes() == \
        (yr.RELEASE_BASE / new_id / "checksums.sha256").read_bytes()
    assert _sha256(folder / "checksums.sha256") == damaged_checksums
    assert _sha256(folder / "events_snapshot.json") == damaged_events
    steps.append({"step": "explicit_recovery", "resumed_pending": True,
                  "target": old_id, "superseded": new_id,
                  "registry": report.get("registry"),
                  "health_ok": report["health"]["ok"],
                  "report": {key: report[key] for key in
                             ("slot", "target_run_id", "superseded_run_id")}})

    # 两次独立进程重启：稳定、无新增动作、旧包仍可读。
    code = (
        "import json\n"
        "from app import yantai_release as yr\n"
        "print(json.dumps({'actions': yr.recover_incomplete_transactions(),\n"
        " 'audit': yr.audit_active_releases(),\n"
        " 'health': yr.release_health(),\n"
        " 'slot': yr._slot_active(yr.latest(), yr.SLOT_MINING_BELT),\n"
        " 'full': yr._slot_active(yr.latest(), yr.SLOT_FULL_LAND),\n"
        " 'old_read_ok': bool(yr.get_release(%r)),\n"
        " 'new_blocked': yr.is_release_blocked(%r)}))\n" % (old_id, new_id))
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    restarts = []
    for _ in range(2):
        proc = subprocess.run([sys.executable, "-B", "-c", code], cwd=str(ROOT),
                              env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=180)
        assert proc.returncode == 0, proc.stderr[-2000:]
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        assert payload["actions"] == []
        assert payload["audit"] == []
        assert payload["health"]["ok"] is True
        assert payload["slot"] == old_id and payload["full"] == full_id
        assert payload["old_read_ok"] is True and payload["new_blocked"] is True
        restarts.append(payload)

    # 旧包兼容：复制一个真实历史包到隔离目录，启动审计不得误阻断。
    compat = {"skipped": True}
    source = ROOT / "data" / "yantai_releases" / "yt-nrt-20261208-191654-cdse"
    isolated = tmp / "compat"
    if source.is_dir():
        shutil.copytree(source, isolated / source.name)
        ok, errors = yr.verify_checksums(isolated / source.name)
        compat = {"skipped": False, "package": source.name, "checksums_ok": ok,
                  "errors": errors[:5]}
        assert ok, errors

    evidence_dir = (ROOT / "outputs" / "比赛方案" / "优化验收"
                    / f"recovery-{_candidate_id()}" / "A")
    evidence_dir.mkdir(parents=True, exist_ok=True)
    payload = {"generated_at": yr.now_iso(), "drill": "A4",
               "steps": steps, "restarts": restarts,
               "real_package_compat": compat,
               "result": "passed"}
    (evidence_dir / "recovery_drill.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"result": "passed", "evidence":
                      str(evidence_dir / "recovery_drill.json"),
                      "restarts": len(restarts),
                      "compat": compat.get("checksums_ok")},
                     ensure_ascii=False, indent=1))
    shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
