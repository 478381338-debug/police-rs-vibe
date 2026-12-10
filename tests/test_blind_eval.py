"""双盲评分器测试（方案 3 第 2 步）。"""
from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path

from mining_watch import blind_eval


def _write(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def _fixture(tmp: Path, *, leak: bool = False) -> tuple[Path, Path, Path]:
    tasks, key, scores = [], [], []
    for i in range(10):
        positive = i < 4
        tasks.append({
            "blind_id": f"B{i}", "phase_id": "P1" if i < 5 else "P2_temporal",
            "lon": 120.1 + i * 0.01, "lat": 37.1,
            "label": "positive" if positive else "negative",
            "decision_time_min": "6", "iou": "0.5",
            **({"stratum": "high_suspicion"} if leak else {}),
        })
        key.append({"blind_id": f"B{i}", "stratum": "high_suspicion",
                    "phase_id": "P1" if i < 5 else "P2_temporal",
                    "spatial_holdout": "yes" if i < 3 else "no"})
        scores.append({"blind_id": f"B{i}", "score": "0.9" if positive else "0.1"})
    task_fields = list(tasks[0])
    _write(tmp / "tasks.csv", tasks, task_fields)
    _write(tmp / "key.csv", key, list(key[0]))
    _write(tmp / "scores.csv", scores, ["blind_id", "score"])
    return tmp / "tasks.csv", tmp / "key.csv", tmp / "scores.csv"


class BlindEvalTest(unittest.TestCase):
    def test_fp_and_iou_helpers(self):
        self.assertAlmostEqual(blind_eval.fp_per_100km2(5, 50.0), 10.0)
        self.assertIsNone(blind_eval.fp_per_100km2(5, 0.0))
        a = "POLYGON((0 0,0 10,10 10,10 0,0 0))"
        b = "POLYGON((0 0,0 5,5 5,5 0,0 0))"
        self.assertAlmostEqual(blind_eval.iou(a, b), 0.25)

    def test_evaluate_blind_passes_on_clean_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            tasks, key, scores = _fixture(Path(tmp))
            report = blind_eval.evaluate_blind(
                tasks, key, scores, baseline_minutes=10.0,
                min_labeled=10, min_positives=2, reference_r20=0.7857)
        self.assertTrue(report["passed"], report["conditions"])
        self.assertEqual(report["overall"]["n_labeled"], 10)
        self.assertAlmostEqual(report["overall"]["r_at_20"], 1.0)
        self.assertAlmostEqual(report["median_reduction_pct"], 40.0)
        self.assertTrue(report["conditions"]["spatial_holdout_reported"])
        self.assertTrue(report["conditions"]["temporal_holdout_reported"])

    def test_protocol_leak_invalidates_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            tasks, key, scores = _fixture(Path(tmp), leak=True)
            report = blind_eval.evaluate_blind(
                tasks, key, scores, min_labeled=10, min_positives=2)
        self.assertFalse(report["passed"])
        self.assertFalse(report["conditions"]["no_protocol_leak"])
        self.assertTrue(any("盲测禁止字段" in w for w in report["warnings"]))

    def test_incomplete_labeling_not_passed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tasks, key, scores = _fixture(Path(tmp))
            rows = list(csv.DictReader(tasks.open(encoding="utf-8")))
            for row in rows[5:]:
                row["label"] = ""
            _write(tasks, rows, list(rows[0]))
            report = blind_eval.evaluate_blind(
                tasks, key, scores, min_labeled=10, min_positives=2)
        self.assertFalse(report["conditions"]["labeling_complete"])

    def test_missing_scores_block_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            tasks, key, scores = _fixture(Path(tmp))
            rows = list(csv.DictReader(scores.open(encoding="utf-8")))
            _write(scores, rows[:2], ["blind_id", "score"])
            report = blind_eval.evaluate_blind(
                tasks, key, scores, baseline_minutes=10.0,
                min_labeled=10, min_positives=2)
        self.assertFalse(report["passed"])
        self.assertFalse(report["conditions"]["all_labeled_scored"])
        self.assertEqual(report["overall"]["n_missing_scores"], 8)
        self.assertAlmostEqual(report["overall"]["score_coverage_pct"], 20.0)
        self.assertTrue(any("评分覆盖不完整" in w for w in report["warnings"]))

    def test_write_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            evidence = Path(tmp) / "m2_gate_evidence.json"
            prior = blind_eval.write_evidence({
                "passed": True,
                "spatial_holdout": {"n_labeled": 3},
                "temporal_holdout": {"n_labeled": 2},
                "conditions": {"x": True},
            }, evidence)
        self.assertTrue(prior["blind_test_passed"])
        self.assertTrue(prior["independent_holdout_reported"])


if __name__ == "__main__":
    unittest.main()

class RecallGateTest(unittest.TestCase):
    def test_wilson_lower_is_conservative(self):
        lower = blind_eval.wilson_lower(18, 20)
        self.assertIsNotNone(lower)
        self.assertLess(lower, 0.90)
        self.assertGreater(lower, 0.65)
        self.assertIsNone(blind_eval.wilson_lower(0, 0))

    def test_tier_n_ge_20_requires_wilson(self):
        ok = blind_eval.recall_gate(25, 23)          # 92%, Wilson ~0.75
        self.assertTrue(ok["ok"], ok)
        thin = blind_eval.recall_gate(25, 20)        # 80% 点估计就不够
        self.assertFalse(thin["ok"])
        self.assertEqual(thin["tier"], "n_ge_20")

    def test_tier_10_to_20_uses_missed_count(self):
        good = blind_eval.recall_gate(15, 13, missed_ge_min_area=1)
        self.assertTrue(good["ok"], good)
        bad = blind_eval.recall_gate(15, 13, missed_ge_min_area=3)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["tier"], "10_le_n_lt_20")

    def test_small_sample_is_shadow_only(self):
        result = blind_eval.recall_gate(6, 6)
        self.assertFalse(result["ok"])
        self.assertEqual(result["tier"], "n_lt_10_shadow")

    def test_unobservable_excluded_from_denominator(self):
        result = blind_eval.recall_gate(22, 18, n_unobservable=2)
        self.assertEqual(result["denominator"], 20)
        self.assertAlmostEqual(result["point_recall"], 0.9)


