"""版本保留策略测试：数量上限、TTL 与人工研判红线。"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from app import case_store, db, warning_store, yantai_layers, yantai_release, yantai_retention


class LayerRetentionTest(unittest.TestCase):
    def test_keep_latest_five_including_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "layers"
            slot = base / "L1_optical_change"
            slot.mkdir(parents=True)
            old = {
                "base": yantai_layers.LAYER_BASE,
                "registry": yantai_layers.REGISTRY_PATH,
                "audit": yantai_layers.PRUNE_AUDIT_PATH,
            }
            yantai_layers.LAYER_BASE = base
            yantai_layers.REGISTRY_PATH = base / "registry.json"
            yantai_layers.PRUNE_AUDIT_PATH = base / "prune_audit.jsonl"
            try:
                for i in range(1, 9):
                    d = slot / f"v{i}"
                    d.mkdir()
                    (d / "manifest.json").write_text("{}", encoding="utf-8")
                    # v8 最新，v1 最旧
                    os.utime(d, (time.time() - (9 - i) * 10,) * 2)
                # 非版本目录必须保留
                (slot / "notes").mkdir()
                (slot / "notes" / "readme.txt").write_text("keep", encoding="utf-8")
                yantai_layers._write_registry({
                    "schema": 1,
                    "slots": {"L1_optical_change": {"active_version": "v3"}},
                })
                result = yantai_layers.prune_versions("L1_optical_change", keep=5)
                kept = {p.name for p in slot.iterdir() if p.is_dir()}
                self.assertEqual(kept, {"v3", "v5", "v6", "v7", "v8", "notes"})
                self.assertEqual(set(result["kept"]),
                                 {"v3", "v5", "v6", "v7", "v8"})
                self.assertEqual(set(result["deleted"]), {"v1", "v2", "v4"})
                self.assertTrue((slot / "notes" / "readme.txt").is_file())
            finally:
                yantai_layers.LAYER_BASE = old["base"]
                yantai_layers.REGISTRY_PATH = old["registry"]
                yantai_layers.PRUNE_AUDIT_PATH = old["audit"]


class ReleaseRetentionTest(unittest.TestCase):
    def test_keep_latest_five_including_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "releases"
            base.mkdir()
            old = {
                "base": yantai_release.RELEASE_BASE,
                "latest": yantai_release.LATEST_PATH,
                "audit": yantai_release.PRUNE_AUDIT_PATH,
            }
            yantai_release.RELEASE_BASE = base
            yantai_release.LATEST_PATH = base / "LATEST.json"
            yantai_release.PRUNE_AUDIT_PATH = base / "prune_audit.jsonl"
            try:
                for i in range(1, 9):
                    d = base / f"yt-nrt-2026120{i}-120000-test"
                    d.mkdir()
                    (d / "manifest.json").write_text("{}", encoding="utf-8")
                    os.utime(d, (time.time() - (9 - i) * 10,) * 2)
                # 非发布目录必须保留
                (base / "scratch").mkdir()
                (base / "scratch" / "x.txt").write_text("keep", encoding="utf-8")
                yantai_release.LATEST_PATH.write_text(json.dumps({
                    "active_run_id": "yt-nrt-20261203-120000-test",
                    "history": [],
                }), encoding="utf-8")
                result = yantai_release.prune_releases(keep=5)
                kept = {p.name for p in base.iterdir()
                        if p.is_dir() and (p / "manifest.json").is_file()}
                self.assertEqual(len(kept), 5)
                self.assertIn("yt-nrt-20261203-120000-test", kept)
                self.assertIn("yt-nrt-20261208-120000-test", kept)
                self.assertNotIn("yt-nrt-20261201-120000-test", kept)
                self.assertEqual(len(result["deleted"]), 3)
                self.assertTrue((base / "scratch" / "x.txt").is_file())
            finally:
                yantai_release.RELEASE_BASE = old["base"]
                yantai_release.LATEST_PATH = old["latest"]
                yantai_release.PRUNE_AUDIT_PATH = old["audit"]


class RollbackReferenceTest(unittest.TestCase):
    def test_pinned_version_survives_prune_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = {
                "layer_base": yantai_layers.LAYER_BASE,
                "registry": yantai_layers.REGISTRY_PATH,
                "layer_audit": yantai_layers.PRUNE_AUDIT_PATH,
                "runs": yantai_layers.RUNS_BASE,
                "keep": yantai_layers.KEEP_VERSIONS,
                "rel_base": yantai_release.RELEASE_BASE,
                "latest": yantai_release.LATEST_PATH,
                "rel_audit": yantai_release.PRUNE_AUDIT_PATH,
            }
            yantai_layers.LAYER_BASE = root / "layers"
            yantai_layers.REGISTRY_PATH = root / "layers" / "registry.json"
            yantai_layers.PRUNE_AUDIT_PATH = root / "layers" / "prune_audit.jsonl"
            yantai_layers.RUNS_BASE = root / "layers" / "runs"
            yantai_layers.KEEP_VERSIONS = 20
            yantai_release.RELEASE_BASE = root / "releases"
            yantai_release.LATEST_PATH = root / "releases" / "LATEST.json"
            yantai_release.PRUNE_AUDIT_PATH = root / "releases" / "prune_audit.jsonl"
            try:
                src = root / "src"
                src.mkdir(parents=True)
                geojson = src / "candidates_land.geojson"
                geojson.write_text(
                    '{"type":"FeatureCollection","features":[]}', encoding="utf-8")
                versions = []
                snapshot = None
                for index in range(8):
                    info = yantai_layers.write_version(
                        "L1_optical_change",
                        {"candidates_land.geojson": geojson},
                        source="cdse", data_date="2026-12-03")
                    versions.append(info["version"])
                    if index == 1:
                        snapshot = yantai_layers.snapshot()
                run_id = "yt-nrt-20261203-120000-ref"
                published = yantai_release.publish(
                    run_id=run_id, trigger="cdse", source_as_of="2026-12-03",
                    scenes=[], observations=[], candidates=[], events=[],
                    manifest_extra={"slot_snapshot": snapshot}, sync_db=False)
                self.assertTrue(published["ok"], published)

                yantai_layers.KEEP_VERSIONS = 5
                result = yantai_layers.prune_versions(
                    "L1_optical_change", keep=5)
                self.assertIn(versions[1], result["pinned"])
                self.assertTrue(
                    (root / "layers" / "L1_optical_change" / versions[1]).is_dir(),
                    "被发布引用的版本不得删除")

                rolled = yantai_release.rollback(run_id)
                self.assertEqual(rolled["active_run_id"], run_id)
                self.assertEqual(
                    yantai_layers.active_entry("L1_optical_change")["active_version"],
                    versions[1])
            finally:
                yantai_layers.LAYER_BASE = old["layer_base"]
                yantai_layers.REGISTRY_PATH = old["registry"]
                yantai_layers.PRUNE_AUDIT_PATH = old["layer_audit"]
                yantai_layers.RUNS_BASE = old["runs"]
                yantai_layers.KEEP_VERSIONS = old["keep"]
                yantai_release.RELEASE_BASE = old["rel_base"]
                yantai_release.LATEST_PATH = old["latest"]
                yantai_release.PRUNE_AUDIT_PATH = old["rel_audit"]


class ReleaseTtlTest(unittest.TestCase):
    def test_ttl_prunes_old_and_marks_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "releases"
            base.mkdir()
            old = {
                "base": yantai_release.RELEASE_BASE,
                "latest": yantai_release.LATEST_PATH,
                "audit": yantai_release.PRUNE_AUDIT_PATH,
            }
            yantai_release.RELEASE_BASE = base
            yantai_release.LATEST_PATH = base / "LATEST.json"
            yantai_release.PRUNE_AUDIT_PATH = base / "prune_audit.jsonl"
            try:
                history = []
                names = []
                for index in range(1, 7):
                    name = f"yt-nrt-2026110{index}-120000-test"
                    names.append(name)
                    directory = base / name
                    directory.mkdir()
                    (directory / "manifest.json").write_text("{}", encoding="utf-8")
                    age_days = 50 if index <= 4 else 1
                    stamp = time.time() - age_days * 86400
                    os.utime(directory, (stamp, stamp))
                    history.append({"run_id": name, "status": "superseded"})
                yantai_release.LATEST_PATH.write_text(json.dumps({
                    "active_run_id": names[-1],
                    "history": history,
                }), encoding="utf-8")
                result = yantai_release.prune_releases(keep=6, ttl_days=30)
                self.assertIn(names[0], result["deleted"])
                self.assertNotIn(names[4], result["deleted"])
                self.assertGreaterEqual(len(result["kept"]), 2)
                self.assertEqual(result["keep"], 6)
                data = yantai_release.latest()
                deleted = set(result["deleted"])
                for item in data["history"]:
                    if item["run_id"] in deleted:
                        self.assertTrue(item.get("pruned"))
            finally:
                yantai_release.RELEASE_BASE = old["base"]
                yantai_release.LATEST_PATH = old["latest"]
                yantai_release.PRUNE_AUDIT_PATH = old["audit"]


class WarningDbRedLineTest(unittest.TestCase):
    def test_manual_review_and_case_never_deleted(self):
        import datetime as dt

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = {
                "db": db.DB_PATH,
                "instance": case_store.INSTANCE,
                "evidence": case_store.EVIDENCE_DIR,
                "cold": yantai_retention.COLD_BASE,
            }
            db.DB_PATH = root / "police.db"
            case_store.INSTANCE = root / "instance"
            case_store.EVIDENCE_DIR = case_store.INSTANCE / "evidence"
            yantai_retention.COLD_BASE = root / "cold"
            case_store.init_db()
            try:
                def _event(event_id):
                    return {
                        "id": event_id, "title": event_id, "domain": "mining",
                        "priority": "P3", "area_ha": 1.0,
                        "observation_status": "valid",
                        "activity_status": "变化线索（待核）",
                        "compliance_status": "暂不评估（资料未取得）",
                        "disposition_status": "待复核",
                        "score_label": "多源证据排序分（未校准）",
                    }

                warning_store.sync_events(
                    [_event("OLD-AUTO"), _event("OLD-REVIEWED")],
                    run_id="yt-nrt-20260901-120000-old",
                    product="yantai_nrt_release",
                    model_version="yantai-nrt-v1",
                    source_as_of="2026-09-01")
                old_ts = (dt.datetime.now(dt.timezone.utc)
                          - dt.timedelta(days=120)).isoformat(timespec="seconds")
                with case_store.write_conn() as conn:
                    conn.execute(
                        "UPDATE warning_events SET updated_at=?, created_at=? "
                        "WHERE event_id IN (?, ?)",
                        (old_ts, old_ts, "OLD-AUTO", "OLD-REVIEWED"))
                reviewer = case_store.authenticate("reviewer", "Reviewer@12345")
                warning_store.record_warning_review(
                    reviewer, "OLD-REVIEWED", "非采掘变化", "人工研判保留", "单测")

                section = yantai_retention._section()
                result = yantai_retention._prune_warning_db(
                    section, dt.datetime.now(dt.timezone.utc), dry_run=False)
                self.assertEqual(result["deleted"], 1)
                with self.assertRaises(LookupError):
                    warning_store.get_warning_event("OLD-AUTO")
                self.assertIsNotNone(
                    warning_store.get_warning_event("OLD-REVIEWED"),
                    "带人工研判的事件不得删除")
                self.assertTrue(Path(result["backup"]).is_file())
            finally:
                db.DB_PATH = old["db"]
                case_store.INSTANCE = old["instance"]
                case_store.EVIDENCE_DIR = old["evidence"]
                yantai_retention.COLD_BASE = old["cold"]


class CacheRetentionTest(unittest.TestCase):
    def test_old_cache_deleted_and_fresh_tmp_protected(self):
        import datetime as dt
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "tile_cache"
            dot_tmp = root / ".tmp"
            cache.mkdir()
            dot_tmp.mkdir()
            old_file = cache / "old.tile"
            old_file.write_text("old", encoding="utf-8")
            old_stamp = time.time() - 20 * 86400
            os.utime(old_file, (old_stamp, old_stamp))
            fresh_file = dot_tmp / "fresh.json"
            fresh_file.write_text("{}", encoding="utf-8")
            now = dt.datetime.now(dt.timezone.utc)
            section = yantai_retention._section()
            with mock.patch.object(yantai_retention, "CACHE_DIRS",
                                   (cache, dot_tmp)):
                yantai_retention._prune_caches(section, now, dry_run=False)
            self.assertFalse(old_file.exists(), "超过 14 天的缓存应删除")
            self.assertTrue(fresh_file.exists(), ".tmp 内 24 小时文件必须保护")


class RetentionFreedBytesTest(unittest.TestCase):
    """A1：先采样再删除，freed_bytes 不得恒为 0。"""

    def test_releases_and_layers_report_freed_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel_base = root / "releases"
            layer_base = root / "layers"
            rel_base.mkdir()
            slot = layer_base / "L1_optical_change"
            slot.mkdir(parents=True)
            old = {
                "rel_base": yantai_release.RELEASE_BASE,
                "latest": yantai_release.LATEST_PATH,
                "rel_audit": yantai_release.PRUNE_AUDIT_PATH,
                "layer_base": yantai_layers.LAYER_BASE,
                "registry": yantai_layers.REGISTRY_PATH,
                "layer_audit": yantai_layers.PRUNE_AUDIT_PATH,
                "keep": yantai_layers.KEEP_VERSIONS,
            }
            yantai_release.RELEASE_BASE = rel_base
            yantai_release.LATEST_PATH = rel_base / "LATEST.json"
            yantai_release.PRUNE_AUDIT_PATH = rel_base / "prune_audit.jsonl"
            yantai_layers.LAYER_BASE = layer_base
            yantai_layers.REGISTRY_PATH = layer_base / "registry.json"
            yantai_layers.PRUNE_AUDIT_PATH = layer_base / "prune_audit.jsonl"
            yantai_layers.KEEP_VERSIONS = 5
            try:
                names = []
                for i in range(1, 9):
                    name = f"yt-nrt-2026120{i}-120000-test"
                    names.append(name)
                    directory = rel_base / name
                    directory.mkdir()
                    (directory / "manifest.json").write_text("{}", encoding="utf-8")
                    (directory / "payload.bin").write_bytes(b"x" * 1024)
                    stamp = time.time() - (9 - i) * 10
                    os.utime(directory, (stamp, stamp))
                yantai_release.LATEST_PATH.write_text(json.dumps({
                    "active_run_id": names[-1], "history": [],
                }), encoding="utf-8")
                for i in range(1, 9):
                    directory = slot / f"v{i}"
                    directory.mkdir()
                    (directory / "manifest.json").write_text("{}", encoding="utf-8")
                    (directory / "payload.bin").write_bytes(b"y" * 1024)
                    stamp = time.time() - (9 - i) * 10
                    os.utime(directory, (stamp, stamp))
                yantai_layers._write_registry({
                    "schema": 1,
                    "slots": {"L1_optical_change": {"active_version": "v8"}},
                })

                now = datetime.now(timezone.utc)
                rel_section = yantai_retention._section()
                rel_result = yantai_retention._prune_releases(
                    rel_section, now, dry_run=False)
                self.assertEqual(len(rel_result["deleted"]), 3)
                self.assertGreater(rel_section["freed_bytes"], 0,
                                   "发布目录删除后必须按删除前大小统计")
                self.assertGreaterEqual(rel_section["freed_bytes"], 3 * 1024)

                layer_section = yantai_retention._section()
                layer_result = yantai_retention._prune_layers(
                    layer_section, now, dry_run=False)
                deleted = sum(len(info["deleted"])
                              for info in layer_result["slots"].values())
                self.assertEqual(deleted, 3)
                self.assertGreater(layer_section["freed_bytes"], 0,
                                   "槽位版本删除后必须按删除前大小统计")
                self.assertGreaterEqual(layer_section["freed_bytes"], 3 * 1024)
            finally:
                yantai_release.RELEASE_BASE = old["rel_base"]
                yantai_release.LATEST_PATH = old["latest"]
                yantai_release.PRUNE_AUDIT_PATH = old["rel_audit"]
                yantai_layers.LAYER_BASE = old["layer_base"]
                yantai_layers.REGISTRY_PATH = old["registry"]
                yantai_layers.PRUNE_AUDIT_PATH = old["layer_audit"]
                yantai_layers.KEEP_VERSIONS = old["keep"]


class PrunedHistoryBackfillTest(unittest.TestCase):
    """A2：历史目录已不存在时，即使本次没有删除也要补标 pruned。"""

    def test_missing_history_dirs_marked_pruned(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "releases"
            base.mkdir()
            old = {
                "base": yantai_release.RELEASE_BASE,
                "latest": yantai_release.LATEST_PATH,
                "audit": yantai_release.PRUNE_AUDIT_PATH,
            }
            yantai_release.RELEASE_BASE = base
            yantai_release.LATEST_PATH = base / "LATEST.json"
            yantai_release.PRUNE_AUDIT_PATH = base / "prune_audit.jsonl"
            try:
                existing = "yt-nrt-20261203-120000-live"
                missing = "yt-nrt-20261202-180106-baseline"
                (base / existing).mkdir()
                (base / existing / "manifest.json").write_text(
                    "{}", encoding="utf-8")
                yantai_release.LATEST_PATH.write_text(json.dumps({
                    "active_run_id": existing,
                    "history": [
                        {"run_id": missing, "action": "publish",
                         "status": "superseded"},
                        {"run_id": existing, "action": "publish",
                         "status": "active"},
                    ],
                }), encoding="utf-8")
                result = yantai_release.prune_releases(keep=5)
                self.assertEqual(result["deleted"], [],
                                 "没有可删目录时也要补标历史")
                history = {item["run_id"]: item
                           for item in yantai_release.latest()["history"]}
                self.assertTrue(history[missing].get("pruned"))
                self.assertTrue(history[missing].get("pruned_at"))
                self.assertFalse(history[existing].get("pruned"))
            finally:
                yantai_release.RELEASE_BASE = old["base"]
                yantai_release.LATEST_PATH = old["latest"]
                yantai_release.PRUNE_AUDIT_PATH = old["audit"]


class RetentionAuditTest(unittest.TestCase):
    """A3：dry-run 不落盘、单条压缩、5 MB 轮转。"""

    _PRUNERS = ("_prune_releases", "_prune_layers", "_prune_layer_runs",
                "_prune_platform_runs", "_prune_inbox_batches",
                "_prune_river_runs", "_prune_caches", "_prune_logs",
                "_prune_warning_db")

    def test_dry_run_does_not_write_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            old = yantai_release.RELEASE_BASE
            yantai_release.RELEASE_BASE = base
            patches = [mock.patch.object(yantai_retention, name,
                                         return_value={})
                       for name in self._PRUNERS]
            try:
                for patcher in patches:
                    patcher.start()
                yantai_retention.run_all(dry_run=True, include_db=False)
                audit = base / "retention_audit.jsonl"
                self.assertFalse(audit.exists(), "dry-run 不得写审计日志")
                yantai_retention.run_all(dry_run=False, include_db=False)
                self.assertTrue(audit.is_file())
                self.assertEqual(len(audit.read_text(
                    encoding="utf-8").strip().splitlines()), 1)
            finally:
                for patcher in patches:
                    patcher.stop()
                yantai_release.RELEASE_BASE = old

    def test_audit_compacted_and_rotated(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            old_base = yantai_release.RELEASE_BASE
            old_max = yantai_retention.AUDIT_MAX_BYTES
            yantai_release.RELEASE_BASE = base
            yantai_retention.AUDIT_MAX_BYTES = 200
            try:
                summary = {
                    "status": "ok", "at": "2026-12-04T00:00:00+00:00",
                    "dry_run": False, "deleted_count": 500,
                    "freed_bytes": 123,
                    "sections": {"caches": {
                        "deleted": [f"/tmp/cache/{i}.tile" for i in range(500)],
                        "skipped": [],
                        "freed_bytes": 4096,
                        "errors": [],
                        "result": {"deleted": [f"/tmp/{i}" for i in range(500)]},
                    }},
                }
                yantai_retention._audit(summary)
                path = base / "retention_audit.jsonl"
                line = path.read_text(encoding="utf-8").strip()
                self.assertLess(len(line.encode("utf-8")), 4096,
                                "单条审计记录必须 < 4 KB")
                data = json.loads(line)
                section = data["sections"]["caches"]
                self.assertEqual(len(section["deleted"]),
                                 yantai_retention.AUDIT_LIST_LIMIT)
                self.assertEqual(section["deleted_count"], 500)
                self.assertNotIn("result", section)
                for _ in range(5):
                    yantai_retention._audit(summary)
                for index in (1, 2, 3):
                    self.assertTrue(
                        (base / f"retention_audit.jsonl.{index}").is_file())
                self.assertFalse(
                    (base / "retention_audit.jsonl.4").exists(),
                    "轮转最多保留 3 份")
            finally:
                yantai_release.RELEASE_BASE = old_base
                yantai_retention.AUDIT_MAX_BYTES = old_max


if __name__ == "__main__":
    unittest.main()