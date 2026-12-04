"""高分采购队列：before/after 必须以 review_target_date 为界，而非导出期末。"""
from __future__ import annotations

import unittest
from datetime import date, timedelta

from scripts import yantai_gscloud_ingest as gscloud


class GscloudQueueTest(unittest.TestCase):
    def test_queue_items_carry_review_target(self):
        feature = {
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [[
                [120.20, 37.20], [120.21, 37.20], [120.21, 37.21],
                [120.20, 37.21], [120.20, 37.20]]]},
            "properties": {"id": "T-1", "observed_at": "2026-12-31",
                           "area_ha": 1.0},
        }
        item = gscloud._queue_items([feature], 1)[0]
        expected = (date.today() - timedelta(days=180)).isoformat()
        self.assertEqual(item["review_target_date"], expected)
        self.assertEqual(item["observed_at"], "2026-12-31")

    def test_pick_scene_uses_review_target(self):
        scenes = [
            {"prepared": {"rgb": "x"}, "meta": {"capture_date": day}}
            for day in ("2025-11-20", "2025-12-10", "2026-11-15", "2026-12-01")
        ]
        item = {"review_target_date": "2026-06-07", "observed_at": "2026-12-31"}
        self.assertEqual(
            gscloud._pick_scene(scenes, item, "before")["meta"]["capture_date"],
            "2025-12-10")
        self.assertEqual(
            gscloud._pick_scene(scenes, item, "after")["meta"]["capture_date"],
            "2026-11-15")


if __name__ == "__main__":
    unittest.main()