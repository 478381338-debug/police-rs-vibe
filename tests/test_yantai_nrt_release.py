"""烟台准实时监听、版本发布、回滚与人工结论保护测试。

全部使用本地假源/临时目录，不访问 CDSE/Earth Search/MPC。
"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app import (case_store, config, db, main, warning_store, yantai_nrt,
                 yantai_release, yantai_watch)


def _candidate(event_id: str = "NRT-1", area_m2: float = 5000.0) -> dict:
    return {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [[
            [120.20, 37.20], [120.21, 37.20], [120.21, 37.21],
            [120.20, 37.21], [120.20, 37.20],
        ]]},
        "properties": {
            "id": event_id,
            "area_m2_utm32651": area_m2,
            "area_ha": round(area_m2 / 10000, 4),
            "observed_at": "2026-12-01",
            "delta_bsi": 0.2,
        },
    }


def _event(event_id: str = "NRT-1", area_ha: float = 0.5,
           priority: str = "P3", farmland: bool = False) -> dict:
    return {
        "id": event_id,
        "domain": "mining",
        "observation_status": "valid",
        "activity_status": "变化线索（待核）",
        "compliance_status": "暂不评估（资料未取得）",
        "disposition_status": "待复核",
        "priority": priority,
        "area_ha": area_ha,
        "center_lonlat": [120.205, 37.205],
        "geometry": _candidate(event_id)["geometry"],
        "observed_at": "2026-12-01",
        "quality": {"valid_ratio": 0.9},
        "score_label": "多源证据排序分（未校准）",
        "corroboration": {"quality_gate": None, "farmland_observation": farmland},
    }


def _observation(aoi: str = "p07", status: str = "valid") -> dict:
    return {"aoi": aoi, "target_date": "2026-12-01", "status": status,
            "valid_ratio": 0.9, "cloud_cover": 5.0}


def _scene(scene_id: str, dt: str, cloud: float = 5.0) -> dict:
    return {"id": scene_id, "datetime": dt, "cloud_cover": cloud,
            "tile": "T51STB", "source": "fake"}


class NrtReleaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app import yantai_layers

        cls.tmp = Path(tempfile.mkdtemp(prefix="yantai-nrt-"))
        cls.instance = cls.tmp / "instance"
        cls.instance.mkdir(parents=True, exist_ok=True)
        db.DB_PATH = cls.tmp / "police.db"
        case_store.INSTANCE = cls.instance
        case_store.EVIDENCE_DIR = cls.instance / "evidence"
        case_store.init_db()
        yantai_release.RELEASE_BASE = cls.tmp / "yantai_releases"
        yantai_release.LATEST_PATH = yantai_release.RELEASE_BASE / "LATEST.json"
        yantai_release.PRUNE_AUDIT_PATH = cls.tmp / "yantai_releases" / "prune_audit.jsonl"
        yantai_release.AUDIT_PATH = cls.instance / "yantai_release_audit.jsonl"
        # L1 槽位也必须隔离，否则 NRT 镜像会写真实 data/yantai_layers，
        # 触发保留策略删除真实版本。
        cls._old_layers = (yantai_layers.LAYER_BASE, yantai_layers.REGISTRY_PATH,
                           yantai_layers.RUNS_BASE, yantai_layers.PRUNE_AUDIT_PATH)
        yantai_layers.LAYER_BASE = cls.tmp / "yantai_layers"
        yantai_layers.REGISTRY_PATH = yantai_layers.LAYER_BASE / "registry.json"
        yantai_layers.RUNS_BASE = yantai_layers.LAYER_BASE / "runs"
        yantai_layers.PRUNE_AUDIT_PATH = yantai_layers.LAYER_BASE / "prune_audit.jsonl"
        yantai_watch.STATE_PATH = cls.instance / "yantai_watch_state.json"
        cls.client = TestClient(main.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        from app import yantai_layers

        cls.client.__exit__(None, None, None)
        (yantai_layers.LAYER_BASE, yantai_layers.REGISTRY_PATH,
         yantai_layers.RUNS_BASE, yantai_layers.PRUNE_AUDIT_PATH) = cls._old_layers
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        for path in (yantai_release.RELEASE_BASE,):
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
        if yantai_watch.STATE_PATH.exists():
            yantai_watch.STATE_PATH.unlink()
        if yantai_release.AUDIT_PATH.exists():
            yantai_release.AUDIT_PATH.unlink()

    # ------------------------------------------------------------ 新景去重
    def test_watch_dedup_and_first_baseline(self):
        calls = {"n": 0}

        def fetcher(start, end):
            calls["n"] += 1
            now = datetime.now(timezone.utc).isoformat()
            items = [_scene("S2A_A", now)]
            if calls["n"] >= 2:
                items.append(_scene("S2A_B", now))
            return items, {"source": "fake", "source_degraded": False, "errors": []}

        first = yantai_watch.check(fetcher=fetcher, days=3)
        self.assertTrue(first["first_baseline"])
        self.assertEqual(first["counts"]["new"], 0)
        second = yantai_watch.check(fetcher=fetcher, days=3)
        self.assertEqual([s["id"] for s in second["new_scenes"]], ["S2A_B"])
        self.assertEqual(second["counts"]["trigger"], 1)
        third = yantai_watch.check(fetcher=fetcher, days=3)
        self.assertEqual(third["counts"]["new"], 0)

    def test_watch_high_cloud_degraded_not_trigger(self):
        def fetcher(start, end):
            now = datetime.now(timezone.utc).isoformat()
            return [_scene("S2A_CLOUD", now, cloud=80.0)], {
                "source": "fake", "source_degraded": False, "errors": []}

        yantai_watch.check(fetcher=lambda s, e: (
            [_scene("S2A_SEED", datetime.now(timezone.utc).isoformat(), 10.0)],
            {"source": "fake", "source_degraded": False, "errors": []},
        ))  # seed
        result = yantai_watch.check(fetcher=lambda s, e: (
            [_scene("S2A_CLOUD", datetime.now(timezone.utc).isoformat(), 80.0)],
            {"source": "fake", "source_degraded": False, "errors": []},
        ))
        self.assertEqual(result["counts"]["trigger"], 0)
        self.assertEqual(result["degraded_scenes"][0]["observation_status"], "degraded")

    def test_watch_fallback_marks_degraded(self):
        session = mock.Mock()
        with mock.patch.object(yantai_watch, "_cdse_odata", side_effect=RuntimeError("ssl")):
            with mock.patch.object(yantai_watch, "_stac_search", return_value=[
                _scene("S2A_ES", "2026-12-01T10:00:00", 10.0)
            ]) as stac:
                items, meta = yantai_watch._fetch_all(
                    session, datetime.now(timezone.utc) - timedelta(days=3),
                    datetime.now(timezone.utc))
        self.assertEqual(len(items), 1)
        self.assertEqual(meta["source"], "earth-search")
        self.assertTrue(meta["source_degraded"])
        self.assertTrue(stac.called)

    # ------------------------------------------------------------ 版本门禁
    def test_publish_gate_and_checksums(self):
        result = yantai_release.publish(
            run_id="yt-nrt-20261202-120000-cdse", trigger="cdse",
            source_as_of="2026-12-01", scenes=[_scene("S2A_A", "2026-12-01T10:00:00")],
            observations=[_observation()], candidates=[_candidate()],
            events=[_event()], sync_db=False,
        )
        self.assertTrue(result["ok"], result)
        directory = Path(result["directory"])
        ok, errors = yantai_release.verify_checksums(directory)
        self.assertTrue(ok, errors)
        self.assertEqual(yantai_release.latest()["active_run_id"],
                         "yt-nrt-20261202-120000-cdse")

        # 注入 NaN 面积：门禁失败，LATEST 不移动
        bad = _candidate("NRT-BAD")
        bad["properties"]["area_m2_utm32651"] = float("nan")
        failed = yantai_release.publish(
            run_id="yt-nrt-20261202-130000-cdse", trigger="cdse",
            source_as_of="2026-12-01", scenes=[], observations=[],
            candidates=[bad], events=[], sync_db=False,
        )
        self.assertFalse(failed["ok"])
        self.assertEqual(yantai_release.latest()["active_run_id"],
                         "yt-nrt-20261202-120000-cdse")
        self.assertFalse((yantai_release.RELEASE_BASE /
                          "yt-nrt-20261202-130000-cdse" / "checksums.sha256").exists())

    def test_rollback_and_tamper(self):
        one = yantai_release.publish(
            run_id="yt-nrt-20261202-120000-cdse", trigger="cdse",
            source_as_of="2026-12-01", scenes=[], observations=[],
            candidates=[_candidate("NRT-1")], events=[_event("NRT-1")], sync_db=False)
        two = yantai_release.publish(
            run_id="yt-nrt-20261202-130000-cdse", trigger="cdse",
            source_as_of="2026-12-01", scenes=[], observations=[],
            candidates=[_candidate("NRT-2")], events=[_event("NRT-2")], sync_db=False)
        self.assertTrue(one["ok"] and two["ok"])
        self.assertEqual(yantai_release.latest()["active_run_id"],
                         "yt-nrt-20261202-130000-cdse")
        rolled = yantai_release.rollback("yt-nrt-20261202-120000-cdse",
                                         actor={"username": "admin"})
        self.assertEqual(rolled["active_run_id"], "yt-nrt-20261202-120000-cdse")
        self.assertTrue(yantai_release.AUDIT_PATH.exists())

        # 篡改后禁止回滚
        target = yantai_release.RELEASE_BASE / "yt-nrt-20261202-130000-cdse"
        (target / "candidates.geojson").write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            yantai_release.rollback("yt-nrt-20261202-130000-cdse")

    # ------------------------------------------------------ 人工结论与重开
    def test_empty_publish_does_not_override_events(self):
        first = yantai_release.publish(
            run_id="yt-nrt-20261202-120000-cdse", trigger="cdse",
            source_as_of="2026-12-01", scenes=[], observations=[],
            candidates=[_candidate("NRT-1")], events=[_event("NRT-1")], sync_db=False)
        self.assertTrue(first["ok"], first)
        empty = yantai_release.publish(
            run_id="yt-nrt-20261208-120000-cdse", trigger="cdse",
            source_as_of="2026-12-08", scenes=[], observations=[], candidates=[],
            events=[], sync_db=False)
        self.assertFalse(empty["ok"])
        self.assertIn("empty_guard", empty["errors"][0])
        self.assertEqual(yantai_release.latest()["active_run_id"],
                         "yt-nrt-20261202-120000-cdse")
        self.assertTrue((yantai_release.RELEASE_BASE
                         / "yt-nrt-20261208-120000-cdse" / "manifest.json").is_file())
        override = yantai_release.publish(
            run_id="yt-nrt-20261208-130000-cdse", trigger="manual",
            source_as_of="2026-12-08", scenes=[], observations=[], candidates=[],
            events=[], sync_db=False, allow_empty_override=True,
            override_reason="经确认全量清零")
        self.assertTrue(override["ok"], override)
        self.assertEqual(yantai_release.latest()["active_run_id"],
                         "yt-nrt-20261208-130000-cdse")

    def test_manual_review_preserved_and_reopen_flag(self):
        run = "yt-nrt-20261202-120000-cdse"
        warning_store.sync_events([_event("NRT-MANUAL", area_ha=0.5)], run_id=run,
                                  product="yantai_nrt_release",
                                  model_version="yantai-nrt-v1",
                                  source_as_of="2026-12-01")
        user = case_store.authenticate("reviewer", "Reviewer@12345")
        warning_store.record_warning_review(user, "NRT-MANUAL", "非采掘变化", "测试", "单测")
        warning_store.sync_events([_event("NRT-MANUAL", area_ha=1.0)], run_id=run,
                                  product="yantai_nrt_release",
                                  model_version="yantai-nrt-v1",
                                  source_as_of="2026-12-02")
        stored = warning_store.get_warning_event("NRT-MANUAL")
        self.assertEqual(stored["disposition_status"], "已排除")
        self.assertTrue(stored.get("reopened_alert"))
        self.assertEqual(stored.get("reopened_run_id"), run)

    # --------------------------------------------------------------- API
    def test_api_releases_and_rollback(self):
        yantai_release.publish(
            run_id="yt-nrt-20261202-120000-cdse", trigger="cdse",
            source_as_of="2026-12-01", scenes=[], observations=[],
            candidates=[_candidate()], events=[_event()], sync_db=False)
        listing = self.client.get("/api/yantai/releases")
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(listing.json()["active_run_id"],
                         "yt-nrt-20261202-120000-cdse")
        detail = self.client.get("/api/yantai/releases/yt-nrt-20261202-120000-cdse")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertTrue(detail.json()["checksums_ok"])
        self.assertIn("data_contract", detail.json())
        bad = self.client.get("/api/yantai/releases/..%2f..%2fetc")
        self.assertEqual(bad.status_code, 404)

        admin = TestClient(main.app)
        login = admin.post("/api/auth/login",
                           json={"username": "admin", "password": "Admin@12345"})
        self.assertEqual(login.status_code, 200, login.text)
        rollback = admin.post(
            "/api/yantai/releases/yt-nrt-20261202-120000-cdse/rollback")
        self.assertEqual(rollback.status_code, 200, rollback.text)
        self.assertTrue(rollback.json()["ok"])

        with mock.patch.object(yantai_nrt, "start_async", return_value={
                "job_id": "NRTJOB-TEST", "status": "running"}):
            started = admin.post("/api/yantai/releases/check")
        self.assertEqual(started.status_code, 200, started.text)
        with mock.patch.object(yantai_nrt, "start_async", return_value=None):
            busy = admin.post("/api/yantai/releases/check")
        self.assertEqual(busy.status_code, 409)

    def test_run_cdse_no_new_does_not_publish(self):
        with mock.patch.object(yantai_watch, "check", return_value={
                "first_baseline": False, "trigger_scenes": [],
                "checked_at": "2026-12-02T00:00:00Z", "source": "fake",
                "source_degraded": False, "counts": {}, "errors": []}):
            result = yantai_nrt.run_cdse()
        self.assertEqual(result["status"], "no_new")
        self.assertEqual(yantai_release.latest()["active_run_id"], None)

    def test_inbox_empty_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = yantai_nrt.GEE_INBOX
            yantai_nrt.GEE_INBOX = Path(tmp) / "missing_inbox"
            try:
                result = yantai_nrt.run_gee()
            finally:
                yantai_nrt.GEE_INBOX = old
        self.assertEqual(result["status"], "no_inbox")

    def test_run_cdse_incremental_analysis_and_release(self):
        """假源 + 合成栅格跑通：新景 → 变化检测 → 证据 → 不可变版本。"""
        import numpy as np
        from rasterio.transform import Affine

        h = w = 40
        baseline = {
            "blue": np.full((1, h, w), 0.05, "float32"),
            "green": np.full((1, h, w), 0.08, "float32"),
            "red": np.full((1, h, w), 0.08, "float32"),
            "nir": np.full((1, h, w), 0.35, "float32"),
            "swir16": np.full((1, h, w), 0.12, "float32"),
            "swir22": np.full((1, h, w), 0.10, "float32"),
            "scl": np.full((1, h, w), 5.0, "float32"),
        }
        target = {key: value.copy() for key, value in baseline.items()}
        patch_mask = np.zeros((h, w), dtype=bool)
        patch_mask[5:15, 5:15] = True
        for key, value in {
            "blue": 0.16, "green": 0.18, "red": 0.28, "nir": 0.16,
            "swir16": 0.40, "swir22": 0.36,
        }.items():
            target[key][0][patch_mask] = value

        def fake_search(bbox, date_from, date_to, max_cloud=40.0):
            year = date_from[:4]
            item = {
                "id": f"S2A_{year}_TEST",
                "properties": {
                    "datetime": f"{date_from}T10:00:00Z",
                    "eo:cloud_cover": 5.0,
                    "s2:mgrs_tile": "T51STB",
                },
                "assets": {},
            }
            return [item], "fake", []

        def fake_read(items, bbox, resolution=20, grid=None, workers=2):
            is_target = "2026" in str(items[0].get("id"))
            source = target if is_target else baseline
            return {
                "bands": source,
                "dates": [str(items[0].get("id"))],
                "clouds": [5.0],
                "ids": [str(items[0].get("id"))],
                "transform": Affine(20, 0, 500000, 0, -20, 4100000),
                "crs": "EPSG:32651",
                "shape": (h, w),
                "resolution": 20,
            }

        def fake_watch(days=None):
            return {
                "first_baseline": False,
                "trigger_scenes": [{
                    "id": "S2A_2026_TEST", "datetime": "2026-12-01T10:00:00",
                    "cloud_cover": 5.0, "tile": "T51STB",
                }],
                "checked_at": "2026-12-02T00:00:00Z", "source": "fake",
                "source_degraded": False, "counts": {}, "errors": [],
            }

        with mock.patch.object(config, "DATA", self.tmp), \
                mock.patch.object(yantai_watch, "check", side_effect=fake_watch), \
                mock.patch.object(yantai_nrt, "_search_items", side_effect=fake_search), \
                mock.patch.object(yantai_nrt, "_ensure_transport", return_value=None), \
                mock.patch.object(yantai_nrt, "HARMONIC_DIR",
                                 Path(self.tmp) / "no_harmonic"), \
                mock.patch.object(yantai_nrt.landcover_mod, "load_worldcover_grid",
                                 return_value=None), \
                mock.patch.object(yantai_nrt.fetch, "read_stack", side_effect=fake_read):
            result = yantai_nrt.run_cdse()
        self.assertTrue(result["ok"], result)
        self.assertGreater(result["candidates"], 0)
        self.assertGreater(result["events"], 0)
        active = yantai_release.latest()["active_run_id"]
        self.assertTrue(active and active.startswith("yt-nrt-"))
        detail = yantai_release.get_release(active)
        self.assertTrue(detail["checksums_ok"])
        event = detail["events"]["items"][0]
        for field in ("observation_status", "activity_status",
                      "compliance_status", "disposition_status"):
            self.assertTrue(event.get(field))
        # 河道 AOI 已从陆地 BSI 检测剥离：河道事件只能由 river_models 通道
        # 产生（domain=river 且 channel=river），并保留观测记录。
        river_obs = next(
            (item for item in detail["observations"]["items"]
             if item.get("channel") == "river"), None)
        self.assertIsNotNone(river_obs, "应至少有一条河道观测记录")
        self.assertIn(river_obs.get("delegated"),
                      ("river_pipeline", "river_pipeline_full"))
        for item in detail["events"]["items"]:
            if item.get("domain") == "river":
                self.assertEqual(item.get("channel"), "river",
                                 "河道事件必须来自 river_models 通道")

    def test_unsynced_release_auto_hydrates_and_skips_empty_active(self):
        from app import yantai_api

        res = yantai_release.publish(
            run_id="yt-nrt-20261203-010101-hydrate",
            trigger="manual",
            source_as_of="2026-12-03",
            scenes=[_scene("S2A_HYDRATE", "2026-12-03T02:00:00Z")],
            observations=[_observation()],
            candidates=[_candidate("HYD-1", area_m2=20000.0)],
            events=[_event("HYD-1", area_ha=2.0, priority="P2")],
            sync_db=False,
        )
        self.assertTrue(res["ok"], res)
        self.assertIsNone(warning_store.get_warning_run("yt-nrt-20261203-010101-hydrate"))

        empty_args = dict(
            trigger="cdse",
            source_as_of="2026-12-08T22:00:00",
            scenes=[_scene("S1C_ONLY", "2026-12-08T22:00:00", cloud=None)],
            observations=[_observation(status="gap")],
            candidates=[],
            events=[],
            sync_db=True,
        )
        blocked = yantai_release.publish(
            run_id="yt-nrt-20261208-220000-emptys1", **empty_args)
        self.assertFalse(blocked["ok"], blocked)
        self.assertIn("empty_guard", blocked["errors"][0])
        self.assertEqual(yantai_release.status()["active_run_id"],
                         "yt-nrt-20261203-010101-hydrate")

        empty_res = yantai_release.publish(
            run_id="yt-nrt-20261208-220000-emptys1b",
            allow_empty_override=True,
            override_reason="单测：验证空生效版本的告警回退",
            **empty_args)
        self.assertTrue(empty_res["ok"], empty_res)

        rel_status = yantai_release.status()
        self.assertEqual(rel_status["active_run_id"], "yt-nrt-20261208-220000-emptys1b")
        self.assertEqual(rel_status["active_warning_run_id"], "yt-nrt-20261203-010101-hydrate")

        ws = yantai_api._workspace("yt-nrt-20261203-010101-hydrate")
        ids = {ev["id"] for ev in ws["events"]}
        self.assertIn("HYD-1", ids)
        run_ids = {r.get("run_id"): r for r in (ws["runs"].get("items") or [])}
        self.assertIn("yt-nrt-20261203-010101-hydrate", run_ids)
        self.assertEqual(run_ids["yt-nrt-20261203-010101-hydrate"].get("candidate_count"), 1)


if __name__ == "__main__":
    unittest.main()