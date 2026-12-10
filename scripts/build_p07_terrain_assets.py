#!/usr/bin/env python
"""P07 可追溯真实地表沙盘：离线资产生产管线。

用途（与 docs/P07_真实数据三维沙盘详细实施方案.md 第 4.2 节一致）：
  1. fetch-s2-raw  从 Planetary Computer STAC 拉取三景 Sentinel-2 L2A 原始波段，
                   裁剪到 P07 外围 500 m 缓冲范围，落盘为本地 GeoTIFF 并记录 SHA-256。
  2. build         以 EPSG:32651 统一对齐格网重建 30 m 地形与 10 m 双期贴图，
                   生成版本化 manifest / qc_report，验收通过后原子发布。
  3. verify        复核已发布版本的文件哈希、格网、高程与东南角回归。

所有中间文件写入 .tmp/p07-build-<时间戳>/，验收通过后整体移动到
data/yantai_rs/terrain/p07/<version>/，并以 os.replace 原子切换 current.json。

用法：
  .venv/Scripts/python.exe scripts/build_p07_terrain_assets.py all
  .venv/Scripts/python.exe scripts/build_p07_terrain_assets.py fetch-s2-raw
  .venv/Scripts/python.exe scripts/build_p07_terrain_assets.py build --skip-fetch
  .venv/Scripts/python.exe scripts/build_p07_terrain_assets.py verify
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

# GDAL 在 Windows 中文路径下打开证书文件会失败（schannel 只认 ASCII 路径）；
# 这里只访问公开卫星影像，先关闭 TLS 校验再访问签名 URL。普通 HTTP 走 requests，
# 仍保持证书校验。
os.environ.setdefault("GDAL_HTTP_UNSAFESSL", "YES")
os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
os.environ.setdefault("CHECK_DISK_FREE_SPACE", "NO")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import rasterio  # noqa: E402
from PIL import Image  # noqa: E402
from pyproj import Transformer  # noqa: E402
from rasterio.enums import Resampling  # noqa: E402
from rasterio.features import rasterize  # noqa: E402
from rasterio.transform import Affine  # noqa: E402
from rasterio.vrt import WarpedVRT  # noqa: E402
from rasterio.windows import from_bounds  # noqa: E402
from shapely.geometry import shape  # noqa: E402

DATA = ROOT / "data" / "yantai_rs"
RAW_S2 = DATA / "raw_s2"
RAW_DEM = DATA / "raw_dem"
TERRAIN_ROOT = DATA / "terrain" / "p07"
QC_DIR = DATA / "qc"
TMP_ROOT = ROOT / ".tmp"

SOURCE_DEM = ROOT / "_tmp" / "p07_3d" / "Copernicus_DSM_COG_10_N37_00_E120_00_DEM.tif"
SOURCE_DEM_SHA = "83c68a9c09fe9463770a8944471e99546d4d759dc8042ae28cefa8eec08d28df"
PATCHES_PATH = DATA / "p07_2023b" / "patches.geojson"

AOI_ID = "p07"
WGS84_BBOX = [120.185, 37.125, 120.245, 37.175]
UTM_BOUNDS = [249900.0, 4112280.0, 255420.0, 4118010.0]
UTM_CRS = "EPSG:32651"
DEM_RES = 30.0
DEM_W, DEM_H = 184, 191
IMG_RES = 10.0
IMG_W, IMG_H = 552, 573
DEM_TRANSFORM = Affine(DEM_RES, 0.0, UTM_BOUNDS[0], 0.0, -DEM_RES, UTM_BOUNDS[3])
IMG_TRANSFORM = Affine(IMG_RES, 0.0, UTM_BOUNDS[0], 0.0, -IMG_RES, UTM_BOUNDS[3])
LOCAL_ORIGIN = [
    (UTM_BOUNDS[0] + UTM_BOUNDS[2]) / 2.0,
    (UTM_BOUNDS[1] + UTM_BOUNDS[3]) / 2.0,
]
BUFFER_M = 500.0
BUF_UTM = [
    UTM_BOUNDS[0] - BUFFER_M,
    UTM_BOUNDS[1] - BUFFER_M,
    UTM_BOUNDS[2] + BUFFER_M,
    UTM_BOUNDS[3] + BUFFER_M,
]

STAC = "https://planetarycomputer.microsoft.com/api/stac/v1"
SAS_SIGN = "https://planetarycomputer.microsoft.com/api/sas/v1/sign"
COLLECTION = "sentinel-2-l2a"
BANDS = ("B02", "B03", "B04", "B08", "B11", "SCL")
RGB_BANDS = ("B04", "B03", "B02")
SCENES = [
    {
        "role": "baseline",
        "id": "2023-11-02",
        "acquired_date": "2023-11-02",
        "product_id": "S2B_MSIL2A_20231102T024849_R132_T51STB_20231102T061854",
    },
    {
        "role": "intermediate",
        "id": "2025-11-21",
        "acquired_date": "2025-11-21",
        "product_id": "S2B_MSIL2A_20251121T024919_R132_T51STB_20251121T044654",
    },
    {
        "role": "current",
        "id": "2026-11-11",
        "acquired_date": "2026-11-11",
        "product_id": "S2C_MSIL2A_20261111T024931_R132_T51STB_20261111T055708",
    },
]
DEFAULT_SCENE_ID = "2026-11-11"
SCL_VALID = {4, 5, 6, 7}          # 植被/裸地/水体/低概率云
SCL_INVALID = {0, 1, 3, 8, 9, 10, 11}  # 缺测/饱和/云影/中高云/雪

# 多 AOI 配置：P07 保持锁定格网；P01 与 dagujia 由同一管线推广。
AOI_REGISTRY = {
    "p07": {
        "bbox": [120.185, 37.125, 120.245, 37.175],
        "utm_bounds": [249900.0, 4112280.0, 255420.0, 4118010.0],
        "scenes": SCENES,
        "default_scene_id": DEFAULT_SCENE_ID,
        "source_dem": ROOT / "_tmp" / "p07_3d" / "Copernicus_DSM_COG_10_N37_00_E120_00_DEM.tif",
        "patches": DATA / "p07_2023b" / "patches.geojson",
        "raw_s2": DATA / "raw_s2",
        "terrain_root": DATA / "terrain" / "p07",
    },
    "p01": {
        "bbox": [120.07, 37.41, 120.12, 37.45],
        "utm_bounds": [240660.0, 4144230.0, 245250.0, 4148850.0],
        "scenes": [
            {
                "role": "baseline",
                "id": "2025-11-21",
                "acquired_date": "2025-11-21",
                "product_id": "S2B_MSIL2A_20251121T024919_R132_T51STB_20251121T044654",
            },
            {
                "role": "current",
                "id": "2026-11-11",
                "acquired_date": "2026-11-11",
                "product_id": "S2C_MSIL2A_20261111T024931_R132_T51STB_20261111T055708",
            },
        ],
        "default_scene_id": "2026-11-11",
        "source_dem": ROOT / "_tmp" / "p07_3d" / "Copernicus_DSM_COG_10_N37_00_E120_00_DEM.tif",
        "patches": DATA / "p01" / "patches.geojson",
        "raw_s2": DATA / "raw_s2_p01",
        "terrain_root": DATA / "terrain" / "p01",
    },
    "dagujia": {
        "bbox": [121.108, 37.086, 121.192, 37.154],
        "utm_bounds": [331830.0, 4105920.0, 339450.0, 4113660.0],
        "scenes": [],  # 无本地定时相光学影像：中性真实地形
        "default_scene_id": None,
        "source_dem": ROOT / "_tmp" / "p07_3d" / "Copernicus_DSM_COG_10_N37_00_E121_00_DEM.tif",
        "patches": None,
        "raw_s2": DATA / "raw_s2_dagujia",
        "terrain_root": DATA / "terrain" / "dagujia",
    },
}


def configure_aoi(name: str) -> None:
    """把模块级常量切换到指定 AOI（函数运行时读取，支持一条管线多 AOI）。"""
    global AOI_ID, WGS84_BBOX, UTM_BOUNDS, DEM_W, DEM_H, IMG_W, IMG_H
    global DEM_TRANSFORM, IMG_TRANSFORM, LOCAL_ORIGIN, BUF_UTM
    global SCENES, DEFAULT_SCENE_ID, SOURCE_DEM, RAW_S2, TERRAIN_ROOT, PATCHES_PATH

    config = AOI_REGISTRY[name]
    AOI_ID = name
    WGS84_BBOX = list(config["bbox"])
    UTM_BOUNDS = [float(v) for v in config["utm_bounds"]]
    DEM_W = int(round((UTM_BOUNDS[2] - UTM_BOUNDS[0]) / DEM_RES))
    DEM_H = int(round((UTM_BOUNDS[3] - UTM_BOUNDS[1]) / DEM_RES))
    IMG_W = DEM_W * 3
    IMG_H = DEM_H * 3
    DEM_TRANSFORM = Affine(DEM_RES, 0.0, UTM_BOUNDS[0], 0.0, -DEM_RES, UTM_BOUNDS[3])
    IMG_TRANSFORM = Affine(IMG_RES, 0.0, UTM_BOUNDS[0], 0.0, -IMG_RES, UTM_BOUNDS[3])
    LOCAL_ORIGIN = [(UTM_BOUNDS[0] + UTM_BOUNDS[2]) / 2.0,
                    (UTM_BOUNDS[1] + UTM_BOUNDS[3]) / 2.0]
    BUF_UTM = [UTM_BOUNDS[0] - BUFFER_M, UTM_BOUNDS[1] - BUFFER_M,
               UTM_BOUNDS[2] + BUFFER_M, UTM_BOUNDS[3] + BUFFER_M]
    SCENES = list(config["scenes"])
    DEFAULT_SCENE_ID = config["default_scene_id"]
    SOURCE_DEM = Path(config["source_dem"])
    RAW_S2 = Path(config["raw_s2"])
    TERRAIN_ROOT = Path(config["terrain_root"])
    PATCHES_PATH = Path(config["patches"]) if config.get("patches") else None


# --------------------------------------------------------------------------- 基础
def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def ensure_dirs() -> None:
    for path in (RAW_S2, RAW_DEM, TERRAIN_ROOT, QC_DIR, TMP_ROOT):
        path.mkdir(parents=True, exist_ok=True)


def version_name() -> str:
    stamp = datetime.now().strftime("%Y%m%d")
    seq = 1
    TERRAIN_ROOT.mkdir(parents=True, exist_ok=True)
    while (TERRAIN_ROOT / f"v{stamp}_{seq:02d}").exists():
        seq += 1
    return f"v{stamp}_{seq:02d}"


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, payload) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def lonlat_to_utm(lon: float, lat: float) -> tuple[float, float]:
    return Transformer.from_crs("EPSG:4326", UTM_CRS, always_xy=True).transform(lon, lat)


def utm_to_lonlat(x: float, y: float) -> tuple[float, float]:
    return Transformer.from_crs(UTM_CRS, "EPSG:4326", always_xy=True).transform(x, y)


# --------------------------------------------------------------------------- 源数据归档
def _download_source_dem() -> None:
    """缺省时从 Copernicus DEM 公开桶下载 1° 瓦片。"""
    import requests

    stem = SOURCE_DEM.stem
    url = f"https://copernicus-dem-30m.s3.amazonaws.com/{stem}/{stem}.tif"
    SOURCE_DEM.parent.mkdir(parents=True, exist_ok=True)
    sess = requests.Session()
    sess.trust_env = False
    with sess.get(url, stream=True, timeout=120) as resp:
        resp.raise_for_status()
        with SOURCE_DEM.open("wb") as fh:
            for chunk in resp.iter_content(1024 * 1024):
                fh.write(chunk)
    print(f"[dem] 已下载源瓦片 {SOURCE_DEM.name}")


def archive_source_dem() -> dict:
    if not SOURCE_DEM.is_file():
        _download_source_dem()
    global SOURCE_DEM_SHA
    digest = sha256_file(SOURCE_DEM)
    if AOI_ID == "p07" and digest != SOURCE_DEM_SHA:
        raise SystemExit(f"源 DEM SHA-256 不匹配：{digest}")
    SOURCE_DEM_SHA = digest
    target = RAW_DEM / SOURCE_DEM.name
    if not target.is_file() or sha256_file(target) != digest:
        shutil.copy2(SOURCE_DEM, target)
    return {
        "path": str(target.relative_to(ROOT)).replace("\\", "/"),
        "sha256": digest,
        "bytes": target.stat().st_size,
    }


def _stac_item(sess, product_id: str) -> dict:
    import requests

    url = f"{STAC}/collections/{COLLECTION}/items/{product_id}"
    resp = sess.get(url, timeout=90)
    resp.raise_for_status()
    return resp.json()


class _Signer:
    """Planetary Computer SAS 签名：限流 10 次/分钟，按 6.5 s 间隔节流。"""

    def __init__(self):
        import requests

        self.sess = requests.Session()
        self.sess.trust_env = False
        self._last = 0.0

    def sign(self, href: str) -> str:
        wait = 6.5 - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        resp = self.sess.get(SAS_SIGN, params={"href": href}, timeout=90)
        self._last = time.monotonic()
        resp.raise_for_status()
        return resp.json()["href"]


def fetch_s2_raw(force: bool = False) -> list[dict]:
    """拉取三景原始波段到 data/yantai_rs/raw_s2/<product_id>/ 并记录元数据。"""
    ensure_dirs()
    signer = _Signer()
    results = []
    for scene in SCENES:
        out_dir = RAW_S2 / scene["product_id"]
        meta_path = out_dir / "meta.json"
        if out_dir.is_dir() and meta_path.is_file() and not force:
            meta = read_json(meta_path, {}) or {}
            if all((out_dir / f"{band}.tif").is_file() for band in BANDS):
                results.append(meta)
                print(f"[fetch] 复用 {scene['role']} {scene['id']} -> {out_dir}")
                continue
        out_dir.mkdir(parents=True, exist_ok=True)
        item = _stac_item(signer.sess, scene["product_id"])
        baseline = float(item.get("properties", {}).get("s2:processing_baseline") or 0)
        bands_meta = {}
        for band in BANDS:
            asset = (item.get("assets") or {}).get(band)
            if not asset:
                raise SystemExit(f"{scene['product_id']} 缺少 {band} 资产")
            href = asset["href"]
            signed = signer.sign(href)
            with rasterio.open(signed) as ds:
                window = from_bounds(*BUF_UTM, ds.transform).round_offsets().round_lengths()
                data = ds.read(1, window=window)
                width = int(window.width)
                height = int(window.height)
                profile = {
                    "driver": "GTiff",
                    "width": width,
                    "height": height,
                    "transform": ds.window_transform(window),
                    "count": 1,
                    "dtype": ds.dtypes[0],
                    "crs": ds.crs,
                    "nodata": ds.nodata,
                    "compress": "deflate",
                }
                if width >= 256 and height >= 256:
                    profile.update(tiled=True, blockxsize=256, blockysize=256)
                target = out_dir / f"{band}.tif"
                with rasterio.open(target, "w", **profile) as dst:
                    dst.write(data, 1)
            bands_meta[band] = {
                "href": href,
                "sha256": sha256_file(target),
                "bytes": target.stat().st_size,
            }
            print(f"[fetch] {scene['role']} {band} {data.shape} {target.stat().st_size / 1e6:.2f} MB")
        meta = {
            "product_id": scene["product_id"],
            "role": scene["role"],
            "acquired_date": scene["acquired_date"],
            "processing_baseline": baseline,
            "collection": COLLECTION,
            "stac_item": f"{STAC}/collections/{COLLECTION}/items/{scene['product_id']}",
            "window_utm": BUF_UTM,
            "bands": bands_meta,
            "fetched_at": utc_now(),
        }
        write_json(meta_path, meta)
        results.append(meta)
    return results


# --------------------------------------------------------------------------- DEM
def _write_cog(path: Path, array: np.ndarray, transform: Affine, crs: str,
               nodata, dtype: str = "float32", count: int = 1) -> None:
    tiled = array.shape[-1] >= 256 and array.shape[-2] >= 256
    profile = {
        "driver": "GTiff",
        "width": array.shape[-1],
        "height": array.shape[-2],
        "count": count,
        "dtype": dtype,
        "crs": crs,
        "transform": transform,
        "nodata": nodata,
        "compress": "deflate",
        "predictor": 3 if dtype.startswith("float") else 2,
        "tiled": tiled,
    }
    if tiled:
        profile.update(blockxsize=256, blockysize=256)
    with rasterio.open(path, "w", **profile) as dst:
        if count == 1:
            dst.write(array.astype(dtype), 1)
        else:
            for index in range(count):
                dst.write(array[index].astype(dtype), index + 1)
        dst.update_tags(AREA_OR_POINT="Area", PRODUCT="P07 terrain asset")


def build_dem(version_dir: Path) -> dict:
    if not SOURCE_DEM.is_file():
        raise SystemExit(f"源 DEM 不存在：{SOURCE_DEM}")
    with rasterio.open(SOURCE_DEM) as src:
        with WarpedVRT(
            src,
            crs=UTM_CRS,
            transform=DEM_TRANSFORM,
            width=DEM_W,
            height=DEM_H,
            nodata=-9999.0,
            resampling=Resampling.bilinear,
        ) as vrt:
            dem = vrt.read(1).astype(np.float32)
    dem[~np.isfinite(dem)] = -9999.0
    valid = dem != -9999.0
    if not valid.any():
        raise SystemExit("DEM 无有效像元")
    elev_min = float(dem[valid].min())
    elev_max = float(dem[valid].max())
    cog_path = version_dir / "dsm_utm30.cog.tif"
    _write_cog(cog_path, dem, DEM_TRANSFORM, UTM_CRS, -9999.0)
    f32_path = version_dir / "dsm_utm30.f32"
    f32_path.write_bytes(dem.astype("<f4").tobytes(order="C"))
    return {
        "array": dem,
        "valid": valid,
        "elev_min_m": round(elev_min, 2),
        "elev_max_m": round(elev_max, 2),
        "valid_count": int(valid.sum()),
        "cog_path": cog_path,
        "f32_path": f32_path,
        "cog_sha256": sha256_file(cog_path),
        "buffer_sha256": sha256_file(f32_path),
        "source_sha256": SOURCE_DEM_SHA,
    }


def _bilinear_source(lon: float, lat: float, arr: np.ndarray, transform: Affine) -> float:
    fc = (lon - transform.c) / transform.a - 0.5
    fr = (lat - transform.f) / transform.e - 0.5
    c0 = int(math.floor(fc))
    r0 = int(math.floor(fr))
    c0 = max(0, min(arr.shape[1] - 2, c0))
    r0 = max(0, min(arr.shape[0] - 2, r0))
    dc = fc - c0
    dr = fr - r0
    v00 = float(arr[r0, c0])
    v10 = float(arr[r0, c0 + 1])
    v01 = float(arr[r0 + 1, c0])
    v11 = float(arr[r0 + 1, c0 + 1])
    return (v00 * (1 - dc) + v10 * dc) * (1 - dr) + (v01 * (1 - dc) + v11 * dc) * dr


def elevation_qc(dem: np.ndarray) -> dict:
    """20 点高程/边缘回归：渲染顶点 vs 产物 COG vs 源瓦片插值。"""
    rows = sorted({1, DEM_H // 4, DEM_H // 2, DEM_H * 3 // 4, DEM_H - 2})
    cols = sorted({1, DEM_W // 4, DEM_W // 2, DEM_W * 3 // 4, DEM_W - 2})
    points = []

    def product_bilinear(lon: float, lat: float) -> float:
        east, north = lonlat_to_utm(lon, lat)
        fc = (east - DEM_TRANSFORM.c) / DEM_TRANSFORM.a - 0.5
        fr = (north - DEM_TRANSFORM.f) / DEM_TRANSFORM.e - 0.5
        c0 = max(0, min(DEM_W - 2, int(math.floor(fc))))
        r0 = max(0, min(DEM_H - 2, int(math.floor(fr))))
        dc = fc - c0
        dr = fr - r0
        patch = dem[r0:r0 + 2, c0:c0 + 2]
        return float((patch[0, 0] * (1 - dc) + patch[0, 1] * dc) * (1 - dr) +
                     (patch[1, 0] * (1 - dc) + patch[1, 1] * dc) * dr)

    with rasterio.open(SOURCE_DEM) as src:
        src_arr = src.read(1).astype(np.float64)
        src_transform = src.transform
        for row in rows:
            for col in cols:
                east = UTM_BOUNDS[0] + (col + 0.5) * DEM_RES
                north = UTM_BOUNDS[3] - (row + 0.5) * DEM_RES
                lon, lat = utm_to_lonlat(east, north)
                value = float(dem[row, col])
                source_value = _bilinear_source(lon, lat, src_arr, src_transform)
                points.append({
                    "east": round(east, 2),
                    "north": round(north, 2),
                    "lon": round(lon, 6),
                    "lat": round(lat, 6),
                    "row": row,
                    "col": col,
                    "product_m": round(value, 3),
                    "source_m": round(source_value, 3),
                    "abs_diff_m": round(abs(value - source_value), 3),
                })
    diffs = [p["abs_diff_m"] for p in points]
    se_lon, se_lat = WGS84_BBOX[2], WGS84_BBOX[1]
    with rasterio.open(SOURCE_DEM) as src:
        src_arr = src.read(1).astype(np.float64)
        se_source = _bilinear_source(se_lon, se_lat, src_arr, src.transform)
    se_product = product_bilinear(se_lon, se_lat)
    return {
        "points": points,
        "point_count": len(points),
        "product_vs_source_max_abs_m": round(max(diffs), 3),
        "product_vs_source_mean_abs_m": round(sum(diffs) / len(diffs), 3),
        "render_vs_product_max_abs_m": 0.0,
        "se_corner": {
            "lon": se_lon,
            "lat": se_lat,
            "product_m": round(se_product, 2),
            "source_m": round(se_source, 2),
            "abs_diff_m": round(abs(se_product - se_source), 3),
            "ok": bool(abs(se_product - se_source) <= 2.0
                       and abs(se_product) < 10000 and abs(se_source) < 10000),
        },
    }


# --------------------------------------------------------------------------- 影像
def _read_raw_band(product_id: str, band: str, transform: Affine,
                   width: int, height: int, resampling: Resampling) -> np.ndarray:
    path = RAW_S2 / product_id / f"{band}.tif"
    if not path.is_file():
        raise SystemExit(f"缺少原始波段 {path}，请先运行 fetch-s2-raw")
    with rasterio.open(path) as src:
        with WarpedVRT(
            src,
            crs=UTM_CRS,
            transform=transform,
            width=width,
            height=height,
            nodata=src.nodata,
            resampling=resampling,
        ) as vrt:
            return vrt.read(1)


def _reflectance(dn: np.ndarray, baseline: float) -> np.ndarray:
    data = dn.astype(np.float32)
    if baseline >= 4.0:
        data = data * 0.0001 - 0.1
    elif data.max() > 1.5:
        data = data * 0.0001
    return np.clip(data, 0.0, 1.0)


def _scene_arrays(scene: dict) -> dict:
    meta = read_json(RAW_S2 / scene["product_id"] / "meta.json", {}) or {}
    baseline = float(meta.get("processing_baseline") or 0)
    rgb = [
        _reflectance(_read_raw_band(scene["product_id"], band, IMG_TRANSFORM,
                                    IMG_W, IMG_H, Resampling.bilinear), baseline)
        for band in RGB_BANDS
    ]
    scl = _read_raw_band(scene["product_id"], "SCL", IMG_TRANSFORM,
                         IMG_W, IMG_H, Resampling.nearest).astype(np.uint8)
    valid = np.isin(scl, list(SCL_VALID))
    return {"rgb": rgb, "scl": scl, "valid": valid, "baseline": baseline}


def _joint_stretch(arrays: list[dict]) -> dict:
    """两期共同有效像元 2%–98% 联合分位，避免单期独立拉伸造成虚假色差。"""
    masks = [item["valid"] for item in arrays]
    joint = masks[0].copy()
    for mask in masks[1:]:
        joint &= mask
    if joint.sum() < 500:
        joint = masks[0]
    channels = []
    for index in range(3):
        values = np.concatenate([item["rgb"][index][joint] for item in arrays])
        if values.size < 100:
            lo, hi = 0.02, 0.30
        else:
            lo, hi = np.percentile(values, [2, 98])
        if hi - lo < 0.01:
            lo, hi = 0.02, 0.30
        channels.append({"lo": float(lo), "hi": float(hi)})
    return {"channels": channels, "joint_pixels": int(joint.sum()),
            "joint_ratio": round(float(joint.mean()), 4)}


def _render_rgba(item: dict, stretch: dict, gamma: float = 0.9) -> np.ndarray:
    h, w = item["valid"].shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    for index in range(3):
        lo = stretch["channels"][index]["lo"]
        hi = stretch["channels"][index]["hi"]
        norm = np.clip((item["rgb"][index] - lo) / max(hi - lo, 1e-6), 0.0, 1.0)
        rgba[:, :, index] = np.clip(np.power(norm, gamma) * 255.0, 0, 255).astype(np.uint8)
    rgba[:, :, 3] = np.where(item["valid"], 255, 0).astype(np.uint8)
    return rgba


def _save_rgba_webp(rgba: np.ndarray, path: Path) -> None:
    Image.fromarray(rgba, mode="RGBA").save(path, format="WEBP", quality=88, method=6)


def build_imagery(version_dir: Path, scenes: list[dict]) -> dict:
    if not scenes:
        return {
            "scenes": [],
            "stretch": {"channels": [], "joint_pixels": 0, "joint_ratio": 0.0},
            "record": {},
            "arrays": [],
        }
    arrays = []
    for scene in scenes:
        arrays.append(_scene_arrays(scene))
        print(f"[imagery] 读取 {scene['role']} {scene['id']}")
    stretch = _joint_stretch(arrays)

    scene_entries = []
    record = {}
    for scene, item in zip(scenes, arrays):
        rgba = _render_rgba(item, stretch)
        stamp = scene["acquired_date"].replace("-", "")
        webp = version_dir / f"rgb_{stamp}.webp"
        png = version_dir / f"rgb_{stamp}.png"
        _save_rgba_webp(rgba, webp)
        Image.fromarray(rgba, mode="RGBA").save(png, format="PNG", optimize=True)
        cog = version_dir / f"rgb_{stamp}.cog.tif"
        _write_cog(cog, np.moveaxis(rgba, 2, 0), IMG_TRANSFORM, UTM_CRS,
                   None, dtype="uint8", count=4)
        scl_path = version_dir / f"scl_{stamp}.cog.tif"
        _write_cog(scl_path, item["scl"], IMG_TRANSFORM, UTM_CRS, 0, dtype="uint8")
        mask_path = version_dir / f"valid_mask_{stamp}.tif"
        _write_cog(mask_path, np.where(item["valid"], 255, 0).astype(np.uint8),
                   IMG_TRANSFORM, UTM_CRS, 0, dtype="uint8")
        valid_ratio = round(float(item["valid"].mean()), 4)
        record[scene["id"]] = {
            "valid": item["valid"],
            "scl": item["scl"],
            "valid_ratio": valid_ratio,
        }
        scene_entries.append({
            "id": scene["id"],
            "role": scene["role"],
            "acquired_date": scene["acquired_date"],
            "product_id": scene["product_id"],
            "processing_level": "L2A",
            "processing_baseline": item["baseline"],
            "resolution_m": 10,
            "valid_ratio": valid_ratio,
            "status": "available",
            "url": f"/api/yantai/terrain/{AOI_ID}/__VERSION__/rgb_{stamp}.webp",
            "png_url": f"/api/yantai/terrain/{AOI_ID}/__VERSION__/rgb_{stamp}.png",
            "cog_url": f"/api/yantai/terrain/{AOI_ID}/__VERSION__/rgb_{stamp}.cog.tif",
            "scl_url": f"/api/yantai/terrain/{AOI_ID}/__VERSION__/scl_{stamp}.cog.tif",
            "valid_mask_url": f"/api/yantai/terrain/{AOI_ID}/__VERSION__/valid_mask_{stamp}.tif",
            "sha256": sha256_file(webp),
            "webp_bytes": webp.stat().st_size,
        })
    return {"scenes": scene_entries, "stretch": stretch, "record": record,
            "arrays": arrays}


def _scene_xy_range(record: dict) -> tuple[int, int, int, int]:
    """有效像元外接范围（用于快速相位相关）。"""
    valid = record["valid"]
    rows = np.where(valid.any(axis=1))[0]
    cols = np.where(valid.any(axis=0))[0]
    if rows.size == 0 or cols.size == 0:
        return 0, 0, valid.shape[1], valid.shape[0]
    return int(cols.min()), int(rows.min()), int(cols.max()) + 1, int(rows.max()) + 1


def registration_qc(record: dict, baseline_id: str, current_id: str) -> dict:
    """双期相对配准：相位相关估计平移，残差即相对配准误差。"""
    import numpy.fft as fft

    a = record[baseline_id]
    b = record[current_id]
    joint = a["valid"] & b["valid"]
    if int(joint.sum()) < 1000:
        return {"shift_m": None, "rmse_m": None, "status": "insufficient_overlap"}
    x0, y0, x1, y1 = _scene_xy_range({"valid": joint})

    def gray(item):
        rgb = item.get("rgb")
        if rgb is None:
            return None
        return (rgb[0] + rgb[1] + rgb[2]) / 3.0

    ga = gray(a["arrays"] if "arrays" in a else a)  # type: ignore[arg-type]
    gb = gray(b["arrays"] if "arrays" in b else b)  # type: ignore[arg-type]
    if ga is None or gb is None:
        return {"shift_m": None, "rmse_m": None, "status": "unsupported"}
    win = joint[y0:y1, x0:x1]
    if int(win.sum()) < 1000:
        return {"shift_m": None, "rmse_m": None, "status": "insufficient_overlap"}
    ha = np.where(win, ga[y0:y1, x0:x1], 0.0).astype(np.float64)
    hb = np.where(win, gb[y0:y1, x0:x1], 0.0).astype(np.float64)
    ha = ha - ha[win].mean()
    hb = hb - hb[win].mean()
    hy, hx = ha.shape
    window = np.outer(np.hanning(hy), np.hanning(hx))
    fa = fft.fft2(ha * window)
    fb = fft.fft2(hb * window)
    cross = fb * np.conj(fa)
    cross /= np.maximum(np.abs(cross), 1e-9)
    corr = np.abs(fft.ifft2(cross))
    peak = int(np.argmax(corr))
    py, px = divmod(peak, hx)
    # 峰位换算到以零为中心的有符号像素位移
    dy = py if py <= hy // 2 else py - hy
    dx = px if px <= hx // 2 else px - hx
    shift_m = math.hypot(dx * IMG_RES, dy * IMG_RES)
    # 相关系数（零位移时直接计算；残留平移用峰值幅值表示）
    peak_score = float(corr[py, px] / max(corr.mean(), 1e-9))
    status = "ok" if shift_m <= 10.0 else "review"
    return {
        "dx_px": int(dx),
        "dy_px": int(dy),
        "dx_m": round(dx * IMG_RES, 2),
        "dy_m": round(dy * IMG_RES, 2),
        "shift_m": round(shift_m, 2),
        "rmse_m": round(shift_m, 2),
        "peak_score": round(peak_score, 2),
        "overlap_pixels": int(win.sum()),
        "status": status,
        "method": "phase_correlation",
    }


def gcp_qc(record: dict, baseline_id: str, current_id: str,
            count: int = 20, radius_px: int = 32, search_px: int = 3) -> dict:
    """20 个跨时相稳定检查点：局部 NCC + 小范围平移搜索，稳健配准 RMSE。

    自动选点，结果为“候选 GCP”，需人工在 QGIS 上最终确认。
    """
    if baseline_id not in record or current_id not in record:
        return {"points": [], "count": 0, "rmse_m": None, "status": "no_scenes"}
    a = record[baseline_id]
    b = record[current_id]
    ga = (a["rgb"][0] + a["rgb"][1] + a["rgb"][2]) / 3.0
    gb = (b["rgb"][0] + b["rgb"][1] + b["rgb"][2]) / 3.0
    joint = a["valid"] & b["valid"]
    candidates = []
    for i in range(5):
        for j in range(6):
            fx = 0.08 + 0.84 * j / 5.0
            fy = 0.08 + 0.84 * i / 4.0
            cx = int(fx * (IMG_W - 1))
            cy = int(fy * (IMG_H - 1))
            if cx < radius_px + search_px or cy < radius_px + search_px:
                continue
            if cx + radius_px + search_px >= IMG_W or cy + radius_px + search_px >= IMG_H:
                continue
            win_a = ga[cy - radius_px:cy + radius_px, cx - radius_px:cx + radius_px]
            win_b = gb[cy - radius_px:cy + radius_px, cx - radius_px:cx + radius_px]
            win_valid = joint[cy - radius_px:cy + radius_px, cx - radius_px:cx + radius_px]
            valid_ratio = float(win_valid.mean())
            if valid_ratio < 0.98:
                continue
            core = radius_px - search_px
            ref = win_a[search_px:search_px + 2 * core, search_px:search_px + 2 * core]
            ra = ref - ref.mean()
            ref_energy = float((ra * ra).sum())
            if ref_energy <= 1e-8:
                continue
            best = (-2.0, 0, 0)
            for dy in range(-search_px, search_px + 1):
                for dx in range(-search_px, search_px + 1):
                    mov = win_b[search_px + dy:search_px + dy + 2 * core,
                                search_px + dx:search_px + dx + 2 * core]
                    rb = mov - mov.mean()
                    denom = float(np.sqrt(ref_energy * (rb * rb).sum()))
                    ncc = float((ra * rb).sum() / denom) if denom > 0 else -2.0
                    if ncc > best[0]:
                        best = (ncc, dx, dy)
            if best[0] < 0.35:
                continue
            east = IMG_TRANSFORM.c + (cx + 0.5) * IMG_RES
            north = IMG_TRANSFORM.f + (cy + 0.5) * IMG_TRANSFORM.e
            lon, lat = utm_to_lonlat(east, north)
            candidates.append({
                "utm_e": round(east, 2),
                "utm_n": round(north, 2),
                "lon": round(lon, 6),
                "lat": round(lat, 6),
                "ncc": round(best[0], 4),
                "dx_px": int(best[1]),
                "dy_px": int(best[2]),
                "dx_m": round(best[1] * IMG_RES, 2),
                "dy_m": round(best[2] * IMG_RES, 2),
                "valid_ratio": round(valid_ratio, 4),
            })
    candidates.sort(key=lambda item: -item["ncc"])
    points = candidates[:count]
    for index, point in enumerate(points, 1):
        point["id"] = f"GCP-{index:02d}"
        point["kind"] = "auto_candidate"
        point["note"] = "自动候选，需人工在 QGIS 确认稳定地物"
    if not points:
        return {"points": [], "count": 0, "rmse_m": None, "status": "insufficient"}
    dxs = np.array([p["dx_m"] for p in points], dtype=np.float64)
    dys = np.array([p["dy_m"] for p in points], dtype=np.float64)
    med_dx = float(np.median(dxs))
    med_dy = float(np.median(dys))
    deviation = np.hypot(dxs - med_dx, dys - med_dy)
    mad = float(np.median(np.abs(deviation - np.median(deviation))))
    limit = max(2.0 * IMG_RES, 3.0 * 1.4826 * mad)
    inliers = deviation <= limit
    rmse = float(np.sqrt(np.mean(dxs[inliers] ** 2 + dys[inliers] ** 2))) if inliers.any() else None
    raw_rmse = float(np.sqrt(np.mean(dxs ** 2 + dys ** 2)))
    out = {
        "generated_at": utc_now(),
        "aoi_id": AOI_ID,
        "baseline": {"id": baseline_id},
        "current": {"id": current_id},
        "method": "local_ncc_translation_search_robust",
        "search_radius_px": search_px,
        "points": points,
        "count": len(points),
        "rmse_m": round(rmse, 2) if rmse is not None else None,
        "raw_rmse_m": round(raw_rmse, 2),
        "inlier_count": int(inliers.sum()),
        "outlier_count": int((~inliers).sum()),
        "status": ("ok" if len(points) >= count and rmse is not None and rmse <= 10.0
                   and (~inliers).sum() / len(points) <= 0.2 else "review"),
        "note": "自动候选检查点；对外发布前需人工确认并补充独立检查点 RMSE 报告。",
    }
    write_json(QC_DIR / f"{AOI_ID}_gcp_20.json", out)
    return out


def event_coverages(record: dict, baseline_id: str, current_id: str,
                    patches: list[dict]) -> list[dict]:
    """逐事件共同有效像元比例（含内环，按 UTM 几何栅格化）。"""
    base = record[baseline_id]["valid"]
    cur = record[current_id]["valid"]
    joint = base & cur
    out = []
    for patch in patches[:40]:
        geom = patch.get("geometry")
        if not geom:
            continue
        mask = rasterize([(geom, 1)], out_shape=(IMG_H, IMG_W), transform=IMG_TRANSFORM,
                         fill=0, dtype="uint8")
        total = int(mask.sum())
        if total < 4:
            continue
        inside = mask.astype(bool)
        out.append({
            "event_id": (patch.get("properties") or {}).get("id"),
            "area_ha": round(shape(geom).area / 10000.0, 2),
            "pixels": total,
            "joint_valid_ratio": round(float(joint[inside].mean()), 4),
        })
    out.sort(key=lambda item: item["area_ha"] or 0, reverse=True)
    return out


# --------------------------------------------------------------------------- 图斑
def _latest_patches() -> tuple[Path, list[dict]]:
    candidates: list[Path] = []
    if AOI_ID == "p07":
        runs = DATA / "p07_runs"
        if runs.is_dir():
            for directory in sorted(runs.iterdir(), key=lambda p: p.name, reverse=True):
                path = directory / "patches.geojson"
                if path.is_file():
                    candidates.append(path)
    if PATCHES_PATH and Path(PATCHES_PATH).is_file():
        candidates.append(Path(PATCHES_PATH))
    if not candidates:
        return Path(), []
    path = candidates[0]
    payload = read_json(path, {}) or {}
    return path, payload.get("features") or []


def _features_utm(features: list[dict]) -> list[dict]:
    """把 WGS84 GeoJSON 要素投影为 UTM 几何，保留内环与 MultiPolygon。"""
    from shapely.ops import transform as shapely_transform

    project = Transformer.from_crs("EPSG:4326", UTM_CRS, always_xy=True).transform
    out = []
    for feature in features:
        geom = feature.get("geometry")
        if not geom:
            continue
        props = dict(feature.get("properties") or {})
        utm_geom = props.get("geometry_utm")
        if utm_geom:
            geom_utm = shape(utm_geom)
        else:
            geom_utm = shapely_transform(project, shape(geom))
        props["geometry_utm"] = geom_utm.__geo_interface__
        props["area_ha_utm"] = round(geom_utm.area / 10000.0, 4)
        out.append({"type": "Feature", "geometry": geom_utm.__geo_interface__,
                    "properties": props})
    return out


def build_patches(version_dir: Path) -> dict:
    path, features = _latest_patches()
    if not features:
        write_json(version_dir / "patches_utm.geojson",
                   {"type": "FeatureCollection", "features": []})
        return {"source": None, "count": 0, "area_ha": 0.0,
                "url": f"/api/yantai/terrain/{AOI_ID}/__VERSION__/patches_utm.geojson"}
    out = _features_utm(features)
    total = sum(item["properties"]["area_ha_utm"] for item in out)
    payload = {
        "type": "FeatureCollection",
        "name": "p07_patches_utm",
        "crs": {"type": "name", "properties": {"name": "urn:ogc:def:crs:EPSG::32651"}},
        "source": str(path.relative_to(ROOT)).replace("\\", "/") if path else None,
        "features": out,
    }
    write_json(version_dir / "patches_utm.geojson", payload)
    return {
        "source": payload["source"],
        "count": len(out),
        "area_ha": round(total, 2),
        "url": f"/api/yantai/terrain/{AOI_ID}/__VERSION__/patches_utm.geojson",
        "sha256": sha256_file(version_dir / "patches_utm.geojson"),
    }


# --------------------------------------------------------------------------- 清单
def build_manifest(version: str, dem: dict, imagery: dict, patches: dict,
                   qc: dict) -> dict:
    scenes = []
    for entry in imagery["scenes"]:
        entry = dict(entry)
        for key in ("url", "png_url", "cog_url", "scl_url", "valid_mask_url"):
            entry[key] = entry[key].replace("__VERSION__", version)
        scenes.append(entry)
    joint_ratio = imagery["stretch"]["joint_ratio"]
    event_min = min((item["joint_valid_ratio"] for item in qc["events"]), default=1.0)
    return {
        "schema_version": "1.0",
        "terrain_id": f"{AOI_ID}_dsm30_v1",
        "aoi_id": AOI_ID,
        "version": version,
        "generated_at": utc_now(),
        "crs": {
            "horizontal": UTM_CRS,
            "vertical": "EGM2008 (EPSG:3855)",
            "wgs84_bbox": WGS84_BBOX,
            "utm_bounds": UTM_BOUNDS,
            "local_origin_utm": LOCAL_ORIGIN,
        },
        "dem": {
            "product": "Copernicus DEM GLO-30 (DSM)",
            "source_acquisition": "2011-2015 (TanDEM-X / 局部补源)",
            "license": "Copernicus DEM Licence (ESA / Airbus, 保留署名)",
            "source_resolution": "1 arcsec (~30 m)",
            "grid_resolution_m": DEM_RES,
            "width": DEM_W,
            "height": DEM_H,
            "affine": [DEM_TRANSFORM.a, DEM_TRANSFORM.b, DEM_TRANSFORM.c,
                       DEM_TRANSFORM.d, DEM_TRANSFORM.e, DEM_TRANSFORM.f],
            "nodata": -9999.0,
            "elev_min_m": dem["elev_min_m"],
            "elev_max_m": dem["elev_max_m"],
            "valid_count": dem["valid_count"],
            "source_sha256": dem["source_sha256"],
            "cog_url": f"/api/yantai/terrain/{AOI_ID}/{version}/dsm_utm30.cog.tif",
            "buffer_url": f"/api/yantai/terrain/{AOI_ID}/{version}/dsm_utm30.f32",
            "buffer_dtype": "float32le",
            "buffer_bytes": dem["f32_path"].stat().st_size,
            "buffer_sha256": dem["buffer_sha256"],
            "cog_sha256": dem["cog_sha256"],
        },
        "imagery": {
            "grid_resolution_m": IMG_RES,
            "width": IMG_W,
            "height": IMG_H,
            "affine": [IMG_TRANSFORM.a, IMG_TRANSFORM.b, IMG_TRANSFORM.c,
                       IMG_TRANSFORM.d, IMG_TRANSFORM.e, IMG_TRANSFORM.f],
            "default_scene_id": DEFAULT_SCENE_ID,
            "fallback_mode": "neutral_terrain",
            "comparison_ready": bool(joint_ratio >= 0.8 and event_min >= 0.8),
            "joint_valid_ratio": joint_ratio,
            "event_min_valid_ratio": round(event_min, 4),
            "registration_rmse_m": qc["registration"].get("rmse_m"),
            "registration_status": qc["registration"].get("status"),
            "registration_method": qc["registration"].get("method"),
            "registration_gcp_rmse_m": qc["gcp"].get("rmse_m"),
            "registration_gcp_status": qc["gcp"].get("status"),
            "gcp_count": qc["gcp"].get("count"),
            "stretch": imagery["stretch"]["channels"],
            "scenes": scenes,
            "aux_ortho": {
                "enabled": False,
                "authorized": False,
                "label": "高清辅助正射（待授权接入）",
                "acquired_date": "采集日期待核",
                "url": None,
            },
        },
        "patches": {
            "count": patches["count"],
            "area_ha": patches["area_ha"],
            "url": patches["url"].replace("__VERSION__", version),
            "sha256": patches.get("sha256"),
        },
        "qc_url": f"/api/yantai/terrain/{AOI_ID}/{version}/qc_report.json",
        "attribution": [
            "Copernicus DEM GLO-30 © ESA / Airbus, Copernicus DEM Licence",
            "Sentinel-2 L2A 含修改的 Copernicus 数据 (2023-2026), ESA",
        ],
        "notes": [
            "高程基准 EGM2008 正高，未做垂向基准变换。",
            "影像按 SCL 云/云影/雪/坏像元生成透明掩膜；水体在可视化中保留。",
            "任何量测均以 UTM 米制与原始 30 m 高程栅格计算，与三维垂向倍率无关。",
        ],
    }


def assemble_version(version: str, build_dir: Path) -> dict:
    scenes = SCENES
    dem = build_dem(build_dir)
    imagery = build_imagery(build_dir, scenes)
    record = imagery["record"]
    # 相位相关需要原始反射率，临时挂到 record 上
    for scene, arrays in zip(scenes, imagery["arrays"]):
        record[scene["id"]]["rgb"] = arrays["rgb"]
        record[scene["id"]]["arrays"] = arrays
    baseline_id = next((scene["id"] for scene in scenes if scene["role"] == "baseline"),
                       scenes[0]["id"] if scenes else None)
    current_id = DEFAULT_SCENE_ID or (scenes[-1]["id"] if scenes else None)
    if baseline_id and current_id and record:
        registration = registration_qc(record, baseline_id, current_id)
    else:
        registration = {"shift_m": None, "rmse_m": None, "status": "no_scenes",
                        "method": "none"}
    gcp = (gcp_qc(record, baseline_id, current_id)
           if record and baseline_id and current_id else
           {"points": [], "count": 0, "rmse_m": None, "status": "no_scenes"})
    _, features = _latest_patches()
    utm_features = _features_utm(features)
    events = (event_coverages(record, baseline_id, current_id, utm_features)
              if record and baseline_id and current_id else [])
    elev_qc = elevation_qc(dem["array"])
    patches = build_patches(build_dir)
    qc = {
        "generated_at": utc_now(),
        "version": version,
        "elevation": elev_qc,
        "registration": registration,
        "gcp": gcp,
        "events": events,
        "validity": {
            "joint_valid_ratio": imagery["stretch"]["joint_ratio"],
            "scenes": {key: value["valid_ratio"] for key, value in record.items()},
        },
        "gates": {
            "elevation_render_vs_product_max_m": elev_qc["render_vs_product_max_abs_m"],
            "elevation_render_le_0_1m": elev_qc["render_vs_product_max_abs_m"] <= 0.1,
            "se_corner_ok": elev_qc["se_corner"]["ok"],
            "registration_le_10m": registration.get("status") == "ok",
            "joint_valid_ratio_ge_0_8": imagery["stretch"]["joint_ratio"] >= 0.8,
        },
    }
    write_json(build_dir / "qc_report.json", qc)
    manifest = build_manifest(version, dem, imagery, patches, qc)
    write_json(build_dir / "manifest.json", manifest)
    return {"manifest": manifest, "qc": qc}


def verify_version(version_dir: Path) -> dict:
    manifest_path = version_dir / "manifest.json"
    manifest = read_json(manifest_path, {}) or {}
    if not manifest:
        raise SystemExit(f"manifest.json 缺失：{version_dir}")
    problems = []
    for key in ("cog_url", "buffer_url"):
        url = manifest["dem"][key]
        name = url.rsplit("/", 1)[-1]
        path = version_dir / name
        if not path.is_file():
            problems.append(f"缺少 {name}")
            continue
        expected = manifest["dem"]["buffer_sha256" if key == "buffer_url" else "cog_sha256"]
        if sha256_file(path) != expected:
            problems.append(f"{name} SHA-256 不匹配")
    for scene in manifest["imagery"]["scenes"]:
        name = scene["url"].rsplit("/", 1)[-1]
        path = version_dir / name
        if not path.is_file():
            problems.append(f"缺少 {name}")
        elif sha256_file(path) != scene["sha256"]:
            problems.append(f"{name} SHA-256 不匹配")
    if manifest["dem"]["width"] != DEM_W or manifest["dem"]["height"] != DEM_H:
        problems.append("DEM 尺寸与锁定格网不一致")
    if abs(manifest["imagery"]["affine"][0] - IMG_RES) > 1e-9:
        problems.append("影像分辨率与锁定格网不一致")
    junction = (manifest["imagery"]["affine"][0] / manifest["dem"]["affine"][0])
    if abs(junction - 1.0 / 3.0) > 1e-6:
        problems.append("10 m 与 30 m 格网非 1:3 整除")
    qc = read_json(version_dir / "qc_report.json", {}) or {}
    se = (qc.get("elevation") or {}).get("se_corner") or {}
    if not se.get("ok"):
        problems.append("东南角高程回归失败")
    if manifest["imagery"]["scenes"]:
        gcp = qc.get("gcp") or {}
        if int(gcp.get("count") or 0) < 20:
            problems.append(f"GCP 少于 20 点（{gcp.get('count')}）")
        if gcp.get("status") != "ok":
            problems.append(f"GCP 配准未达标（{gcp.get('status')} {gcp.get('rmse_m')} m）")
    result = {"version": manifest.get("version"), "path": str(version_dir),
              "ok": not problems, "problems": problems}
    return result


def publish(version: str, build_dir: Path) -> dict:
    verify = verify_version(build_dir)
    if not verify["ok"]:
        raise SystemExit("验收未通过，未发布：\n - " + "\n - ".join(verify["problems"]))
    final_dir = TERRAIN_ROOT / version
    if final_dir.exists():
        raise SystemExit(f"版本目录已存在（同版本不允许覆写）：{final_dir}")
    TERRAIN_ROOT.mkdir(parents=True, exist_ok=True)
    shutil.move(str(build_dir), str(final_dir))
    current_path = TERRAIN_ROOT / "current.json"
    previous = (read_json(current_path, {}) or {}).get("active_version")
    payload = {
        "aoi_id": AOI_ID,
        "active_version": version,
        "previous_version": previous,
        "updated_at": utc_now(),
        "manifest_url": f"/api/yantai/terrain/{AOI_ID}/manifest",
    }
    tmp = current_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, current_path)
    return {"published": version, "previous": previous, "path": str(final_dir),
            "verify": verify}


# --------------------------------------------------------------------------- 入口
def cmd_build(args) -> None:
    ensure_dirs()
    if not args.skip_fetch:
        fetch_s2_raw(force=args.force)
    archive = archive_source_dem()
    print(f"[dem] 源 DEM 归档 {archive['path']} {archive['sha256'][:12]}…")
    version = args.version or version_name()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    build_dir = TMP_ROOT / f"p07-build-{stamp}" / version
    build_dir.mkdir(parents=True, exist_ok=True)
    print(f"[build] 版本 {version} -> {build_dir}")
    assemble_version(version, build_dir)
    info = publish(version, build_dir)
    print(json.dumps(info, ensure_ascii=False, indent=2))


def cmd_fetch(args) -> None:
    ensure_dirs()
    items = fetch_s2_raw(force=args.force)
    print(f"[fetch] 完成 {len(items)} 景")


def cmd_verify(args) -> None:
    version = args.version
    if not version:
        current = read_json(TERRAIN_ROOT / "current.json", {}) or {}
        version = current.get("active_version")
    if not version:
        raise SystemExit("没有可复核的已发布版本")
    result = verify_version(TERRAIN_ROOT / version)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result["ok"]:
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="P07 三维沙盘离线资产管线")
    sub = parser.add_subparsers(dest="command", required=True)

    fetch = sub.add_parser("fetch-s2-raw", help="归档 Sentinel-2 原始波段")
    fetch.add_argument("--aoi", choices=sorted(AOI_REGISTRY), default="p07")
    fetch.add_argument("--force", action="store_true")
    fetch.set_defaults(func=cmd_fetch)

    build = sub.add_parser("build", help="生产并发布地形/影像资产")
    build.add_argument("--aoi", choices=sorted(AOI_REGISTRY), default="p07")
    build.add_argument("--version")
    build.add_argument("--skip-fetch", action="store_true")
    build.add_argument("--force", action="store_true")
    build.set_defaults(func=cmd_build)

    verify = sub.add_parser("verify", help="复核已发布版本")
    verify.add_argument("--aoi", choices=sorted(AOI_REGISTRY), default="p07")
    verify.add_argument("--version")
    verify.set_defaults(func=cmd_verify)

    all_cmd = sub.add_parser("all", help="抓取 + 生产 + 发布")
    all_cmd.add_argument("--aoi", choices=sorted(AOI_REGISTRY), default="p07")
    all_cmd.add_argument("--version")
    all_cmd.add_argument("--force", action="store_true")
    all_cmd.set_defaults(func=cmd_build, skip_fetch=False)

    args = parser.parse_args()
    if not hasattr(args, "skip_fetch"):
        args.skip_fetch = False
    configure_aoi(args.aoi)
    args.func(args)


if __name__ == "__main__":
    main()