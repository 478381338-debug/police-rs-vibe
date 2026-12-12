"""河道三目标模型与流水线离线验收。

不访问 GEE/CDSE/GSCloud；用可控合成像元验证物理判据与工程契约：
- 双源水体平衡、孤立采砂坑；
- 采砂 A1/A2、侵占 B、水体异常 C1/C2/C4；
- 暴雨与风速门控、白名单授权；
- 对称枯水排伪、跨期持续性与三级流转；
- 端到端 GeoTIFF → manifest/candidates → API。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import numpy as np
import rasterio
from rasterio.transform import from_origin

from mining_watch import multisource, river_models

H = W = 80
TRANSFORM = from_origin(500000, 4150000, 10, 10)  # EPSG:32651，10 m
CRS = "EPSG:32651"


def _base_scene():
    bands = {
        "blue": np.full((H, W), 0.05, "float32"),
        "green": np.full((H, W), 0.08, "float32"),
        "red": np.full((H, W), 0.09, "float32"),
        "rededge1": np.full((H, W), 0.03, "float32"),
        "nir": np.full((H, W), 0.25, "float32"),
        "swir16": np.full((H, W), 0.12, "float32"),
        "swir22": np.full((H, W), 0.10, "float32"),
        "scl": np.full((H, W), 4, "float32"),
    }
    river = slice(35, 46)
    bands["green"][river] = 0.10
    bands["red"][river] = 0.06
    bands["nir"][river] = 0.02
    bands["swir16"][river] = 0.02
    bands["swir22"][river] = 0.01
    bands["scl"][river] = 6
    vv_pre = np.full((H, W), -8.0, "float32")
    vv_post = np.full((H, W), -8.0, "float32")
    vv_pre[river] = -16.0
    vv_post[river] = -16.0
    jrc = np.full((H, W), 20.0, "float32")
    jrc[river] = 95.0
    corridor = np.zeros((H, W), bool)
    corridor[10:70, :] = True
    return bands, vv_pre, vv_post, jrc, corridor


def _add_three_targets(pre, post, vv_pre, vv_post):
    post = {key: value.copy() for key, value in pre.items()}
    # A1 滩涂旱采 + 孤立积水坑
    sand = np.s_[20:29, 15:26]
    post["red"][sand] = 0.22
    post["green"][sand] = 0.20
    post["nir"][sand] = 0.18
    post["swir16"][sand] = 0.30
    post["swir22"][sand] = 0.32
    post["blue"][sand] = 0.06
    post["green"][23:26, 18:21] = 0.09
    post["red"][23:26, 18:21] = 0.05
    post["nir"][23:26, 18:21] = 0.03
    post["swir16"][23:26, 18:21] = 0.015
    post["swir22"][23:26, 18:21] = 0.01
    vv_pre[23:26, 18:21] = -18.0
    vv_post[23:26, 18:21] = -18.0
    # A2 水下抽砂浑浊羽流
    post["red"][36:41, 50:61] = 0.14
    post["green"][36:41, 50:61] = 0.08
    # B 侵占：南岸硬化填方
    post["green"][42:45, 20:31] = 0.10
    post["swir16"][42:45, 20:31] = 0.30
    post["swir22"][42:45, 20:31] = 0.25
    post["nir"][42:45, 20:31] = 0.15
    post["red"][42:45, 20:31] = 0.20
    post["blue"][42:45, 20:31] = 0.10
    vv_post[42:45, 20:31] = -7.5
    # C1 藻华
    post["red"][37:40, 65:73] = 0.04
    post["nir"][37:40, 65:73] = 0.10
    post["swir16"][37:40, 65:73] = 0.03
    # C4 油膜暗斑
    vv_post[36:39, 10:16] = -24.0
    return post


def _inputs(**overrides):
    pre, vv_pre, vv_post, jrc, corridor = _base_scene()
    post = _add_three_targets(pre, None, vv_pre, vv_post)
    kwargs = dict(
        corridor_mask=corridor, transform=TRANSFORM, crs=CRS,
        pixel_size_m=10.0, observed_at="2026-10-01",
        bands_pre={k: v for k, v in pre.items() if k != "scl"},
        bands_post={k: v for k, v in post.items() if k != "scl"},
        scl_pre=pre["scl"], scl_post=post["scl"],
        jrc_occ=jrc, vv_pre=vv_pre, vv_post=vv_post,
        rain_7d_mm=0.0, wind_ms=5.0,
    )
    kwargs.update(overrides)
    return river_models.RiverModelInputs(**kwargs)


class RiverModelTests(unittest.TestCase):
    def test_three_targets_detected_with_water_balance(self):
        result = river_models.analyze_river_models(_inputs())
        balance = result["water_balance"]
        self.assertEqual(balance.stats["source_mode"], "dual_s1_s2")
        self.assertGreater(balance.stats["valid_ratio"], 0.8)
        self.assertGreater(balance.stats["isolated_pit_water_ha"], 0.0)
        subtypes = {f["properties"]["subtype"] for f in result["candidates"]}
        co_detected = {sub for f in result["candidates"]
                       for sub in (f["properties"].get("co_detected_subtypes") or [])}
        for expected in ("A1_beach_sand", "A2_dredging", "B_hardened",
                         "C1_algae", "C4_oil_film"):
            self.assertIn(expected, subtypes)
        # C2 与 A2 同斑块时合并进 A2 的 co_detected_subtypes，不重复计数。
        self.assertIn("C2_turbidity", subtypes | co_detected)
        for feature in result["candidates"]:
            props = feature["properties"]
            self.assertGreater(props["area_m2_utm32651"], 0)
            self.assertIsNotNone(feature["geometry"])
            self.assertIsNotNone(props["center_lonlat"])
            self.assertIn(props["tier"], ("一级", "二级", "三级"))
            self.assertEqual(props["compliance"]["status"], "待核查合规性")
            self.assertIn("observation", props)
            self.assertIn("natural_disturbance", props)
        self.assertFalse(result["authorized"])

    def test_a2_c2_dedup_and_rank_score_spread(self):
        result = river_models.analyze_river_models(_inputs())
        a2 = [f for f in result["candidates"]
              if f["properties"]["subtype"] == "A2_dredging"]
        self.assertTrue(a2)
        merged = [f for f in a2
                  if "C2_turbidity" in (f["properties"].get("co_detected_subtypes") or [])]
        self.assertTrue(merged, "A2/C2 同斑块应合并为一条并记录 co_detected_subtypes")

        scores = []
        comp = {"mask": np.ones((5, 5), bool), "area_px": 25, "geometry": None,
                "compactness": 0.5, "elongation": 1.0}
        for delta in (0.07, 0.09, 0.12, 0.18, 0.30):
            feature = river_models._candidate(
                target="water_anomaly", subtype="C2_turbidity", comp=comp,
                transform=TRANSFORM, crs=CRS, observed_at="2026-10-01",
                metrics={"delta_ndti": delta, "z_ndti": 2.0},
                evidence={"opt": 0.8, "sar": None, "persist": 0.0, "hr": None,
                          "persistence_scenes": 1},
                gating={}, quality={"valid_ratio": 0.9}, compliance={},
                caveat="", cfg=river_models.RiverModelConfig(),
            )
            scores.append(feature["properties"]["rank_score"])
        self.assertEqual(scores, sorted(scores))
        self.assertGreater(len(set(scores)), 1)
        self.assertNotEqual(scores[0], 63.64)

    def test_whitelist_marks_authorized_not_alert(self):
        pre, vv_pre, vv_post, jrc, _ = _base_scene()
        post = _add_three_targets(pre, None, vv_pre, vv_post)
        from rasterio.warp import transform as rio_transform

        xs, ys = rio_transform(CRS, "EPSG:4326",
                               [499900, 500900], [4149200, 4150100])
        ring = [[xs[0], ys[0]], [xs[1], ys[0]], [xs[1], ys[1]],
                [xs[0], ys[1]], [xs[0], ys[0]]]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sand_permits.geojson"
            path.write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "geometry": {"type": "Polygon", "coordinates": [ring]},
                    "properties": {"kind": "sand_permit", "name": "测试许可",
                                   "permit_no": "TEST-001",
                                   "valid_from": "2026-01-01",
                                   "valid_to": "2026-12-31"},
                }],
            }, ensure_ascii=False), encoding="utf-8")
            whitelist = river_models.load_whitelist(tmp)
            self.assertEqual(len(whitelist), 1)
            result = river_models.analyze_river_models(_inputs(), whitelist=whitelist)
        self.assertEqual(result["candidates"], [])
        self.assertGreaterEqual(len(result["authorized"]), 1)
        for item in result["authorized"]:
            self.assertTrue(item["properties"]["authorized"])

    def test_storm_gate_downgrades_candidates(self):
        result = river_models.analyze_river_models(_inputs(rain_7d_mm=60.0))
        self.assertTrue(result["gating"]["hydro_disturbance"])
        self.assertEqual(result["gating"]["penalty"], 15.0)
        self.assertTrue(result["candidates"])
        for feature in result["candidates"]:
            self.assertEqual(feature["properties"]["tier"], "三级")

    def test_c4_wind_gate(self):
        windy = river_models.analyze_river_models(_inputs(wind_ms=None))
        self.assertNotIn("C4_oil_film",
                         {f["properties"]["subtype"] for f in windy["candidates"]})
        self.assertTrue(any("C4" in note for note in
                            windy["quality"].get("suppressed") or []))
        storm = river_models.analyze_river_models(_inputs(wind_ms=20.0))
        self.assertNotIn("C4_oil_film",
                         {f["properties"]["subtype"] for f in storm["candidates"]})
        calm = river_models.analyze_river_models(_inputs(wind_ms=5.0))
        self.assertIn("C4_oil_film",
                      {f["properties"]["subtype"] for f in calm["candidates"]})

    def test_symmetric_natural_recession_rejected(self):
        pre, vv_pre, vv_post, jrc, corridor = _base_scene()
        post = {key: value.copy() for key, value in pre.items()}
        # 两岸对称退缩：35–36、44–45 行由水变裸滩，没有任何硬化/建筑抬升
        for rows in (slice(35, 37), slice(44, 46)):
            post["blue"][rows] = 0.06
            post["green"][rows] = 0.09
            post["red"][rows] = 0.10
            post["nir"][rows] = 0.18
            post["swir16"][rows] = 0.14
            post["swir22"][rows] = 0.12
            post["scl"][rows] = 5
        inputs = river_models.RiverModelInputs(
            corridor_mask=corridor, transform=TRANSFORM, crs=CRS,
            pixel_size_m=10.0, observed_at="2026-10-01",
            bands_pre={k: v for k, v in pre.items() if k != "scl"},
            bands_post={k: v for k, v in post.items() if k != "scl"},
            scl_pre=pre["scl"], scl_post=post["scl"],
            jrc_occ=jrc, vv_pre=vv_pre, vv_post=vv_post,
            rain_7d_mm=0.0, wind_ms=5.0,
        )
        result = river_models.analyze_river_models(inputs)
        encroach = [f for f in result["candidates"]
                    if f["properties"]["target"] == "encroach"]
        self.assertEqual(encroach, [])

    def test_persistence_upgrades_tier(self):
        result = river_models.analyze_river_models(_inputs())
        targets = [f for f in result["candidates"]
                   if f["properties"]["subtype"] == "B_hardened"]
        self.assertEqual(len(targets), 1)
        current = json.loads(json.dumps(targets[0]))
        prior = json.loads(json.dumps(targets[0]))
        prior["properties"]["evidence"]["persistence_scenes"] = 1
        before = current["properties"]["rank_score"]
        river_models.apply_persistence([current], [prior])
        river_models.recompute_scores([current])
        self.assertGreaterEqual(current["properties"]["evidence"]["persistence_scenes"], 2)
        self.assertGreater(current["properties"]["rank_score"], before)
        self.assertEqual(current["properties"]["tier"], "一级")


class RiverSarEvidenceTests(unittest.TestCase):
    """G-1：光学候选必须带候选级 SAR 证据（ΔVV / 水面背景对比度）。"""

    def test_a1_a2_candidates_carry_delta_vv(self):
        inputs = _inputs()
        vv_post = np.asarray(inputs.vv_post, dtype="float32").copy()
        vv_post[36:41, 50:61] = -10.0   # A2 浑浊斑块同比增亮 +6 dB
        vv_post[20:29, 15:26] = -2.0    # A1 裸砂同比增亮 +6 dB
        result = river_models.analyze_river_models(replace(inputs, vv_post=vv_post))
        a2 = [f for f in result["candidates"]
              if f["properties"]["subtype"] == "A2_dredging"]
        a1 = [f for f in result["candidates"]
              if f["properties"]["subtype"] == "A1_beach_sand"]
        self.assertTrue(a2)
        self.assertTrue(a1)
        for feature in (a2[0], a1[0]):
            props = feature["properties"]
            self.assertIsNotNone(props["evidence"]["sar"])
            self.assertAlmostEqual(props["metrics"]["delta_vv_db"], 6.0, places=2)
            self.assertAlmostEqual(props["delta_vv_db"], 6.0, places=2)

    def test_c2_candidate_carries_delta_vv(self):
        from mining_watch.river_balance import compute_water_balance

        pre, vv_pre, vv_post, jrc, corridor = _base_scene()
        post = {key: value.copy() for key, value in pre.items()}
        post["red"][36:41, 50:61] = 0.14
        vv_post[36:41, 50:61] = -10.0
        inputs = river_models.RiverModelInputs(
            corridor_mask=corridor, transform=TRANSFORM, crs=CRS,
            pixel_size_m=10.0, observed_at="2026-10-01",
            bands_pre={k: v for k, v in pre.items() if k != "scl"},
            bands_post={k: v for k, v in post.items() if k != "scl"},
            scl_pre=pre["scl"], scl_post=post["scl"], jrc_occ=jrc,
            vv_pre=vv_pre, vv_post=vv_post, rain_7d_mm=0.0, wind_ms=5.0)
        post_idx = river_models._index_arrays(inputs.bands_post, inputs.scl_post,
                                              inputs.valid_post)
        pre_idx = river_models._index_arrays(inputs.bands_pre, inputs.scl_pre,
                                             inputs.valid_pre)
        balance = compute_water_balance(
            corridor, pixel_size_m=10.0, vv_pre=vv_pre, vv_post=vv_post,
            ndwi_pre=pre_idx["ndwi"], mndwi_pre=pre_idx["mndwi"],
            mndwi_post=post_idx["mndwi"],
            dndvi=post_idx["ndvi"] - pre_idx["ndvi"],
            opt_valid_pre=pre_idx["valid"], opt_valid_post=post_idx["valid"],
            jrc_occ=jrc, mmu_px=8)
        out = river_models._model_c(
            inputs, river_models.RiverModelConfig(), balance,
            post_idx, pre_idx, {"penalty": 0.0}, {"valid_ratio": 0.9}, [], [])
        c2 = [f for f in out if f["properties"]["subtype"] == "C2_turbidity"]
        self.assertTrue(c2)
        self.assertIsNotNone(c2[0]["properties"]["evidence"]["sar"])
        self.assertAlmostEqual(c2[0]["properties"]["metrics"]["delta_vv_db"], 6.0,
                               places=2)

    def test_negative_delta_not_filled_with_zero(self):
        inputs = _inputs()
        mask = np.zeros((H, W), bool)
        mask[36:41, 50:61] = True
        vv_post = np.asarray(inputs.vv_post, dtype="float32").copy()
        vv_post[mask] = -20.0  # 同比变暗 4 dB：SAR 不提供同向佐证
        sar, metrics = river_models._sample_sar_evidence(
            replace(inputs, vv_post=vv_post), mask, np.zeros((H, W), bool),
            river_models.RiverModelConfig())
        self.assertIsNone(sar)
        self.assertAlmostEqual(metrics["delta_vv_db"], -4.0, places=2)

    def test_missing_s1_keeps_sar_null(self):
        result = river_models.analyze_river_models(_inputs(vv_pre=None, vv_post=None))
        self.assertTrue(result["candidates"])
        for feature in result["candidates"]:
            props = feature["properties"]
            self.assertIsNone(props["evidence"]["sar"])
            self.assertIsNone(props["metrics"].get("delta_vv_db"))


class RiverPipelineTests(unittest.TestCase):
    def _write_scene(self, directory: Path):
        pre, vv_pre, vv_post, jrc, _ = _base_scene()
        post = _add_three_targets(pre, None, vv_pre, vv_post)
        order = ["blue", "green", "red", "rededge1", "nir", "swir16", "swir22", "scl"]
        profile = dict(driver="GTiff", height=H, width=W, count=8,
                       dtype="float32", crs=CRS, transform=TRANSFORM)
        for name, bands in (("s2_pre.tif", pre), ("s2_post.tif", post)):
            with rasterio.open(directory / name, "w", **profile) as ds:
                ds.write(np.stack([bands[k] for k in order]).astype("float32"))
        profile2 = dict(profile, count=2)
        for name, vv in (("s1_pre.tif", vv_pre), ("s1_post.tif", vv_post)):
            with rasterio.open(directory / name, "w", **profile2) as ds:
                ds.write(np.stack([vv, vv]).astype("float32"))
        static = np.stack([jrc, np.full((H, W), 60, "float32"),
                           np.full((H, W), 30, "float32"),
                           np.full((H, W), 2, "float32"),
                           np.full((H, W), 1, "float32")])
        with rasterio.open(directory / "static.tif", "w",
                           **dict(profile, count=5)) as ds:
            ds.write(static.astype("float32"))
        from rasterio.warp import transform as rio_transform

        lon0, lat0 = rio_transform(CRS, "EPSG:4326", [500000], [4149600])
        lon1, lat1 = rio_transform(CRS, "EPSG:4326", [500900], [4149600])
        (directory / "rivers.geojson").write_text(json.dumps({
            "items": [{"id": "test", "name": "测试河段",
                       "coords": [[lat0[0], lon0[0]], [lat1[0], lon1[0]]]}],
        }), encoding="utf-8")

    def test_pipeline_and_api_end_to_end(self):
        from scripts import run_river_pipeline
        from scripts import yantai_gscloud_ingest as gscloud
        from app import river_api

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_scene(root)
            out = root / "out"
            with mock.patch.object(run_river_pipeline, "RIVER_BASE", root / "registry"), \
                 mock.patch.object(gscloud, "GSCLOUD_BASE", root / "gscloud"), \
                 mock.patch.object(gscloud, "SAMPLES_DIR", root / "samples"):
                code = run_river_pipeline.main([
                    "--run-id", "river-test-20261001",
                    "--geojson", str(root / "rivers.geojson"),
                    "--river", "test",
                    "--target-date", "2026-10-01",
                    "--s2-pre", str(root / "s2_pre.tif"),
                    "--s2-post", str(root / "s2_post.tif"),
                    "--s1-pre", str(root / "s1_pre.tif"),
                    "--s1-post", str(root / "s1_post.tif"),
                    "--static", str(root / "static.tif"),
                    "--rain-mm", "0", "--wind-ms", "5",
                    "--whitelist", str(root / "whitelist"),
                    "--out", str(out),
                ])
            self.assertEqual(code, 0)
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "accepted")
            self.assertEqual(manifest["counts"]["sand"], 2)
            self.assertEqual(manifest["counts"]["encroach"], 1)
            # C2_turbidity 与 A2_dredging 同斑块时合并进 co_detected_subtypes。
            self.assertEqual(manifest["counts"]["water_anomaly"], 2)
            self.assertTrue(manifest["gscloud_queue"]["ok"])
            for name in ("A_N.tif", "A_R.tif", "unknown.tif"):
                self.assertTrue((out / "segments" / "test" / name).is_file())
            candidates = json.loads((out / "candidates.geojson").read_text(encoding="utf-8"))
            self.assertEqual(multisource.validate_candidates(candidates["features"]), [])

            with mock.patch.object(river_api, "RIVER_BASE", root / "registry"), \
                 mock.patch.object(river_api, "GSCLOUD_BASE", root / "gscloud"):
                observed = river_api.observations()
                listed = river_api.candidates()
                detail = river_api.candidate_detail(
                    listed["items"][0]["properties"]["id"])
            self.assertEqual(observed["status"], "ok")
            self.assertEqual(
                observed["segments"][0]["observations"][0]["status"], "valid")
            # A2/C2 合并后由 6 条变为 5 条，不能再用重复计数。
            self.assertEqual(listed["count"], 5)
            self.assertEqual(detail["status"], "ok")
            self.assertEqual(detail["item"]["properties"]["target"] in
                             ("sand", "encroach", "water_anomaly"), True)


if __name__ == "__main__":
    unittest.main()

class B6CounterEvidenceFixtures(unittest.TestCase):
    """B6.3：反证夹具——复绿、施工授权、雨后同步浑浊、无基线。"""

    def test_regreen_after_farmland_clearing_is_not_sand_alert(self):
        pre, vv_pre, vv_post, jrc, corridor = _base_scene()
        sand = np.s_[20:29, 15:26]
        pre = {key: value.copy() for key, value in pre.items()}
        post = {key: value.copy() for key, value in pre.items()}
        # 前期裸化（翻耕清表），后期复绿：NDVI 上升，不应判为滩涂旱采。
        for band, value in (("red", 0.22), ("green", 0.20), ("nir", 0.15),
                            ("swir16", 0.30), ("swir22", 0.32), ("blue", 0.06)):
            pre[band][sand] = value
        for band, value in (("red", 0.05), ("green", 0.09), ("nir", 0.35),
                            ("swir16", 0.08), ("swir22", 0.07), ("blue", 0.03)):
            post[band][sand] = value
        inp = river_models.RiverModelInputs(
            corridor_mask=corridor, transform=TRANSFORM, crs=CRS,
            pixel_size_m=10.0, observed_at="2026-10-01",
            baseline_at="2024-09-01",
            bands_pre={k: v for k, v in pre.items() if k != "scl"},
            bands_post={k: v for k, v in post.items() if k != "scl"},
            scl_pre=pre["scl"], scl_post=post["scl"],
            jrc_occ=jrc, vv_pre=vv_pre, vv_post=vv_post,
            rain_7d_mm=0.0, wind_ms=5.0)
        result = river_models.analyze_river_models(inp)
        sand_hits = [c for c in result["candidates"]
                     if c["target"] == "sand"
                     and str(c.get("subtype") or "").startswith("A1")]
        self.assertEqual(sand_hits, [])

    def test_construction_whitelist_marks_authorized(self):
        from shapely.geometry import box

        inp = _inputs()
        whitelist = [{
            "geometry": box(100.0, 20.0, 140.0, 50.0).__geo_interface__,
            "properties": {"id": "CONST-1", "kind": "construction",
                           "valid_from": "2026-01-01",
                           "valid_to": "2026-12-31"},
        }]
        result = river_models.analyze_river_models(inp, whitelist=whitelist)
        self.assertTrue(result["authorized"])
        for item in result["authorized"]:
            self.assertTrue(item["properties"]["authorized"])

    def test_missing_baseline_keeps_candidates_below_alert_tier(self):
        inp = _inputs(baseline_at=None, rain_7d_mm=35.0)
        result = river_models.analyze_river_models(inp)
        # 无基线且暴雨同步：不能出现一级候选，必须保留复核/缺口提示。
        self.assertFalse([c for c in result["candidates"] if c.get("tier") == "一级"])
        self.assertTrue(result["gating"]["hydro_disturbance"] or
                        result["gating"]["rain_7d_mm"] >= 30.0)
