#!/usr/bin/env python3
"""P07 采石群三维展示数据准备。

AOI: 莱州东南—p07 采石群（烟台预警 mining_belt 样区），
     bbox = [120.185, 37.125, 120.245, 37.175] (WGS84)，约 5.3 x 5.5 km。

产出（out/p07_3d/）：
  dem.tif             Copernicus GLO-30 DEM，UTM 51N，30 m
  dem_grid.json       供 Blender 用的高程网格 + 地理范围
  imagery.png         Esri World Imagery 拼接影像（Web Mercator 瓦片）
  imagery_meta.json   影像四至与来源
  buildings.geojson   OSM 建筑轮廓（WGS84）

数据来源与许可：
  DEM   Copernicus DEM GLO-30 © ESA / Airbus, CC BY 4.0（AWS Open Data）
  影像  Esri World Imagery（仅作可视化底图，注明来源）
  建筑  © OpenStreetMap contributors, ODbL 1.0（Overpass API）
"""
from __future__ import annotations

import io
import json
import math
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import requests
from PIL import Image

from rasterio.crs import CRS
from rasterio.enums import Resampling
from rasterio.transform import from_bounds
from rasterio.warp import calculate_default_transform, reproject
import rasterio

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "out" / "p07_3d"
CACHE = ROOT / "_tmp" / "p07_3d"
OUT.mkdir(parents=True, exist_ok=True)
CACHE.mkdir(parents=True, exist_ok=True)

# 与 web/assets/terrain/p07_site.json 保持一致
WEST, SOUTH, EAST, NORTH = 120.185, 37.125, 120.245, 37.175
AOI_WGS84 = (WEST, SOUTH, EAST, NORTH)

DEM_TILE_URL = (
    "https://copernicus-dem-30m.s3.amazonaws.com/"
    "Copernicus_DSM_COG_10_N37_00_E120_00_DEM/"
    "Copernicus_DSM_COG_10_N37_00_E120_00_DEM.tif"
)

ESRI_TILE = (
    "https://server.arcgisonline.com/ArcGIS/rest/services/"
    "World_Imagery/MapServer/tile/{z}/{y}/{x}"
)
IMG_ZOOM = 18  # 约 0.57 m/px @ lat 37

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "police-rs-p07-3d/1.0 (visualization)"})
# 本机系统代理对大并发不友好，直连数据源
SESSION.trust_env = False


def log(msg: str) -> None:
    print(f"[p07_3d] {msg}", flush=True)


# ------------------------------------------------------------------ DEM
def download_dem() -> Path:
    dst = CACHE / "Copernicus_DSM_COG_10_N37_00_E120_00_DEM.tif"
    if dst.exists() and dst.stat().st_size > 30_000_000:
        log(f"DEM 已缓存: {dst}")
        return dst
    log("下载 Copernicus GLO-30 DEM（33 MB）…")
    with SESSION.get(DEM_TILE_URL, stream=True, timeout=180) as r:
        r.raise_for_status()
        tmp = dst.with_suffix(".part")
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
        tmp.replace(dst)
    log(f"DEM 下载完成: {dst} ({dst.stat().st_size / 1e6:.1f} MB)")
    return dst


