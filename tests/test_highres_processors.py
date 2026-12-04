"""高分专用算子回归测试（合成影像）。"""
from __future__ import annotations

import unittest

import numpy as np
from scipy import ndimage as ndi

from mining_watch import highres_processors as hp


class HighResProcessorsTest(unittest.TestCase):
    def test_orb_registration_recovers_known_shift(self):
        rng = np.random.default_rng(2)
        ref = ndi.gaussian_filter(rng.normal(size=(320, 320)), 1.0)
        target = ndi.shift(ref, shift=(3.0, -2.0), order=1)
        report = hp.orb_registration_error(ref, target)
        if not report.get("available"):
            self.skipTest("opencv 不可用")
        self.assertIsNotNone(report.get("error_px"), report)
        self.assertAlmostEqual(report["error_px"], np.hypot(3, 2), delta=1.0)
        self.assertGreaterEqual(report["inliers"], 8)

    def test_shadow_depth_from_solar_elevation(self):
        mask = np.zeros((60, 60), dtype=bool)
        mask[20:30, 10:50] = True     # 40 px 长阴影
        out = hp.shadow_depth_from_mask(mask, solar_elevation_deg=45.0,
                                        pixel_size_m=0.8)
        self.assertEqual(out["shadow_components"], 1)
        self.assertAlmostEqual(out["max_depth_m"], 32.0, delta=1.0)

    def test_frangi_highlights_linear_road(self):
        img = np.zeros((80, 80))
        img[38:42, 10:70] = 1.0
        mask = hp.frangi_road_mask(img, sigmas=(1.0, 2.0), threshold=0.01)
        self.assertTrue(mask[38:42, 10:70].any())
        self.assertFalse(mask[5:10, 5:10].any())

    def test_preannotate_finds_bright_target(self):
        img = np.zeros((96, 96))
        img[40:56, 40:56] = 1.0
        boxes = hp.preannotate_targets(img, window=16, stride=8, z_thresh=2.0)
        self.assertTrue(boxes)
        x0, y0, x1, y1 = boxes[0]["bbox"]
        self.assertTrue(x0 < 56 and x1 > 40 and y0 < 56 and y1 > 40, boxes[0])

    def test_hpf_injects_pan_detail(self):
        ms = np.full((3, 32, 32), 0.3)
        pan = np.full((32, 32), 0.3)
        pan[10:20, 10:20] = 0.8
        out = hp.hpf_pansharpen(pan, ms, sigma=1.0)
        self.assertEqual(out.shape, ms.shape)
        self.assertGreater(float(out[:, 10:20, 10:20].std()),
                           float(ms[:, 10:20, 10:20].std()))


if __name__ == "__main__":
    unittest.main()