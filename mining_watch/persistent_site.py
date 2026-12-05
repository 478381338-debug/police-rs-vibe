"""存量老坑监管轨（persistent_site）评分与矢量化。

与单日光学 NRT 解耦：输入是“持续裸地核心”（已剔除建成区/水体/大棚并过
地形门控），按月度/季度调度；活动强度由 L4 InSAR 速率/失相干 CCD、S1 线性域
纹理增量、季度 BSI 均值增量与历史裸地形态综合评分，不依赖单日 ΔBSI。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from rasterio import features
from scipy import ndimage
from shapely.geometry import shape as shp_shape

WEIGHTS = {
    "bare_persistence": 0.35,
    "low_seasonality": 0.20,
    "insar": 0.25,
    "s1_texture": 0.10,
    "quarterly_bsi": 0.10,
}


def _clip01(value: float | None) -> float | None:
    if value is None or not np.isfinite(value):
        return None
    return float(max(0.0, min(1.0, value)))


def score_persistent_site(
    *,
    bsi_b0: float | None = None,
    ndvi_amp2: float | None = None,
    bsi_rmad: float | None = None,
    insar_vel_mm_yr: float | None = None,
    insar_ccd: bool | None = None,
    s1_texture_delta: float | None = None,
    quarterly_bsi_delta: float | None = None,
) -> dict:
    """0–100 存量矿场活动强度分；未观测分量按剩余权重归一化。"""
    components: dict[str, float] = {}
    if bsi_b0 is not None:
        components["bare_persistence"] = _clip01((float(bsi_b0) - 0.10) / 0.20) or 0.0
    if ndvi_amp2 is not None:
        components["low_seasonality"] = _clip01(
            (0.12 - float(ndvi_amp2)) / 0.12) or 0.0
    if insar_vel_mm_yr is not None or insar_ccd is not None:
        velocity = (_clip01(abs(float(insar_vel_mm_yr)) / 20.0)
                    if insar_vel_mm_yr is not None else 0.0) or 0.0
        coherence = 0.50 if insar_ccd else 0.0
        components["insar"] = max(velocity, coherence)
    if s1_texture_delta is not None:
        components["s1_texture"] = _clip01(
            abs(float(s1_texture_delta)) / 4.0) or 0.0
    if quarterly_bsi_delta is not None:
        components["quarterly_bsi"] = _clip01(
            float(quarterly_bsi_delta) / 0.10) or 0.0

    observed_weight = sum(WEIGHTS[key] for key in components)
    if observed_weight <= 0:
        score = 0.0
    else:
        score = 100.0 * sum(WEIGHTS[key] * value
                            for key, value in components.items()) / observed_weight
    return {
        "score": round(float(score), 1),
        "components": {key: round(value, 4) for key, value in components.items()},
        "observed": sorted(components),
        "missing": sorted(set(WEIGHTS) - set(components)),
        "bsi_rmad": None if bsi_rmad is None else round(float(bsi_rmad), 5),
        "note": "存量矿场持续监控分（未校准），与单日 NRT 新增线索分轨。",
    }


@dataclass
class PersistentSite:
    site_id: str
    geometry: Any
    area_m2: float
    score: float
    centroid_lon: float | None
    centroid_lat: float | None
    as_dict: dict

    def as_feature(self) -> dict:
        from shapely.geometry import mapping

        return {
            "type": "Feature",
            "geometry": mapping(self.geometry),
            "properties": {
                "id": self.site_id,
                "track": "persistent_site",
                "scenario": "S7",
                **self.as_dict,
                "area_m2": round(self.area_m2, 1),
                "area_ha": round(self.area_m2 / 10000.0, 4),
                "centroid_lon": self.centroid_lon,
                "centroid_lat": self.centroid_lat,
            },
        }


def detect_persistent_sites(
    core_mask: np.ndarray,
    transform,
    crs,
    *,
    bsi_b0: np.ndarray | None = None,
    ndvi_amp2: np.ndarray | None = None,
    bsi_rmad: np.ndarray | None = None,
    insar_vel_mm_yr: np.ndarray | None = None,
    insar_ccd: np.ndarray | None = None,
    s1_texture_delta: np.ndarray | None = None,
    quarterly_bsi_delta: np.ndarray | None = None,
    min_area_m2: float = 5000.0,
    prefix: str = "PERSIST",
) -> list[PersistentSite]:
    """连通域矢量化；逐图斑取各输入层均值后评分。"""
    mask = np.asarray(core_mask, dtype=bool)
    if not mask.any():
        return []
    px_area = abs(float(transform.a) * float(transform.e))
    lab, n = ndimage.label(mask, structure=np.ones((3, 3), dtype=int))
    if n == 0:
        return []

    def _mean(values, sel, default=None):
        if values is None:
            return default
        arr = np.asarray(values, dtype="float64")[sel]
        arr = arr[np.isfinite(arr)]
        return float(np.mean(arr)) if arr.size else default

    out: list[PersistentSite] = []
    for label_id in range(1, n + 1):
        sel = lab == label_id
        area = float(sel.sum()) * px_area
        if area < min_area_m2:
            continue
        geometry = None
        for gj, _value in features.shapes(
                sel.astype("uint8"), mask=sel, transform=transform,
                connectivity=8):
            geometry = shp_shape(gj)
            break
        if geometry is None:
            continue
        centroid = geometry.centroid
        lon = lat = None
        try:
            from rasterio.warp import transform as warp_transform

            xs, ys = warp_transform(crs, "EPSG:4326", [centroid.x], [centroid.y])
            lon, lat = round(xs[0], 6), round(ys[0], 6)
        except Exception:
            pass
        scored = score_persistent_site(
            bsi_b0=_mean(bsi_b0, sel),
            ndvi_amp2=_mean(ndvi_amp2, sel),
            bsi_rmad=_mean(bsi_rmad, sel),
            insar_vel_mm_yr=_mean(insar_vel_mm_yr, sel),
            insar_ccd=bool(_mean(insar_ccd, sel) or 0.0) if insar_ccd is not None else None,
            s1_texture_delta=_mean(s1_texture_delta, sel),
            quarterly_bsi_delta=_mean(quarterly_bsi_delta, sel),
        )
        out.append(PersistentSite(
            site_id=f"{prefix}-{len(out) + 1:03d}",
            geometry=geometry,
            area_m2=area,
            score=scored["score"],
            centroid_lon=lon,
            centroid_lat=lat,
            as_dict=scored,
        ))
    out.sort(key=lambda site: site.score, reverse=True)
    for i, site in enumerate(out, 1):
        site.site_id = f"{prefix}-{i:03d}"
    return out


__all__ = ["WEIGHTS", "score_persistent_site", "PersistentSite",
           "detect_persistent_sites"]