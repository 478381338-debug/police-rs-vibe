"""烟台同步影像精查：双时相影像对资产构建。

按 20 m 原生像元边界对齐，生成 10 m / 20 m 双网格 COG、统一拉伸真彩 PNG、
逐期质量掩膜、变化专题图、缺测矢量与 cv2 相位相关配准报告，最后原子切换
``data/yantai_rs/pairs/{pair_id}/current.json``。

用法::

    .venv/Scripts/python.exe scripts/yantai_build_imagery_pair.py --pair p07_2023b
    .venv/Scripts/python.exe scripts/yantai_build_imagery_pair.py --pair all

设计约束见 docs/烟台同步影像精查满幅与真实影像放大优化实施方案-20261209.md：
1. 不做任何重投影/插值，直接窗口读取原生 10 m / 20 m 像元；
2. 10 m → 20 m 聚合按 2×2 子像元，有效子像元 ≥3 才取均值；
3. 缺测 (DN=0) 一律 NaN，禁止压成 0.0 反射率；
4. 反射率换算按数据源元数据（Earth Search 已应用 BOA offset，仅除 10000）。
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mining_watch import fetch  # noqa: E402  复用证书/超时/STAC 逻辑

import numpy as np  # noqa: E402
import rasterio  # noqa: E402
from rasterio.features import shapes as raster_shapes  # noqa: E402
from rasterio.transform import Affine  # noqa: E402
from rasterio.warp import transform as warp_transform, transform_bounds  # noqa: E402
from rasterio.windows import from_bounds  # noqa: E402
from shapely.geometry import shape, mapping  # noqa: E402
from shapely.ops import transform as shp_transform, unary_union  # noqa: E402

DATA = ROOT / "data"
RS_DIR = DATA / "yantai_rs"
PAIRS_DIR = RS_DIR / "pairs"
EVIDENCE_DIR = DATA / "yantai_verified_2025_2026"

CRS = "EPSG:32651"
EARTH_SEARCH = "https://earth-search.aws.element84.com/v1"

# 首批固定三景（同瓦片 T51STB / 轨道 R132），日期即验收口径。
PAIR_SPECS = {
    "p07_2023b": {
        "label": "P07 样区 · 跨三年",
        "aoi_summary": RS_DIR / "p07_2023b" / "summary.json",
        "target_width_m": 13200,
        "base": {"date": "2023-11-02", "range": "2023-11-01/2023-11-03",
                 "product": "S2B_MSIL2A_20231102T024849_R132_T51STB"},
        "now": {"date": "2026-11-11", "range": "2026-11-10/2026-11-12",
                "product": "S2C_MSIL2A_20261111T024931_R132_T51STB"},
    },
    "p07_recent": {
        "label": "P07 样区 · 近一年",
        "aoi_summary": RS_DIR / "p07" / "summary.json",
        "target_width_m": 13200,
        "base": {"date": "2025-11-21", "range": "2025-11-20/2025-11-22",
                 "product": "S2B_MSIL2A_20251121T024919_R132_T51STB"},
        "now": {"date": "2026-11-11", "range": "2026-11-10/2026-11-12",
                "product": "S2C_MSIL2A_20261111T024931_R132_T51STB"},
    },
    "p01": {
        "label": "P01 样区",
        "aoi_summary": RS_DIR / "p01" / "summary.json",
        "target_width_m": 10600,
        "base": {"date": "2025-11-21", "range": "2025-11-20/2025-11-22",
                 "product": "S2B_MSIL2A_20251121T024919_R132_T51STB"},
        "now": {"date": "2026-11-11", "range": "2026-11-10/2026-11-12",
                "product": "S2C_MSIL2A_20261111T024931_R132_T51STB"},
    },
}

BANDS10 = ("blue", "green", "red", "nir")
BANDS20 = ("swir16",)

# mask_code 语义（与前端、/stats 一致）
MASK_LABELS = {
    0: "有效陆地",
    1: "无覆盖/NoData",
    2: "云",
    3: "云影",
    4: "冰雪",
    5: "水体",
    6: "暗像元/地形阴影",
}
GAP_CODES = (1, 2, 3, 4)


# --------------------------------------------------------------------------- 工具
def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {} if default is None else default


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def snap20(value: float, mode: str) -> float:
    if mode == "floor":
        return math.floor(value / 20.0) * 20.0
    return math.ceil(value / 20.0) * 20.0


def aoi_bounds_utm(summary: dict) -> tuple[float, float, float, float]:
    bbox = summary.get("bbox_wgs84")
    if not bbox or len(bbox) != 4:
        raise SystemExit("样区 summary.json 缺少 bbox_wgs84")
    return transform_bounds("EPSG:4326", CRS, *bbox, densify_pts=21)


def planned_grid(bounds: tuple[float, float, float, float],
                 target_width_m: float) -> dict:
    """把业务样区按目标宽向东西对称外扩，四边对齐到 20 m。"""
    west, south, east, north = bounds
    cx = (west + east) / 2.0
    half = target_width_m / 2.0
    e0 = snap20(cx - half, "floor")
    e1 = snap20(cx + half, "ceil")
    n0 = snap20(south, "floor")
    n1 = snap20(north, "ceil")
    w10 = int(round((e1 - e0) / 10.0))
    h10 = int(round((n1 - n0) / 10.0))
    if w10 % 2:
        e1 += 10.0
        w10 += 1
    if h10 % 2:
        n1 += 10.0
        h10 += 1
    return {
        "aoi": [round(v, 3) for v in bounds],
        "extent": [round(e0, 3), round(n0, 3), round(e1, 3), round(n1, 3)],
        "w10": w10,
        "h10": h10,
        "transform10": [10.0, 0.0, e0, 0.0, -10.0, n1],
        "transform20": [20.0, 0.0, e0, 0.0, -20.0, n1],
        "target_width_m": target_width_m,
    }


# --------------------------------------------------------------------------- 取景
def find_item(meta: dict, bbox_wgs84: list[float]) -> dict:
    """Earth Search 优先；返回 item 并标注数据源与反射率换算方式。"""
    items = fetch.search_items(EARTH_SEARCH, "sentinel-2-l2a", bbox_wgs84,
                               meta["range"], max_cloud=100)
    picked = None
    for item in items:
        props = item.get("properties") or {}
        uri = str(props.get("s2:product_uri") or "")
        if "T51STB" not in item.get("id", "") and "T51STB" not in uri:
            continue
        if str(props.get("datetime") or "")[:10] != meta["date"]:
            continue
        prefix = meta["product"].split("_R")[0]
        if not uri.startswith(prefix) and prefix not in item.get("id", ""):
            continue
        picked = item
        break
    if picked is None:
        raise SystemExit(f"Earth Search 未找到 {meta['product']}（{meta['date']}）")
    props = picked.setdefault("properties", {})
    props["_provider"] = "earth-search"
    props["_scale_mode"] = ("scale_only"
                            if props.get("earthsearch:boa_offset_applied") else "boa_offset")
    return picked


def _window(src, e0: float, n0: float, e1: float, n1: float, res: float):
    win = from_bounds(e0, n0, e1, n1, transform=src.transform)
    for name, value in (("col_off", win.col_off), ("row_off", win.row_off),
                        ("width", win.width), ("height", win.height)):
        if abs(value - round(value)) > 1e-6:
            raise RuntimeError(f"窗口 {name}={value} 未落在原生 {res:g} m 网格上")
    return win.round_offsets().round_lengths()


def read_phase(item: dict, grid: dict, bands: tuple[str, ...], res: float) -> dict:
    e0, n0, e1, n1 = grid["extent"]
    out = {}
    w = int(round((e1 - e0) / res))
    h = int(round((n1 - n0) / res))
    with rasterio.Env(**fetch._env()):
        for band in bands:
            href = fetch._href(fetch.asset_href(item, band))
            with rasterio.open(href) as src:
                if str(src.crs) != CRS:
                    raise RuntimeError(f"{band} 坐标系 {src.crs} != {CRS}")
                win = _window(src, e0, n0, e1, n1, res)
                dn = src.read(1, window=win).astype("float32")
            if dn.shape != (h, w):
                raise RuntimeError(f"{band} 尺寸 {dn.shape} != 期望 {(h, w)}")
            if band == "scl":
                arr = np.where(dn > 0, dn, np.nan).astype("float32")
            else:
                arr = np.where(dn > 0, dn / 10000.0, np.nan).astype("float32")
            out[band] = arr
    return out


# --------------------------------------------------------------------------- 指数/掩膜
def ndvi(red: np.ndarray, nir: np.ndarray) -> np.ndarray:
    denom = nir + red
    valid = np.isfinite(denom) & (denom > 1e-6)
    out = np.full(red.shape, np.nan, dtype="float32")
    np.divide(nir - red, denom, out=out, where=valid)
    return out


def bsi(swir: np.ndarray, red: np.ndarray, nir: np.ndarray,
        blue: np.ndarray) -> np.ndarray:
    a = swir + red
    b = nir + blue
    denom = a + b
    valid = np.isfinite(denom) & (denom > 1e-6)
    out = np.full(a.shape, np.nan, dtype="float32")
    np.divide(a - b, denom, out=out, where=valid)
    return out


def aggregate20(band10: np.ndarray) -> np.ndarray:
    """10 m → 20 m：2×2 子像元有效数 ≥3 取均值，否则 NaN。"""
    h10, w10 = band10.shape
    reshaped = band10.reshape(h10 // 2, 2, w10 // 2, 2)
    valid = np.isfinite(reshaped)
    count = valid.sum(axis=(1, 3))
    total = np.where(valid, reshaped, 0.0).sum(axis=(1, 3))
    out = np.full((h10 // 2, w10 // 2), np.nan, dtype="float32")
    ok = count >= 3
    np.divide(total, count, out=out, where=ok)
    return out


def mask20(scl: np.ndarray, bands20: tuple[np.ndarray, ...],
           bands10_20: tuple[np.ndarray, ...]) -> np.ndarray:
    """20 m 质量码；0 有效，1 无覆盖，2 云，3 云影，4 冰雪，5 水体，6 暗像元。"""
    code = np.full(scl.shape, np.nan, dtype="float32")
    code = np.where(np.isnan(scl), 1, 0).astype("float32")
    code = np.where(np.isin(scl, [0, 1]), 1, code)
    code = np.where(scl == 2, 6, code)
    code = np.where(scl == 3, 3, code)
    code = np.where(np.isin(scl, [4, 5, 7]), 0, code)
    code = np.where(scl == 6, 5, code)
    code = np.where(np.isin(scl, [8, 9, 10]), 2, code)
    code = np.where(scl == 11, 4, code)
    # SCL 未覆盖的取值（12）按无覆盖处理，保持保守。
    known = np.isin(scl, [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11])
    code = np.where(~known, 1, code)
    missing_band = np.zeros(scl.shape, dtype=bool)
    for arr in tuple(bands20) + tuple(bands10_20):
        missing_band |= ~np.isfinite(arr)
    code = np.where(missing_band & (code == 0), 1, code)
    return code.astype("uint8")


def mask10_from20(mask: np.ndarray, dn_missing: np.ndarray) -> np.ndarray:
    """20 m 质量码最近邻展开到 10 m，并叠加 10 m 自身 DN=0。"""
    up = np.repeat(np.repeat(mask, 2, axis=0), 2, axis=1)
    up = np.where(dn_missing, 1, up)
    return up.astype("uint8")


# --------------------------------------------------------------------------- 渲染
def stretch_params(rgb_arrays: list[np.ndarray],
                   common: np.ndarray) -> list[list[list[float]]]:
    """每期每波段一组 2%–98% 拉伸区间；两期共用同一组区间。"""
    per_image = []
    for band_stack in rgb_arrays:
        params = []
        for index in range(3):
            values = band_stack[index][common]
            values = values[np.isfinite(values)]
            if values.size == 0:
                params.append([0.0, 1.0])
                continue
            lo, hi = np.percentile(values, [2, 98])
            if hi <= lo:
                hi = lo + 1e-4
            params.append([float(lo), float(hi)])
        per_image.append(params)
    return per_image


def render_rgb(rgb: np.ndarray, params: list[list[float]], valid: np.ndarray,
               gamma: float = 0.9) -> np.ndarray:
    h, w = valid.shape
    out = np.zeros((h, w, 4), dtype="uint8")
    for index in range(3):
        band = rgb[index]
        lo, hi = params[index]
        scaled = np.clip((band - lo) / (hi - lo), 0, 1) ** gamma
        out[:, :, index] = np.where(valid, scaled * 255.0, 0).astype("uint8")
    out[:, :, 3] = np.where(valid, 255, 0).astype("uint8")
    return out


MASK_STYLE = {
    1: ((120, 120, 120), 0.62),
    2: ((250, 250, 250), 0.55),
    3: ((170, 120, 220), 0.55),
    4: ((90, 200, 230), 0.55),
    5: ((40, 110, 220), 0.35),
    6: ((30, 30, 30), 0.45),
}


def render_mask(mask: np.ndarray, shade: dict[int, tuple[tuple[int, int, int], float]],
                hatch: bool = True) -> np.ndarray:
    h, w = mask.shape
    out = np.zeros((h, w, 4), dtype="uint8")
    stripe = ((np.arange(h)[:, None] + np.arange(w)[None, :]) % 10) < 3
    for code, (color, alpha) in shade.items():
        sel = mask == code
        if not sel.any():
            continue
        out[sel, 0] = color[0]
        out[sel, 1] = color[1]
        out[sel, 2] = color[2]
        alpha_map = np.full((h, w), alpha, dtype="float32")
        if hatch:
            alpha_map = np.where(stripe, min(alpha + 0.28, 0.92), alpha * 0.45)
        out[:, :, 3][sel] = (np.clip(alpha_map[sel], 0, 0.92) * 255).astype("uint8")
    return out


def diverging(value: np.ndarray, limit: float = 0.5) -> np.ndarray:
    """蓝-白-红发散色带，NaN 透明。"""
    h, w = value.shape
    out = np.zeros((h, w, 4), dtype="uint8")
    finite = np.isfinite(value)
    if not finite.any():
        return out
    v = np.nan_to_num(np.clip(value / limit, -1, 1), nan=0.0)
    # 负值蓝 (#2166ac)，0 近白，正值红 (#b2182b)
    out[:, :, 0] = np.where(v < 0, 33 + (247 - 33) * (1 + v), 247 - (247 - 178) * v)
    out[:, :, 1] = np.where(v < 0, 102 + (247 - 102) * (1 + v), 247 - (247 - 24) * v)
    out[:, :, 2] = np.where(v < 0, 172 + (247 - 172) * (1 + v), 247 - (247 - 43) * v)
    out[:, :, 3] = np.where(finite, 222, 0).astype("uint8")
    return out


def save_png(path: Path, rgba: np.ndarray) -> None:
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(rgba, mode="RGBA").save(path, optimize=True)


# --------------------------------------------------------------------------- COG
def write_cog(path: Path, bands: dict[str, np.ndarray], transform: Affine,
              dtype: str = "float32", nodata: float | None = np.nan) -> None:
    names = list(bands)
    first = bands[names[0]]
    profile = {
        "driver": "GTiff",
        "width": first.shape[1],
        "height": first.shape[0],
        "count": len(names),
        "dtype": dtype,
        "crs": CRS,
        "transform": transform,
        "tiled": True,
        "blockxsize": 256,
        "blockysize": 256,
        "compress": "deflate",
        "predictor": 3 if dtype == "float32" else 2,
        "BIGTIFF": "IF_SAFER",
    }
    if nodata is not None:
        profile["nodata"] = nodata
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp.tif")
    with rasterio.open(tmp, "w", **profile) as dst:
        for index, name in enumerate(names, start=1):
            dst.write(bands[name].astype(dtype), index)
            dst.set_band_description(index, name)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- 配准
def registration_report(base10: dict, now10: dict,
                        d_ndvi: np.ndarray, d_bsi20: np.ndarray) -> dict:
    """4×3 分区、64×64 稳定窗口的 phaseCorrelate 自动配准。"""
    import cv2

    h, w = d_ndvi.shape
    stable = (base10["mask"] == 0) & (now10["mask"] == 0)
    stable &= np.isfinite(d_ndvi) & (np.abs(d_ndvi) < 0.10)
    bsi_up = np.repeat(np.repeat(d_bsi20, 2, axis=0), 2, axis=1)
    stable &= np.isfinite(bsi_up) & (np.abs(bsi_up) < 0.08)

    lum_base = np.nanmean(np.stack([base10["b04"], base10["b03"], base10["b02"]]), axis=0)
    lum_now = np.nanmean(np.stack([now10["b04"], now10["b03"], now10["b02"]]), axis=0)
    chips = []
    chip = 64
    rows, cols = 4, 3
    for r in range(rows):
        for c in range(cols):
            y0 = int(round(r * h / rows))
            y1 = int(round((r + 1) * h / rows))
            x0 = int(round(c * w / cols))
            x1 = int(round((c + 1) * w / cols))
            if y1 - y0 < chip or x1 - x0 < chip:
                continue
            best = None
            for yy in range(y0, max(y0 + 1, y1 - chip + 1), 16):
                for xx in range(x0, max(x0 + 1, x1 - chip + 1), 16):
                    sub = stable[yy:yy + chip, xx:xx + chip]
                    ratio = float(sub.mean())
                    if ratio < 0.7:
                        continue
                    a = np.nan_to_num(lum_base[yy:yy + chip, xx:xx + chip])
                    b = np.nan_to_num(lum_now[yy:yy + chip, xx:xx + chip])
                    grad = float(np.abs(cv2.Laplacian(a, cv2.CV_32F)).mean() +
                                 np.abs(cv2.Laplacian(b, cv2.CV_32F)).mean())
                    score = grad * ratio
                    if best is None or score > best[0]:
                        best = (score, xx, yy, ratio, a, b)
            if best is None:
                continue
            _, xx, yy, ratio, a, b = best
            win = cv2.createHanningWindow((chip, chip), cv2.CV_32F)
            (dx, dy), response = cv2.phaseCorrelate(a.astype("float32"),
                                                    b.astype("float32"), win)
            chips.append({
                "row": r, "col": c,
                "x": int(xx), "y": int(yy),
                "valid_ratio": round(ratio, 4),
                "dx_m": round(float(dx) * 10.0, 3),
                "dy_m": round(float(dy) * 10.0, 3),
                "response": round(float(response), 4),
            })
    # 分区窗口不足 12 个时，在整幅稳定区内补采样（plan 允许“相邻格补采样”）。
    if len(chips) < 12:
        taken = {(ch["x"] // 32, ch["y"] // 32) for ch in chips}
        extra = []
        for yy in range(0, h - chip + 1, 32):
            for xx in range(0, w - chip + 1, 32):
                if (xx // 32, yy // 32) in taken:
                    continue
                sub = stable[yy:yy + chip, xx:xx + chip]
                ratio = float(sub.mean())
                if ratio < 0.7:
                    continue
                a = np.nan_to_num(lum_base[yy:yy + chip, xx:xx + chip])
                b = np.nan_to_num(lum_now[yy:yy + chip, xx:xx + chip])
                grad = float(np.abs(cv2.Laplacian(a, cv2.CV_32F)).mean() +
                             np.abs(cv2.Laplacian(b, cv2.CV_32F)).mean())
                extra.append((grad * ratio, xx, yy, ratio, a, b))
        extra.sort(key=lambda item: item[0], reverse=True)
        for _, xx, yy, ratio, a, b in extra:
            if len(chips) >= 12:
                break
            if any(abs(xx - ch["x"]) < chip and abs(yy - ch["y"]) < chip for ch in chips):
                continue
            win = cv2.createHanningWindow((chip, chip), cv2.CV_32F)
            (dx, dy), response = cv2.phaseCorrelate(a.astype("float32"),
                                                    b.astype("float32"), win)
            chips.append({
                "row": -1, "col": -1, "x": int(xx), "y": int(yy),
                "valid_ratio": round(ratio, 4),
                "dx_m": round(float(dx) * 10.0, 3),
                "dy_m": round(float(dy) * 10.0, 3),
                "response": round(float(response), 4),
            })
    if not chips:
        return {"passed": False, "chip_count": 0, "rmse_m": None, "p90_m": None,
                "median_dx_m": None, "median_dy_m": None, "chips": [],
                "note": "无满足稳定有效率的配准窗口"}
    mags = np.array([math.hypot(ch["dx_m"], ch["dy_m"]) for ch in chips])
    rmse = float(np.sqrt(np.mean(mags ** 2)))
    p90 = float(np.percentile(mags, 90))
    passed = (len(chips) >= 12 and rmse <= 10.0 and p90 <= 20.0)
    return {
        "passed": passed,
        "chip_count": len(chips),
        "rmse_m": round(rmse, 3),
        "p90_m": round(p90, 3),
        "median_dx_m": round(float(np.median([ch["dx_m"] for ch in chips])), 3),
        "median_dy_m": round(float(np.median([ch["dy_m"] for ch in chips])), 3),
        "chips": chips,
        "note": ("通过" if passed else
                 "未达到 chip_count>=12、RMSE<=10 m、P90<=20 m 门槛"),
    }


# --------------------------------------------------------------------------- 缺测矢量
def gaps_geojson(mask: np.ndarray, transform: Affine) -> dict:
    features = []
    for code in GAP_CODES:
        sel = (mask == code).astype("uint8")
        if not sel.any():
            continue
        for geom, value in raster_shapes(sel, mask=sel.astype(bool),
                                         transform=transform):
            polygon = shape(geom).simplify(20.0)
            if polygon.is_empty or polygon.area < 400.0:
                continue
            polygons = [polygon] if polygon.geom_type == "Polygon" else list(polygon.geoms)
            for poly in polygons:
                wgs = shp_transform(
                    lambda x, y, z=None: warp_transform(CRS, "EPSG:4326", x, y), poly)
                features.append({
                    "type": "Feature",
                    "properties": {"code": code, "label": MASK_LABELS[code]},
                    "geometry": mapping(wgs),
                })
    return {"type": "FeatureCollection", "features": features}


# --------------------------------------------------------------------------- 主流程
def build_pair(pair_id: str, version: str, force: bool) -> dict:
    spec = PAIR_SPECS[pair_id]
    summary = read_json(spec["aoi_summary"])
    bounds = aoi_bounds_utm(summary)
    grid = planned_grid(bounds, spec["target_width_m"])
    e0, n0, e1, n1 = grid["extent"]
    bbox_wgs84 = transform_bounds(CRS, "EPSG:4326", *grid["extent"], densify_pts=21)

    outdir = PAIRS_DIR / pair_id / "versions" / version
    if (outdir / "manifest.json").is_file() and not force:
        print(f"[skip] {pair_id} {version} 已存在（--force 重建）", flush=True)
        return read_json(outdir / "manifest.json")

    print(f"[pair] {pair_id} extent={grid['extent']} grid={grid['w10']}x{grid['h10']}@10m",
          flush=True)
    items = {}
    for role in ("base", "now"):
        items[role] = find_item(spec[role], bbox_wgs84)
        props = items[role]["properties"]
        print(f"[item] {role} {items[role]['id']} {props.get('datetime')} "
              f"PB={props.get('s2:processing_baseline')} 云={props.get('eo:cloud_cover')}",
              flush=True)

    data = {}
    for role in ("base", "now"):
        bands10 = read_phase(items[role], grid, BANDS10, 10.0)
        bands20 = read_phase(items[role], grid, BANDS20 + ("scl",), 20.0)
        print(f"[read] {role} 完成", flush=True)
        data[role] = {"b10": bands10, "b20": bands20}

    out = {}
    for role in ("base", "now"):
        b10 = data[role]["b10"]
        b20 = data[role]["b20"]
        b02_20 = aggregate20(b10["blue"])
        b04_20 = aggregate20(b10["red"])
        b08_20 = aggregate20(b10["nir"])
        nd = ndvi(b10["red"], b10["nir"])
        bs = bsi(b20["swir16"], b04_20, b08_20, b02_20)
        m20 = mask20(b20["scl"], (b20["swir16"],), (b02_20, b04_20, b08_20))
        dn_missing = np.isnan(b10["blue"]) | np.isnan(b10["red"]) | np.isnan(b10["nir"])
        m10 = mask10_from20(m20, dn_missing)
        out[role] = {"b10": b10, "b20": b20, "ndvi": nd, "bsi": bs,
                     "mask20": m20, "mask10": m10,
                     "b02_20": b02_20, "b04_20": b04_20, "b08_20": b08_20}

    common10 = (out["base"]["mask10"] == 0) & (out["now"]["mask10"] == 0) \
        & np.isfinite(out["base"]["ndvi"]) & np.isfinite(out["now"]["ndvi"])
    common20 = (out["base"]["mask20"] == 0) & (out["now"]["mask20"] == 0) \
        & np.isfinite(out["base"]["bsi"]) & np.isfinite(out["now"]["bsi"])
    d_ndvi = np.where(common10,
                      out["now"]["ndvi"] - out["base"]["ndvi"], np.nan).astype("float32")
    d_bsi = np.where(common20,
                     out["now"]["bsi"] - out["base"]["bsi"], np.nan).astype("float32")

    # 统一拉伸（两期共同有效像元）
    rgb_sets = []
    for role in ("base", "now"):
        b10 = out[role]["b10"]
        rgb_sets.append(np.stack([b10["red"], b10["green"], b10["blue"]]))
    params = stretch_params(rgb_sets, common10)

    outdir.mkdir(parents=True, exist_ok=True)
    save_png(outdir / "before_rgb.png",
             render_rgb(rgb_sets[0], params[0], out["base"]["mask10"] != 1))
    save_png(outdir / "after_rgb.png",
             render_rgb(rgb_sets[1], params[1], out["now"]["mask10"] != 1))
    save_png(outdir / "mask_base.png",
             render_mask(out["base"]["mask10"], MASK_STYLE))
    save_png(outdir / "mask_now.png",
             render_mask(out["now"]["mask10"], MASK_STYLE))
    save_png(outdir / "mask_base20.png",
             render_mask(out["base"]["mask20"], MASK_STYLE))
    save_png(outdir / "mask_now20.png",
             render_mask(out["now"]["mask20"], MASK_STYLE))
    save_png(outdir / "d_ndvi.png", diverging(d_ndvi))
    save_png(outdir / "d_bsi.png", diverging(d_bsi))

    transform10 = Affine(*grid["transform10"])
    transform20 = Affine(*grid["transform20"])
    write_cog(outdir / "grid10m.tif", {
        "base_b02": out["base"]["b10"]["blue"], "base_b03": out["base"]["b10"]["green"],
        "base_b04": out["base"]["b10"]["red"], "base_b08": out["base"]["b10"]["nir"],
        "now_b02": out["now"]["b10"]["blue"], "now_b03": out["now"]["b10"]["green"],
        "now_b04": out["now"]["b10"]["red"], "now_b08": out["now"]["b10"]["nir"],
        "ndvi_base": out["base"]["ndvi"], "ndvi_now": out["now"]["ndvi"],
        "d_ndvi": d_ndvi,
        "mask_base": out["base"]["mask10"], "mask_now": out["now"]["mask10"],
    }, transform10)
    write_cog(outdir / "grid20m.tif", {
        "base_b02": out["base"]["b02_20"], "base_b04": out["base"]["b04_20"],
        "base_b08": out["base"]["b08_20"], "base_b11": out["base"]["b20"]["swir16"],
        "now_b02": out["now"]["b02_20"], "now_b04": out["now"]["b04_20"],
        "now_b08": out["now"]["b08_20"], "now_b11": out["now"]["b20"]["swir16"],
        "bsi_base": out["base"]["bsi"], "bsi_now": out["now"]["bsi"],
        "d_bsi": d_bsi, "scl_base": out["base"]["b20"]["scl"],
        "scl_now": out["now"]["b20"]["scl"],
        "mask_base": out["base"]["mask20"].astype("float32"),
        "mask_now": out["now"]["mask20"].astype("float32"),
    }, transform20)
    write_json(outdir / "mask_gaps.geojson",
               gaps_geojson(out["now"]["mask20"], transform20))

    reg = registration_report(
        {"mask": out["base"]["mask10"], "b02": out["base"]["b10"]["blue"],
         "b03": out["base"]["b10"]["green"], "b04": out["base"]["b10"]["red"]},
        {"mask": out["now"]["mask10"], "b02": out["now"]["b10"]["blue"],
         "b03": out["now"]["b10"]["green"], "b04": out["now"]["b10"]["red"]},
        d_ndvi=d_ndvi, d_bsi20=d_bsi)
    write_json(outdir / "registration_report.json", reg)
    print(f"[reg] chips={reg['chip_count']} rmse={reg['rmse_m']} p90={reg['p90_m']} "
          f"passed={reg['passed']}", flush=True)

    w10, h10 = grid["w10"], grid["h10"]
    phases = []
    for role in ("base", "now"):
        item = items[role]
        props = item["properties"]
        phases.append({
            "role": role,
            "date": str(props.get("datetime") or "")[:10],
            "sensor": str(props.get("platform") or "").upper().replace("SENTINEL-2", "S2")
                      or item["id"].split("_")[0],
            "item_id": item["id"],
            "product_uri": props.get("s2:product_uri"),
            "provider": props.get("_provider"),
            "processing_baseline": props.get("s2:processing_baseline"),
            "sensing_utc": props.get("datetime"),
            "cloud_cover": props.get("eo:cloud_cover"),
            "scale_mode": props.get("_scale_mode"),
            "boa_add_offset": -1000 if props.get("_scale_mode") == "boa_offset" else 0,
            "quantification_value": 10000,
            "valid_ratio_10m": round(float(np.mean(out[role]["mask10"] == 0)), 4),
            "valid_ratio_20m": round(float(np.mean(out[role]["mask20"] == 0)), 4),
        })

    files = ["grid10m.tif", "grid20m.tif", "before_rgb.png", "after_rgb.png",
             "mask_base.png", "mask_now.png", "mask_base20.png", "mask_now20.png",
             "d_ndvi.png", "d_bsi.png", "mask_gaps.geojson",
             "registration_report.json"]
    manifest = {
        "schema": "yantai_imagery_pair/1",
        "pair_id": pair_id,
        "label": spec["label"],
        "kind": "region_pair",
        "version_id": version,
        "status": "ready_pair" if reg["passed"] else "registration_failed",
        "quant_ready": bool(reg["passed"]),
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "crs_analysis": CRS,
        "aoi_bounds_utm": [round(v, 3) for v in bounds],
        "extent_bounds_utm": [round(v, 3) for v in grid["extent"]],
        "target_width_m": spec["target_width_m"],
        "grids": {
            "g10": {"width": w10, "height": h10, "gsd_m": 10,
                    "transform": grid["transform10"],
                    "file": "grid10m.tif"},
            "g20": {"width": w10 // 2, "height": h10 // 2, "gsd_m": 20,
                    "transform": grid["transform20"],
                    "file": "grid20m.tif"},
        },
        "stretch": {"gamma": 0.9, "percentiles": [2, 98], "params": params,
                    "common_valid_ratio_10m": round(float(common10.mean()), 4),
                    "common_valid_ratio_20m": round(float(common20.mean()), 4)},
        "phases": phases,
        "registration": {k: reg[k] for k in
                         ("passed", "chip_count", "rmse_m", "p90_m",
                          "median_dx_m", "median_dy_m", "note")},
        "mask_codes": {str(k): v for k, v in MASK_LABELS.items()},
        "stats_source": {"bands10": ["base_b02", "base_b03", "base_b04", "base_b08",
                                     "now_b02", "now_b03", "now_b04", "now_b08",
                                     "ndvi_base", "ndvi_now", "d_ndvi",
                                     "mask_base", "mask_now"],
                         "bands20": ["base_b02", "base_b04", "base_b08", "base_b11",
                                     "now_b02", "now_b04", "now_b08", "now_b11",
                                     "bsi_base", "bsi_now", "d_bsi",
                                     "scl_base", "scl_now",
                                     "mask_base", "mask_now"]},
        "files": {name: {"sha256": sha256(outdir / name),
                         "bytes": (outdir / name).stat().st_size}
                  for name in files if (outdir / name).is_file()},
    }
    write_json(outdir / "manifest.json", manifest)
    write_json(PAIRS_DIR / pair_id / "current.json", {
        "pair_id": pair_id, "version_id": version, "updated_at": manifest["created_at"],
        "manifest_sha256": sha256(outdir / "manifest.json"),
    })
    print(f"[done] {pair_id} -> {outdir}", flush=True)
    return manifest


EVENT_PHASE_RE = re.compile(r"^T\d+_")


def build_event_packs(force: bool = False) -> dict:
    """为年度事件证据包生成像素级对齐的真彩 PNG（补足 matplotlib 边距）。"""
    from PIL import Image  # noqa: F401  (save_png 内部使用)

    out_root = PAIRS_DIR / "events"
    summary = {}
    for event_dir in sorted(EVIDENCE_DIR.iterdir()):
        if not event_dir.is_dir():
            continue
        evidence = read_json(event_dir / "evidence.json")
        phases = []
        for ph in evidence.get("phases") or []:
            if ph.get("status") != "ok":
                continue
            name = str(ph.get("tif") or "")
            path = event_dir / name if name else None
            if (path is None or not path.is_file()) and ph.get("phase"):
                candidates = sorted(event_dir.glob(str(ph["phase"]) + "*.tif"))
                path = candidates[0] if candidates else None
            if path is not None and path.is_file():
                ph = dict(ph)
                ph["tif"] = path.name
                phases.append(ph)
        if len(phases) < 1:
            summary[event_dir.name] = {"phases": 0, "status": "no_phase"}
            continue
        outdir = out_root / event_dir.name
        if (outdir / "index.json").is_file() and not force:
            summary[event_dir.name] = read_json(outdir / "index.json")
            continue
        ph_by_tag = {str(ph["phase"]): ph for ph in phases}
        arrays = {}
        for ph in phases:
            tag = str(ph["phase"])
            with rasterio.open(event_dir / ph["tif"]) as src:
                arr = src.read().astype("float32") / 10000.0
                transform = src.transform
                bounds = list(src.bounds)
                crs = str(src.crs)
            arr[arr <= 0] = np.nan
            if crs != CRS:
                raise RuntimeError(f"{event_dir.name} {tag} 坐标系 {crs} != {CRS}")
            arrays[tag] = (arr, bounds, transform, str(ph["tif"]))
        valid_all = None
        rgb_sets = []
        for tag, (arr, _bounds, _transform, _tif) in arrays.items():
            valid = np.isfinite(arr[0]) & np.isfinite(arr[1]) & np.isfinite(arr[2])
            valid_all = valid if valid_all is None else (valid_all | valid)
            rgb_sets.append(np.stack([arr[0], arr[1], arr[2]]))
        params = stretch_params(rgb_sets, valid_all)
        records = []
        for index, (tag, (arr, bounds, _transform, tif_name)) in enumerate(arrays.items()):
            valid = (np.isfinite(arr[0]) & np.isfinite(arr[1]) & np.isfinite(arr[2]))
            save_png(outdir / f"{tag}_rgb.png",
                     render_rgb(rgb_sets[index], params[index], valid))
            nd = ndvi(arr[0], arr[4])
            bs = bsi(arr[3], arr[0], arr[4], arr[2])
            records.append({
                "phase": tag,
                "tif": tif_name,
                "date": ph_by_tag[tag].get("date"),
                "scene_id": ph_by_tag[tag].get("scene_id"),
                "rgb": f"{tag}_rgb.png",
                "bounds_utm": [round(v, 3) for v in bounds],
                "width": int(arr.shape[2]),
                "height": int(arr.shape[1]),
                "valid_ratio": round(float(valid.mean()), 4),
                "ndvi_median": (round(float(np.nanmedian(nd)), 4)
                                if np.isfinite(nd).any() else None),
                "bsi_median": (round(float(np.nanmedian(bs)), 4)
                               if np.isfinite(bs).any() else None),
            })
        index_doc = {"event_id": event_dir.name, "phases": records,
                     "generated_at": datetime.datetime.now().isoformat(timespec="seconds")}
        write_json(outdir / "index.json", index_doc)
        summary[event_dir.name] = index_doc
        print(f"[event] {event_dir.name} phases={len(records)}", flush=True)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="构建烟台双时相影像对资产")
    parser.add_argument("--pair", default="all",
                        choices=["all", "events", *PAIR_SPECS.keys()])
    parser.add_argument("--version", default="v20261209_01")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    if args.pair == "events":
        build_event_packs(args.force)
        return
    fetch.configure_transport(verbose=False)
    pairs = list(PAIR_SPECS) if args.pair == "all" else [args.pair]
    for pair_id in pairs:
        build_pair(pair_id, args.version, args.force)


if __name__ == "__main__":
    main()