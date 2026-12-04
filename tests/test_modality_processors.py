"""Stage 1 P0 缺陷回归：BUG-1~BUG-5 + 重采样矩阵 + 统一因子映射器。

不访问网络，全部用合成栅格/属性与源码契约断言。
"""
from __future__ import annotations

import unittest
from pathlib import Path

import numpy as np
from rasterio.transform import from_origin

from mining_watch import evidence, factor_mapper, landcover, resampling
from scripts.run_river_pipeline import _reproject_to

ROOT = Path(__file__).resolve().parents[1]
GEE_JS = ROOT / "scripts" / "gee" / "code_editor_yantai_bundle.js"


class Bug1DynamicLandcoverPriority(unittest.TestCase):
    def test_dynamic_world_wins_over_static_worldcover(self):
        info = landcover.classify_disturbance_patch(
            lc_fracs={"cropland_frac": 0.92, "bare_landcover_frac": 0.0,
                      "built_frac": 0.0},
            morph={"rectangularity": 0.2, "aspect_ratio": 1.0, "compactness": 0.5},
            dyn_crops_p50=0.08,
        )
        self.assertNotEqual(info["layer"], "farmland_management",
                            "动态地类低耕地概率时不得被 2021 静态 WorldCover 压成农田")
        self.assertEqual(info.get("crop_prior_source"), "Dynamic World 目标期")

    def test_evidence_n02_uses_dynamic_priority(self):
        mapped = factor_mapper.map_candidate_factors({
            "layer": "mine_candidate",
            "cropland_frac": 0.95,
            "dw_crops_p50": 0.05,
        })
        ids = {n["id"] for n in mapped["negatives"]}
        self.assertNotIn("N02", ids, "静态 0.95 不得在动态 0.05 时触发强农田负因子")

        mapped2 = factor_mapper.map_candidate_factors({
            "layer": "mine_candidate",
            "cropland_frac": 0.05,
            "dw_crops_p50": 0.85,
        })
        n02 = next(n for n in mapped2["negatives"] if n["id"] == "N02")
        self.assertEqual(n02["strength"], 1.0)


class Bug5InSarSensorGate(unittest.TestCase):
    def test_decorrelation_does_not_force_global_q(self):
        result = evidence.score_candidate({
            "layer": "mine_candidate",
            "area_m2_utm32651": 6000,
            "area_ha": 0.6,
            "delta_bsi": 0.25,
            "valid_frac": 0.9,
            "insar_coherence": 0.20,
            "observed_at": "2026-12-01",
        }, as_of="2026-12-01")
        corr = result["corroboration"]
        self.assertIsNone(corr.get("quality_gate"),
                          "InSAR 失相干是传感器级质量门，不得触发全局 Q01")
        self.assertNotEqual(corr.get("priority"), "Q")
        self.assertEqual(corr["sensor_quality"]["insar"]["status"], "decorrelated")
        self.assertFalse(any(f["id"] == "F10" for f in result["evidence_factors"]),
                         "失相干时 F10 必须为 null，不补 0")


