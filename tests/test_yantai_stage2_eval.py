"""Stage 2 评测脚本回归：A_control 下降、冗余压缩、KNOWN_SITES Top-K 召回。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts.yantai_stage2_eval import (KNOWN_SITES, _boundary_distance_m,
                                         _load_items, aggregate_reports,
                                         evaluate)


def _item(event_id: str, lon: float, lat: float, area_ha: float,
          score: float, domain: str = "mining", *,
          layer: str = "mine_candidate", aoi: str | None = None,
          delta_bsi: float = 0.4, ndvi_drop: float = 0.5) -> dict:
    out = {
        "id": event_id,
        "center_lonlat": [lon, lat],
        "area_ha": area_ha,
        "rule_score": score,
        "domain": domain,
        "layer": layer,
        "mean_delta_bsi": delta_bsi,
        "mean_ndvi_drop": ndvi_drop,
        "quality": {"detector": "harmonic_baseline"},
    }
    if aoi:
        out["aoi"] = aoi
    return out


def _farmland(index: int, layer: str = "mine_candidate") -> dict:
    return _item(f"F-{index}", 120.09 + index * 0.001, 37.43, 1.0, 1.0,
                 layer=layer)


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
            checks["a_control_reduction_ge_50pct"]["value"]["area"], 0.6)
        self.assertAlmostEqual(
            checks["a_control_reduction_ge_50pct"]["value"]["count"], 0.6)
        self.assertTrue(checks["a_control_reduction_ge_50pct"]["pass"])
        self.assertAlmostEqual(
            checks["nrt_redundancy_ge_60pct"]["value"]["total"]["area"], 0.725)
        self.assertTrue(checks["nrt_redundancy_ge_60pct"]["pass"])
        self.assertEqual(
            checks["known_sites_topk_recall_100pct"]["value"]["recalled"], 3)
        self.assertTrue(checks["known_sites_topk_recall_100pct"]["pass"])
        self.assertNotIn("RIV-1", checks["known_sites_topk_recall_100pct"]["value"]["top_ids"])
        self.assertTrue(checks["physical_sanity"]["pass"])

    def test_zero_baseline_control_with_new_false_positives_fails(self):
        baseline = [_mine(index) for index in range(5)]
        harmonic = [_mine(index) for index in range(5)] + [_farmland(0)]
        report = evaluate(baseline, harmonic, k=10, radius_m=500.0)
        check = report["checks"]["a_control_reduction_ge_50pct"]
        self.assertIsNone(check["value"]["area"])
        self.assertFalse(check["pass"])

    def test_zero_to_zero_control_is_full_avoidance(self):
        baseline = [_mine(index) for index in range(5)]
        harmonic = [_mine(index) for index in range(5)]
        report = evaluate(baseline, harmonic, k=10, radius_m=500.0,
                          harmonic_obs=[{"aoi": "A_control",
                                         "valid_ratio_land": 0.95}])
        # 两边 A_control 都是 0：0→0 记为 100% 避免，不应判失败。
        check = report["checks"]["a_control_reduction_ge_50pct"]
        self.assertEqual(check["value"]["area"], 1.0)
        self.assertEqual(check["value"]["count"], 1.0)
        self.assertTrue(check["pass"])

    def test_zero_baseline_redundancy_is_not_applicable(self):
        report = evaluate([], [_mine(0)], k=10, radius_m=500.0)
        check = report["checks"]["nrt_redundancy_ge_60pct"]
        self.assertEqual(check["status"], "not_applicable")
        self.assertTrue(check["pass"])

    def test_empty_run_is_valid_zero_candidate_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "candidates.geojson"
            path.write_text('{"type":"FeatureCollection","features":[]}',
                            encoding="utf-8")
            self.assertEqual(_load_items(Path(tmp)), [])

    def test_aoi_field_beats_bbox_for_control_attribution(self):
        # 质心落在 A_control bbox 内，但 aoi 明确是业务区 → 不得算负对照。
        baseline = [_item("B-1", 120.09, 37.43, 2.0, 5.0, aoi="zhaoyuan")]
        harmonic = [_item("B-2", 120.09, 37.43, 1.0, 5.0, aoi="zhaoyuan")]
        report = evaluate(baseline, harmonic, k=10, radius_m=500.0)
        self.assertEqual(report["baseline"]["a_control_count"], 0)
        self.assertEqual(report["baseline"]["business_count"], 1)

    def test_layer_split_and_physical_sanity(self):
        baseline = [_farmland(index, layer="farmland_management")
                    for index in range(10)]
        harmonic = [_farmland(index) for index in range(3)]
        harmonic.append(_item("BAD", 120.30, 37.13, 1.0, 5.0,
                              delta_bsi=692.9, ndvi_drop=59.7))
        report = evaluate(baseline, harmonic, k=10, radius_m=500.0)
        self.assertEqual(report["baseline"]["suppressed_count"], 10)
        self.assertEqual(report["baseline"]["net_mine_count"], 0)
        self.assertEqual(report["harmonic"]["net_mine_count"], 4)
        self.assertFalse(report["checks"]["physical_sanity"]["pass"])
        self.assertGreater(
            report["checks"]["physical_sanity"]["value"]["harmonic"]["violations"], 0)

    def test_not_applicable_sites_are_not_counted_as_miss(self):
        harmonic = []
        for site in KNOWN_SITES:
            harmonic.append(_item(f"K-{site['id']}", site["lon"], site["lat"],
                                  1.0, 100.0))
        activity = {KNOWN_SITES[0]["id"]: {"active_from": "2025-05-01",
                                           "active_to": "2025-09-30"}}
        report = evaluate(harmonic, harmonic, k=10, radius_m=500.0,
                          activity=activity, target_date="2025-01-10")
        value = report["checks"]["known_sites_topk_recall_100pct"]["value"]
        self.assertEqual(value["evaluated"], 0)
        self.assertEqual(value["not_applicable"], 3)
        self.assertFalse(
            report["checks"]["known_sites_topk_recall_100pct"]["pass"])

    def test_annual_positive_site_evaluated_in_separate_track(self):
        baseline = [_mine(0)]
        harmonic = [_mine(0), _item("K-YT-007", KNOWN_SITES[0]["lon"],
                                    KNOWN_SITES[0]["lat"], 1.0, 50.0)]
        activity = {KNOWN_SITES[0]["id"]: {
            "status": "persistent_bare_no_change", "active": False,
            "annual_positive": True}}
        report = evaluate(baseline, harmonic, k=10, radius_m=500.0,
                          activity=activity, target_date="2025-01-10")
        check = report["checks"]["known_sites_topk_recall_100pct"]
        self.assertEqual(check["value"]["evaluated"], 0)
        self.assertEqual(check["status"], "not_applicable")
        self.assertEqual(check["value"]["annual"]["evaluated"], 1)
        self.assertEqual(check["value"]["annual"]["recalled"], 1)
        # 年度轨只作附加披露，不进入逐日硬门禁。
        self.assertNotIn("known_sites_topk_recall_annual", report["checks"])

    def test_low_sample_variance_flag_for_small_control(self):
        baseline = [_farmland(index) for index in range(3)]
        report = evaluate(baseline, [], k=10, radius_m=500.0)
        value = report["checks"]["a_control_reduction_ge_50pct"]["value"]
        self.assertTrue(value["low_sample_variance"])
        self.assertIn("单季基线", value["low_sample_variance_note"])

    def test_aggregate_pooled_control_and_annual_track(self):
        reports = []
        with tempfile.TemporaryDirectory() as tmp:
            for index, (before, after) in enumerate(((10, 4), (4, 1))):
                directory = Path(tmp) / f"d{index}" / "report"
                directory.mkdir(parents=True)
                payload = {
                    "inputs": {"date": f"2025-0{index + 1}-10"},
                    "checks": {
                        "a_control_reduction_ge_50pct": {"value": {
                            "area": 0.6, "count": 0.6,
                            "before": {"count": before, "area_ha": 10.0},
                            "after": {"count": after, "area_ha": 4.0},
                            "low_sample_variance": before < 5}},
                        "known_sites_topk_recall_100pct": {"value": {
                            "evaluated": 0, "recalled": 0,
                            "annual": {"evaluated": 1, "recalled": 1}}},
                    },
                }
                (directory / "report.json").write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                reports.append(directory)
            aggregate = aggregate_reports(reports)
        self.assertEqual(aggregate["control_pooled"]["before"]["count"], 14.0)
        self.assertEqual(aggregate["control_pooled"]["after"]["count"], 5.0)
        self.assertAlmostEqual(aggregate["control_pooled"]["count"], 1 - 5 / 14, places=3)
        self.assertEqual(aggregate["control_pooled"]["low_sample_variance_dates"],
                         ["2025-02-10"])
        self.assertEqual(aggregate["annual_recall"]["evaluated"], 2)
        self.assertEqual(aggregate["annual_recall"]["recalled"], 2)

    def test_land_valid_ratio_preferred_over_all(self):
        harmonic = [_mine(0)]
        obs = [{"aoi": "A_control", "valid_ratio": 0.75,
                "valid_ratio_land": 0.98, "valid_ratio_all": 0.75}]
        report = evaluate(harmonic, harmonic, k=10, radius_m=500.0,
                          harmonic_obs=obs)
        self.assertAlmostEqual(report["valid_ratios"]["A_control"], 0.98)
        self.assertAlmostEqual(report["valid_ratios_all"]["A_control"], 0.75)
        self.assertNotIn("A_control", report["degraded_aois"])

    def test_boundary_distance_uses_polygon_edge(self):
        site = KNOWN_SITES[0]
        lon, lat = site["lon"], site["lat"]
        # 4 km × 2 km 大图斑，质心距点约 0.9 km，但点在多边形内部 → 0 m。
        west, east = lon - 0.030, lon + 0.010
        south, north = lat - 0.010, lat + 0.010
        geometry = {"type": "Polygon", "coordinates": [[
            [west, south], [east, south], [east, north],
            [west, north], [west, south]]]}
        item = _item("BIG-1", lon - 0.010, lat, 1.0, 10.0)
        item["_geometry"] = geometry
        self.assertEqual(_boundary_distance_m(item, site), 0.0)

        outside = _item("OUT-1", lon + 0.02, lat, 1.0, 10.0)
        outside["_geometry"] = {
            "type": "Polygon", "coordinates": [[
                [lon + 0.020, lat - 0.001], [lon + 0.022, lat - 0.001],
                [lon + 0.022, lat + 0.001], [lon + 0.020, lat + 0.001],
                [lon + 0.020, lat - 0.001]]]}
        distance = _boundary_distance_m(outside, site)
        self.assertIsNotNone(distance)
        self.assertGreater(distance, 1000.0)


if __name__ == "__main__":
    unittest.main()