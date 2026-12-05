"""persistent_site 存量老坑轨评分与矢量化单测。"""
from __future__ import annotations

import unittest

import numpy as np
from rasterio.transform import from_origin

from mining_watch import persistent_site as ps


class PersistentSiteTest(unittest.TestCase):
    def test_score_renormalizes_missing_components(self):
        full = ps.score_persistent_site(
            bsi_b0=0.30, ndvi_amp2=0.0, bsi_rmad=0.05,
            insar_vel_mm_yr=-20.0, insar_ccd=True,
            s1_texture_delta=4.0, quarterly_bsi_delta=0.10)
        self.assertGreater(full["score"], 80)
        self.assertEqual(full["missing"], [])

        optical_only = ps.score_persistent_site(bsi_b0=0.25, ndvi_amp2=0.03)
        self.assertGreater(optical_only["score"], 0)
        self.assertIn("insar", optical_only["missing"])
        self.assertNotIn("insar", optical_only["components"])

        empty = ps.score_persistent_site()
        self.assertEqual(empty["score"], 0.0)

    def test_detect_persistent_sites_area_and_track(self):
        mask = np.zeros((20, 20), dtype=bool)
        mask[4:8, 4:8] = True          # 4×4 px @20 m = 0.64 ha
        transform = from_origin(500000, 4100000, 20, 20)
        bsi_b0 = np.zeros((20, 20))
        bsi_b0[mask] = 0.25
        sites = ps.detect_persistent_sites(
            mask, transform, "EPSG:32651", bsi_b0=bsi_b0,
            ndvi_amp2=np.full((20, 20), 0.03),
            insar_vel_mm_yr=np.full((20, 20), -15.0),
        )
        self.assertEqual(len(sites), 1)
        self.assertAlmostEqual(sites[0].area_m2, 16 * 400, places=3)
        feature = sites[0].as_feature()
        self.assertEqual(feature["properties"]["track"], "persistent_site")
        self.assertEqual(feature["properties"]["scenario"], "S7")
        self.assertGreater(feature["properties"]["score"], 0)

    def test_small_component_dropped(self):
        mask = np.zeros((20, 20), dtype=bool)
        mask[4:6, 4:6] = True          # 1600 m² < 5000 m²
        sites = ps.detect_persistent_sites(
            mask, from_origin(500000, 4100000, 20, 20), "EPSG:32651")
        self.assertEqual(sites, [])


if __name__ == "__main__":
    unittest.main()