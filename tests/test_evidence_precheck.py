"""方案 2 回归：清单、方向扇区、多图覆盖去重与时序提示。"""
from __future__ import annotations

import unittest

from app import evidence_precheck as pre


def _north_ring(lat0: float, lon0: float, distance_m: float = 120.0) -> list[list[tuple[float, float]]]:
    dlat = distance_m / 111_320.0
    dlon = distance_m / (111_320.0 * 0.766)  # 北纬 40° 附近
    return [[
        (lon0 - dlon, lat0 + dlat),
        (lon0 + dlon, lat0 + dlat),
        (lon0 + dlon, lat0 + dlat * 2),
        (lon0 - dlon, lat0 + dlat * 2),
        (lon0 - dlon, lat0 + dlat),
    ]]


class GeometryTests(unittest.TestCase):
    def setUp(self):
        self.lat, self.lon = 40.2500, 112.2300
        self.target = {"rings": _north_ring(self.lat, self.lon), "source": "test:polygon"}

    def _photo(self, **overrides):
        base = {
            "lon": self.lon, "lat": self.lat, "gps_accuracy_m": 5.0,
            "heading_deg": 0.0, "heading_ref": "true_north",
        }
        base.update(overrides)
        return base

    def test_true_north_sector_hits_and_wraps(self):
        hit = pre.geometry_flag(self._photo(), self.target)
        self.assertTrue(hit["sector_hit"])
        self.assertEqual(hit["reason"], "sector_hit")
        wrap = pre.geometry_flag(self._photo(heading_deg=359.5), self.target)
        self.assertTrue(wrap["sector_hit"])

    def test_opposite_heading_misses(self):
        miss = pre.geometry_flag(self._photo(heading_deg=180.0), self.target)
        self.assertFalse(miss["sector_hit"])
        self.assertEqual(miss["reason"], "sector_miss")

    def test_missing_heading_and_coarse_gps_are_pending(self):
        self.assertEqual(
            pre.geometry_flag(self._photo(heading_deg=None), self.target)["reason"],
            "missing_heading",
        )
        self.assertEqual(
            pre.geometry_flag(self._photo(heading_ref="unknown"), self.target)["reason"],
            "missing_heading",
        )
        self.assertEqual(
            pre.geometry_flag(self._photo(gps_accuracy_m=80.0), self.target)["reason"],
            "coarse_gps",
        )

    def test_magnetic_without_declination_is_pending(self):
        old = pre.MAGNETIC_DECLINATION_DEG
        pre.MAGNETIC_DECLINATION_DEG = ""
        try:
            self.assertEqual(
                pre.geometry_flag(self._photo(heading_ref="magnetic"), self.target)["reason"],
                "magnetic_unconverted",
            )
        finally:
            pre.MAGNETIC_DECLINATION_DEG = old

    def test_far_target_misses(self):
        photo = self._photo()
        photo["lat"] = self.lat - 0.010  # 约 1.1 km 外
        miss = pre.geometry_flag(photo, self.target)
        self.assertFalse(miss["sector_hit"])


class CoverageTests(unittest.TestCase):
    ITEM = [{
        "item_id": "boundary", "title": "目标边界", "required": True,
        "min_photos": 2, "cross_view": True,
    }]

    def _photos(self, hashes, headings):
        return [
            {"photo_id": f"P{i + 1}", "dhash": h, "geometry": {"heading_used_deg": deg}}
            for i, (h, deg) in enumerate(zip(hashes, headings))
        ]

    def _findings(self, photo_ids):
        return {pid: {"boundary": {"result": "covered", "features": ["边界清晰"]}} for pid in photo_ids}

    def test_near_duplicate_views_do_not_cover_cross_view_item(self):
        photos = self._photos(["00000000000000ff", "00000000000000fe"], [10.0, 12.0])
        out = pre._coverage(self.ITEM, photos, self._findings(["P1", "P2"]), degraded=False)
        self.assertEqual(out[0]["result"], "uncertain")
        self.assertIn("视角重复", out[0]["recapture_hint"])

    def test_distinct_views_cover_cross_view_item(self):
        photos = self._photos(["00000000000000ff", "ffffffffffffffff"], [10.0, 120.0])
        out = pre._coverage(self.ITEM, photos, self._findings(["P1", "P2"]), degraded=False)
        self.assertEqual(out[0]["result"], "covered")
        self.assertEqual(out[0]["photo_refs"], ["P1", "P2"])

    def test_same_photo_supports_multiple_items(self):
        items = [
            {"item_id": "panorama", "title": "全景", "required": True, "min_photos": 1},
            {"item_id": "disturbance_detail", "title": "新增扰动细节", "required": True, "min_photos": 1},
        ]
        photos = [{"photo_id": "P1", "dhash": "00000000000000ff", "geometry": {"heading_used_deg": 0}}]
        findings = {"P1": {
            "panorama": {"result": "covered", "features": ["整体可见"]},
            "disturbance_detail": {"result": "covered", "features": ["取土细节"]},
        }}
        out = pre._coverage(items, photos, findings, degraded=False)
        self.assertEqual([row["result"] for row in out], ["covered", "covered"])
        self.assertEqual(out[1]["photo_refs"], ["P1"])

    def test_degraded_marks_manual_and_keeps_geometry_prior(self):
        photos = [{"photo_id": "P1", "dhash": "0" * 16, "geometry": {"sector_hit": True}}]
        out = pre._coverage(self.ITEM, photos, {}, degraded=True)
        self.assertEqual(out[0]["result"], "manual")
        self.assertIn("方向先验", out[0]["recapture_hint"])


class VisionParseTests(unittest.TestCase):
    def test_external_photo_reference_is_rejected(self):
        photos = [{"photo_id": "P1"}, {"photo_id": "P2"}]
        items = [{"item_id": "panorama"}]
        with self.assertRaises(ValueError):
            pre._normalize_vision({"photos": [{"photo_id": "OTHER", "items": {}}]}, photos, items)

    def test_covered_without_features_downgrades(self):
        photos = [{"photo_id": "P1"}]
        items = [{"item_id": "panorama"}]
        out = pre._normalize_vision(
            {"photos": [{"photo_id": "P1", "items": {"panorama": {"result": "covered", "features": []}}}]},
            photos, items,
        )
        self.assertEqual(out["P1"]["panorama"]["result"], "uncertain")


class TimeCheckTests(unittest.TestCase):
    def test_early_exif_is_flagged(self):
        out = pre._time_check(
            {"exif_time": "2026-12-09T07:00:00+00:00", "device_time": None,
             "created_at": "2026-12-09T07:50:00+00:00"},
            "2026-12-09T07:40:00+00:00",
        )
        self.assertTrue(any("早于本次签到" in flag for flag in out["flags"]))

    def test_missing_exif_is_flagged(self):
        out = pre._time_check(
            {"exif_time": None, "device_time": None, "created_at": "2026-12-09T07:50:00+00:00"},
            None,
        )
        self.assertTrue(any("缺少 Exif" in flag for flag in out["flags"]))


if __name__ == "__main__":
    unittest.main()