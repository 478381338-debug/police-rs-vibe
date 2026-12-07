"""隔离批次门禁回归：服务加载、多源合并与 M1 样本池共用同一判定。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from mining_watch import quality_gates


def _registry() -> dict:
    return {
        "batches": [{
            "batch_id": "quarantined_20261203_batch",
            "status": "quarantined",
            "release_id": "yt-nrt-20261206-140058-layers-c96c",
            "run_ids": ["yt-nrt-20261204-112558-baseline"],
            "channels": ["river"],
        }]
    }


class QuarantineRegistryTests(unittest.TestCase):
    def test_event_matches_run_and_channel_only(self):
        reg = _registry()
        self.assertTrue(quality_gates.is_quarantined_event(
            {"run_id": "yt-nrt-20261204-112558-baseline", "domain": "river"},
            registry=reg))
        # 同一 run 的陆地事件不受影响。
        self.assertFalse(quality_gates.is_quarantined_event(
            {"run_id": "yt-nrt-20261204-112558-baseline", "domain": "mining"},
            registry=reg))
        # 其他 run 不受影响。
        self.assertFalse(quality_gates.is_quarantined_event(
            {"run_id": "yt-nrt-20261204-100233-cdse", "domain": "river"},
            registry=reg))

    def test_batch_id_matches_release_and_batch(self):
        reg = _registry()
        self.assertTrue(quality_gates.is_quarantined_batch(
            "yt-nrt-20261206-140058-layers-c96c", registry=reg))
        self.assertTrue(quality_gates.is_quarantined_batch(
            "quarantined_20261203_batch", registry=reg))
        self.assertFalse(quality_gates.is_quarantined_batch(
            "yt-nrt-20261205-105320-layers-baae", registry=reg))

    def test_filter_counts_and_keeps_land(self):
        events = [
            {"id": "RIV-1", "run_id": "yt-nrt-20261204-112558-baseline", "domain": "river"},
            {"id": "MC-1", "run_id": "yt-nrt-20261204-112558-baseline", "domain": "mining"},
        ]
        kept, dropped = quality_gates.filter_quarantined_events(
            events, registry=_registry())
        self.assertEqual([e["id"] for e in kept], ["MC-1"])
        self.assertEqual(dropped, 1)

    def test_registry_file_missing_degrades_to_empty(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "registry.json"
            self.assertEqual(
                quality_gates.load_quarantine_registry(missing), {"batches": []})
            self.assertFalse(quality_gates.is_quarantined_event(
                {"run_id": "x", "domain": "river"}, registry={"batches": []}))

    def test_live_registry_parses(self):
        reg = quality_gates.load_quarantine_registry()
        self.assertTrue(reg.get("batches"), "仓库内应带隔离登记表")
        batch = reg["batches"][0]
        self.assertEqual(batch["batch_id"], "quarantined_20261203_batch")
        self.assertTrue(batch["run_ids"])


class BatchManifestTests(unittest.TestCase):
    def test_degraded_corridor_marks_batch(self):
        manifest = {"observations": [
            {"aoi": "wulonghe", "corridor_source": "aoi_bbox"},
            {"aoi": "jiehe", "corridor_source": "river_line"},
        ]}
        reasons = quality_gates.batch_manifest_quarantine_reasons(manifest)
        self.assertEqual(reasons, ["wulonghe:aoi_bbox"])

    def test_clean_batch_has_no_reason(self):
        manifest = {"batch_status": "clean", "observations": [
            {"aoi": "jiehe", "corridor_source": "river_line"},
        ]}
        self.assertEqual(quality_gates.batch_manifest_quarantine_reasons(manifest), [])

    def test_quarantine_archive_is_verifiable(self):
        root = Path(__file__).resolve().parents[1]
        archive = (root / "data" / "yantai_releases" / "quarantine"
                   / "quarantined_20261203_batch")
        payload = json.loads((archive / "QUARANTINE.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "quarantined")
        self.assertTrue(payload["files"])
        for name, meta in payload["files"].items():
            file_path = archive / name
            self.assertTrue(file_path.is_file(), name)
            self.assertGreater(meta["bytes"], 0, name)


if __name__ == "__main__":
    unittest.main()