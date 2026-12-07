"""60 点位双盲批次结构验收（方案 3 第 2 步）。"""
from __future__ import annotations

import csv
import math
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BLIND = ROOT / "data" / "yantai_samples" / "blind60"
TASKS = BLIND / "review" / "blind_60_tasks.csv"
KEY = BLIND / "admin" / "blind_60_answer_key.csv"
QUEUE = ROOT / "data" / "yantai_samples" / "labeling_queue_60.csv"


def _read(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    dx = (a[0] - b[0]) * 111320.0 * math.cos(math.radians(a[1]))
    dy = (a[1] - b[1]) * 110540.0
    return math.hypot(dx, dy)


@unittest.skipUnless(TASKS.is_file() and KEY.is_file(), "blind60 批次未生成")
class Blind60BatchTest(unittest.TestCase):
    def test_sixty_tasks_and_key_alignment(self):
        tasks = _read(TASKS)
        key = _read(KEY)
        self.assertEqual(len(tasks), 60)
        self.assertEqual(len(key), 60)
        self.assertEqual({r["blind_id"] for r in tasks}, {r["blind_id"] for r in key})

    def test_review_sheet_has_no_blinding_leak(self):
        tasks = _read(TASKS)
        forbidden = {"stratum", "stratum_cn", "aoi", "selection_score", "known_site",
                     "score", "rank", "model_score", "phase_kind", "spatial_holdout"}
        self.assertFalse(forbidden & set(tasks[0].keys()))
        self.assertTrue(all(not r["label"] for r in tasks), "复核表必须是空白标签")
        self.assertTrue(all(r["truth_source"] == "" for r in tasks))

    def test_key_strata_phase_and_spatial_holdout(self):
        key = _read(KEY)
        strata = Counter(r["stratum"] for r in key)
        self.assertEqual(strata, {"out_of_known_alarm": 25,
                                  "unalerted_control": 15,
                                  "spatial_holdout_qixia": 10,
                                  "temporal_holdout": 10})
        spatial = [r for r in key if r["spatial_holdout"] == "yes"]
        self.assertGreaterEqual(len(spatial), 10)
        self.assertEqual({r["aoi"] for r in spatial}, {"qixia"})
        temporal = [r for r in key if r["temporal_holdout"] == "yes"]
        self.assertEqual(len(temporal), 10)
        self.assertTrue(all(r["stratum"] == "temporal_holdout" for r in temporal))
        self.assertTrue(all(r["phase_id"].endswith("temporal_holdout")
                            for r in temporal))
        self.assertEqual(sum(1 for r in key if r["is_alerted"] == "yes"), 45)
        self.assertEqual(sum(1 for r in key if r["is_out_of_known"] == "yes"), 60)

    def test_frozen_scores_cover_all_tasks(self):
        scores_path = BLIND / "admin" / "blind_60_scores_frozen.csv"
        self.assertTrue(scores_path.is_file(), "缺少 blind_60_scores_frozen.csv")
        scores = _read(scores_path)
        tasks = _read(TASKS)
        self.assertEqual(len(scores), 60)
        self.assertEqual({r["blind_id"] for r in scores},
                         {r["blind_id"] for r in tasks})
        self.assertTrue(all(r["score"] not in ("", None) for r in scores))
        self.assertTrue(all(float(r["score"]) >= 0 for r in scores))

    def test_spatial_buffer_and_min_spacing(self):
        tasks = _read(TASKS)
        points = [(float(r["lon"]), float(r["lat"])) for r in tasks]
        labeled = [(float(r["lon"]), float(r["lat"])) for r in _read(QUEUE)
                   if r.get("label") and r.get("lon") and r.get("lat")]
        min_to_labeled = min(_dist(p, q) for p in points for q in labeled)
        self.assertGreater(min_to_labeled, 2000.0)
        min_spacing = min(_dist(points[i], points[j])
                          for i in range(len(points)) for j in range(i))
        self.assertGreater(min_spacing, 800.0)

    def test_chip_files_exist(self):
        tasks = _read(TASKS)
        missing = []
        for row in tasks:
            for field in ("chip_baseline", "chip_target", "chip_compare"):
                if not (BLIND / row[field]).is_file():
                    missing.append(row[field])
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()