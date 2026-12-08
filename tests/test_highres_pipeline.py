"""高分复核主流程：预标注、GSD、配准、样本口径、L7 提交与门禁负测。

全部使用临时目录与合成影像，不访问 GEE/CDSE/gscloud。
"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image
from rasterio.transform import from_origin
from scipy import ndimage as ndi

from app import config, yantai_layer_pipeline, yantai_layers
from mining_watch import highres_labels, highres_processors as hp, highres_state
from scripts import yantai_gscloud_ingest as gscloud
from scripts import yantai_merge_multisource as merge


def _write(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _tif(path: Path, arr: np.ndarray, pixel: float = 0.8) -> None:
    import rasterio

    path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(path, "w", driver="GTiff", height=arr.shape[0],
                       width=arr.shape[1], count=1, dtype="float32",
                       crs="EPSG:32651",
                       transform=from_origin(300000, 4100000, pixel, pixel)) as ds:
        ds.write(arr.astype("float32"), 1)


class HighresLabelsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hr-labels-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_mapping_idempotent_and_domain(self):
        path = self.tmp / "verified_labels.csv"
        rows = [
            {"event_id": "E1", "capture_date": "2026-10-18", "label": "confirmed",
             "reviewer": "审核员", "sensor": "GF-2", "sensor_gsd_m": 0.8,
             "domain": "mining"},
            {"event_id": "R1", "capture_date": "2026-10-18", "label": "excluded",
             "reviewer": "审核员", "domain": "river"},
            {"event_id": "E2", "capture_date": "2026-10-18", "label": "inconclusive",
             "reviewer": "审核员", "domain": "mining"},
        ]
        first = highres_labels.upsert_verified_labels(rows, path)
        self.assertEqual(first["written"], 2)
        self.assertEqual(first["skipped"], 1)
        second = highres_labels.upsert_verified_labels(rows, path)
        self.assertEqual(second["written"], 0)
        self.assertEqual(second["replaced"], 2)
        text = path.read_text(encoding="utf-8-sig")
        self.assertEqual(text.count("E1"), 1)
        self.assertEqual(text.count("R1"), 1)
        self.assertNotIn("E2", text)
        self.assertIn("highres_visual_gf", text)
        self.assertTrue(any(line.endswith(",river") for line in text.splitlines()))
        counts = highres_labels.domain_counts(path)
        self.assertEqual(counts["mining"]["positive"], 1)
        self.assertEqual(counts["river"]["negative"], 1)

    def test_existing_wayback_rows_are_preserved(self):
        path = self.tmp / "verified_labels.csv"
        path.write_text(
            "event_id,sensor,sensor_gsd_m,capture_date,label,stratum,reason_code,"
            "reviewer,note,truth_source,geomorph_history,window_change,"
            "compliance_status\n"
            "OLD1,Wayback-Maxar,0.5,2023-06-05,positive,known_site_ref,MINE_PIT,"
            "old,历史样本,highres_visual_wayback,present,change,unknown\n",
            encoding="utf-8-sig")
        highres_labels.upsert_verified_labels([{
            "event_id": "NEW1", "capture_date": "2026-10-18",
            "label": "confirmed", "reviewer": "审核员", "domain": "river"}], path)
        text = path.read_text(encoding="utf-8-sig")
        self.assertIn("OLD1", text)
        self.assertIn("highres_visual_wayback", text)
        self.assertIn("NEW1", text)
        self.assertIn("domain", text.splitlines()[0])


class HighresProcessorsNewTest(unittest.TestCase):
    def test_preannotate_f07_gate_and_shadow(self):
        gray = np.zeros((160, 160), dtype=float)
        gray[40:60, 20:140] = 0.9
        gray[100:106, 10:150] = 0.15
        ann, ov = hp.pre_annotate_patch(
            gray, gsd_m=0.8, domain="river", before_gray=gray * 0.8,
            solar_elevation_deg_value=30.0)
        self.assertGreater(ann["f02_shadow"]["max_depth_m"], 0)
        self.assertTrue(ann["f07_targets"]["allowed"])
        self.assertEqual(ann["f06_road"]["registration_error_px"], None)
        blocked, _ = hp.pre_annotate_patch(gray, gsd_m=2.0, domain="mining")
        self.assertFalse(blocked["f07_targets"]["allowed"])
        self.assertEqual(blocked["f07_targets"]["boxes"], [])
        unknown, _ = hp.pre_annotate_patch(gray, gsd_m=None, domain="mining")
        self.assertFalse(unknown["f07_targets"]["allowed"])

    def test_overlay_never_overwrites_source(self):
        tmp = Path(tempfile.mkdtemp(prefix="hr-overlay-"))
        try:
            src = tmp / "after_hr.png"
            Image.new("RGB", (40, 40), (30, 60, 90)).save(src)
            with self.assertRaises(ValueError):
                hp.render_preannotation_overlay(str(src), str(src), {})
            mask = np.zeros((40, 40), dtype=bool)
            mask[10:20, 10:20] = True
            hp.render_preannotation_overlay(
                str(src), str(tmp / "preannotated.png"),
                {"shadow_mask": mask, "road_mask": None,
                 "boxes": [{"bbox": [4, 4, 20, 20], "score": 3.0}]},
                header_lines=["GF-2", "0.8 m", "2026-10-18"])
            self.assertTrue((tmp / "preannotated.png").is_file())
            self.assertTrue((tmp / "preannotated.png").stat().st_size > 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class GscloudIngestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gscloud-hr-"))
        self.samples = self.tmp / "samples"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_gsd_three_levels_and_unknown_burn(self):
        self.assertEqual(gscloud._gsd({"dir": Path("GF2_PMS1_E120")}), 0.8)
        self.assertEqual(gscloud._gsd({"dir": Path("GF1_PMS2_E119")}), 2.0)
        self.assertIsNone(gscloud._gsd({"dir": Path("UNKNOWN_PRODUCT")}))
        arr = np.zeros((30, 30), dtype="float32")
        _tif(self.tmp / "x.tif", arr, pixel=0.75)
        self.assertEqual(gscloud._gsd({"dir": Path("UNKNOWN_PRODUCT")},
                                      self.tmp / "x.tif"), 0.75)
        self.assertEqual(gscloud._gsd_label(None), "GSD未知")
        img = self.tmp / "burn.png"
        Image.new("RGB", (10, 10), (0, 0, 0)).save(img)
        gscloud._burn(img, ["未知传感器", gscloud._gsd_label(None), "日期未知"])

    def test_registration_report_q01(self):
        rng = np.random.default_rng(3)
        base = ndi.gaussian_filter(rng.normal(size=(320, 320)), 1.0)
        _tif(self.tmp / "before.tif", base, pixel=0.8)
        _tif(self.tmp / "after_ok.tif", ndi.shift(base, shift=(0.4, 0.4), order=1),
             pixel=0.8)
        _tif(self.tmp / "after_bad.tif", ndi.shift(base, shift=(2.5, 0.0), order=1),
             pixel=0.8)
        ok = gscloud._registration_report(self.tmp / "after_ok.tif",
                                          self.tmp / "before.tif")
        self.assertEqual(ok["method"], "orb_ransac")
        self.assertFalse(ok["q01_triggered"])
        bad = gscloud._registration_report(self.tmp / "after_bad.tif",
                                           self.tmp / "before.tif")
        self.assertTrue(bad["q01_triggered"])
        self.assertGreater(bad["error_px"], 1.0)

    def test_apply_review_writes_state_domain_and_q01(self):
        run_dir = self.tmp / "run"
        patch_dir = run_dir / "patches" / "E1"
        _write(patch_dir / "meta.json", {
            "schema_version": 2, "event_id": "E1", "domain": "river",
            "f07_allowed": True,
            "patches": {"after": {"png": "after_hr.png", "sensor": "GF-2",
                                  "sensor_gsd_m": 0.8,
                                  "capture_date": "2026-10-18",
                                  "sha256": "x"},
                        "before": {"png": "before_hr.png",
                                   "capture_date": "2025-06-01"}},
            "registration": {"method": "orb_ransac", "error_px": 1.4,
                             "q01_triggered": True},
            "pre_annotations": {"status": "generated"},
        })
        csv_path = self.tmp / "review.csv"
        header = ",".join(gscloud.REVIEW_COLUMNS)
        row = ("E1,GF-2 PMS,0.8,2025-06-01,2026-10-18,0.67,,,0.67,1.0,,"
               "confirmed,RIVER_SAND_DREDGER,审核员,可见采砂船,boat")
        csv_path.write_text(header + "\n" + row + "\n", encoding="utf-8")
        old = gscloud.SAMPLES_DIR
        gscloud.SAMPLES_DIR = self.samples
        try:
            result = gscloud.apply_review(csv_path, run_dir)
        finally:
            gscloud.SAMPLES_DIR = old
        self.assertEqual(result["items"], 1)
        payload = json.loads((run_dir / "hr_factors.json").read_text(encoding="utf-8"))
        item = payload["items"]["E1"]
        self.assertEqual(item["domain"], "river")
        self.assertEqual(item["registration_error_px"], 1.4)
        self.assertEqual(item["quality"][0]["id"], "Q01")
        self.assertEqual(item["reviewer"], "审核员")
        state = highres_state.read(run_dir)["items"]["E1"]
        self.assertEqual(state["status"], "reviewed")
        labels = (self.samples / "verified_labels.csv").read_text(encoding="utf-8-sig")
        self.assertIn("positive", labels)
        self.assertIn("highres_visual_gf", labels)
        self.assertTrue(any(line.endswith(",river") for line in labels.splitlines()))

    def test_preview_only_does_not_score(self):
        run_dir = self.tmp / "run-preview"
        _write(run_dir / "patches" / "RIV-1" / "meta.json", {
            "event_id": "RIV-1", "domain": "river", "f07_allowed": False,
            "patches": {"after": {"png": "after_hr.png", "sensor": "GF-1",
                                  "sensor_gsd_m": 2.0,
                                  "capture_date": "2026-10-18"},
                        "before": {"png": "before_hr.png",
                                   "capture_date": "2025-06-01"}},
            "registration": {"error_px": None},
        })
        highres_state.mark_ingested(run_dir, {
            "RIV-1": {"domain": "river", "center_lonlat": [121.0, 37.0],
                      "f07_allowed": False,
                      "patches": {"after": {"sensor": "GF-1", "sensor_gsd_m": 2.0,
                                            "capture_date": "2026-10-18"}}}
        })
        preview = merge._hr_preview(run_dir)
        self.assertIn("RIV-1", preview)
        self.assertFalse(preview["RIV-1"]["f07_allowed"])
        self.assertEqual(preview["RIV-1"]["patches"]["before_hr.png"]["png"],
                         "before_hr.png")


class HrGateAndCommitTest(unittest.TestCase):
    """验证 _validate_hr 新门禁与 commit_highres_run 原子提交。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hr-commit-"))
        self.patches = [
            mock.patch.object(config, "DATA", self.tmp),
            mock.patch.object(yantai_layers, "LAYER_BASE", self.tmp / "layers"),
            mock.patch.object(yantai_layers, "REGISTRY_PATH",
                              self.tmp / "layers" / "registry.json"),
            mock.patch.object(yantai_layers, "RUNS_BASE",
                              self.tmp / "layers" / "runs"),
        ]
        for patcher in self.patches:
            patcher.start()
        yantai_layer_pipeline._ACTIVE = None
        yantai_layer_pipeline._JOBS.clear()

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_hr(self, payload: dict) -> Path:
        path = self.tmp / f"hr-{len(list(self.tmp.glob('hr-*.json')))}.json"
        _write(path, payload)
        return path

    def test_validate_hr_rejects_preannotation_and_missing_reviewer(self):
        base = {"status": "reviewed", "items": {"E1": {
            "sensor": "GF-2", "sensor_gsd_m": 0.8,
            "capture_date": "2026-10-18", "capture_date_before": "2025-06-01",
            "factors": [{"id": "F04", "strength": 1.0, "reviewer": "r"}]}}}
        errors: list[str] = []
        warnings: list[str] = []
        yantai_layers._validate_hr(base, errors, warnings)
        self.assertEqual(errors, [])

        bad = json.loads(json.dumps(base))
        bad["items"]["E1"]["factors"][0]["reviewer"] = None
        errors = []
        yantai_layers._validate_hr(bad, errors, [])
        self.assertTrue(any("reviewer" in e for e in errors), errors)

        pre = json.loads(json.dumps(base))
        pre["items"]["E1"]["factors"][0]["is_preannotation"] = True
        errors = []
        yantai_layers._validate_hr(pre, errors, [])
        self.assertTrue(any("预标注" in e for e in errors), errors)

        date_bad = json.loads(json.dumps(base))
        date_bad["items"]["E1"]["capture_date_before"] = "2026-12-31"
        errors = []
        yantai_layers._validate_hr(date_bad, errors, [])
        self.assertTrue(any("晚于" in e for e in errors), errors)

    def test_commit_run_writes_l7_and_samples_idempotently(self):
        run_id = "gscloud-watch-20261208-120000"
        run_dir = self.tmp / "yantai_gscloud" / run_id
        patch_dir = run_dir / "patches" / "RIV-1"
        patch_dir.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (8, 8), (40, 90, 60)).save(patch_dir / "after_hr.png")
        Image.new("RGB", (8, 8), (30, 70, 50)).save(patch_dir / "before_hr.png")
        _write(patch_dir / "meta.json", {
            "schema_version": 2, "event_id": "RIV-1", "domain": "river",
            "center_lonlat": [121.0, 37.0], "f07_allowed": True,
            "patches": {"before": {"png": "before_hr.png",
                                   "capture_date": "2025-06-01"},
                        "after": {"png": "after_hr.png", "sensor": "GF-2",
                                  "sensor_gsd_m": 0.8,
                                  "capture_date": "2026-10-18"}},
            "registration": {"error_px": 0.4, "q01_triggered": False},
        })
        highres_state.upsert_item(run_dir, "RIV-1", {
            "domain": "river", "sensor": "GF-2", "sensor_gsd_m": 0.8,
            "capture_date": "2026-10-18", "capture_date_before": "2025-06-01",
            "f07_allowed": True, "label": "confirmed",
            "reason_code": "RIVER_SAND_DREDGER", "reviewer": "审核员",
            "note": "可见采砂船", "factors_json": {"F02": 0.67, "F07": 1.0},
        }, status="reviewed")
        with mock.patch.object(yantai_layer_pipeline, "_reanalyze",
                               side_effect=yantai_layer_pipeline.PipelineError(
                                   "L1_optical_change 未激活，测试不重算")):
            result = yantai_layer_pipeline.commit_highres_run(run_id)
        self.assertTrue(result["ok"], result)
        self.assertIn("L1_optical_change", result.get("reanalyze_error", ""))
        self.assertIn("L7_highres_verify", result["slots_changed"])
        entry = yantai_layers.active_entry("L7_highres_verify")
        self.assertIsNotNone(entry)
        hr_path = Path(entry["directory"]) / "hr_factors.json"
        payload = json.loads(hr_path.read_text(encoding="utf-8"))
        item = payload["items"]["RIV-1"]
        self.assertEqual(item["reviewer"], "审核员")
        self.assertTrue(all(f.get("reviewer") for f in item["factors"]))
        self.assertTrue((Path(entry["directory"]) / "patches" / "RIV-1"
                         / "after_hr.png").is_file())
        labels_path = self.tmp / "yantai_samples" / "verified_labels.csv"
        first = labels_path.read_text(encoding="utf-8-sig")
        self.assertEqual(first.count("RIV-1"), 1)
        self.assertIn("positive", first)
        # 幂等：同一事件再次确认后重提交，样本表不产生重复行
        highres_state.upsert_item(run_dir, "RIV-1", {}, status="reviewed")
        with mock.patch.object(yantai_layer_pipeline, "_reanalyze",
                               side_effect=yantai_layer_pipeline.PipelineError("skip")):
            yantai_layer_pipeline.commit_highres_run(run_id)
        second = labels_path.read_text(encoding="utf-8-sig")
        self.assertEqual(second.count("RIV-1"), 1)

    def test_commit_without_reviewed_items_raises(self):
        run_id = "gscloud-empty-20261208"
        run_dir = self.tmp / "yantai_gscloud" / run_id
        run_dir.mkdir(parents=True)
        highres_state.upsert_item(run_dir, "E1", {"domain": "mining"},
                                  status="awaiting_review")
        with self.assertRaises(yantai_layer_pipeline.PipelineError):
            yantai_layer_pipeline.commit_highres_run(run_id)


