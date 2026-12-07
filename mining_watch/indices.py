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
    """通用比值：分母绝对值过小记 NaN（铁染/黏土等非归一化指数用）。"""
    out = np.full(num.shape, np.nan, dtype="float32")
    np.divide(num, den, out=out, where=np.abs(den) > 1e-6)
    return out


def sanitize_reflectance(bands: dict[str, np.ndarray],
                         valid: np.ndarray | None = None,
                         lower: float = 0.0, upper: float = 1.5) -> dict[str, np.ndarray]:
    """把地表反射率约束到物理区间；SCL 原样保留。

    L2A PB>=04.00 已含 BOA_ADD_OFFSET，重复扣偏置会产生负反射率。
    这里统一 ``max(lower, refl)`` 并只保留合法 SCL 像元，避免负值分母
    放大成越界指数。
    """
    out: dict[str, np.ndarray] = {}
    for key, value in bands.items():
        if key == "scl":
            out[key] = value
            continue
        arr = np.asarray(value, dtype="float32")
        arr = np.where(np.isfinite(arr), arr, np.nan)
        arr = np.clip(arr, float(lower), float(upper))
        if valid is not None:
            arr = np.where(np.asarray(valid, dtype=bool), arr, np.nan)
        out[key] = arr.astype("float32")
    return out


def _safe_nd_ratio(num: np.ndarray, den: np.ndarray,
                   floor: float = 1e-3) -> np.ndarray:
    """归一化差值指数：非负反射率下要求 den > floor，并截断到 [-1, 1]。

    负反射率/分母正负抵消会让 BSI、NDVI 数值越界到几百，必须做物理门禁。
    """
    out = np.full(num.shape, np.nan, dtype="float32")
    valid = np.isfinite(num) & np.isfinite(den) & (den > floor)
    np.divide(num, den, out=out, where=valid)
    return np.clip(out, -1.0, 1.0).astype("float32")


def ndvi(b: dict[str, np.ndarray]) -> np.ndarray:
    nir, red = b["nir"], b["red"]
    return _safe_nd_ratio(nir - red, nir + red)


def bsi(b: dict[str, np.ndarray]) -> np.ndarray:
    """Bare Soil Index: ((SWIR1+Red) - (NIR+Blue)) / ((SWIR1+Red) + (NIR+Blue))"""
    s1, red, nir, blue = b["swir16"], b["red"], b["nir"], b["blue"]
    return _safe_nd_ratio((s1 + red) - (nir + blue), (s1 + red) + (nir + blue))


def ndbi(b: dict[str, np.ndarray]) -> np.ndarray:
    s1, nir = b["swir16"], b["nir"]
    return _safe_nd_ratio(s1 - nir, s1 + nir)


def mndwi(b: dict[str, np.ndarray]) -> np.ndarray:
    green, s1 = b["green"], b["swir16"]
    return _safe_nd_ratio(green - s1, green + s1)


def ndwi(b: dict[str, np.ndarray]) -> np.ndarray:
    """McFeeters NDWI: (Green - NIR) / (Green + NIR)"""
    green, nir = b["green"], b["nir"]
    return _safe_nd_ratio(green - nir, green + nir)


def ndti(b: dict[str, np.ndarray]) -> np.ndarray:
    """Normalized Difference Turbidity Index: (Red - Green) / (Red + Green)"""
    red, green = b["red"], b["green"]
    return _safe_nd_ratio(red - green, red + green)


def ndci(b: dict[str, np.ndarray]) -> np.ndarray:
    """Normalized Difference Chlorophyll Index: (RedEdge1 B05 - Red B04) / (B05 + B04)"""
    re1 = b.get("rededge1")
    red = b["red"]
    if re1 is None:
        return np.full(red.shape, np.nan, dtype="float32")
    return _safe_nd_ratio(re1 - red, re1 + red)


def fai(b: dict[str, np.ndarray]) -> np.ndarray:
    """Floating Algae Index (Hu, 2009): NIR - (Red + (SWIR1 - Red) * (833-665)/(1614-665))"""
    red, nir, s1 = b["red"], b["nir"], b["swir16"]
    baseline = red + (s1 - red) * ((833.0 - 665.0) / (1614.0 - 665.0))
    return (nir - baseline).astype("float32")


def boi(b: dict[str, np.ndarray]) -> np.ndarray:
    """Black-Odorous Water Index: (Green - Red) / (Blue + Green + Red)"""
    blue, green, red = b["blue"], b["green"], b["red"]
    return _safe_nd_ratio(green - red, blue + green + red, floor=1e-3)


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
    return _safe_nd_ratio(blue + s1 - red, blue + s1 + red)


VALID_SCL_LAND = (4, 5, 7)
VALID_SCL_RIVER = (4, 5, 6, 7)


def valid_mask(scl: np.ndarray, channel: str = "land") -> np.ndarray:
    """由 SCL 场景分类生成有效像元掩膜。

    陆地：仅保留 4 植被 / 5 非植被 / 7 未分类；剔除 2 暗区/阴影与 6 水体，
    与 multisource.VALID_SCL_LAND 及 GEE 谐波输入掩膜一致。
    河道：额外保留 6 水体，用于水体边界/浑浊度分析。

    剔除：0 无数据 / 1 饱和 / 3 云影 / 8,9 云 / 10 薄云 / 11 雪
    """
    keep = VALID_SCL_RIVER if str(channel).lower() == "river" else VALID_SCL_LAND
    return np.isin(scl, keep) & np.isfinite(scl)


def compute_all(bands: dict[str, np.ndarray], channel: str = "land") -> dict[str, np.ndarray]:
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
        "valid": valid_mask(bands["scl"], channel=channel),
    }
