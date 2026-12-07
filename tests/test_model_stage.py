"""Stage 4 样本门禁、三层标签与防泄漏测试（方案 3 验收项）。"""
from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from mining_watch import model_stage as ms


def _write_rows(path: Path, rows: list[dict]) -> None:
    fieldnames: list[str] = []
    for row in rows:
        for key in row:
            if key not in fieldnames:
                fieldnames.append(key)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _write_labels(path: Path, n_pos: int, n_neg: int, field: int = 0) -> None:
    rows = []
    for i in range(n_pos):
        rows.append({"id": f"P{i}", "label": "confirmed",
                     "source": "field" if i < field else "highres"})
    for i in range(n_neg):
        rows.append({"id": f"N{i}", "label": "negative", "source": "highres"})
    _write_rows(path, rows)


def _write_m2_labels(path: Path, *, n_pos: int = 80, n_neg: int = 40,
                     field: int = 32, independent_pos: int = 30,
                     blind_passed: bool = True, holdout: bool = True) -> None:
    rows = []
    for i in range(n_pos):
        stratum = "blind60_new" if i < independent_pos else "known_site_ref"
        rows.append({"event_id": f"P{i}", "label": "positive",
                     "window_change": "change", "stratum": stratum,
                     "truth_source": "field_survey" if i < field
                     else "highres_visual_wayback"})
    for i in range(n_neg):
        rows.append({"event_id": f"N{i}", "label": "negative",
                     "window_change": "no_change", "stratum": "blind60_control",
                     "truth_source": "highres_visual_wayback"})
    _write_rows(path, rows)
    (path.parent / "m2_gate_evidence.json").write_text(json.dumps({
        "blind_test_passed": blind_passed,
        "independent_holdout_reported": holdout,
    }, ensure_ascii=False), encoding="utf-8")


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
            _write_m2_labels(path, field=10)
            self.assertEqual(ms.stage_report(path)["stage"], ms.M1)
            _write_m2_labels(path, field=35)
            self.assertEqual(ms.stage_report(path)["stage"], ms.M2)

    def test_m2_locked_without_independent_positives_or_blind_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "verified_labels.csv"
            _write_m2_labels(path, independent_pos=10)  # 10/80 = 12.5% < 30%
            report = ms.stage_report(path)
            self.assertEqual(report["stage"], ms.M1)
            self.assertIn("independent_positive_ratio_ge_30pct",
                          report["m2_gate"]["blocking_reasons"])

            _write_m2_labels(path, blind_passed=False)
            report = ms.stage_report(path)
            self.assertEqual(report["stage"], ms.M1)
            self.assertIn("blind_test_passed", report["m2_gate"]["blocking_reasons"])

            _write_m2_labels(path, holdout=False)
            report = ms.stage_report(path)
            self.assertEqual(report["stage"], ms.M1)
            self.assertIn("independent_holdout_reported",
                          report["m2_gate"]["blocking_reasons"])

    def test_spatial_block_cv_and_metrics(self):
        rng = np.random.default_rng(5)
        groups = [f"AOI{i // 20}" for i in range(120)]
        y = np.array([1] * 60 + [0] * 60, dtype="int8")
        x = rng.normal(size=(120, 4))
        x[y == 1] += 2.0
        folds = ms.spatial_block_cv(groups, y)
        self.assertGreaterEqual(len(folds), 5)
        result = ms.evaluate_m1(x, y, groups, model="centroid")
        self.assertGreater(result["all_samples_retrospective_ap"], 0.8)
        self.assertGreater(result["r_at_20"], 0.8)
        self.assertEqual(result["fold_diagnostics"]["single_class_fold_count"], 0)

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
                for i in range(40)
            ]
            _write_rows(path, rows)
            report = ms.stage_report(path)
        self.assertEqual(report["counts"]["field_verified"], 32)
        # 无 stratum 独立片区正样本、无盲测证据：即使总数和现地数达标也锁 M1
        self.assertEqual(report["stage"], ms.M1)

    def test_non_field_visual_source_not_counted_as_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "verified_labels.csv"
            _write_rows(path, [
                {"event_id": "P1", "label": "positive",
                 "truth_source": "高分目视复核（非现场核查）"},
                {"event_id": "P2", "label": "positive", "truth_source": "field_survey"},
            ])
            counts = ms.read_verified_counts(path)
        self.assertEqual(counts.positives, 2)
        self.assertEqual(counts.field_verified, 1)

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
        self.assertFalse(res["m2_gate"]["eligible"])
        self.assertTrue(res["label_schema"]["three_layer"])


