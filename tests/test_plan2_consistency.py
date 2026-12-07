"""方案2 回归：快照时间/影像字段、Stage 2 门禁口径、InSAR 空间支撑门控。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import multisource  # noqa: E402
from scripts import yantai_merge_multisource as merge  # noqa: E402


def _square(lon: float = 120.4, lat: float = 37.3) -> dict:
    d = 0.001
    return {"type": "Polygon", "coordinates": [[
        [lon - d, lat - d], [lon + d, lat - d],
        [lon + d, lat + d], [lon - d, lat + d], [lon - d, lat - d],
    ]]}


def _land_feature() -> dict:
    return {"type": "Feature", "geometry": _square(), "properties": {
        "id": "GEE-L-test-00001", "aoi": "laizhou", "channel": "land",
        "layer": "mine_candidate", "area_m2_utm32651": 10000.0, "area_ha": 1.0,
        "alarm_scenes": 5, "span_days": 120, "r_bsi": 0.4, "d_ndvi": -0.2,
        "BSI": 0.5, "NDVI": 0.1, "MNDWI": -0.2, "observed_at": "2026-12-03",
        "platform": "gee",
    }}


def _river_feature() -> dict:
    return {"type": "Feature", "geometry": _square(120.5, 37.4), "properties": {
        "id": "RIV-ENC-test-0001", "aoi": "jiehe", "channel": "river",
        "layer": "river_candidate", "area_m2_utm32651": 20000.0, "area_ha": 2.0,
        "target": "encroach", "observed_at": "2026-12-03", "platform": "gee",
    }}


class SnapshotFieldsTest(unittest.TestCase):
    def test_land_and_river_events_carry_window_baseline_and_images(self):
        observations = [{
            "id": "jiehe", "name": "界河",
            "observations": [{
                "date": "2026-12-03", "scene_id": "20261203T024059_20261203T024059_T51STB",
                "valid_ratio": 0.95, "status": "valid",
            }],
        }]
        events, _, _ = merge.fuse_candidates(
            [_land_feature()], [_river_feature()], as_of="2026-12-03",
            observations=observations)
        by_id = {event["id"]: event for event in events}
        land = by_id["GEE-L-test-00001"]
        self.assertEqual(land["window_start"], "2025-01-01")
        self.assertEqual(land["baseline_at"], "2022-01-01")
        self.assertEqual(land["baseline_end"], "2024-12-31")
        self.assertEqual(land["images"]["status"], "gap")
        self.assertEqual(land["images"]["scene_ids"], [])
        self.assertTrue(land["images"]["gap_reason"])
        self.assertEqual(land["change_state"], "新近扰动")
        self.assertIsNone(land["score_columns"]["static_prior"])
        self.assertIsNotNone(land["score_columns"]["dynamic_change"])

        river = by_id["RIV-ENC-test-0001"]
        self.assertEqual(river["images"]["status"], "ok")
        self.assertEqual(river["images"]["scene_date"], "2026-12-03")
        self.assertEqual(river["images"]["scene_ids"],
                         ["20261203T024059_20261203T024059_T51STB"])

    def test_observation_date_repaired_from_scene_id(self):
        payload = {"segments": [{"id": "jiehe", "observations": [{
            "date": "2026-12-337",
            "scene_id": "20261203T024059_20261203T024059_T51STB",
            "valid_ratio": 0.9, "status": "valid"}]}]}
        normalized = multisource.normalize_river_observation(payload)
        obs = normalized["segments"][0]["observations"][0]
        self.assertEqual(obs["date"], "2026-12-03")
        self.assertEqual(obs["date_raw"], "2026-12-337")
        self.assertEqual(obs["date_source"], "scene_id")


class Stage2GateTest(unittest.TestCase):
    def test_dev_only_below_target_with_holdout_zero(self):
        from app import agent_tools

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "yantai_stage2"
            (base / "dev_run" / "2025-05-20" / "report").mkdir(parents=True)
            (base / "dev_run" / "2025-05-20" / "report" / "report.json").write_text(
                json.dumps({"checks": {"a": {"pass": True}},
                            "baseline": {"total_count": 10}}), encoding="utf-8")
            (base / "holdout_nogate" / "2025-04-25" / "report").mkdir(parents=True)
            (base / "holdout_nogate" / "2025-04-25" / "report" / "report.json").write_text(
                json.dumps({"checks": {"a": {"pass": True}},
                            "baseline": {"total_count": 0}}), encoding="utf-8")
            (base / "dev_nogate_aggregate").mkdir()
            (base / "dev_nogate_aggregate" / "aggregate.json").write_text(
                json.dumps({"dates": ["2025-05-20"],
                            "metrics": {"net_area": {"mean": 0.4622, "min": 0.149,
                                                     "max": 0.7262}},
                            "worst": {"net_area": "2025-06-11"}}), encoding="utf-8")
            with mock.patch.object(agent_tools.config, "DATA", Path(tmp)):
                status = agent_tools._harmonic_gate_status()
        self.assertEqual(status["status"], "dev_only_below_target")
        self.assertAlmostEqual(status["aggregate"]["mean_net_area_drop"], 0.4622)
        self.assertFalse(status["aggregate"]["target_met"])
        self.assertTrue(status["holdout"]["baseline_zero"])
        self.assertNotIn("report", status["dates"], "report 目录名不能当日期")
        self.assertIn("2025-05-20", status["dates"])


class BackfillDatesTest(unittest.TestCase):
    def test_fix_l1_dates_handles_future_observed_at_without_unbound_error(self):
        from scripts import yantai_backfill_l5_and_dates as backfill

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "l1_src"
            src.mkdir(parents=True)
            (src / "candidates_land.geojson").write_text(json.dumps({
                "type": "FeatureCollection",
                "features": [{"type": "Feature", "geometry": _square(),
                              "properties": {"id": "GEE-L-test-01", "observed_at": "2026-12-31"}}],
            }), encoding="utf-8")
            (src / "candidates_river.geojson").write_text(json.dumps({
                "type": "FeatureCollection", "features": [],
            }), encoding="utf-8")
            (src / "river_observations.json").write_text("[]", encoding="utf-8")
            (src / "manifest.json").write_text(json.dumps({"source": "gee"}), encoding="utf-8")

            captured = {}

            def _fake_write(slot, files, manifest=None, **_kwargs):
                captured["land"] = json.loads(Path(files["candidates_land.geojson"]).read_text(encoding="utf-8"))
                captured["manifest"] = manifest
                return {"version": "test-l1-fix"}

            with mock.patch.object(backfill, "L1_SOURCE", src), \
                 mock.patch.object(backfill.yantai_layers, "write_version", side_effect=_fake_write), \
                 mock.patch.object(backfill.yantai_layers, "activate"):
                res = backfill._fix_l1_dates(export_date="2026-12-03")

        self.assertEqual(res["version"], "test-l1-fix")
        self.assertEqual(res["fixed_land_dates"], 1)
        props = captured["land"]["features"][0]["properties"]
        self.assertEqual(props["observed_at"], "2026-12-03")
        self.assertTrue(props["observed_at_clamped"])
        self.assertEqual(props["baseline_at"], "2022-01-01")
        self.assertIn("修正 1 条", captured["manifest"]["date_fix_note"])


if __name__ == "__main__":
    unittest.main()