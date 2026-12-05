"""无泄漏 remining_zone 与复采/扩边轨（S7）合并工具。

`build_remining_zone` 只使用 2022–2024 历史谐波基线 + 通用地类/地形，
不读取 KNOWN_SITES 坐标，满足 Stage 2 评测零泄漏要求：
  - 排除 WorldCover 建成区/水体、L2 dw_built、可选大棚掩膜；
  - 可选地形门控 slope_deg >= 6° OR |TPI| >= 1.5 m；
  - 持续裸地核心 + 200 m 扩边环；
  - 历史高频扰动点 + 100 m 邻域环。

`merge_tracks` 按 IoU>0.30 去重：轨 1（nrt_new）优先，重叠的轨 2 图斑不重复
输出，并在轨 1 图斑上记 `dual_track_hit=True`。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
from scipy import ndimage

from .harmonic_baseline import HarmonicFit

PERSISTENT_BSI_MIN = 0.10
PERSISTENT_NDVI_MAX = 0.25
PERSISTENT_AMP1_MAX = 0.12
DISTURBANCE_BSI_B0_MIN = 0.15
DISTURBANCE_AMP2_MAX = 0.12
RIGID_WORLDCOVER = (50, 80)


@dataclass
class ReminingZoneResult:
    mask: np.ndarray
    persistent_core: np.ndarray
    disturbance_core: np.ndarray
    diagnostics: dict[str, Any] = field(default_factory=dict)


def _disk(radius_px: int) -> np.ndarray:
    r = max(0, int(radius_px))
    if r == 0:
        return np.ones((1, 1), dtype=bool)
    yy, xx = np.ogrid[-r:r + 1, -r:r + 1]
    return (xx * xx + yy * yy) <= r * r


def _dilate(mask: np.ndarray, radius_m: float, pixel_m: float) -> np.ndarray:
    radius_px = int(round(float(radius_m) / max(pixel_m, 1e-6)))
    if radius_px <= 0 or not mask.any():
        return mask.copy()
    return ndimage.binary_dilation(mask, structure=_disk(radius_px))


def _drop_small(mask: np.ndarray, min_px: int) -> np.ndarray:
    if min_px <= 1 or not mask.any():
        return mask
    lab, n = ndimage.label(mask, structure=np.ones((3, 3), dtype=int))
    if n == 0:
        return mask
    counts = np.bincount(lab.ravel(), minlength=n + 1)
    keep = counts >= int(min_px)
    keep[0] = False
    return keep[lab]


def _amplitude(beta: np.ndarray, i: int, j: int) -> np.ndarray:
    return np.hypot(np.asarray(beta)[..., i], np.asarray(beta)[..., j])


def _terrain_ok(slope_deg: np.ndarray | None, tpi: np.ndarray | None,
                slope_min_deg: float, tpi_min: float) -> np.ndarray | None:
    layers = []
    if slope_deg is not None:
        layers.append(np.asarray(slope_deg, dtype="float64") >= slope_min_deg)
    if tpi is not None:
        layers.append(np.abs(np.asarray(tpi, dtype="float64")) >= tpi_min)
    if not layers:
        return None
    out = layers[0]
    for layer in layers[1:]:
        out = out | layer
    return out


def _rigid_mask(shape: tuple[int, int], landcover: np.ndarray | None,
                dyn_built: np.ndarray | None,
                greenhouse_mask: np.ndarray | None,
                pgi: np.ndarray | None, ngi: np.ndarray | None) -> np.ndarray:
    rigid = np.zeros(shape, dtype=bool)
    if landcover is not None and np.shape(landcover) == shape:
        lc = np.asarray(landcover)
        for value in RIGID_WORLDCOVER:
            rigid |= lc == value
    if dyn_built is not None and np.shape(dyn_built) == shape:
        rigid |= np.nan_to_num(np.asarray(dyn_built, dtype="float64")) >= 0.40
    if greenhouse_mask is not None and np.shape(greenhouse_mask) == shape:
        rigid |= np.asarray(greenhouse_mask, dtype=bool)
    if pgi is not None and np.shape(pgi) == shape:
        rigid |= np.nan_to_num(np.asarray(pgi, dtype="float64")) >= 0.60
    if ngi is not None and np.shape(ngi) == shape:
        rigid |= np.nan_to_num(np.asarray(ngi, dtype="float64")) >= 0.60
    return rigid


def build_remining_zone(
    bsi_fit: HarmonicFit,
    ndvi_fit: HarmonicFit,
    *,
    valid: np.ndarray | None = None,
    landcover: np.ndarray | None = None,
    dyn_built: np.ndarray | None = None,
    slope_deg: np.ndarray | None = None,
    tpi: np.ndarray | None = None,
    greenhouse_mask: np.ndarray | None = None,
    pgi: np.ndarray | None = None,
    ngi: np.ndarray | None = None,
    pixel_area_m2: float = 400.0,
    min_core_area_m2: float = 5000.0,
    core_dilate_m: float = 200.0,
    disturbance_dilate_m: float = 100.0,
    rmad_percentile: float = 90.0,
    min_disturbance_px: int = 2,
    slope_min_deg: float = 6.0,
    tpi_min: float = 1.5,
    require_terrain: bool = False,
) -> ReminingZoneResult:
    """生成无泄漏 remining_zone；输入缺失的层按“不做该门控”处理。"""
    shape = tuple(np.shape(bsi_fit.resid_mad))
    if tuple(np.shape(ndvi_fit.beta))[:2] != shape:
        raise ValueError(f"BSI/NDVI 参数包网格不一致：{shape} vs "
                         f"{tuple(np.shape(ndvi_fit.beta))[:2]}")
    pixel_m = float(np.sqrt(max(pixel_area_m2, 1.0)))

    bsi_b0 = np.asarray(bsi_fit.beta)[..., 0]
    ndvi_b0 = np.asarray(ndvi_fit.beta)[..., 0]
    ndvi_amp1 = _amplitude(ndvi_fit.beta, 2, 3)
    ndvi_amp2 = _amplitude(ndvi_fit.beta, 4, 5)
    bsi_rmad = np.asarray(bsi_fit.resid_mad, dtype="float64")

    base_valid = (np.isfinite(bsi_b0) & np.isfinite(ndvi_b0)
                  & np.isfinite(ndvi_amp1) & np.isfinite(ndvi_amp2)
                  & np.isfinite(bsi_rmad))
    if valid is not None and np.shape(valid) == shape:
        base_valid &= np.asarray(valid, dtype=bool)
    rigid = _rigid_mask(shape, landcover, dyn_built, greenhouse_mask, pgi, ngi)
    base_valid &= ~rigid

    rmad_thr = (float(np.nanpercentile(bsi_rmad[base_valid], rmad_percentile))
                if base_valid.any() else np.inf)
    persistent = (base_valid
                  & (bsi_b0 >= PERSISTENT_BSI_MIN)
                  & (ndvi_b0 <= PERSISTENT_NDVI_MAX)
                  & (ndvi_amp1 <= PERSISTENT_AMP1_MAX))
    disturbance = (base_valid
                   & (bsi_rmad >= rmad_thr)
                   & (ndimage.maximum_filter(bsi_b0, size=3)
                      >= DISTURBANCE_BSI_B0_MIN)
                   & (ndvi_amp2 <= DISTURBANCE_AMP2_MAX))
    disturbance = _drop_small(disturbance, int(min_disturbance_px))

    terrain = _terrain_ok(slope_deg, tpi, slope_min_deg, tpi_min)
    if terrain is not None:
        persistent = persistent & terrain
        disturbance = disturbance & terrain
    elif require_terrain:
        persistent = np.zeros(shape, dtype=bool)
        disturbance = np.zeros(shape, dtype=bool)

    min_core_px = int(np.ceil(float(min_core_area_m2) / max(pixel_area_m2, 1e-6)))
    persistent = _drop_small(persistent, min_core_px)
    persistent_ring = _dilate(persistent, core_dilate_m, pixel_m)
    disturbance_ring = _dilate(disturbance, disturbance_dilate_m, pixel_m)
    zone = (persistent_ring | disturbance_ring) & base_valid

    diag = {
        "zone_px": int(zone.sum()),
        "zone_fraction": round(float(zone.mean()) if zone.size else 0.0, 6),
        "persistent_core_px": int(persistent.sum()),
        "disturbance_core_px": int(disturbance.sum()),
        "rigid_excluded_px": int((rigid & base_valid).sum()),
        "terrain_gate": terrain is not None,
        "require_terrain": bool(require_terrain),
        "pixel_m": round(pixel_m, 3),
        "params": {
            "rmad_percentile": rmad_percentile,
            "min_core_area_m2": min_core_area_m2,
            "core_dilate_m": core_dilate_m,
            "disturbance_dilate_m": disturbance_dilate_m,
            "slope_min_deg": slope_min_deg,
            "tpi_min": tpi_min,
        },
    }
    return ReminingZoneResult(mask=zone, persistent_core=persistent,
                              disturbance_core=disturbance,
                              diagnostics=diag)


def _iou(a: Any, b: Any) -> float:
    try:
        inter = a.intersection(b).area
        union = a.union(b).area
        return float(inter / union) if union > 0 else 0.0
    except Exception:
        return 0.0


def merge_tracks(primary: list[Any], secondary: list[Any],
                 *, iou_threshold: float = 0.30) -> tuple[list[Any], dict]:
    """轨 1 优先合并轨 2；重叠轨 2 不重复输出，轨 1 记 dual_track_hit。"""
    merged = list(primary)
    duplicates = 0
    for patch in secondary:
        best_iou = 0.0
        best_primary = None
        for current in merged:
            score = _iou(patch.geometry, current.geometry)
            if score > best_iou:
                best_iou, best_primary = score, current
        if best_primary is not None and best_iou > iou_threshold:
            best_primary.dual_track_hit = True
            duplicates += 1
        else:
            merged.append(patch)
    for i, patch in enumerate(merged, 1):
        patch.patch_id = i
    return merged, {"primary": len(primary), "secondary": len(secondary),
                    "duplicates": duplicates, "output": len(merged),
                    "iou_threshold": iou_threshold}


__all__ = ["ReminingZoneResult", "build_remining_zone", "merge_tracks"]