"""情景路由器测试：S1/S2/S3/S5/S6/S7 自动分流。"""
from __future__ import annotations

import unittest

from mining_watch import evidence, scenario_router


class ScenarioRouterTest(unittest.TestCase):
    def test_river_forced_to_s5(self):
        route = scenario_router.route({"channel": "river", "layer": "river_candidate"})
        self.assertEqual(route.primary, "S5")
        self.assertEqual(route.confidence, "delegated")
        self.assertIn("S3", route.secondary)

    def test_underground_to_s2(self):
        route = scenario_router.route({"aoi_type": "underground", "delta_bsi": 0.02})
        self.assertEqual(route.primary, "S2")
        self.assertEqual(route.detection["ndvi_drop"], 0.05)

    def test_insar_funnel_with_weak_optical_to_s2(self):
        route = scenario_router.route({
            "insar_funnel_contrast_mm_yr": -18.0,
            "delta_bsi": None,
        })
        self.assertEqual(route.primary, "S2")

    def test_remining_and_reexploitation_to_s7(self):
        self.assertEqual(scenario_router.route({"aoi_type": "remining"}).primary, "S7")
        route = scenario_router.route({"reexploitation": True, "hist_bare_years": 6})
        self.assertEqual(route.primary, "S7")
        self.assertIn("解除 ndvi_drop", route.rationale)

    def test_near_known_expansion_to_s7(self):
        route = scenario_router.route({
            "near_known": True, "distance_known_m": 180.0,
            "hist_bare_years": 1,
        })
        self.assertEqual(route.primary, "S7")

    def test_tailings_to_s6(self):
        route = scenario_router.route({"tpi": 3.5, "s1_texture_std_db": 5.2})
        self.assertEqual(route.primary, "S6")
        self.assertEqual(route.secondary, ["S1"])

    def test_built_structure_to_s3(self):
        route = scenario_router.route({
            "rectangularity": 0.82, "NDBI": 0.18, "s1_vv_db": -6.0,
        })
        self.assertEqual(route.primary, "S3")

    def test_default_open_pit_to_s1(self):
        route = scenario_router.route({"aoi_type": "open_pit"})
        self.assertEqual(route.primary, "S1")
        self.assertEqual(route.detection["delta_bsi"], 0.10)

    def test_evidence_derivation_uses_router(self):
        raw = evidence.derive_candidate_factors({
            "layer": "mine_candidate",
            "aoi_type": "underground",
            "delta_bsi": 0.03,
        }, as_of="2026-12-01")
        self.assertEqual(raw["scenario"]["primary"], "S2")
        self.assertTrue(raw["scenario"]["rationale"])


if __name__ == "__main__":
    unittest.main()