"""GEE 河道窄带真实像素取数（实施方案 §2.1 路径 A/B）。

设计：
- 绑定 GEE 项目（默认 `apmcm-hengzhou`，可用 `GEE_PROJECT` 覆盖）；
- 只拉河道中心线左右 `--buffer-m` 缓冲带，按河段/日期切 tile；
- 路径 A：`ee.data.computePixels` 直接 HTTPS 拉 10 m GeoTIFF，无需 Drive；
- 路径 B：像素超限时退回 `ee.batch.Export.image.toDrive`（--mode drive）；
- 数据集：S2 SR Harmonized + Cloud Score+、S1 GRD 同轨、JRC GSW、
  Copernicus DEM GLO30、MERIT HAND、GPM IMERG 7 天降水、VIIRS 月夜光。

不伪造数据：没有 GEE 凭据时 `--dry-run` 只输出请求计划，不写出任何影像。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.gee import gee_common  # noqa: E402

DEFAULT_PROJECT = "apmcm-hengzhou"
PIXEL_M = 10
MAX_PIXELS_PER_REQUEST = 1_200_000
# getDownloadURL 单请求上限 32 MB（服务端按 ~50 MB 报文硬限）：S2 8 波段
# float32 在 1.2M px 约 38 MB，已留余量；2 波段 S1 只会切得更碎，安全。

DATASETS = {
    "s2": "COPERNICUS/S2_SR_HARMONIZED",
    "cs_plus": "GOOGLE/CLOUD_SCORE_PLUS/V1/S2_HARMONIZED",
    "s1": "COPERNICUS/S1_GRD",
    "jrc": "JRC/GSW1_4/GlobalSurfaceWater",
    "dem": "COPERNICUS/DEM/GLO30",
    "hand": "MERIT/Hydro/v1_0_1",
    "gpm": "NASA/GPM_L3/IMERG_V07",
    "era5": "ECMWF/ERA5_LAND/DAILY_AGGR",
    "viirs": "NOAA/VIIRS/DNB/MONTHLY_V1/VCMSLCFG",
}

S2_BANDS = ["B2", "B3", "B4", "B5", "B8", "B11", "B12", "SCL"]
OUT_BANDS = {
    "s2": ["B2", "B3", "B4", "B5", "B8", "B11", "B12", "SCL"],
    "s1": ["VV", "VH"],
    "static": ["occurrence", "seasonality", "elevation", "slope", "hnd"],
    "rain": ["rain_7d_mm"],
    "viirs": ["avg_rad", "cf_cvg"],
}


# ------------------------------------------------------------------ 几何/网格
def segment_grid(line_lonlat: list[list[float]], buffer_m: float = 300.0,
                 pixel_m: float = PIXEL_M) -> dict[str, Any]:
    """由河道中心线生成 UTM 网格：bbox、宽高、仿射变换。"""
    from shapely.geometry import LineString
    from shapely.ops import transform as shp_transform

    try:
        from pyproj import Transformer

        to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
        to_wgs = Transformer.from_crs("EPSG:32651", "EPSG:4326", always_xy=True)
        line = LineString(line_lonlat)
        corridor = shp_transform(to_utm.transform, line).buffer(buffer_m, cap_style=2)
        wgs = shp_transform(to_wgs.transform, corridor)
        bbox_wgs84 = list(wgs.bounds)
    except ImportError:
        from rasterio.warp import transform as rio_transform

        xs = [p[0] for p in line_lonlat]
        ys = [p[1] for p in line_lonlat]
        tx, ty = rio_transform("EPSG:4326", "EPSG:32651", xs, ys)
        corridor = LineString(list(zip(tx, ty))).buffer(buffer_m, cap_style=2)
        minx, miny, maxx, maxy = corridor.bounds
        lons, lats = rio_transform("EPSG:32651", "EPSG:4326", [minx, maxx], [miny, maxy])
        bbox_wgs84 = [min(lons), min(lats), max(lons), max(lats)]
    minx, miny, maxx, maxy = corridor.bounds
    width = max(1, int(math.ceil((maxx - minx) / pixel_m)))
    height = max(1, int(math.ceil((maxy - miny) / pixel_m)))
    return {
        "bbox_utm": [minx, miny, maxx, maxy],
        "bbox_wgs84": bbox_wgs84,
        "width": width,
        "height": height,
        "pixel_m": pixel_m,
        "buffer_m": buffer_m,
        "affine": {
            "scaleX": pixel_m, "shearX": 0, "translateX": minx,
            "shearY": 0, "scaleY": -pixel_m, "translateY": maxy,
        },
    }


def split_tiles(grid: dict[str, Any], max_pixels: int = MAX_PIXELS_PER_REQUEST) -> list[dict]:
    """把河段网格切成不超过单次 computePixels 像素上限的瓦片。"""
    width, height = grid["width"], grid["height"]
    if width * height <= max_pixels:
        return [{"width": width, "height": height,
                 "translation": [grid["bbox_utm"][0], grid["bbox_utm"][3]]}]
    # 优先按长边切
    tiles = []
    if width >= height:
        max_w = max(1, max_pixels // height)
        cols = int(math.ceil(width / max_w))
        tile_w = int(math.ceil(width / cols))
        for c in range(cols):
            w = min(tile_w, width - c * tile_w)
            if w <= 0:
                continue
            tiles.append({
                "width": w, "height": height,
                "translation": [grid["bbox_utm"][0] + c * tile_w * grid["pixel_m"],
                                grid["bbox_utm"][3]],
            })
    else:
        max_h = max(1, max_pixels // width)
        rows = int(math.ceil(height / max_h))
        tile_h = int(math.ceil(height / rows))
        for r in range(rows):
            h = min(tile_h, height - r * tile_h)
            if h <= 0:
                continue
            tiles.append({
                "width": width, "height": h,
                "translation": [grid["bbox_utm"][0],
                                grid["bbox_utm"][3] - r * tile_h * grid["pixel_m"]],
            })
    return tiles


def date_windows(target: str, baseline_shift_years: int = 1,
                 half_window_days: int = 5,
                 cap_end: str | None = None) -> dict[str, list[str]]:
    """目标期与前一年同季节基线；禁止冬夏混比。

    ``cap_end`` 给定时窗口终点不越过该日期，避免把未来日期写进观测/清单。
    """
    day = datetime.strptime(target, "%Y-%m-%d").date()
    try:
        baseline = day.replace(year=day.year - int(baseline_shift_years))
    except ValueError:  # 2 月 29 日
        baseline = day.replace(year=day.year - int(baseline_shift_years), day=28)
    cap = datetime.strptime(cap_end, "%Y-%m-%d").date() if cap_end else None

    def window(center: date) -> list[str]:
        start = center - timedelta(days=half_window_days)
        end = center + timedelta(days=half_window_days)
        if cap is not None:
            end = min(end, cap)
        return [start.isoformat(), (end + timedelta(days=1)).isoformat()]

    return {"target": window(day), "baseline": window(baseline),
            "target_date": day.isoformat(), "baseline_date": baseline.isoformat()}


# ---------------------------------------------------------------- 请求计划
def build_request_plan(rivers: list[dict], dates: list[str], *,
                       buffer_m: float = 300.0, cloud_max: float = 40.0,
                       baseline_shift_years: int = 1,
                       half_window_days: int = 5,
                       select_mode: str = "composite",
                       mode: str = "pixel") -> dict[str, Any]:
    """生成可复核的取数清单（不连网）。"""
    plan = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "platform": "gee",
        "project": DEFAULT_PROJECT,
        "mode": mode,
        "datasets": DATASETS,
        "cloud_max": cloud_max,
        "buffer_m": buffer_m,
        "half_window_days": half_window_days,
        "select_mode": select_mode,
        "segments": [],
        "limitations": [
            "S2 SWIR B11/B12 原生 20 m，10 m 网格为双线性重采样，不宣称真实 10 m SWIR。",
            "S1 仅使用同 relativeOrbitNumber 的 IW GRD，禁止升降轨混用。",
            "GPM/ERA5 与 VIIRS 为格点/月产品，空间分辨率低于 10 m，只作旁证。",
            "没有有效像元处写 gap，不补 0。",
        ],
    }
    for river in rivers:
        grid = segment_grid(river["line_lonlat"], buffer_m)
        tiles = split_tiles(grid)
        item = {
            "segment_id": river["id"],
            "segment_name": river["name"],
            "grid": grid,
            "tiles": tiles,
            "requests": [],
        }
        for target in dates:
            windows = date_windows(target, baseline_shift_years, half_window_days,
                                     cap_end=date.today().isoformat())
            for role in ("baseline", "target"):
                item["requests"].append({
                    "segment_id": river["id"],
                    "role": role,
                    "date": windows[f"{role}_date"],
                    "window": windows[role],
                    "datasets": ["s2", "cs_plus", "s1", "gpm", "viirs"],
                    "file": f"{river['id']}/{windows['target_date']}/{role}.tif",
                })
        plan["segments"].append(item)
    return plan


# ------------------------------------------------------------------ EE 构建
def _mask_s2(ee, image):
    cs = ee.Image(image.get("cs_plus"))
    scl = image.select("SCL")
    clear = cs.select("cs_cdf").gte(gee_common.THRESHOLDS["cloud_score_cdf"])
    keep = scl.eq(4).Or(scl.eq(5)).Or(scl.eq(6)).Or(scl.eq(7))  # 保留水体
    return image.updateMask(clear.And(keep))


def _join_cs(ee, s2):
    cs = ee.ImageCollection(DATASETS["cs_plus"])
    joined = ee.Join.saveFirst("cs_plus").apply(
        s2, cs, ee.Filter.equals(leftField="system:index", rightField="system:index"))
    return ee.ImageCollection(joined)


def _s2_composite(ee, geom, window: list[str], cloud_max: float,
                  select_mode: str = "composite",
                  target_date: str | None = None):
    start, end = window
    collection = (ee.ImageCollection(DATASETS["s2"])
                  .filterBounds(geom)
                  .filterDate(start, end)
                  .filter(ee.Filter.lte("CLOUDY_PIXEL_PERCENTAGE", cloud_max)))
    joined = _join_cs(ee, collection).map(lambda img: _mask_s2(ee, img))
    if select_mode == "nearest_low_cloud" and target_date:
        # D2.2 多期：先按“离目标日最近”再按云量排序，保证 5–10 天间隔的
        # 各期落到不同过境景；纯 lowest_cloud 在重叠窗口里会反复选中同一景。
        # ee.Collection.sort 只接受单个属性名，这里合成一个数值键。
        def add_dist(img):
            dist = img.date().difference(ee.Date(target_date), "day").abs()
            cloud = ee.Number(img.get("CLOUDY_PIXEL_PERCENTAGE"))
            return img.set({
                "date_dist": dist,
                "select_key": dist.multiply(1000).add(cloud),
            })
        selected = joined.map(add_dist).sort("select_key").limit(1)
        image = selected.select(S2_BANDS).first().clip(geom)
        scenes = selected.aggregate_array("system:index")
    elif select_mode == "lowest_cloud":
        # D2.1：±15 天窗口内按云量最低自动选景，避免多期中值把短暂采砂/
        # 泥沙羽流抹平；窗口内无景时仍由调用方写 gap，不补 0。
        selected = joined.sort("CLOUDY_PIXEL_PERCENTAGE").limit(1)
        image = selected.select(S2_BANDS).first().clip(geom)
        scenes = selected.aggregate_array("system:index")
    else:
        image = joined.select(S2_BANDS).median().clip(geom)
        scenes = joined.aggregate_array("system:index")
    # 中值/单景都可能保持 float64；不转 float32 会让 0.85M px × 8 band 请求
    # 达到 ~54 MB 而超 50 MB 报文上限（2026-12-07 实测 composite 失败原因）。
    return image.toFloat(), scenes, collection.size()


def _s1_composite(ee, geom, window: list[str]):
    start, end = window
    base = (ee.ImageCollection(DATASETS["s1"])
            .filterBounds(geom)
            .filterDate(start, end)
            .filter(ee.Filter.eq("instrumentMode", "IW"))
            .filter(ee.Filter.listContains("transmitterReceiverPolarisation", "VV")))
    # 同轨配对：取第一景的轨道号，只保留同 relativeOrbitNumber 的场景
    orbit = base.first().get("relativeOrbitNumber_start")
    pass_dir = base.first().get("orbitProperties_pass")
    same = base.filter(ee.Filter.eq("relativeOrbitNumber_start", orbit)) \
               .filter(ee.Filter.eq("orbitProperties_pass", pass_dir))
    image = same.select(["VV", "VH"]).median().clip(geom).toFloat()
    return image, same.aggregate_array("system:index"), orbit, pass_dir


def _static_image(ee, geom):
    jrc = ee.Image(DATASETS["jrc"]).select(["occurrence", "seasonality"])
    # GLO30 是 ImageCollection（含 _AVE/_MED），不是 Image；先 mosaic 再取 DEM。
    dem = (ee.ImageCollection(DATASETS["dem"]).select("DEM")
           .mosaic().rename("elevation"))
    slope = ee.Terrain.slope(dem).rename("slope")
    hand = ee.Image(DATASETS["hand"]).select("hnd").rename("hnd")
    return ee.Image.cat([jrc, dem, slope, hand]).clip(geom)


def _rain_image(ee, geom, target: str):
    end = ee.Date(target).advance(1, "day")
    start = end.advance(-7, "day")
    collection = (ee.ImageCollection(DATASETS["gpm"])
                  .filterDate(start, end)
                  .filterBounds(geom))
    # IMERG precipitation 为 mm/hr，30 分钟一景：先求和再乘 0.5
    total = collection.select("precipitation").sum().multiply(0.5).rename("rain_7d_mm")
    return total.clip(geom)


def _viirs_image(ee, geom, target: str):
    day = ee.Date(target)
    start = day.advance(-35, "day")
    collection = (ee.ImageCollection(DATASETS["viirs"])
                  .filterDate(start, day.advance(1, "day"))
                  .filterBounds(geom))
    image = collection.select(["avg_rad", "cf_cvg"]).median().clip(geom)
    return image


def _pixel_grid(grid: dict, tile: dict) -> dict:
    return {
        "dimensions": {"width": int(tile["width"]), "height": int(tile["height"])},
        "crsCode": "EPSG:32651",
        "affineTransform": {
            "scaleX": grid["pixel_m"], "shearX": 0,
            "translateX": float(tile["translation"][0]),
            "shearY": 0, "scaleY": -grid["pixel_m"],
            "translateY": float(tile["translation"][1]),
        },
    }


def _write_pixels(ee, image, grid, tile, band_ids: list[str], dst: Path) -> Path:
    import ee as ee_module  # 仅此函数需要

    dst.parent.mkdir(parents=True, exist_ok=True)
    payload = ee_module.data.computePixels({
        "expression": image.select(band_ids),
        "fileFormat": "GEO_TIFF",
        "grid": _pixel_grid(grid, tile),
        "bandIds": band_ids,
    })
    dst.write_bytes(payload)
    return dst


def _drive_export(ee, image, grid, band_ids: list[str], *, run_id: str,
                  segment_id: str, role: str, folder: str) -> str:
    task = ee.batch.Export.image.toDrive(
        image=image.select(band_ids),
        description=f"{run_id}-{segment_id}-{role}",
        folder=folder,
        fileNamePrefix=f"{run_id}/river_stack/{segment_id}/{role}",
        region=ee.Geometry.Rectangle(grid["bbox_utm"], proj="EPSG:32651", geodesic=False),
        scale=grid["pixel_m"],
        crs="EPSG:32651",
        maxPixels=int(1e10),
    )
    task.start()
    return task.id


# -------------------------------------------------------------------- 主流程
def run_pixel(run_id: str, rivers: list[dict], dates: list[str], *,
              project: str, out_dir: Path, buffer_m: float, cloud_max: float,
              baseline_shift_years: int, half_window_days: int = 5,
              select_mode: str = "composite") -> dict:
    import ee  # noqa: F401

    try:
        ee.Initialize(project=project)
    except Exception as exc:
        raise SystemExit(
            f"GEE 初始化失败：{exc}\n"
            "请配置 GEE_PROJECT 与 GOOGLE_APPLICATION_CREDENTIALS，"
            "或执行 earthengine authenticate。"
        ) from exc

    summary: dict[str, Any] = {"run_id": run_id, "platform": "gee", "files": [],
                               "segments": {}, "limitations": []}
    for river in rivers:
        grid = segment_grid(river["line_lonlat"], buffer_m)
        geom = ee.Geometry.Rectangle(grid["bbox_utm"], proj="EPSG:32651", geodesic=False)
        seg_dir = out_dir / river["id"]
        for target in dates:
            windows = date_windows(target, baseline_shift_years, half_window_days,
                                     cap_end=date.today().isoformat())
            for role in ("baseline", "target"):
                window = windows[role]
                meta: dict[str, Any] = {
                    "segment_id": river["id"], "role": role,
                    "target_date": windows["target_date"],
                    "date": windows[f"{role}_date"], "window": window,
                    "half_window_days": half_window_days,
                    "select_mode": select_mode,
                    "grid": grid,
                }
                date_dir = seg_dir / windows["target_date"]
                date_dir.mkdir(parents=True, exist_ok=True)
                # S2
                try:
                    s2, scenes, count = _s2_composite(ee, geom, window, cloud_max,
                                                      select_mode,
                                                      windows[f"{role}_date"])
                    if int(count.getInfo()) == 0:
                        meta["s2"] = {"status": "gap", "reason": "窗口内无低于云量阈值的 S2 景"}
                    else:
                        tiles = split_tiles(grid)
                        for index, tile in enumerate(tiles):
                            dst = date_dir / f"{role}_s2_t{index:02d}.tif"
                            _write_pixels(ee, s2, grid, tile, S2_BANDS, dst)
                            summary["files"].append(str(dst))
                        meta["s2"] = {"status": "ok", "scenes": scenes.getInfo(),
                                      "tiles": len(tiles)}
                except Exception as exc:  # noqa: BLE001
                    meta["s2"] = {"status": "failed", "error": str(exc)[:300]}
                # S1
                try:
                    s1, scenes, orbit, pass_dir = _s1_composite(ee, geom, window)
                    if int(scenes.length().getInfo()) == 0:
                        meta["s1"] = {"status": "gap", "reason": "窗口内无同轨 S1 GRD"}
                    else:
                        tiles = split_tiles(grid)
                        for index, tile in enumerate(tiles):
                            dst = date_dir / f"{role}_s1_t{index:02d}.tif"
                            _write_pixels(ee, s1, grid, tile, ["VV", "VH"], dst)
                            summary["files"].append(str(dst))
                        meta["s1"] = {"status": "ok", "scenes": scenes.getInfo(),
                                      "relative_orbit": orbit.getInfo(),
                                      "pass": pass_dir.getInfo(), "tiles": len(tiles)}
                except Exception as exc:  # noqa: BLE001
                    meta["s1"] = {"status": "failed", "error": str(exc)[:300]}
                # 静态图层（每段只写一次；大流域按瓦片写入）
                if not list(seg_dir.glob("static*.tif")):
                    try:
                        static = _static_image(ee, geom)
                        for index, tile in enumerate(split_tiles(grid)):
                            static_path = seg_dir / f"static_t{index:02d}.tif"
                            _write_pixels(
                                ee, static, grid, tile,
                                ["occurrence", "seasonality", "elevation", "slope", "hnd"],
                                static_path)
                            summary["files"].append(str(static_path))
                        meta["static"] = {"status": "ok", "tiles": len(split_tiles(grid))}
                    except Exception as exc:  # noqa: BLE001
                        meta["static"] = {"status": "failed", "error": str(exc)[:300]}
                # 降水只取目标期；夜光取两期用于增量旁证（均按瓦片写）
                if role == "target":
                    try:
                        rain = _rain_image(ee, geom, windows["target_date"])
                        tiles = split_tiles(grid)
                        for index, tile in enumerate(tiles):
                            dst = date_dir / f"rain_7d_t{index:02d}.tif"
                            _write_pixels(ee, rain, grid, tile, ["rain_7d_mm"], dst)
                            summary["files"].append(str(dst))
                        meta["rain"] = {"status": "ok", "tiles": len(tiles)}
                    except Exception as exc:  # noqa: BLE001
                        meta["rain"] = {"status": "failed", "error": str(exc)[:300]}
                try:
                    viirs = _viirs_image(ee, geom, windows[f"{role}_date"])
                    tiles = split_tiles(grid)
                    for index, tile in enumerate(tiles):
                        dst = date_dir / f"{role}_viirs_t{index:02d}.tif"
                        _write_pixels(ee, viirs, grid, tile, ["avg_rad", "cf_cvg"], dst)
                        summary["files"].append(str(dst))
                    meta["viirs"] = {"status": "ok", "tiles": len(tiles)}
                except Exception as exc:  # noqa: BLE001
                    meta["viirs"] = {"status": "failed", "error": str(exc)[:300]}
                (date_dir / f"{role}_meta.json").write_text(
                    json.dumps(meta, ensure_ascii=False, indent=1, default=str),
                    encoding="utf-8")
                summary["segments"].setdefault(river["id"], {})[role] = meta
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GEE 河道窄带真实像素取数")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--project", default=os.environ.get("GEE_PROJECT") or DEFAULT_PROJECT)
    parser.add_argument("--dates", default="",
                        help="目标日期，逗号分隔；留空则用今天")
    parser.add_argument("--segments", default="",
                        help="河段 id 逗号分隔；留空为全部 rivers.json")
    parser.add_argument("--rivers-json", type=Path, default=None,
                        help="河段定义文件；默认 gee_common（OSM，含王河）。"
                             "D2 三条重点河道用 data/yantai_rs/rivers_static.json")
    parser.add_argument("--buffer-m", type=float, default=300.0)
    parser.add_argument("--cloud-max", type=float, default=40.0)
    parser.add_argument("--half-window-days", type=int, default=5,
                        help="选景回溯半窗天数；D2.1 河道补洞用 15")
    parser.add_argument("--select-mode",
                        choices=("composite", "lowest_cloud", "nearest_low_cloud"),
                        default="composite",
                        help="lowest_cloud：窗口内云量最低；nearest_low_cloud："
                             "先取离目标日最近、再按云量（多期时序用）")
    parser.add_argument("--baseline-shift-years", type=int, default=1)
    parser.add_argument("--mode", choices=("pixel", "drive", "plan"), default="pixel")
    parser.add_argument("--drive-folder", default="yantai-river")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if not tree_ok(args.run_id):
        print(f"非法 run_id：{args.run_id}", file=sys.stderr)
        return 2
    if args.rivers_json:
        from scripts.run_river_pipeline import load_rivers as _load_rivers

        rivers = _load_rivers(args.rivers_json)
    else:
        rivers = gee_common.build_aois()["rivers"]
    if args.segments:
        wanted = {x.strip() for x in args.segments.split(",") if x.strip()}
        rivers = [r for r in rivers if r["id"] in wanted]
    if not rivers:
        print("没有匹配的河段；检查 data/yantai_rs/rivers.json", file=sys.stderr)
        return 2
    dates = [x.strip() for x in args.dates.split(",") if x.strip()] or [date.today().isoformat()]

    out_dir = args.out or (gee_common.GEE_BASE / args.run_id / "river_stack")
    plan = build_request_plan(rivers, dates, buffer_m=args.buffer_m,
                              cloud_max=args.cloud_max,
                              baseline_shift_years=args.baseline_shift_years,
                              half_window_days=args.half_window_days,
                              select_mode=args.select_mode,
                              mode=args.mode)
    plan["project"] = args.project
    if args.mode == "plan" or args.dry_run:
        print(json.dumps(plan, ensure_ascii=False, indent=1))
        return 0

    if args.mode == "drive":
        import ee

        try:
            ee.Initialize(project=args.project)
        except Exception as exc:
            raise SystemExit(f"GEE 初始化失败：{exc}") from exc
        tasks = []
        for river in rivers:
            grid = segment_grid(river["line_lonlat"], args.buffer_m)
            geom = ee.Geometry.Rectangle(grid["bbox_utm"], proj="EPSG:32651", geodesic=False)
            for target in dates:
                windows = date_windows(target, args.baseline_shift_years,
                                       args.half_window_days,
                                       cap_end=date.today().isoformat())
                for role in ("baseline", "target"):
                    s2, _, count = _s2_composite(ee, geom, windows[role],
                                                 args.cloud_max,
                                                 args.select_mode,
                                                 windows[f"{role}_date"])
                    if int(count.getInfo()) > 0:
                        tasks.append(_drive_export(
                            ee, s2, grid, S2_BANDS, run_id=args.run_id,
                            segment_id=river["id"], role=f"{windows['target_date']}-{role}",
                            folder=args.drive_folder))
                    s1, scenes, _, _ = _s1_composite(ee, geom, windows[role])
                    if int(scenes.length().getInfo()) > 0:
                        tasks.append(_drive_export(
                            ee, s1, grid, ["VV", "VH"], run_id=args.run_id,
                            segment_id=river["id"], role=f"{windows['target_date']}-{role}-s1",
                            folder=args.drive_folder))
        print(json.dumps({"tasks": tasks, "note": "任务已提交，用 rclone 下载后运行 yantai_gee_ingest"},
                         ensure_ascii=False))
        return 0

    summary = run_pixel(args.run_id, rivers, dates, project=args.project,
                        out_dir=out_dir, buffer_m=args.buffer_m,
                        cloud_max=args.cloud_max,
                        baseline_shift_years=args.baseline_shift_years,
                        half_window_days=args.half_window_days,
                        select_mode=args.select_mode)
    summary["generated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "manifest.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"GEE 河道像素写入 {out_dir}：{len(summary['files'])} 个文件")
    return 0


def tree_ok(run_id: str) -> bool:
    from mining_watch.multisource import run_id_ok

    return run_id_ok(run_id)


if __name__ == "__main__":
    raise SystemExit(main())