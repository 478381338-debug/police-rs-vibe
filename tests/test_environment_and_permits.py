"""L8 面重叠率/越界状态机 + 气候环境门控测试。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from mining_watch import climate, environment_gates, factor_mapper, layer_features


def _square(lon: float, lat: float, d: float) -> dict:
    return {"type": "Polygon", "coordinates": [[
        [lon - d, lat - d], [lon + d, lat - d], [lon + d, lat + d],
        [lon - d, lat + d], [lon - d, lat - d],
    ]]}


class PermitOverlapTest(unittest.TestCase):
    def _layers(self, tmp: Path, permit_geom: dict, valid_until: str = "2030-01-01"):
        l8 = tmp / "L8"
        l8.mkdir(parents=True, exist_ok=True)
        (l8 / "mining_permits.geojson").write_text(json.dumps({
            "type": "FeatureCollection",
            "features": [{"type": "Feature", "geometry": permit_geom,
                          "properties": {"name": "测试采矿权",
                                         "valid_until": valid_until}}],
        }), encoding="utf-8")
        return {"L8_permits_boundary": {"dir": str(l8)}}

    def test_partial_overlap_is_encroachment_not_compliant(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            layers = self._layers(tmp, _square(120.196, 37.2, 0.008))
            props = {"geometry": _square(120.20, 37.2, 0.008),
                     "observed_at": "2026-12-01"}
            out = layer_features._permit_match(props, layers)
        self.assertFalse(out["inside_permit"])
        self.assertGreater(out["overlap_ratio"], 0.05)
        self.assertLess(out["overlap_ratio"], 0.90)
        self.assertGreater(out["max_encroach_dist_m"], 20.0)
        self.assertIn("疑似越界", out["compliance_status"])

        mapped = factor_mapper.map_candidate_factors({"permit": out})
        ids = {f["id"] for f in mapped["factors"]}
        self.assertIn("F14", ids)
        self.assertFalse(any(n["id"] == "N03" for n in mapped["negatives"]),
                         "部分重叠/越界不得触发 N03 合法观察")

    def test_full_overlap_inside_permit(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            layers = self._layers(tmp, _square(120.20, 37.2, 0.03))
            props = {"geometry": _square(120.20, 37.2, 0.008),
                     "observed_at": "2026-12-01"}
            out = layer_features._permit_match(props, layers)
        self.assertTrue(out["inside_permit"])
        self.assertGreaterEqual(out["overlap_ratio"], 0.90)
        self.assertIn("许可界内", out["compliance_status"])

        mapped = factor_mapper.map_candidate_factors({"permit": out})
        self.assertTrue(any(n["id"] == "N03" for n in mapped["negatives"]))

    def test_expired_permit_triggers_f15_without_n03(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            layers = self._layers(tmp, _square(120.20, 37.2, 0.03),
                                  valid_until="2025-01-01")
            props = {"geometry": _square(120.20, 37.2, 0.008),
                     "observed_at": "2026-12-01"}
            out = layer_features._permit_match(props, layers)
        mapped = factor_mapper.map_candidate_factors(
            {"permit": out}, as_of="2026-12-01")
        ids = {f["id"] for f in mapped["factors"]}
        self.assertIn("F15", ids)
        self.assertFalse(any(n["id"] == "N03" for n in mapped["negatives"]))


class EnvironmentGateTest(unittest.TestCase):
    def _index(self):
        dates = ["2026-11-28", "2026-11-29", "2026-11-30",
                 "2026-12-01", "2026-12-02"]
        doc = {
            "daily": {
                "time": dates,
                "precipitation_sum": [0.0, 8.0, 12.0, 5.0, 0.0],
                "snowfall_sum": [0.0] * 5,
                "snow_depth_max": [0.0] * 5,
                "cloud_cover_mean": [20.0] * 5,
                "temperature_2m_mean": [8.0] * 5,
                "temperature_2m_min": [4.0] * 5,
                "temperature_2m_max": [12.0] * 5,
                "soil_moisture_0_to_7cm_mean": [0.40] * 5,
                "et0_fao_evapotranspiration": [1.0] * 5,
                "wind_speed_10m_max": [6.0] * 5,
            }
        }
        return climate.daily_index(climate.build_daily_features(doc))

    def test_sar_rain_and_river_wind_gates(self):
        with mock.patch.object(environment_gates, "climate_index",
                               return_value=self._index()):
            g = environment_gates.gates("dagujiahe", "2026-12-01")
            weather = environment_gates.river_weather("dagujiahe", "2026-12-01")
        self.assertTrue(g["available"])
        self.assertGreaterEqual(g["sar"]["rain_48h_mm"], 10.0)
        self.assertTrue(g["sar"]["deweight"])
        self.assertTrue(g["optical"]["wet_soil_bias"])
        self.assertGreaterEqual(weather["rain_7d_mm"], 20.0)
        self.assertAlmostEqual(weather["wind_ms"], 6.0)
        self.assertTrue(g["river"]["oil_window_valid"])


if __name__ == "__main__":
    unittest.main()