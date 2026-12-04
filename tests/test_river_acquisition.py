"""三平台取数器离线测试：GEE 请求计划、CDSE 河道窗口、GSCloud Watch 模式。

全程不联网、不需要凭据；只验证请求装配、日期窗口、解压安全与 manifest 契约。
"""
from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from mining_watch.cdse_fetch import (
    CDSEFetcher, _geometry_bbox, _latest_scene_item, _split_range)
from scripts import yantai_gscloud_ingest as gscloud
from scripts.gee import export_river_stack as river_export


class GeeRiverPlanTests(unittest.TestCase):
    def test_same_season_baseline_and_tiles(self):
        windows = river_export.date_windows("2026-10-01")
        self.assertEqual(windows["target_date"], "2026-10-01")
        self.assertEqual(windows["baseline_date"], "2025-10-01")
        self.assertEqual(windows["target"][0], "2026-09-26")
        line = [[121.00, 37.50], [121.05, 37.50]]
        grid = river_export.segment_grid(line, buffer_m=300)
        self.assertGreater(grid["width"], 0)
        self.assertGreater(grid["height"], 0)
        self.assertAlmostEqual(grid["bbox_utm"][2] - grid["bbox_utm"][0],
                               grid["width"] * 10, delta=20)
        tiles = river_export.split_tiles(grid, max_pixels=200_000)
        self.assertGreaterEqual(len(tiles), 1)
        self.assertEqual(sum(t["width"] * t["height"] for t in tiles)
                         >= grid["width"] * grid["height"] * 0.9, True)
        plan = river_export.build_request_plan(
            [{"id": "R-test", "name": "测试河", "line_lonlat": line}],
            ["2026-10-01"])
        self.assertEqual(plan["project"], "apmcm-hengzhou")
        self.assertEqual(len(plan["segments"][0]["requests"]), 2)
        self.assertEqual({r["role"] for r in plan["segments"][0]["requests"]},
                         {"baseline", "target"})


class CdsePatchTests(unittest.TestCase):
    def test_split_range(self):
        self.assertEqual(_split_range("2026-10-01/2026-10-05"),
                         ("2026-10-01", "2026-10-05"))
        self.assertEqual(_split_range("2026-10-01"), ("2026-10-01", "2026-10-01"))

    def test_geometry_bbox_and_latest_item(self):
        geom = {"type": "Polygon", "coordinates": [
            [[121.0, 37.0], [121.2, 37.0], [121.2, 37.2], [121.0, 37.0]]]}
        self.assertEqual(_geometry_bbox(geom), [121.0, 37.0, 121.2, 37.2])
        items = [
            {"id": "old", "properties": {"datetime": "2026-10-01T00:00:00Z"}},
            {"id": "new", "properties": {"datetime": "2026-10-05T00:00:00Z"}},
        ]
        self.assertEqual(_latest_scene_item(items)["id"], "new")

    def test_process_failure_falls_back_to_cog(self):
        fetcher = CDSEFetcher(client_id="id", client_secret="secret")
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "patch.tif"
            item = {"id": "S2", "properties": {"datetime": "2026-10-01T00:00:00Z"},
                    "assets": {}}
            with mock.patch.object(fetcher, "_request_bytes",
                                   side_effect=RuntimeError("quota")), \
                 mock.patch.object(fetcher, "fetch_s2_cog_patch",
                                   return_value={"path": str(dst), "meta": {}}) as fallback:
                result = fetcher.fetch_s2_river_patch(
                    geometry={"type": "Polygon", "coordinates": [[
                        [121.0, 37.0], [121.1, 37.0], [121.1, 37.1], [121.0, 37.0]]]},
                    bbox=None, date_range="2026-10-01/2026-10-03", dst=dst,
                    width=100, height=100, scene_items=[item])
            self.assertTrue(fallback.called)
            self.assertIn("quota", result["meta"]["process_error"])

    def test_process_payload_and_save(self):
        fetcher = CDSEFetcher(client_id="id", client_secret="secret")
        payload = fetcher._process_payload(
            "//VERSION=3\n", {"type": "Polygon", "coordinates": []}, None,
            [{"type": "sentinel-2-l2a"}], 120, 80)
        self.assertEqual(payload["output"]["width"], 120)
        self.assertEqual(payload["output"]["height"], 80)
        self.assertEqual(payload["input"]["bounds"]["geometry"]["type"], "Polygon")

        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "s2_patch.tif"
            with mock.patch.object(fetcher, "_request_bytes", return_value=b"TIFFDATA"):
                result = fetcher.fetch_s2_river_patch(
                    geometry={"type": "Polygon", "coordinates": []}, bbox=None,
                    date_range="2026-10-01/2026-10-03", dst=dst,
                    width=120, height=80)
            self.assertEqual(dst.read_bytes(), b"TIFFDATA")
            self.assertEqual(result["meta"]["band_order"][0], "blue")
            self.assertTrue(dst.with_suffix(".json").exists())
            meta = json.loads(dst.with_suffix(".json").read_text(encoding="utf-8"))
            self.assertEqual(meta["dataset"], "sentinel-2-l2a")


class GscloudWatchTests(unittest.TestCase):
    def test_safe_extract_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "evil.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("../evil.tif", b"x")
            with self.assertRaises(RuntimeError):
                gscloud._safe_extract(archive, Path(tmp) / "out")

    def test_scene_root_finds_nested_tif(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nested = root / "GF2_PMS1" / "scene"
            nested.mkdir(parents=True)
            (nested / "GF2_PMS1.tif").write_bytes(b"x")
            self.assertEqual(gscloud._scene_root(root), nested)

    def test_watch_once_ingests_and_moves_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            watch = root / "inbox"
            watch.mkdir()
            archive = watch / "GF2_scene.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("scene/GF2_PMS1.tif", b"x")
                zf.writestr("scene/GF2_PMS1.xml", "<root/>")
            fake = {"scenes": 1, "patches": 2, "warnings": [],
                    "review": {"items": 0, "labels": 0}}
            with mock.patch.object(gscloud, "GSCLOUD_BASE", root / "gscloud"), \
                 mock.patch.object(gscloud, "ingest_raw", return_value=fake), \
                 mock.patch.object(gscloud, "_latest_queue", return_value=None):
                result = gscloud.watch_once(watch, as_of="2026-12-03")
                self.assertEqual(len(result["processed"]), 1)
                self.assertEqual(result["processed"][0]["patches"], 2)
                self.assertFalse(archive.exists())
                self.assertTrue(any((watch / "processed").iterdir()))
                state = json.loads((watch / ".watch_state.json").read_text(encoding="utf-8"))
                self.assertEqual(len(state), 1)
                run_id = result["processed"][0]["run_id"]
                manifest = json.loads(
                    (root / "gscloud" / run_id / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest["platform"], "gscloud")
                self.assertEqual(manifest["counts"]["patches"], 2)


if __name__ == "__main__":
    unittest.main()