def clip_dem(src_path: Path) -> Path:
    """裁剪到 AOI 并重投影到 UTM 51N（EPSG:32651），30 m。"""
    out_tif = OUT / "dem.tif"
    with rasterio.open(src_path) as src:
        window = rasterio.windows.from_bounds(
            WEST, SOUTH, EAST, NORTH, transform=src.transform
        )
        data = src.read(1, window=window)
        win_tf = src.window_transform(window)
        src_crs = src.crs
        nodata = src.nodata

    dst_crs = CRS.from_epsg(32651)
    transform, width, height = calculate_default_transform(
        src_crs, dst_crs, data.shape[1], data.shape[0],
        *rasterio.transform.array_bounds(data.shape[0], data.shape[1], win_tf),
        resolution=30.0,
    )
    dem = np.full((height, width), np.nan, dtype=np.float32)
    reproject(
        source=data.astype(np.float32),
        destination=dem,
        src_transform=win_tf,
        src_crs=src_crs,
        src_nodata=nodata if nodata is not None else -32768,
        dst_transform=transform,
        dst_crs=dst_crs,
        dst_nodata=np.nan,
        resampling=Resampling.bilinear,
    )
    # 保留 NoData=-9999，不再用全区最低值填洞（会把边缘无观测伪装成洼地）
    dem = np.where(np.isfinite(dem), dem, -9999.0)
    valid = dem != -9999.0
    with rasterio.open(
        out_tif, "w", driver="GTiff", height=height, width=width, count=1,
        dtype="float32", crs=dst_crs, transform=transform, nodata=-9999,
        compress="deflate",
    ) as dst:
        dst.write(dem.astype(np.float32), 1)
    log(f"DEM 裁剪: {width}x{height} @30m  UTM51N  高程 "
        f"{dem[valid].min():.1f}~{dem[valid].max():.1f} m  有效 {int(valid.sum())}")

    # 供 Blender 读取的降采样网格（保持 30 m 全分辨率，512 上限以防过大）
    step = max(1, int(math.ceil(max(width, height) / 1024)))
    grid = dem[::step, ::step]
    gh, gw = grid.shape
    grid_valid = grid != -9999.0
    meta = {
        "aoi_wgs84": [WEST, SOUTH, EAST, NORTH],
        "crs": "EPSG:32651",
        "utm_bounds": list(rasterio.transform.array_bounds(height, width, transform)[:4]),
        "width": gw,
        "height": gh,
        "step_m": 30.0 * step,
        "nodata": -9999.0,
        "elev_min": float(grid[grid_valid].min()) if grid_valid.any() else None,
        "elev_max": float(grid[grid_valid].max()) if grid_valid.any() else None,
        "grid": np.round(grid, 1).tolist(),
    }
    # array_bounds 返回 (west, south, east, north)
    w, s, e, n = rasterio.transform.array_bounds(height, width, transform)
    meta["utm_bounds"] = [float(w), float(s), float(e), float(n)]
    (OUT / "dem_grid.json").write_text(
        json.dumps(meta, ensure_ascii=False), encoding="utf-8"
    )
    log(f"高程网格: {gw}x{gh} (步长 {meta['step_m']:.0f} m) -> dem_grid.json")
    return out_tif


# ------------------------------------------------------------------ imagery
def lonlat_to_tile(lon: float, lat: float, z: int) -> tuple[float, float]:
    n = 2.0 ** z
    x = (lon + 180.0) / 360.0 * n
    y = (1.0 - math.log(math.tan(math.radians(lat)) + 1.0 / math.cos(math.radians(lat))) / math.pi) / 2.0 * n
    return x, y


def tile_to_lonlat(x: int, y: int, z: int) -> tuple[float, float]:
    n = 2.0 ** z
    lon = x / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    return lon, lat


def fetch_tile(z: int, x: int, y: int, retries: int = 3) -> tuple[tuple[int, int], Image.Image]:
    key = (x, y)
    f = CACHE / f"esri_{z}_{x}_{y}.jpg"
    if f.exists() and f.stat().st_size > 1000:
        return key, Image.open(f).convert("RGB")
    url = ESRI_TILE.format(z=z, x=x, y=y)
    last = None
    for i in range(retries):
        try:
            r = SESSION.get(url, timeout=30)
            if r.status_code == 200 and len(r.content) > 1000:
                f.write_bytes(r.content)
                return key, Image.open(io.BytesIO(r.content)).convert("RGB")
            if r.status_code == 404:
                break
            last = f"HTTP {r.status_code}"
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
        time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"tile {z}/{x}/{y} failed: {last}")


