"""Stage 4 样本门禁与 M1 小样本机制测试。"""
from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

import numpy as np

from mining_watch import model_stage as ms


def _write_labels(path: Path, n_pos: int, n_neg: int, field: int = 0) -> None:
    rows = []
    for i in range(n_pos):
        rows.append({"id": f"P{i}", "label": "confirmed",
                     "source": "field" if i < field else "highres"})
    for i in range(n_neg):
        rows.append({"id": f"N{i}", "label": "negative", "source": "highres"})
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["id", "label", "source"])
        writer.writeheader()
        writer.writerows(rows)


class ModelStageTest(unittest.TestCase):
    def test_m0_blocks_training(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "verified_labels.csv"
            _write_labels(path, 5, 5)
            report = ms.stage_report(path)
        self.assertEqual(report["stage"], ms.M0)
        with self.assertRaises(ms.ModelStageError):
            ms.assert_training_allowed(ms.M0)

    def test_m1_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "verified_labels.csv"
            _write_labels(path, 15, 15)
            report = ms.stage_report(path)
        self.assertEqual(report["stage"], ms.M1)
        ms.assert_training_allowed(ms.M1, "centroid")
        with self.assertRaises(ms.ModelStageError):
            ms.assert_training_allowed(ms.M1, "gbdt")

    def test_m2_requires_field_truth(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "verified_labels.csv"
            _write_labels(path, 60, 60, field=10)
            self.assertEqual(ms.stage_report(path)["stage"], ms.M1)
            _write_labels(path, 60, 60, field=35)
            self.assertEqual(ms.stage_report(path)["stage"], ms.M2)

    def test_spatial_block_cv_and_metrics(self):
        rng = np.random.default_rng(5)
        groups = [f"AOI{i // 20}" for i in range(120)]
        y = np.array([1] * 60 + [0] * 60, dtype="int8")
        x = rng.normal(size=(120, 4))
        x[y == 1] += 2.0
        folds = ms.spatial_block_cv(groups, y)
        self.assertGreaterEqual(len(folds), 5)
        result = ms.evaluate_m1(x, y, groups, model="centroid")
        self.assertGreater(result["pr_auc"], 0.8)
        self.assertGreater(result["top20_hit_rate"], 0.8)

        blob = ms.fit_logistic(x, y)
        scores = ms.predict_logistic(blob, x)
        self.assertGreater(ms.average_precision(scores, y), 0.9)


    def test_m1_requires_balanced_classes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "verified_labels.csv"
            _write_labels(path, 0, 25)
            self.assertEqual(ms.stage_report(path)["stage"], ms.M0)
            _write_labels(path, 22, 5)
            self.assertEqual(ms.stage_report(path)["stage"], ms.M0)
            _write_labels(path, 10, 10)
            self.assertEqual(ms.stage_report(path)["stage"], ms.M1)

    def test_truth_source_column_counted_as_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "verified_labels.csv"
            rows = [
                {"event_id": f"P{i}", "label": "positive",
                 "truth_source": "field_survey" if i < 32 else "highres_visual_wayback"}
                for i in range(60)
            ] + [
                {"event_id": f"N{i}", "label": "negative",
                 "truth_source": "highres_visual_wayback"}
                for i in range(50)
            ]
            with path.open("w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=["event_id", "label", "truth_source"])
                w.writeheader()
                w.writerows(rows)
            report = ms.stage_report(path)
        self.assertEqual(report["counts"]["field_verified"], 32)
        self.assertEqual(report["stage"], ms.M2)

    def test_predict_centroid_handles_missing_modality_nans(self):
        rng = np.random.default_rng(7)
        x = rng.normal(size=(24, 4))
        y = np.array([1] * 12 + [0] * 12)
        x[y == 1] += 1.5
        x[:4, 1] = np.nan
        centroids = ms.fit_shrinkage_centroid(x, y)
        scores = ms.predict_centroid(centroids, x)
        self.assertTrue(np.all(np.isfinite(scores)))

    def test_live_verified_labels_unlock_m1(self):
        from app import agent_tools
        res = agent_tools.get_model_gate_status()
        self.assertEqual(res["stage"], ms.M1)
        self.assertTrue(res["supervised_training_allowed"])
        self.assertGreaterEqual(res["counts"]["positives"], 10)
        self.assertGreaterEqual(res["counts"]["negatives"], 10)
        self.assertEqual(res["counts"]["field_verified"], 0)
        self.assertIn("Spatial Block CV", res["boundary"])


if __name__ == "__main__":
    unittest.main()