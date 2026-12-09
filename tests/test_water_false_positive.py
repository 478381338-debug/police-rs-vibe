"""水库/水面误报治理专项回归：N06 水体负因子与标签分流。

对应《水库/水面误报为“露天采矿/堆场”系统治理方案》验收清单：
  1) 实测水库 → N06=1.0、water_observation、priority=Q、标签转水体/消落带；
  2) 旧版 L2 兼容兜底（无 dw_water_p50）→ N06=1.0、priority=Q；
  3) 丘陵矿坑积水（slope>=8°）→ N06 封顶 0.33，不否决采矿线索；
  4) 河道候选 → 不触发 N06，河道逻辑零改动。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import evidence, factor_mapper  # noqa: E402

from scripts import yantai_merge_multisource as merge  # noqa: E402


def _props(**overrides) -> dict:
    base = {
        "layer": "mine_candidate",
        "channel": "land",
        "area_ha": 1.12,
        "delta_bsi": 0.20,
        "observed_at": "2026-12-06",
        "dw_crops_p50": 0.05,
        "dw_bare_p50": 0.04,
        "dw_trees_p50": 0.03,
        "dw_built_p50": 0.02,
    }
    base.update(overrides)
    return base


def _n06(props: dict) -> list[dict]:
    mapped = factor_mapper.map_candidate_factors(props)
    return [item for item in mapped["negatives"] if item["id"] == "N06"]


class WaterFalsePositiveTest(unittest.TestCase):
    def test_measured_reservoir_turns_water_observation(self):
        props = _props(dw_water_p50=0.80, slope_deg=0.0, tpi=-1.98)
        n06 = _n06(props)
        self.assertEqual(len(n06), 1)
        self.assertEqual(n06[0]["strength"], 1.0)

        result = evidence.score_candidate(props, as_of="2026-12-06")
        corr = result["corroboration"]
        self.assertTrue(corr["water_observation"])
        self.assertEqual(corr["priority"], "Q")
        self.assertEqual(corr["evidence_tier"], "D")

        event, _inputs = merge._event_from_candidate(
            {"id": "GEE-L-laizhou-test0001", **props},
            insar=None, viirs=None, hr=None, platform_runs={},
            as_of="2026-12-06", config=evidence.load_config(), layers=None)
        self.assertEqual(event["domain_label"], "水体/消落带（待排除）")
        self.assertEqual(event["activity_status"], "非采掘变化（水体/库区波动）")
        self.assertFalse(merge._should_sync(event))

    def test_legacy_l2_residual_fallback(self):
        props = _props(dw_crops_p50=0.050, dw_bare_p50=0.040,
                       dw_trees_p50=0.030, dw_built_p50=0.022,
                       slope_deg=0.0, tpi=-1.98)
        self.assertNotIn("dw_water_p50", props)
        n06 = _n06(props)
        self.assertEqual(len(n06), 1)
        self.assertEqual(n06[0]["strength"], 1.0)
        self.assertIn("旧版 L2", n06[0]["note"])

        result = evidence.score_candidate(props, as_of="2026-12-06")
        self.assertTrue(result["corroboration"]["water_observation"])
        self.assertEqual(result["corroboration"]["priority"], "Q")

    def test_hillslope_pit_water_capped_not_rejected(self):
        props = _props(dw_water_p50=0.30, slope_deg=14.0, tpi=3.0)
        n06 = _n06(props)
        self.assertEqual(len(n06), 1)
        self.assertEqual(n06[0]["strength"], 0.33)
        result = evidence.score_candidate(props, as_of="2026-12-06")
        corr = result["corroboration"]
        self.assertFalse(corr["water_observation"])
        self.assertNotEqual(corr["priority"], "Q")

    def test_river_channel_never_triggers_n06(self):
        props = _props(channel="river", layer="river_candidate",
                       dw_water_p50=0.85, dw_water_max=0.95,
                       dw_base_water_p50=0.80, slope_deg=0.0, tpi=-1.0)
        self.assertEqual(_n06(props), [])


if __name__ == "__main__":
    unittest.main()