class ThreeLayerLabelTest(unittest.TestCase):
    def test_parse_and_training_target(self):
        good = {"geomorph_history": "present", "window_change": "change",
                "compliance_status": "unlicensed"}
        parsed = ms.parse_three_layer_labels(good)
        self.assertEqual(parsed["errors"], [])
        self.assertEqual(ms.training_target(good), 1)

        no_change = {"geomorph_history": "absent", "window_change": "no_change",
                     "compliance_status": "unknown"}
        self.assertEqual(ms.training_target(no_change), 0)

        unknown = {"geomorph_history": "present", "window_change": "unknown",
                   "compliance_status": "unlicensed"}
        self.assertIsNone(ms.training_target(unknown))

        bad = {"geomorph_history": "maybe", "window_change": "CHANGE",
               "compliance_status": ""}
        parsed = ms.parse_three_layer_labels(bad)
        self.assertEqual(parsed["window_change"], "change")  # 大小写归一
        self.assertIn("geomorph_history='maybe' 非法", parsed["errors"])

    def test_compliance_never_becomes_training_label(self):
        row = {"label": "positive", "geomorph_history": "present",
               "window_change": "no_change", "compliance_status": "unlicensed"}
        self.assertEqual(ms.training_target(row), 0)
        # 计数以 window_change 为准，不因 compliance 而改判
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "verified_labels.csv"
            _write_rows(path, [row, {"label": "negative", "window_change": "change",
                                     "geomorph_history": "absent",
                                     "compliance_status": "unknown"}])
            counts = ms.read_verified_counts(path)
        self.assertEqual(counts.positives, 1)
        self.assertEqual(counts.negatives, 1)

    def test_window_change_unknown_excluded_from_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "verified_labels.csv"
            _write_rows(path, [
                {"event_id": "A", "label": "positive", "window_change": "unknown"},
                {"event_id": "B", "label": "negative", "window_change": "no_change"},
            ])
            counts = ms.read_verified_counts(path)
        self.assertEqual(counts.total, 2)
        self.assertEqual(counts.positives, 0)
        self.assertEqual(counts.negatives, 1)
        self.assertEqual(counts.window_change_unknown, 1)


class LeakageGuardTest(unittest.TestCase):
    def test_proxy_features_dropped_and_asserted(self):
        rows = [
            {"event_id": f"E{i}", "label": "positive" if i % 2 else "negative",
             "aoi": "A", "known_site": int(i < 5), "aoi_id": i, "stratum": "known_site_ref",
             "bsi_b0": 0.1 + i, "slope_deg": 3.0}
            for i in range(12)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "features.csv"
            _write_rows(path, rows)
            table = ms.load_feature_table(path)
            self.assertNotIn("known_site", table.feature_cols)
            self.assertIn("known_site", table.excluded_metadata)
            self.assertNotIn("aoi_id", table.feature_cols)
            self.assertNotIn("stratum", table.feature_cols)
            self.assertEqual(sorted(table.dropped_proxy), ["aoi_id"])
            self.assertEqual(sorted(table.feature_cols), ["bsi_b0", "slope_deg"])
            with self.assertRaises(ms.ModelStageError):
                ms.load_feature_table(path, drop_proxy=False)
        with self.assertRaises(ms.ModelStageError):
            ms.assert_no_proxy_features(["bsi_b0", "known_site"])

    def test_known_site_indicator_ap_is_disclosed_baseline(self):
        # 14 正样本 + 1 个已知点负样本 + 27 个普通负样本 -> 并列分数 AP=0.9333
        y = np.array([1] * 14 + [0] * 28)
        scores = np.array([1.0] * 15 + [0.0] * 27)
        self.assertAlmostEqual(ms.average_precision(scores, y), 14 / 15, places=6)


class StratifiedFoldTest(unittest.TestCase):
    def _concentrated_data(self):
        # 模拟现状：4 个含正样本 AOI 集中 14 个正样本，另有 6 个纯负 AOI
        groups = (["laizhou_west"] * 8 + ["mining_belt_east"] * 7
                  + ["mining_belt_north"] * 1 + ["wulonghe"] * 5
                  + ["A_control"] * 6 + ["laizhou"] * 6
                  + ["longkou"] * 3 + ["zhaoyuan"] * 3
                  + ["penglai"] * 2 + ["dagujiahe"] * 1)
        y = np.array([1] * 5 + [0] * 3 + [1] * 7 + [1] * 1
                     + [1] * 1 + [0] * 4 + [0] * 6 + [0] * 6
                     + [0] * 3 + [0] * 3 + [0] * 2 + [0] * 1, dtype="int8")
        return groups, y

    def test_legacy_folds_are_single_class_but_stratified_are_not(self):
        groups, y = self._concentrated_data()
        legacy = ms.spatial_block_cv(groups, y)
        legacy_diag = ms.fold_diagnostics(groups, y, legacy)
        self.assertGreater(legacy_diag["single_class_fold_count"], 0)

        folds = ms.stratified_spatial_group_cv(groups, y, n_splits=5)
        diag = ms.fold_diagnostics(groups, y, folds)
        self.assertGreaterEqual(len(folds), 2)
        self.assertEqual(diag["single_class_fold_count"], 0)
        for fold in diag["folds"]:
            self.assertGreater(fold["test_positives"], 0)
            self.assertGreater(fold["test_negatives"], 0)

    def test_evaluate_m1_warns_on_single_class_folds(self):
        groups, y = self._concentrated_data()
        rng = np.random.default_rng(11)
        x = rng.normal(size=(len(y), 3))
        x[y == 1] += 1.0
        result = ms.evaluate_m1(x, y, groups, model="centroid", cv="leave_one_group")
        self.assertGreater(result["fold_diagnostics"]["single_class_fold_count"], 0)
        self.assertTrue(any("单类折" in w for w in result["warnings"]))


if __name__ == "__main__":
    unittest.main()