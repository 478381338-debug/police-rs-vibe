"""NRT 闭环测试：S1 过滤、跨日去重、收件箱幂等、L1 镜像、河道不断流、连续细排分。"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import numpy as np
from rasterio.transform import Affine

from app import (case_store, config, db, yantai_layer_pipeline, yantai_layers,
                 yantai_nrt, yantai_release, yantai_watch,
                 scenario as scenario_mod)
from mining_watch import evidence
from mining_watch.settings import load_config


def _scene(scene_id: str, dt: str, cloud: float = 5.0) -> dict:
    return {"id": scene_id, "datetime": dt, "cloud_cover": cloud,
            "tile": "T51STB", "source": "cdse"}


class NrtClosureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="yantai-closure-"))
        self._old = {
            "rel_base": yantai_release.RELEASE_BASE,
            "latest": yantai_release.LATEST_PATH,
            "rel_audit": yantai_release.PRUNE_AUDIT_PATH,
            "layer_base": yantai_layers.LAYER_BASE,
            "registry": yantai_layers.REGISTRY_PATH,
            "layer_audit": yantai_layers.PRUNE_AUDIT_PATH,
            "runs": yantai_layers.RUNS_BASE,
            "gee_inbox": yantai_nrt.GEE_INBOX,
            "multi": yantai_nrt.MULTI_BASE,
            "ledger": yantai_nrt.OBSERVATION_LEDGER,
            "db": db.DB_PATH,
            "instance": case_store.INSTANCE,
            "evidence": case_store.EVIDENCE_DIR,
        }
        db.DB_PATH = self.tmp / "police.db"
        case_store.INSTANCE = self.tmp / "instance"
        case_store.EVIDENCE_DIR = case_store.INSTANCE / "evidence"
        case_store.init_db()
        yantai_release.RELEASE_BASE = self.tmp / "releases"
        yantai_release.LATEST_PATH = yantai_release.RELEASE_BASE / "LATEST.json"
        yantai_release.PRUNE_AUDIT_PATH = self.tmp / "releases" / "prune_audit.jsonl"
        yantai_layers.LAYER_BASE = self.tmp / "yantai_layers"
        yantai_layers.REGISTRY_PATH = yantai_layers.LAYER_BASE / "registry.json"
        yantai_layers.PRUNE_AUDIT_PATH = yantai_layers.LAYER_BASE / "prune_audit.jsonl"
        yantai_layers.RUNS_BASE = yantai_layers.LAYER_BASE / "runs"
        yantai_nrt.MULTI_BASE = self.tmp / "yantai_multisource"
        yantai_nrt.OBSERVATION_LEDGER = self.tmp / "yantai_nrt" / "observations.jsonl"

    def tearDown(self):
        yantai_release.RELEASE_BASE = self._old["rel_base"]
        yantai_release.LATEST_PATH = self._old["latest"]
        yantai_release.PRUNE_AUDIT_PATH = self._old["rel_audit"]
        yantai_layers.LAYER_BASE = self._old["layer_base"]
        yantai_layers.REGISTRY_PATH = self._old["registry"]
        yantai_layers.PRUNE_AUDIT_PATH = self._old["layer_audit"]
        yantai_layers.RUNS_BASE = self._old["runs"]
        yantai_nrt.GEE_INBOX = self._old["gee_inbox"]
        yantai_nrt.MULTI_BASE = self._old["multi"]
        yantai_nrt.OBSERVATION_LEDGER = self._old["ledger"]
        db.DB_PATH = self._old["db"]
        case_store.INSTANCE = self._old["instance"]
        case_store.EVIDENCE_DIR = self._old["evidence"]
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------ FIX-2
    def test_run_cdse_ignores_s1_and_dedupes_same_scene(self):
        calls: list[tuple[str, str]] = []

        def fake_watch(days=None):
            return {
                "first_baseline": False,
                "trigger_scenes": [
                    _scene("S2A_20261201_A", "2026-12-01T10:00:00"),
                    _scene("S2A_20261202_A", "2026-12-02T10:00:00"),
                    {"id": "S1C_20261201_SLC", "datetime": "2026-12-01T06:00:00",
                     "tile": "T51STB", "cloud_cover": None, "source": "cdse"},
                ],
                "checked_at": "2026-12-02T00:00:00Z", "source": "cdse",
                "source_degraded": False, "counts": {}, "errors": [],
            }

        def fake_analyze(aoi, target_date, cfg):
            calls.append((aoi.key, target_date))
            obs = {"aoi": aoi.key, "aoi_name": aoi.name,
                   "target_date": target_date, "status": "valid",
                   "valid_ratio": 0.9, "cloud_cover": 5.0,
                   "target_scenes": ["S2A_SHARED"]}
            diag = {"aoi": aoi.key, "target_date": target_date,
                    "target_scene_ids": ["S2A_SHARED"]}
            return [], [obs], [], diag

        with mock.patch.object(yantai_watch, "check", side_effect=fake_watch), \
                mock.patch.object(yantai_nrt, "_analyze_aoi", side_effect=fake_analyze), \
                mock.patch.object(yantai_nrt, "_ensure_transport", return_value=None):
            result = yantai_nrt.run_cdse()
        self.assertTrue(result["ok"], result)
        dates = {item[1] for item in calls}
        self.assertEqual(dates, {"2026-12-01", "2026-12-02"},
                         "只应分析 S2 日期，不得把 S1 拍摄日混入光学重算")
        self.assertEqual(result["s1_pending_insar"], 1)
        aoi_count = len(load_config().aois)
        self.assertEqual(len(calls), aoi_count * 2)
        self.assertEqual(result["deduplicated"], aoi_count,
                         "同 AOI 同景第二次出现必须去重")

    def test_run_cdse_s1_only_registers_pending_insar(self):
        with mock.patch.object(yantai_watch, "check", return_value={
                "first_baseline": False,
                "trigger_scenes": [{
                    "id": "S1C_20261201_SLC", "datetime": "2026-12-01T06:00:00",
                    "tile": "T51STB", "cloud_cover": None, "source": "cdse"}],
                "checked_at": "2026-12-02T00:00:00Z", "source": "cdse",
                "source_degraded": False, "counts": {}, "errors": []}), \
                mock.patch.object(yantai_nrt, "_analyze_aoi",
                                  side_effect=AssertionError("不得执行光学重算")), \
                mock.patch.object(yantai_nrt, "_ensure_transport", return_value=None):
            result = yantai_nrt.run_cdse()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "s1_pending_insar")
        self.assertEqual(result["candidates"], 0)
        self.assertIsNone(result["run_id"], "S1-only 不得发布版本")
        self.assertIsNone(yantai_release.latest().get("active_run_id"),
                          "LATEST 不得被空发布移动")
        lines = yantai_nrt.OBSERVATION_LEDGER.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        ledger = json.loads(lines[0])
        self.assertEqual(ledger["scene_id"], "S1C_20261201_SLC")
        self.assertTrue(ledger["pending_insar"])
        self.assertEqual(ledger["meta"]["s1_new_scenes"], ["S1C_20261201_SLC"])

    # ------------------------------------------------------ FIX-3
    def test_gee_inbox_incomplete_then_idempotent(self):
        with mock.patch.object(config, "DATA", self.tmp):
            inbox_root = self.tmp / "yantai_gee" / "inbox"
            inbox = inbox_root / "20261203"
            inbox.mkdir(parents=True)
            (inbox / "20261203_manifest_gee.geojson").write_text(
                '{"type":"FeatureCollection","features":[]}', encoding="utf-8")
            (inbox / "20261203_river_observations.geojson").write_text(
                '{"type":"FeatureCollection","features":[]}', encoding="utf-8")
            yantai_nrt.GEE_INBOX = inbox_root
            first = yantai_nrt.run_gee()
            self.assertEqual(first["status"], "incomplete_batch", first)
            marker = json.loads((inbox / ".nrt_processed.json").read_text(
                encoding="utf-8"))
            self.assertEqual(marker["status"], "waiting_incomplete")
            after_first = sorted(p.name for p in (self.tmp / "yantai_gee").iterdir())
            second = yantai_nrt.run_gee()
            self.assertEqual(second["status"], "no_new", second)
            after_second = sorted(p.name for p in (self.tmp / "yantai_gee").iterdir())
            self.assertEqual(after_first, after_second,
                             "半成品批次不得创建空的 gee-nrt-* 目录")

    def test_gee_inbox_autoruns_raster_to_candidates(self):
        with mock.patch.object(config, "DATA", self.tmp):
            inbox_root = self.tmp / "yantai_gee" / "inbox"
            inbox = inbox_root / "20261203"
            inbox.mkdir(parents=True)
            (inbox / "20261203_manifest_gee.geojson").write_text(
                '{"type":"FeatureCollection","features":[]}', encoding="utf-8")
            (inbox / "20261203_land_raster_penglai.tif").write_bytes(b"fake")
            yantai_nrt.GEE_INBOX = inbox_root

            def fake_convert(argv):
                (inbox / "candidates_land_penglai.geojson").write_text(
                    '{"type":"FeatureCollection","features":[]}', encoding="utf-8")
                return 0

            def fake_ingest(argv):
                run_id = argv[argv.index("--run-id") + 1]
                run_dir = self.tmp / "yantai_gee" / run_id
                run_dir.mkdir(parents=True)
                (run_dir / "manifest.json").write_text("{}", encoding="utf-8")
                (run_dir / "candidates_land.geojson").write_text(
                    '{"type":"FeatureCollection","features":[]}', encoding="utf-8")
                (run_dir / "river_observations.json").write_text(
                    '{"segments":[]}', encoding="utf-8")
                return 0

            def fake_merge(argv):
                path = self.tmp / "yantai_evidence" / "events_multisource.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('{"display":[]}', encoding="utf-8")
                return 0

            published = {"ok": True, "run_id": "yt-nrt-20261204-120000-gee",
                         "gate": {"ok": True}}
            from scripts import gee_land_raster_to_candidates, yantai_gee_ingest
            from scripts import yantai_merge_multisource

            with mock.patch.object(gee_land_raster_to_candidates, "main",
                                   side_effect=fake_convert) as convert, \
                    mock.patch.object(yantai_gee_ingest, "main_with_args",
                                      side_effect=fake_ingest), \
                    mock.patch.object(yantai_merge_multisource, "main_with_args",
                                      side_effect=fake_merge), \
                    mock.patch.object(yantai_release, "publish",
                                      return_value=published):
                result = yantai_nrt.run_gee()
                self.assertTrue(convert.called,
                                "存在 land_raster 时必须自动转候选")
                self.assertEqual(result["status"], "published", result)
                marker = json.loads((inbox / ".nrt_processed.json").read_text(
                    encoding="utf-8"))
                self.assertEqual(marker["status"], "published")
                again = yantai_nrt.run_gee()
                self.assertEqual(again["status"], "no_new", again)

    # ------------------------------------------------------ FIX-4 / FIX-5
    def test_l1_mirror_and_river_channel(self):
        h = w = 40
        baseline = {key: np.full((1, h, w), value, "float32") for key, value in {
            "blue": 0.05, "green": 0.08, "red": 0.08, "nir": 0.35,
            "swir16": 0.12, "swir22": 0.10, "scl": 5.0}.items()}
        target = {key: value.copy() for key, value in baseline.items()}
        patch_mask = np.zeros((h, w), dtype=bool)
        patch_mask[5:15, 5:15] = True
        for key, value in {"blue": 0.16, "green": 0.18, "red": 0.28,
                           "nir": 0.16, "swir16": 0.40, "swir22": 0.36}.items():
            target[key][0][patch_mask] = value

        def fake_search(bbox, date_from, date_to, max_cloud=40.0):
            year = date_from[:4]
            return ([{"id": f"S2A_{year}_TEST", "properties": {
                "datetime": f"{year}-12-01T10:00:00Z", "eo:cloud_cover": 5.0,
                "s2:mgrs_tile": "T51STB"}, "assets": {}}], "cdse", [])

        def fake_read(items, bbox, resolution=20, grid=None, workers=2):
            is_target = "2026" in str(items[0].get("id"))
            return {"bands": target if is_target else baseline,
                    "dates": [], "clouds": [5.0], "ids": [],
                    "transform": Affine(20, 0, 500000, 0, -20, 4100000),
                    "crs": "EPSG:32651", "shape": (h, w), "resolution": 20}

        def fake_watch(days=None):
            return {"first_baseline": False, "trigger_scenes": [{
                "id": "S2A_2026_TEST", "datetime": "2026-12-01T10:00:00",
                "cloud_cover": 5.0, "tile": "T51STB", "source": "cdse"}],
                "checked_at": "2026-12-02T00:00:00Z", "source": "cdse",
                "source_degraded": False, "counts": {}, "errors": []}

        with mock.patch.object(config, "DATA", self.tmp), \
                mock.patch.object(yantai_watch, "check", side_effect=fake_watch), \
                mock.patch.object(yantai_nrt, "_search_items", side_effect=fake_search), \
                mock.patch.object(yantai_nrt, "_ensure_transport", return_value=None), \
                mock.patch.object(yantai_nrt.landcover_mod, "load_worldcover_grid",
                                  return_value=None), \
                mock.patch.object(yantai_nrt.fetch, "read_stack", side_effect=fake_read):
            result = yantai_nrt.run_cdse()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["l1"], result.get("l1_error"))
        active = yantai_layers.active_entry("L1_optical_change")
        self.assertIsNotNone(active, "NRT 发布后 L1 必须自动激活")
        self.assertEqual(active["active_version"], result["l1"]["version"])
        detail = yantai_release.get_release(result["run_id"])
        snapshot = detail["manifest"].get("slot_snapshot") or {}
        self.assertEqual(snapshot["L1_optical_change"]["version"],
                         result["l1"]["version"],
                         "发布 manifest 必须包含 L1 快照以支持回滚")

        river_dir = self.tmp / "yantai_river" / "nrt_latest"
        self.assertTrue((river_dir / "manifest.json").is_file())
        river_manifest = json.loads((river_dir / "manifest.json").read_text(
            encoding="utf-8"))
        self.assertEqual(river_manifest["status"], "accepted")
        segment_ids = {item.get("segment_id")
                       for item in river_manifest.get("observations") or []}
        self.assertTrue({"jiehe", "wulonghe", "dagujiahe"} <= segment_ids,
                        f"河道 AOI 必须有观测记录，实际 {segment_ids}")
        self.assertFalse(
            any(item.get("status") == "delegated_river"
                for item in (detail["manifest"].get("analysis") or {}).get(
                    "diagnostics") or []),
            "河道 AOI 不得再停留在仅委托状态")

    # ------------------------------------------------------ A4 / A5
    def test_composite_scl_keeps_discrete_codes(self):
        h = w = 2
        scl = np.array([
            [[5.0, 5.0], [6.0, 8.0]],
            [[6.0, 8.0], [6.0, 6.0]],
        ], dtype="float32")
        bands = {
            key: np.full((2, h, w), value, "float32")
            for key, value in {"blue": 0.05, "green": 0.08, "red": 0.08,
                               "nir": 0.35, "swir16": 0.12,
                               "swir22": 0.10}.items()
        }
        bands["scl"] = scl
        # 陆地掩膜只保留 4/5/7（排除 6 水体）：只有 SCL 5 有效，
        # scene1 的 6/8 均无效 → 回退到 scene0 的 5，无有效值置 0。
        merged, _idx = yantai_nrt._composite_bands({"bands": bands})
        out = merged["scl"]
        self.assertTrue(np.issubdtype(out.dtype, np.integer),
                        f"SCL 必须是整数类别码，实际 {out.dtype}")
        self.assertFalse(np.any(out == 5.5), "离散分类码不得出现 5.5")
        self.assertEqual(out.tolist(), [[5, 5], [0, 0]],
                         "陆地口径：取最新有效景；无效像元回退到更早有效值")
        # 河道口径额外保留 SCL 6 水体，逐像元取最新有效景。
        river, _ridx = yantai_nrt._composite_bands({"bands": bands}, channel="river")
        self.assertEqual(river["scl"].tolist(), [[6, 5], [6, 6]],
                         "河道口径：水体 6 有效时应取最新景")

    def test_cdse_first_slot_gate_failure_deactivates_l1(self):
        feature = {
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [[
                [120.40, 37.30], [120.41, 37.30], [120.41, 37.31],
                [120.40, 37.31], [120.40, 37.30]]]},
            "properties": {"id": "T1", "channel": "land",
                           "area_m2_utm32651": 10000.0, "area_ha": 1.0},
        }
        event = {
            "id": "T1", "priority": "P3", "domain": "land",
            "observation_status": "valid",
            "activity_status": "变化线索（待核）",
            "compliance_status": "暂不评估（资料未取得）",
            "disposition_status": "待复核",
        }

        def fake_watch(days=None):
            return {"first_baseline": False, "trigger_scenes": [_scene(
                "S2A_20261201_A", "2026-12-01T10:00:00")],
                "checked_at": "2026-12-02T00:00:00Z", "source": "cdse",
                "source_degraded": False, "counts": {}, "errors": []}

        def fake_analyze(aoi, target_date, cfg):
            return [feature], [{"aoi": aoi.key, "status": "valid"}], [event], {
                "aoi": aoi.key, "target_date": target_date,
                "target_scene_ids": ["S2A_20261201_A"]}

        with mock.patch.object(yantai_watch, "check", side_effect=fake_watch), \
                mock.patch.object(yantai_nrt, "_analyze_aoi", side_effect=fake_analyze), \
                mock.patch.object(yantai_nrt, "_ensure_transport", return_value=None), \
                mock.patch.object(yantai_release, "publish",
                                  return_value={"ok": False,
                                                "gate": {"ok": False,
                                                         "errors": ["模拟门禁失败"]}}):
            result = yantai_nrt.run_cdse()
        self.assertFalse(result["ok"])
        self.assertIsNone(
            yantai_layers.active_entry("L1_optical_change"),
            "首次建槽发布失败后必须停用 L1")
        actions = [item.get("action") for item in
                   (yantai_layers.read_registry()["slots"]
                    .get("L1_optical_change") or {}).get("history") or []]
        self.assertIn("deactivate", actions)

    def test_gee_inbox_writes_slots_and_snapshot(self):
        with mock.patch.object(config, "DATA", self.tmp):
            inbox_root = self.tmp / "yantai_gee" / "inbox"
            inbox = inbox_root / "20261203"
            inbox.mkdir(parents=True)
            (inbox / "20261203_manifest_gee.geojson").write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [{"type": "Feature", "geometry": None,
                              "properties": {"data_date": "2026-12-03"}}],
            }), encoding="utf-8")
            (inbox / "candidates_land.geojson").write_text(
                '{"type":"FeatureCollection","features":[]}', encoding="utf-8")
            yantai_nrt.GEE_INBOX = inbox_root

            def fake_ingest(argv):
                run_id = argv[argv.index("--run-id") + 1]
                run_dir = self.tmp / "yantai_gee" / run_id
                run_dir.mkdir(parents=True, exist_ok=True)
                (run_dir / "manifest.json").write_text(
                    '{"as_of":"2026-12-03"}', encoding="utf-8")
                (run_dir / "candidates_land.geojson").write_text(
                    '{"type":"FeatureCollection","features":[]}', encoding="utf-8")
                (run_dir / "river_observations.json").write_text(
                    '{"segments":[]}', encoding="utf-8")
                return 0

            def fake_merge(argv):
                path = self.tmp / "yantai_evidence" / "events_multisource.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('{"display":[]}', encoding="utf-8")
                return 0

            from scripts import yantai_gee_ingest, yantai_merge_multisource

            with mock.patch.object(yantai_gee_ingest, "main_with_args",
                                   side_effect=fake_ingest), \
                    mock.patch.object(yantai_merge_multisource, "main_with_args",
                                      side_effect=fake_merge):
                result = yantai_nrt.run_gee()
            self.assertTrue(result["ok"], result)
            self.assertIn("L1_optical_change",
                          result["slot_ingest"]["changed"])
            active = yantai_layers.active_entry("L1_optical_change")
            self.assertIsNotNone(active, "GEE 定时入库必须写入 8 槽位库")
            manifest = yantai_release.get_release(
                result["run_id"])["manifest"]
            snapshot = manifest.get("slot_snapshot") or {}
            self.assertEqual(snapshot["L1_optical_change"]["version"],
                             active["active_version"])

    # ------------------------------------------------------ MOD-1
    def test_continuous_rank_separates_same_tier(self):
        def props(delta: float, area: float, z: float) -> dict:
            return {
                "id": f"T-{delta}", "observed_at": "2026-12-01",
                "delta_bsi": delta, "r_bsi": delta, "z_bsi": z,
                "area_ha": area, "area_m2_utm32651": area * 10000,
                "valid_frac": 0.92, "channel": "land",
                "layer": "mine_candidate",
            }

        strong = evidence.score_candidate(props(0.40, 5.0, 7.0),
                                          as_of="2026-12-01")
        weak = evidence.score_candidate(props(0.16, 0.6, 2.0),
                                        as_of="2026-12-01")
        cs, cw = strong["corroboration"], weak["corroboration"]
        self.assertEqual(cs["evidence_tier"], "C", cs)
        self.assertEqual(cw["evidence_tier"], "C", cw)
        self.assertEqual(cs["priority"], "P3")
        self.assertEqual(cw["priority"], "P3")
        self.assertGreater(cs["rank_score_continuous"] - cw["rank_score_continuous"],
                           25.0)
        self.assertAlmostEqual(cs["evidence_coverage"], cw["evidence_coverage"],
                               places=3)
        self.assertIn("仅光学", cs["coverage_label"])

    def test_track_prior_boosts_dual_track_within_five_points(self):
        base = {
            "id": "TRACK-1", "observed_at": "2026-12-01",
            "delta_bsi": 0.16, "r_bsi": 0.16, "z_bsi": 2.0,
            "area_ha": 0.6, "area_m2_utm32651": 6000,
            "valid_frac": 0.92, "channel": "land",
            "layer": "mine_candidate",
        }
        plain = evidence.score_candidate(dict(base), as_of="2026-12-01")
        boosted = evidence.score_candidate(
            {**base, "dual_track_hit": True, "in_remining_zone": True,
             "temporal_confirm": True}, as_of="2026-12-01")
        diff = (boosted["corroboration"]["rank_score_continuous"]
                - plain["corroboration"]["rank_score_continuous"])
        self.assertGreater(diff, 0.0)
        self.assertLessEqual(diff, 5.0)

    def test_gee_ingest_failure_rolls_back_dir(self):
        with mock.patch.object(config, "DATA", self.tmp):
            inbox_root = self.tmp / "yantai_gee" / "inbox"
            inbox = inbox_root / "20261203"
            inbox.mkdir(parents=True)
            (inbox / "20261203_land_raster_penglai.tif").write_bytes(b"fake")
            yantai_nrt.GEE_INBOX = inbox_root
            created = {}

            def fake_convert(argv):
                (inbox / "candidates_land_penglai.geojson").write_text(
                    '{"type":"FeatureCollection","features":[]}', encoding="utf-8")
                return 0

            def fake_ingest(argv):
                run_id = argv[argv.index("--run-id") + 1]
                directory = self.tmp / "yantai_gee" / run_id
                (directory).mkdir(parents=True)
                (directory / "manifest.json").write_text("{}", encoding="utf-8")
                created["dir"] = directory
                return 1

            from scripts import gee_land_raster_to_candidates, yantai_gee_ingest

            with mock.patch.object(gee_land_raster_to_candidates, "main",
                                   side_effect=fake_convert), \
                    mock.patch.object(yantai_gee_ingest, "main_with_args",
                                      side_effect=fake_ingest):
                result = yantai_nrt.run_gee()
            self.assertEqual(result["status"], "ingest_failed", result)
            self.assertFalse(created["dir"].exists(),
                             "失败时本次创建的平台运行目录必须回滚")

    # ------------------------------------------------------ MOD-3
    def test_mining_slope_prior_matches_hilly_belt(self):
        base = {"temperature": 15, "humidity": 50, "wind": 2,
                "precipitation": 0, "soil_moisture": 0.2, "elev_m": 300,
                "ndvi": 0.4, "dist_road_km": 1, "hist_count": 1,
                "rain_3d": 0, "rain_7d": 0}

        def score(slope, **extra):
            return scenario_mod._score("mining", {**base, "slope_deg": slope, **extra})

        hilly = score(20)
        flat = score(1)
        self.assertGreater(hilly["memberships"]["slope_band"],
                           flat["memberships"]["slope_band"],
                           "丘陵矿带适度坡度应高于平原")
        self.assertGreater(hilly["score"], flat["score"])
        floodplain = score(2, dist_river_km=0.5)
        self.assertIn("floodplain", floodplain["memberships"])
        self.assertGreater(floodplain["memberships"]["floodplain"], 0.7)

    def test_queue_sort_priority_then_continuous(self):
        events = [
            {"id": "a", "priority": "P3", "rank_score_continuous": 95.0},
            {"id": "b", "priority": "P1", "rank_score_continuous": 10.0},
            {"id": "c", "priority": "P2", "rank_score_continuous": 50.0},
            {"id": "d", "priority": "P3", "rank_score_continuous": 20.0},
        ]
        ordered = [item["id"] for item in
                   sorted(events, key=yantai_release._queue_sort_key)]
        self.assertEqual(ordered, ["b", "c", "a", "d"])


class CdseAssetFallbackTest(unittest.TestCase):
    def test_cdse_s3_scene_matches_public_cog_by_date_and_tile(self):
        cdse = {
            "id": "S2B_MSIL2A_20261203T024059_N0513_R089_T51STB_20261203T041147",
            "properties": {"datetime": "2026-12-03T02:40:59Z"},
            "assets": {"B02_10m": {"href": "s3://eodata/Sentinel-2/..."}},
        }
        public = {
            "id": "S2B_51STB_20261203_0_L2A",
            "properties": {"datetime": "2026-12-03T02:40:59Z",
                           "eo:cloud_cover": 3.0},
            "assets": {"blue": {"href": "https://sentinel-cogs.../B02.tif"}},
        }
        with mock.patch.object(yantai_nrt.fetch, "search_items",
                               return_value=[public]):
            items = yantai_nrt._prefer_public_assets(
                [cdse], [120.3, 37.2, 120.5, 37.4], "2026-12-03", "2026-12-03", 40)
        self.assertEqual(items[0]["assets"]["blue"]["href"],
                         "https://sentinel-cogs.../B02.tif")
        self.assertEqual(items[0]["properties"]["_pixel_source"], "earth-search")
        self.assertIn("B02_10m", items[0]["assets"])


class StackFallbackTest(unittest.TestCase):
    def test_multi_scene_read_falls_back_to_single(self):
        calls = []

        def fake_read(items, bbox, **kwargs):
            calls.append(len(items))
            if len(items) > 1:
                raise RuntimeError("one scene failed")
            return {"bands": {}, "shape": (1, 1), "crs": "EPSG:32651",
                    "transform": Affine(20, 0, 0, 0, -20, 0)}

        with mock.patch.object(yantai_nrt.fetch, "read_stack",
                               side_effect=fake_read):
            stack, pick = yantai_nrt._read_stack_resilient(
                [{"id": "a"}, {"id": "b"}], [120, 37, 121, 38],
                resolution=20, workers=2)
        self.assertEqual(calls, [2, 1])
        self.assertEqual([item["id"] for item in pick], ["a"])
        self.assertEqual(stack["shape"], (1, 1))


class L1ChannelCarryOverTest(unittest.TestCase):
    def test_land_only_batch_keeps_previous_river(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "L1_optical_change" / "v1"
            base.mkdir(parents=True)
            river = {"type": "FeatureCollection", "features": [{
                "type": "Feature", "properties": {"id": "R1", "area_m2": 400},
                "geometry": {"type": "Polygon", "coordinates": [[
                    [120.0, 37.0], [120.001, 37.0], [120.001, 37.001],
                    [120.0, 37.001], [120.0, 37.0]]]}}]}
            (base / "candidates_river.geojson").write_text(
                json.dumps(river), encoding="utf-8")
            land = Path(tmp) / "candidates_land.geojson"
            land.write_text('{"type":"FeatureCollection","features":[]}',
                            encoding="utf-8")
            old = yantai_layers.LAYER_BASE
            yantai_layers.LAYER_BASE = Path(tmp)
            try:
                files = yantai_layer_pipeline._carry_over_l1_channels(
                    {"candidates_land.geojson": land})
                self.assertIn("candidates_river.geojson", files)
                self.assertEqual(files["candidates_river.geojson"].parent.name,
                                 "v1")
            finally:
                yantai_layers.LAYER_BASE = old


class EnvLoaderTest(unittest.TestCase):
    def test_dotenv_loads_without_overriding_process_env(self):
        import os

        from dotenv_lite import load_dotenv

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text(
                'export FOO_TEST_A="hello"\nFOO_TEST_B=world # 行尾注释\n'
                'FOO_TEST_BLANK=\n# 注释\n',
                encoding="utf-8")
            for key in ("FOO_TEST_A", "FOO_TEST_B", "FOO_TEST_BLANK"):
                os.environ.pop(key, None)
            loaded = load_dotenv(path)
            self.assertEqual(os.environ["FOO_TEST_A"], "hello")
            self.assertEqual(os.environ["FOO_TEST_B"], "world")
            self.assertNotIn("FOO_TEST_BLANK", os.environ,
                             "空值必须视为未配置，不能覆盖代码默认值")
            self.assertEqual(loaded, {"FOO_TEST_A", "FOO_TEST_B"})
            os.environ["FOO_TEST_C"] = "keep"
            path.write_text("FOO_TEST_C=override\n", encoding="utf-8")
            load_dotenv(path)
            self.assertEqual(os.environ["FOO_TEST_C"], "keep",
                             "进程已注入的变量不得被 .env 覆盖")
            for key in ("FOO_TEST_A", "FOO_TEST_B", "FOO_TEST_C"):
                os.environ.pop(key, None)


if __name__ == "__main__":
    unittest.main()