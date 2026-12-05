"""基线合成、时序变化检测、图斑矢量化。

判定逻辑（四要素交叉，避免单一指标假阳性）：
    1) 裸地指数相对上年同季显著上升      delta_bsi
    2) 植被指数相对上年同季显著下降      ndvi_drop
    3) 当期本身就是裸的（排除农地翻耕）  bsi_abs
    4) 不是水体                          mndwi
    5) 偏离全体像元分布足够远            robust z
最后按面积阈值过滤，输出矢量图斑。
"""
from __future__ import annotations

import warnings
from dataclasses import dataclass
from typing import Any

import numpy as np
from rasterio import features
from scipy import ndimage
from shapely.geometry import shape as shp_shape

from .landcover import classify_disturbance_patch, landcover_fractions, patch_morphology
from .settings import Thresholds


def nanmedian(stack: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """逐像元中值合成，忽略无效像元。"""
    a = np.where(valid, stack, np.nan).astype("float32")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        out = np.nanmedian(a, axis=0)
    return out.astype("float32")


def robust_z(x: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """稳健 z 分数：用中位数与 MAD，抗异常值。"""
    v = x[valid & np.isfinite(x)]
    if v.size < 100:
        return np.zeros_like(x, dtype="float32")
    med = float(np.median(v))
    mad = float(np.median(np.abs(v - med)))
    scale = 1.4826 * mad if mad > 1e-6 else float(np.std(v)) or 1.0
    return ((x - med) / scale).astype("float32")


@dataclass
class Patch:
    patch_id: int
    geometry: Any
    area_m2: float
    mean_delta_bsi: float
    max_delta_bsi: float
    mean_ndvi_drop: float
    mean_ndbi: float
    mean_iron: float
    centroid_lon: float | None = None
    centroid_lat: float | None = None
    layer: str = "mine_candidate"
    layer_reason: str = ""
    suppressed: bool = False
    greenhouse_score: float = 0.0
    cropland_frac: float | None = None
    rectangularity: float = 0.0
    aspect_ratio: float = 1.0
    crop_prior_source: str | None = None
    terrain_class: str | None = None
    semantic_note: str | None = None
    dyn_crops_p50: float | None = None
    slope_deg: float | None = None
    tpi: float | None = None
    ae_cosine_dist: float | None = None
    hist_bare_years: float | None = None
    temporal_confirm: bool = True
    track: str = "nrt_new"
    scenario: str | None = None
    dual_track_hit: bool = False
    in_remining_zone: bool = False

    def as_properties(self) -> dict[str, Any]:
        return {
            "patch_id": self.patch_id,
            "area_m2": round(self.area_m2, 1),
            "area_mu": round(self.area_m2 / 666.6667, 2),  # 亩，便于基层阅读
            "mean_delta_bsi": round(float(self.mean_delta_bsi), 4),
            "max_delta_bsi": round(float(self.max_delta_bsi), 4),
            "mean_ndvi_drop": round(float(self.mean_ndvi_drop), 4),
            "mean_ndbi": round(float(self.mean_ndbi), 4),
            "mean_iron": round(float(self.mean_iron), 3),
            "centroid_lon": self.centroid_lon,
            "centroid_lat": self.centroid_lat,
            "layer": self.layer,
            "layer_reason": self.layer_reason,
            "suppressed": self.suppressed,
            "greenhouse_score": self.greenhouse_score,
            "cropland_frac": self.cropland_frac,
            "rectangularity": self.rectangularity,
            "aspect_ratio": self.aspect_ratio,
            "crop_prior_source": self.crop_prior_source,
            "terrain_class": self.terrain_class,
            "semantic_note": self.semantic_note,
            "dw_crops_p50": self.dyn_crops_p50,
            "slope_deg": self.slope_deg,
            "tpi": self.tpi,
            "ae_cosine_dist": self.ae_cosine_dist,
            "hist_bare_years": self.hist_bare_years,
            "temporal_confirm": self.temporal_confirm,
            "track": self.track,
            "scenario": self.scenario,
            "dual_track_hit": self.dual_track_hit,
            "in_remining_zone": self.in_remining_zone,
        }


def detect_patches(
    idx_now: dict[str, np.ndarray],
    idx_base: dict[str, np.ndarray],
    transform,
    crs,
    thr: Thresholds,
    landcover: np.ndarray | None = None,
    dyn_crops: np.ndarray | None = None,
    slope_deg: np.ndarray | None = None,
    tpi: np.ndarray | None = None,
    ae_cosine_dist: np.ndarray | None = None,
    hist_bare_years: np.ndarray | None = None,
    z_override: np.ndarray | None = None,
    confirm_mask: np.ndarray | None = None,
    require_confirm: bool = False,
    zone_mask: np.ndarray | None = None,
    delta_bias: np.ndarray | float = 0.0,
    drop_bias: np.ndarray | float = 0.0,
) -> list[Patch]:
    """对单期“当期指数”与“基线指数”做变化检测。

    dyn_crops/slope_deg/tpi/ae_cosine_dist/hist_bare_years 为可选 L2/L3/L5/L6
    槽位栅格，缺失时传 None，判定退回静态 WorldCover 口径。
    z_override 为谐波基线给出的分层残差 z（替代整幅图 robust_z）；
    confirm_mask 为增量 CUSUM 的跨景确认掩膜。require_confirm=True 时用它
    过滤候选（多景确认模式）；False 时只写 temporal_confirm 软标注。
    zone_mask 为可选空间门控（如 remining_zone），仅在掩膜内检测。
    delta_bias/drop_bias 为本景整景偏移（BSI 残差中值 / NDVI 残差中值），
    从 delta_bsi 与 ndvi_drop 中扣除，避免整景物候/大气偏移吃掉阈值。
    """
    bsi_now, bsi_base = idx_now["bsi"], idx_base["bsi"]
    ndvi_now, ndvi_base = idx_now["ndvi"], idx_base["ndvi"]
    valid = (
        idx_now["valid"]
        & idx_base["valid"]
        & np.isfinite(bsi_now)
        & np.isfinite(bsi_base)
        & np.isfinite(ndvi_now)
        & np.isfinite(ndvi_base)
        & (np.abs(bsi_now) <= 1.0) & (np.abs(bsi_base) <= 1.0)
        & (np.abs(ndvi_now) <= 1.0) & (np.abs(ndvi_base) <= 1.0)
    )

    delta = bsi_now - bsi_base - np.asarray(delta_bias, dtype="float64")
    drop = ndvi_base - ndvi_now + np.asarray(drop_bias, dtype="float64")
    if z_override is not None and np.shape(z_override) == np.shape(delta):
        z = np.asarray(z_override, dtype="float32")
    else:
        z = robust_z(delta, valid)

    cand = (
        valid
        & (delta > thr.delta_bsi)
        & (drop > thr.ndvi_drop)
        & (bsi_now > thr.bsi_abs)
        & (idx_now["mndwi"] <= thr.max_mndwi)
        & (z > thr.z)
    )
    if (require_confirm and confirm_mask is not None
            and np.shape(confirm_mask) == cand.shape):
        cand = cand & np.asarray(confirm_mask, dtype=bool)
    if (zone_mask is not None
            and np.shape(zone_mask) == cand.shape):
        cand = cand & np.asarray(zone_mask, dtype=bool)
    if not cand.any():
        return []

    px_area = abs(transform.a * transform.e)  # 像元面积 m²（UTM 投影）

    # 连通域标记，一次性算面积与统计量，避免逐图斑栅格化
    lab, n = ndimage.label(cand, structure=np.ones((3, 3), dtype=int))
    if n == 0:
        return []

    flat = lab.ravel()
    counts = np.bincount(flat, minlength=n + 1)

    def _sum(values: np.ndarray) -> np.ndarray:
        v = np.where(cand, values, 0.0).astype("float64").ravel()
        return np.bincount(flat, weights=v, minlength=n + 1)

    sum_delta = _sum(delta)
    sum_drop = _sum(drop)
    sum_ndbi = _sum(np.nan_to_num(idx_now["ndbi"]))
    sum_iron = _sum(np.nan_to_num(idx_now["iron"]))

    patches: list[Patch] = []
    pid = 0
    for label_id in range(1, n + 1):
        c = counts[label_id]
        if c == 0:
            continue
        area = c * px_area
        if area < thr.min_area_m2:
            continue
        pid += 1
        mask_i = lab == label_id
        geom = None
        for gj, _val in features.shapes(
            mask_i.astype("uint8"), mask=mask_i, transform=transform, connectivity=8
        ):
            geom = shp_shape(gj)
            if geom is not None:
                break
        if geom is None:
            continue

        cen = geom.centroid
        lon = lat = None
        try:
            from rasterio.warp import transform as warp_transform

            xs, ys = warp_transform(crs, "EPSG:4326", [cen.x], [cen.y])
            lon, lat = round(xs[0], 6), round(ys[0], 6)
        except Exception:
            pass

        d_pgi = None
        if "pgi" in idx_now and "pgi" in idx_base:
            diff_pgi = idx_now["pgi"][mask_i] - idx_base["pgi"][mask_i]
            fin = diff_pgi[np.isfinite(diff_pgi)]
            if fin.size:
                d_pgi = float(np.mean(fin))
        d_ngi = None
        if "ngi" in idx_now and "ngi" in idx_base:
            diff_ngi = idx_now["ngi"][mask_i] - idx_base["ngi"][mask_i]
            fin = diff_ngi[np.isfinite(diff_ngi)]
            if fin.size:
                d_ngi = float(np.mean(fin))
        morph = patch_morphology(geom)
        lc_fracs = (
            landcover_fractions(landcover, mask_i)
            if landcover is not None
            else {"cropland_frac": None, "bare_landcover_frac": None, "built_frac": None}
        )

        def _layer_mean(layer) -> float | None:
            if layer is None:
                return None
            values = np.asarray(layer)[mask_i]
            values = values[np.isfinite(values)]
            return float(np.mean(values)) if values.size else None

        dyn_crops_p50 = _layer_mean(dyn_crops)
        slope_mean = _layer_mean(slope_deg)
        tpi_mean = _layer_mean(tpi)
        ae_mean = _layer_mean(ae_cosine_dist)
        hist_values = None
        if hist_bare_years is not None:
            values = np.asarray(hist_bare_years)[mask_i]
            values = values[np.isfinite(values)]
            hist_values = float(np.max(values)) if values.size else None
        cls_info = classify_disturbance_patch(
            lc_fracs=lc_fracs,
            morph=morph,
            d_pgi=d_pgi,
            d_ngi=d_ngi,
            dyn_crops_p50=dyn_crops_p50,
            ae_cosine_dist=ae_mean,
            slope_deg=slope_mean,
            tpi=tpi_mean,
            hist_bare_years=hist_values,
        )
        if (confirm_mask is not None
                and np.shape(confirm_mask) == mask_i.shape):
            temporal = float(np.mean(np.asarray(confirm_mask)[mask_i])) >= 0.5
        else:
            temporal = True

        patches.append(
            Patch(
                patch_id=pid,
                geometry=geom,
                area_m2=area,
                mean_delta_bsi=sum_delta[label_id] / c,
                max_delta_bsi=float(np.nanmax(delta[mask_i])),
                mean_ndvi_drop=sum_drop[label_id] / c,
                mean_ndbi=sum_ndbi[label_id] / c,
                mean_iron=sum_iron[label_id] / c,
                centroid_lon=lon,
                centroid_lat=lat,
                layer=cls_info["layer"],
                layer_reason=cls_info["layer_reason"],
                suppressed=cls_info["suppressed"],
                temporal_confirm=temporal,
                greenhouse_score=cls_info["greenhouse_score"],
                cropland_frac=lc_fracs.get("cropland_frac"),
                rectangularity=morph["rectangularity"],
                aspect_ratio=morph["aspect_ratio"],
                crop_prior_source=cls_info.get("crop_prior_source"),
                terrain_class=cls_info.get("terrain_class"),
                semantic_note=cls_info.get("semantic_note"),
                dyn_crops_p50=dyn_crops_p50,
                slope_deg=slope_mean,
                tpi=tpi_mean,
                ae_cosine_dist=ae_mean,
                hist_bare_years=hist_values,
            )
        )

    patches.sort(key=lambda p: p.area_m2, reverse=True)
    for i, p in enumerate(patches, 1):
        p.patch_id = i
    return patches
