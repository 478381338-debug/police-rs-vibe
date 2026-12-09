"""陆地统计口径一致性回归：JSON 权威表 ↔ GEE JS ↔ Python 矢量化/导出。

对应《方案2》第 2 步与验收第 1–2 条：
  - `MIN_AREA_M2 == MIN_PIXELS * pixel_size_m^2`；
  - `code_editor_yantai_bundle.js` 的 TH 常量逐项等于 `config_land_thresholds.json`；
  - GEE 陆地栅格导出必须带 `valid_dates_count` 独立波段；
  - 本地矢量化脚本与 gee_common 不得保留第二份旧阈值。
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CONFIG = ROOT / "config_land_thresholds.json"
BUNDLE = ROOT / "scripts" / "gee" / "code_editor_yantai_bundle.js"

JS_TO_CONFIG = {
    "csCdf": "cs_cdf_min",
    "landScl": "land_scl",
    "riverScl": "river_scl",
    "landMndwiMax": "land_mndwi_max",
    "waterOccurrenceMax": "water_occurrence_max",
    "baselineWaterFracMax": "baseline_water_frac_max",
    "minValidLandScenes": "min_valid_land_scenes",
    "deltaBsiResidual": "r_bsi_min",
    "deltaNdvi": "d_ndvi_max",
    "bsiAbs": "bsi_min",
    "zBsi": "z_bsi_min",
    "minPixels": "min_pixels",
    "minAreaM2": "min_area_m2",
    "persistenceScenes": "alarm_min",
    "persistenceSpanDays": "span_min_days",
    "histBsiMin": "history_bsi_min",
}


def _parse_js_object(body: str) -> dict:
    body = re.sub(r"//.*", "", body)
    parsed = {}
    for line in body.splitlines():
        line = line.strip().rstrip(",")
        if not line:
            continue
        key, _, value = line.partition(":")
        parsed[key.strip()] = json.loads(value.strip())
    return parsed


def _js_thresholds() -> dict:
    text = BUNDLE.read_text(encoding="utf-8")
    match = re.search(r"var TH = \{(.*?)\n\};", text, re.S)
    if not match:
        raise AssertionError("未在 GEE 包中找到 var TH = {...} 常量块")
    return _parse_js_object(match.group(1))


class LandThresholdConsistencyTest(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads(CONFIG.read_text(encoding="utf-8"))

    def test_area_equals_pixels_times_pixel_area(self):
        expected = self.cfg["min_pixels"] * self.cfg["pixel_size_m"] ** 2
        self.assertAlmostEqual(self.cfg["min_area_m2"], expected, places=6)

    def test_js_constants_match_config_item_by_item(self):
        js = _js_thresholds()
        for js_key, cfg_key in JS_TO_CONFIG.items():
            self.assertIn(js_key, js, f"GEE 包缺少 TH.{js_key}")
            self.assertEqual(js[js_key], self.cfg[cfg_key],
                             f"TH.{js_key} 与 {cfg_key} 不一致")

    def test_js_has_no_hardcoded_land_thresholds(self):
        text = BUNDLE.read_text(encoding="utf-8")
        self.assertNotIn("r.gt(0.15)", text)
        self.assertNotIn("select('BSI').gt(0.30)", text)
        self.assertIn("TH.deltaBsiResidual", text)
        self.assertIn("TH.bsiAbs", text)
        self.assertIn("TH.persistenceScenes", text)
        self.assertIn("TH.landMndwiMax", text)

    def test_js_exports_valid_dates_count_band(self):
        text = BUNDLE.read_text(encoding="utf-8")
        self.assertIn("res.stats.select('valid_dates_count')", text,
                      "陆地栅格导出必须包含 valid_dates_count 独立波段")

    def test_js_baseline_window_matches_config(self):
        text = BUNDLE.read_text(encoding="utf-8")
        self.assertIn(f"var BASELINE_START = '{self.cfg['baseline_start']}'", text)
        self.assertIn(f"var BASELINE_END = '{self.cfg['baseline_end']}'", text)
        if f"var TARGET_START = '{self.cfg['target_start']}'" in text:
            return
        # 滚动短窗口径：TARGET_START 由 TARGET_END - WINDOW_DAYS 推导，不再写死 2025-01-01。
        self.assertIn("var TARGET_START = shiftDate(TARGET_END", text)
        self.assertRegex(text, r"var WINDOW_DAYS\s*=\s*(60|90)\s*;")

    def test_js_window_days_matches_config(self):
        text = BUNDLE.read_text(encoding="utf-8")
        self.assertRegex(
            text, rf"var WINDOW_DAYS\s*=\s*{self.cfg['window_days']}\s*;",
            "GEE 包 WINDOW_DAYS 必须等于 config window_days")
        self.assertIn("var TARGET_START = shiftDate(TARGET_END", text)

    def test_js_exports_history_bands(self):
        text = BUNDLE.read_text(encoding="utf-8")
        self.assertIn("hist.select('hist_bare_years')", text,
                      "陆地栅格必须导出 hist_bare_years")
        self.assertIn("hist.select('first_bare_year')", text,
                      "陆地栅格必须导出 first_bare_year")
        self.assertIn("var HIST_YEARS = [2022, 2023, 2024];", text)
        self.assertIn("TH.histBsiMin", text)

    def test_vectorizer_constants_match_config(self):
        from scripts import gee_land_raster_to_candidates as vec

        self.assertEqual(vec.MIN_PIXELS, self.cfg["min_pixels"])
        self.assertAlmostEqual(vec.MIN_AREA_M2, self.cfg["min_area_m2"], places=6)
        self.assertEqual(vec.R_BSI_MIN, self.cfg["r_bsi_min"])
        self.assertEqual(vec.BSI_MIN, self.cfg["bsi_min"])
        self.assertEqual(vec.D_NDVI_MAX, self.cfg["d_ndvi_max"])
        self.assertEqual(vec.ALARM_MIN, self.cfg["alarm_min"])
        self.assertEqual(vec.SPAN_MIN, self.cfg["span_min_days"])
        self.assertEqual(vec.CLOSING_KERNEL, self.cfg["closing_kernel"])
        self.assertEqual(vec.MIN_VALID_LAND_SCENES,
                         self.cfg["min_valid_land_scenes"])
        self.assertEqual(vec.BASE_WATER_FRAC_MAX,
                         self.cfg["baseline_water_frac_max"])

    def test_gee_common_thresholds_match_config(self):
        from scripts.gee import gee_common

        thresholds = gee_common.THRESHOLDS
        self.assertEqual(thresholds["cloud_score_cdf"], self.cfg["cs_cdf_min"])
        self.assertEqual(thresholds["land_scl"], self.cfg["land_scl"])
        self.assertEqual(thresholds["delta_bsi_residual"], self.cfg["r_bsi_min"])
        self.assertEqual(thresholds["delta_ndvi"], self.cfg["d_ndvi_max"])
        self.assertEqual(thresholds["bsi_abs"], self.cfg["bsi_min"])
        self.assertEqual(thresholds["z_bsi"], self.cfg["z_bsi_min"])
        self.assertEqual(thresholds["min_area_m2"], self.cfg["min_area_m2"])
        self.assertEqual(thresholds["persistence_scenes"], self.cfg["alarm_min"])
        self.assertEqual(thresholds["persistence_min_span_days"],
                         self.cfg["span_min_days"])
        self.assertEqual(thresholds["water_occurrence_max"],
                         self.cfg["water_occurrence_max"])
        self.assertEqual(thresholds["baseline_water_frac_max"],
                         self.cfg["baseline_water_frac_max"])
        self.assertEqual(thresholds["min_valid_land_scenes"],
                         self.cfg["min_valid_land_scenes"])

    def test_js_exports_water_mask_bands(self):
        text = BUNDLE.read_text(encoding="utf-8")
        self.assertIn("jrcWater", text)
        self.assertIn("res.stats.select('base_water_frac')", text,
                      "陆地栅格导出必须包含 base_water_frac 审计波段")
        self.assertIn("TH.minValidLandScenes", text)
        self.assertIn("TH.baselineWaterFracMax", text)


if __name__ == "__main__":
    unittest.main()