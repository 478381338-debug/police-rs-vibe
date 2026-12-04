"""Stage 2 评测脚本回归：A_control 下降、冗余压缩、KNOWN_SITES Top-K 召回。"""
from __future__ import annotations

import unittest

from scripts.yantai_stage2_eval import KNOWN_SITES, evaluate


def _item(event_id: str, lon: float, lat: float, area_ha: float,
          score: float, domain: str = "mining") -> dict:
    return {
        "id": event_id,
        "center_lonlat": [lon, lat],
        "area_ha": area_ha,
        "rule_score": score,
        "domain": domain,
        "quality": {"detector": "harmonic_baseline"},
    }


def _farmland(index: int) -> dict:
    return _item(f"F-{index}", 120.09 + index * 0.001, 37.43, 1.0, 1.0)


def _mine(index: int) -> dict:
    return _item(f"M-{index}", 120.25 + index * 0.001, 37.15, 2.0, 5.0)


class Stage2EvalTest(unittest.TestCase):
    def test_metrics_and_known_site_recall(self):
        baseline = [_farmland(index) for index in range(10)]
        baseline += [_mine(index) for index in range(20)]
        harmonic = [_farmland(index) for index in range(4)]
        harmonic += [_mine(index) for index in range(4)]
        # 三个已知矿点各放一个高分候选，且用一个高分河道候选验证被过滤。
        for site in KNOWN_SITES:
            harmonic.append(_item(f"K-{site['id']}", site["lon"], site["lat"],
                                  1.0, 100.0))
        harmonic.append(_item("RIV-1", 120.50, 37.60, 99.0, 999.0, domain="river"))

        report = evaluate(baseline, harmonic, k=10, radius_m=500.0)
        checks = report["checks"]
        self.assertAlmostEqual(
            checks["a_control_reduction_50_70pct"]["value"]["area"], 0.6)
        self.assertTrue(checks["a_control_reduction_50_70pct"]["pass"])
        self.assertAlmostEqual(
            checks["nrt_redundancy_ge_60pct"]["value"]["area"], 0.725)
        self.assertTrue(checks["nrt_redundancy_ge_60pct"]["pass"])
        self.assertEqual(
            checks["known_sites_topk_recall_100pct"]["value"]["recalled"], 3)
        self.assertTrue(checks["known_sites_topk_recall_100pct"]["pass"])
        self.assertNotIn("RIV-1", checks["known_sites_topk_recall_100pct"]["value"]["top_ids"])

    def test_zero_baseline_control_is_not_a_false_pass(self):
        baseline = [_mine(index) for index in range(5)]
        harmonic = [_mine(index) for index in range(5)]
        report = evaluate(baseline, harmonic, k=10, radius_m=500.0)
        check = report["checks"]["a_control_reduction_50_70pct"]
        self.assertIsNone(check["value"]["area"])
        self.assertFalse(check["pass"])


if __name__ == "__main__":
    unittest.main()