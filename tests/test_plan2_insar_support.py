"""方案 2 回归：短基线/低空间支撑 InSAR 不得拿 F10 满分。"""
from __future__ import annotations

import unittest

import numpy as np

from mining_watch import factor_mapper, multisource


class InSarSupportTests(unittest.TestCase):
    def test_one_pixel_96_days_caps_strength(self):
        strength, note = multisource.strength_from_velocity(
            61.4, 0.95, valid_pixel_count=1, span_days=96)
        self.assertEqual(strength, 0.33)
        self.assertIn("low_spatial_support", note)
        self.assertIn("非年垂直沉降", note)

    def test_many_pixels_long_span_keeps_full_score(self):
        strength, _ = multisource.strength_from_velocity(
            61.4, 0.95, valid_pixel_count=500, span_days=365)
        self.assertEqual(strength, 1.0)

    def test_factor_mapper_caps_f10_and_d1(self):
        factors = []
        quality = {}
        factor_mapper._f10_insar({
            "insar": {
                "coherence": 0.95, "strength": 1.0, "vel_mm_yr": 61.4,
                "valid_pixel_count": 1, "span_days": 96,
                "low_spatial_support": True,
                "d1_funnel_contrast_mm_yr": -20.0,
                "d2_ccd": True,
            },
        }, factors, quality)
        self.assertEqual(quality["insar"]["status"], "low_spatial_support")
        by_id = {item["id"]: item for item in factors}
        self.assertLessEqual(by_id["F10_disp"]["strength"], 0.33)
        self.assertLessEqual(by_id["F10_ccd"]["strength"], 0.33)

    def test_factor_mapper_caps_plain_f10(self):
        factors = []
        quality = {}
        factor_mapper._f10_insar({
            "insar": {
                "coherence": 0.95, "strength": 1.0, "vel_mm_yr": 61.4,
                "valid_pixel_count": 1, "span_days": 96,
                "low_spatial_support": True,
            },
        }, factors, quality)
        by_id = {item["id"]: item for item in factors}
        self.assertLessEqual(by_id["F10"]["strength"], 0.33)


if __name__ == "__main__":
    unittest.main()