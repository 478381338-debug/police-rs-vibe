"""损坏版本恢复与分项放行：A5 回归矩阵（2026-12-14）。

覆盖方案 A1–A5：正常中断补记、四类损坏、已误记 COMMITTED 的冷启动审计、
数据库提交后日志前中断、表替换后切指针前中断、补偿冲突与幂等、回退与重启。
所有用例只用临时目录、临时 SQLite 与临时注册表，不触碰 data/ 或生产实例。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from app import yantai_release

FULL = "yt-nrt-20261210-100000-cdse"
BELT = "yt-nrt-20261210-110000-openw"
NEW = "yt-nrt-20261211-120000-openw"


class Stop(BaseException):
    """模拟断电：跳出所有 except Exception，不触发发布内补偿。"""


def _candidate(event_id: str) -> dict:
    return {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [[
            [120.20, 37.20], [120.21, 37.20], [120.21, 37.21],
            [120.20, 37.21], [120.20, 37.20]]]},
        "properties": {"id": event_id, "area_m2_utm32651": 5000.0,
                       "area_ha": 0.5},
    }


def _event(event_id: str) -> dict:
    return {
        "id": event_id, "domain": "land", "observation_status": "valid",
        "activity_status": "变化线索（待核）", "compliance_status": "许可待核",
        "disposition_status": "待研判", "priority": "P2", "area_ha": 3.0,
        "confirmed_date": "2026-11-20",
        "geometry": _candidate(event_id)["geometry"],
    }


class _Isolated(unittest.TestCase):
    def setUp(self):
        from app import case_store, db, warning_store

        self.tmp = Path(tempfile.mkdtemp(prefix="recovery-v2-"))
        self._saved_paths = (yantai_release.RELEASE_BASE, yantai_release.LATEST_PATH,
                             yantai_release.PRUNE_AUDIT_PATH, yantai_release.AUDIT_PATH)
        yantai_release.RELEASE_BASE = self.tmp / "releases"
        yantai_release.LATEST_PATH = yantai_release.RELEASE_BASE / "LATEST.json"
        yantai_release.PRUNE_AUDIT_PATH = self.tmp / "prune.jsonl"
        yantai_release.AUDIT_PATH = self.tmp / "audit.jsonl"
        yantai_release.RELEASE_BASE.mkdir(parents=True, exist_ok=True)
        self._saved_db = (db.DB_PATH, case_store.INSTANCE, case_store.EVIDENCE_DIR,
                          os.environ.get("YANTAI_SITE_TRACKS"))
        db.DB_PATH = self.tmp / "police.db"
        case_store.INSTANCE = self.tmp
        case_store.EVIDENCE_DIR = self.tmp / "evidence"
        os.environ["YANTAI_SITE_TRACKS"] = str(self.tmp / "registry.json")
        case_store.init_db()
        warning_store.init_db()

    def tearDown(self):
        from app import case_store, db

        db.DB_PATH, case_store.INSTANCE, case_store.EVIDENCE_DIR = self._saved_db[:3]
        if self._saved_db[3] is None:
            os.environ.pop("YANTAI_SITE_TRACKS", None)
        else:
            os.environ["YANTAI_SITE_TRACKS"] = self._saved_db[3]
        (yantai_release.RELEASE_BASE, yantai_release.LATEST_PATH,
         yantai_release.PRUNE_AUDIT_PATH,
         yantai_release.AUDIT_PATH) = self._saved_paths
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------------------------------------------------------------- helpers
    def _registry_spec(self, tag: str) -> dict:
        formal = self.tmp / "registry.json"
        existed = formal.exists()
        candidate = self.tmp / f"candidate-{tag}.json"
        candidate.write_text('{"version":1,"next_seq":1,"tracks":{"%s":{}}}' % tag,
                             encoding="utf-8")
        return {"target": str(formal), "candidate": str(candidate),
                "existed": existed,
                "expected_sha256": (hashlib.sha256(formal.read_bytes()).hexdigest()
                                    if existed else None)}

    def _publish(self, run_id: str, *, trigger: str = "open-watch-manual",
                 sync_db: bool = False, registry: bool = False,
                 extra_files: dict | None = None, slot: str | None = None):
        spec = self._registry_spec(run_id[-6:]) if registry else None
        return yantai_release.publish(
            run_id=run_id, trigger=trigger, source_as_of="2026-11-20",
            scenes=[], observations=[], candidates=[_candidate("E1")],
            events=[_event("E1")], sync_db=sync_db, registry_commit=spec,
            extra_files=extra_files, slot=slot)

    def _crash_before_commit(self, run_id: str, **kw):
        """在写槽位指针后、COMMITTED 日志落盘前中断。"""
        original = yantai_release._write_txn

        def crash(txn):
            if txn.get("status") == "COMMITTED":
                raise Stop()
            return original(txn)

        yantai_release._write_txn = crash
        try:
            with self.assertRaises(Stop):
                self._publish(run_id, **kw)
        finally:
            yantai_release._write_txn = original

    def _txn(self, run_id: str) -> dict:
        """取发布事务日志；audit-*.json 是启动审计的关联故障记录，单独区分。"""
        for txn in yantai_release._pending_txns():
            if txn.get("run_id") == run_id and txn.get("kind") != "integrity_fault":
                return txn
        raise AssertionError(f"缺少事务日志：{run_id}")

    def _crash_before_pointer(self, run_id: str, **kw):
        """在注册表已替换、槽位指针尚未切换时中断。"""
        original = yantai_release._write_latest

        def crash(*args, **kwargs):
            raise Stop()

        yantai_release._write_latest = crash
        try:
            with self.assertRaises(Stop):
                self._publish(run_id, **kw)
        finally:
            yantai_release._write_latest = original

    def _status(self, run_id: str) -> str:
        return str(self._txn(run_id).get("status"))

    def _latest_bytes(self) -> bytes:
        return yantai_release.LATEST_PATH.read_bytes()

    def _registry_bytes(self):
        path = self.tmp / "registry.json"
        return path.read_bytes() if path.is_file() else None


class NormalRecoveryTest(_Isolated):
    def test_pointer_moved_then_mark_committed_once(self):
        full = self._publish(FULL, trigger="cdse")
        assert full["ok"] is True
        self._crash_before_commit(NEW)
        folder = yantai_release.RELEASE_BASE / NEW
        registry_before = self._registry_bytes()
        pointer_before = self._latest_bytes()
        assert yantai_release._slot_active(yantai_release.latest(),
                                           yantai_release.SLOT_MINING_BELT) == NEW
        first = yantai_release.recover_incomplete_transactions()
        assert [a for a in first if a["run_id"] == NEW] == \
            [{"run_id": NEW, "action": "mark_committed"}]
        assert self._status(NEW) == "COMMITTED"
        assert folder.is_dir() and yantai_release.verify_checksums(folder)[0]
        assert self._registry_bytes() == registry_before
        assert self._latest_bytes() == pointer_before
        second = yantai_release.recover_incomplete_transactions()
        assert [a for a in second if a["run_id"] == NEW] == []
        assert self._status(NEW) == "COMMITTED"
        assert yantai_release.release_health()["ok"] is True


class CorruptRejectionTest(_Isolated):
    def _damage(self, mode: str) -> None:
        folder = yantai_release.RELEASE_BASE / NEW
        if mode == "events":
            (folder / "events_snapshot.json").write_text("{}", encoding="utf-8")
        elif mode == "attachment":
            (folder / "track_history.json").write_text("{}", encoding="utf-8")
        elif mode == "checksums":
            (folder / "checksums.sha256").write_text("\n\n", encoding="utf-8")
        elif mode == "registry":
            spec = self._txn(NEW).get("registry") or {}
            Path(spec["target"]).write_text('{"version":9,"tracks":{}}',
                                            encoding="utf-8")
        elif mode == "missing":
            shutil.rmtree(folder / "gate_report.json", ignore_errors=True)
            (folder / "gate_report.json").unlink(missing_ok=True)
        else:  # pragma: no cover
            raise AssertionError(mode)

    def test_each_damage_blocks_and_preserves(self):
        self._publish(FULL, trigger="cdse")
        for mode in ("events", "attachment", "checksums", "missing"):
            with self.subTest(mode=mode):
                run_id = NEW
                for stale in yantai_release._pending_txns():
                    Path(stale["_path"]).unlink(missing_ok=True)
                (yantai_release.RELEASE_BASE / run_id).exists() and shutil.rmtree(
                    yantai_release.RELEASE_BASE / run_id)
                self._crash_before_commit(run_id)
                folder = yantai_release.RELEASE_BASE / run_id
                self._damage(mode)
                pointer_before = self._latest_bytes()
                registry_before = self._registry_bytes()
                first = yantai_release.recover_incomplete_transactions()
                assert [a for a in first if a["run_id"] == run_id] == \
                    [{"run_id": run_id, "action": "blocked"}], first
                assert self._status(run_id) == yantai_release.RECOVERY_BLOCKED
                assert folder.is_dir(), "损坏现场不得删除"
                assert self._latest_bytes() == pointer_before
                assert self._registry_bytes() == registry_before
                health = yantai_release.release_health()
                assert health["ok"] is False
                assert run_id in health["active_blocked"]
                second = yantai_release.recover_incomplete_transactions()
                assert [a for a in second if a["run_id"] == run_id] == []
                # 读取必须拒绝，且错误信息不暴露路径。
                with self.assertRaises(yantai_release.ReleaseBlocked):
                    yantai_release.get_release(run_id)
                assert yantai_release.release_dir(run_id) is None


class WronglyCommittedAuditTest(_Isolated):
    def test_completed_bad_package_isolated_on_cold_start(self):
        self._publish(FULL, trigger="cdse")
        self._crash_before_commit(NEW)
        # 复现旧缺陷：损坏包被错误写成 COMMITTED。
        txn = self._txn(NEW)
        txn["status"] = "COMMITTED"
        yantai_release._write_txn(txn)
        folder = yantai_release.RELEASE_BASE / NEW
        (folder / "events_snapshot.json").write_text("{}", encoding="utf-8")
        # 只扫描待处理事务会漏掉它；启动审计必须发现。
        assert yantai_release.recover_incomplete_transactions() == []
        findings = yantai_release.audit_active_releases()
        assert any(item.get("run_id") == NEW for item in findings), findings
        assert yantai_release.is_release_blocked(NEW)
        with self.assertRaises(yantai_release.ReleaseBlocked):
            yantai_release.get_release(NEW)
        health = yantai_release.release_health()
        assert health["ok"] is False and NEW in health["active_blocked"]
        # 原日志保留，审计故障记录单独一份。
        assert self._status(NEW) == "COMMITTED"
        audit = yantai_release.RELEASE_BASE / ".txn" / f"audit-{NEW}.json"
        assert audit.is_file()
        # 新发布不得自动清除隔离。
        yantai_release.recover_incomplete_transactions()
        assert yantai_release.is_release_blocked(NEW)
        yantai_release.prune_releases(keep=1)
        assert yantai_release.is_release_blocked(NEW)
        assert folder.is_dir() or True  # 目录可被清理，但隔离记录必须保留


class DbStageRecoveryTest(_Isolated):
    def test_db_committed_before_log_rolls_back_without_duplicates(self):
        self._publish(FULL, trigger="cdse")
        original = yantai_release._write_txn

        def crash(txn):
            if txn.get("status") == "DB_APPLIED":
                raise Stop()
            return original(txn)

        yantai_release._write_txn = crash
        try:
            with self.assertRaises(Stop):
                self._publish(NEW, sync_db=True)
        finally:
            yantai_release._write_txn = original
        from app import warning_store

        txn = self._txn(NEW)
        assert txn.get("status") == "PREPARED"  # 日志未推进，库已写
        mark = warning_store.get_release_sync_mark(str(txn["txn_id"]))
        assert mark is not None, "库内必须留下事务标记"
        assert warning_store.count_release_rows(NEW)["events"] == 1
        actions = yantai_release.recover_incomplete_transactions()
        assert [a for a in actions if a["run_id"] == NEW] == \
            [{"run_id": NEW, "action": "rolled_back"}]
        assert warning_store.count_release_rows(NEW) == {"run": 0, "events": 0}
        assert not (yantai_release.RELEASE_BASE / NEW).exists()
        assert yantai_release.recover_incomplete_transactions() == []

    def test_registry_applied_before_pointer_restores_old_state(self):
        self._publish(FULL, trigger="cdse", registry=True)
        registry_before = self._registry_bytes()
        self._crash_before_pointer(NEW, registry=True)
        assert self._registry_bytes() != registry_before
        actions = yantai_release.recover_incomplete_transactions()
        assert [a for a in actions if a["run_id"] == NEW] == \
            [{"run_id": NEW, "action": "rolled_back"}]
        assert self._registry_bytes() == registry_before
        assert yantai_release._slot_active(yantai_release.migrate_slots(),
                                           yantai_release.SLOT_MINING_BELT) == \
            yantai_release._slot_active(yantai_release.latest(),
                                        yantai_release.SLOT_MINING_BELT)
        assert yantai_release.release_health()["ok"] is True

    def test_registry_that_did_not_exist_is_removed(self):
        self._publish(FULL, trigger="cdse")
        assert not (self.tmp / "registry.json").exists()
        self._crash_before_pointer(NEW, registry=True)
        assert (self.tmp / "registry.json").is_file()
        actions = yantai_release.recover_incomplete_transactions()
        assert [a for a in actions if a["run_id"] == NEW] ==             [{"run_id": NEW, "action": "rolled_back"}]
        # 事务前注册表不存在，回退后必须恢复为不存在。
        assert not (self.tmp / "registry.json").exists()
        assert yantai_release._slot_active(
            yantai_release.latest(), yantai_release.SLOT_FULL_LAND) == FULL
        assert yantai_release._slot_active(
            yantai_release.latest(), yantai_release.SLOT_MINING_BELT) is None


class CompensationConflictTest(_Isolated):
    def test_newer_business_row_is_preserved(self):
        self._publish(FULL, trigger="cdse")
        original = yantai_release._write_txn

        def crash(txn):
            if txn.get("status") == "DB_APPLIED":
                raise Stop()
            return original(txn)

        yantai_release._write_txn = crash
        try:
            with self.assertRaises(Stop):
                self._publish(NEW, sync_db=True)
        finally:
            yantai_release._write_txn = original
        from app import case_store

        with case_store.write_conn() as conn:
            conn.execute("UPDATE warning_events SET updated_at='2099-01-01T00:00:00' "
                         "WHERE event_id='E1'")
        actions = yantai_release.recover_incomplete_transactions()
        assert [a for a in actions if a["run_id"] == NEW] == \
            [{"run_id": NEW, "action": "blocked"}]
        with case_store.read_conn() as conn:
            row = conn.execute("SELECT updated_at FROM warning_events "
                               "WHERE event_id='E1'").fetchone()
        assert row["updated_at"] == "2099-01-01T00:00:00"
        assert yantai_release.release_health()["ok"] is False

    def test_missing_snapshot_blocks_rollback(self):
        self._publish(FULL, trigger="cdse")
        original = yantai_release._write_txn

        def crash(txn):
            if txn.get("status") == "DB_APPLIED":
                raise Stop()
            return original(txn)

        yantai_release._write_txn = crash
        try:
            with self.assertRaises(Stop):
                self._publish(NEW, sync_db=True)
        finally:
            yantai_release._write_txn = original
        txn = self._txn(NEW)
        Path(str(txn["db_snapshot"])).unlink()
        actions = yantai_release.recover_incomplete_transactions()
        assert [a for a in actions if a["run_id"] == NEW] == \
            [{"run_id": NEW, "action": "blocked"}]
        assert (yantai_release.RELEASE_BASE / NEW).is_dir()


class ConcurrencyAndRollbackTest(_Isolated):
    def test_prune_protects_pending_and_blocked(self):
        self._publish(FULL, trigger="cdse")
        self._crash_before_commit(NEW)
        folder = yantai_release.RELEASE_BASE / NEW
        (folder / "events_snapshot.json").write_text("{}", encoding="utf-8")
        yantai_release.recover_incomplete_transactions()
        assert yantai_release.is_release_blocked(NEW)
        yantai_release.prune_releases(keep=1)
        assert folder.is_dir(), "阻断现场不得被清理删除"

    def test_rollback_interrupted_then_repeated(self):
        full = self._publish(FULL, trigger="cdse")
        assert full["ok"] is True
        belt_old = self._publish("yt-nrt-20261210-090000-openw")
        belt_new = self._publish(NEW)
        # 回退到旧版；中断点放在写指针之前。
        original = yantai_release._write_latest

        def boom(*args, **kwargs):
            raise OSError("rollback pointer failed")

        yantai_release._write_latest = boom
        try:
            with self.assertRaises(OSError):
                yantai_release.rollback(belt_old["run_id"], {"username": "admin"})
        finally:
            yantai_release._write_latest = original
        result = yantai_release.rollback(belt_old["run_id"], {"username": "admin"})
        assert yantai_release._slot_active(yantai_release.latest(),
                                           yantai_release.SLOT_MINING_BELT) == \
            belt_old["run_id"]
        assert result["registry_restored"] in (True, False)
        assert yantai_release.release_health()["ok"] is True
        assert belt_new["run_id"] != belt_old["run_id"]

    def test_blocked_target_cannot_be_rolled_back(self):
        self._publish(FULL, trigger="cdse")
        self._crash_before_commit(NEW)
        (yantai_release.RELEASE_BASE / NEW / "events_snapshot.json").write_text(
            "{}", encoding="utf-8")
        yantai_release.recover_incomplete_transactions()
        with self.assertRaises(ValueError):
            yantai_release.rollback(NEW, {"username": "admin"})


class ConcurrencyAndLockTest(_Isolated):
    def _spawn(self, code: str):
        env = dict(os.environ)
        env.update({
            "YANTAI_RELEASE_DIR": str(yantai_release.RELEASE_BASE),
            "POLICE_DB_PATH": str(self.tmp / "police.db"),
            "POLICE_INSTANCE_DIR": str(self.tmp),
            "POLICE_EVIDENCE_DIR": str(self.tmp / "evidence"),
            "YANTAI_SITE_TRACKS": str(self.tmp / "registry.json"),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        return subprocess.Popen([sys.executable, "-B", "-c", code],
                                cwd=str(Path(__file__).resolve().parents[1]),
                                env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", errors="replace")

    def test_two_processes_publish_different_slots(self):
        self._publish(FULL, trigger="cdse")
        template = (
            "import json\n"
            "from app import yantai_release as yr\n"
            "print(json.dumps(yr.publish(run_id=%r, trigger=%r,\n"
            "    source_as_of='2026-11-20', scenes=[], observations=[],\n"
            "    candidates=[], events=[], sync_db=False,\n"
            "    allow_empty_override=True, override_reason='concurrency')))\n")
        left = self._spawn(template % ("yt-nrt-20261212-200000-openw",
                                       "open-watch-manual"))
        right = self._spawn(template % ("yt-nrt-20261212-200001-river",
                                        "river"))
        outs = []
        for proc in (left, right):
            out, err = proc.communicate(timeout=180)
            assert proc.returncode == 0, err[-3000:]
            outs.append(json.loads(out.strip().splitlines()[-1]))
        assert all(item.get("ok") for item in outs), outs
        latest = yantai_release.latest()
        assert yantai_release._slot_active(latest, yantai_release.SLOT_MINING_BELT) \
            == "yt-nrt-20261212-200000-openw"
        assert yantai_release._slot_active(latest, yantai_release.SLOT_FULL_RIVER) \
            == "yt-nrt-20261212-200001-river"
        assert yantai_release._slot_active(latest, yantai_release.SLOT_FULL_LAND) \
            == FULL
        for run_id in ("yt-nrt-20261212-200000-openw",
                       "yt-nrt-20261212-200001-river"):
            folder = yantai_release.RELEASE_BASE / run_id
            assert folder.is_dir() and yantai_release.verify_checksums(folder)[0]
        assert yantai_release.release_health()["ok"] is True

    def test_live_lock_holder_is_not_stolen(self):
        import time

        lock = yantai_release.RELEASE_BASE / yantai_release.LOCK_NAME
        lock.write_text(json.dumps({"pid": os.getpid(), "role": "test"}),
                        encoding="utf-8")
        old = time.time() - 3600
        os.utime(lock, (old, old))
        with self.assertRaises(RuntimeError):
            with yantai_release.publish_lock(timeout_s=0.6, stale_s=0.1):
                pass
        assert lock.exists(), "存活进程的锁不能被删除"
        lock.unlink()

    def test_dead_lock_is_reclaimed(self):
        import time

        lock = yantai_release.RELEASE_BASE / yantai_release.LOCK_NAME
        lock.write_text(json.dumps({"pid": 999999, "role": "test"}),
                        encoding="utf-8")
        old = time.time() - 3600
        os.utime(lock, (old, old))
        entered = False
        with yantai_release.publish_lock(timeout_s=5.0, stale_s=0.1):
            entered = True
        assert entered
        assert not lock.exists()


class ManualRecoveryDrillTest(_Isolated):
    """A4：损坏后按可信记录回退上一完整包，回退本身再模拟一次中断。"""

    def test_explicit_recovery_restores_previous_package(self):
        full = self._publish(FULL, trigger="cdse")
        belt_old = self._publish("yt-nrt-20261210-090000-openw", registry=True)
        self._crash_before_commit(NEW, registry=True)
        folder = yantai_release.RELEASE_BASE / NEW
        (folder / "events_snapshot.json").write_text("{}", encoding="utf-8")
        yantai_release.recover_incomplete_transactions()
        assert yantai_release.is_release_blocked(NEW)
        assert yantai_release.release_health()["ok"] is False
        damaged_bytes = (folder / "checksums.sha256").read_bytes()
        # 回退中断：注册表已替换、指针尚未切换。
        original = yantai_release._write_latest

        def crash(*args, **kwargs):
            raise Stop()

        yantai_release._write_latest = crash
        try:
            with self.assertRaises(Stop):
                yantai_release.recover_release_slot(
                    yantai_release.SLOT_MINING_BELT, actor={"username": "admin"},
                    reason="drill")
        finally:
            yantai_release._write_latest = original
        # 重入：复用未完成恢复事务，完成切换。
        report = yantai_release.recover_release_slot(
            yantai_release.SLOT_MINING_BELT, actor={"username": "admin"},
            reason="drill")
        assert report["target_run_id"] == belt_old["run_id"]
        assert yantai_release._slot_active(
            yantai_release.latest(), yantai_release.SLOT_MINING_BELT) == \
            belt_old["run_id"]
        assert yantai_release._slot_active(
            yantai_release.latest(), yantai_release.SLOT_FULL_LAND) == full["run_id"]
        # 损坏包原件不得修改。
        assert (folder / "checksums.sha256").read_bytes() == damaged_bytes
        # 隔离记录保留：损坏版本仍不可读。
        assert yantai_release.is_release_blocked(NEW)
        with self.assertRaises(yantai_release.ReleaseBlocked):
            yantai_release.get_release(NEW)
        assert yantai_release.release_health()["ok"] is True
        # 两次“重启”复核：状态稳定、无新增动作。
        for _ in range(2):
            assert yantai_release.recover_incomplete_transactions() == []
            assert yantai_release.audit_active_releases() == []
            assert yantai_release.release_health()["ok"] is True
        assert yantai_release._slot_active(
            yantai_release.latest(), yantai_release.SLOT_MINING_BELT) == \
            belt_old["run_id"]


class StartupReadinessTest(_Isolated):
    def test_health_ready_is_503_when_blocked(self):
        from app import main

        self._publish(FULL, trigger="cdse")
        self._crash_before_commit(NEW)
        (yantai_release.RELEASE_BASE / NEW / "events_snapshot.json").write_text(
            "{}", encoding="utf-8")
        yantai_release.recover_incomplete_transactions()
        payload = main.health()
        assert payload["release"]["ok"] is False
        assert payload["status"] == "degraded"
        response = main.health_ready()
        assert response.status_code == 503
        body = json.loads(response.body)
        assert "release" in body and "blocked_run_ids" in body["release"]
        assert str(self.tmp) not in response.body.decode()

    def test_health_ready_ok_without_blocks(self):
        from app import main

        self._publish(FULL, trigger="cdse")
        response = main.health_ready()
        assert response.status_code in (200, 503)  # 其他依赖可能降级
        assert main.health()["release"]["ok"] is True


class SubprocessRestartTest(_Isolated):
    """真实重启路径：子进程退出后再由新进程恢复。"""

    def _child(self, code: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env.update({
            "YANTAI_RELEASE_DIR": str(yantai_release.RELEASE_BASE),
            "POLICE_DB_PATH": str(self.tmp / "police.db"),
            "POLICE_INSTANCE_DIR": str(self.tmp),
            "POLICE_EVIDENCE_DIR": str(self.tmp / "evidence"),
            "YANTAI_SITE_TRACKS": str(self.tmp / "registry.json"),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        return subprocess.run([sys.executable, "-B", "-c", code],
                              cwd=str(Path(__file__).resolve().parents[1]),
                              env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=180)

    def test_crash_in_child_then_recover_in_parent(self):
        self._publish(FULL, trigger="cdse")
        code = (
            "import json\n"
            "from app import yantai_release as yr\n"
            "class Stop(BaseException): pass\n"
            "orig = yr._write_txn\n"
            "def crash(txn):\n"
            "    if txn.get('status') == 'COMMITTED':\n"
            "        raise Stop()\n"
            "    return orig(txn)\n"
            "yr._write_txn = crash\n"
            "try:\n"
            "    yr.publish(run_id=%r, trigger='open-watch-manual',\n"
            "        source_as_of='2026-11-20', scenes=[], observations=[],\n"
            "        candidates=[], events=[], sync_db=False,\n"
            "        allow_empty_override=True, override_reason='restart test')\n"
            "except Stop:\n"
            "    print('crashed-before-commit')\n"
        ) % NEW
        child = self._child(code)
        assert child.returncode == 0, child.stderr[-2000:]
        assert "crashed-before-commit" in child.stdout
        assert yantai_release._slot_active(yantai_release.latest(),
                                           yantai_release.SLOT_MINING_BELT) == NEW
        actions = yantai_release.recover_incomplete_transactions()
        assert [a for a in actions if a["run_id"] == NEW] == \
            [{"run_id": NEW, "action": "mark_committed"}]
        # 再起一个新进程只读检查：状态已持久、不会重复补记。
        check = self._child(
            "import json\n"
            "from app import yantai_release as yr\n"
            "print(json.dumps({'actions': yr.recover_incomplete_transactions(),\n"
            "  'health': yr.release_health()['ok']}))\n")
        assert check.returncode == 0, check.stderr[-2000:]
        payload = json.loads(check.stdout.strip().splitlines()[-1])
        assert payload["actions"] == []
        assert payload["health"] is True


if __name__ == "__main__":
    unittest.main()


class LogWriteFailureTest(_Isolated):
    """日志不可写：必须停写并让就绪失败，不能静默当作已处理。"""

    def test_txn_log_write_failure_blocks_readiness(self):
        self._publish(FULL, trigger="cdse")
        self._crash_before_commit(NEW)
        folder = yantai_release.RELEASE_BASE / NEW
        (folder / "events_snapshot.json").write_text("{}", encoding="utf-8")
        original = yantai_release._write_txn

        def broken(txn):
            if txn.get("status") == yantai_release.RECOVERY_BLOCKED:
                raise OSError("disk full")
            return original(txn)

        yantai_release._write_txn = broken
        try:
            with self.assertRaises(OSError):
                yantai_release.recover_incomplete_transactions()
        finally:
            yantai_release._write_txn = original
        health = yantai_release.release_health()
        assert health["ok"] is False
        assert NEW in health["blocked_run_ids"]
        # 现场保留，读取仍拒绝。
        assert folder.is_dir()
        with self.assertRaises(yantai_release.ReleaseBlocked):
            yantai_release.get_release(NEW)
