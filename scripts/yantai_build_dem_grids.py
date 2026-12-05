"""本地 SRTM 30 m → L5 slope/TPI 20 m 栅格（GEE 队列慢时的等价过渡）。

GEE GLO-30 任务排队过久时，用 AWS Open Data 的 SRTM 1 arcsec（N37E119 /
N37E120）生成同一套 `dem_slope_tpi_utm32651.tif`：
  - 重投影到 EPSG:32651、20 m；
  - slope_deg = atan(|∇DEM|)，单位度；
  - tpi = DEM - 300 m 邻域均值。
生成后复用现有 `terrain_stats.json` 写入 L5 槽位并激活。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_build_dem_grids.py
  .venv\\Scripts\\python.exe scripts/yantai_build_dem_grids.py --no-activate
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import urllib.request
from datetime import date
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TILES = ("N37E119", "N37E120")
BASE_URL = "https://s3.amazonaws.com/elevation-tiles-prod/skadi/N37"
CACHE = ROOT / "data" / "cache" / "srtm"
OUT = ROOT / "data" / "yantai_layers" / "static_merged"
CRS = "EPSG:32651"
RES = 20.0
# 8 个评测 AOI 的并集（WGS84）
UNION_BBOX = (119.85, 37.08, 120.95, 37.90)


def _download(tile: str) -> Path:
    CACHE.mkdir(parents=True, exist_ok=True)
    hgt = CACHE / f"{tile}.hgt"
    if hgt.is_file() and hgt.stat().st_size > 0:
        return hgt
    url = f"{BASE_URL}/{tile}.hgt.gz"
    gz = CACHE / f"{tile}.hgt.gz"
    if not gz.is_file():
        print(f"[srtm] 下载 {url}", flush=True)
        with urllib.request.urlopen(url, timeout=300) as response:
            gz.write_bytes(response.read())
    with gzip.open(gz, "rb") as src, hgt.open("wb") as dst:
        dst.write(src.read())
    print(f"[srtm] 解压 {hgt} ({hgt.stat().st_size} bytes)", flush=True)
    return hgt


def _mosaic(paths: list[Path]):
    import rasterio
    from rasterio.merge import merge

    datasets = [rasterio.open(path) for path in paths]
    try:
        data, transform = merge(datasets, nodata=-32768, dtype="float32")
        crs = datasets[0].crs
    finally:
        for ds in datasets:
            ds.close()
    dem = data[0].astype("float32")
    dem[dem <= -1000] = np.nan
    return dem, transform, crs


def _reproject(dem: np.ndarray, transform, crs):
    import rasterio
    from rasterio.warp import Resampling, calculate_default_transform, reproject
    from rasterio.transform import from_origin

    left, bottom, right, top = rasterio.warp.transform_bounds(
        "EPSG:4326", CRS, *UNION_BBOX)
    left = np.floor(left / RES) * RES
    bottom = np.floor(bottom / RES) * RES
    width = int(np.ceil((right - left) / RES))
    height = int(np.ceil((top - bottom) / RES))
    dst_transform = from_origin(left, bottom + height * RES, RES, RES)
    dst = np.full((height, width), np.nan, dtype="float32")
    reproject(
        source=dem, destination=dst,
        src_transform=transform, src_crs=crs,
        dst_transform=dst_transform, dst_crs=CRS,
        resampling=Resampling.bilinear,
    )
    return dst, dst_transform


def _slope_tpi(dem: np.ndarray, pixel_m: float = RES) -> tuple[np.ndarray, np.ndarray]:
    from scipy import ndimage

    filled = np.where(np.isfinite(dem), dem, 0.0)
    dzdy, dzdx = np.gradient(filled, pixel_m)
    slope = np.degrees(np.arctan(np.hypot(dzdx, dzdy))).astype("float32")
    radius_px = int(round(300.0 / pixel_m))
    smooth = ndimage.uniform_filter(filled, size=2 * radius_px + 1,
                                    mode="nearest")
    tpi = (filled - smooth).astype("float32")
    valid = np.isfinite(dem)
    slope[~valid] = np.nan
    tpi[~valid] = np.nan
    return slope, tpi


def main() -> int:
    parser = argparse.ArgumentParser(description="SRTM → L5 slope/TPI 20 m")
    parser.add_argument("--no-activate", action="store_true")
    args = parser.parse_args()

    paths = [_download(tile) for tile in TILES]
    dem, transform, crs = _mosaic(paths)
    dem_utm, dst_transform = _reproject(dem, transform, crs)
    slope, tpi = _slope_tpi(dem_utm)
    OUT.mkdir(parents=True, exist_ok=True)
    target = OUT / "dem_slope_tpi_utm32651.tif"
    import rasterio

    with rasterio.open(
            target, "w", driver="GTiff", height=dem_utm.shape[0],
            width=dem_utm.shape[1], count=2, dtype="float32", crs=CRS,
            transform=dst_transform, nodata=np.nan, compress="deflate") as ds:
        ds.write(slope, 1)
        ds.write(tpi, 2)
        ds.update_tags(source="SRTM 1arcsec (AWS elevation-tiles-prod)",
                       derived="slope_deg,tpi_300m")
    print(f"[l5] 写出 {target} shape={dem_utm.shape} "
          f"slope_p50={np.nanpercentile(slope, 50):.2f}° "
          f"tpi_p50={np.nanpercentile(tpi, 50):.2f} m", flush=True)

    if args.no_activate:
        return 0
    from app import yantai_layers
    from mining_watch import layer_features

    layers = layer_features.active_layers(refresh=True)
    info = layers.get("L5_terrain_dem")
    if not info:
        raise SystemExit("L5 槽位没有 active 版本，无法复用 terrain_stats.json")
    stats = Path(info["dir"]) / "terrain_stats.json"
    if not stats.is_file():
        raise SystemExit(f"缺少 {stats}")
    result = yantai_layers.write_version(
        "L5_terrain_dem",
        {"dem_slope_tpi_utm32651.tif": target, "terrain_stats.json": stats},
        manifest={
            "source": "local",
            "data_date": date.today().isoformat(),
            "limitations": [
                "SRTM 1 arcsec 派生，20 m 网格为插值结果，不是 20 m 原生 DEM。",
                "TPI 为 DEM 减 300 m 邻域均值，用于平原/丘陵门控。",
            ],
        },
        source="local", data_date=date.today().isoformat())
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())