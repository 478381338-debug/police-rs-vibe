"""高分（GF-2 0.8 m / GF-1 2 m）专用处理算子（方案 §3.9）。

- 稳定区 ORB/AKAZE + RANSAC 亚像素配准误差（替代全图降采样 FFT）；
- 太阳高度角 + 阴影长度估算台阶/坑缘垂高（预标注 F02）；
- Frangi 线性管状滤波高亮矿山便道/车辙（预标注 F06）；
- 滑动窗口高对比度预检框（仅 GSD<=1.0 m，预标注 F07，机器预标注+人工复核）；
- HPF/高通滤波融合替代光谱畸变的 Brovey（Brovey 仅作可视化兜底）。
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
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


# ------------------------------------------------------------- 预标注（F02/F06/F07）
def solar_elevation_deg(lon: float, lat: float,
                        when: datetime | str | None) -> float | None:
    """按经纬度与 UTC 成像时间估算太阳高度角（NOAA 简化公式）。

    仅用于阴影垂高量级估计；XML 有实测 `SolarElevation` 时优先用实测值。
    """
    if isinstance(when, str):
        text = when.strip().replace("Z", "+00:00")
        try:
            when = datetime.fromisoformat(text)
        except ValueError:
            return None
    if not isinstance(when, datetime):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    when = when.astimezone(timezone.utc)
    day = when.timetuple().tm_yday
    decl = math.radians(-23.44 * math.cos(math.radians(360.0 / 365.0 * (day + 10))))
    hours = when.hour + when.minute / 60.0 + when.second / 3600.0
    solar_time = hours + float(lon) / 15.0
    hour_angle = math.radians(15.0 * (solar_time - 12.0))
    phi = math.radians(max(-89.0, min(89.0, float(lat))))
    sin_elev = (math.sin(phi) * math.sin(decl)
                + math.cos(phi) * math.cos(decl) * math.cos(hour_angle))
    return round(math.degrees(math.asin(max(-1.0, min(1.0, sin_elev)))), 2)


def shadow_mask_from_image(gray: np.ndarray,
                           rgb: np.ndarray | None = None,
                           *, percentile: float = 8.0) -> np.ndarray:
    """低亮度暗区掩膜；有真彩色时排除蓝色占优的水体，减少水面误判阴影。"""
    img = np.asarray(gray, dtype="float64")
    finite = img[np.isfinite(img)]
    if finite.size == 0:
        return np.zeros(img.shape, dtype=bool)
    threshold = float(np.percentile(finite, percentile))
    mask = np.isfinite(img) & (img <= threshold)
    if rgb is not None:
        arr = np.asarray(rgb, dtype="float64")
        if arr.ndim == 3 and arr.shape[2] >= 3:
            red, green, blue = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
            water = (blue > red * 1.05) & (blue > green * 0.98) & (mask)
            mask = mask & ~water
    return mask


def _as_gray(image: np.ndarray) -> np.ndarray:
    arr = np.asarray(image, dtype="float64")
    if arr.ndim == 3:
        arr = np.nanmean(arr[:, :, :3], axis=2)
    return arr


def _dilate(mask: np.ndarray, iterations: int = 2) -> np.ndarray:
    from scipy import ndimage as ndi

    return ndi.binary_dilation(np.asarray(mask, dtype=bool),
                               iterations=max(1, int(iterations)))


def pre_annotate_patch(after_gray: np.ndarray, *, gsd_m: float | None,
                       domain: str = "mining",
                       before_gray: np.ndarray | None = None,
                       after_rgb: np.ndarray | None = None,
                       shadow_mask: np.ndarray | None = None,
                       solar_elevation_deg_value: float | None = None,
                       solar_elevation_source: str | None = None,
                       registration_error_px: float | None = None,
                       max_boxes: int = 20) -> tuple[dict[str, Any], dict[str, Any]]:
    """统一预标注入口：F02 阴影垂高、F06 新增便道、F07 船机预检框。

    返回 `(annotations, overlays)`；`overlays` 只含 numpy 掩膜与框，供渲染
    叠加图使用。所有输出仅为人工复核辅助，不直接生成证据因子。
    """
    gray = _as_gray(after_gray)
    annotations: dict[str, Any] = {
        "status": "generated",
        "note": "机器预标注仅作人工复核辅助，不直接进入证据评分",
        "domain": domain,
        "f02_shadow": {"shadow_components": 0, "median_depth_m": None,
                       "max_depth_m": None},
        "f06_road": {"new_road_ratio": None, "new_road_length_est_m": None,
                     "suggested_f06": None},
        "f07_targets": {"allowed": False, "box_count": 0, "boxes": []},
    }
    overlays: dict[str, Any] = {"shadow_mask": None, "road_mask": None,
                                "boxes": []}

    mask = shadow_mask if shadow_mask is not None else shadow_mask_from_image(
        gray, after_rgb)
    overlays["shadow_mask"] = mask
    if solar_elevation_deg_value is not None and gsd_m:
        shadow = shadow_depth_from_mask(mask, solar_elevation_deg_value,
                                        float(gsd_m))
        shadow["solar_elevation_source"] = solar_elevation_source or "computed"
        annotations["f02_shadow"] = shadow

    road_after = frangi_road_mask(gray, sigmas=(1.0, 2.0))
    overlays["road_mask"] = road_after
    road_new = None
    if before_gray is not None:
        before_road = frangi_road_mask(_as_gray(before_gray), sigmas=(1.0, 2.0))
        road_new = road_after & ~_dilate(before_road, 2)
        overlays["road_mask"] = road_new
        total = int(gray.size) or 1
        ratio = float(np.count_nonzero(road_new)) / total
        gsd = float(gsd_m) if gsd_m else None
        annotations["f06_road"] = {
            "new_road_ratio": round(ratio, 4),
            "new_road_length_est_m": (round(float(np.count_nonzero(road_new)) * gsd, 1)
                                      if gsd else None),
            "suggested_f06": (round(1.0 if ratio >= 0.02 else 0.67 if ratio >= 0.008
                                    else 0.33 if ratio >= 0.003 else 0.0, 2)),
            "registration_error_px": registration_error_px,
        }
    else:
        annotations["f06_road"]["note"] = "缺变化前切片，未计算新增便道差值"

    if gsd_m is not None and float(gsd_m) <= 1.0:
        boxes = preannotate_targets(gray, window=24, stride=12, z_thresh=3.0,
                                    max_boxes=max(1, int(max_boxes)))
        annotations["f07_targets"] = {
            "allowed": True,
            "box_count": len(boxes),
            "boxes": boxes,
            "machine_preannotation_requires_human_review": True,
            "note": ("GSD<=1.0 m：仅提示船机/机械候选框，"
                     "必须人工确认后才能填 F07"),
        }
        overlays["boxes"] = boxes
    else:
        annotations["f07_targets"] = {
            "allowed": False,
            "reason": f"sensor_gsd_m={gsd_m} > 1.0 m 或未知，禁止 F07 预检",
            "boxes": [],
        }
    return annotations, overlays


def render_preannotation_overlay(base_png: str, dst_png: str,
                                 overlays: dict[str, Any], *,
                                 header_lines: list[str] | None = None,
                                 note: str = "机器预标注·仅作复核参考") -> bool:
    """在展示切片副本上绘制阴影/便道/预检框；严禁覆盖原始证据图。"""
    from pathlib import Path

    from PIL import Image, ImageDraw

    src, dst = Path(base_png), Path(dst_png)
    if src.resolve() == dst.resolve():
        raise ValueError("预标注图不得覆盖原始切片")
    base = Image.open(src).convert("RGBA")
    width, height = base.size

    def _fit(mask: np.ndarray) -> Image.Image:
        arr = (np.asarray(mask, dtype=bool) * 255).astype("uint8")
        img = Image.fromarray(arr, mode="L")
        if img.size != (width, height):
            img = img.resize((width, height), Image.NEAREST)
        return img

    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    shadow = overlays.get("shadow_mask")
    if shadow is not None and np.asarray(shadow).any():
        cyan = Image.new("RGBA", (width, height), (0, 255, 255, 0))
        cyan.putalpha(_fit(shadow).point(lambda v: int(v * 0.28)))
        layer = Image.alpha_composite(layer, cyan)
    road = overlays.get("road_mask")
    if road is not None and np.asarray(road).any():
        orange = Image.new("RGBA", (width, height), (255, 140, 0, 0))
        orange.putalpha(_fit(road).point(lambda v: int(v * 0.55)))
        layer = Image.alpha_composite(layer, orange)
    canvas = Image.alpha_composite(base, layer)
    draw = ImageDraw.Draw(canvas)
    ref_shape = None
    for key in ("shadow_mask", "road_mask"):
        value = overlays.get(key)
        if value is not None:
            ref_shape = np.asarray(value).shape
            break
    ref_h, ref_w = ref_shape if ref_shape else (height, width)
    scale_x, scale_y = width / max(1, ref_w), height / max(1, ref_h)
    for box in overlays.get("boxes") or []:
        bbox = box.get("bbox") or []
        if len(bbox) != 4:
            continue
        x0, y0, x1, y1 = (bbox[0] * scale_x, bbox[1] * scale_y,
                          bbox[2] * scale_x, bbox[3] * scale_y)
        # 红色虚线框
        dash = 6
        for x in range(int(x0), int(x1), dash * 2):
            draw.line([(x, y0), (min(x + dash, x1), y0)], fill=(255, 0, 0, 230), width=2)
            draw.line([(x, y1), (min(x + dash, x1), y1)], fill=(255, 0, 0, 230), width=2)
        for y in range(int(y0), int(y1), dash * 2):
            draw.line([(x0, y), (x0, min(y + dash, y1))], fill=(255, 0, 0, 230), width=2)
            draw.line([(x1, y), (x1, min(y + dash, y1))], fill=(255, 0, 0, 230), width=2)
    text = " · ".join([part for part in (header_lines or []) if part] + [note])
    try:
        bbox = draw.textbbox((0, 0), text)
        draw.rectangle([0, height - (bbox[3] + 8), bbox[2] + 10, height],
                       fill=(0, 0, 0, 190))
        draw.text((5, height - (bbox[3] + 5)), text, fill=(255, 210, 90, 255))
    except Exception:  # noqa: BLE001 - 字体缺失不影响叠加图
        pass
    dst.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(dst)
    return True


__all__ = ["orb_registration_error", "shadow_depth_from_mask",
           "frangi_road_mask", "preannotate_targets", "hpf_pansharpen",
           "solar_elevation_deg", "shadow_mask_from_image",
           "pre_annotate_patch", "render_preannotation_overlay"]