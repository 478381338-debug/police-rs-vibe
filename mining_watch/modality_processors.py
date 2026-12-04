"""分模态专用处理器（方案 §3.3–§3.8）。

每个函数只处理一种物理量纲，不与其他模态共用采样/统计口径：
- Dynamic World 9 维概率轨迹（IQR / 裸地迁移 / JS 散度）；
- AlphaEarth 64 维单位球面原型与有向迁移投影；
- Sentinel-1 GRD 线性功率域滤波 + 极化比 + 纹理 + 降雨门控；
- InSAR 相干形变 D1（去趋势漏斗）与局地失相干 D2（CCD）解耦；
- DEM 坑内/坑缘双环带地貌指纹；
- VIIRS 中心核区减外环背景净辐射。
"""
from __future__ import annotations

from typing import Any

import numpy as np

DW_CLASSES = ("water", "trees", "grass", "flooded", "crops", "shrub",
              "built", "bare", "snow")
DW_INDEX = {name: i for i, name in enumerate(DW_CLASSES)}


def _finite(values: np.ndarray) -> np.ndarray:
    v = np.asarray(values, dtype="float64")
    return v[np.isfinite(v)]


def _p(values: np.ndarray, q: float) -> float | None:
    v = _finite(values)
    return float(np.percentile(v, q)) if v.size else None


def _median(values: np.ndarray) -> float | None:
    v = _finite(values)
    return float(np.median(v)) if v.size else None


# ------------------------------------------------------------- Dynamic World
def process_dw_trajectory(
    pre: np.ndarray,
    post: np.ndarray,
    *,
    summer_pre: np.ndarray | None = None,
    summer_post: np.ndarray | None = None,
) -> dict[str, np.ndarray]:
    """9 类概率轨迹指标；数组形状 (T, 9, ...) 或 (T, 9, P)。

    返回逐像元栅格（形状去掉 T/9 两轴）：
    dw_crops_iqr / dw_bare_shift / dw_veg_drop / dw_valid_scenes /
    dw_js_divergence / dw_summer_veg_recovery。
    """
    pre = np.asarray(pre, dtype="float64")
    post = np.asarray(post, dtype="float64")
    if pre.ndim < 3 or post.ndim < 3:
        raise ValueError("DW 轨迹输入需为 (T, 9, ...)")

    crops_i = DW_INDEX["crops"]
    bare_i = DW_INDEX["bare"]
    veg_idx = [DW_INDEX["trees"], DW_INDEX["crops"], DW_INDEX["grass"]]

    crops_post = post[:, crops_i]
    q75 = np.nanpercentile(crops_post, 75, axis=0)
    q25 = np.nanpercentile(crops_post, 25, axis=0)
    crops_iqr = q75 - q25

    bare_post = np.nanmedian(post[:, bare_i], axis=0)
    bare_pre = np.nanmedian(pre[:, bare_i], axis=0)
    bare_shift = bare_post - bare_pre

    veg_post = np.nansum(post[:, veg_idx], axis=(0, 1))
    veg_pre = np.nansum(pre[:, veg_idx], axis=(0, 1))
    veg_drop = veg_post - veg_pre

    valid = np.sum(np.isfinite(crops_post), axis=0).astype("float32")

    # Jensen-Shannon 散度：整体概率分布偏移，比单一 p_crops 阈值稳健。
    p = np.nanmean(pre, axis=0)
    q = np.nanmean(post, axis=0)
    js = _js_divergence(p, q, axis=0)

    if summer_pre is not None and summer_post is not None:
        sp = np.asarray(summer_pre, dtype="float64")
        sq = np.asarray(summer_post, dtype="float64")
        summer = (np.nansum(sq[:, veg_idx], axis=(0, 1))
                  - np.nansum(sp[:, veg_idx], axis=(0, 1)))
    else:
        summer = np.full_like(bare_shift, np.nan, dtype="float64")

    return {
        "dw_crops_iqr": crops_iqr,
        "dw_bare_shift": bare_shift,
        "dw_veg_drop": veg_drop,
        "dw_valid_scenes": valid,
        "dw_js_divergence": js,
        "dw_summer_veg_recovery": summer,
    }


def _js_divergence(p: np.ndarray, q: np.ndarray, axis: int = 0) -> np.ndarray:
    p = np.clip(p, 1e-9, None)
    q = np.clip(q, 1e-9, None)
    m = 0.5 * (p + q)
    kl_pm = np.nansum(p * np.log(p / m), axis=axis)
    kl_qm = np.nansum(q * np.log(q / m), axis=axis)
    return 0.5 * (kl_pm + kl_qm)


