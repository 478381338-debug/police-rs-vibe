"""方案 1 回归：走廊不回退、ID 唯一、光谱守卫、河道标签映射。"""
from __future__ import annotations

import unittest
from types import SimpleNamespace

import numpy as np
from pyproj import Transformer
from rasterio.transform import from_origin

from app import yantai_nrt
from mining_watch import indices, quality_gates, river_models


def _aoi(key: str = "wulonghe", name: str = "五龙河河道",
         bbox: tuple = (120.55, 36.85, 120.85, 37.05)):
    return SimpleNamespace(key=key, name=name, bbox=bbox)


def _grid_for(bbox: tuple, res: float = 100.0):
    transformer = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
    xs, ys = [], []
    for lon, lat in ((bbox[0], bbox[1]), (bbox[2], bbox[3])):
        x, y = transformer.transform(lon, lat)
        xs.append(x)
        ys.append(y)
    width = max(1, int((max(xs) - min(xs)) / res))
    height = max(1, int((max(ys) - min(ys)) / res))
    return from_origin(min(xs), max(ys), res, res), (height, width)


class CorridorTests(unittest.TestCase):
    def test_static_wulonghe_line_generates_corridor(self):
        transform, shape = _grid_for(_aoi().bbox)
        mask, source, line = yantai_nrt._corridor_for_aoi(
            _aoi(), shape, transform, "EPSG:32651")
        self.assertEqual(source, "river_line")
        self.assertGreaterEqual(int(mask.sum()), 100)
        self.assertIsNotNone(line)
        self.assertEqual(line["id"], "R-五龙河")

    def test_missing_line_returns_explicit_gap_not_bbox(self):
        transform, shape = _grid_for(_aoi().bbox)
        original = yantai_nrt._river_line_items
        yantai_nrt._river_line_items = lambda: [{
            "id": "R-TEST", "name": "测试河",
            "line_lonlat": [[0.0, 0.0], [0.1, 0.1]],
            "aois": ["wulonghe"], "source": "test",
        }]
        try:
            mask, source, _ = yantai_nrt._corridor_for_aoi(
                _aoi(), shape, transform, "EPSG:32651")
        finally:
            yantai_nrt._river_line_items = original
        self.assertEqual(source, "gap_no_corridor")
        self.assertEqual(int(mask.sum()), 0)
        self.assertNotEqual(source, "aoi_bbox")


class IdAndSpectralTests(unittest.TestCase):
    def _inputs(self, segment: str):
        from tests.test_river_models import _inputs

        return _inputs(segment_id=segment)

    def test_ids_unique_across_segments(self):
        ids: list[str] = []
        for segment in ("wulonghe", "dagujiahe"):
            result = river_models.analyze_river_models(self._inputs(segment))
            mine = [f["properties"]["id"] for f in result["candidates"]]
            self.assertTrue(all(segment.upper() in item for item in mine))
            ids.extend(mine)
        self.assertEqual(len(ids), len(set(ids)))

    def test_candidate_rejects_out_of_range_metric(self):
        with self.assertRaises(ValueError):
            river_models._candidate(
                target="sand", subtype="A1_beach_sand",
                comp={"mask": np.ones((5, 5), bool), "area_px": 25,
                      "geometry": None, "compactness": 1.0, "elongation": 1.0},
                transform=from_origin(0, 100, 10, 10), crs="EPSG:32651",
                observed_at="2026-12-03",
                metrics={"delta_ndvi": 6.4952, "delta_bsi": 0.1},
                evidence={"opt": 1.0}, gating={}, quality={}, compliance={},
                caveat="", cfg=river_models.RiverModelConfig(),
            )

    def test_health_gate_blocks_bbox_and_out_of_range(self):
        ok, reasons = quality_gates.feature_health(
            {"corridor_source": "aoi_bbox", "metrics": {"delta_ndvi": 6.5}})
        self.assertFalse(ok)
        self.assertIn("degraded_corridor_aoi_bbox", reasons)
        self.assertIn("spectral_out_of_range_delta_ndvi", reasons)
        ok, _ = quality_gates.feature_health(
            {"corridor_source": "river_line", "metrics": {"delta_ndvi": -1.2}})
        self.assertTrue(ok)


class ReflectanceAndLabelTests(unittest.TestCase):
    def test_sanitize_reflectance_clips_negative(self):
        bands = {"red": np.array([-0.2, 0.1, 2.0], "float32"),
                 "scl": np.array([4, 6, 9], "float32")}
        out = indices.sanitize_reflectance(bands)
        np.testing.assert_allclose(out["red"], [0.0, 0.1, 1.5])
        np.testing.assert_allclose(out["scl"], bands["scl"])

    def test_river_target_labels_are_not_collapsed(self):
        from scripts.yantai_merge_multisource import RIVER_TARGET_LABELS

        self.assertEqual(RIVER_TARGET_LABELS["sand"], "河道采砂")
        self.assertEqual(RIVER_TARGET_LABELS["encroach"], "河道侵占")
        self.assertEqual(RIVER_TARGET_LABELS["water_anomaly"],
                         "水体扰动/水色异常")
        self.assertEqual(len(set(RIVER_TARGET_LABELS.values())), 3)


if __name__ == "__main__":
    unittest.main()