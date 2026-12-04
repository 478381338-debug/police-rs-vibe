"""光谱指数计算。

输入为 (n_dates, H, W) 的反射率数组（0~1）。
Sentinel-2 波段对应：
    blue=B02  green=B03  red=B04  nir=B08  swir16=B11(1.6µm)  swir22=B12(2.2µm)

指数选择依据（针对采矿/采石/采砂）：
    BSI    裸地指数 —— 采坑、碎石堆、砂堆最敏感
    NDVI   植被 —— 用来确认“原来有植被、现在没了”
    NDBI   建成区 —— 区分工业场地与自然裸地
    MNDWI  水体 —— 圈坑塘/河道水面，也可做水体掩膜
    iron   铁染 —— 金矿/金属矿氧化带，B04/B02
    clay   羟基蚀变 —— 黏土化蚀变，B11/B12
"""
from __future__ import annotations

import numpy as np


def _safe_ratio(num: np.ndarray, den: np.ndarray) -> np.ndarray:
    out = np.full(num.shape, np.nan, dtype="float32")
    np.divide(num, den, out=out, where=np.abs(den) > 1e-6)
    return out


def ndvi(b: dict[str, np.ndarray]) -> np.ndarray:
    nir, red = b["nir"], b["red"]
    return _safe_ratio(nir - red, nir + red)


def bsi(b: dict[str, np.ndarray]) -> np.ndarray:
    """Bare Soil Index: ((SWIR1+Red) - (NIR+Blue)) / ((SWIR1+Red) + (NIR+Blue))"""
    s1, red, nir, blue = b["swir16"], b["red"], b["nir"], b["blue"]
    return _safe_ratio((s1 + red) - (nir + blue), (s1 + red) + (nir + blue))


def ndbi(b: dict[str, np.ndarray]) -> np.ndarray:
    s1, nir = b["swir16"], b["nir"]
    return _safe_ratio(s1 - nir, s1 + nir)


def mndwi(b: dict[str, np.ndarray]) -> np.ndarray:
    green, s1 = b["green"], b["swir16"]
    return _safe_ratio(green - s1, green + s1)


def ndwi(b: dict[str, np.ndarray]) -> np.ndarray:
    """McFeeters NDWI: (Green - NIR) / (Green + NIR)"""
    green, nir = b["green"], b["nir"]
    return _safe_ratio(green - nir, green + nir)


def ndti(b: dict[str, np.ndarray]) -> np.ndarray:
    """Normalized Difference Turbidity Index: (Red - Green) / (Red + Green)"""
    red, green = b["red"], b["green"]
    return _safe_ratio(red - green, red + green)


def ndci(b: dict[str, np.ndarray]) -> np.ndarray:
    """Normalized Difference Chlorophyll Index: (RedEdge1 B05 - Red B04) / (B05 + B04)"""
    re1 = b.get("rededge1")
    red = b["red"]
    if re1 is None:
        return np.full(red.shape, np.nan, dtype="float32")
    return _safe_ratio(re1 - red, re1 + red)


def fai(b: dict[str, np.ndarray]) -> np.ndarray:
    """Floating Algae Index (Hu, 2009): NIR - (Red + (SWIR1 - Red) * (833-665)/(1614-665))"""
    red, nir, s1 = b["red"], b["nir"], b["swir16"]
    baseline = red + (s1 - red) * ((833.0 - 665.0) / (1614.0 - 665.0))
    return (nir - baseline).astype("float32")


def boi(b: dict[str, np.ndarray]) -> np.ndarray:
    """Black-Odorous Water Index: (Green - Red) / (Blue + Green + Red)"""
    blue, green, red = b["blue"], b["green"], b["red"]
    return _safe_ratio(green - red, blue + green + red)


def sand_brightness(b: dict[str, np.ndarray]) -> np.ndarray:
    """砂体/裸滩可见光亮度：sqrt((Red^2 + Green^2) / 2)"""
    red, green = b["red"], b["green"]
    out = np.sqrt(np.maximum(0.5 * (red * red + green * green), 0.0))
    return out.astype("float32")


def sun_glint_mask(b: dict[str, np.ndarray], swir_thresh: float = 0.06) -> np.ndarray:
    """粗判水面太阳耀斑像元（SWIR1 在纯水体上异常偏高且非极端浑浊）。"""
    s1 = b["swir16"]
    red = b["red"]
    return np.isfinite(s1) & (s1 > swir_thresh) & (red < 0.25)


def iron_oxide(b: dict[str, np.ndarray]) -> np.ndarray:
    return _safe_ratio(b["red"], b["blue"])


def clay_hydroxyl(b: dict[str, np.ndarray]) -> np.ndarray:
    return _safe_ratio(b["swir16"], b["swir22"])


def pgi(b: dict[str, np.ndarray]) -> np.ndarray:
    """Plastic Greenhouse Index (Yang et al.): 突出塑料大棚的高蓝/近红外与强背景对比。"""
    blue, green, red, nir = b["blue"], b["green"], b["red"], b["nir"]
    den = 1.0 - (blue + green + nir) / 3.0
    out = np.full(blue.shape, np.nan, dtype="float32")
    valid = np.isfinite(den) & (den > 1e-3)
    np.divide(100.0 * blue * (nir - red), den, out=out, where=valid)
    return np.clip(out, -50.0, 50.0).astype("float32")


def ngi(b: dict[str, np.ndarray]) -> np.ndarray:
    """Normalized Greenhouse Index: 结合蓝光与短波红外对白色/蓝色覆膜的敏感性。"""
    blue, red, s1 = b["blue"], b["red"], b["swir16"]
    return _safe_ratio(blue + s1 - red, blue + s1 + red)


def valid_mask(scl: np.ndarray) -> np.ndarray:
    """由 SCL 场景分类生成有效像元掩膜。

    剔除：0 无数据 / 1 饱和 / 3 云影 / 8,9 云 / 10 薄云 / 11 雪
    保留：2 暗区 / 4 植被 / 5 非植被 / 6 水体 / 7 未分类
    """
    bad = np.isin(scl, [0, 1, 3, 8, 9, 10, 11])
    return (~bad) & np.isfinite(scl)


def compute_all(bands: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    """一次算全部指数，形状均为 (n_dates, H, W)。"""
    return {
        "bsi": bsi(bands),
        "ndvi": ndvi(bands),
        "ndbi": ndbi(bands),
        "mndwi": mndwi(bands),
        "iron": iron_oxide(bands),
        "clay": clay_hydroxyl(bands),
        "pgi": pgi(bands),
        "ngi": ngi(bands),
        "valid": valid_mask(bands["scl"]),
    }
