"""方案二回归测试：温室光谱/形态学抑制、WorldCover 分层与 P07 前后对比。"""
from __future__ import annotations

import unittest

import numpy as np
from fastapi.testclient import TestClient
from shapely.geometry import Polygon

from app import main
from mining_watch import indices, landcover


class Plan2GreenhouseFilterTest(unittest.TestCase):
    def test_pgi_and_ngi_indices(self):
        # 构造典型塑料大棚像元（高蓝光 + 高短波红外 + 较高近红外）与矿区裸岩像元
        bands = {
            "blue": np.array([[0.32, 0.12]], dtype="float32"),
            "green": np.array([[0.30, 0.15]], dtype="float32"),
            "red": np.array([[0.22, 0.24]], dtype="float32"),
            "nir": np.array([[0.36, 0.22]], dtype="float32"),
            "swir16": np.array([[0.38, 0.30]], dtype="float32"),
            "swir22": np.array([[0.25, 0.28]], dtype="float32"),
            "scl": np.array([[5, 5]], dtype="float32"),
        }
        all_idx = indices.compute_all(bands)
        self.assertIn("pgi", all_idx)
        self.assertIn("ngi", all_idx)
        # 大棚像元的 PGI 与 NGI 明显高于裸岩
        self.assertGreater(float(all_idx["pgi"][0, 0]), float(all_idx["pgi"][0, 1]))
        self.assertGreater(float(all_idx["ngi"][0, 0]), float(all_idx["ngi"][0, 1]))

    def test_morphology_and_classification_suppresses_greenhouse(self):
        # 规则矩形大棚（100m x 40m）+ 耕地先验 -> 应被抑制为 greenhouse_clearing
        rect_geom = Polygon([(0, 0), (100, 0), (100, 40), (0, 40), (0, 0)])
        morph = landcover.patch_morphology(rect_geom)
        self.assertAlmostEqual(morph["rectangularity"], 1.0, places=2)
        self.assertAlmostEqual(morph["aspect_ratio"], 2.5, places=2)

        cls_gh = landcover.classify_disturbance_patch(
            lc_fracs={"cropland_frac": 0.92, "bare_landcover_frac": 0.0, "built_frac": 0.0},
            morph=morph,
            d_pgi=1.2,
            d_lum=0.10,
        )
        self.assertEqual(cls_gh["layer"], "greenhouse_clearing")
        self.assertTrue(cls_gh["suppressed"])

        # 不规则非耕地采坑 -> 应保留为 mine_candidate
        quarry_geom = Polygon([(0, 0), (80, 10), (95, 55), (45, 90), (5, 65), (25, 30), (0, 0)])
        morph_q = landcover.patch_morphology(quarry_geom)
        cls_q = landcover.classify_disturbance_patch(
            lc_fracs={"cropland_frac": 0.05, "bare_landcover_frac": 0.72, "built_frac": 0.0},
            morph=morph_q,
            d_pgi=-0.2,
        )
        self.assertEqual(cls_q["layer"], "mine_candidate")
        self.assertFalse(cls_q["suppressed"])

    def test_p07_sandbox_and_suppression_compare_api(self):
        client = TestClient(main.app)
        sb = client.get("/api/yantai/p07/sandbox")
        self.assertEqual(sb.status_code, 200)
        data = sb.json()
        self.assertTrue(data["source"]["worldcover_applied"])
        stats = data["stats"]
        self.assertEqual(stats["change_count"], 43)
        self.assertEqual(stats["suppressed_change_count"], 39)
        self.assertEqual(stats["retained_change_count"], 4)
        self.assertGreater(stats["suppression_rate_area"], 0.90)
        # v2.1 mine_candidates_mining_belt 在 P07 内的真采矿复合体应存在
        self.assertGreaterEqual(stats["mining_count"], 3)

        cmp_resp = client.get("/api/yantai/p07/suppression-compare")
        self.assertEqual(cmp_resp.status_code, 200)
        cmp_data = cmp_resp.json()
        self.assertEqual(cmp_data["baseline"]["patch_count"], 43)
        self.assertEqual(cmp_data["filtered"]["suppressed_count"], 39)
        self.assertEqual(cmp_data["filtered"]["retained_count"], 4)


if __name__ == "__main__":
    unittest.main()
