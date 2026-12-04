"""高分（GF-2 0.8 m / GF-1 2 m）专用处理算子（方案 §3.9）。

- 稳定区 ORB/AKAZE + RANSAC 亚像素配准误差（替代全图降采样 FFT）；
- 太阳高度角 + 阴影长度估算台阶/坑缘垂高（预标注 F02）；
- Frangi 线性管状滤波高亮矿山便道/车辙（预标注 F06）；
- 滑动窗口高对比度预检框（仅 GSD<=1.0 m，预标注 F07，机器预标注+人工复核）；
- HPF/高通滤波融合替代光谱畸变的 Brovey（Brovey 仅作可视化兜底）。
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np


def _to_uint8(image: np.ndarray) -> np.ndarray:
    arr = np.asarray(image, dtype="float64")
    finite = arr[np.isfinite(arr)]
    if finite.size == 0:
        return np.zeros(arr.shape, dtype="uint8")
    lo, hi = np.percentile(finite, [2, 98])
    if hi <= lo:
        hi = lo + 1.0
    return np.clip((np.nan_to_num(arr, nan=lo) - lo) / (hi - lo) * 255.0,
                   0, 255).astype("uint8")


def orb_registration_error(reference: np.ndarray, target: np.ndarray,
                           *, max_features: int = 4000,
                           ratio: float = 0.75,
                           ransac_px: float = 2.0) -> dict[str, Any]:
    """稳定背景区 ORB + RANSAC 刚体/仿射估计，返回亚像素配准误差。"""
    try:
        import cv2
    except Exception:
        return {"method": "orb", "available": False, "error": "opencv 未安装"}
    ref = _to_uint8(reference)
    tgt = _to_uint8(target)
    orb = cv2.ORB_create(nfeatures=int(max_features))
    kp1, des1 = orb.detectAndCompute(ref, None)
    kp2, des2 = orb.detectAndCompute(tgt, None)
    if des1 is None or des2 is None or len(kp1) < 8 or len(kp2) < 8:
        return {"method": "orb", "available": True, "error": "特征点不足",
                "keypoints_ref": len(kp1), "keypoints_target": len(kp2)}
    matcher = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=False)
    knn = matcher.knnMatch(des1, des2, k=2)
    good = [m for pair in knn if len(pair) == 2
            for m, n in [pair] if m.distance < ratio * n.distance]
    if len(good) < 8:
        return {"method": "orb", "available": True, "error": "匹配点不足",
                "matches": len(good)}
    src = np.float32([kp1[m.queryIdx].pt for m in good])
    dst = np.float32([kp2[m.trainIdx].pt for m in good])
    model, inliers = cv2.estimateAffinePartial2D(
        src, dst, method=cv2.RANSAC, ransacReprojThreshold=float(ransac_px))
    if model is None:
        return {"method": "orb", "available": True, "error": "RANSAC 失败",
                "matches": len(good)}
    dx, dy = float(model[0, 2]), float(model[1, 2])
    scale = float(math.hypot(model[0, 0], model[1, 0]))
    inlier_count = int(inliers.sum()) if inliers is not None else 0
    return {
        "method": "orb_ransac",
        "available": True,
        "error_px": round(math.hypot(dx, dy), 3),
        "dx_px": round(dx, 3),
        "dy_px": round(dy, 3),
        "scale": round(scale, 5),
        "matches": len(good),
        "inliers": inlier_count,
        "registration_ok": math.hypot(dx, dy) <= 1.0 and abs(scale - 1.0) <= 0.01,
    }


def shadow_depth_from_mask(shadow_mask: np.ndarray, solar_elevation_deg: float,
                           pixel_size_m: float) -> dict[str, Any]:
    """阴影长度 → 近似垂高 H = L * tan(太阳高度角)。

    阴影长度取连通域最大主轴跨度（像素包络），仅作预标注量级估计，
    不用于土方量精算。
    """
    from scipy import ndimage as ndi

    mask = np.asarray(shadow_mask, dtype=bool)
    if not mask.any():
        return {"shadow_components": 0, "median_depth_m": None,
                "max_depth_m": None}
    lab, n = ndi.label(mask, structure=np.ones((3, 3), dtype=int))
    theta = math.radians(max(1.0, min(89.0, float(solar_elevation_deg))))
    depths = []
    for cid in range(1, n + 1):
        ys, xs = np.where(lab == cid)
        if ys.size < 4:
            continue
        length_px = max(float(np.ptp(ys) + 1), float(np.ptp(xs) + 1))
        depths.append(length_px * float(pixel_size_m) * math.tan(theta))
    if not depths:
        return {"shadow_components": 0, "median_depth_m": None,
                "max_depth_m": None}
    return {
        "shadow_components": len(depths),
        "median_depth_m": round(float(np.median(depths)), 2),
        "max_depth_m": round(float(np.max(depths)), 2),
        "solar_elevation_deg": round(float(solar_elevation_deg), 2),
        "note": "阴影垂高为预标注量级估计，不用于土方量精算",
    }


def frangi_road_mask(gray: np.ndarray, *, sigmas: tuple[float, ...] = (1.0, 2.0),
                     threshold: float = 0.02) -> np.ndarray:
    """Frangi 管状滤波：高亮 2–6 m 宽的新增便道/车辙（预标注 F06）。"""
    from scipy import ndimage as ndi

    img = np.asarray(gray, dtype="float64")
    img = np.nan_to_num(img, nan=float(np.nanmedian(img)) if np.isfinite(img).any() else 0.0)
    best = np.zeros_like(img)
    for sigma in sigmas:
        dxx = ndi.gaussian_filter(img, sigma, order=(0, 2))
        dyy = ndi.gaussian_filter(img, sigma, order=(2, 0))
        dxy = ndi.gaussian_filter(img, sigma, order=(1, 1))
        # Hessian 特征值（解析解）
        tmp = np.sqrt(np.maximum((dxx - dyy) ** 2 + 4 * dxy ** 2, 0.0))
        lam1 = 0.5 * (dxx + dyy + tmp)
        lam2 = 0.5 * (dxx + dyy - tmp)
        abs1 = np.abs(lam1)
        abs2 = np.abs(lam2)
        small = np.minimum(abs1, abs2)
        large = np.maximum(abs1, abs2)
        with np.errstate(invalid="ignore", divide="ignore"):
            vessel = np.where(large > 1e-9, small / np.maximum(large, 1e-9), 0.0)
        best = np.maximum(best, vessel * (large > threshold))
    return best > threshold


def preannotate_targets(gray: np.ndarray, *, window: int = 24, stride: int = 12,
                        z_thresh: float = 3.0,
                        max_boxes: int = 30) -> list[dict[str, Any]]:
    """滑动窗口高对比度预检框（仅 GSD<=1.0 m，机器预标注+人工复核）。"""
    img = np.asarray(gray, dtype="float64")
    img = np.nan_to_num(img, nan=float(np.nanmedian(img)))
    h, w = img.shape
    boxes: list[dict[str, Any]] = []
    global_std = float(np.nanstd(img)) or 1.0
    for y in range(0, max(1, h - window + 1), stride):
        for x in range(0, max(1, w - window + 1), stride):
            tile = img[y:y + window, x:x + window]
            if tile.size < window * window * 0.8:
                continue
            score = float(np.nanstd(tile) / global_std)
            if score >= z_thresh:
                boxes.append({"bbox": [int(x), int(y), int(x + window),
                                       int(y + window)],
                              "score": round(score, 3)})
    boxes.sort(key=lambda b: b["score"], reverse=True)
    return boxes[:max_boxes]


def hpf_pansharpen(pan: np.ndarray, ms_upsampled: np.ndarray,
                   *, sigma: float = 2.0, clip: tuple[float, float] = (0.0, 1.0)
                   ) -> np.ndarray:
    """高通滤波（HPF）融合：把全色高频细节注入上采样多光谱。

    优先于光谱畸变的 Brovey；Brovey 仅允许极端兜底可视化。
    """
    from scipy import ndimage as ndi

    pan_arr = np.asarray(pan, dtype="float64")
    ms = np.asarray(ms_upsampled, dtype="float64")
    pan_low = ndi.gaussian_filter(pan_arr, sigma)
    detail = pan_arr - pan_low
    if ms.ndim == 3:
        out = ms + detail[None, ...]
    else:
        out = ms + detail
    return np.clip(out, clip[0], clip[1])


__all__ = ["orb_registration_error", "shadow_depth_from_mask",
           "frangi_road_mask", "preannotate_targets", "hpf_pansharpen"]