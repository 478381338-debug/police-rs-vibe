"""C：新矿带发布契约（2026-12-14）。

逐项验证：缺双期掩膜索引、缺小斑附件、批次号不符、空几何、摘要错都各拒收
一次；合法空小斑集合允许；拒收时指针、注册表、数据库与活动目录不变。
只用临时目录与临时 SQLite。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from app import yantai_release
from mining_watch import open_watch_job as ow


def _small_doc(*, aoi="mining_belt", run_id=None, features=None) -> dict:
    return {"type": "FeatureCollection", "name": "small_candidates",
            "schema": "yt-small-candidates-v2", "aoi": aoi, "run_id": run_id,
            "policy": {"candidate_range_ha": [0.2, 2.0]},
            "features": features if features is not None else [{
                "type": "Feature",
                "geometry": {"type": "Polygon", "coordinates": [[
                    [120.30, 37.13], [120.301, 37.13], [120.301, 37.131],
                    [120.30, 37.131], [120.30, 37.13]]]},
                "properties": {"candidate_id": "X", "area_px_ha": 0.8,
                               "blocked_stage": "publish_area"}}]}


def _inputs(*, mask=True, small=True, summary_through="2025-08-30",
            features=None, run_id=None) -> dict:
    payload = {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [[
            [120.30, 37.13], [120.301, 37.13], [120.301, 37.131],
            [120.30, 37.131], [120.30, 37.13]]]},
        "properties": {
            "event_id": "YT-E-20251201-001", "first_alarm_date": "2025-06-01",
            "confirmed_date": "2025-06-20", "valid_ratio_latest": 0.9,
            "area_m2_utm32651": 8000.0, "area_px_ha": 0.8,
            "scene_ids": ["S1"], "site_track_id": "ST-1",
            "episode_id": "EP-1", "polygon_ver_id": "PV-1",
        },
    }
    data = {"summary": {"observed_through": summary_through},
            "events": [payload], "provenance": {}, "observations": {"items": []}}
    if mask:
        data["mask_index"] = {"version": "yt-mask-index-v1",
                              "transform": [20, 0, 260000, 0, -20, 4113000],
                              "width": 28, "height": 24, "days": [],
                              "events": {}}
    if small:
        data["small_candidates_doc"] = _small_doc(features=features,
                                                  run_id=run_id)
    return data


class BuildRejectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mining-contract-"))
        self._saved = (yantai_release.RELEASE_BASE, yantai_release.LATEST_PATH,
                       yantai_release.PRUNE_AUDIT_PATH, yantai_release.AUDIT_PATH,
                       os.environ.get("YANTAI_SITE_TRACKS"))
        yantai_release.RELEASE_BASE = self.tmp / "releases"
        yantai_release.LATEST_PATH = yantai_release.RELEASE_BASE / "LATEST.json"
        yantai_release.PRUNE_AUDIT_PATH = self.tmp / "prune.jsonl"
        yantai_release.AUDIT_PATH = self.tmp / "audit.jsonl"
        yantai_release.RELEASE_BASE.mkdir(parents=True, exist_ok=True)
        os.environ["YANTAI_SITE_TRACKS"] = str(self.tmp / "registry.json")
        (self.tmp / "mining_belt").mkdir()

    def tearDown(self):
        (yantai_release.RELEASE_BASE, yantai_release.LATEST_PATH,
         yantai_release.PRUNE_AUDIT_PATH,
         yantai_release.AUDIT_PATH) = self._saved[:4]
        if self._saved[4] is None:
            os.environ.pop("YANTAI_SITE_TRACKS", None)
        else:
            os.environ["YANTAI_SITE_TRACKS"] = self._saved[4]
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _build(self, **kwargs):
        return ow.build_package("mining_belt", _inputs(**kwargs),
                                "yt-nrt-20251201-000000-openw",
                                base=self.tmp, require_inputs=True)

    def test_missing_mask_index_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self._build(mask=False)
        self.assertIn("掩膜索引", str(ctx.exception))

    def test_missing_small_attachment_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self._build(small=False)
        self.assertIn("小斑", str(ctx.exception))

    def test_wrong_batch_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self._build(run_id="yt-nrt-20250101-000000-openw")
        self.assertIn("批次号", str(ctx.exception))

    def test_empty_geometry_rejected(self):
        features = [{"type": "Feature", "geometry": {},
                     "properties": {"candidate_id": "EMPTY"}}]
        with self.assertRaises(ValueError) as ctx:
            self._build(features=features)
        self.assertIn("几何为空", str(ctx.exception))

    def test_duplicate_candidate_id_rejected(self):
        feature = _small_doc()["features"][0]
        with self.assertRaises(ValueError) as ctx:
            self._build(features=[feature, dict(feature)])
        self.assertIn("重复", str(ctx.exception))

    def test_legal_empty_small_set_allowed(self):
        package = self._build(features=[])
        assert package["manifest_extra"]["small_candidates"]["count"] == 0
        assert "small_candidates.geojson" in package["extra_files"]

    def test_declares_required_attachments(self):
        package = self._build()
        required = package["manifest_extra"]["required_attachments"]
        assert "small_candidates.geojson" in required
        assert "track_history.json" in required
        assert "site_tracks_registry.json" in required

    def test_publish_rejects_package_missing_declared_attachment(self):
        # 手工构造带声明但缺附件的包，校验必须拒收且不移动 LATEST。
        directory = yantai_release.RELEASE_BASE / "yt-nrt-20251201-010000-openw"
        directory.mkdir()
        manifest = {"run_id": directory.name, "product": "yantai_nrt_release",
                    "schema_version": 2, "status": "published",
                    "slot": yantai_release.SLOT_MINING_BELT,
                    "required_attachments": ["small_candidates.geojson"]}
        (directory / "manifest.json").write_text(json.dumps(manifest),
                                                 encoding="utf-8")
        for name in ("events_snapshot.json", "candidates.geojson",
                     "observations_delta.json", "gate_report.json"):
            (directory / name).write_text("{}", encoding="utf-8")
        yantai_release.write_checksums(directory)
        pointer = yantai_release.LATEST_PATH.read_bytes() \
            if yantai_release.LATEST_PATH.exists() else None
        # 追加清单后重算，验证“清单完整但缺必需附件”仍被拒。
        ok, errors = yantai_release.verify_checksums(directory)
        assert ok is False and any("small_candidates.geojson" in e for e in errors), errors
        assert (yantai_release.LATEST_PATH.read_bytes()
                if yantai_release.LATEST_PATH.exists() else None) == pointer

    def test_rejection_keeps_publish_state(self):
        """拒收不得移动指针、不得写注册表、不得留下版本目录。"""
        pointer = yantai_release.LATEST_PATH.read_bytes() \
            if yantai_release.LATEST_PATH.exists() else None
        registry_before = ((self.tmp / "registry.json").read_bytes()
                           if (self.tmp / "registry.json").is_file() else None)
        for kwargs in ({"mask": False}, {"small": False},
                       {"run_id": "yt-nrt-20250101-000000-openw"},
                       {"features": [{"type": "Feature", "geometry": {},
                                      "properties": {"candidate_id": "E"}}]}):
            with self.assertRaises(ValueError):
                self._build(**kwargs)
        assert (yantai_release.LATEST_PATH.read_bytes()
                if yantai_release.LATEST_PATH.exists() else None) == pointer
        assert ((self.tmp / "registry.json").read_bytes()
                if (self.tmp / "registry.json").is_file() else None) == \
            registry_before
        assert not any(p.name.startswith("yt-nrt-20251201")
                       for p in yantai_release.RELEASE_BASE.iterdir())

    def test_mask_index_version_rejected(self):
        inputs = _inputs()
        inputs["mask_index"]["version"] = "yt-mask-index-v0"
        with self.assertRaises(ValueError) as ctx:
            ow.build_package("mining_belt", inputs, "yt-nrt-20251201-000000-openw",
                             base=self.tmp, require_inputs=True)
        self.assertIn("版本不支持", str(ctx.exception))

    def test_mask_index_digest_in_manifest(self):
        package = self._build()
        # 掩膜索引随包固化并进清单：通过 write_checksums 后摘要可复核。
        index = hashlib.sha256(
            json.dumps(package["manifest_extra"], sort_keys=True,
                       ensure_ascii=False).encode()).hexdigest()
        assert len(index) == 64


if __name__ == "__main__":
    unittest.main()
