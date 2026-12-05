"""反射率口径与指数物理边界回归（合成数据，不访问网络）。"""
from __future__ import annotations

import unittest

import numpy as np

from mining_watch import fetch, indices, multisource


def _bands(**overrides):
    base = {
        "blue": np.full((4, 5), 0.05, dtype="float32"),
        "green": np.full((4, 5), 0.08, dtype="float32"),
        "red": np.full((4, 5), 0.10, dtype="float32"),
        "nir": np.full((4, 5), 0.30, dtype="float32"),
        "swir16": np.full((4, 5), 0.20, dtype="float32"),
        "swir22": np.full((4, 5), 0.12, dtype="float32"),
        "scl": np.full((4, 5), 5, dtype="int16"),
    }
    base.update(overrides)
    return base


class ReflectancePhysicsTest(unittest.TestCase):
    def test_earthsearch_offset_applied_is_not_subtracted_twice(self):
        item = fetch.attach_scale_metadata({"properties": {
            "earthsearch:boa_offset_applied": True,
            "s2:processing_baseline": "05.11",
        }})
        props = item["properties"]
        self.assertEqual(props["_scale_mode"], "scale_only")
        self.assertEqual(float(props["_boa_add_offset"]), 0.0)
        raw = np.array([[705.0, 1086.0, 3876.0, 2939.0]], dtype="float32")
        out = fetch._apply_reflectance_scale(raw.copy(), item)
        np.testing.assert_allclose(out, raw * 0.0001, rtol=1e-6, atol=1e-7)
        self.assertTrue(np.all(out >= 0))

    def test_cdse_raw_dn_still_applies_offset(self):
        item = fetch.attach_scale_metadata({"properties": {
            "s2:processing_baseline": "05.11"}})
        self.assertEqual(item["properties"]["_scale_mode"], "boa_offset")
        raw = np.array([[1500.0, 5000.0]], dtype="float32")
        out = fetch._apply_reflectance_scale(raw.copy(), item)
        np.testing.assert_allclose(out, (raw - 1000.0) * 0.0001,
                                   rtol=1e-5, atol=1e-6)

    def test_sanitize_reflectance_bounds(self):
        raw = np.array([[-1.0, -0.01, 0.2, 1.5, np.nan]], dtype="float32")
        out = multisource.sanitize_reflectance(raw).ravel()
        self.assertTrue(np.isnan(out[0]))
        np.testing.assert_allclose(out[1:4], [0.0, 0.2, 1.0], atol=1e-6)
        self.assertTrue(np.isnan(out[4]))

    def test_indices_stay_physical_under_negative_reflectance(self):
        # 旧口径下蓝/红可到 -0.03，分母正负抵消，BSI 会到几百。
        shape = (1, 4)
        bands = _bands(
            blue=np.array([[-0.03, -0.05, 0.0, 0.05]], dtype="float32"),
            green=np.full(shape, 0.08, dtype="float32"),
            red=np.array([[-0.02, 0.0, 0.01, 0.10]], dtype="float32"),
            nir=np.full(shape, 0.30, dtype="float32"),
            swir16=np.full(shape, 0.20, dtype="float32"),
        )
        for fn in (indices.bsi, indices.ndvi, indices.ndbi, indices.mndwi):
            out = fn(bands)
            finite = out[np.isfinite(out)]
            self.assertTrue(np.all(np.abs(finite) <= 1.0), (fn.__name__, out))
        # 反射率均为 0 的像元分母为 0，必须 NaN 而不是 0/0 噪声。
        zero = _bands(blue=np.zeros((1, 1), "float32"),
                      red=np.zeros((1, 1), "float32"),
                      nir=np.zeros((1, 1), "float32"),
                      swir16=np.zeros((1, 1), "float32"))
        self.assertTrue(np.isnan(indices.bsi(zero)[0, 0]))
        self.assertTrue(np.isnan(indices.ndvi(zero)[0, 0]))

    def test_valid_mask_land_excludes_water_and_shadow(self):
        scl = np.array([2, 4, 5, 6, 7, 8, 0], dtype="int16")
        land = indices.valid_mask(scl, channel="land")
        river = indices.valid_mask(scl, channel="river")
        self.assertEqual(land.tolist(), [False, True, True, False, True, False, False])
        self.assertEqual(river.tolist(), [False, True, True, True, True, False, False])

    def test_land_denominator_ignores_water(self):
        from mining_watch import landcover

        valid = np.ones((2, 2), dtype=bool)
        lc = np.array([[landcover.CROPLAND, landcover.WATER],
                       [landcover.BARE, landcover.WATER]], dtype="uint8")
        stats = landcover.valid_ratio_land(
            valid, [120.0, 37.0, 120.01, 37.01], None, lc=lc)
        self.assertAlmostEqual(stats["valid_ratio"], 1.0)
        self.assertAlmostEqual(stats["valid_ratio_all"], 1.0)
        self.assertAlmostEqual(stats["land_fraction"], 0.5)
        self.assertEqual(stats["denominator"], "land")

        half = valid.copy()
        half[0, 0] = False
        stats = landcover.valid_ratio_land(
            half, [120.0, 37.0, 120.01, 37.01], None, lc=lc)
        self.assertAlmostEqual(stats["valid_ratio"], 0.5)
        self.assertAlmostEqual(stats["valid_ratio_all"], 0.75)


if __name__ == "__main__":
    unittest.main()