"""河道双源（SAR + 光学）物理水体平衡与河宽形态分析内核。

本模块为本项目自主设计实现，面向河道采砂与侵占监测场景：
- Lee 斑点滤波（SAR 降噪）
- Potts-ICM 空间平滑与 MMU 最小制图单元过滤
- 严格区分双源有效域 Omega_valid 与观测盲窗 U_km2（缺测不补 0）
- 面积守恒水体平衡：W_pre / W_post / A_N（新增水面）/ A_R（退缩水面）/ A_net
- 区分连通河道涨水与非连通孤立新增水坑（滩涂采砂积水坑判别核心）
- 河宽估算与河宽分级（wide >=50m / medium 20~50m / scale_limited <20m）
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy import ndimage as ndi


def lee_filter(img: np.ndarray, valid: np.ndarray, k: int = 5, cu2: float = 0.06) -> np.ndarray:
    """针对 SAR 线性/dB 影像的掩膜 Lee 滤波。"""
    img32 = np.where(valid, img, 0.0).astype(np.float32)
    m = valid.astype(np.float32)
    den = np.maximum(ndi.uniform_filter(m, k, mode="nearest"), 1e-3)
    mu = ndi.uniform_filter(img32 * m, k, mode="nearest") / den
    var = ndi.uniform_filter(img32 * img32 * m, k, mode="nearest") / den - mu * mu
    var = np.maximum(var, 0.0)
    kk = np.maximum(0.0, (var - (mu * mu) * cu2) / (var + 1e-6))
    out = np.where(valid, mu + kk * (img32 - mu), np.nan)
    return out.astype(np.float32)


def potts_icm(prob: np.ndarray, valid: np.ndarray, lam: float = 0.35, rounds: int = 3) -> np.ndarray:
    """Potts-MRF 迭代条件模式平滑（8 邻域）。"""
    p = np.where(valid, np.clip(prob, 0.0, 1.0), 0.0).astype(np.float32)
    for _ in range(rounds):
        nb = (
            np.roll(p, 1, 0) + np.roll(p, -1, 0)
            + np.roll(p, 1, 1) + np.roll(p, -1, 1)
            + np.roll(np.roll(p, 1, 0), 1, 1) + np.roll(np.roll(p, 1, 0), -1, 1)
            + np.roll(np.roll(p, -1, 0), 1, 1) + np.roll(np.roll(p, -1, 0), -1, 1)
        ) / 8.0
        p = np.clip(p + lam * (nb - 0.5), 0.0, 1.0)
        p[~valid] = 0.0
    return p


def apply_mmu(mask: np.ndarray, min_px: int = 10) -> np.ndarray:
    """最小制图单元过滤（8 连通）。"""
    mask_b = np.asarray(mask, dtype=bool)
    if not mask_b.any():
        return mask_b
    lab, n = ndi.label(mask_b, structure=np.ones((3, 3), dtype=int))
    if n == 0:
        return mask_b
    sizes = np.bincount(lab.ravel())
    keep = sizes >= int(min_px)
    keep[0] = False
    return keep[lab]


def calibrate_sar_water_threshold(
    vv: np.ndarray,
    valid: np.ndarray,
    permanent_water_hint: np.ndarray | None = None,
    default_db: float = -18.0,
) -> float:
    """用常年水体样本自适应校准 SAR VV 水体阈值（限制在 [-21, -14] dB）。"""
    if permanent_water_hint is not None:
        sample = vv[valid & permanent_water_hint & np.isfinite(vv) & (vv > -45.0) & (vv < 5.0)]
        if sample.size >= 40:
            q90 = float(np.percentile(sample, 90))
            return float(np.clip(q90 + 1.2, -21.0, -14.0))
    return float(default_db)


def estimate_river_width_metrics(
    water_mask: np.ndarray,
    pixel_size_m: float = 10.0,
) -> dict[str, Any]:
    """用欧氏距离变换估算河道特征宽度（2 × 骨架处距岸距离）并判定尺度分级。"""
    wm = np.asarray(water_mask, dtype=bool)
    if int(wm.sum()) < 20:
        return {
            "water_pixels": int(wm.sum()),
            "median_width_m": None,
            "p90_width_m": None,
            "scale_tier": "scale_limited",
            "scale_note": "有效水面像元不足，10 m 遥感无法可靠估算河宽",
        }
    dist_m = ndi.distance_transform_edt(wm) * float(pixel_size_m)
    # 局部极大值近似中心线半宽（3x3 最大值滤出河心脊线）
    local_max = (dist_m == ndi.maximum_filter(dist_m, size=3)) & (dist_m >= pixel_size_m * 0.8)
    spine = dist_m[local_max]
    if spine.size < 5:
        spine = dist_m[wm]
    widths = 2.0 * spine
    med_w = float(np.median(widths))
    p90_w = float(np.percentile(widths, 90))
    if med_w >= 50.0:
        tier = "wide"
        note = "宽河道（>=50 m）：支持采砂、侵占与水体异常全指标测算"
    elif med_w >= 20.0:
        tier = "medium"
        note = "中等河道（20–50 m）：水体异常仅在中心纯水像元计算，重点监测岸滩采砂与侵占"
    else:
        tier = "scale_limited"
        note = "窄河道（<20 m）：10 m 遥感混合像元严重，水体异常与小型采砂需依赖 GF-2/无人机复核"
    return {
        "water_pixels": int(wm.sum()),
        "median_width_m": round(med_w, 1),
        "p90_width_m": round(p90_w, 1),
        "scale_tier": tier,
        "scale_note": note,
    }


def compute_local_width_contraction(
    w_pre: np.ndarray,
    w_post: np.ndarray,
    valid: np.ndarray,
    pixel_size_m: float = 10.0,
) -> np.ndarray:
    """估算每个退缩像元对应的局部河宽收缩比 (W_pre - W_post) / W_pre ∈ [0, 1]。"""
    d_pre = ndi.distance_transform_edt(w_pre) * float(pixel_size_m)
    d_post = ndi.distance_transform_edt(w_post) * float(pixel_size_m)
    # 局部参考半宽取 15x15 窗口最大半宽，避免在边缘处分母为 0
    ref_half = ndi.maximum_filter(d_pre, size=15)
    post_half = ndi.maximum_filter(d_post, size=15)
    contraction = np.zeros(w_pre.shape, dtype=np.float32)
    ok = valid & (ref_half > pixel_size_m * 0.5)
    contraction[ok] = np.clip((ref_half[ok] - post_half[ok]) / np.maximum(ref_half[ok], 1e-3), 0.0, 1.0)
    return contraction


@dataclass
class WaterBalanceResult:
    source_mode: str            # dual_s1_s2 | optical_only | sar_only | no_data
    valid_mask: np.ndarray      # bool (H, W)
    unknown_mask: np.ndarray    # bool (H, W)
    w_pre: np.ndarray           # bool (H, W) 基线水面
    w_post: np.ndarray          # bool (H, W) 目标水面
    w_core: np.ndarray          # bool (H, W) 内缩 1 像元的纯水面核 Zone-W
    w_new: np.ndarray           # bool (H, W) 新增水面 A_N
    w_receded: np.ndarray       # bool (H, W) 退缩水面 A_R
    isolated_new_water: np.ndarray  # bool (H, W) 非连通孤立新增水坑（采砂坑强特征）
    scour_mask: np.ndarray      # bool (H, W) 河岸冲刷/植被骤失 dNDVI < -0.25
    width_contraction: np.ndarray   # float32 (H, W) 局部河宽收缩率
    stats: dict[str, Any]       # 面积守恒、有效观测率、河宽分级、阈值元信息


def compute_water_balance(
    corridor_mask: np.ndarray,
    *,
    pixel_size_m: float = 10.0,
    vv_pre: np.ndarray | None = None,
    vv_post: np.ndarray | None = None,
    ndwi_pre: np.ndarray | None = None,
    mndwi_pre: np.ndarray | None = None,
    mndwi_post: np.ndarray | None = None,
    dndvi: np.ndarray | None = None,
    opt_valid_pre: np.ndarray | None = None,
    opt_valid_post: np.ndarray | None = None,
    jrc_occ: np.ndarray | None = None,
    vv_thresh_db: float | None = None,
    mmu_px: int = 8,
) -> WaterBalanceResult:
    """执行河道双源/单源物理水体平衡。

    本项目双源/单源水体平衡计算规则（缺测像元不参与统计，不补 0）：
    - 双源（S1 + S2 均有效）：
        W_pre  = valid & ((JRC>=90) | (VV_pre < tau & (NDWI_pre > 0.08 | MNDWI_pre > 0.05)))
        W_post = valid & (VV_post < tau) & (MNDWI_post > 0.0) & (dNDVI < 0.12)
    - 纯光学（无 S1 时）：
        W_pre  = valid & ((JRC>=90) | (MNDWI_pre > 0.05) | (NDWI_pre > 0.12))
        W_post = valid & (MNDWI_post > 0.0) & (dNDVI < 0.12)
    - 纯 SAR 补盲（多云光学缺失但 S1 有效时）：
        W_pre  = valid & ((JRC>=90) | (VV_pre_lee < tau))
        W_post = valid & (VV_post_lee < tau)  + Potts-ICM 平滑
    """
    cm = np.asarray(corridor_mask, dtype=bool)
    H, W = cm.shape
    px_km2 = (float(pixel_size_m) ** 2) / 1e6
    px_ha = (float(pixel_size_m) ** 2) / 1e4

    has_s1_pre = vv_pre is not None and np.isfinite(vv_pre).any()
    has_s1_post = vv_post is not None and np.isfinite(vv_post).any()
    has_s1 = has_s1_pre and has_s1_post

    has_opt_pre = (mndwi_pre is not None or ndwi_pre is not None)
    has_opt_post = mndwi_post is not None

    s1_valid = np.zeros((H, W), dtype=bool)
    if has_s1:
        s1_valid = (
            cm
            & np.isfinite(vv_pre) & (vv_pre > -45.0) & (vv_pre < 15.0)
            & np.isfinite(vv_post) & (vv_post > -45.0) & (vv_post < 15.0)
        )

    opt_valid = np.zeros((H, W), dtype=bool)
    if has_opt_pre and has_opt_post:
        vp = opt_valid_pre if opt_valid_pre is not None else np.ones((H, W), dtype=bool)
        vq = opt_valid_post if opt_valid_post is not None else np.ones((H, W), dtype=bool)
        pre_ok = np.isfinite(mndwi_pre) if mndwi_pre is not None else np.isfinite(ndwi_pre)
        opt_valid = cm & vp & vq & pre_ok & np.isfinite(mndwi_post)

    dual_valid = s1_valid & opt_valid
    corridor_px = int(cm.sum())
    dual_ratio = float(dual_valid.sum()) / max(corridor_px, 1)
    opt_ratio = float(opt_valid.sum()) / max(corridor_px, 1)
    s1_ratio = float(s1_valid.sum()) / max(corridor_px, 1)

    jrc_perm = (jrc_occ >= 90.0) if (jrc_occ is not None and np.isfinite(jrc_occ).any()) else np.zeros((H, W), dtype=bool)

    # 决定运行模式（双源交集>=30%优先；交集不足时回退到覆盖率更高的单源，避免丢弃有效观测）
    mode_fallback_reason = None
    if dual_ratio >= 0.30:
        source_mode = "dual_s1_s2"
        valid = dual_valid
    elif opt_ratio >= 0.30 or s1_ratio >= 0.30:
        if opt_ratio >= s1_ratio:
            source_mode = "optical_only"
            valid = opt_valid
            mode_fallback_reason = "low_dual_overlap_use_optical" if dual_ratio > 0 else "no_sar_coverage"
        else:
            source_mode = "sar_only"
            valid = s1_valid
            mode_fallback_reason = "low_dual_overlap_use_sar" if dual_ratio > 0 else "no_optical_coverage"
    elif max(dual_ratio, opt_ratio, s1_ratio) > 0:
        if opt_ratio >= s1_ratio and opt_ratio >= dual_ratio:
            source_mode = "optical_only"
            valid = opt_valid
            mode_fallback_reason = "degraded_sparse_optical"
        elif s1_ratio >= opt_ratio and s1_ratio >= dual_ratio:
            source_mode = "sar_only"
            valid = s1_valid
            mode_fallback_reason = "degraded_sparse_sar"
        else:
            source_mode = "dual_s1_s2"
            valid = dual_valid
            mode_fallback_reason = "degraded_sparse_dual"
    else:
        source_mode = "no_data"
        valid = np.zeros((H, W), dtype=bool)
        mode_fallback_reason = "no_valid_pixels"

    unknown = cm & ~valid
    dndvi_arr = dndvi if dndvi is not None else np.zeros((H, W), dtype=np.float32)
    dndvi_ok = np.where(np.isfinite(dndvi_arr), dndvi_arr, 0.0)

    tau_vv = None
    w_pre = np.zeros((H, W), dtype=bool)
    w_post = np.zeros((H, W), dtype=bool)
    conflict_mask = np.zeros((H, W), dtype=bool)

    if source_mode == "dual_s1_s2":
        vv_pre_f = lee_filter(vv_pre, valid, k=5)
        vv_post_f = lee_filter(vv_post, valid, k=5)
        hint = jrc_perm | (mndwi_pre > 0.10 if mndwi_pre is not None else ndwi_pre > 0.15)
        tau_vv = vv_thresh_db if vv_thresh_db is not None else calibrate_sar_water_threshold(vv_pre_f, valid, hint)
        opt_pre_water = np.zeros((H, W), dtype=bool)
        if mndwi_pre is not None:
            opt_pre_water |= (mndwi_pre > 0.05)
        if ndwi_pre is not None:
            opt_pre_water |= (ndwi_pre > 0.08)
        w_pre = valid & (jrc_perm | ((vv_pre_f < tau_vv) & opt_pre_water) | (opt_pre_water & (mndwi_pre > 0.18 if mndwi_pre is not None else False)))
        sar_post_water = vv_post_f < tau_vv
        opt_post_nonwater = mndwi_post < -0.10
        opt_post_strong_water = mndwi_post > 0.15
        sar_post_dry = vv_post_f >= (tau_vv + 2.5)
        conflict_mask = valid & ((sar_post_water & opt_post_nonwater) | (opt_post_strong_water & sar_post_dry))
        w_post = valid & (
            ((vv_post_f < tau_vv) & (mndwi_post > -0.02))
            | (opt_post_strong_water & (vv_post_f < tau_vv + 2.5))
        ) & (dndvi_ok < 0.12)
    elif source_mode == "optical_only":
        opt_pre_water = np.zeros((H, W), dtype=bool)
        if mndwi_pre is not None:
            opt_pre_water |= (mndwi_pre > 0.03)
        if ndwi_pre is not None:
            opt_pre_water |= (ndwi_pre > 0.10)
        w_pre = valid & (jrc_perm | opt_pre_water)
        w_post = valid & (mndwi_post > 0.03) & (dndvi_ok < 0.12)
    elif source_mode == "sar_only":
        vv_pre_f = lee_filter(vv_pre, valid, k=5)
        vv_post_f = lee_filter(vv_post, valid, k=5)
        tau_vv = vv_thresh_db if vv_thresh_db is not None else calibrate_sar_water_threshold(vv_pre_f, valid, jrc_perm)
        p_pre = potts_icm(1.0 / (1.0 + np.exp((vv_pre_f - tau_vv) / 1.5)), valid)
        p_post = potts_icm(1.0 / (1.0 + np.exp((vv_post_f - tau_vv) / 1.5)), valid)
        w_pre = valid & (jrc_perm | (p_pre >= 0.5))
        w_post = valid & (p_post >= 0.5)

    # 形态学闭运算 + MMU 过滤
    if valid.any():
        struct = np.ones((3, 3), dtype=bool)
        w_pre = apply_mmu(ndi.binary_closing(w_pre, structure=struct), mmu_px) & valid
        w_post = apply_mmu(ndi.binary_closing(w_post, structure=struct), mmu_px) & valid

    w_new = w_post & ~w_pre
    w_receded = w_pre & ~w_post

    # 纯水面核 Zone-W：按常年水域（JRC>=85）或基线水面确定，再向内腐蚀 1 像元
    # 去岸边混合像元。不能取目标期水面，否则藻华/浑浊导致 NDVI 抬升的像元会被
    # 排除在异常检测之外（实施方案 §3.1 / §4.3）。
    core_base = ((jrc_occ >= 85.0) if (jrc_occ is not None and np.isfinite(jrc_occ).any())
                 else w_pre)
    w_core = ndi.binary_erosion(core_base, structure=np.ones((3, 3), dtype=bool)) & valid

    # 孤立新增水坑（与基线主河道 1 像元外扩不连通的新增水体 -> 滩涂采砂积水坑强特征）
    w_pre_dil = ndi.binary_dilation(w_pre, structure=np.ones((3, 3), dtype=bool))
    isolated_new = np.zeros((H, W), dtype=bool)
    if w_new.any():
        lab, n = ndi.label(w_new, structure=np.ones((3, 3), dtype=int))
        for cid in range(1, n + 1):
            comp = lab == cid
            px_cnt = int(comp.sum())
            if px_cnt < max(4, mmu_px // 2):
                continue
            # 与基线主河道无接触且面积 <= 15 ha（排除大面积湖泊漫滩）
            if not (comp & w_pre_dil).any() and (px_cnt * px_ha <= 15.0):
                isolated_new |= comp

    scour_mask = valid & np.isfinite(dndvi_arr) & (dndvi_arr < -0.25)
    width_contraction = compute_local_width_contraction(w_pre, w_post, valid, pixel_size_m)
    width_info = estimate_river_width_metrics(w_pre if w_pre.sum() >= w_post.sum() else w_post, pixel_size_m)

    a_corridor_km2 = corridor_px * px_km2
    a_valid_km2 = int(valid.sum()) * px_km2
    a_unknown_km2 = int(unknown.sum()) * px_km2
    a_pre_km2 = int(w_pre.sum()) * px_km2
    a_post_km2 = int(w_post.sum()) * px_km2
    a_new_km2 = int(w_new.sum()) * px_km2
    a_rec_km2 = int(w_receded.sum()) * px_km2
    a_net_km2 = a_post_km2 - a_pre_km2
    valid_ratio = round(float(valid.sum()) / max(corridor_px, 1), 4)
    obs_status = "valid" if valid_ratio >= 0.80 else ("degraded" if valid_ratio >= 0.30 else "gap")
    conflict_px = int(conflict_mask.sum())
    conflict_ratio = round(float(conflict_px) / max(int(valid.sum()), 1), 4)
    has_source_conflict = conflict_px >= max(4, mmu_px // 2) and conflict_ratio >= 0.01
    review_stop_recommended = (obs_status == "gap") or has_source_conflict

    stats = {
        "source_mode": source_mode,
        "mode_fallback_reason": mode_fallback_reason,
        "dual_overlap_ratio": round(dual_ratio, 4),
        "observation_status": obs_status,
        "valid_ratio": valid_ratio,
        "corridor_km2": round(a_corridor_km2, 4),
        "valid_km2": round(a_valid_km2, 4),
        "unknown_km2": round(a_unknown_km2, 4),
        "A_pre_km2": round(a_pre_km2, 4),
        "A_post_km2": round(a_post_km2, 4),
        "A_N_km2": round(a_new_km2, 4),
        "A_R_km2": round(a_rec_km2, 4),
        "A_net_km2": round(a_net_km2, 4),
        "isolated_pit_water_ha": round(int(isolated_new.sum()) * px_ha, 3),
        "scour_ha": round(int(scour_mask.sum()) * px_ha, 3),
        "conflict_px": conflict_px,
        "conflict_ratio": conflict_ratio,
        "conflict_ha": round(conflict_px * px_ha, 3),
        "has_source_conflict": has_source_conflict,
        "review_stop_recommended": review_stop_recommended,
        "tau_vv_db": round(tau_vv, 2) if tau_vv is not None else None,
        **width_info,
    }

    return WaterBalanceResult(
        source_mode=source_mode,
        valid_mask=valid,
        unknown_mask=unknown,
        w_pre=w_pre,
        w_post=w_post,
        w_core=w_core,
        w_new=w_new,
        w_receded=w_receded,
        isolated_new_water=isolated_new,
        scour_mask=scour_mask,
        width_contraction=width_contraction,
        stats=stats,
    )