# --------------------------------------------------------------- AlphaEarth
def l2_normalize(vector: np.ndarray, axis: int = 0) -> np.ndarray:
    v = np.asarray(vector, dtype="float64")
    norm = np.sqrt(np.nansum(v * v, axis=axis, keepdims=True))
    return np.where(norm > 0, v / norm, np.nan)


def object_mean_vector(embedding: np.ndarray, mask: np.ndarray | None = None,
                       *, channel_axis: int = 0) -> np.ndarray:
    """对象内所有像元 64 维均值向量并 L2 归一（不是先算距离再取 first）。"""
    e = np.asarray(embedding, dtype="float64")
    if channel_axis != 0:
        e = np.moveaxis(e, channel_axis, 0)
    flat = e.reshape(e.shape[0], -1)
    if mask is None:
        mean = np.nanmean(flat, axis=1)
    else:
        sel = np.asarray(mask, dtype=bool).reshape(-1)
        mean = np.nanmean(flat[:, sel], axis=1) if sel.any() else np.full(e.shape[0], np.nan)
    return l2_normalize(mean)


def process_alphaearth_prototypes(
    emb_base: np.ndarray,
    emb_now: np.ndarray,
    prototypes: dict[str, np.ndarray],
    *,
    mask: np.ndarray | None = None,
) -> dict[str, float | None]:
    """64 维嵌入 → 余弦距离、采矿原型相似度、难负样本边际与方向投影。

    emb_* 形状 (64, ...) 或 (..., 64)。prototypes 至少含 mine；
    可选 background/orchard/cropland/greenhouse/construction。
    """
    base = _as_channel_first(emb_base)
    now = _as_channel_first(emb_now)
    e_base = object_mean_vector(base, mask)
    e_now = object_mean_vector(now, mask)
    dot = np.nansum(e_now * e_base)
    cosine = 1.0 - float(dot / (np.linalg.norm(e_now) * np.linalg.norm(e_base)))

    protos = {k: l2_normalize(np.asarray(v, dtype="float64"))
              for k, v in prototypes.items()}
    mine = protos.get("mine")
    mine_sim = float(np.nansum(e_now * mine)) if mine is not None else None
    confounders = [v for k, v in protos.items()
                   if k not in {"mine", "background"}]
    conf_sim = max((float(np.nansum(e_now * v)) for v in confounders),
                   default=None)
    margin = (mine_sim - conf_sim
              if mine_sim is not None and conf_sim is not None else None)

    # 有向语义迁移投影：Δe 在“背景原型 → 采矿原型”单位方向上的投影。
    direction = None
    if mine is not None and protos.get("background") is not None:
        direction = l2_normalize(mine - protos["background"])
    elif mine is not None:
        direction = mine
    projection = None
    if direction is not None:
        delta = e_now - e_base
        projection = float(np.nansum(delta * direction))

    return {
        "ae_cosine_dist": cosine,
        "ae_mine_similarity": mine_sim,
        "ae_confounder_similarity": conf_sim,
        "ae_prototype_margin": margin,
        "ae_mining_direction": projection,
    }


def _as_channel_first(embedding: np.ndarray) -> np.ndarray:
    e = np.asarray(embedding, dtype="float64")
    if e.ndim == 1:
        return e
    if e.shape[0] == 64:
        return e
    if e.shape[-1] == 64:
        return np.moveaxis(e, -1, 0)
    return e


# -------------------------------------------------------------- Sentinel-1
def _linear_power(db: np.ndarray) -> np.ndarray:
    return np.where(np.isfinite(db), np.power(10.0, np.asarray(db) / 10.0), np.nan)


def _to_db(power: np.ndarray) -> np.ndarray:
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(power > 0, 10.0 * np.log10(power), np.nan)


def _boxcar_linear(db: np.ndarray, size: int = 3) -> np.ndarray:
    """线性功率域盒式多视（替代 dB 域直接均值）。"""
    linear = _linear_power(db)
    try:
        from scipy import ndimage as ndi

        filled = np.where(np.isfinite(linear), linear, 0.0)
        weight = ndi.uniform_filter(np.isfinite(linear).astype("float64"), size=size)
        mean = ndi.uniform_filter(filled, size=size)
        return _to_db(np.where(weight > 0, mean / np.maximum(weight, 1e-9), np.nan))
    except Exception:
        return db


