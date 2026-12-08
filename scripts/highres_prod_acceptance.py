"""生产环境隔离验收：合成 0.8m/2.0m 高分影像跑通阶段 A 与 L7 提交。

所有数据写入临时目录；不触碰 /opt/police/data 的正式槽位与发布。
"""
from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image
from rasterio.transform import from_origin
from scipy import ndimage as ndi

import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config, yantai_layer_pipeline, yantai_layers
from mining_watch import highres_labels, highres_state


def write_queue(root: Path, event_id: str, center: list[float]) -> None:
    run = root / "yantai_gscloud" / "queue-test"
    run.mkdir(parents=True, exist_ok=True)
    (run / "procurement_plan.json").write_text(json.dumps({"items": [{
        "event_id": event_id, "domain": "mining", "center_lonlat": center,
        "review_target_date": "2026-06-01",
    }]}, ensure_ascii=False), encoding="utf-8")


def write_scene(batch: Path, name: str, center: list[float], gsd: float,
                capture: str, sensor: str, shift: tuple[float, float] = (0.0, 0.0)
                ) -> None:
    import rasterio
    from pyproj import Transformer

    d = batch / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "scene.xml").write_text(
        f"<root><SensorID>{sensor}</SensorID>"
        f"<ReceiveTime>{capture.replace('-', '')}030000</ReceiveTime>"
        "<SolarElevation>35.0</SolarElevation></root>", encoding="utf-8")
    x, y = Transformer.from_crs("EPSG:4326", "EPSG:32651",
                                always_xy=True).transform(*center)
    size = 700
    transform = from_origin(x - size * gsd / 2, y + size * gsd / 2, gsd, gsd)
    rng = np.random.default_rng(abs(hash(f"{center}-{sensor}")) % 2**32)
    base = ndi.gaussian_filter(rng.normal(size=(size, size)), 1.0)
    if shift != (0.0, 0.0):
        base = ndi.shift(base, shift=shift, order=1)
    arr = ((base - base.min()) / (np.ptp(base) or 1) * 60000 + 2000).astype("uint16")
    with rasterio.open(d / f"{sensor}_PAN_{name}.tif", "w", driver="GTiff",
                       height=size, width=size, count=1, dtype="uint16",
                       crs="EPSG:32651", transform=transform) as ds:
        ds.write(arr, 1)
    ms_size = size // max(1, int(round(gsd / gsd)))
    ms_transform = from_origin(x - size * gsd / 2, y + size * gsd / 2,
                               gsd * 4, gsd * 4)
    with rasterio.open(d / f"{sensor}_MSS_{name}.tif", "w", driver="GTiff",
                       height=size // 4, width=size // 4, count=3, dtype="uint16",
                       crs="EPSG:32651", transform=ms_transform) as ds:
        small = arr[::4, ::4][: size // 4, : size // 4]
        for band in range(1, 4):
            ds.write(np.clip(small.astype("int32") + band * 500, 0, 65535)
                     .astype("uint16"), band)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="hr-prod-accept-"))
    patchers = [
        mock.patch.object(config, "DATA", tmp),
        mock.patch.object(yantai_layers, "LAYER_BASE", tmp / "layers"),
        mock.patch.object(yantai_layers, "REGISTRY_PATH", tmp / "layers" / "registry.json"),
        mock.patch.object(yantai_layers, "RUNS_BASE", tmp / "layers" / "runs"),
    ]
    for p in patchers:
        p.start()
    yantai_layer_pipeline._ACTIVE = None
    report = {"tmp": str(tmp)}
    try:
        cases = [("GFQ-08", [120.20, 37.20], 0.8, "GF2", "GF-2"),
                 ("GFQ-20", [120.60, 37.40], 2.0, "GF1", "GF-1")]
        for event_id, center, gsd, sensor, label in cases:
            write_queue(tmp, event_id, center)
            batch = tmp / f"inbox-{event_id}" / "scene"
            write_scene(batch, f"{sensor}_20250601", center, gsd, "2025-06-01", sensor)
            write_scene(batch, f"{sensor}_20261018", center, gsd, "2026-10-18",
                        sensor, shift=((0.4, 0.4) if gsd <= 1.0 else (2.5, 0.0)))
            ctx: dict = {}
            run_id = f"gscloud-accept-{event_id}"
            changed, notes = yantai_layer_pipeline._ingest_gscloud_batch(
                batch, ["L7_highres_verify"], "", run_id=run_id, context=ctx)
            run_dir = tmp / "yantai_gscloud" / run_id
            meta = json.loads((run_dir / "patches" / event_id / "meta.json")
                              .read_text(encoding="utf-8"))
            report[event_id] = {
                "stage_a_changed": changed,
                "status": ctx.get("status"),
                "gsd": meta["patches"]["after"]["sensor_gsd_m"],
                "f07_allowed": meta["f07_allowed"],
                "registration": meta["registration"].get("method"),
                "registration_error_px": meta["registration"].get("error_px"),
                "q01": meta["registration"].get("q01_triggered"),
                "preannotated": (run_dir / "patches" / event_id
                                 / "preannotated.png").is_file(),
                "pre_annotations": meta["pre_annotations"].get("status"),
            }
            if gsd <= 1.0:
                highres_state.upsert_item(run_dir, event_id, {
                    "domain": "mining", "sensor": label, "sensor_gsd_m": gsd,
                    "capture_date": "2026-10-18",
                    "capture_date_before": "2025-06-01",
                    "f07_allowed": True, "label": "confirmed",
                    "reason_code": "MINE_PIT", "reviewer": "生产验收",
                    "factors_json": {"F02": 0.67, "F07": 1.0},
                }, status="reviewed")
                with mock.patch.object(
                        yantai_layer_pipeline, "_reanalyze",
                        side_effect=yantai_layer_pipeline.PipelineError("隔离验收不重算")):
                    commit = yantai_layer_pipeline.commit_highres_run(run_id)
                entry = yantai_layers.active_entry("L7_highres_verify")
                labels_text = (tmp / "yantai_samples" / "verified_labels.csv"
                               ).read_text(encoding="utf-8-sig")
                report[event_id].update({
                    "commit_ok": commit.get("ok"),
                    "l7_active": bool(entry),
                    "l7_files": (entry or {}).get("files"),
                    "sample_rows": labels_text.count(event_id),
                    "truth_source_gf": "highres_visual_gf" in labels_text,
                })
            else:
                payload = {"status": "reviewed", "items": {event_id: {
                    "sensor": label, "sensor_gsd_m": gsd,
                    "capture_date": "2026-10-18", "reviewer": "生产验收",
                    "factors": [{"id": "F07", "strength": 1.0, "reviewer": "r"}],
                }}}
                errors: list[str] = []
                yantai_layers._validate_hr(payload, errors, [])
                report[event_id]["f07_rejected"] = any("F07" in e for e in errors)
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0
    finally:
        for p in reversed(patchers):
            p.stop()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())