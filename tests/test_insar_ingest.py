"""C1 回归：CDSE InSAR 摄取脚本接入 D1 漏斗 / D2 失相干。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import numpy as np
from rasterio.transform import Affine

from scripts import yantai_cdse_insar_ingest as insar


class InsarDualWiringTest(unittest.TestCase):
    def test_sample_candidates_reports_d1_funnel(self):
        h = w = 80
        transform = Affine(20, 0, 500000, 0, -20, 4100000)
        yy, xx = np.mgrid[0:h, 0:w]
        # 背景为平面趋势；中心 20x20 像元叠加 -12 mm/yr 漏斗。
        velocity = (0.05 * xx - 0.04 * yy).astype("float32")
        velocity[30:50, 30:50] -= 12.0
        coherence = np.full((h, w), 0.65, dtype="float32")

        # 图斑与漏斗像元严格对齐（行/列 30..50），保证内环带主要为沉降区。
        x0, x1 = 500000 + 30 * 20, 500000 + 50 * 20
        y1, y0 = 4100000 - 30 * 20, 4100000 - 50 * 20
        geometry = {
            "type": "Polygon",
            "coordinates": [[[x0, y0], [x1, y0], [x1, y1],
                             [x0, y1], [x0, y0]]],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "candidates_land.geojson"
            path.write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [{"type": "Feature", "geometry": geometry,
                              "properties": {"id": "T-D1"}}],
            }), encoding="utf-8")
            items = insar._sample_candidates(
                path, velocity, coherence, transform,
                {"orbit_direction": "DESCENDING", "relative_orbit": 32,
                 "reference_date": "2025-01-01", "unit": "mm/yr"},
                ring_m=200.0)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertIsNotNone(item["f10_disp"])
        self.assertIsNone(item["f10_ccd"], "无 pre-event 相干时不得伪造 CCD")
        funnel = item["d1"]["funnel_contrast_mm_yr"]
        self.assertIsNotNone(funnel)
        self.assertLess(funnel, 0, "漏斗内残差应低于外环带")
        self.assertEqual(item["d2"]["status"], "stable")
        self.assertIsNone(item["d2"]["delta_gamma"])

    def test_sample_candidates_skips_no_coherent_pixels(self):
        """图斑内全为 NaN 相干时不应生成 coherence=null 的 F10 条目。"""
        h = w = 40
        transform = Affine(20, 0, 500000, 0, -20, 4100000)
        velocity = np.zeros((h, w), dtype="float32")
        coherence = np.full((h, w), np.nan, dtype="float32")
        x0, x1 = 500000 + 10 * 20, 500000 + 30 * 20
        y1, y0 = 4100000 - 10 * 20, 4100000 - 30 * 20
        geometry = {
            "type": "Polygon",
            "coordinates": [[[x0, y0], [x1, y0], [x1, y1],
                             [x0, y1], [x0, y0]]],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "candidates_land.geojson"
            path.write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [{"type": "Feature", "geometry": geometry,
                              "properties": {"id": "T-NOCOH"}}],
            }), encoding="utf-8")
            items = insar._sample_candidates(
                path, velocity, coherence, transform,
                {"orbit_direction": "ASCENDING", "relative_orbit": 171,
                 "reference_date": "2023-01-03", "unit": "mm"},
                ring_m=100.0)
        self.assertEqual(items, [])


if __name__ == "__main__":
    unittest.main()