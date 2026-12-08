"""L1–L8 槽位热替换、Pre-Gate、增量重算、差异对比与人工研判保护测试。

全部使用临时目录与合成数据，不访问 GEE/CDSE/gscloud。
"""
from __future__ import annotations

import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app import (case_store, db, main, warning_store, yantai_layer_pipeline,
                 yantai_layers, yantai_release, yantai_api)
from mining_watch import evidence, layer_features


def _square(lon: float, lat: float, d: float = 0.002) -> dict:
    return {"type": "Polygon", "coordinates": [[
        [lon - d, lat - d], [lon + d, lat - d],
        [lon + d, lat + d], [lon - d, lat + d], [lon - d, lat - d],
    ]]}


def _feature(event_id: str, lon: float = 120.20, lat: float = 37.20,
             **props) -> dict:
    base = {
        "id": event_id,
        "area_m2_utm32651": 40000.0,
        "area_ha": 4.0,
        "observed_at": "2026-10-01",
        "aoi": "zhaoyuan",
        "aoi_name": "招远金矿带",
        "delta_bsi": 0.18,
        "r_bsi": 0.16,
        "z_bsi": 3.8,
        "d_ndvi": -0.16,
        "BSI": 0.32,
        "iron_ratio": 1.25,
    }
    base.update(props)
    return {"type": "Feature", "geometry": _square(lon, lat), "properties": base}


def _write(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _wait_job(job_id: str, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        item = yantai_layer_pipeline.job(job_id)
        if item and item.get("status") != "running":
            return item
        time.sleep(0.1)
    raise AssertionError(f"任务超时：{job_id}")


class LayerRegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="yantai-layers-"))
        yantai_layers.LAYER_BASE = self.tmp / "layers"
        yantai_layers.REGISTRY_PATH = yantai_layers.LAYER_BASE / "registry.json"
        yantai_layers.RUNS_BASE = yantai_layers.LAYER_BASE / "runs"
        layer_features.LAYER_BASE = yantai_layers.LAYER_BASE
        layer_features.REGISTRY_PATH = yantai_layers.REGISTRY_PATH
        layer_features._CACHE.update({"key": None, "layers": {}})
        layer_features._JSON_CACHE.clear()
        layer_features._INDEX_CACHE.clear()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pre_gate_rejects_bad_inputs_and_keeps_old_version(self):
        good = self.tmp / "good.geojson"
        _write(good, {"type": "FeatureCollection", "features": [_feature("A")]})
        info = yantai_layers.write_version(
            "L1_optical_change", {"candidates_land.geojson": good},
            source="gee", data_date="2026-10-01")
        self.assertTrue(info["ok"])
        active_before = yantai_layers.read_registry()["slots"]["L1_optical_change"]["active_version"]

        # 1) NaN 面积
        bad = self.tmp / "nan.geojson"
        data = {"type": "FeatureCollection", "features": [_feature("B")]}
        text = json.dumps(data).replace("40000.0", "NaN")
        bad.write_text(text, encoding="utf-8")
        with self.assertRaises(yantai_layers.LayerError):
            yantai_layers.write_version(
                "L1_optical_change", {"candidates_land.geojson": bad},
                source="gee", data_date="2026-10-01")

        # 2) sltd 文件名
        sltd = self.tmp / "x.sltd.geo.tif"
        sltd.write_bytes(b"x")
        with self.assertRaises(yantai_layers.LayerError):
            yantai_layers.write_version(
                "L4_sar_insar", {"insar.sltd.geo.tif": sltd},
                source="cdse", data_date="2026-10-01")

        # 3) 缺数据日期
        with self.assertRaises(yantai_layers.LayerError):
            yantai_layers.write_version(
                "L1_optical_change", {"candidates_land.geojson": good},
                source="gee")

        # 旧版本不受影响
        self.assertEqual(
            yantai_layers.read_registry()["slots"]["L1_optical_change"]["active_version"],
            active_before)

    def test_insar_coherence_rule_and_highres_date(self):
        insar = self.tmp / "insar_f10.json"
        _write(insar, {"insar": {"orbit_direction": "ASCENDING", "relative_orbit": 89,
                                 "unit": "mm/yr"},
                       "items": {"A": {"event_id": "A", "coherence": 0.20,
                                       "vel_mm_yr": 30, "strength": 1.0}}})
        with self.assertRaises(yantai_layers.LayerError):
            yantai_layers.write_version(
                "L4_sar_insar", {"insar_f10.json": insar},
                source="cdse", data_date="2026-10-01")

        hr = self.tmp / "hr_factors.json"
        _write(hr, {"status": "reviewed", "items": {"A": {
            "sensor": "GF-1 PMS", "sensor_gsd_m": 2.0, "capture_date": "2026-09-01",
            "factors": [{"id": "F07", "strength": 0.67}]}}})
        with self.assertRaises(yantai_layers.LayerError):
            yantai_layers.write_version(
                "L7_highres_verify", {"hr_factors.json": hr},
                source="gscloud", data_date="2026-09-01")

        _write(hr, {"status": "reviewed", "items": {"A": {
            "sensor": "GF-2 PMS", "sensor_gsd_m": 0.8, "capture_date": "2026-09-01",
            "reviewer": "reviewer",
            "factors": [{"id": "F07", "strength": 0.67, "reviewer": "reviewer"}]}}})
        info = yantai_layers.write_version(
            "L7_highres_verify", {"hr_factors.json": hr},
            source="gscloud", data_date="2026-09-01")
        self.assertTrue(info["ok"])

    def test_insar_limitation_text_does_not_block_clean_l4(self):
        """manifest.limitations 里说明“拒绝 sltd”不应被当成 sltd 产物。"""
        insar = self.tmp / "insar_f10_ok.json"
        _write(insar, {
            "insar": {"orbit_direction": "ASCENDING", "relative_orbit": 89,
                      "reference_date": "2026-11-01", "unit": "mm"},
            "items": {"A": {"event_id": "A", "coherence": 0.65,
                            "vel_mm_yr": 2.1, "strength": 0.4}},
        })
        info = yantai_layers.write_version(
            "L4_sar_insar", {"insar_f10.json": insar},
            source="cdse", data_date="2026-11-01",
            manifest={
                "source": "cdse",
                "insar": {"orbit_direction": "ASCENDING", "relative_orbit": 89,
                          "reference_date": "2026-11-01", "unit": "mm"},
                "limitations": ["单轨 LOS；sltd 一律拒绝。"],
            })
        self.assertTrue(info["ok"])

    def test_activate_rollback_checksums(self):
        first = self.tmp / "one.geojson"
        _write(first, {"type": "FeatureCollection", "features": [_feature("A")]})
        v1 = yantai_layers.write_version(
            "L1_optical_change", {"candidates_land.geojson": first},
            source="gee", data_date="2026-10-01")["version"]
        second = self.tmp / "two.geojson"
        _write(second, {"type": "FeatureCollection", "features": [_feature("B")]})
        v2 = yantai_layers.write_version(
            "L1_optical_change", {"candidates_land.geojson": second},
            source="gee", data_date="2026-10-02")["version"]
        self.assertNotEqual(v1, v2)
        rolled = yantai_layers.activate("L1_optical_change", v1)
        self.assertTrue(rolled["ok"])
        self.assertEqual(
            yantai_layers.read_registry()["slots"]["L1_optical_change"]["active_version"], v1)
        target = yantai_layers.version_dir("L1_optical_change", v1)
        (target / "candidates_land.geojson").write_text("{}", encoding="utf-8")
        with self.assertRaises(yantai_layers.LayerError):
            yantai_layers.activate("L1_optical_change", v1)


class LayerPipelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="yantai-layer-pipe-"))
        cls.instance = cls.tmp / "instance"
        cls.instance.mkdir(parents=True, exist_ok=True)
        db.DB_PATH = cls.tmp / "police.db"
        case_store.INSTANCE = cls.instance
        case_store.EVIDENCE_DIR = cls.instance / "evidence"
        case_store.init_db()
        yantai_layers.LAYER_BASE = cls.tmp / "layers"
        yantai_layers.REGISTRY_PATH = yantai_layers.LAYER_BASE / "registry.json"
        yantai_layers.RUNS_BASE = yantai_layers.LAYER_BASE / "runs"
        layer_features.LAYER_BASE = yantai_layers.LAYER_BASE
        layer_features.REGISTRY_PATH = yantai_layers.REGISTRY_PATH
        yantai_release.RELEASE_BASE = cls.tmp / "releases"
        yantai_release.LATEST_PATH = yantai_release.RELEASE_BASE / "LATEST.json"
        yantai_release.AUDIT_PATH = cls.instance / "yantai_release_audit.jsonl"
        cls.client = TestClient(main.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        for path in (yantai_layers.LAYER_BASE, yantai_release.RELEASE_BASE):
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
        layer_features._CACHE.update({"key": None, "layers": {}})
        layer_features._JSON_CACHE.clear()
        layer_features._INDEX_CACHE.clear()
        yantai_layer_pipeline._JOBS.clear()
        yantai_layer_pipeline._ACTIVE = None

    def _seed_l1(self) -> dict:
        src = self.tmp / f"src-{time.time_ns()}"
        src.mkdir(parents=True)
        _write(src / "candidates_land.geojson", {
            "type": "FeatureCollection",
            "features": [
                _feature("GEE-L-00001", 120.20, 37.20, slope_deg=12.0,
                         ae_cosine_dist=0.31, hist_bare_years=3,
                         dvv_db=2.2),
                _feature("GEE-L-00002", 120.22, 37.22, slope_deg=2.0,
                         ae_cosine_dist=0.05),
            ],
        })
        _write(src / "river_observations.json", {"segments": [{
            "id": "jiehe", "name": "界河",
            "observations": [{"date": "2026-10-01", "valid_ratio": 0.9,
                              "status": "valid", "cloud_pct": 5}]}]})
        _write(src / "manifest_gee.geojson", {
            "type": "FeatureCollection",
            "features": [{"type": "Feature", "geometry": None,
                          "properties": {"data_date": "2026-10-01"}}]})
        return yantai_layers.write_version(
            "L1_optical_change", yantai_layers.collect_files(src),
            source="gee", data_date="2026-10-01")

    def _commit_l2(self, crops: float = 0.78) -> str:
        payload = self.tmp / f"dw-{time.time_ns()}.json"
        _write(payload, {"items": {
            "GEE-L-00002": {"dw_crops_p50": crops, "dw_crops_max": crops + 0.08},
            "GEE-L-00001": {"dw_crops_p50": 0.10, "dw_crops_max": 0.15},
        }})
        return yantai_layers.write_version(
            "L2_dynamic_lulc", {"dw_lulc_summary.json": payload},
            source="gee", data_date="2026-10-01")["version"]

    def test_hot_swap_l2_suppresses_farmland_and_preserves_review(self):
        self._seed_l1()
        first = yantai_layer_pipeline._reanalyze(
            ["L1_optical_change"], actor=None, trigger="test-initial", job_id="")
        self.assertTrue(first["release"]["ok"])
        first_run = first["run_id"]
        # 人工把农田候选判为“已排除”
        user = case_store.authenticate("reviewer", "Reviewer@12345")
        warning_store.sync_events(
            [event for event in yantai_release.get_release(first_run)["events"]["items"]
             if event["id"] == "GEE-L-00002"],
            run_id=first_run, product="yantai_nrt_release",
            model_version="yantai-nrt-v1", source_as_of="2026-10-01")
        warning_store.record_warning_review(user, "GEE-L-00002", "非采掘变化", "测试", "单测")

        self._commit_l2()
        second = yantai_layer_pipeline._reanalyze(
            ["L2_dynamic_lulc"], actor=None, trigger="test-l2", job_id="")
        self.assertTrue(second["release"]["ok"])
        diff = second["diff"]
        self.assertEqual(diff["prev_run_id"], first_run)
        self.assertEqual(diff["counts"]["events"], 2)
        self.assertGreaterEqual(diff["counts"]["priority_down"], 1)
        self.assertGreaterEqual(diff["counts"]["farmland_suppressed"], 1)
        stored = warning_store.get_warning_event("GEE-L-00002")
        self.assertEqual(stored["disposition_status"], "已排除")
        self.assertTrue((yantai_release.RELEASE_BASE / second["run_id"] /
                         "diff_vs_prev.json").is_file())
        event = next(e for e in yantai_release.get_release(second["run_id"])["events"]["items"]
                     if e["id"] == "GEE-L-00002")
        self.assertEqual(event["evidence_tier"], "D")
        self.assertEqual(event["priority"], "Q")
        self.assertTrue(event["corroboration"]["farmland_observation"])

        # 发布后再换一版 L2，然后回滚到第二版：LATEST 与槽位指针一起恢复
        snapshot = yantai_release.get_release(second["run_id"])["manifest"]["slot_snapshot"]
        self.assertIn("L2_dynamic_lulc", snapshot)
        self._commit_l2(crops=0.90)
        self.assertNotEqual(
            yantai_layers.read_registry()["slots"]["L2_dynamic_lulc"]["active_version"],
            snapshot["L2_dynamic_lulc"]["version"])
        yantai_release.rollback(second["run_id"], actor={"username": "admin"})
        self.assertEqual(
            yantai_layers.read_registry()["slots"]["L2_dynamic_lulc"]["active_version"],
            snapshot["L2_dynamic_lulc"]["version"])

    def test_api_layers_replace_preview_and_diff(self):
        self._seed_l1()
        admin = TestClient(main.app)
        login = admin.post("/api/auth/login",
                           json={"username": "admin", "password": "Admin@12345"})
        self.assertEqual(login.status_code, 200, login.text)
        listing = admin.get("/api/yantai/layers")
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(len(listing.json()["layers"]), 8)
        active = next(item for item in listing.json()["layers"]
                      if item["slot_id"] == "L1_optical_change")
        self.assertEqual(active["status"], "active")

        payload = json.dumps({"items": {"GEE-L-00002": {"dw_crops_p50": 0.78,
                                                       "dw_crops_max": 0.86}}}).encode()
        started = admin.post(
            "/api/yantai/layers/L2_dynamic_lulc/replace",
            files={"files": ("dw_lulc_summary.json", payload, "application/json")},
            data={"source": "upload", "data_date": "2026-10-01"},
        )
        self.assertEqual(started.status_code, 202, started.text)
        job = _wait_job(started.json()["job"]["job_id"])
        self.assertEqual(job["status"], "succeeded", job)
        run_id = job["result"]["run_id"]
        diff = admin.get(f"/api/yantai/releases/{run_id}/diff")
        self.assertEqual(diff.status_code, 200, diff.text)
        self.assertIn("counts", diff.json())
        preview = admin.get("/api/yantai/layers/L2_dynamic_lulc/preview")
        self.assertEqual(preview.status_code, 200, preview.text)
        features = preview.json()["features"]
        self.assertTrue(features)
        self.assertTrue(any(f["properties"].get("dw_crops_p50") is not None
                            for f in features))

    def test_derive_layer_payloads_from_gee_candidates(self):
        src = self.tmp / "derive.geojson"
        _write(src, {"type": "FeatureCollection", "features": [
            _feature("GEE-L-00001", dw_crops_p50=0.7, dw_crops_max=0.8,
                     dw_bare_p50=0.2, slope_deg=12.0, tpi=3.0,
                     ae_cosine_dist=0.22, dvv_db=2.0, hist_bare_years=4),
        ]})
        derived = yantai_layer_pipeline._derive_layer_payloads(
            {"candidates_land.geojson": src})
        self.assertEqual(set(derived), {"L2_dynamic_lulc", "L3_alphaearth_emb",
                                        "L4_sar_insar", "L5_terrain_dem",
                                        "L6_history_night"})
        self.assertEqual(derived["L2_dynamic_lulc"]["payload"]["items"]
                         ["GEE-L-00001"]["dw_crops_p50"], 0.7)
        self.assertEqual(derived["L5_terrain_dem"]["payload"]["items"]
                         ["GEE-L-00001"]["slope_deg"], 12.0)

    def test_evidence_dynamic_farmland_and_hillslope(self):
        farmland = evidence.score_candidate({
            "layer": "mine_candidate", "area_ha": 3.0, "delta_bsi": 0.2,
            "dw_crops_p50": 0.75, "dw_crops_max": 0.85,
            "slope_deg": 2.0, "ae_cosine_dist": 0.05,
        }, as_of="2026-10-01")
        self.assertTrue(farmland["corroboration"]["farmland_observation"])
        self.assertEqual(farmland["corroboration"]["priority"], "Q")

        hillslope = evidence.score_candidate({
            "layer": "mine_candidate", "area_ha": 3.0, "delta_bsi": 0.2,
            "dw_crops_p50": 0.60, "dw_crops_max": 0.70,
            "slope_deg": 12.0, "ae_cosine_dist": 0.30,
        }, as_of="2026-10-01")
        self.assertFalse(hillslope["corroboration"]["farmland_observation"])
        n02_notes = [n["note"] for n in hillslope["corroboration"]["vetoes"]
                     if n["id"] == "N02"]
        self.assertEqual(n02_notes, [])

    def test_clamp_past_date_blocks_future_window_end(self):
        from datetime import date, timedelta
        from app import yantai_layer_pipeline as lp

        today = date.today().isoformat()
        future = (date.today() + timedelta(days=30)).isoformat()
        past = "2025-11-15"
        self.assertEqual(lp._clamp_past_date(future), today)
        self.assertEqual(lp._clamp_past_date(future, fallback=past), past)
        self.assertEqual(lp._clamp_past_date(past), past)
        self.assertIsNone(lp._clamp_past_date("bad-date"))
        feats = [
            {"properties": {"observed_at": past}},
            {"properties": {"observed_at": future}},
        ]
        self.assertEqual(lp._max_observed(feats), today)


if __name__ == "__main__":
    unittest.main()