def process_s1_grd(
    vv_pre_db: np.ndarray,
    vh_pre_db: np.ndarray,
    vv_post_db: np.ndarray,
    vh_post_db: np.ndarray,
    *,
    background_mask: np.ndarray | None = None,
    rain_mm: float | None = None,
) -> dict[str, Any]:
    """S1 GRD 线性域滤波 + 极化分解 + 纹理 + 降雨/湿土去混淆。"""
    vv_pre = _boxcar_linear(vv_pre_db)
    vh_pre = _boxcar_linear(vh_pre_db)
    vv_post = _boxcar_linear(vv_post_db)
    vh_post = _boxcar_linear(vh_post_db)

    dvv = vv_post - vv_pre
    dvh = vh_post - vh_pre
    lin_vv = _linear_power(vv_post)
    lin_vh = _linear_power(vh_post)
    with np.errstate(invalid="ignore", divide="ignore"):
        rvi = 4.0 * lin_vh / np.maximum(lin_vv + lin_vh, 1e-9)
        cr = vh_post - vv_post

    # 5×5 dB 域标准差：排土场/碎石堆二次散射会使纹理骤增。
    try:
        from scipy import ndimage as ndi

        texture = ndi.generic_filter(
            np.nan_to_num(vv_post, nan=np.nanmedian(vv_post)), np.nanstd,
            size=5, mode="nearest")
        texture = np.where(np.isfinite(vv_post), texture, np.nan)
    except Exception:
        texture = np.full_like(vv_post, np.nan)

    relative = None
    if background_mask is not None:
        bg = np.asarray(background_mask, dtype=bool)
        bg_dvv = _median(dvv[bg]) if bg.any() else None
        if bg_dvv is not None:
            relative = dvv - bg_dvv

    rain_flag = rain_mm is not None and rain_mm >= 10.0
    return {
        "dvv_db": dvv,
        "dvh_db": dvh,
        "cr_db": cr,
        "rvi4s1": rvi,
        "texture_std_db": texture,
        "dvv_rel_db": relative,
        "rain_flag": rain_flag,
        "rain_48h_mm": rain_mm,
        "dvv_median_db": _median(dvv),
        "dvh_median_db": _median(dvh),
    }


# -------------------------------------------------------------------- InSAR
def _fit_plane(values: np.ndarray, valid: np.ndarray,
               dem: np.ndarray | None = None) -> np.ndarray:
    h, w = values.shape
    yy, xx = np.mgrid[0:h, 0:w]
    cols = [np.ones(h * w), xx.ravel().astype("float64"), yy.ravel().astype("float64")]
    if dem is not None:
        cols.append(np.asarray(dem, dtype="float64").ravel())
    design = np.column_stack(cols)
    sel = valid.ravel() & np.isfinite(values.ravel())
    if sel.sum() < design.shape[1] + 10:
        return np.zeros_like(values, dtype="float64")
    coef, *_ = np.linalg.lstsq(design[sel], values.ravel()[sel], rcond=None)
    return (design @ coef).reshape(h, w)


def process_insar_dual(
    vel_mm_yr: np.ndarray,
    coherence: np.ndarray,
    *,
    dem: np.ndarray | None = None,
    inner_mask: np.ndarray | None = None,
    ring_mask: np.ndarray | None = None,
    coherence_pre: np.ndarray | None = None,
    coherence_min: float = 0.35,
    bg_coherent_min: float = 0.45,
    ccd_coherence_max: float = 0.30,
    ccd_delta_max: float = -0.25,
    residual: np.ndarray | None = None,
) -> dict[str, Any]:
    """InSAR 双算子：D1 相干区局部沉降漏斗 + D2 局地失相干 CCD。

    相干性 < coherence_min 的位移严格保持 null，不补 0。
    `residual` 给定时复用外部已算好的去趋势残差，避免逐个图斑重复拟合平面。
    """
    vel = np.asarray(vel_mm_yr, dtype="float64")
    coh = np.asarray(coherence, dtype="float64")
    valid = np.isfinite(vel) & np.isfinite(coh) & (coh >= coherence_min)
    masked = np.where(valid, vel, np.nan)

    if residual is not None:
        trend = None
        resid = np.where(valid, np.asarray(residual, dtype="float64"), np.nan)
    else:
        trend = _fit_plane(masked, valid, dem)
        resid = np.where(valid, masked - trend, np.nan)

    inner = (np.asarray(inner_mask, dtype=bool) if inner_mask is not None
             else np.ones(vel.shape, dtype=bool))
    ring = (np.asarray(ring_mask, dtype=bool) if ring_mask is not None
            else ~inner)

    funnel = None
    if _finite(resid[inner]).size and _finite(resid[ring]).size:
        funnel = _median(resid[inner]) - _median(resid[ring])

    grad = None
    if _finite(resid[inner]).size > 10:
        gy, gx = np.gradient(np.nan_to_num(resid, nan=0.0))
        grad = _p(np.hypot(gx, gy)[inner], 90)

    gamma_in = _median(coh[inner])
    gamma_bg = _median(coh[ring])
    delta_gamma = None
    if coherence_pre is not None:
        pre = np.asarray(coherence_pre, dtype="float64")
        if _finite(pre[inner]).size:
            delta_gamma = gamma_in - _median(pre[inner]) if gamma_in is not None else None

    if gamma_bg is not None and gamma_bg < coherence_min:
        ccd_status = "env_decorrelation"
    elif (gamma_bg is not None and gamma_in is not None
          and gamma_bg >= bg_coherent_min and gamma_in < ccd_coherence_max
          and delta_gamma is not None and delta_gamma <= ccd_delta_max):
        ccd_status = "local_ccd"
    else:
        ccd_status = "stable"

    return {
        "d1_vel_residual": resid,
        "d1_detrend_trend": trend,
        "d1_funnel_contrast_mm_yr": funnel,
        "d1_gradient_p90_mm_yr_per_px": grad,
        "d1_core_median_mm_yr": _median(resid[inner]),
        "d1_ring_median_mm_yr": _median(resid[ring]),
        "d2_gamma_in": gamma_in,
        "d2_gamma_bg": gamma_bg,
        "d2_delta_gamma": delta_gamma,
        "d2_status": ccd_status,
        "d2_ccd": ccd_status == "local_ccd",
        "d2_env_decorrelation": ccd_status == "env_decorrelation",
        "valid_pixels": int(valid.sum()),
    }


