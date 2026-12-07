"""河道多源合并：标签/情景/优先级必须按检测目标分化，不得整批坍缩。"""
from __future__ import annotations

import unittest
from collections import Counter

from mining_watch import river_models
from scripts.yantai_merge_multisource import fuse_candidates
from tests.test_river_models import _inputs


def _river_features(*segments: str) -> list[dict]:
    out: list[dict] = []
    for seg in segments:
        result = river_models.analyze_river_models(_inputs(segment_id=seg))
        for feature in result["candidates"]:
            props = feature["properties"]
            props["channel"] = "river"
            props["aoi"] = seg
            props["corridor_source"] = "river_line"
            props.setdefault("valid_frac", 0.95)
            out.append(feature)
    return out


class RiverMergeLabelTests(unittest.TestCase):
    def test_labels_and_scenarios_follow_target(self):
        events, _evidence, inputs = fuse_candidates(
            [], _river_features("wulonghe", "dagujiahe"), as_of="2026-12-03")
        self.assertEqual(inputs["quality_gate"]["rejected"], 0)
        labels = Counter(e["domain_label"] for e in events)
        self.assertGreaterEqual(len(labels), 2, labels)
        self.assertNotEqual(set(labels), {"河道采砂"})
        scenarios = Counter((e.get("scenario") or {}).get("primary") for e in events)
        self.assertIn("S9", scenarios)   # water_anomaly
        self.assertIn("S8", scenarios)   # encroach
        self.assertIn("S5", scenarios)   # sand

    def test_priority_uses_river_tier_not_seven_family_collapse(self):
        events, _evidence, _inputs = fuse_candidates(
            [], _river_features("wulonghe"), as_of="2026-12-03")
        mapping = {"一级": ("P1", "B"), "二级": ("P2", "C"), "三级": ("P3", "D")}
        zero_score = 0
        for event in events:
            tier = (event.get("quality") or {}).get("river_tier")
            self.assertIn(tier, mapping)
            basis = str((event.get("quality") or {}).get("priority_basis"))
            if basis.endswith("score>0"):
                priority, evidence_tier = mapping[tier]
                self.assertEqual(event["priority"], priority)
                self.assertEqual(event["evidence_tier"], evidence_tier)
            else:
                # 0 分/质量降级不得被物理 tier 覆写成 P2。
                zero_score += 1
                self.assertIn(event["priority"], ("Q", "P3"))
                self.assertEqual(event["evidence_tier"], "D")
                self.assertIn("blocked_by_zero_score_or_quality", basis)
        self.assertGreater(zero_score, 0, "应至少有一条 0 分候选被降级")

    def test_ids_and_geometries_unique(self):
        events, _evidence, _inputs = fuse_candidates(
            [], _river_features("wulonghe", "dagujiahe"), as_of="2026-12-03")
        ids = [e["id"] for e in events]
        self.assertEqual(len(ids), len(set(ids)))

    def test_river_uses_real_baseline_and_unknown_change_state(self):
        features = _river_features("wulonghe")
        for feature in features:
            feature["properties"]["baseline_at"] = "2025-11-28"
            feature["properties"]["window_start"] = "2025-11-28"
        events, _evidence, _inputs = fuse_candidates(
            [], features, as_of="2026-12-03")
        self.assertTrue(events)
        for event in events:
            self.assertEqual(event["baseline_at"], "2025-11-28")
            self.assertNotEqual(event["baseline_at"], "2022-01-01")
            self.assertEqual(event["change_state"], "归属未知")

    def test_land_change_state_requires_alarm_or_history(self):
        def _land(alarm: int, hist_years: float | None = None) -> dict:
            props = {
                "id": f"GEE-L-test-{alarm}-{hist_years}",
                "channel": "land",
                "area_m2_utm32651": 6000.0,
                "area_ha": 0.6,
                "observed_at": "2026-12-03",
                "alarm_scenes": alarm,
                "baseline_at": "2022-01-01",
                "window_start": "2025-01-01",
                "center_lonlat": [120.2, 37.2],
            }
            if hist_years is not None:
                props["hist_bare_years"] = hist_years
            return {"type": "Feature", "geometry": None, "properties": props}

        events, _evidence, _inputs = fuse_candidates(
            [_land(5), _land(1), _land(5, 2.0)], [], as_of="2026-12-03")
        states = {event["id"]: event["change_state"] for event in events}
        self.assertEqual(states["GEE-L-test-5-None"], "新近扰动")
        self.assertEqual(states["GEE-L-test-1-None"], "归属未知")
        self.assertEqual(states["GEE-L-test-5-2.0"], "历史持续迹地")

    def test_future_observed_at_blocks_merge(self):
        features = _river_features("wulonghe")
        features[0]["properties"]["observed_at"] = "2026-12-31"
        with self.assertRaises(ValueError):
            fuse_candidates([], features, as_of="2026-12-03")


if __name__ == "__main__":
    unittest.main()