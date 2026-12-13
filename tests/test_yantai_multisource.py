"""三平台多源接入的离线验收测试。

不访问 GEE/CDSE/gscloud；用本地合成契约样例验证：
- 反射率口径（PB>=04.00 减 1000）；
- GEE 导入的几何/面积/河道观测矩阵；
- CDSE InSAR 的 mm/相干性/sltd 拒绝；
- 高分因子按 sensor_gsd_m 解封；
- 多源融合、warning_store 入库与人工研判保护；
- API observations/coverage/events run 过滤与切片路径白名单。
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from fastapi.testclient import TestClient

from app import case_store, db, main, warning_store, yantai_api, yantai_layers
from mining_watch import evidence, fetch, layer_features, multisource
from scripts import yantai_cdse_insar_ingest as insar
from scripts import yantai_gee_ingest as gee_ingest
from scripts import yantai_gscloud_ingest as gscloud
from scripts import yantai_merge_multisource as merge

ROOT = Path(__file__).resolve().parents[1]


def _write_geojson(path: Path, features: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "FeatureCollection", "features": features},
                               ensure_ascii=False), encoding="utf-8")


def _feature(geometry: dict, **props) -> dict:
    return {"type": "Feature", "geometry": geometry, "properties": props}


def _square(lon: float, lat: float, d: float = 0.002) -> dict:
    return {"type": "Polygon", "coordinates": [[
        [lon - d, lat - d], [lon + d, lat - d], [lon + d, lat + d],
        [lon - d, lat + d], [lon - d, lat - d],
    ]]}


def _manifest(run_id: str, platform: str, **extra) -> dict:
    data = {
        "run_id": run_id,
        "platform": platform,
        "status": "accepted",
        "as_of": "2026-12-01",
        "crs": {"display": "EPSG:4326", "analysis": "EPSG:32651"},
        "scale_offset": {"note": "test"},
        "limitations": ["测试数据，不作为监测结论。"],
    }
    data.update(extra)
    return data


class MultisourceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="yantai-multisource-"))
        cls.instance = cls.tmp / "instance"
        cls.instance.mkdir(parents=True, exist_ok=True)
        db.DB_PATH = cls.tmp / "police.db"
        case_store.INSTANCE = cls.instance
        case_store.EVIDENCE_DIR = cls.instance / "evidence"
        case_store.init_db()

        cls.gee_base = cls.tmp / "yantai_gee"
        cls.cdse_base = cls.tmp / "yantai_cdse"
        cls.gscloud_base = cls.tmp / "yantai_gscloud"
        cls.samples_dir = cls.tmp / "yantai_samples"
        cls.evidence_dir = cls.tmp / "yantai_evidence"
        cls.multi_base = cls.tmp / "yantai_multisource"
        cls.src = cls.tmp / "gee_src"
        cls.src.mkdir(parents=True, exist_ok=True)

        cls._old = {
            "gee": yantai_api.GEE_DIR, "cdse": yantai_api.CDSE_DIR,
            "gscloud": yantai_api.GSCLOUD_DIR, "multi": yantai_api.MULTISOURCE_DIR,
        }
        yantai_api.GEE_DIR = cls.gee_base
        yantai_api.CDSE_DIR = cls.cdse_base
        yantai_api.GSCLOUD_DIR = cls.gscloud_base
        yantai_api.MULTISOURCE_DIR = cls.multi_base

        cls._old_merge = (merge.GEE_BASE, merge.CDSE_BASE, merge.GSCLOUD_BASE,
                          merge.EVIDENCE_DIR, merge.MULTI_BASE)
        merge.GEE_BASE = cls.gee_base
        merge.CDSE_BASE = cls.cdse_base
        merge.GSCLOUD_BASE = cls.gscloud_base
        merge.EVIDENCE_DIR = cls.evidence_dir
        merge.MULTI_BASE = cls.multi_base
        # 隔离真实槽位：否则 merge 会读取 data/yantai_layers 的线上版本，
        # 用真实 L6 空 VIIRS 覆盖样例，导致 F09 丢失。
        cls._old_layers = (yantai_layers.LAYER_BASE, yantai_layers.REGISTRY_PATH,
                           yantai_layers.RUNS_BASE)
        yantai_layers.LAYER_BASE = cls.tmp / "yantai_layers"
        yantai_layers.REGISTRY_PATH = yantai_layers.LAYER_BASE / "registry.json"
        yantai_layers.RUNS_BASE = yantai_layers.LAYER_BASE / "runs"
        cls._old_layer_features = (layer_features.LAYER_BASE,
                                   layer_features.REGISTRY_PATH)
        layer_features.LAYER_BASE = yantai_layers.LAYER_BASE
        layer_features.REGISTRY_PATH = yantai_layers.REGISTRY_PATH
        layer_features._CACHE.update({"key": None, "layers": {}})
        layer_features._JSON_CACHE.clear()
        layer_features._INDEX_CACHE.clear()
        cls._old_gee = gee_ingest.GEE_BASE
        gee_ingest.GEE_BASE = cls.gee_base
        cls._old_insar = insar.CDSE_BASE
        insar.CDSE_BASE = cls.cdse_base
        cls._old_gscloud = (gscloud.GSCLOUD_BASE, gscloud.SAMPLES_DIR)
        gscloud.GSCLOUD_BASE = cls.gscloud_base
        gscloud.SAMPLES_DIR = cls.samples_dir

        # 1) GEE 本地导出样例
        _write_geojson(cls.src / "candidates_land-00000.geojson", [
            _feature(_square(120.20, 37.20), layer="mine_candidate",
                     delta_bsi=0.18, BSI=0.31, d_ndvi=-0.15,
                     valid_dates_count=4, observed_at="2026-10-01"),
        ])
        _write_geojson(cls.src / "candidates_river-00000.geojson", [
            _feature(_square(121.15, 37.12), layer="river_candidate",
                     channel="river", delta_ndti=0.12,
                     valid_dates_count=3, observed_at="2026-10-01"),
        ])
        _write_geojson(cls.src / "river_observations_rows-00000.geojson", [
            _feature(None, segment_id="R-大沽夹河", segment_name="大沽夹河",
                     date="2026-06-01", valid_ratio=0.85, status="valid",
                     cloud_pct=12, scene_id="S2A_TEST_0601"),
            _feature(None, segment_id="R-大沽夹河", segment_name="大沽夹河",
                     date="2026-06-11", valid_ratio=0.52, status="degraded",
                     cloud_pct=24, scene_id="S2A_TEST_0611"),
            _feature(None, segment_id="R-大沽夹河", segment_name="大沽夹河",
                     date="2026-06-21", valid_ratio=0.20, status="gap",
                     cloud_pct=41, scene_id="S2A_TEST_0621"),
        ])
        _write_geojson(cls.src / "viirs_f09_rows-00000.geojson", [
            _feature(None, event_id="GEE-L-00001", month="2026-09",
                     cf_cvg=5, avg_rad=0.8, prev_avg_rad=0.3,
                     yoy_delta=0.5, yoy_ratio=2.67),
        ])
        with mock.patch.object(sys, "argv", [
            "yantai_gee_ingest", "--src", str(cls.src),
            "--run-id", "gee-test", "--as-of", "2026-12-01",
        ]):
            code = gee_ingest.main()
        assert code == 0, "GEE 样例导入应成功"
        cls.gee_run = cls.gee_base / "gee-test"
        land = multisource.read_json(cls.gee_run / "candidates_land.geojson", {})
        cls.event_id = land["features"][0]["properties"]["id"]

        # 2) CDSE 合成 InSAR 速率/相干性栅格
        from rasterio.transform import from_origin
        from shapely.geometry import shape

        utm = shape(multisource.transform_geometry(_square(120.20, 37.20),
                                                   "EPSG:4326", "EPSG:32651"))
        minx, miny, maxx, maxy = utm.bounds
        x, y = (minx + maxx) / 2.0, (miny + maxy) / 2.0
        transform = from_origin(x - 1000, y + 1000, 10, 10)
        import rasterio

        cls.vel = cls.tmp / "vel_mm_yr.tif"
        cls.coh = cls.tmp / "coherence.tif"
        profile = {
            "driver": "GTiff", "height": 200, "width": 200, "count": 1,
            "dtype": "float32", "crs": "EPSG:32651", "transform": transform,
            "nodata": np.nan,
        }
        with rasterio.open(cls.vel, "w", **profile) as ds:
            ds.write(np.full((200, 200), 25.0, dtype="float32"), 1)
        with rasterio.open(cls.coh, "w", **profile) as ds:
            ds.write(np.full((200, 200), 0.55, dtype="float32"), 1)
        with mock.patch.object(sys, "argv", [
            "insar_ingest", "--run-id", "cdse-test", "--as-of", "2026-12-01",
            "--los-vel-mm-yr", str(cls.vel), "--coherence", str(cls.coh),
            "--candidates", str(cls.gee_run / "candidates_land.geojson"),
            "--orbit-direction", "DESCENDING", "--relative-orbit", "32",
            "--reference-date", "2025-01-01", "--reference-lonlat", "120.20", "37.20",
        ]):
            code = insar.main()
        assert code == 0, "InSAR 样例摄取应成功"
        cls.cdse_run = cls.cdse_base / "cdse-test"

        # 3) 地理空间数据云高分复核（合成因子 + 1×1 切片）
        from PIL import Image

        cls.gs_run = cls.gscloud_base / "gscloud-test"
        patch_dir = cls.gs_run / "patches" / cls.event_id
        patch_dir.mkdir(parents=True, exist_ok=True)
        for name in ("before_hr.png", "after_hr.png", "side_by_side.png"):
            Image.new("RGB", (4, 4), (40, 120, 80)).save(patch_dir / name)
        multisource.write_json(patch_dir / "meta.json", {
            "event_id": cls.event_id,
            "patches": {
                "before_hr.png": {"registration_error_px": 0.3},
                "after_hr.png": {"registration_error_px": 0.3},
            },
        })
        multisource.write_json(cls.gs_run / "hr_factors.json", {
            "status": "reviewed",
            "items": {
                cls.event_id: {
                    "sensor": "GF-2 PMS",
                    "sensor_gsd_m": 0.8,
                    "capture_date": "2026-10-18",
                    "reviewer": "reviewer",
                    "factors": [
                        {"id": "F04", "strength": 1.0, "observed_at": "2026-10-18",
                         "source": "GF-2 PMS（0.8 m）", "sensor_gsd_m": 0.8,
                         "note": "新增工棚"},
                        {"id": "F07", "strength": 1.0, "observed_at": "2026-10-18",
                         "source": "GF-2 PMS（0.8 m）", "sensor_gsd_m": 0.8,
                         "note": "挖掘机 1 台"},
                    ],
                    "quality": [],
                },
            },
        })
        multisource.write_json(cls.gs_run / "manifest.json", _manifest(
            "gscloud-test", "gscloud",
            counts={"patches": 1}, review_counts={"items": 1, "labels": 1},
        ))
        multisource.register_run(cls.gscloud_base, {
            "run_id": "gscloud-test", "platform": "gscloud", "status": "accepted",
            "as_of": "2026-12-01", "directory": str(cls.gs_run),
        })

        # 4) 多源融合 + 入库
        with mock.patch.object(sys, "argv", [
            "merge", "--run-id", "multisource-test", "--as-of", "2026-12-01",
            "--gee-run", "gee-test", "--cdse-run", "cdse-test",
            "--gscloud-run", "gscloud-test", "--sync-db",
        ]):
            code = merge.main()
        assert code == 0, "多源融合应成功"
        cls.client = TestClient(main.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        yantai_api.GEE_DIR = cls._old["gee"]
        yantai_api.CDSE_DIR = cls._old["cdse"]
        yantai_api.GSCLOUD_DIR = cls._old["gscloud"]
        yantai_api.MULTISOURCE_DIR = cls._old["multi"]
        (merge.GEE_BASE, merge.CDSE_BASE, merge.GSCLOUD_BASE,
         merge.EVIDENCE_DIR, merge.MULTI_BASE) = cls._old_merge
        gee_ingest.GEE_BASE = cls._old_gee
        insar.CDSE_BASE = cls._old_insar
        gscloud.GSCLOUD_BASE, gscloud.SAMPLES_DIR = cls._old_gscloud
        (yantai_layers.LAYER_BASE, yantai_layers.REGISTRY_PATH,
         yantai_layers.RUNS_BASE) = cls._old_layers
        (layer_features.LAYER_BASE,
         layer_features.REGISTRY_PATH) = cls._old_layer_features
        layer_features._CACHE.update({"key": None, "layers": {}})
        layer_features._JSON_CACHE.clear()
        layer_features._INDEX_CACHE.clear()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # ---------------------------------------------------------------- 口径
    def test_boa_add_offset(self):
        scale = multisource.boa_add_offset("05.00")
        self.assertEqual(scale["offset"], -1000.0)
        self.assertIn("- 1000", scale["formula"])
        old = multisource.boa_add_offset("03.01")
        self.assertEqual(old["offset"], 0.0)
        self.assertEqual(old["formula"], "DN * 0.0001")
        unknown = multisource.boa_add_offset(None)
        self.assertFalse(unknown["verified"])

        arr = np.array([[0, 500, 2000, 4000]], dtype="float32")
        item = {"properties": {}}
        fetch.attach_scale_metadata(item)
        item["properties"].update({"s2:processing_baseline": "05.00",
                                   "s2:boa_add_offset": -1000})
        fetch.attach_scale_metadata(item)
        out = fetch._apply_reflectance_scale(arr, item)
        # DN=0 是填充值、DN=500 换算后 -0.05 属口径异常：均记 NaN，不参与指数计算。
        self.assertTrue(np.isnan(float(out[0, 0])))
        self.assertTrue(np.isnan(float(out[0, 1])))
        self.assertAlmostEqual(float(out[0, 2]), 0.1, places=5)

    # ------------------------------------------------------------- 高分解封
    def test_evidence_high_resolution_unseal(self):
        cfg = evidence.load_config()
        result = evidence.evaluate("S1", [
            {"id": "F04", "strength": 1.0, "source": "GF-2 PMS",
             "sensor_gsd_m": 0.8, "observed_at": "2026-10-18"},
            {"id": "F07", "strength": 1.0, "source": "GF-2 PMS",
             "sensor_gsd_m": 0.8, "observed_at": "2026-10-18"},
        ], as_of="2026-12-01", config=cfg)
        by_id = {f["id"]: f for f in result["evidence_factors"]}
        self.assertEqual(by_id["F04"]["strength"], 1.0)
        self.assertEqual(by_id["F04"]["reliability"], 0.7)
        self.assertEqual(by_id["F07"]["strength"], 1.0)

        capped = evidence.evaluate("S1", [
            {"id": "F02", "strength": 1.0, "source": "Sentinel-2 L2A",
             "observed_at": "2026-10-18"},
        ], as_of="2026-12-01", config=cfg)
        self.assertEqual(capped["evidence_factors"][0]["strength"], 0.67)

        two_m = evidence.evaluate("S1", [
            {"id": "F07", "strength": 1.0, "source": "GF-1 PMS",
             "sensor_gsd_m": 2.0, "observed_at": "2026-10-18"},
        ], as_of="2026-12-01", config=cfg)
        self.assertEqual(two_m["evidence_factors"], [])
        self.assertTrue(two_m["corroboration"]["skipped_factors"])

    # ------------------------------------------------------------- InSAR 契约
    def test_insar_contract(self):
        good = _manifest("cdse-x", "cdse", insar={
            "orbit_direction": "DESCENDING", "relative_orbit": 32,
            "reference_date": "2025-01-01", "unit": "mm/yr",
        })
        self.assertEqual(multisource.validate_insar_manifest(good), [])
        bad_unit = _manifest("cdse-y", "cdse", insar={
            "orbit_direction": "DESCENDING", "relative_orbit": 32,
            "reference_date": "2025-01-01", "unit": "rad",
        })
        self.assertTrue(multisource.validate_insar_manifest(bad_unit))
        sltd = _manifest("cdse-z", "cdse", insar={
            "orbit_direction": "sltd", "relative_orbit": 32,
            "reference_date": "2025-01-01", "unit": "mm",
        })
        self.assertTrue(multisource.validate_insar_manifest(sltd))
        with self.assertRaises(ValueError):
            multisource.reject_sltd("x.sltd.geo.tif")
        self.assertIsNone(multisource.strength_from_velocity(20.0, 0.2)[0])
        self.assertEqual(multisource.strength_from_velocity(20.0, 0.5)[0], 0.67)

        with mock.patch.object(sys, "argv", [
            "insar_ingest", "--run-id", "cdse-sltd", "--no-product",
            "--los-vel-mm-yr", str(self.tmp / "bad.sltd.geo.tif"),
        ]):
            self.assertEqual(insar.main(), 2)

    # -------------------------------------------------------------- 导入与融合
    def test_gee_ingest_contract(self):
        manifest = multisource.read_json(self.gee_run / "manifest.json", {})
        self.assertEqual(multisource.validate_manifest(manifest, "gee"), [])
        land = multisource.read_json(self.gee_run / "candidates_land.geojson", {})
        props = land["features"][0]["properties"]
        self.assertGreater(props["area_m2_utm32651"], 0)
        self.assertTrue(-180 <= props["center_lonlat"][0] <= 180)
        river = multisource.read_json(self.gee_run / "river_observations.json", {})
        seg = river["segments"][0]
        self.assertEqual([o["status"] for o in seg["observations"]],
                         ["valid", "degraded", "gap"])
        self.assertEqual(seg["valid_days"], 1)
        self.assertEqual(seg["degraded_days"], 1)
        self.assertEqual(seg["gap_days"], 1)

    def test_merge_output(self):
        payload = multisource.read_json(self.evidence_dir / "events_multisource.json", {})
        self.assertIn(self.event_id, payload["events"])
        event = next(e for e in payload["display"] if e["id"] == self.event_id)
        ids = {f["id"] for f in event["evidence_factors"]}
        self.assertTrue({"F01", "F04", "F07", "F09", "F10", "F12"} <= ids, ids)
        self.assertIn("CDSE", event["data_platforms"])
        self.assertIn("gscloud", event["data_platforms"])
        self.assertEqual(event["hr_review"]["sensor_gsd_m"], 0.8)
        self.assertEqual(event["insar"]["unit"], "mm/yr")
        self.assertFalse(event["compliance_status"].startswith("违法"))
        self.assertNotIn("违法概率", event["score_label"])

    def test_warning_store_preserves_manual_review(self):
        stored = warning_store.get_warning_event(self.event_id)
        self.assertEqual(stored["run_id"], "multisource-test")
        user = case_store.authenticate("reviewer", "Reviewer@12345")
        warning_store.record_warning_review(user, self.event_id, "非采掘变化", "测试排除", "单测")
        with mock.patch.object(sys, "argv", [
            "merge", "--run-id", "multisource-test", "--as-of", "2026-12-01",
            "--gee-run", "gee-test", "--cdse-run", "cdse-test",
            "--gscloud-run", "gscloud-test", "--sync-db",
        ]):
            self.assertEqual(merge.main(), 0)
        again = warning_store.get_warning_event(self.event_id)
        self.assertEqual(again["disposition_status"], "已排除")
        self.assertTrue(again["review_history"])

    # ---------------------------------------------------------------- API
    def test_observations_api(self):
        resp = self.client.get("/api/yantai/observations")
        self.assertEqual(resp.status_code, 200, resp.text)
        payload = resp.json()
        self.assertEqual(payload["data_contract"]["run_id"], "gee-test")
        segments = payload["river_observations"]
        self.assertEqual(len(segments), 1)
        obs = segments[0]["observations"]
        self.assertEqual([o["status"] for o in obs], ["valid", "degraded", "gap"])

    def test_coverage_api(self):
        resp = self.client.get("/api/yantai/coverage")
        self.assertEqual(resp.status_code, 200, resp.text)
        ms = resp.json()["multisource"]
        self.assertIsNotNone(ms["wide_10m"])
        self.assertIsNotNone(ms["insar_coherent"])
        self.assertIsNotNone(ms["hr_review"])
        self.assertIn("禁止相加", ms["note"])

    def test_events_run_filter(self):
        resp = self.client.get("/api/yantai/events", params={"run": "multisource-test"})
        self.assertEqual(resp.status_code, 200, resp.text)
        items = resp.json()["items"]
        self.assertTrue(items)
        self.assertTrue(all(item.get("run_id") == "multisource-test" for item in items))
        resp2 = self.client.get("/api/yantai/events", params={"run": "base"})
        self.assertEqual(resp2.status_code, 200)
        self.assertTrue(all(item.get("run_id", "").startswith(("yt-", "hz-"))
                            for item in resp2.json()["items"]))

    def test_gscloud_asset_whitelist(self):
        ok = self.client.get(f"/api/yantai/asset/gscloud/{self.event_id}/before_hr.png")
        self.assertEqual(ok.status_code, 200, ok.text)
        bad_kind = self.client.get(f"/api/yantai/asset/gscloud/{self.event_id}/../meta.json")
        self.assertEqual(bad_kind.status_code, 404)
        traversal = self.client.get("/api/yantai/asset/gscloud/../before_hr.png")
        self.assertEqual(traversal.status_code, 404)

    def test_agent_tools_read_only_unchanged(self):
        from app import agent_tools

        self.assertGreaterEqual(len(agent_tools.TOOL_SPECS), 28)
        self.assertTrue(all("write" not in name and "create" not in name
                            for name in agent_tools.TOOL_SPECS))
        user = case_store.authenticate("reviewer", "Reviewer@12345")
        result = agent_tools.call_tool("score_evidence_sufficiency",
                                       {"event_id": self.event_id}, user)
        self.assertTrue(result["ok"], result)
        self.assertIn("multisource", result["data"])

    # ----------------------------------------------------------- gscloud 复核
    def test_gscloud_review_f07_gate(self):
        csv_path = self.tmp / "hr_review.csv"
        header = ",".join(gscloud.REVIEW_COLUMNS)
        rows = [
            f"E-OK,GF-2 PMS,0.8,2025-06-01,2026-10-18,1.0,,,0.67,1.0,,confirmed,新增坑口,reviewer,test",
            f"E-2M,GF-1 PMS,2.0,2025-06-01,2026-10-18,0.67,,,,1.0,,excluded,农田,reviewer,test",
        ]
        csv_path.write_text("\n".join([header] + rows) + "\n", encoding="utf-8")
        out = self.tmp / "gs_review"
        out.mkdir(exist_ok=True)
        result = gscloud.apply_review(csv_path, out)
        self.assertEqual(result["items"], 2)
        payload = multisource.read_json(out / "hr_factors.json", {})
        ok_ids = {f["id"] for f in payload["items"]["E-OK"]["factors"]}
        two_m_ids = {f["id"] for f in payload["items"]["E-2M"]["factors"]}
        self.assertIn("F07", ok_ids)
        self.assertNotIn("F07", two_m_ids)
        self.assertTrue(any("F07" in w for w in result["warnings"]))
        labels = (self.samples_dir / "verified_labels.csv").read_text(encoding="utf-8-sig")
        self.assertIn("E-OK", labels)
        self.assertIn("E-2M", labels)


if __name__ == "__main__":
    unittest.main()