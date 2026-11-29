"""降雨窗口口径测试：不足 7 天不填补、不冒充 7 天。"""
from __future__ import annotations

import unittest

from app import current_risk, scenario

CTX = {
    "temperature": 25.0,
    "humidity": 40.0,
    "wind": 12.0,
    "precipitation": 0.0,
    "soil_moisture": 0.15,
    "slope_deg": 20.0,
    "elev_m": 1500.0,
    "ndvi": 0.4,
    "dist_road_km": 5.0,
    "hist_count": 0.0,
}


def _daily(days: int, precip: float = 10.0) -> dict:
    return {
        "time": [f"2026-11-{17 + i:02d}" for i in range(days)],
        "precipitation_sum": [precip] * days,
    }


class RainWindowTests(unittest.TestCase):
    def test_zero_days(self):
        w = current_risk.rain_window({})
        self.assertEqual(w["rain_window_days_available"], 0)
        self.assertIsNone(w["rain_3d"])
        self.assertIsNone(w["rain_7d"])
        self.assertEqual(w["rain_window_status"], "insufficient")

    def test_two_days_not_promoted(self):
        w = current_risk.rain_window(_daily(2, 10.0))
        self.assertEqual(w["rain_window_days_available"], 2)
        self.assertIsNone(w["rain_3d"])
        self.assertIsNone(w["rain_7d"])
        self.assertEqual(w["rain_window_status"], "insufficient")

    def test_three_days_only_3d(self):
        w = current_risk.rain_window(_daily(3, 10.0))
        self.assertEqual(w["rain_window_days_available"], 3)
        self.assertAlmostEqual(w["rain_3d"], 30.0)
        self.assertIsNone(w["rain_7d"])
        self.assertEqual(w["rain_window_status"], "only_3d")

    def test_seven_days_both(self):
        w = current_risk.rain_window(_daily(7, 10.0))
        self.assertEqual(w["rain_window_days_available"], 7)
        self.assertAlmostEqual(w["rain_3d"], 30.0)
        self.assertAlmostEqual(w["rain_7d"], 70.0)
        self.assertEqual(w["rain_window_status"], "ok_7d")

    def test_missing_values_are_skipped(self):
        w = current_risk.rain_window({
            "time": ["2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20"],
            "precipitation_sum": [1.0, None, 2.0, 3.0],
        })
        self.assertEqual(w["rain_window_days_available"], 3)
        self.assertAlmostEqual(w["rain_3d"], 6.0)


class ScoringWindowTests(unittest.TestCase):
    def test_missing_rain7_drops_factor_and_renormalizes(self):
        ctx = dict(CTX, rain_3d=10.0, rain_7d=None,
                   rain_3d_available=True, rain_7d_available=False)
        res = scenario._score("drought_risk", ctx)
        keys = {f["key"] for f in res["factors"]}
        self.assertNotIn("rain7", keys)
        self.assertIn("rain3", keys)
        self.assertAlmostEqual(sum(f["weight"] for f in res["factors"]), 1.0, places=2)
        self.assertFalse(res["rain_7d_available"])

    def test_missing_rain3_does_not_treat_as_zero_mm(self):
        ctx = dict(CTX, rain_3d=None, rain_7d=70.0,
                   rain_3d_available=False, rain_7d_available=True)
        res = scenario._score("flood_risk", ctx)
        keys = {f["key"] for f in res["factors"]}
        self.assertNotIn("rain3", keys)
        # 短时雨强不能被 0 mm 的 3 天窗口稀释
        intensity = next(f for f in res["factors"] if f["key"] == "intensity")
        self.assertAlmostEqual(intensity["value"], 0.0)


if __name__ == "__main__":
    unittest.main()