if __name__ == "__main__":
    unittest.main()

class TwoStageInboxTest(unittest.TestCase):
    """阶段 A：只有原始影像、没有复核表时只入池，不提交 L7。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hr-stage-a-"))
        self.patch = mock.patch.object(config, "DATA", self.tmp)
        self.patch.start()
        self.queue_run = self.tmp / "yantai_gscloud" / "queue-test"
        _write(self.queue_run / "procurement_plan.json", {"items": [{
            "event_id": "GFQ-1", "domain": "mining",
            "center_lonlat": [120.2, 37.2],
            "review_target_date": "2026-06-01",
        }]})
        self.batch = self.tmp / "inbox" / "batch1" / "scene"
        self.batch.mkdir(parents=True)
        (self.batch / "scene.xml").write_text(
            "<root><SensorID>GF2_PMS1</SensorID>"
            "<ReceiveTime>20261018030000</ReceiveTime>"
            "<SolarElevation>35.0</SolarElevation></root>", encoding="utf-8")
        # 中心点经纬度 → EPSG:32651，裁剪窗口落在影像内部
        from pyproj import Transformer

        x, y = Transformer.from_crs("EPSG:4326", "EPSG:32651",
                                    always_xy=True).transform(120.2, 37.2)
        transform = from_origin(x - 400 * 0.8, y + 400 * 0.8, 0.8, 0.8)
        import rasterio

        rng = np.random.default_rng(7)
        base = ndi.gaussian_filter(rng.normal(size=(800, 800)), 1.0)
        pan = self.batch / "GF2_PAN1_scene.tif"
        with rasterio.open(pan, "w", driver="GTiff", height=800, width=800,
                           count=1, dtype="float32", crs="EPSG:32651",
                           transform=transform) as ds:
            ds.write(((base - base.min()) / (np.ptp(base) or 1)).astype("float32"), 1)
        mss = self.batch / "GF2_MSS1_scene.tif"
        with rasterio.open(mss, "w", driver="GTiff", height=200, width=200,
                           count=3, dtype="uint16", crs="EPSG:32651",
                           transform=from_origin(x - 400 * 0.8, y + 400 * 0.8,
                                                 3.2, 3.2)) as ds:
            for band in range(1, 4):
                arr = np.clip(2000 + base[::4, ::4] * 800, 0, 65535)
                ds.write(arr.astype("uint16"), band)

    def tearDown(self):
        self.patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_stage_a_returns_awaiting_review_without_l7(self):
        ctx: dict = {}
        changed, notes = yantai_layer_pipeline._ingest_gscloud_batch(
            self.batch, ["L7_highres_verify"], "",
            run_id="gscloud-watch-stage-a", context=ctx)
        self.assertEqual(changed, [])
        self.assertEqual(ctx.get("status"), "awaiting_review", ctx)
        self.assertGreaterEqual(ctx.get("patches", 0), 1, notes)
        run_dir = self.tmp / "yantai_gscloud" / "gscloud-watch-stage-a"
        self.assertTrue((run_dir / "patches" / "GFQ-1" / "meta.json").is_file())
        meta = json.loads((run_dir / "patches" / "GFQ-1" / "meta.json")
                          .read_text(encoding="utf-8"))
        self.assertEqual(meta["schema_version"], 2)
        self.assertTrue(meta["f07_allowed"])
        self.assertTrue((run_dir / "patches" / "GFQ-1"
                         / "preannotated.png").is_file())
        self.assertIsNone(yantai_layers.active_entry("L7_highres_verify"))
