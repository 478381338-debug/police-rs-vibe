"""GEE 静态辅助栅格导出：L2 动态地类概率 + L5 地形坡度/TPI（WP-2.4）。

导出 8 个评测 AOI 的 20 m GeoTIFF（EPSG:32651，deflate）：
  - L2：`dw_crops_prob.tif`，4 波段 = crops / bare / built / water 生长季（6–9 月）
        2022–2024 年中位数概率；
  - L5：`dem_slope_tpi_utm32651.tif`，2 波段 = slope_deg / tpi（DEM 减
        300 m 邻域均值）。

只使用 2022–2024 基线期与通用 DEM/动态地类，不注入任何 KNOWN_SITES 坐标，
满足评测零泄漏要求。

用法：
  # 只建图校验
  python scripts/gee/export_yantai_static_grids.py --dry-run
  # 提交 16 个任务
  python scripts/gee/export_yantai_static_grids.py
  # 等待并下载
  python scripts/gee/export_yantai_static_grids.py --wait --download
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.gee import gee_common  # noqa: E402

AOIS = [
    {"id": "zhaoyuan", "bbox": [120.30, 37.25, 120.52, 37.45]},
    {"id": "laizhou", "bbox": [119.85, 37.10, 120.18, 37.30]},
    {"id": "mining_belt", "bbox": [120.15, 37.08, 120.36, 37.21]},
    {"id": "wulonghe_hills", "bbox": [120.58, 36.96, 120.76, 37.08]},
    {"id": "longkou", "bbox": [120.35, 37.55, 120.60, 37.75]},
    {"id": "penglai", "bbox": [120.65, 37.70, 120.90, 37.90]},
    {"id": "penglai_core", "bbox": [120.72, 37.78, 120.80, 37.84]},
    {"id": "qixia", "bbox": [120.70, 37.20, 120.95, 37.40]},
    {"id": "A_control", "bbox": [120.06, 37.40, 120.13, 37.47]},
    {"id": "mining_belt", "bbox": [120.15, 37.08, 120.36, 37.21]},
]
CRS = "EPSG:32651"
SCALE_M = 20
TASK_LOG = ROOT / "data" / "yantai_layers" / "static_grid_tasks.json"
DRIVE_API = "https://www.googleapis.com/drive/v3/files"
TERMINAL = {"COMPLETED", "FAILED", "CANCELLED", "CANCELED"}


def l2_image(ee):
    """Dynamic World 2022–2024 生长季概率中位数（4 波段，含水体）。"""
    start, end = "2022-06-01", "2024-09-30"
    dw = ee.ImageCollection("GOOGLE/DYNAMICWORLD/V1").filterDate(start, end)
    dw = dw.filter(ee.Filter.calendarRange(6, 9, "month"))
    return (dw.select(["crops", "bare", "built", "water"])
            .median()
            .rename(["dw_crops_p50", "dw_bare_p50", "dw_built_p50",
                     "dw_water_p50"]))


def l5_image(ee):
    """GLO-30 DEM → slope_deg 与 TPI（DEM - 300 m 邻域均值）。"""
    dem = (ee.ImageCollection("COPERNICUS/DEM/GLO30_2024_1").select("DEM")
           .mosaic()
           .reproject(crs=CRS, scale=SCALE_M))
    slope = ee.Terrain.slope(dem).rename("slope_deg")
    tpi = dem.subtract(dem.focal_mean(radius=300, units="meters")).rename("tpi")
    return ee.Image.cat([slope, tpi])


def _submit(ee, image, description: str, bbox: list[float],
            folder: str, dry_run: bool):
    region = ee.Geometry.Rectangle(bbox)
    if dry_run:
        print(f"[dry-run] {description}: bands={image.bandNames().getInfo()}")
        return None
    task = ee.batch.Export.image.toDrive(
        image=image.toFloat(), description=description,
        fileNamePrefix=description, folder=folder, region=region,
        scale=SCALE_M, crs=CRS, maxPixels=1e13, fileFormat="GeoTIFF")
    task.start()
    print(f"[gee] {description}: task={task.id}")
    return task


def _write_log(rows: list[dict]) -> None:
    TASK_LOG.parent.mkdir(parents=True, exist_ok=True)
    TASK_LOG.write_text(json.dumps({
        "generated_at": date.today().isoformat(), "tasks": rows},
        ensure_ascii=False, indent=2), encoding="utf-8")


def _access_token() -> str:
    import ee.oauth as oauth

    path = Path(os.path.expanduser("~/.config/earthengine/credentials"))
    if not path.is_file():
        raise SystemExit("缺少 GEE 凭据；先运行 earthengine authenticate")
    creds = json.loads(path.read_text(encoding="utf-8"))
    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": creds["refresh_token"],
        "client_id": oauth.CLIENT_ID,
        "client_secret": oauth.CLIENT_SECRET,
    }).encode()
    with urllib.request.urlopen("https://oauth2.googleapis.com/token",
                                data=data, timeout=30) as response:
        return json.load(response)["access_token"]


def _drive_files(token: str, prefix: str) -> list[dict]:
    query = (f"name contains '{prefix}' and trashed = false "
             "and mimeType = 'image/tiff'")
    params = urllib.parse.urlencode({
        "q": query, "pageSize": 1000,
        "fields": "files(id,name,size,modifiedTime)",
    })
    request = urllib.request.Request(f"{DRIVE_API}?{params}",
                                     headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response).get("files") or []


def _download(token: str, file_id: str, name: str, out_dir: Path) -> Path:
    target = out_dir / name
    request = urllib.request.Request(
        f"{DRIVE_API}/{file_id}?alt=media",
        headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=600) as response:
        target.write_bytes(response.read())
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="GEE L2/L5 静态辅助栅格导出")
    parser.add_argument("--drive-folder", default="yantai_static_grids_20261205")
    parser.add_argument("--aois", default="",
                        help="逗号分隔；默认全部 8 个")
    parser.add_argument("--only", default="l2,l5",
                        help="逗号分隔 l2,l5")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--wait", action="store_true")
    parser.add_argument("--poll", type=int, default=60)
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--out", type=Path,
                        default=ROOT / "data" / "yantai_layers" / "static_inbox")
    args = parser.parse_args()

    wanted = [s.strip() for s in args.aois.split(",") if s.strip()]
    specs = [s for s in AOIS if not wanted or s["id"] in wanted]
    if wanted and len(specs) != len(wanted):
        raise SystemExit(f"未知 AOI：{','.join(sorted(set(wanted) - {s['id'] for s in specs}))}")
    only = {s.strip().lower() for s in args.only.split(",") if s.strip()}

    ee = gee_common.ee_init()
    l2 = l2_image(ee) if "l2" in only else None
    l5 = l5_image(ee) if "l5" in only else None
    tasks: list[tuple[dict, str, object]] = []
    for spec in specs:
        if l2 is not None:
            task = _submit(ee, l2, f"L2_dw_crops_prob_{spec['id']}",
                           spec["bbox"], args.drive_folder, args.dry_run)
            if task is not None:
                tasks.append((spec, "L2_dw_crops_prob", task))
        if l5 is not None:
            task = _submit(ee, l5, f"L5_dem_slope_tpi_{spec['id']}",
                           spec["bbox"], args.drive_folder, args.dry_run)
            if task is not None:
                tasks.append((spec, "L5_dem_slope_tpi", task))
    if args.dry_run:
        print(f"[dry-run] {len(specs) * len(only)} 个导出图校验通过，未提交任务。")
        return 0

    rows = []
    for spec, kind, task in tasks:
        status = task.status()
        rows.append({"aoi": spec["id"], "kind": kind, "task_id": task.id,
                     "description": task.config.get("description"),
                     "state": status.get("state"),
                     "error": status.get("error_message")})
    _write_log(rows)
    print(f"[gee] 已登记 {len(rows)} 个任务 -> {TASK_LOG}")

    if args.wait:
        while True:
            pending = [t for _, _, t in tasks
                       if t.status().get("state") in ("READY", "RUNNING")]
            if not pending:
                break
            print(f"[gee] 等待 {len(pending)} 个任务……", flush=True)
            time.sleep(max(args.poll, 10))
        rows = []
        for spec, kind, task in tasks:
            status = task.status()
            rows.append({"aoi": spec["id"], "kind": kind, "task_id": task.id,
                         "description": task.config.get("description"),
                         "state": status.get("state"),
                         "error": status.get("error_message")})
        _write_log(rows)
        failed = sum(1 for row in rows if row["state"] != "COMPLETED")
        print(f"[gee] 结束：{len(rows) - failed} 完成 / {failed} 未完成。")
        if failed:
            return 1

    if args.download:
        if any(task.status().get("state") != "COMPLETED" for _, _, task in tasks):
            print("[gee] 仍有任务未完成，未下载。", file=sys.stderr)
            return 1
        token = _access_token()
        files = _drive_files(token, "L2_dw_crops_prob_") + _drive_files(
            token, "L5_dem_slope_tpi_")
        wanted_names = {task.config.get("description") + ".tif"
                        for _, _, task in tasks}
        matched = [f for f in files if f["name"] in wanted_names]
        args.out.mkdir(parents=True, exist_ok=True)
        for item in sorted(matched, key=lambda row: row["name"]):
            target = _download(token, item["id"], item["name"], args.out)
            print(f"[gee] downloaded {target.name} ({target.stat().st_size} bytes)")
        missing = sorted(wanted_names - {f["name"] for f in matched})
        if missing:
            print("[gee] 未找到：" + ", ".join(missing), file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())