# ---------------------------------------------------------------------- DEM
def process_dem_rim_profile(
    dem: np.ndarray,
    slope_deg: np.ndarray,
    inner_mask: np.ndarray,
    rim_mask: np.ndarray,
    *,
    tpi100: np.ndarray | None = None,
) -> dict[str, Any]:
    """坑内/坑缘双环带地貌指纹：平底大采坑不会被误判为平原农田。"""
    inner = np.asarray(inner_mask, dtype=bool)
    rim = np.asarray(rim_mask, dtype=bool)
    slope_inner = _p(slope_deg[inner], 50)
    slope_rim = _p(slope_deg[rim], 90)
    elev_inner = _p(dem[inner], 10)
    elev_rim = _p(dem[rim], 90)
    relief = (elev_rim - elev_inner
              if elev_rim is not None and elev_inner is not None else None)
    tpi_inner = _p(tpi100[inner], 10) if tpi100 is not None else None

    is_pit = False
    if slope_rim is not None and slope_rim >= 12.0:
        is_pit = True
    if (relief is not None and relief >= 8.0
            and tpi_inner is not None and tpi_inner < 0):
        is_pit = True
    return {
        "slope_inner_p50": slope_inner,
        "slope_rim_p90": slope_rim,
        "tpi100_inner_p10": tpi_inner,
        "rim_floor_relief_m": relief,
        "elev_inner_p10": elev_inner,
        "elev_rim_p90": elev_rim,
        "pit_morphology": is_pit,
    }


# -------------------------------------------------------------------- VIIRS
def process_viirs_ring(
    core: float | np.ndarray,
    ring: float | np.ndarray,
    *,
    history_core: np.ndarray | None = None,
    cf_cvg: float | None = None,
    ring_light_max: float = 10.0,
) -> dict[str, Any]:
    """中心 500 m 核区减 1.5–3 km 外环背景；城区强光溢流时 F09 置 null。"""
    l_core = float(np.nanmean(core)) if np.size(core) else None
    l_ring = float(np.nanmean(ring)) if np.size(ring) else None
    l_net = (l_core - l_ring
             if l_core is not None and l_ring is not None else None)

    z = None
    if history_core is not None and l_core is not None:
        hist = _finite(history_core)
        if hist.size >= 6:
            med = float(np.median(hist))
            mad = float(np.median(np.abs(hist - med)))
            z = (l_core - med) / max(1.4826 * mad, 1e-6)

    valid = True
    reason = None
    if cf_cvg is not None and cf_cvg < 3:
        valid = False
        reason = "cf_cvg<3"
    elif l_ring is not None and l_ring > ring_light_max:
        valid = False
        reason = "urban_light_overflow"
    return {
        "L_core": l_core,
        "L_ring": l_ring,
        "L_net": l_net,
        "viirs_z": z,
        "cf_cvg": cf_cvg,
        "f09_valid": valid,
        "f09_invalid_reason": reason,
    }


__all__ = ["DW_CLASSES", "DW_INDEX", "process_dw_trajectory",
           "process_alphaearth_prototypes", "object_mean_vector",
           "l2_normalize", "process_s1_grd", "process_insar_dual",
           "process_dem_rim_profile", "process_viirs_ring"]