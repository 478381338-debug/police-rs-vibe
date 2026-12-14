"""发布分槽回归：专项不覆盖全域、按槽位保留/回滚、时间口径门禁。

对应方案 §3.1（LATEST 分作用域槽位）、§3.2（observed_through 与
latest_evidence_date 解耦）。
"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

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


def _event(event_id: str, confirmed: str = "2026-11-20") -> dict:
    return {
        "id": event_id,
        "domain": "land",
        "observation_status": "valid",
        "activity_status": "变化线索（待核）",
        "compliance_status": "许可待核",
        "disposition_status": "待研判",
        "priority": "P2",
        "area_ha": 3.0,
        "confirmed_date": confirmed,
        "geometry": _candidate(event_id)["geometry"],
    }


class ReleaseSlotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="release-slots-"))
        # 保存并恢复模块级路径，避免污染后续用例（旧版只改不还原）。
        self._saved = (yantai_release.RELEASE_BASE, yantai_release.LATEST_PATH,
                       yantai_release.PRUNE_AUDIT_PATH, yantai_release.AUDIT_PATH)
        yantai_release.RELEASE_BASE = self.tmp / "yantai_releases"
        yantai_release.LATEST_PATH = yantai_release.RELEASE_BASE / "LATEST.json"
        yantai_release.PRUNE_AUDIT_PATH = self.tmp / "prune_audit.jsonl"
        yantai_release.AUDIT_PATH = self.tmp / "audit.jsonl"
        yantai_release.RELEASE_BASE.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        (yantai_release.RELEASE_BASE, yantai_release.LATEST_PATH,
         yantai_release.PRUNE_AUDIT_PATH,
         yantai_release.AUDIT_PATH) = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _publish(self, run_id, trigger, events, *, observations=None,
                 source_as_of="2026-11-20", **kw):
        return yantai_release.publish(
            run_id=run_id, trigger=trigger, source_as_of=source_as_of,
            scenes=[], observations=observations or [],
            candidates=[_candidate(e["id"]) for e in events], events=events,
            sync_db=False, **kw)

    def test_special_run_does_not_move_full_land_pointer(self):
        full = self._publish("yt-nrt-20261207-120000-cdse", "cdse",
                             [_event("F1")])
        belt = self._publish("yt-nrt-20261209-180000-openw", "open-watch-manual",
                             [_event("B1")])
        self.assertTrue(full["ok"] and belt["ok"])
        latest = yantai_release.latest()
        self.assertEqual(latest["active_run_id"], full["run_id"])
        slots = latest["slots"]
        self.assertEqual(slots[yantai_release.SLOT_FULL_LAND]["active_run_id"],
                         full["run_id"])
        self.assertEqual(slots[yantai_release.SLOT_MINING_BELT]["active_run_id"],
                         belt["run_id"])
        # 主视图读取的是全域槽位，专项事件不会串到主视图
        self.assertEqual(
            yantai_release.status()["active_run_id"], full["run_id"])
        # 专项版本在自身槽位内仍是 active，但不会改变全域指针
        self.assertTrue(yantai_release.get_release(belt["run_id"])["active"])

    def test_prune_keeps_each_slot_active(self):
        self._publish("yt-nrt-20261201-120000-cdse", "cdse", [_event("F0")])
        full = self._publish("yt-nrt-20261202-120000-cdse", "cdse",
                             [_event("F1")])
        belt = self._publish("yt-nrt-20261203-120000-openw", "open-watch-manual",
                             [_event("B1")])
        another = self._publish("yt-nrt-20261204-120000-openw", "open-watch-manual",
                                [_event("B2")])
        result = yantai_release.prune_releases(keep=1)
        self.assertIn(full["run_id"], result["kept"])
        self.assertIn(another["run_id"], result["kept"])
        # 同槽位内只保留最新一个非钉住版本
        self.assertNotIn(belt["run_id"], result["kept"])
        self.assertIn(belt["run_id"], result["deleted"])
        self.assertFalse((yantai_release.RELEASE_BASE / belt["run_id"]).exists())
        self.assertTrue((yantai_release.RELEASE_BASE / full["run_id"]).is_dir())

    def test_rollback_is_scoped_to_slot(self):
        full = self._publish("yt-nrt-20261201-120000-cdse", "cdse",
                             [_event("F1")])
        belt_old = self._publish("yt-nrt-20261202-120000-openw",
                                 "open-watch-manual", [_event("B1")])
        belt_new = self._publish("yt-nrt-20261203-120000-openw",
                                 "open-watch-manual", [_event("B2")])
        yantai_release.rollback(belt_old["run_id"], {"username": "admin"})
        latest = yantai_release.latest()
        self.assertEqual(latest["active_run_id"], full["run_id"])
        self.assertEqual(
            latest["slots"][yantai_release.SLOT_MINING_BELT]["active_run_id"],
            belt_old["run_id"])
        self.assertNotEqual(belt_new["run_id"], belt_old["run_id"])

    def test_observed_through_is_observation_date_not_run_date(self):
        result = self._publish(
            "yt-nrt-20261209-120000-cdse", "cdse",
            [_event("F1", confirmed="2026-11-16")],
            observations=[{"date": "2026-11-18", "status": "valid",
                           "valid_ratio": 0.9}],
            source_as_of="2026-11-20")
        manifest = json.loads(
            (Path(result["directory"]) / "manifest.json").read_text(
                encoding="utf-8"))
        self.assertEqual(manifest["observed_through"], "2026-11-18")
        self.assertEqual(manifest["latest_evidence_date"], "2026-11-16")
        self.assertTrue(result["ok"], result)

    def test_zero_event_batch_records_observed_through(self):
        result = self._publish(
            "yt-nrt-20261209-130000-cdse", "cdse", [],
            observations=[{"date": "2026-11-17", "status": "valid",
                           "valid_ratio": 0.8}],
            source_as_of="2026-11-20")
        manifest = json.loads(
            (Path(result["directory"]) / "manifest.json").read_text(
                encoding="utf-8"))
        self.assertEqual(manifest["observed_through"], "2026-11-17")
        self.assertIsNone(manifest["latest_evidence_date"])

    def test_gate_rejects_inverted_dates(self):
        result = self._publish(
            "yt-nrt-20261209-140000-cdse", "cdse", [_event("F1")],
            observations=[{"date": "2026-11-25", "status": "valid"}],
            source_as_of="2026-11-20",
            manifest_extra={"evidence_mode": "real_open_watch",
                            "observed_through": "2026-11-25",
                            "latest_evidence_date": "2026-11-30"})
        self.assertFalse(result["ok"])
        self.assertTrue(any("latest_evidence_date" in e
                            for e in result["gate"]["errors"]))


if __name__ == "__main__":
    unittest.main()

# ------------------------------------------------- T4 发布故障注入（2026-12-13）
class PublishFaultTest(ReleaseSlotTest):
    def test_interrupted_write_leaves_old_version_only(self):
        old = self._publish("yt-nrt-20261210-120000-openw",
                            "open-watch-manual", [_event("E-OLD")])
        assert old["ok"] is True
        latest_before = yantai_release.LATEST_PATH.read_bytes()
        original = yantai_release._write_json

        def boom(path, value):
            if str(path).endswith("candidates.geojson"):
                raise OSError("simulated disk full")
            return original(path, value)

        yantai_release._write_json = boom
        try:
            with self.assertRaises(OSError):
                self._publish("yt-nrt-20261211-120000-openw",
                              "open-watch-manual", [_event("E1")])
        finally:
            yantai_release._write_json = original
        assert yantai_release.LATEST_PATH.read_bytes() == latest_before
        assert not (yantai_release.RELEASE_BASE /
                    "yt-nrt-20261211-120000-openw").exists()
        # 中断后重试可正常提交，不会因残留暂存目录被卡住。
        retry = self._publish("yt-nrt-20261211-120000-openw",
                              "open-watch-manual", [_event("E1")])
        assert retry["ok"] is True

    def test_checksum_failure_blocks_commit_and_pointer(self):
        old = self._publish("yt-nrt-20261210-130000-openw",
                            "open-watch-manual", [_event("E-OLD")])
        assert old["ok"] is True
        latest_before = yantai_release.LATEST_PATH.read_bytes()
        original = yantai_release.verify_checksums
        yantai_release.verify_checksums = lambda _dir: (False, ["bad sha"])
        try:
            with self.assertRaises(RuntimeError):
                self._publish("yt-nrt-20261211-130000-openw",
                              "open-watch-manual", [_event("E1")])
        finally:
            yantai_release.verify_checksums = original
        assert yantai_release.LATEST_PATH.read_bytes() == latest_before
        assert not (yantai_release.RELEASE_BASE /
                    "yt-nrt-20261211-130000-openw").exists()

    def test_pointer_switch_failure_keeps_complete_version_but_old_active(self):
        old = self._publish("yt-nrt-20261210-140000-openw",
                            "open-watch-manual", [_event("E-OLD")])
        assert old["ok"] is True
        latest_before = yantai_release.LATEST_PATH.read_bytes()
        original = yantai_release._write_latest
        yantai_release._write_latest = lambda *a, **k: (_ for _ in ()).throw(
            OSError("pointer switch failed"))
        try:
            with self.assertRaises(OSError):
                self._publish("yt-nrt-20261211-140000-openw",
                              "open-watch-manual", [_event("E1")])
        finally:
            yantai_release._write_latest = original
        assert yantai_release.LATEST_PATH.read_bytes() == latest_before
        # T4 事务回滚：指针未切换，未提交版本目录被撤销，只保留旧版。
        assert not (yantai_release.RELEASE_BASE /
                    "yt-nrt-20261211-140000-openw").exists()

    def test_duplicate_run_id_is_rejected(self):
        first = self._publish("yt-nrt-20261211-150000-openw",
                              "open-watch-manual", [_event("E1")])
        assert first["ok"] is True
        with self.assertRaises(FileExistsError):
            self._publish("yt-nrt-20261211-150000-openw",
                          "open-watch-manual", [_event("E1")])


# ------------------------------------------ T4 事务提交/恢复（2026-12-13）
class PublishTransactionTest(ReleaseSlotTest):
    def setUp(self):
        super().setUp()
        import os
        from app import case_store, db, warning_store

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
        import os
        from app import case_store, db

        db.DB_PATH, case_store.INSTANCE, case_store.EVIDENCE_DIR = self._saved_db
        if self._saved_tracks is None:
            os.environ.pop("YANTAI_SITE_TRACKS", None)
        else:
            os.environ["YANTAI_SITE_TRACKS"] = self._saved_tracks
        super().tearDown()

    def _candidate_registry(self, text="registry"):
        path = self.tmp / f"candidate-{text}.json"
        path.write_text('{"version":1,"next_seq":1,"tracks":{}}', encoding="utf-8")
        return path

    def _publish_with_registry(self, run_id, *, registry_commit=True, **kw):
        spec = None
        if registry_commit:
            formal = self.tmp / "registry.json"
            existed = formal.exists()
            spec = {"target": str(formal),
                    "candidate": str(self._candidate_registry(run_id)),
                    "existed": existed,
                    "expected_sha256": (
                        __import__("hashlib").sha256(formal.read_bytes()).hexdigest()
                        if existed else None)}
        return yantai_release.publish(
            run_id=run_id, trigger="open-watch-manual",
            source_as_of="2026-11-20", scenes=[], observations=[],
            candidates=[_candidate("E1")], events=[_event("E1")],
            sync_db=False, registry_commit=spec, **kw), spec

    def test_build_package_never_writes_formal_registry(self):
        import os
        from mining_watch import open_watch_job, site_tracks
        formal = self.tmp / "registry.json"
        formal.write_text('{"version":1,"next_seq":1,"tracks":{}}',
                          encoding="utf-8")
        before = formal.read_bytes()
        (self.tmp / "mining_belt").mkdir()
        package = open_watch_job.build_package(
            "mining_belt",
            {"events": [], "observations": {"items": []},
             "summary": {"model_version": "t", "observed_through": "2025-08-30"},
             "provenance": {}},
            "yt-nrt-20251201-000000-openw", base=self.tmp)
        assert formal.read_bytes() == before
        assert package["identity"]["formal_registry"] == str(formal)
        candidate = Path(package["identity"]["candidate_registry"])
        assert candidate.is_file() and candidate != formal

    def test_sync_failure_rolls_back_registry_and_dir(self):
        old, _ = self._publish_with_registry("yt-nrt-20261210-160000-openw")
        assert old["ok"] is True
        formal = self.tmp / "registry.json"
        before = formal.read_bytes()
        latest_before = yantai_release.LATEST_PATH.read_bytes()
        original = yantai_release.warning_store.sync_events
        yantai_release.warning_store.sync_events = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("db down"))
        try:
            with self.assertRaises(RuntimeError):
                yantai_release.publish(
                    run_id="yt-nrt-20261211-160000-openw",
                    trigger="open-watch-manual", source_as_of="2026-11-20",
                    scenes=[], observations=[], candidates=[_candidate("E2")],
                    events=[_event("E2")], sync_db=True,
                    registry_commit={
                        "target": str(formal),
                        "candidate": str(self._candidate_registry("sync")),
                        "existed": True,
                        "expected_sha256": __import__("hashlib").sha256(
                            before).hexdigest()})
        finally:
            yantai_release.warning_store.sync_events = original
        assert formal.read_bytes() == before
        assert yantai_release.LATEST_PATH.read_bytes() == latest_before
        assert not (yantai_release.RELEASE_BASE /
                    "yt-nrt-20261211-160000-openw").exists()

    def test_success_commits_registry_after_db_and_pointer(self):
        result, spec = self._publish_with_registry(
            "yt-nrt-20261212-090000-openw")
        assert result["ok"] is True
        formal = Path(spec["target"])
        assert formal.is_file()
        assert json.loads(formal.read_text(encoding="utf-8"))["version"] == 1
        assert yantai_release.latest().get("active_run_id") == \
            "yt-nrt-20261212-090000-openw"
        assert yantai_release.verify_checksums(
            Path(result["directory"]))[0] is True
        assert not yantai_release._pending_txns() or all(
            t["status"] == "COMMITTED" for t in yantai_release._pending_txns())

    def test_corrupt_registry_source_blocks_publish(self):
        formal = self.tmp / "registry.json"
        formal.write_bytes(b"not-json")
        before = formal.read_bytes()
        with self.assertRaises(RuntimeError):
            yantai_release.publish(
                run_id="yt-nrt-20261212-100000-openw",
                trigger="open-watch-manual", source_as_of="2026-11-20",
                scenes=[], observations=[], candidates=[_candidate("E3")],
                events=[_event("E3")], sync_db=False,
                registry_commit={
                    "target": str(formal),
                    "candidate": str(self._candidate_registry("bad")),
                    "existed": True,
                    "expected_sha256": "0" * 64})
        assert formal.read_bytes() == before

    def test_recovery_rolls_back_uncommitted_and_is_idempotent(self):
        old, _ = self._publish_with_registry("yt-nrt-20261210-170000-openw")
        assert old["ok"] is True
        formal = self.tmp / "registry.json"
        before = formal.read_bytes()
        run_id = "yt-nrt-20261211-170000-openw"
        directory = yantai_release.RELEASE_BASE / run_id
        directory.mkdir()
        (directory / "manifest.json").write_text(
            json.dumps({"run_id": run_id}), encoding="utf-8")
        backup = self.tmp / "txn-backup.json"
        backup.write_bytes(before)
        candidate = self._candidate_registry("recover")
        txn_id = "recover-test-txn"
        yantai_release._write_txn({
            "txn_id": txn_id, "run_id": run_id, "status": "DB_APPLIED",
            "created_at": "2026-12-13T00:00:00+08:00",
            "registry": {"target": str(formal), "candidate": str(candidate),
                         "existed": True, "backup": str(backup)},
        })
        first = yantai_release.recover_incomplete_transactions()
        assert any(item["run_id"] == run_id for item in first)
        assert formal.read_bytes() == before
        assert not directory.exists()
        second = yantai_release.recover_incomplete_transactions()
        assert formal.read_bytes() == before
        assert not directory.exists()
        assert second == []

    def test_pending_package_hidden_from_list(self):
        run_id = "yt-nrt-20261212-110000-openw"
        directory = yantai_release.RELEASE_BASE / run_id
        directory.mkdir()
        (directory / "manifest.json").write_text(
            json.dumps({"run_id": run_id, "status": "published"}),
            encoding="utf-8")
        yantai_release._write_txn({"txn_id": "pending-hide", "run_id": run_id,
                                   "status": "PREPARED",
                                   "created_at": "2026-12-13T00:00:00+08:00"})
        listed = {item["run_id"] for item in yantai_release.list_releases()}
        assert run_id not in listed
        assert yantai_release._pending_run_ids() == {run_id}


# ------------------------------- T4 槽位感知恢复（2026-12-13 复核 P0）
class SlotRecoveryTest(PublishTransactionTest):
    def _publish_slot(self, run_id, trigger, slot, registry_commit=None):
        return yantai_release.publish(
            run_id=run_id, trigger=trigger, source_as_of="2026-11-20",
            scenes=[], observations=[], candidates=[_candidate("E1")],
            events=[_event("E1")], sync_db=False, slot=slot,
            registry_commit=registry_commit)

    def test_recovery_keeps_slot_referenced_version_and_registry(self):
        formal = self.tmp / "registry.json"
        formal.write_text('{"version":1,"next_seq":1,"tracks":{}}',
                          encoding="utf-8")
        before = formal.read_bytes()
        full = self._publish_slot("yt-nrt-20261212-120000-cdse", "cdse",
                                  "yantai_full_land")
        assert full["ok"] is True
        run_id = "yt-nrt-20261212-130000-openw"
        spec = {"target": str(formal),
                "candidate": str(self._candidate_registry("slot")),
                "existed": True,
                "expected_sha256": __import__("hashlib").sha256(before).hexdigest()}
        original = yantai_release._write_txn

        def crash_on_commit(txn):
            if txn.get("status") == "COMMITTED":
                raise SystemExit("模拟断电：指针已切、日志未写")
            return original(txn)

        yantai_release._write_txn = crash_on_commit
        try:
            with self.assertRaises(SystemExit):
                self._publish_slot(run_id, "open-watch-manual",
                                   "special_mining_belt", spec)
        finally:
            yantai_release._write_txn = original
        directory = yantai_release.RELEASE_BASE / run_id
        assert directory.is_dir()
        registry_after = formal.read_bytes()
        slots = yantai_release.migrate_slots()
        assert yantai_release._slot_active(slots, "special_mining_belt") == run_id
        first = yantai_release.recover_incomplete_transactions()
        assert any(item["run_id"] == run_id for item in first)
        # 专项已生效：目录与注册表都必须保留，不能按顶层全域指针清理。
        assert directory.is_dir()
        assert formal.read_bytes() == registry_after
        assert yantai_release._slot_active(
            yantai_release.migrate_slots(), "special_mining_belt") == run_id
        second = yantai_release.recover_incomplete_transactions()
        assert second == []
        assert directory.is_dir()

    def test_db_snapshot_persisted_before_sync(self):
        formal = self.tmp / "registry.json"
        before = formal.write_bytes(b'{"version":1,"next_seq":1,"tracks":{}}')
        before = formal.read_bytes()
        seen = {}
        original = yantai_release.warning_store.sync_events

        def make_snapshot_visible(*args, **kwargs):
            txns = yantai_release._pending_txns()
            seen["with_snapshot"] = any(t.get("db_snapshot") for t in txns)
            raise RuntimeError("db down")

        yantai_release.warning_store.sync_events = make_snapshot_visible
        try:
            with self.assertRaises(RuntimeError):
                yantai_release.publish(
                    run_id="yt-nrt-20261212-140000-openw",
                    trigger="open-watch-manual", source_as_of="2026-11-20",
                    scenes=[], observations=[], candidates=[_candidate("E2")],
                    events=[_event("E2")], sync_db=True,
                    registry_commit={
                        "target": str(formal),
                        "candidate": str(self._candidate_registry("snap")),
                        "existed": True,
                        "expected_sha256": __import__("hashlib").sha256(before).hexdigest()})
        finally:
            yantai_release.warning_store.sync_events = original
        assert seen.get("with_snapshot") is True
        assert formal.read_bytes() == before

    def test_rollback_failure_is_retryable(self):
        formal = self.tmp / "registry.json"
        before = formal.write_bytes(b'{"version":1,"next_seq":1,"tracks":{}}')
        before = formal.read_bytes()
        original_sync = yantai_release.warning_store.sync_events
        original_restore = yantai_release.warning_store.restore_warning_rows
        yantai_release.warning_store.sync_events = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("db down"))
        yantai_release.warning_store.restore_warning_rows = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("db locked"))
        try:
            with self.assertRaises(RuntimeError):
                yantai_release.publish(
                    run_id="yt-nrt-20261212-150000-openw",
                    trigger="open-watch-manual", source_as_of="2026-11-20",
                    scenes=[], observations=[], candidates=[_candidate("E3")],
                    events=[_event("E3")], sync_db=True,
                    registry_commit={
                        "target": str(formal),
                        "candidate": str(self._candidate_registry("retry")),
                        "existed": True,
                        "expected_sha256": __import__("hashlib").sha256(before).hexdigest()})
        finally:
            yantai_release.warning_store.sync_events = original_sync
            yantai_release.warning_store.restore_warning_rows = original_restore
        statuses = {t["status"] for t in yantai_release._pending_txns()}
        assert statuses == {"ROLLBACK_FAILED"}
        yantai_release.recover_incomplete_transactions()
        assert all(t["status"] == "ROLLED_BACK"
                   for t in yantai_release._pending_txns())
        assert formal.read_bytes() == before


def test_startup_recovers_pending_transaction(tmp_path, monkeypatch):
    """就绪前恢复：启动钩子必须处理未完成事务，而不是等下一次发布。"""
    import asyncio

    from app import case_store, db, main

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    saved = (yantai_release.RELEASE_BASE, yantai_release.LATEST_PATH,
             yantai_release.PRUNE_AUDIT_PATH, yantai_release.AUDIT_PATH)
    yantai_release.RELEASE_BASE = tmp_path / "releases"
    yantai_release.LATEST_PATH = yantai_release.RELEASE_BASE / "LATEST.json"
    yantai_release.PRUNE_AUDIT_PATH = tmp_path / "prune.jsonl"
    yantai_release.AUDIT_PATH = tmp_path / "audit.jsonl"
    yantai_release.RELEASE_BASE.mkdir(parents=True, exist_ok=True)
    try:
        run_id = "yt-nrt-20261212-160000-openw"
        directory = yantai_release.RELEASE_BASE / run_id
        directory.mkdir()
        (directory / "manifest.json").write_text(json.dumps({"run_id": run_id}),
                                                 encoding="utf-8")
        yantai_release._write_txn({
            "txn_id": "startup-recover", "run_id": run_id,
            "status": "PREPARED",
            "created_at": "2026-12-13T00:00:00+08:00"})
        from app import yantai_api

        monkeypatch.setattr(yantai_api, "seed_event_store", lambda **k: None)
        monkeypatch.setattr(yantai_api, "warm_query_caches", lambda: None)
        monkeypatch.setattr(main, "_ensure_data", lambda: None)
        asyncio.run(main.on_startup())
        assert not directory.exists()
        statuses = {t["status"] for t in yantai_release._pending_txns()}
        assert statuses == {"ROLLED_BACK"}
    finally:
        (yantai_release.RELEASE_BASE, yantai_release.LATEST_PATH,
         yantai_release.PRUNE_AUDIT_PATH,
         yantai_release.AUDIT_PATH) = saved


def test_rollback_restores_paired_registry(tmp_path, monkeypatch):
    """回滚到旧版必须同时恢复该版本固化的站点注册表。"""
    import hashlib

    from app import yantai_release as yr

    saved = (yr.RELEASE_BASE, yr.LATEST_PATH, yr.PRUNE_AUDIT_PATH, yr.AUDIT_PATH)
    yr.RELEASE_BASE = tmp_path / "releases"
    yr.LATEST_PATH = yr.RELEASE_BASE / "LATEST.json"
    yr.PRUNE_AUDIT_PATH = tmp_path / "prune.jsonl"
    yr.AUDIT_PATH = tmp_path / "audit.jsonl"
    yr.RELEASE_BASE.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("YANTAI_SITE_TRACKS", str(tmp_path / "registry.json"))
    formal = tmp_path / "registry.json"
    try:
        contents = {}
        for idx, run_id in enumerate(("yt-nrt-20261212-170000-openw",
                                      "yt-nrt-20261212-180000-openw")):
            body = ('{"version":1,"next_seq":1,"tracks":{%s}}'
                    % ('"A":{}' if idx == 0 else '"B":{}')).encode()
            cand = tmp_path / f"cand-{idx}.json"
            cand.write_bytes(body)
            contents[run_id] = body
            result = yr.publish(
                run_id=run_id, trigger="open-watch-manual",
                source_as_of="2026-11-20", scenes=[], observations=[],
                candidates=[_candidate("E1")], events=[_event("E1")],
                sync_db=False,
                registry_commit={
                    "target": str(formal), "candidate": str(cand),
                    "existed": formal.exists(),
                    "expected_sha256": (hashlib.sha256(formal.read_bytes()).hexdigest()
                                        if formal.exists() else None)})
            assert result["ok"] is True
        assert formal.read_bytes() == contents["yt-nrt-20261212-180000-openw"]
        rolled = yr.rollback("yt-nrt-20261212-170000-openw")
        assert rolled["registry_restored"] is True
        assert formal.read_bytes() == contents["yt-nrt-20261212-170000-openw"]
        assert yr._slot_active(yr.migrate_slots(), "special_mining_belt") == \
            "yt-nrt-20261212-170000-openw"
    finally:
        (yr.RELEASE_BASE, yr.LATEST_PATH, yr.PRUNE_AUDIT_PATH,
         yr.AUDIT_PATH) = saved


# ------------------------- probe 两条路径固化（2026-12-14 损坏版本恢复 A1）
class ProbeParityTest(PublishTransactionTest):
    """把 probe_recovery.py 的正常/损坏两条路径放进既有回归文件。

    与独立文件 tests/test_release_recovery_v2.py 互为对照：这里保留最简断言，
    确保任何人只跑本文件也能覆盖“指针已切、提交日志未写”的两种结局。
    """

    class _Stop(BaseException):
        pass

    def _crash_before_commit(self, run_id: str):
        original = yantai_release._write_txn
        stop = self._Stop

        def crash(txn):
            if txn.get("status") == "COMMITTED":
                raise stop()
            return original(txn)

        yantai_release._write_txn = crash
        try:
            with self.assertRaises(self._Stop):
                self._publish_with_registry(run_id)
        finally:
            yantai_release._write_txn = original

    def test_probe_normal_path_marks_committed_once(self):
        run_id = "yt-nrt-20261209-180000-openw"
        full, _ = self._publish_with_registry("yt-nrt-20261207-120000-cdse",
                                              registry_commit=False)
        assert full["ok"] is True
        self._crash_before_commit(run_id)
        folder = yantai_release.RELEASE_BASE / run_id
        pointer = yantai_release.LATEST_PATH.read_bytes()
        first = yantai_release.recover_incomplete_transactions()
        assert [a for a in first if a["run_id"] == run_id] == \
            [{"run_id": run_id, "action": "mark_committed"}]
        statuses = [t["status"] for t in yantai_release._pending_txns()
                    if t.get("run_id") == run_id]
        assert statuses == ["COMMITTED"]
        assert folder.is_dir() and yantai_release.verify_checksums(folder)[0]
        assert yantai_release.LATEST_PATH.read_bytes() == pointer
        second = yantai_release.recover_incomplete_transactions()
        assert [a for a in second if a["run_id"] == run_id] == []

    def test_probe_damaged_path_blocks_and_preserves(self):
        run_id = "yt-nrt-20261209-180000-openw"
        self._publish_with_registry("yt-nrt-20261207-120000-cdse",
                                    registry_commit=False)
        self._crash_before_commit(run_id)
        folder = yantai_release.RELEASE_BASE / run_id
        (folder / "events_snapshot.json").write_text("{}", encoding="utf-8")
        pointer = yantai_release.LATEST_PATH.read_bytes()
        first = yantai_release.recover_incomplete_transactions()
        assert [a for a in first if a["run_id"] == run_id] == \
            [{"run_id": run_id, "action": "blocked"}]
        statuses = [t["status"] for t in yantai_release._pending_txns()
                    if t.get("run_id") == run_id and t.get("kind") != "integrity_fault"]
        assert statuses == [yantai_release.RECOVERY_BLOCKED]
        assert folder.is_dir()
        assert yantai_release.LATEST_PATH.read_bytes() == pointer
        with self.assertRaises(yantai_release.ReleaseBlocked):
            yantai_release.get_release(run_id)
        second = yantai_release.recover_incomplete_transactions()
        assert [a for a in second if a["run_id"] == run_id] == []
