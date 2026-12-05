"""remining_zone 与双轨合并单测（合成栅格，不访问网络）。"""
from __future__ import annotations

import unittest
from types import SimpleNamespace

import numpy as np
from shapely.geometry import box

from mining_watch import anomalies, remining_zone
from mining_watch.harmonic_baseline import HarmonicFit
from mining_watch.settings import Thresholds
from rasterio.transform import Affine


def _fit(shape=(20, 20), bsi_b0=0.0, ndvi_b0=0.4,
         ndvi_amp1=0.05, ndvi_amp2=0.05, rmad=0.02):
    beta = np.zeros((*shape, 6))
    beta[..., 0] = bsi_b0
    beta[..., 2] = ndvi_amp1          # cos1
    beta[..., 4] = ndvi_amp2          # cos2
    ndvi = np.zeros((*shape, 6))
    ndvi[..., 0] = ndvi_b0
    ndvi[..., 2] = ndvi_amp1
    ndvi[..., 4] = ndvi_amp2
    return (
        HarmonicFit(beta=beta, resid_median=np.zeros(shape),
                    resid_mad=np.full(shape, rmad), origin="2022-01-01",
                    shape=shape),
        HarmonicFit(beta=ndvi, resid_median=np.zeros(shape),
                    resid_mad=np.full(shape, rmad), origin="2022-01-01",
                    shape=shape),
    )


class ReminingZoneTest(unittest.TestCase):
    def _core_fits(self):
        bsi, ndvi = _fit()
        bsi.beta[4:8, 4:8, 0] = 0.20          # 持续裸地核心 4×4 = 0.64 ha
        ndvi.beta[4:8, 4:8, 0] = 0.15
        return bsi, ndvi

    def test_persistent_core_dilated_and_small_components_dropped(self):
        bsi, ndvi = self._core_fits()
        result = remining_zone.build_remining_zone(bsi, ndvi)
        self.assertTrue(result.mask[4:8, 4:8].all())
        # 200 m ≈ 10 px 膨胀环
        self.assertTrue(result.mask[4, 0])
        self.assertEqual(result.diagnostics["persistent_core_px"], 16)

        bsi2, ndvi2 = _fit()
        bsi2.beta[2:4, 2:4, 0] = 0.12         # 2×2 = 1600 m² < 5000 m²，且低于扰动阈值 0.15
        ndvi2.beta[2:4, 2:4, 0] = 0.15
        result2 = remining_zone.build_remining_zone(bsi2, ndvi2)
        self.assertEqual(result2.diagnostics["persistent_core_px"], 0)
        self.assertFalse(result2.mask[3, 3])

    def test_rigid_background_and_terrain_gate(self):
        bsi, ndvi = self._core_fits()
        landcover = np.full((20, 20), 10, dtype=int)  # 草地
        landcover[4:8, 4:8] = 50                      # 建成区
        blocked = remining_zone.build_remining_zone(bsi, ndvi,
                                                    landcover=landcover)
        self.assertFalse(blocked.mask[4:8, 4:8].any())
        self.assertEqual(blocked.diagnostics["persistent_core_px"], 0)

        slope = np.zeros((20, 20))
        tpi = np.zeros((20, 20))
        flat = remining_zone.build_remining_zone(bsi, ndvi, slope_deg=slope,
                                                 tpi=tpi)
        self.assertEqual(flat.diagnostics["persistent_core_px"], 0)

        slope[4:8, 4:8] = 8.0
        hilly = remining_zone.build_remining_zone(bsi, ndvi, slope_deg=slope,
                                                  tpi=tpi)
        self.assertEqual(hilly.diagnostics["persistent_core_px"], 16)

    def test_disturbance_core_from_high_rmad(self):
        bsi, ndvi = _fit()
        bsi.resid_mad[10:12, 10:12] = 0.20
        bsi.beta[10:12, 10:12, 0] = 0.20
        ndvi.beta[10:12, 10:12, 4] = 0.02
        result = remining_zone.build_remining_zone(bsi, ndvi)
        self.assertGreaterEqual(result.diagnostics["disturbance_core_px"], 4)
        self.assertTrue(result.mask[10:12, 10:12].all())

    def test_merge_tracks_iou_dedup(self):
        primary = SimpleNamespace(geometry=box(0, 0, 100, 100), patch_id=0,
                                  dual_track_hit=False)
        duplicate = SimpleNamespace(geometry=box(10, 10, 110, 110), patch_id=0,
                                    dual_track_hit=False)
        separate = SimpleNamespace(geometry=box(500, 500, 600, 600), patch_id=0,
                                   dual_track_hit=False)
        merged, info = remining_zone.merge_tracks([primary], [duplicate, separate])
        self.assertEqual(len(merged), 2)
        self.assertTrue(primary.dual_track_hit)
        self.assertEqual(info["duplicates"], 1)
        self.assertEqual([p.patch_id for p in merged], [1, 2])

    def test_scene_bias_applies_to_delta_and_drop_gates(self):
        shape = (10, 10)
        ones = np.ones(shape, dtype=bool)
        zeros = np.zeros(shape, dtype="float64")
        idx_now = {"bsi": np.full(shape, 0.30), "ndvi": np.full(shape, 0.30),
                   "mndwi": zeros, "ndbi": zeros, "iron": zeros, "valid": ones}
        idx_base = {"bsi": np.full(shape, 0.10), "ndvi": np.full(shape, 0.50),
                    "valid": ones}
        thr = Thresholds(delta_bsi=0.15, ndvi_drop=0.15, bsi_abs=0.10,
                         z=0.0, min_area_m2=0.0, max_mndwi=1.0)
        transform = Affine(20, 0, 500000, 0, -20, 4100000)
        z = np.full(shape, 5.0)
        self.assertTrue(anomalies.detect_patches(
            idx_now, idx_base, transform, "EPSG:32651", thr, z_override=z))
        # 整景偏移 0.10/0.15 扣除后，delta/drop 均低于阈值。
        self.assertEqual(anomalies.detect_patches(
            idx_now, idx_base, transform, "EPSG:32651", thr, z_override=z,
            delta_bias=0.10, drop_bias=0.15), [])


if __name__ == "__main__":
    unittest.main()