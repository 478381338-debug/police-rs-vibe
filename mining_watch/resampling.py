"""按数据类型路由的重采样与空间对齐（方案 §2.1 唯一入口）。

设计边界：
- 离散分类/质量掩膜只允许 nearest，双线性会插出伪类别码；
- 光学反射率降尺度用 average（面积加权能量守恒），升尺度才用 bilinear；
- Dynamic World 概率在重采样后按像元重新归一，保持单纯形；
- AlphaEarth 64 维嵌入重采样后按像元 L2 归一，保持在单位超球面；
- S1 GRD 先转线性功率再重采样，最后转回 dB，严禁 dB 域平均；
- InSAR 先按 coherence 掩膜再重采样，失相干像元保持 NaN，不补 0；
- DEM 必须先在原生网格求导，再对衍生量双线性采样，禁止先插值再求坡度；
- 粗分辨率夜光/气象不做像元级硬切，只提供对象/环带统计。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

import numpy as np

CATEGORICAL = "categorical"
MASK = "mask"
REFLECTANCE = "reflectance"
PROBABILITY_SIMPLEX = "probability_simplex"
EMBEDDING = "embedding"
SAR_POWER = "sar_power"
INSAR = "insar"
DEM = "dem"
COARSE = "coarse"

_RESAMPLING_NAMES = {
    CATEGORICAL: "nearest",
    MASK: "nearest",
    REFLECTANCE: "bilinear",
    PROBABILITY_SIMPLEX: "bilinear",
    EMBEDDING: "bilinear",
    SAR_POWER: "bilinear",
    INSAR: "bilinear",
    DEM: "bilinear",
}

# 波段/文件名关键词 → 数据类型。未登记的新数据源必须在 Pre-Gate 前补登。
BAND_TYPES: dict[str, str] = {
    "scl": CATEGORICAL,
    "qa_pixel": CATEGORICAL,
    "worldcover": CATEGORICAL,
    "lulc": CATEGORICAL,
    "jrc": MASK,
    "water_mask": MASK,
    "dw_": PROBABILITY_SIMPLEX,
    "dynamicworld": PROBABILITY_SIMPLEX,
    "ae_": EMBEDDING,
    "alphaearth": EMBEDDING,
    "embedding": EMBEDDING,
    "vv": SAR_POWER,
    "vh": SAR_POWER,
    "s1_": SAR_POWER,
    "insar": INSAR,
    "coherence": INSAR,
    "los_vel": INSAR,
    "dem": DEM,
    "elevation": DEM,
    "slope": DEM,
    "tpi": DEM,
    "hand": DEM,
    "viirs": COARSE,
    "era5": COARSE,
    "climate": COARSE,
}


def _normalise(name: str) -> str:
    return str(name or "").strip().lower()


def data_type_for(name: str, default: str = REFLECTANCE) -> str:
    """按波段名/文件名推断数据类型；命中多个时取最长关键词。"""
    key = _normalise(name)
    best: tuple[int, str] | None = None
    for token, kind in BAND_TYPES.items():
        if token in key and (best is None or len(token) > best[0]):
            best = (len(token), kind)
    return best[1] if best else default


def resampling_for(data_type: str, *, downsampling: bool = False) -> str:
    """返回 rasterio 重采样器名；离散类型永远是 nearest。"""
    kind = str(data_type or "").lower()
    if kind in {CATEGORICAL, MASK}:
        return "nearest"
    if kind == COARSE:
        raise ValueError(
            "粗分辨率夜光/气象不允许像元级重采样到 10/20 m；"
            "请改用对象缓冲区/环带背景统计")
    if kind == REFLECTANCE and downsampling:
        return "average"
    if kind == SAR_POWER and downsampling:
        return "average"
    return _RESAMPLING_NAMES.get(kind, "bilinear")


def needs_reproject(src_crs, dst_crs) -> bool:
    """跨 UTM 50N/51N 或任意 CRS 变化都必须 reproject，禁止 out_shape 拉伸。"""
    try:
        from rasterio.crs import CRS

        return CRS.from_user_input(src_crs) != CRS.from_user_input(dst_crs)
    except Exception:
        return str(src_crs) != str(dst_crs)


@dataclass
class Grid:
    transform: object
    crs: object
    height: int
    width: int


def _is_downsampling(src_transform, dst_grid: Grid) -> bool:
    """用像元面积比较判断细→粗。"""
    try:
        src_px = abs(float(src_transform.a) * float(src_transform.e))
        dst_px = abs(float(dst_grid.transform.a) * float(dst_grid.transform.e))
        return dst_px > src_px * 1.01
    except Exception:
        return False


def _reproject_band(source: np.ndarray, *, src_transform, src_crs,
                    dst_grid: Grid, resampling: str) -> np.ndarray:
    from rasterio.enums import Resampling
    from rasterio.warp import reproject

    mode = (getattr(Resampling, resampling, Resampling.nearest)
            if isinstance(resampling, str) else resampling)
    dst = np.full((dst_grid.height, dst_grid.width), np.nan, dtype="float32")
    reproject(
        source=np.asarray(source, dtype="float32"),
        destination=dst,
        src_transform=src_transform,
        src_crs=src_crs,
        dst_transform=dst_grid.transform,
        dst_crs=dst_grid.crs,
        resampling=mode,
        src_nodata=np.nan,
        dst_nodata=np.nan,
    )
    return dst


def warp_array(array: np.ndarray, *, src_transform, src_crs,
               dst_grid: Grid, data_type: str,
               band_axis: int = 0) -> np.ndarray:
    """把数组重采样到目标网格，并按数据类型做必要的域变换/归一化。

    array 允许 2D（单波段）或 3D（多波段，默认第 0 轴为波段）。
    """
    arr = np.asarray(array, dtype="float32")
    single = arr.ndim == 2
    if single:
        arr = arr[np.newaxis, ...]
    if band_axis != 0:
        arr = np.moveaxis(arr, band_axis, 0)

    kind = str(data_type or "").lower()
    down = _is_downsampling(src_transform, dst_grid)
    resampling = resampling_for(kind, downsampling=down)

    # 条件变量声明，避免静态检查误报
    warped: np.ndarray
    if kind == CATEGORICAL:
        # nearest 只搬类别码；显式取整，防止任何浮点误差制造 {0..11} 之外的码。
        warped = np.stack([
            np.rint(_reproject_band(band, src_transform=src_transform,
                                    src_crs=src_crs, dst_grid=dst_grid,
                                    resampling="nearest"))
            for band in arr
        ])
    elif kind == SAR_POWER:
        # 输入按 dB 处理（项目 S1 槽位契约）；转线性功率 → 重采样 → 回 dB。
        linear = np.where(np.isfinite(arr), np.power(10.0, arr / 10.0), np.nan)
        warped = np.stack([
            _reproject_band(band, src_transform=src_transform,
                            src_crs=src_crs, dst_grid=dst_grid,
                            resampling=resampling)
            for band in linear
        ])
        with np.errstate(invalid="ignore", divide="ignore"):
            warped = np.where(warped > 0, 10.0 * np.log10(warped), np.nan)
    elif kind == INSAR:
        # 若含相干性波段，先掩膜失相干像元，避免 NaN 扩散或向 0 拖拽。
        coh_idx = None
        for i, band in enumerate(arr):
            if np.nanmax(band) <= 1.0 and np.nanmin(band) >= 0.0 and i > 0:
                coh_idx = i
                break
        masked = arr.copy()
        if coh_idx is not None:
            masked[:, arr[coh_idx] < 0.35] = np.nan
        warped = np.stack([
            _reproject_band(band, src_transform=src_transform,
                            src_crs=src_crs, dst_grid=dst_grid,
                            resampling=resampling)
            for band in masked
        ])
    else:
        warped = np.stack([
            _reproject_band(band, src_transform=src_transform,
                            src_crs=src_crs, dst_grid=dst_grid,
                            resampling=resampling)
            for band in arr
        ])

    if kind == PROBABILITY_SIMPLEX:
        total = np.nansum(warped, axis=0, keepdims=True)
        with np.errstate(invalid="ignore", divide="ignore"):
            warped = np.where(total > 0, warped / total, np.nan)
    elif kind == EMBEDDING:
        norm = np.sqrt(np.nansum(warped * warped, axis=0, keepdims=True))
        with np.errstate(invalid="ignore", divide="ignore"):
            warped = np.where(norm > 0, warped / norm, np.nan)

    return warped[0] if single else np.moveaxis(warped, 0, band_axis)


def fractional_cover(labels: np.ndarray, class_ids: Iterable[int], *,
                     src_transform, src_crs, dst_grid: Grid) -> dict[str, np.ndarray]:
    """离散分类降尺度：逐类亚像元占比 + 有效像元占比（替代 first()）。"""
    arr = np.asarray(labels, dtype="float32")
    valid_src = np.isfinite(arr)
    out: dict[str, np.ndarray] = {}
    for cid in class_ids:
        mask = np.where(valid_src, (arr == float(cid)).astype("float32"), np.nan)
        out[f"frac_{int(cid)}"] = _reproject_band(
            mask, src_transform=src_transform, src_crs=src_crs,
            dst_grid=dst_grid, resampling="average")
    out["valid_frac"] = _reproject_band(
        valid_src.astype("float32"), src_transform=src_transform,
        src_crs=src_crs, dst_grid=dst_grid, resampling="average")
    return out


def derive_terrain(dem: np.ndarray, pixel_size_m: float) -> dict[str, np.ndarray]:
    """在原生投影网格求坡度/坡向/TRI/TPI，再供对象级双线性采样。"""
    z = np.asarray(dem, dtype="float32")
    gy, gx = np.gradient(z, float(pixel_size_m), float(pixel_size_m))
    slope = np.degrees(np.arctan(np.hypot(gx, gy)))
    aspect = np.degrees(np.arctan2(-gx, gy)) % 360.0
    tri = np.hypot(gx, gy)
    try:
        from scipy import ndimage as ndi

        tpi100 = z - ndi.uniform_filter(z, size=7, mode="nearest")
        tpi500 = z - ndi.uniform_filter(z, size=33, mode="nearest")
    except Exception:
        tpi100 = z - z
        tpi500 = z - z
    return {"slope_deg": slope, "aspect_deg": aspect, "tri": tri,
            "tpi100": tpi100, "tpi500": tpi500}


def object_stats(values: np.ndarray, mask: np.ndarray) -> dict[str, float | None]:
    """对象内连续量统计：median + p90 + IQR（抑边缘混合像元并保核区极值）。"""
    v = np.asarray(values, dtype="float64")[np.asarray(mask, dtype=bool)]
    v = v[np.isfinite(v)]
    if v.size == 0:
        return {"median": None, "p90": None, "iqr": None, "count": 0}
    q25, q50, q75, q90 = np.percentile(v, [25, 50, 75, 90])
    return {"median": float(q50), "p90": float(q90),
            "iqr": float(q75 - q25), "count": int(v.size)}


def validate_category_codes(values: np.ndarray, allowed: Sequence[int]) -> None:
    """Pre-Gate 校验：分类码重采样后必须仍落在允许集合内。"""
    v = np.asarray(values)
    finite = v[np.isfinite(v)]
    if finite.size == 0:
        return
    rounded = np.rint(finite)
    if not np.allclose(finite, rounded, atol=1e-6):
        raise ValueError("分类波段出现非整数码，重采样方式错误（应为 nearest）")
    bad = sorted(set(int(x) for x in np.unique(rounded)) - set(int(x) for x in allowed))
    if bad:
        raise ValueError(f"分类波段出现未登记类别码 {bad}，允许 {list(allowed)}")


__all__ = [
    "CATEGORICAL", "MASK", "REFLECTANCE", "PROBABILITY_SIMPLEX", "EMBEDDING",
    "SAR_POWER", "INSAR", "DEM", "COARSE", "BAND_TYPES", "Grid",
    "data_type_for", "resampling_for", "needs_reproject", "warp_array",
    "fractional_cover", "derive_terrain", "object_stats",
    "validate_category_codes",
]