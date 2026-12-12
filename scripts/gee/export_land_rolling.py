"""方案二 D1：滚动短窗 14 波段陆地统计栅格导出（GEE 像素直拉）。

与 ``scripts/gee/code_editor_yantai_bundle.js`` 的 ``exportLandRaster`` 同口径：
  alarm_scenes / span_days / r_bsi / d_ndvi / BSI / NDVI / MNDWI / NDTI /
  IRON / valid_dates_count / baseline_ndvi / hist_bare_years / first_bare_year /
  base_water_frac（v4 新增：JRC + 2022–2024 基线水体频率掩膜，供本地审计）

目标期 = ``--as-of`` 往前 ``window_days`` 天（60/90，默认读
config_land_thresholds.json）；基线 = 2022-01-01~2024-12-31 同期中值。

GEE 配额受限时 ``getDownloadURL`` 单次有大小上限，因此按 EPSG:32651 固定
20 m 网格分块下载，再按同一 transform 拼回单幅 AOI GeoTIFF，全程不重采样。

用法：
  .venv\\Scripts\\python.exe scripts/gee/export_land_rolling.py \
      --as-of 2026-12-07 --window-days 90 \
      --out data/yantai_gee/inbox/20261207

不写未来日期；``--as-of`` 晚于当天时自动截断到当天。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.gee import gee_common  # noqa: E402
from scripts.gee import water_masks  # noqa: E402

SCALE = 0.0001
BANDS = [
    "alarm_scenes", "span_days", "r_bsi", "d_ndvi", "BSI", "NDVI",
    "MNDWI", "NDTI", "IRON", "valid_dates_count", "baseline_ndvi",
    "hist_bare_years", "first_bare_year", "base_water_frac",
    "target_scene_count",
]
PIXEL_M = 20
GRID_CRS = "EPSG:32651"


def _land_aois(cfg: dict) -> list[dict]:
    """与 GEE 包 LAND_AOIS 一致的陆地 AOI（含 mining_belt / wulonghe_hills）。"""
    wanted = ["zhaoyuan", "laizhou", "mining_belt", "wulonghe_hills",
              "longkou", "penglai", "qixia"]
    out = []
    for key, spec in (cfg.get("aois") or {}).items():
        if key not in wanted:
            continue
        out.append({"id": key, "name": spec.get("name") or key,
                    "bbox": [float(v) for v in spec.get("bbox") or []]})
    out.append({"id": "p07_pilot", "name": "P07 试点对照区",
                "bbox": [120.185, 37.125, 120.245, 37.175]})
    order = {key: i for i, key in enumerate(wanted + ["p07_pilot"])}
    return sorted(out, key=lambda item: order[item["id"]])


def _ee_init(project: str | None):
    import ee

    try:  # 本机 .env 保存 GEE_PROJECT；缺失时仍允许外部环境变量
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
    except ImportError:
        pass
    ee.Initialize(project=project or os.environ.get("GEE_PROJECT") or None)
    return ee


def _mask_land(ee, image):
    scl = image.select("SCL")
    scl_ok = None
    for value in gee_common.THRESHOLDS["land_scl"]:
        term = scl.eq(value)
        scl_ok = term if scl_ok is None else scl_ok.Or(term)
    mndwi = image.expression(
        "(B3 - B11) / (B3 + B11)",
        {"B3": image.select("B3").multiply(SCALE),
         "B11": image.select("B11").multiply(SCALE)},
    )
    mask = (image.select("cs_cdf")
            .gte(gee_common.THRESHOLDS["cloud_score_cdf"])
            .And(scl_ok)
            .And(mndwi.lte(gee_common.THRESHOLDS["land_mndwi_max"])))
    return image.updateMask(mask)


def _add_indices(ee, image):
    b = image.select(["B2", "B3", "B4", "B8", "B11", "B12"]).multiply(SCALE)
    bsi = b.expression(
        "((B11 + B4) - (B8 + B2)) / ((B11 + B4) + (B8 + B2))",
        {"B2": b.select("B2"), "B4": b.select("B4"),
         "B8": b.select("B8"), "B11": b.select("B11")},
    ).rename("BSI")
    ndvi = b.expression("(B8 - B4) / (B8 + B4)",
                        {"B4": b.select("B4"), "B8": b.select("B8")}).rename("NDVI")
    mndwi = b.expression("(B3 - B11) / (B3 + B11)",
                         {"B3": b.select("B3"), "B11": b.select("B11")}).rename("MNDWI")
    ndti = b.expression("(B4 - B3) / (B4 + B3)",
                        {"B3": b.select("B3"), "B4": b.select("B4")}).rename("NDTI")
    iron = b.select("B4").divide(b.select("B2")).rename("IRON")
    return image.addBands([bsi, ndvi, mndwi, ndti, iron])


def _s2_collection(ee, aoi, start: str, end: str):
    s2 = (ee.ImageCollection(gee_common.COLLECTIONS["s2_sr_harmonized"])
          .filterBounds(aoi).filterDate(start, end))
    cs = (ee.ImageCollection(gee_common.COLLECTIONS["cloud_score_plus"])
          .filterBounds(aoi).filterDate(start, end))
    return s2.linkCollection(cs, ["cs_cdf"])


def _summer_bsi(ee, aoi, year: int):
    """2022–2024 逐年夏季 Landsat 合成 BSI（与 GEE 包 summerBsi 同口径）。"""
    start = ee.Date.fromYMD(year, 6, 1)
    end = ee.Date.fromYMD(year, 9, 30)
    specs = [
        ("LANDSAT/LT05/C02/T1_L2", "TM",
         ["SR_B1", "SR_B2", "SR_B3", "SR_B4", "SR_B5", "SR_B7"]),
        ("LANDSAT/LE07/C02/T1_L2", "ETM",
         ["SR_B1", "SR_B2", "SR_B3", "SR_B4", "SR_B5", "SR_B7"]),
        ("LANDSAT/LC08/C02/T1_L2", "OLI",
         ["SR_B2", "SR_B3", "SR_B4", "SR_B5", "SR_B6", "SR_B7"]),
        ("LANDSAT/LC09/C02/T1_L2", "OLI",
         ["SR_B2", "SR_B3", "SR_B4", "SR_B5", "SR_B6", "SR_B7"]),
    ]
    names = ["blue", "green", "red", "nir", "swir1", "swir2"]
    slopes = [0.8474, 0.8483, 0.9047, 0.8462, 0.8937, 0.9071]
    itcps = [0.0003, 0.0088, 0.0061, 0.0412, 0.0254, 0.0172]
    merged = ee.ImageCollection([])
    for collection_id, sensor, bands in specs:
        def prep(img, band_list=bands, sensor_name=sensor):
            sr = img.select(band_list, names).multiply(0.0000275).subtract(0.2)
            if sensor_name != "OLI":
                sr = sr.multiply(ee.Image(slopes)).add(ee.Image(itcps))
            qa = img.select("QA_PIXEL")
            clear = (qa.bitwiseAnd(1 << 1).eq(0)
                     .And(qa.bitwiseAnd(1 << 2).eq(0))
                     .And(qa.bitwiseAnd(1 << 3).eq(0))
                     .And(qa.bitwiseAnd(1 << 4).eq(0))
                     .And(qa.bitwiseAnd(1 << 5).eq(0)))
            bsi = sr.expression(
                "((SWIR1 + RED) - (NIR + BLUE)) / ((SWIR1 + RED) + (NIR + BLUE))",
                {"SWIR1": sr.select("swir1"), "RED": sr.select("red"),
                 "NIR": sr.select("nir"), "BLUE": sr.select("blue")},
            ).rename("LS_BSI")
            return bsi.updateMask(clear)
        col = (ee.ImageCollection(collection_id).filterBounds(aoi)
               .filterDate(start, end)
               .filter(ee.Filter.lt("CLOUD_COVER", 60)).map(prep))
        merged = merged.merge(col)
    return merged.median().rename("LS_BSI")


def _history_bare(ee, aoi, years: list[int], bsi_min: float):
    stack = ee.Image.cat([_summer_bsi(ee, aoi, year).rename(f"y{year}")
                          for year in years])
    flags = stack.gte(bsi_min)
    count = flags.reduce(ee.Reducer.sum()).rename("hist_bare_years")
    year_const = ee.Image.constant(years).rename([f"y{year}" for year in years])
    first = (year_const.updateMask(flags).reduce(ee.Reducer.min())
             .rename("first_bare_year"))
    return ee.Image.cat([count, first])


def _land_stats(ee, aoi, start: str, end: str, baseline: tuple[str, str]):
    baseline_collection = _s2_collection(ee, aoi, baseline[0], baseline[1])
    base_water = water_masks.baseline_water_frac(ee, baseline_collection)
    not_water = (water_masks.hist_water_mask(ee).Not()
                 .And(base_water.lt(
                     gee_common.THRESHOLDS["baseline_water_frac_max"])))
    indexed = _s2_collection(ee, aoi, baseline[0], end).map(
        lambda img: _add_indices(ee, _mask_land(ee, img)).updateMask(not_water))
    start_month = int(ee.Date(start).get("month").getInfo())
    end_month = int(ee.Date(end).get("month").getInfo())
    base = indexed.filterDate(baseline[0], baseline[1])
    if start_month <= end_month:
        base = base.filter(ee.Filter.calendarRange(start_month, end_month, "month"))
    target = indexed.filterDate(start, end)
    base_ndvi = base.select("NDVI").median()
    base_bsi = base.select("BSI").median()

    def condition(img):
        r = img.select("BSI").subtract(base_bsi).rename("r_bsi")
        d_ndvi = img.select("NDVI").subtract(base_ndvi).rename("d_ndvi")
        ok = (r.gt(gee_common.THRESHOLDS["delta_bsi_residual"])
              .And(d_ndvi.lt(gee_common.THRESHOLDS["delta_ndvi"]))
              .And(img.select("BSI").gt(gee_common.THRESHOLDS["bsi_abs"])))
        return img.addBands([r, d_ndvi]).addBands(ok.rename("cond").toInt())

    target_cond = target.map(condition)
    cond_count = target_cond.select("cond").sum().rename("alarm_scenes")
    valid_count = (target.map(lambda img: img.select("BSI").mask().toInt())
                   .sum().rename("valid_dates_count"))
    stamps = target_cond.map(
        lambda img: img.select("cond").selfMask().multiply(
            ee.Number(img.date().difference(ee.Date(start), "day"))
        ).toInt32().rename("stamp"))
    span = (stamps.reduce(ee.Reducer.max())
            .subtract(stamps.reduce(ee.Reducer.min())).rename("span_days"))
    target_stats = (target.select(["BSI", "NDVI", "MNDWI", "NDTI", "IRON"])
                    .median()
                    .rename(["BSI", "NDVI", "MNDWI", "NDTI", "IRON"]))
    history = _history_bare(ee, aoi, gee_common.LAND_THRESHOLDS["history_years"],
                            gee_common.LAND_THRESHOLDS["history_bsi_min"])
    # B6：目标景总数作为 valid_frac 的分母（区域内有效观测 / 全部目标观测）。
    # 常量波段不复制影像，仅记录窗口内参与合成的景数，供本地矢量化换算。
    scene_count = ee.Image.constant(target.size()).rename(
        "target_scene_count").toFloat()
    return ee.Image.cat([
        cond_count,
        span,
        target_cond.select("r_bsi").median().rename("r_bsi"),
        target_cond.select("d_ndvi").median().rename("d_ndvi"),
        target_stats,
        valid_count,
        base_ndvi.rename("baseline_ndvi"),
        history,
        base_water,
        scene_count,
    ]).toFloat()


def _utm_grid(bbox: list[float], pixel_m: int = PIXEL_M) -> dict:
    """WGS84 bbox → EPSG:32651 对齐到 pixel_m 的网格。"""
    from rasterio.warp import transform_bounds

    left, bottom, right, top = transform_bounds(
        "EPSG:4326", GRID_CRS, bbox[0], bbox[1], bbox[2], bbox[3])
    x0 = math.floor(min(left, right) / pixel_m) * pixel_m
    y0 = math.floor(min(bottom, top) / pixel_m) * pixel_m
    x1 = math.ceil(max(left, right) / pixel_m) * pixel_m
    y1 = math.ceil(max(bottom, top) / pixel_m) * pixel_m
    return {"x0": x0, "y0": y0, "x1": x1, "y1": y1}


def _tiles(grid: dict, tile_px: int) -> list[dict]:
    width = int((grid["x1"] - grid["x0"]) / PIXEL_M)
    height = int((grid["y1"] - grid["y0"]) / PIXEL_M)
    out = []
    for row in range(0, height, tile_px):
        for col in range(0, width, tile_px):
            w = min(tile_px, width - col)
            h = min(tile_px, height - row)
            out.append({
                "row": row, "col": col, "width": w, "height": h,
                "x0": grid["x0"] + col * PIXEL_M,
                "y0": grid["y1"] - (row + h) * PIXEL_M,
            })
    return out


def _download_tile(ee, image, tile: dict, *, retries: int = 4) -> bytes:
    import requests

    # getDownloadURL 在同时给 crs + crs_transform + dimensions 时，会按
    # [0,0,w,h] 裁剪出精确网格（region 会被忽略），因此这里不再传 region。
    params = {
        "crs": GRID_CRS,
        "crs_transform": [PIXEL_M, 0, tile["x0"], 0, -PIXEL_M,
                          tile["y0"] + tile["height"] * PIXEL_M],
        "dimensions": [tile["width"], tile["height"]],
        "format": "GEO_TIFF",
    }
    last = None
    for attempt in range(retries):
        print(f"  attempt {attempt + 1}/{retries} …", flush=True)
        try:
            url = image.getDownloadURL(params)
            resp = requests.get(url, timeout=240)
            if resp.status_code == 200 and resp.content[:4] in (b"II*\x00", b"MM\x00*"):
                print(f"  got {len(resp.content) / 1e6:.1f} MB", flush=True)
                return resp.content
            last = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
        print(f"  retry after: {last}", flush=True)
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"tile {tile['row']}/{tile['col']} 下载失败：{last}")


def _mosaic(out_path: Path, grid: dict, tiles: list[dict], blobs: list[bytes]) -> None:
    import rasterio
    from rasterio.transform import Affine

    width = int((grid["x1"] - grid["x0"]) / PIXEL_M)
    height = int((grid["y1"] - grid["y0"]) / PIXEL_M)
    data = np.full((len(BANDS), height, width), np.nan, dtype="float32")
    for tile, blob in zip(tiles, blobs):
        with rasterio.io.MemoryFile(blob) as memfile:
            with memfile.open() as ds:
                arr = ds.read().astype("float32")
                if arr.shape[0] != len(BANDS):
                    raise ValueError(
                        f"tile 波段数 {arr.shape[0]} != {len(BANDS)}")
                row = tile["row"]
                col = tile["col"]
                data[:, row:row + tile["height"],
                     col:col + tile["width"]] = arr
    profile = {
        "driver": "GTiff", "height": height, "width": width,
        "count": len(BANDS), "dtype": "float32", "crs": GRID_CRS,
        "transform": Affine(PIXEL_M, 0, grid["x0"], 0, -PIXEL_M, grid["y1"]),
        "nodata": np.nan, "compress": "deflate", "predictor": 2,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(out_path, "w", **profile) as dst:
        dst.write(data)
        for index, name in enumerate(BANDS, start=1):
            dst.set_band_description(index, name)


def _last_scene_date(ee, aoi, start: str, end: str) -> str | None:
    col = (ee.ImageCollection(gee_common.COLLECTIONS["s2_sr_harmonized"])
           .filterBounds(aoi).filterDate(start, end))
    if col.size().getInfo() == 0:
        return None
    millis = col.aggregate_max("system:time_start").getInfo()
    return ee.Date(millis).format("YYYY-MM-dd").getInfo()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="方案二 D1 陆地 13 波段滚动窗导出")
    parser.add_argument("--as-of", default=date.today().isoformat())
    parser.add_argument("--window-days", type=int,
                        default=int(gee_common.LAND_THRESHOLDS["window_days"]))
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--aoi", action="append", default=None)
    parser.add_argument("--tile-px", type=int, default=480)
    parser.add_argument("--project", default=os.environ.get("GEE_PROJECT") or None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-existing", action="store_true",
                        help="已有同名 AOI 栅格则跳过下载（断点续跑）")
    args = parser.parse_args(argv)

    if args.window_days not in (60, 90):
        parser.error("--window-days 只允许 60 或 90")
    as_of = min(date.fromisoformat(args.as_of), date.today())
    start = (as_of - timedelta(days=args.window_days)).isoformat()
    end = as_of.isoformat()
    tag = end.replace("-", "")
    out_dir = args.out or (ROOT / "data" / "yantai_gee" / "inbox" / tag)

    cfg = gee_common._load_yaml(gee_common.CONFIG_YAML)
    aois = _land_aois(cfg)
    if args.aoi:
        wanted = set(args.aoi)
        aois = [item for item in aois if item["id"] in wanted]
    if not aois:
        print("没有匹配的 AOI", file=sys.stderr)
        return 2

    plan = {
        "as_of": end, "target_start": start, "target_end": end,
        "window_days": args.window_days, "tile_px": args.tile_px,
        "out_dir": str(out_dir), "bands": BANDS,
        "aois": [],
    }
    for spec in aois:
        grid = _utm_grid(spec["bbox"])
        tiles = _tiles(grid, args.tile_px)
        plan["aois"].append({
            "id": spec["id"], "name": spec["name"], "bbox": spec["bbox"],
            "grid": grid, "tiles": len(tiles),
        })
    if args.dry_run:
        print(json.dumps(plan, ensure_ascii=False, indent=1))
        return 0

    ee = _ee_init(args.project)
    baseline = (gee_common.LAND_THRESHOLDS["baseline_start"],
                gee_common.LAND_THRESHOLDS["baseline_end"])
    log = {"plan": plan, "aois": [], "started_at": datetime.now().isoformat()}
    last_dates: list[str] = []
    for spec in aois:
        t0 = time.time()
        aoi = ee.Geometry.Rectangle(spec["bbox"])
        out_path = out_dir / f"{tag}_land_raster_{spec['id']}.tif"
        last_date = _last_scene_date(ee, aoi, start, end)
        if args.skip_existing and out_path.is_file():
            print(f"[{spec['id']}] 已存在，跳过：{out_path}", flush=True)
            if last_date:
                last_dates.append(last_date)
            log["aois"].append({
                "id": spec["id"], "out": str(out_path), "skipped": True,
                "last_scene_date": last_date, "seconds": 0.0,
            })
            continue
        image = _land_stats(ee, aoi, start, end, baseline)
        grid = _utm_grid(spec["bbox"])
        tiles = _tiles(grid, args.tile_px)
        blobs = []
        try:
            for tile in tiles:
                print(f"[{spec['id']}] tile {tile['row']}/{tile['col']} "
                      f"{tile['width']}x{tile['height']}", flush=True)
                blobs.append(_download_tile(ee, image, tile))
            _mosaic(out_path, grid, tiles, blobs)
        except Exception as exc:  # noqa: BLE001
            # 单 AOI 失败（常见：User memory limit exceeded）不阻断其余 AOI；
            # 用更小 --tile-px 重跑该 AOI 即可。
            print(f"[{spec['id']}] 失败：{exc}", flush=True)
            log["aois"].append({
                "id": spec["id"], "out": str(out_path), "error": str(exc)[:500],
                "tiles_planned": len(tiles),
                "seconds": round(time.time() - t0, 1),
            })
            continue
        if last_date:
            last_dates.append(last_date)
        log["aois"].append({
            "id": spec["id"], "out": str(out_path),
            "tiles": len(tiles), "last_scene_date": last_date,
            "seconds": round(time.time() - t0, 1),
        })
        print(f"[{spec['id']}] → {out_path} ({round(time.time() - t0, 1)}s)",
              flush=True)

    data_date = max(last_dates) if last_dates else end
    manifest = {
        "type": "FeatureCollection",
        "name": "manifest_gee",
        "features": [{
            "type": "Feature",
            "geometry": None,
            "properties": {
                "export_tag": tag,
                "data_date": data_date,
                "target_start": start,
                "target_end": end,
                "window_days": args.window_days,
                "window_mode": "rolling",
                "baseline_start": baseline[0],
                "baseline_end": baseline[1],
                "bands": json.dumps(BANDS, ensure_ascii=False),
                "datasets": json.dumps(
                    {"s2": gee_common.COLLECTIONS["s2_sr_harmonized"],
                     "cs_plus": gee_common.COLLECTIONS["cloud_score_plus"]},
                    ensure_ascii=False),
                "scale_offset": "S2_SR_HARMONIZED: DN * 0.0001（不得再减 0.1）",
                "thresholds": json.dumps(gee_common.LAND_THRESHOLDS,
                                         ensure_ascii=False),
                "platform": "gee_pixel_download",
                "crs_display": "EPSG:4326",
                "crs_analysis": GRID_CRS,
                "limitations": json.dumps([
                    "分块 getDownloadURL 拼接，固定 20 m EPSG:32651 网格，无重采样。",
                    "hist_bare_years/first_bare_year 为 2022–2024 逐年夏季 Landsat 口径。",
                    "候选是变化线索，不是违法概率；缺失写 null，不补 0。",
                ], ensure_ascii=False),
            },
        }],
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{tag}_manifest_gee.geojson").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    log["finished_at"] = datetime.now().isoformat()
    (out_dir / f"{tag}_export_log.json").write_text(
        json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"完成：{len(aois)} 个 AOI → {out_dir}，data_date={data_date}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())