def build_imagery() -> None:
    x0f, y0f = lonlat_to_tile(WEST, NORTH, IMG_ZOOM)   # 左上
    x1f, y1f = lonlat_to_tile(EAST, SOUTH, IMG_ZOOM)   # 右下
    x0, y0 = int(math.floor(x0f)), int(math.floor(y0f))
    x1, y1 = int(math.floor(x1f)), int(math.floor(y1f))
    cols, rows = x1 - x0 + 1, y1 - y0 + 1
    log(f"影像 z{IMG_ZOOM}: {cols}x{rows} = {cols * rows} 张瓦片")

    mosaic = Image.new("RGB", (cols * 256, rows * 256))
    jobs = [(x, y) for y in range(y0, y1 + 1) for x in range(x0, x1 + 1)]
    done = 0
    with ThreadPoolExecutor(max_workers=12) as pool:
        futs = {pool.submit(fetch_tile, IMG_ZOOM, x, y): (x, y) for x, y in jobs}
        for fut in as_completed(futs):
            (x, y), img = fut.result()
            mosaic.paste(img, ((x - x0) * 256, (y - y0) * 256))
            done += 1
            if done % 100 == 0:
                log(f"  瓦片 {done}/{len(jobs)}")

    # 按四至裁掉边缘
    def px(xf: float, yf: float) -> tuple[float, float]:
        return (xf - x0) * 256.0, (yf - y0) * 256.0

    lx, ty = px(x0f, y0f)
    rx, by = px(x1f, y1f)
    crop = mosaic.crop((int(round(lx)), int(round(ty)), int(round(rx)), int(round(by))))
    # Blender 贴图限制在 8192 长边（约 0.65 m/px），避免显存压力
    if max(crop.size) > 8192:
        scale = 8192 / max(crop.size)
        crop = crop.resize((int(crop.width * scale), int(crop.height * scale)), Image.LANCZOS)
    crop.save(OUT / "imagery.jpg", quality=92)
    crop.save(OUT / "imagery.png")
    meta = {
        "source": "Esri World Imagery",
        "zoom": IMG_ZOOM,
        "aoi_wgs84": [WEST, SOUTH, EAST, NORTH],
        "pixel_m_lon": 156543.03392 * math.cos(math.radians((SOUTH + NORTH) / 2)) / (2 ** IMG_ZOOM),
        "image_px": list(crop.size),
    }
    (OUT / "imagery_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    log(f"影像拼接: {crop.size[0]}x{crop.size[1]} px -> imagery.png")


# ------------------------------------------------------------------ buildings
OVERPASS = "https://overpass-api.de/api/interpreter"


def fetch_buildings() -> None:
    q = f"""
[out:json][timeout:120];
(
  way["building"]({SOUTH},{WEST},{NORTH},{EAST});
  relation["building"]({SOUTH},{WEST},{NORTH},{EAST});
);
out geom tags;
"""
    log("查询 OSM 建筑轮廓（Overpass）…")
    r = SESSION.post(OVERPASS, data={"data": q},
                     headers={"User-Agent": "police-rs-p07-3d/1.0"}, timeout=180)
    r.raise_for_status()
    data = r.json()
    feats = []
    for el in data.get("elements", []):
        tags = el.get("tags", {})
        if el["type"] == "way" and el.get("geometry"):
            ring = [[p["lon"], p["lat"]] for p in el["geometry"]]
            if len(ring) >= 4:
                feats.append({
                    "type": "Feature",
                    "properties": {
                        "id": f"way/{el['id']}",
                        "building": tags.get("building"),
                        "height": tags.get("height"),
                        "levels": tags.get("building:levels"),
                        "name": tags.get("name"),
                    },
                    "geometry": {"type": "Polygon", "coordinates": [ring]},
                })
        elif el["type"] == "relation" and el.get("members"):
            # 简化：把外环成员线段拼成一个多边形（多数 relation 是 multipolygon）
            outer = []
            for m in el["members"]:
                if m.get("role") == "outer" and m.get("geometry"):
                    outer.extend([[p["lon"], p["lat"]] for p in m["geometry"]])
            if len(outer) >= 4:
                feats.append({
                    "type": "Feature",
                    "properties": {"id": f"relation/{el['id']}",
                                   "building": tags.get("building"),
                                   "name": tags.get("name")},
                    "geometry": {"type": "Polygon", "coordinates": [outer]},
                })
    (OUT / "buildings.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "features": feats}, ensure_ascii=False),
        encoding="utf-8",
    )
    log(f"建筑轮廓: {len(feats)} 个 -> buildings.geojson")


if __name__ == "__main__":
    dem_src = download_dem()
    clip_dem(dem_src)
    build_imagery()
    fetch_buildings()
    log("完成")