class AbEvalTest(unittest.TestCase):
    def _metrics(self, p20, r20, fp):
        return {"overall": {"p_at_20": p20, "r_at_20": r20, "fp_per_100km2": fp}}

    def test_ab_passes_when_not_worse(self):
        result = blind_eval.evaluate_ab(
            self._metrics(0.80, 0.90, 1.0), self._metrics(0.75, 0.92, 1.6))
        self.assertTrue(result["passed"], result)

    def test_ab_fails_on_recall_drop(self):
        result = blind_eval.evaluate_ab(
            self._metrics(0.80, 0.80, 1.0), self._metrics(0.75, 0.92, 1.6))
        self.assertFalse(result["conditions"]["r20_drop_within_5pp"])
        self.assertFalse(result["passed"])

    def test_ab_fails_on_fp_density_increase(self):
        result = blind_eval.evaluate_ab(
            self._metrics(0.80, 0.90, 1.5), self._metrics(0.75, 0.90, 1.6))
        self.assertFalse(result["conditions"]["fp_density_drop_ge_25pct"])

    def test_ab_pending_when_metrics_missing(self):
        result = blind_eval.evaluate_ab(
            {"overall": {"p_at_20": None, "r_at_20": None, "fp_per_100km2": None}},
            self._metrics(0.75, 0.9, 1.6))
        self.assertFalse(result["passed"])
        self.assertTrue(result["pending"])


class BlindGatePolicyTest(unittest.TestCase):
    def test_no_hardcoded_reference_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            tasks, key, scores = _fixture(Path(tmp))
            report = blind_eval.evaluate_blind(
                tasks, key, scores, baseline_minutes=10.0,
                min_labeled=10, min_positives=2)
        self.assertTrue(report["passed"], report["conditions"])
        self.assertNotIn("r20_within_5pp", report["conditions"])
        self.assertIsNone(report["reference_r20"])

    def test_missing_baseline_is_pending_not_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            tasks, key, scores = _fixture(Path(tmp))
            report = blind_eval.evaluate_blind(
                tasks, key, scores, baseline_minutes=None,
                min_labeled=10, min_positives=2)
        self.assertTrue(report["passed"], report["conditions"])
        self.assertTrue(report["pending"])
        self.assertTrue(any("挂起" in w for w in report["warnings"]))

    def test_attach_ab_updates_passed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tasks, key, scores = _fixture(Path(tmp))
            report = blind_eval.evaluate_blind(
                tasks, key, scores, baseline_minutes=10.0,
                min_labeled=10, min_positives=2)
        blind_eval.attach_ab(report, {"passed": False})
        self.assertFalse(report["passed"])
        self.assertFalse(report["conditions"]["ab_not_worse"])
