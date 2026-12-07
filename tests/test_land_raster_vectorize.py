"""陆地栅格矢量化：valid_dates_count 独立读取与面积口径回归。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from datetime import date, timedelta

import numpy as np
import rasterio
from rasterio.transform import Affine

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import gee_land_raster_to_candidates as vec  # noqa: E402


def _write_raster(path: Path, bands: list[np.ndarray], descriptions: list[str]) -> None:
    height, width = bands[0].shape
    profile = {
        "driver": "GTiff", "height": height, "width": width, "count": len(bands),
        "dtype": "float32", "crs": "EPSG:32651",
        "transform": Affine(20, 0, 500000, 0, -20, 4100000),
        "nodata": np.nan,
    }
    with rasterio.open(path, "w", **profile) as dst:
        for index, data in enumerate(bands, start=1):
            dst.write(data.astype("float32"), index)
            dst.set_band_description(index, descriptions[index - 1])


def _base_bands(h: int = 20, w: int = 20) -> list[np.ndarray]:
    alarm = np.zeros((h, w), dtype="float64")
    span = np.zeros((h, w), dtype="float64")
    r_bsi = np.zeros((h, w), dtype="float64")
    d_ndvi = np.zeros((h, w), dtype="float64")
    bsi = np.zeros((h, w), dtype="float64")
    ndvi = np.zeros((h, w), dtype="float64")
    mndwi = np.zeros((h, w), dtype="float64")
    ndti = np.zeros((h, w), dtype="float64")
    iron = np.zeros((h, w), dtype="float64")
    return [alarm, span, r_bsi, d_ndvi, bsi, ndvi, mndwi, ndti, iron]


def _activate_block(bands: list[np.ndarray], sl: tuple[slice, slice]) -> None:
    alarm, span, r_bsi, d_ndvi, bsi, ndvi, mndwi, _ndti, _iron = bands
    alarm[sl] = 5
    span[sl] = 120
    r_bsi[sl] = 0.25
    d_ndvi[sl] = -0.20
    bsi[sl] = 0.45
    ndvi[sl] = 0.10
    mndwi[sl] = -0.20


LEGACY = ["alarm_scenes", "span_days", "r_bsi", "d_ndvi", "BSI",
          "NDVI", "MNDWI", "NDTI", "IRON"]


class LandRasterVectorizeTest(unittest.TestCase):
    def test_valid_dates_count_read_from_band_not_alarm(self):
        bands = _base_bands()
        sl = (slice(4, 8), slice(4, 8))  # 4x4 = 16 px >= MIN_PIXELS
        _activate_block(bands, sl)
        valid = np.zeros((20, 20), dtype="float64")
        valid[sl] = 11.0
        baseline = np.zeros((20, 20), dtype="float64")
        bands += [valid, baseline]
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "20261206_land_raster_test.tif"
            _write_raster(src, bands, LEGACY + ["valid_dates_count", "baseline_ndvi"])
            result = vec.convert_raster(src, out_dir=Path(tmp),
                                        observed_at="2026-12-06")
            features = json.loads(
                Path(result["out"]).read_text(encoding="utf-8"))["features"]
        self.assertEqual(result["candidates"], 1)
        props = features[0]["properties"]
        self.assertEqual(props["alarm_scenes"], 5)
        self.assertEqual(props["valid_dates_count"], 11)
        self.assertEqual(props["valid_dates_count_status"], "ok")
        self.assertGreaterEqual(props["valid_dates_count"], props["alarm_scenes"])
        self.assertEqual(props["valid_dates_count_min"], 11)
        self.assertEqual(props["area_m2_closed"], None)
        self.assertEqual(props["closing_gain_m2"], 0.0)
        self.assertEqual(props["area_m2_raw"], props["area_m2_utm32651"])
        if vec.THR.get("target_start_mode") == "rolling":
            expected_start = (
                date(2026, 12, 6)
                - timedelta(days=int(vec.THR["window_days"]))).isoformat()
        else:
            expected_start = vec.THR["target_start"]
        self.assertEqual(props["window_start"], expected_start)
        self.assertEqual(props["window_days"], vec.THR["window_days"])
        self.assertEqual(props["baseline_at"], vec.THR["baseline_start"])

    def test_legacy_9_band_raster_marks_gap_instead_of_alarm(self):
        bands = _base_bands()
        _activate_block(bands, (slice(4, 8), slice(4, 8)))
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "20261203_land_raster_legacy.tif"
            _write_raster(src, bands, LEGACY)
            result = vec.convert_raster(src, out_dir=Path(tmp),
                                        observed_at="2026-12-03")
            features = json.loads(
                Path(result["out"]).read_text(encoding="utf-8"))["features"]
        props = features[0]["properties"]
        self.assertIsNone(props["valid_dates_count"])
        self.assertEqual(props["valid_dates_count_status"],
                         "missing_band_legacy_export")
        self.assertEqual(props["alarm_scenes"], 5)

    def test_min_pixels_and_area_gate_consistent(self):
        """低于 12 px / 4800 m² 的斑块必须被剔除，不能靠面积门限放宽。"""
        bands = _base_bands()
        _activate_block(bands, (slice(4, 7), slice(4, 7)))  # 3x3 = 9 px = 3600 m2
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "20261203_land_raster_small.tif"
            _write_raster(src, bands, LEGACY)
            result = vec.convert_raster(src, out_dir=Path(tmp),
                                        observed_at="2026-12-03")
        self.assertEqual(result["candidates"], 0)

    def test_stable_spatial_id_is_repeatable(self):
        from shapely.geometry import Point

        point = Point(500123.0, 4100456.0)
        first, key_a = vec._stable_spatial_id("laizhou", point)
        second, key_b = vec._stable_spatial_id("laizhou", point)
        near, _ = vec._stable_spatial_id("laizhou", Point(500121.0, 4100454.0))
        far, _ = vec._stable_spatial_id("laizhou", Point(500300.0, 4100600.0))
        self.assertEqual(first, second)
        self.assertEqual(key_a, key_b)
        self.assertEqual(first, near, "50 m 量化内同一斑块 ID 不变")
        self.assertNotEqual(first, far)
        self.assertTrue(first.startswith("GEE-L-laizhou-"))

    def test_history_bands_drive_disturbance_class(self):
        """13 波段导出：hist_bare_years/first_bare_year 必须落到候选属性。"""
        bands = _base_bands()
        block_new = (slice(2, 6), slice(2, 6))
        block_old = (slice(14, 18), slice(14, 18))
        _activate_block(bands, block_new)
        _activate_block(bands, block_old)
        valid = np.full((20, 20), 12.0, dtype="float64")
        baseline = np.full((20, 20), 0.35, dtype="float64")
        hist = np.zeros((20, 20), dtype="float64")
        hist[block_old] = 3.0
        first = np.full((20, 20), np.nan, dtype="float64")
        first[block_old] = 2022.0
        bands += [valid, baseline, hist, first]
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "20261207_land_raster_hist.tif"
            _write_raster(src, bands, LEGACY + ["valid_dates_count",
                                                "baseline_ndvi",
                                                "hist_bare_years",
                                                "first_bare_year"])
            result = vec.convert_raster(src, out_dir=Path(tmp),
                                        observed_at="2026-12-07")
            features = json.loads(
                Path(result["out"]).read_text(encoding="utf-8"))["features"]
        self.assertEqual(result["candidates"], 2)
        self.assertTrue(result["history_bands"])
        by_class = {f["properties"]["disturbance_class"]: f["properties"]
                    for f in features}
        self.assertIn("new_recent", by_class)
        self.assertIn("historical_persistent", by_class)
        old = by_class["historical_persistent"]
        self.assertEqual(old["hist_bare_years"], 3.0)
        self.assertEqual(old["first_bare_year"], 2022)
        self.assertEqual(old["history_status"], "ok")
        self.assertIsNone(by_class["new_recent"]["first_bare_year"])

    def test_observed_at_prefers_actual_and_keeps_planned_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)
            manifest = {
                "type": "FeatureCollection",
                "features": [{"type": "Feature", "properties": {
                    "target_start": "2025-01-01",
                    "target_end": "2026-12-31",
                    "baseline_start": "2022-01-01",
                    "baseline_end": "2024-12-31",
                }, "geometry": None}],
            }
            (src / "manifest_gee.geojson").write_text(
                json.dumps(manifest), encoding="utf-8")
            observed, planned = vec._resolve_observed_at(src, "2026-12-03")
            self.assertEqual(observed, "2026-12-03")
            self.assertEqual(planned, "2026-12-31")
            observed_auto, planned_auto = vec._resolve_observed_at(src, None)
            self.assertLess(observed_auto, planned_auto)
            self.assertEqual(planned_auto, "2026-12-31")


if __name__ == "__main__":
    unittest.main()