class Bug4ResamplingMatrix(unittest.TestCase):
    def setUp(self):
        self.src_transform = from_origin(500000, 4100000, 10, 10)
        self.dst_grid = resampling.Grid(from_origin(500000, 4100000, 20, 20),
                                        "EPSG:32651", 2, 2)

    def test_scl_nearest_keeps_integer_codes(self):
        labels = np.array([
            [9, 9, 4, 4],
            [9, 9, 4, 4],
            [4, 4, 6, 6],
            [4, 4, 6, 6],
        ], dtype="float32")
        warped = resampling.warp_array(
            labels, src_transform=self.src_transform, src_crs="EPSG:32651",
            dst_grid=self.dst_grid, data_type=resampling.CATEGORICAL)
        resampling.validate_category_codes(warped, list(range(12)))
        self.assertTrue(np.all(np.isin(np.rint(warped), [4, 6, 9])),
                        "SCL 重采样不得出现插值伪类别码")

    def test_scl_reproject_in_river_pipeline_is_nearest(self):
        labels = np.array([
            [9, 9, 4, 4],
            [9, 9, 4, 4],
            [4, 4, 6, 6],
            [4, 4, 6, 6],
        ], dtype="float32")
        out = _reproject_to(
            labels[np.newaxis, ...], self.src_transform, "EPSG:32651",
            (2, 2), self.dst_grid.transform, "EPSG:32651", names=["scl"])
        finite = out[0][np.isfinite(out[0])]
        self.assertTrue(np.allclose(finite, np.rint(finite)))
        self.assertTrue(set(np.rint(finite).astype(int)) <= {4, 6, 9})

    def test_probability_simplex_renormalised(self):
        probs = np.zeros((3, 4, 4), dtype="float32")
        probs[0] = 0.2
        probs[1] = 0.3
        probs[2] = 0.5
        out = resampling.warp_array(
            probs, src_transform=self.src_transform, src_crs="EPSG:32651",
            dst_grid=self.dst_grid, data_type=resampling.PROBABILITY_SIMPLEX)
        total = np.nansum(out, axis=0)
        finite = np.isfinite(total)
        self.assertTrue(np.allclose(total[finite], 1.0, atol=1e-5))

    def test_sar_average_in_linear_power_domain(self):
        db = np.full((4, 4), -10.0, dtype="float32")
        db[:, 1::2] = -20.0
        out = resampling.warp_array(
            db, src_transform=self.src_transform, src_crs="EPSG:32651",
            dst_grid=self.dst_grid, data_type=resampling.SAR_POWER)
        # 线性域均值 (0.1+0.01)/2=0.055 → -12.6 dB，而非 dB 域均值 -15 dB。
        self.assertTrue(np.allclose(out, 10 * np.log10(0.055), atol=1e-3), out)

    def test_coarse_products_refuse_pixel_resampling(self):
        with self.assertRaises(ValueError):
            resampling.resampling_for(resampling.COARSE)
        with self.assertRaises(ValueError):
            resampling.warp_array(
                np.zeros((2, 2), dtype="float32"),
                src_transform=self.src_transform, src_crs="EPSG:32651",
                dst_grid=self.dst_grid, data_type=resampling.COARSE)


class GeeBundleContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = GEE_JS.read_text(encoding="utf-8")

    def test_bug2_sensor_specific_band_mapping(self):
        self.assertIn("LANDSAT/LT05/C02/T1_L2", self.text)
        self.assertIn("'SR_B1', 'SR_B2', 'SR_B3', 'SR_B4', 'SR_B5', 'SR_B7'",
                      self.text)
        self.assertIn("'SR_B2', 'SR_B3', 'SR_B4', 'SR_B5', 'SR_B6', 'SR_B7'",
                      self.text)
        self.assertIn("QA_PIXEL", self.text)
        self.assertIn("ROY_SLOPES", self.text)
        self.assertIn("historyBare", self.text)
        self.assertIn("reexploitation", self.text)
        self.assertIn("exportLandRaster", self.text)

    def test_bug3_no_first_reducer_and_viirs_coverage(self):
        self.assertNotIn("ee.Reducer.first()", self.text,
                         "不得再对异构数据共用 first() 单像元采样")
        self.assertIn("cf_cvg').gte(TH.viirsCfCvg)", self.text)
        self.assertIn("L_net", self.text)
        self.assertIn("dvv_asc_db", self.text)
        self.assertIn("dvv_desc_db", self.text)

    def test_river_not_using_land_scan(self):
        self.assertIn("riverScan", self.text)
        self.assertIn("isRiver ? riverScan", self.text)


class FactorMapperUnification(unittest.TestCase):
    def test_evidence_delegates_to_single_mapper(self):
        props = {
            "layer": "mine_candidate",
            "delta_bsi": 0.2,
            "valid_frac": 0.9,
            "observed_at": "2026-12-01",
        }
        raw = evidence.derive_candidate_factors(props, as_of="2026-12-01")
        mapped = factor_mapper.map_candidate_factors(props, as_of="2026-12-01")
        self.assertEqual([f["id"] for f in raw["factors"]],
                         [f["id"] for f in mapped["factors"]])
        self.assertEqual(raw["sensor_quality"], mapped["sensor_quality"])


if __name__ == "__main__":
    unittest.main()