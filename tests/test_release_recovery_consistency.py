"""F01 恢复一致性：损坏的活动包不得被补记 COMMITTED。

复现 2026-12-14 复核缺陷：恢复外层 verify_checksums 失败后进入回滚，内层
仅凭“被指针引用”就把日志改成 COMMITTED，外层却固定返回 rolled_back；
活动指针仍指向损坏版本，坏数据继续可读。

本文件以事务协议 v2 的契约为准：
- 恢复动作只由落盘状态决定（mark_committed / rolled_back / rollback_failed / blocked）
- 损坏活动包 → RECOVERY_BLOCKED，目录、注册表、LATEST 指针全部保留
- 隔离期间读取拒绝、清理保护、就绪 503；解除隔离必须显式复核且版本已非活动
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import yantai_release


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
        "id": event_id,
        "domain": "land",
        "observation_status": "valid",
        "activity_status": "变化线索（待核）",
        "compliance_status": "许可待核",
        "disposition_status": "待研判",
        "priority": "P2",
        "area_ha": 3.0,
        "confirmed_date": "2026-11-20",
        "geometry": _candidate(event_id)["geometry"],
    }


class RecoveryConsistencyTest(unittest.TestCase):
    """所有用例只用临时库、临时发布目录，不触达正式库。"""

    def setUp(self):
        from app import case_store, db, warning_store

        self.tmp = Path(tempfile.mkdtemp(prefix="recovery-consistency-"))
        self._saved_release = (yantai_release.RELEASE_BASE,
                               yantai_release.LATEST_PATH,
                               yantai_release.PRUNE_AUDIT_PATH,
                               yantai_release.AUDIT_PATH)
        yantai_release.RELEASE_BASE = self.tmp / "yantai_releases"
        yantai_release.LATEST_PATH = yantai_release.RELEASE_BASE / "LATEST.json"
        yantai_release.PRUNE_AUDIT_PATH = self.tmp / "prune_audit.jsonl"
        yantai_release.AUDIT_PATH = self.tmp / "audit.jsonl"
        yantai_release.RELEASE_BASE.mkdir(parents=True, exist_ok=True)

        self._saved_tracks = os.environ.get("YANTAI_SITE_TRACKS")
        os.environ["YANTAI_SITE_TRACKS"] = str(self.tmp / "registry.json")
        self._saved_db = (db.DB_PATH, case_store.INSTANCE,
                          case_store.EVIDENCE_DIR)
        db.DB_PATH = self.tmp / "police.db"
        case_store.INSTANCE = self.tmp
        case_store.EVIDENCE_DIR = self.tmp / "evidence"
        case_store.init_db()
        warning_store.init_db()

    def tearDown(self):
        from app import case_store, db

        db.DB_PATH, case_store.INSTANCE, case_store.EVIDENCE_DIR = self._saved_db
        os.environ.pop("YANTAI_SITE_TRACKS", None)
        if self._saved_tracks is not None:
            os.environ["YANTAI_SITE_TRACKS"] = self._saved_tracks
        (yantai_release.RELEASE_BASE, yantai_release.LATEST_PATH,
         yantai_release.PRUNE_AUDIT_PATH,
         yantai_release.AUDIT_PATH) = self._saved_release
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------------------------------------------------------------- helpers
    def _registry_commit(self, tag: str) -> dict:
        import hashlib

        formal = self.tmp / "registry.json"
        candidate = self.tmp / f"candidate-{tag}.json"
        candidate.write_text('{"version":1,"next_seq":1,"tracks":{}}',
                             encoding="utf-8")
        return {
            "target": str(formal),
            "candidate": str(candidate),
            "existed": formal.exists(),
            "expected_sha256": (hashlib.sha256(formal.read_bytes()).hexdigest()
                                if formal.exists() else None),
        }

    def _publish(self, run_id: str, trigger: str, *, slot: str | None = None,
                 registry_commit: dict | None = None,
                 sync_db: bool = False) -> dict:
        return yantai_release.publish(
            run_id=run_id, trigger=trigger, source_as_of="2026-11-20",
            scenes=[], observations=[],
            candidates=[_candidate("E1")], events=[_event("E1")],
            sync_db=sync_db, slot=slot, registry_commit=registry_commit)

    def _crash_before_commit_log(self, run_id: str, trigger: str, *,
                                 slot: str | None = None,
                                 registry_commit: dict | None = None,
                                 sync_db: bool = False) -> None:
        """指针/注册表/库都已落盘，只有 COMMITTED 日志未写。"""
        original = yantai_release._write_txn

        def crash(txn):
            if (txn.get("status") == "COMMITTED"
                    and str(txn.get("run_id")) == run_id):
                raise SystemExit("模拟断电：指针已切换、事务日志未落盘")
            return original(txn)

        with patch.object(yantai_release, "_write_txn", crash):
            with self.assertRaises(SystemExit):
                self._publish(run_id, trigger, slot=slot,
                              registry_commit=registry_commit,
                              sync_db=sync_db)

    def _txn(self, run_id: str) -> dict:
        return next(t for t in yantai_release._pending_txns()
                    if str(t.get("run_id")) == run_id)

    def _status(self, run_id: str) -> str:
        return str(self._txn(run_id).get("status") or "")

    def _reasons(self, run_id: str) -> list[str]:
        return list((self._txn(run_id).get("recovery") or {}).get("reasons") or [])

    def _action(self, actions: list[dict], run_id: str) -> str | None:
        for item in actions:
            if item.get("run_id") == run_id:
                return item.get("action")
        return None

    # ------------------------------------------------------------- 生产前态
    def test_corrupt_active_package_is_blocked_not_committed(self):
        full = "yt-nrt-20261214-100000-cdse"
        belt_old = "yt-nrt-20261214-101000-openw"
        belt_new = "yt-nrt-20261214-102000-openw"
        assert self._publish(full, "cdse")["ok"] is True
        assert self._publish(belt_old, "open-watch-manual")["ok"] is True
        spec = self._registry_commit("corrupt")
        self._crash_before_commit_log(
            belt_new, "open-watch-manual", registry_commit=spec)

        directory = yantai_release.RELEASE_BASE / belt_new
        registry = Path(spec["target"])
        pointer = yantai_release.LATEST_PATH.read_bytes()
        registry_after_crash = registry.read_bytes()
        (directory / "events_snapshot.json").write_text("{}", encoding="utf-8")
        self.assertFalse(yantai_release.verify_checksums(directory)[0])

        first = yantai_release.recover_incomplete_transactions()
        self.assertEqual(self._action(first, belt_new), "blocked", first)
        self.assertEqual(self._status(belt_new), "RECOVERY_BLOCKED")
        self.assertTrue(self._reasons(belt_new))
        # 现场保留：坏包目录、注册表、LATEST 指针都不许被改写或删除。
        self.assertTrue(directory.is_dir())
        self.assertEqual(registry.read_bytes(), registry_after_crash)
        self.assertEqual(yantai_release.LATEST_PATH.read_bytes(), pointer)
        self.assertFalse(yantai_release.verify_checksums(directory)[0])
        # 坏包不得作为业务读入口；健康槽位仍可读。
        with self.assertRaises(LookupError):
            yantai_release.get_release(belt_new)
        self.assertIsNone(yantai_release.release_dir(belt_new))
        self.assertEqual(yantai_release.get_release(full)["manifest"]["run_id"],
                         full)
        status = yantai_release.status()
        self.assertEqual(status["slots"][yantai_release.SLOT_FULL_LAND]
                         ["active_run_id"], full)
        self.assertEqual(status["slots"][yantai_release.SLOT_MINING_BELT]
                         ["active_run_id"], belt_new)
        # 就绪反映受影响槽位，不能静默切批次。
        recovery = yantai_release.release_health()
        self.assertFalse(recovery["ok"])
        self.assertIn(belt_new, recovery["blocked_run_ids"])
        self.assertIn(yantai_release.SLOT_MINING_BELT,
                      recovery["blocked_slots"])
        dumped = json.dumps(recovery, ensure_ascii=False)
        self.assertNotIn(str(yantai_release.RELEASE_BASE), dumped)
        # 未决版本不参与清理，健康槽位不被误删。
        pruned = yantai_release.prune_releases(keep=1)
        self.assertTrue(directory.is_dir())
        self.assertTrue((yantai_release.RELEASE_BASE / full).is_dir())
        self.assertNotIn(belt_new, pruned["deleted"])
        # 二次恢复不得改变结论或现场（证据未变时可不重复记日志）。
        second = yantai_release.recover_incomplete_transactions()
        self.assertIn(self._action(second, belt_new), (None, "blocked"))
        self.assertEqual(self._status(belt_new), "RECOVERY_BLOCKED")
        self.assertTrue(directory.is_dir())
        self.assertEqual(registry.read_bytes(), registry_after_crash)

    def test_corrupt_first_special_publish_has_no_previous_slot_version(self):
        full = "yt-nrt-20261214-110000-cdse"
        belt = "yt-nrt-20261214-111000-openw"
        assert self._publish(full, "cdse")["ok"] is True
        self._crash_before_commit_log(belt, "open-watch-manual")
        directory = yantai_release.RELEASE_BASE / belt
        (directory / "events_snapshot.json").write_text("{}", encoding="utf-8")
        pointer = yantai_release.LATEST_PATH.read_bytes()
        actions = yantai_release.recover_incomplete_transactions()
        self.assertEqual(self._action(actions, belt), "blocked")
        self.assertTrue(directory.is_dir())
        self.assertEqual(yantai_release.LATEST_PATH.read_bytes(), pointer)
        self.assertEqual(
            yantai_release.status()["slots"][yantai_release.SLOT_FULL_LAND]
            ["active_run_id"], full)

    def test_intact_active_package_is_marked_committed(self):
        full = "yt-nrt-20261214-120000-cdse"
        belt = "yt-nrt-20261214-121000-openw"
        assert self._publish(full, "cdse")["ok"] is True
        spec = self._registry_commit("intact")
        self._crash_before_commit_log(
            belt, "open-watch-manual", registry_commit=spec)
        registry = Path(spec["target"])
        registry_after = registry.read_bytes()
        pointer = yantai_release.LATEST_PATH.read_bytes()
        first = yantai_release.recover_incomplete_transactions()
        self.assertEqual(self._action(first, belt), "mark_committed", first)
        self.assertEqual(self._status(belt), "COMMITTED")
        self.assertTrue((yantai_release.RELEASE_BASE / belt).is_dir())
        self.assertEqual(registry.read_bytes(), registry_after)
        self.assertEqual(yantai_release.LATEST_PATH.read_bytes(), pointer)
        self.assertTrue(yantai_release.release_health()["ok"])
        self.assertEqual(yantai_release.recover_incomplete_transactions(), [])

    def test_legacy_txn_without_package_digests_is_not_auto_committed(self):
        """旧日志没有包摘要时，指针+目录存在不足以证明提交正确。"""
        run_id = "yt-nrt-20261214-130000-openw"
        assert self._publish("yt-nrt-20261214-125000-openw",
                             "open-watch-manual")["ok"]
        self._crash_before_commit_log(run_id, "open-watch-manual")
        txn = self._txn(run_id)
        txn["status"] = "PREPARED"
        txn["protocol"] = 1
        txn.pop("manifest_sha256", None)
        txn.pop("checksums_sha256", None)
        yantai_release._write_txn(txn)
        actions = yantai_release.recover_incomplete_transactions()
        self.assertEqual(self._action(actions, run_id), "blocked", actions)
        self.assertEqual(self._status(run_id), "RECOVERY_BLOCKED")
        self.assertTrue(any("摘要" in item for item in self._reasons(run_id)),
                        self._reasons(run_id))

    def test_pointer_moved_to_other_version_blocks_rollback(self):
        """目标槽已切到其他版本：不覆盖新指针，保留现场并标未决。"""
        run_id = "yt-nrt-20261214-140000-openw"
        old = "yt-nrt-20261214-135000-openw"
        assert self._publish(old, "open-watch-manual")["ok"]
        directory = yantai_release.RELEASE_BASE / run_id
        directory.mkdir()
        (directory / "manifest.json").write_text(
            json.dumps({"run_id": run_id, "status": "published"}),
            encoding="utf-8")
        yantai_release._write_txn({
            "txn_id": "stale-pointer-txn", "run_id": run_id,
            "protocol": 2,
            "slot": yantai_release.SLOT_MINING_BELT,
            "target_slot": yantai_release.SLOT_MINING_BELT,
            "old_target_run_id": "yt-nrt-20261214-139999-openw",
            "status": "PREPARED",
            "latest_sha256_before": "0" * 64,
            "created_at": "2026-12-14T00:00:00+08:00"})
        pointer = yantai_release.LATEST_PATH.read_bytes()
        actions = yantai_release.recover_incomplete_transactions()
        self.assertEqual(self._action(actions, run_id), "blocked", actions)
        self.assertEqual(self._status(run_id), "RECOVERY_BLOCKED")
        self.assertTrue(directory.is_dir())
        self.assertEqual(yantai_release.LATEST_PATH.read_bytes(), pointer)

    def test_failed_rollback_reports_retryable_status(self):
        formal = self.tmp / "registry.json"
        formal.write_text('{"version":1,"next_seq":1,"tracks":{}}',
                          encoding="utf-8")
        before = formal.read_bytes()
        original_sync = yantai_release.warning_store.sync_events
        original_restore = yantai_release.warning_store.restore_warning_rows
        yantai_release.warning_store.sync_events = (
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
        yantai_release.warning_store.restore_warning_rows = (
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db locked")))
        try:
            with self.assertRaises(RuntimeError):
                yantai_release.publish(
                    run_id="yt-nrt-20261214-150000-openw",
                    trigger="open-watch-manual", source_as_of="2026-11-20",
                    scenes=[], observations=[],
                    candidates=[_candidate("E3")], events=[_event("E3")],
                    sync_db=True,
                    registry_commit=self._registry_commit("retry"))
        finally:
            yantai_release.warning_store.sync_events = original_sync
            yantai_release.warning_store.restore_warning_rows = original_restore
        run_id = "yt-nrt-20261214-150000-openw"
        self.assertEqual(self._status(run_id), "ROLLBACK_FAILED")
        self.assertFalse(yantai_release.release_health()["ok"])
        actions = yantai_release.recover_incomplete_transactions()
        self.assertIn(self._action(actions, run_id), ("rolled_back", "blocked"))
        self.assertEqual(self._status(run_id), "ROLLED_BACK")
        self.assertEqual(formal.read_bytes(), before)

    def test_superseded_block_can_be_resolved_explicitly(self):
        """坏包被新版本替代后解除就绪阻塞；目录与隔离记录保留为证据。"""
        full = "yt-nrt-20261214-160000-cdse"
        belt_bad = "yt-nrt-20261214-161000-openw"
        belt_new = "yt-nrt-20261214-162000-openw"
        assert self._publish(full, "cdse")["ok"] is True
        self._crash_before_commit_log(belt_bad, "open-watch-manual")
        bad_dir = yantai_release.RELEASE_BASE / belt_bad
        (bad_dir / "events_snapshot.json").write_text("{}", encoding="utf-8")
        actions = yantai_release.recover_incomplete_transactions()
        self.assertEqual(self._action(actions, belt_bad), "blocked")
        self.assertFalse(yantai_release.release_health()["ok"])
        # 新版本可继续发布到该槽位，坏包不再是被读取的活动版本。
        result = self._publish(belt_new, "open-watch-manual")
        assert result["ok"] is True
        self.assertEqual(result["superseded_blocks"], [belt_bad])
        self.assertEqual(
            yantai_release.status()["slots"][yantai_release.SLOT_MINING_BELT]
            ["active_run_id"], belt_new)
        self.assertEqual(self._status(belt_bad), "SUPERSEDED")
        self.assertTrue(bad_dir.is_dir())
        self.assertTrue(yantai_release.release_health()["ok"])
        self.assertEqual(yantai_release.get_release(belt_new)["manifest"]
                         ["run_id"], belt_new)
        # 隔离记录保留：坏包仍拒绝读取，等待人工清理或归档。
        with self.assertRaises(LookupError):
            yantai_release.get_release(belt_bad)
        self.assertIsNone(yantai_release.release_dir(belt_bad))

    def test_manual_recovery_repoints_slot_to_previous_package(self):
        """显式恢复：回退到同槽上一完整版本，坏包保留且隔离记录可审计。"""
        belt_good = "yt-nrt-20261214-170000-openw"
        belt_bad = "yt-nrt-20261214-171000-openw"
        assert self._publish(belt_good, "open-watch-manual")["ok"] is True
        self._crash_before_commit_log(belt_bad, "open-watch-manual")
        bad_dir = yantai_release.RELEASE_BASE / belt_bad
        (bad_dir / "events_snapshot.json").write_text("{}", encoding="utf-8")
        self.assertEqual(
            self._action(yantai_release.recover_incomplete_transactions(),
                         belt_bad), "blocked")
        report = yantai_release.recover_release_slot(
            yantai_release.SLOT_MINING_BELT, actor={"username": "admin"},
            reason="复核确认坏包后回退")
        self.assertTrue(report["ok"])
        self.assertEqual(report["target_run_id"], belt_good)
        self.assertEqual(report["superseded_run_id"], belt_bad)
        self.assertEqual(
            yantai_release.status()["slots"][yantai_release.SLOT_MINING_BELT]
            ["active_run_id"], belt_good)
        self.assertTrue(report["health"]["ok"])
        self.assertTrue(bad_dir.is_dir())
        with self.assertRaises(LookupError):
            yantai_release.get_release(belt_bad)
