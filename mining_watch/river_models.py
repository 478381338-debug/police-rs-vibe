"""河道三目标物理识别模型：非法采砂 / 侵占河道 / 水体异常。

严格遵循《多源遥感河道三目标真实测算实施方案》§4–§5：

- 模型 A1：滩涂旱采（裸砂 + 植被破坏 + 孤立采砂积水坑）；
- 模型 A2：水下抽砂（局部浑浊羽流 + 常年水面金属亮靶 + 夜光旁证）；
- 模型 B ：侵占河道（常年水域持续退缩 + 硬化/围垦/阻水 + 单侧凸进形态）；
- 模型 C ：水体异常（C1 藻华、C2 高浑浊、C3 黑臭、C4 油膜暗斑）。

设计边界：
1. 只输出“物理活动线索”，不输出违法结论；合规状态单列；
2. 缺失数据写 None，不补 0；盲窗、窄河、暴雨窗口显式降级；
3. 融合分 S_rank 只用于核查排序，不是违法概率/置信度；
4. 白名单命中标 `authorized_activity`，不进入告警队列。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable

import math

import numpy as np
from scipy import ndimage as ndi
from scipy.stats import chi2

from . import indices as idx
from .river_balance import WaterBalanceResult, compute_water_balance

ANALYSIS_CRS = "EPSG:32651"
DISPLAY_CRS = "EPSG:4326"


# --------------------------------------------------------------------- 配置
@dataclass
class RiverModelConfig:
    # A1 滩涂旱采
    a1_delta_bsi: float = 0.12
    a1_delta_ndvi: float = -0.15
    a1_brightness_ratio: float = 1.10
    a1_min_area_ha: float = 0.05
    a1_max_area_ha: float = 15.0
    # A2 水下抽砂
    a2_delta_ndti: float = 0.06
    a2_z: float = 2.5
    a2_min_area_ha: float = 0.03
    a2_bright_vv_db: float = -10.0
    a2_bright_contrast_db: float = 5.0
    a2_uniform_fraction: float = 0.25   # 单斑块占常年水面 >25% 判为全河段浑浊
    # B 侵占
    b_delta_ndbi: float = 0.10
    b_delta_bsi: float = 0.12
    b_delta_ndvi: float = 0.15
    b_delta_vv_db: float = 4.0
    b_width_contraction: float = 0.20
    b_min_area_ha: float = 0.05
    b_natural_asymmetry: float = 0.25   # 低于该值且无人工证据 → 自然枯水
    b_rectangularity: float = 0.60
    # C 水体异常
    c1_fai: float = 0.02
    c1_z: float = 2.5
    c2_delta_ndti: float = 0.06
    c2_z: float = 2.5
    c3_z: float = -2.5
    c3_low_reflectance: float = 0.06
    c3_chi2_p: float = 0.99
    c4_dark_contrast_db: float = -3.5
    c4_wind_min: float = 3.0
    c4_wind_max: float = 10.0
    c_min_area_ha: float = 0.03
    # 通用
    mmu_px: int = 8
    max_components: int = 120
    min_opt_valid: float = 0.30
    min_dual_valid: float = 0.30
    # 融合权重（HR 缺失时重归一化，不补 0）
    w_opt: float = 0.35
    w_sar: float = 0.25
    w_persist: float = 0.20
    w_hr: float = 0.20
    # 气象扣分
    rain_window_mm: float = 30.0
    rain_storm_mm: float = 50.0
    penalty_rain: float = 8.0
    penalty_storm: float = 15.0
    penalty_degraded: float = 5.0
    penalty_scale_limited: float = 10.0
    persist_sat_scenes: int = 3


@dataclass
class RiverModelInputs:
    """模型输入。所有数组为同一网格（H, W），反射率 0~1，VV/VH 单位 dB。"""

    corridor_mask: np.ndarray
    transform: Any
    crs: str = ANALYSIS_CRS
    pixel_size_m: float = 10.0
    observed_at: str | None = None
    baseline_at: str | None = None
    segment_id: str | None = None
    scene_ids: list[str] | None = None
    bands_pre: dict[str, np.ndarray] | None = None
    bands_post: dict[str, np.ndarray] | None = None
    scl_pre: np.ndarray | None = None
    scl_post: np.ndarray | None = None
    valid_pre: np.ndarray | None = None
    valid_post: np.ndarray | None = None
    jrc_occ: np.ndarray | None = None
    hand: np.ndarray | None = None
    zone_r_mask: np.ndarray | None = None
    vv_pre: np.ndarray | None = None
    vv_post: np.ndarray | None = None
    vh_pre: np.ndarray | None = None
    vh_post: np.ndarray | None = None
    viirs_night_delta: np.ndarray | None = None
    viirs_cf_cvg: np.ndarray | None = None
    recession_persist: np.ndarray | None = None
    persistence: dict[str, int] | None = None
    rain_7d_mm: float | None = None
    wind_ms: float | None = None
    glint_mask_post: np.ndarray | None = None
    static_mask: np.ndarray | None = None
    source_mode: str | None = None
    quality: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------- 工具
_SEGMENT_CODES = {
    "jiehe": "JIEHE",
    "wulonghe": "WULONGHE",
    "dagujiahe": "DAGUJIAHE",
}


def _segment_code(value: Any) -> str:
    """把河段标识压缩为 ID 安全的短码，避免跨 AOI 编号碰撞。"""
    key = str(value or "").strip()
    lowered = key.lower()
    if lowered in _SEGMENT_CODES:
        return _SEGMENT_CODES[lowered]
    for name, code in (("五龙河", "WULONGHE"), ("大沽夹河", "DAGUJIAHE"),
                       ("界河", "JIEHE")):
        if name in key:
            return code
    code = "".join(ch for ch in key.upper() if ch.isascii() and ch.isalnum())
    return code[:12] or "UNK"


def _nanmean(arr: np.ndarray, mask: np.ndarray | None = None) -> float | None:
    if arr is None:
        return None
    a = np.asarray(arr, dtype="float64")
    ok = np.isfinite(a)
    if mask is not None:
        ok &= np.asarray(mask, dtype=bool)
    if not ok.any():
        return None
    return float(a[ok].mean())


def _robust_stats(sample: np.ndarray) -> tuple[float, float]:
    s = np.asarray(sample, dtype="float64")
    s = s[np.isfinite(s)]
    if s.size == 0:
        return float("nan"), float("nan")
    med = float(np.median(s))
    mad = float(np.median(np.abs(s - med)))
    return med, max(1.4826 * mad, 1e-6)


def _zscore(value: float | None, sample: np.ndarray) -> float | None:
    if value is None or not np.isfinite(value):
        return None
    med, sigma = _robust_stats(sample)
    if not np.isfinite(med) or not np.isfinite(sigma):
        return None
    z = float((value - med) / sigma)
    return round(float(np.clip(z, -99.0, 99.0)), 3)


def cfar_threshold_db(vv_db: np.ndarray, water_mask: np.ndarray,
                      *, pfa: float = 1e-4,
                      min_samples: int = 100) -> float | None:
    """常年水面背景的对数正态 CFAR 阈值（dB）。

    在线性功率域取对数后拟合正态分布，按恒定虚警率 Pfa 取上分位；
    样本不足时返回 None，由调用方退回固定阈值。
    """
    sample = np.asarray(vv_db, dtype="float64")[np.asarray(water_mask, dtype=bool)]
    sample = sample[np.isfinite(sample)]
    if sample.size < min_samples:
        return None
    from scipy.stats import norm

    log_power = sample * (np.log(10.0) / 10.0)
    mu = float(np.mean(log_power))
    sd = float(np.std(log_power, ddof=1))
    if not np.isfinite(sd) or sd <= 1e-9:
        return None
    threshold_log = mu + norm.ppf(1.0 - pfa) * sd
    return float(threshold_log * 10.0 / np.log(10.0))


def _area_m2(geometry: dict | None, fallback_m2: float) -> float:
    if not geometry:
        return float(fallback_m2)
    try:
        from pyproj import Transformer
        from shapely.geometry import shape
        from shapely.ops import transform as shp_transform

        geom = shape(geometry)
        if geom.is_empty:
            return float(fallback_m2)
        transformer = Transformer.from_crs(DISPLAY_CRS, ANALYSIS_CRS, always_xy=True)
        return float(shp_transform(transformer.transform, geom).area)
    except Exception:
        return float(fallback_m2)


def _to_wgs84(geometry, src_crs: str) -> dict | None:
    try:
        from rasterio.warp import transform_geom

        return transform_geom(src_crs, DISPLAY_CRS, geometry)
    except Exception:
        return None


def _polygonize(labels: np.ndarray, transform, crs: str) -> dict[int, dict]:
    """把整数标签图转成每个标签的 WGS84 多边形。"""
    try:
        from rasterio.features import shapes
        from shapely.geometry import mapping, shape
        from shapely.ops import unary_union
    except ImportError:
        return {}
    grouped: dict[int, list] = {}
    for geom, value in shapes(labels.astype("int32"), mask=labels > 0, transform=transform):
        grouped.setdefault(int(value), []).append(shape(geom))
    out: dict[int, dict] = {}
    for key, parts in grouped.items():
        geom = unary_union(parts)
        mapped = mapping(geom)
        wgs = _to_wgs84(mapped, crs)
        if wgs:
            out[key] = wgs
    return out


def _components(mask: np.ndarray, transform, crs: str, *, min_px: int,
                max_components: int) -> list[dict]:
    mask = np.asarray(mask, dtype=bool)
    if not mask.any():
        return []
    lab, n = ndi.label(mask, structure=np.ones((3, 3), dtype=int))
    if n == 0:
        return []
    sizes = np.bincount(lab.ravel())
    keep = [i for i in range(1, n + 1) if sizes[i] >= int(min_px)]
    keep = sorted(keep, key=lambda i: int(sizes[i]), reverse=True)[:max_components]
    if not keep:
        return []
    sub = np.where(np.isin(lab, keep), lab, 0)
    polygons = _polygonize(sub, transform, crs)
    out = []
    for cid in keep:
        comp = sub == cid
        rows, cols = np.where(comp)
        r0, r1 = int(rows.min()), int(rows.max()) + 1
        c0, c1 = int(cols.min()), int(cols.max()) + 1
        bbox_px = (r1 - r0) * (c1 - c0)
        area_px = int(comp.sum())
        # 主轴伸长率（用像素坐标 PCA）
        pts = np.column_stack([cols, rows]).astype("float64")
        pts -= pts.mean(axis=0)
        try:
            vals = np.linalg.eigvalsh(np.cov(pts.T))
            elong = float(np.sqrt(max(vals[-1], 1e-9) / max(vals[0], 1e-9)))
        except Exception:
            elong = None
        out.append({
            "component_id": int(cid),
            "mask": comp,
            "area_px": area_px,
            "area_m2": float(area_px) * float(np.abs(transform.a * transform.e)) if transform else None,
            "bbox_px": [r0, c0, r1, c1],
            "compactness": round(area_px / max(bbox_px, 1), 4),
            "elongation": None if elong is None else round(elong, 2),
            "centroid_rowcol": (float(rows.mean()), float(cols.mean())),
            "geometry": polygons.get(cid),
        })
    return out


def _point_centroid_lonlat(comp_mask: np.ndarray, transform, crs: str) -> list[float] | None:
    if transform is None:
        return None
    rows, cols = np.where(comp_mask)
    if rows.size == 0:
        return None
    try:
        from rasterio.transform import xy

        x, y = xy(transform, float(rows.mean()), float(cols.mean()), offset="center")
    except Exception:
        x, y = transform * (float(cols.mean()) + 0.5, float(rows.mean()) + 0.5)
    try:
        from rasterio.warp import transform as rio_transform

        lon, lat = rio_transform(crs, DISPLAY_CRS, [x], [y])
        return [round(float(lon[0]), 6), round(float(lat[0]), 6)]
    except Exception:
        return None


def _bank_asymmetry(comp: np.ndarray, water: np.ndarray) -> float | None:
    """单侧凸进程度：0=两岸对称，1=完全单侧。

    在局部窗口内对常年水面做主轴（河向），把退缩像元投影到法向；
    自然枯水两岸近似对称（均值接近 0），人工侵占单侧凸出（均值显著偏一侧）。
    """
    if not comp.any() or not water.any():
        return None
    rows, cols = np.where(comp | water)
    r0, r1 = int(rows.min()), int(rows.max()) + 1
    c0, c1 = int(cols.min()), int(cols.max()) + 1
    w_rows, w_cols = np.where(water[r0:r1, c0:c1])
    if w_cols.size < 10:
        return None
    pts = np.column_stack([w_cols, w_rows]).astype("float64")
    center = pts.mean(axis=0)
    try:
        cov = np.cov((pts - center).T)
        vals, vecs = np.linalg.eigh(cov)
        axis = vecs[:, int(np.argmax(vals))]  # 河向
    except Exception:
        return None
    normal = np.array([-axis[1], axis[0]])
    cr, cc = np.where(comp[r0:r1, c0:c1])
    proj = (np.column_stack([cc, cr]).astype("float64") - center) @ normal
    if proj.size < 3 or float(np.std(proj)) < 1e-6:
        return None
    asym = abs(float(np.mean(proj))) / (float(np.std(proj)) + 1e-6)
    return round(min(1.0, asym / 2.0), 3)


def _rain_gate(rain_mm: float | None, cfg: RiverModelConfig) -> dict:
    if rain_mm is None:
        return {"rain_7d_mm": None, "hydro_disturbance": None,
                "penalty": 0.0, "note": "降水数据缺失，未做暴雨排伪"}
    rain = float(rain_mm)
    if rain >= cfg.rain_storm_mm:
        return {"rain_7d_mm": rain, "hydro_disturbance": True,
                "penalty": cfg.penalty_storm,
                "note": "前 7 天累计降水 ≥50 mm：全河段均匀浑浊与对称涨水降权 60%"}
    if rain >= cfg.rain_window_mm:
        return {"rain_7d_mm": rain, "hydro_disturbance": True,
                "penalty": cfg.penalty_rain,
                "note": "前 7 天累计降水 ≥30 mm：泥沙羽流需与上游参照段差分排伪"}
    return {"rain_7d_mm": rain, "hydro_disturbance": False, "penalty": 0.0,
            "note": "降水未达扰动窗口"}


# --------------------------------------------------------------------- 白名单
def load_whitelist(directory: str | None) -> list[dict]:
    """读取河道蓝线 / 合法采砂 / 清淤施工白名单 GeoJSON。"""
    if not directory:
        return []
    from pathlib import Path

    base = Path(directory)
    if not base.is_dir():
        return []
    items: list[dict] = []
    for path in sorted(base.glob("*.geojson")):
        try:
            import json

            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for feature in payload.get("features") or []:
            props = dict(feature.get("properties") or {})
            props.setdefault("kind", path.stem)
            props["_source"] = path.name
            items.append({"geometry": feature.get("geometry"), "properties": props})
    return items


def _whitelist_hit(lonlat: list[float] | None, observed_at: str | None,
                   whitelist: Iterable[dict]) -> dict | None:
    if not lonlat or not whitelist:
        return None
    try:
        from shapely.geometry import Point, shape

        point = Point(lonlat[0], lonlat[1])
    except Exception:
        return None
    for item in whitelist:
        geom = item.get("geometry")
        if not geom:
            continue
        try:
            polygon = shape(geom)
        except Exception:
            continue
        if not polygon.contains(point):
            continue
        props = item.get("properties") or {}
        kind = str(props.get("kind") or "")
        if kind in ("river_blue_line", "blue_line"):
            return {"kind": "river_blue_line", "name": props.get("name"),
                    "authorized": False, "note": "位于河道蓝线内，需核对管理范围"}
        start = str(props.get("valid_from") or "")
        end = str(props.get("valid_to") or "")
        if observed_at and start and observed_at < start:
            continue
        if observed_at and end and observed_at > end:
            continue
        return {
            "kind": kind or "permit",
            "name": props.get("name"),
            "permit_no": props.get("permit_no"),
            "valid_from": start or None,
            "valid_to": end or None,
            "authorized": kind in ("sand_permit", "dredging_project", "construction"),
            "note": "命中白名单（授权作业需核对范围与有效期）",
        }
    return None


# --------------------------------------------------------------------- 候选
def _candidate(
    *,
    target: str,
    subtype: str,
    comp: dict,
    transform,
    crs: str,
    observed_at: str | None,
    metrics: dict[str, Any],
    evidence: dict[str, float | None],
    gating: dict,
    quality: dict,
    compliance: dict,
    caveat: str,
    cfg: RiverModelConfig,
) -> dict:
    allowed = {
        "delta_ndvi": 2.0, "delta_bsi": 2.0, "delta_ndbi": 2.0,
        "ndvi_water": 1.0, "ndti": 1.0, "fai": 1.0,
    }
    for key, limit in allowed.items():
        value = metrics.get(key)
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"河道候选光谱指标 {key} 非数值：{value!r}") from None
        if not np.isfinite(number) or abs(number) > limit:
            raise ValueError(
                f"河道候选光谱指标越界：{key}={number}，物理上限 ±{limit}")
    centroid = _point_centroid_lonlat(comp["mask"], transform, crs)
    area_px = comp["area_px"]
    pixel_area = float(np.abs(transform.a * transform.e)) if transform else None
    fallback = area_px * pixel_area if pixel_area else 0.0
    area_utm = _area_m2(comp.get("geometry"), fallback or 0.0)
    # 对齐 §5：S_rank 只做核查排序，不冒充违法概率
    weights = {
        "opt": cfg.w_opt if evidence.get("opt") is not None else 0.0,
        "sar": cfg.w_sar if evidence.get("sar") is not None else 0.0,
        "persist": cfg.w_persist if evidence.get("persist") is not None else 0.0,
        "hr": cfg.w_hr if evidence.get("hr") is not None else 0.0,
    }
    total_w = sum(weights.values())
    if total_w <= 0:
        score = 0.0
    else:
        score = 100.0 * sum(
            weights[key] * float(evidence.get(key) or 0.0) for key in weights
        ) / total_w
    # 物理次级区分项（0–15 分）：同一证据等级内按异常强度/面积/有效率连续排序，
    # 避免单源光学候选全部锁死在 63.64。
    phys_terms: list[float] = []
    for key, scale in (("delta_ndti", cfg.a2_delta_ndti),
                       ("delta_bsi", cfg.a1_delta_bsi),
                       ("delta_ndbi", cfg.b_delta_ndbi),
                       ("delta_ndvi", abs(cfg.b_delta_ndvi))):
        value = metrics.get(key)
        if value is not None:
            try:
                phys_terms.append(min(2.0, abs(float(value)) / max(float(scale), 1e-6)))
            except (TypeError, ValueError):
                pass
    z_value = metrics.get("z_ndti")
    if z_value is not None:
        try:
            phys_terms.append(min(2.0, abs(float(z_value)) / max(cfg.a2_z, 1e-6)))
        except (TypeError, ValueError):
            pass
    phys_score = (sum(phys_terms) / len(phys_terms) / 2.0) if phys_terms else 0.0
    area_ha = max(0.0, float(area_utm) / 10000.0)
    area_score = min(1.0, math.log1p(area_ha) / math.log1p(50.0))
    valid_ratio = None
    try:
        valid_ratio = float((quality or {}).get("valid_ratio"))
    except (TypeError, ValueError):
        pass
    valid_score = min(1.0, max(0.0, valid_ratio if valid_ratio is not None else 0.5))
    physical_strength = min(1.0, 0.70 * phys_score + 0.20 * area_score
                            + 0.10 * valid_score)
    score = min(100.0, score + 15.0 * physical_strength)
    score = max(0.0, score - float(gating.get("penalty") or 0.0))
    persist_scenes = int(evidence.get("persistence_scenes") or 1)
    opt_ok = (evidence.get("opt") or 0.0) > 0
    sar_ok = (evidence.get("sar") or 0.0) > 0
    blocked = bool(gating.get("hydro_disturbance")) and (gating.get("rain_7d_mm") or 0) >= cfg.rain_storm_mm
    if opt_ok and sar_ok and persist_scenes >= 2 and not blocked and not compliance.get("authorized"):
        tier = "一级"
    elif (opt_ok or sar_ok) and persist_scenes >= 1 and not blocked:
        tier = "二级"
    else:
        tier = "三级"
    props = {
        "id": None,
        "platform": "river_pipeline",
        "channel": "river",
        "target": target,
        "subtype": subtype,
        "dominant_hazard": {"sand": "mining", "encroach": "construction",
                            "water_anomaly": "water_anomaly"}.get(target),
        "observed_at": observed_at,
        "area_m2_utm32651": round(float(area_utm), 2),
        "area_ha": round(float(area_utm) / 10000.0, 4),
        "center_lonlat": centroid,
        "pixel_size_m": pixel_area ** 0.5 if pixel_area else None,
        "compactness": comp.get("compactness"),
        "elongation": comp.get("elongation"),
        "metrics": metrics,
        # 扁平化供 factor_mapper/证据融合读取；缺失写 None，不补 0。
        **{key: metrics.get(key) for key in
           ("delta_ndvi", "delta_bsi", "delta_ndbi", "delta_ndti",
            "ndvi_water", "delta_vv_db", "width_contraction")},
        "evidence": {k: evidence.get(k) for k in ("opt", "sar", "persist", "hr",
                                                  "persistence_scenes")},
        "rank_score": round(float(score), 2),
        "rank_score_physical_bonus": round(15.0 * physical_strength, 3),
        "physical_strength": round(physical_strength, 4),
        "gating_penalty": float(gating.get("penalty") or 0.0),
        "score_note": "0–100 证据排序分（未校准），不是违法概率或置信度。",
        "tier": tier,
        "observation": quality,
        "natural_disturbance": {
            "rain_7d_mm": gating.get("rain_7d_mm"),
            "hydro_disturbance": gating.get("hydro_disturbance"),
            "wind_ms": gating.get("wind_ms"),
            "note": gating.get("note"),
        },
        "compliance": compliance,
        "caveat": caveat,
        "geometry": comp.get("geometry"),
        "images": {},
    }
    return {"type": "Feature", "geometry": comp.get("geometry"), "properties": props}


# ------------------------------------------------------------------- 模型 A
def _model_a1(inp: RiverModelInputs, cfg: RiverModelConfig, balance: WaterBalanceResult,
              d_bsi: np.ndarray, d_ndvi: np.ndarray, bright_pre: np.ndarray,
              bright_post: np.ndarray, gating: dict, quality: dict,
              whitelist: list[dict], authorized: list[dict]) -> list[dict]:
    zone_br = (inp.corridor_mask | _mask_or_empty(inp.zone_r_mask, inp.corridor_mask.shape)) & ~balance.w_post
    valid = balance.valid_mask & zone_br & np.isfinite(d_bsi) & np.isfinite(d_ndvi)
    if inp.hand is not None:
        # HAND<=5 m 精确界定低滩涂/洪泛区，剔除高阶地旱作农田翻耕误报。
        valid &= np.nan_to_num(inp.hand, nan=999.0) <= 5.0
    bare = valid & (d_bsi > cfg.a1_delta_bsi) & (d_ndvi < cfg.a1_delta_ndvi)
    ratio = np.where(bright_pre > 1e-4, bright_post / np.maximum(bright_pre, 1e-4), np.nan)
    bright = valid & np.isfinite(ratio) & (ratio > cfg.a1_brightness_ratio)
    mask = bare & (bright | (bright_post > 0.08))
    if mask.any():
        mask = ndi.binary_closing(mask, structure=np.ones((3, 3), dtype=bool), iterations=1)
    if not mask.any():
        return []
    comps = _components(mask, inp.transform, inp.crs,
                        min_px=max(2, int(cfg.a1_min_area_ha * 10000 / (inp.pixel_size_m ** 2))),
                        max_components=cfg.max_components)
    out = []
    pit = balance.isolated_new_water
    pit_dil = ndi.binary_dilation(pit, iterations=2) if pit.any() else pit
    for comp in comps:
        area_ha = (comp["area_m2"] or 0) / 10000.0
        if area_ha < cfg.a1_min_area_ha or area_ha > cfg.a1_max_area_ha:
            continue
        comp_mask = comp["mask"]
        pit_touch = bool((comp_mask & pit_dil).any())
        strength = min(1.0, max(0.0,
            (float(_nanmean(d_bsi, comp_mask) or 0) / cfg.a1_delta_bsi) * 0.4
            + (abs(float(_nanmean(d_ndvi, comp_mask) or 0)) / abs(cfg.a1_delta_ndvi)) * 0.4
            + (0.2 if pit_touch else 0.0)))
        metrics = {
            "delta_bsi": round(float(_nanmean(d_bsi, comp_mask) or 0), 4),
            "delta_ndvi": round(float(_nanmean(d_ndvi, comp_mask) or 0), 4),
            "brightness_ratio": round(float(_nanmean(ratio, comp_mask) or 0), 3),
            "isolated_pit_adjacent": pit_touch,
            "isolated_pit_ha": round(float((comp_mask & pit_dil).sum()) * (inp.pixel_size_m ** 2) / 10000.0, 3),
        }
        sar_value, sar_metrics = _sample_sar_evidence(
            inp, comp_mask, balance.w_core, cfg)
        metrics.update(sar_metrics)
        lonlat = _point_centroid_lonlat(comp_mask, inp.transform, inp.crs)
        hit = _whitelist_hit(lonlat, inp.observed_at, whitelist)
        compliance = _compliance(hit, authorized)
        if compliance.get("authorized"):
            authorized.append({"type": "Feature", "geometry": comp.get("geometry"),
                               "properties": {"target": "sand", "subtype": "A1_beach_sand",
                                              "center_lonlat": lonlat, **compliance}})
            continue
        out.append(_candidate(
            target="sand", subtype="A1_beach_sand", comp=comp,
            transform=inp.transform, crs=inp.crs, observed_at=inp.observed_at,
            metrics=metrics,
            evidence={"opt": round(min(1.0, strength), 3), "sar": sar_value,
                      "persist": _persist_evidence(inp, cfg), "hr": None,
                      "persistence_scenes": _persistence_scenes(inp)},
            gating=gating, quality=quality, compliance=compliance,
            caveat=("滩涂裸砂+植被破坏线索；孤立积水坑是采砂强特征，但需排除取土、"
                    "施工清表与合法堆砂。"),
            cfg=cfg,
        ))
    return out


def _model_a2(inp: RiverModelInputs, cfg: RiverModelConfig, balance: WaterBalanceResult,
              ndti_pre: np.ndarray, ndti_post: np.ndarray, gating: dict,
              quality: dict, whitelist: list[dict], authorized: list[dict]) -> list[dict]:
    zone_w = balance.w_core
    out: list[dict] = []
    valid = balance.valid_mask & zone_w & balance.w_post & np.isfinite(ndti_post)
    if valid.any():
        d_ndti = ndti_post - np.where(np.isfinite(ndti_pre), ndti_pre, np.nan)
        base_med, base_sigma = _robust_stats(ndti_post[zone_w])
        mask = valid & np.isfinite(d_ndti) & (d_ndti > cfg.a2_delta_ndti)
        zmap = np.clip((ndti_post - base_med) / base_sigma, -99.0, 99.0)
        mask &= zmap > cfg.a2_z
        if mask.any():
            comps = _components(mask, inp.transform, inp.crs,
                                min_px=max(2, int(cfg.a2_min_area_ha * 10000 / (inp.pixel_size_m ** 2))),
                                max_components=cfg.max_components)
            zone_px = max(int(zone_w.sum()), 1)
            for comp in comps:
                area_px = comp["area_px"]
                if area_px / zone_px > cfg.a2_uniform_fraction:
                    continue  # 全河段同步变浑，按自然径流处理
                if (comp["area_m2"] or 0) / 10000.0 < cfg.a2_min_area_ha:
                    continue
                comp_mask = comp["mask"]
                local = float(_nanmean(ndti_post, comp_mask) or 0)
                ref = ndti_post[zone_w & ~ndi.binary_dilation(comp_mask, iterations=2)]
                z = _zscore(local, ref)
                # 上游参照：用非斑块常年水面作为参照，差值不足则降级
                delta_local = local - float(np.nanmedian(ref)) if ref.size else None
                if delta_local is None or delta_local < cfg.a2_delta_ndti * 0.5:
                    continue
                metrics = {
                    "ndti_post": round(local, 4),
                    "delta_ndti": round(float(_nanmean(d_ndti, comp_mask) or 0), 4),
                    "z_ndti": z,
                    "zone_share": round(area_px / zone_px, 4),
                }
                sar_value, sar_metrics = _sample_sar_evidence(
                    inp, comp_mask, zone_w, cfg)
                metrics.update(sar_metrics)
                lonlat = _point_centroid_lonlat(comp_mask, inp.transform, inp.crs)
                hit = _whitelist_hit(lonlat, inp.observed_at, whitelist)
                compliance = _compliance(hit, authorized)
                if compliance.get("authorized"):
                    authorized.append({"type": "Feature", "geometry": comp.get("geometry"),
                                       "properties": {"target": "sand", "subtype": "A2_dredging",
                                                      "center_lonlat": lonlat, **compliance}})
                    continue
                opt = min(1.0, max(0.0, float(_nanmean(d_ndti, comp_mask) or 0) / cfg.a2_delta_ndti * 0.6
                                   + min(2.5, max(0.0, (z or 0))) / cfg.a2_z * 0.4))
                out.append(_candidate(
                    target="sand", subtype="A2_dredging", comp=comp,
                    transform=inp.transform, crs=inp.crs, observed_at=inp.observed_at,
                    metrics=metrics,
                    evidence={"opt": round(opt, 3), "sar": sar_value,
                              "persist": _persist_evidence(inp, cfg), "hr": None,
                              "persistence_scenes": _persistence_scenes(inp)},
                    gating=gating, quality=quality, compliance=compliance,
                    caveat=("局部浑浊羽流线索；已与全河段基线差分，仍需排除航道疏浚、"
                            "码头作业与上游施工。"),
                    cfg=cfg,
                ))
    # SAR 金属亮靶（采砂船/洗砂平台）：常年水面内 VV 高亮
    if inp.vv_post is not None and zone_w.any():
        vv = np.asarray(inp.vv_post, dtype="float64")
        med, sigma = _robust_stats(vv[zone_w])
        valid_vv = zone_w & np.isfinite(vv) & balance.valid_mask
        if inp.static_mask is not None:
            valid_vv &= ~np.asarray(inp.static_mask, dtype=bool)
        # 局部自适应 CFAR（常年水面核区对数正态背景，Pfa=1e-4）替代固定 -10 dB。
        threshold = cfar_threshold_db(vv, zone_w, pfa=1e-4)
        if threshold is None:
            threshold = cfg.a2_bright_vv_db
        contrast = max(3.0, cfg.a2_bright_contrast_db - 1.0)
        bright = valid_vv & (vv > threshold) & ((vv - med) > contrast)
        if bright.any():
            comps = _components(bright, inp.transform, inp.crs, min_px=2,
                                max_components=cfg.max_components)
            for comp in comps:
                comp_mask = comp["mask"]
                if (comp["area_m2"] or 0) / 10000.0 < cfg.a2_min_area_ha:
                    continue
                if (comp["area_m2"] or 0) / 10000.0 > 0.25:
                    continue  # 采砂船/平台是小目标；大面积亮区是填方/码头，归 B 模型
                ring = ndi.binary_dilation(comp_mask, iterations=2) & ~comp_mask
                ring_water = float(balance.w_post[ring].mean()) if ring.any() else 0.0
                if ring_water < 0.85:
                    continue  # 亮靶必须被水面包围，排除岸上建筑/填方
                lonlat = _point_centroid_lonlat(comp_mask, inp.transform, inp.crs)
                hit = _whitelist_hit(lonlat, inp.observed_at, whitelist)
                compliance = _compliance(hit, authorized)
                if compliance.get("authorized"):
                    continue
                night = _night_light(inp, comp_mask)
                sar = min(1.0, max(0.0, (float(_nanmean(vv, comp_mask) or 0) - med)
                                   / max(cfg.a2_bright_contrast_db, 1e-3)))
                out.append(_candidate(
                    target="sand", subtype="A2_sar_bright", comp=comp,
                    transform=inp.transform, crs=inp.crs, observed_at=inp.observed_at,
                    metrics={"vv_db": round(float(_nanmean(vv, comp_mask) or 0), 2),
                             "vv_bg_db": round(med, 2),
                             "night_light_delta": night.get("delta")},
                    evidence={"opt": None, "sar": round(sar, 3),
                              "persist": _persist_evidence(inp, cfg), "hr": None,
                              "persistence_scenes": _persistence_scenes(inp)},
                    gating=gating, quality=quality, compliance=compliance,
                    caveat=("SAR 常年水面强散射亮靶；可能是采砂船、洗砂平台，也可能是桥梁、"
                            "码头、锚地固定设施，必须用 OSM/高分复核。"),
                    cfg=cfg,
                ))
    return out


# ------------------------------------------------------------------- 模型 B
def _model_b(inp: RiverModelInputs, cfg: RiverModelConfig, balance: WaterBalanceResult,
             d_ndbi: np.ndarray, d_bsi: np.ndarray, d_ndvi: np.ndarray,
             d_pgi: np.ndarray, d_ngi: np.ndarray, mndwi_post: np.ndarray | None,
             gating: dict, quality: dict,
             whitelist: list[dict], authorized: list[dict]) -> list[dict]:
    jrc = inp.jrc_occ
    if inp.recession_persist is not None:
        base = np.asarray(inp.recession_persist, dtype=bool) & (balance.w_pre | balance.w_receded)
        persistent = True
    else:
        base = balance.w_receded.copy()
        if jrc is not None:
            base &= np.nan_to_num(jrc, nan=0.0) >= 85.0
        persistent = False
    if mndwi_post is not None:
        # 目标期仍是水（如藻华导致 NDVI 抬升）不属于“水域转陆地”，不进入 B 模型；
        # 光学缺测（NaN）但 SAR 有效的像元保留，避免多云窗口漏掉填方。
        base &= ~(np.isfinite(mndwi_post) & (mndwi_post >= 0.0))
    hard = np.zeros(base.shape, dtype=bool)
    hard |= np.isfinite(d_ndbi) & (d_ndbi > cfg.b_delta_ndbi)
    hard |= np.isfinite(d_bsi) & (d_bsi > cfg.b_delta_bsi)
    d_vv = None
    if inp.vv_pre is not None and inp.vv_post is not None:
        d_vv = np.asarray(inp.vv_post, dtype="float64") - np.asarray(inp.vv_pre, dtype="float64")
        hard |= np.isfinite(d_vv) & (d_vv > cfg.b_delta_vv_db)
    structural = hard.copy()
    structural |= np.isfinite(d_pgi) & (d_pgi > 5.0)
    structural |= np.isfinite(d_ngi) & (d_ngi > 0.10)
    vegetation = np.isfinite(d_ndvi) & (d_ndvi > cfg.b_delta_ndvi)
    strong = structural | vegetation
    width = balance.width_contraction > cfg.b_width_contraction
    mask = base & (strong | width)
    if mask.any():
        mask = ndi.binary_closing(mask, structure=np.ones((3, 3), dtype=bool), iterations=1)
    out: list[dict] = []
    # 全河段形态排伪：两岸近似对称的退缩且没有硬化/建筑/围垦结构证据，
    # 按自然枯水处理，不进入候选（单侧凸进才符合侵占形态）。
    global_asym = _bank_asymmetry(base, balance.w_pre)
    if (global_asym is not None and global_asym < cfg.b_natural_asymmetry
            and int((base & hard).sum()) < 10):
        return []
    if mask.any():
        comps = _components(mask, inp.transform, inp.crs,
                            min_px=max(2, int(cfg.b_min_area_ha * 10000 / (inp.pixel_size_m ** 2))),
                            max_components=cfg.max_components)
        for comp in comps:
            if (comp["area_m2"] or 0) / 10000.0 < cfg.b_min_area_ha:
                continue
            comp_mask = comp["mask"]
            strong_px = comp_mask & base & strong
            eval_mask = strong_px if strong_px.any() else comp_mask
            asym = _bank_asymmetry(comp_mask, balance.w_pre)
            hardened = bool(np.isfinite(d_ndbi[eval_mask]).any()
                            and float(_nanmean(d_ndbi, eval_mask) or 0) > cfg.b_delta_ndbi)
            veg = bool(np.isfinite(d_ndvi[eval_mask]).any()
                       and float(_nanmean(d_ndvi, eval_mask) or 0) > cfg.b_delta_ndvi)
            sar_up = bool(d_vv is not None and np.isfinite(d_vv[eval_mask]).any()
                          and float(_nanmean(d_vv, eval_mask) or 0) > cfg.b_delta_vv_db)
            contraction = float(_nanmean(balance.width_contraction, eval_mask) or 0)
            narrow = contraction > cfg.b_width_contraction
            severe_narrow = contraction > max(0.5, cfg.b_width_contraction * 2.5)
            if asym is not None and asym < cfg.b_natural_asymmetry and not (hardened or sar_up or severe_narrow):
                continue  # 两岸对称且无人工结构证据：按自然枯水排除
            if hardened:
                subtype = "B_hardened"
            elif veg:
                subtype = "B_reenclosure"
            elif narrow:
                subtype = "B_channel_narrowing"
            else:
                subtype = "B_suspected"
            score_opt = 0.0
            if strong_px.any():
                if np.isfinite(d_ndbi[eval_mask]).any():
                    score_opt = max(score_opt, float(_nanmean(d_ndbi, eval_mask) or 0) / cfg.b_delta_ndbi)
                if np.isfinite(d_bsi[eval_mask]).any():
                    score_opt = max(score_opt, float(_nanmean(d_bsi, eval_mask) or 0) / cfg.b_delta_bsi)
                if np.isfinite(d_ndvi[eval_mask]).any():
                    score_opt = max(score_opt, float(_nanmean(d_ndvi, eval_mask) or 0) / cfg.b_delta_ndvi)
            else:
                score_opt = contraction / max(cfg.b_width_contraction, 1e-6) * 0.6
            opt = min(1.0, max(0.0, score_opt * 0.7 + (0.3 if persistent else 0.0)))
            sar = None if d_vv is None else min(1.0, max(0.0,
                float(_nanmean(d_vv, eval_mask) or 0) / cfg.b_delta_vv_db))
            metrics = {
                "delta_ndbi": round(float(_nanmean(d_ndbi, eval_mask) or 0), 4),
                "delta_bsi": round(float(_nanmean(d_bsi, eval_mask) or 0), 4),
                "delta_ndvi": round(float(_nanmean(d_ndvi, eval_mask) or 0), 4),
                "delta_vv_db": None if d_vv is None else round(float(_nanmean(d_vv, eval_mask) or 0), 2),
                "width_contraction": round(contraction, 3),
                "bank_asymmetry": asym,
                "compactness": comp.get("compactness"),
                "persistent_recession": persistent,
                "artificial_pixels": int(strong_px.sum()),
            }
            lonlat = _point_centroid_lonlat(comp_mask, inp.transform, inp.crs)
            hit = _whitelist_hit(lonlat, inp.observed_at, whitelist)
            compliance = _compliance(hit, authorized)
            if compliance.get("authorized"):
                authorized.append({"type": "Feature", "geometry": comp.get("geometry"),
                                   "properties": {"target": "encroach", "subtype": subtype,
                                                  "center_lonlat": lonlat, **compliance}})
                continue
            out.append(_candidate(
                target="encroach", subtype=subtype, comp=comp,
                transform=inp.transform, crs=inp.crs, observed_at=inp.observed_at,
                metrics=metrics,
                evidence={"opt": round(opt, 3), "sar": None if sar is None else round(sar, 3),
                          "persist": _persist_evidence(inp, cfg), "hr": None,
                          "persistence_scenes": _persistence_scenes(inp)},
                gating=gating, quality=quality, compliance=compliance,
                caveat=("常年水域退缩+人工属性跃迁线索；单期结果可能受枯水影响，"
                        "必须结合同季基线与现场权属核对。"),
                cfg=cfg,
            ))
    return out


# ------------------------------------------------------------------- 模型 C
def _model_c(inp: RiverModelInputs, cfg: RiverModelConfig, balance: WaterBalanceResult,
             post: dict[str, np.ndarray], pre: dict[str, np.ndarray],
             gating: dict, quality: dict, whitelist: list[dict],
             authorized: list[dict]) -> list[dict]:
    zone_w = balance.w_core
    out: list[dict] = []
    glint = getattr(inp, "glint_mask_post", None)

    def _drop_glint(mask: np.ndarray) -> np.ndarray:
        if glint is None:
            return mask
        return mask & ~np.asarray(glint, dtype=bool)

    def emit(mask, subtype, metrics, opt, caveat):
        if not mask.any():
            return
        comps = _components(mask, inp.transform, inp.crs,
                            min_px=max(2, int(cfg.c_min_area_ha * 10000 / (inp.pixel_size_m ** 2))),
                            max_components=cfg.max_components)
        for comp in comps:
            if (comp["area_m2"] or 0) / 10000.0 < cfg.c_min_area_ha:
                continue
            comp_mask = comp["mask"]
            # opt 可为标量、逐像元数组或 comp_mask -> float 的函数；禁止整景 nanmax 顶满。
            if callable(opt):
                opt_value = float(opt(comp_mask))
            elif isinstance(opt, np.ndarray):
                opt_value = float(_nanmean(opt, comp_mask) or 0.0)
            else:
                opt_value = float(opt)
            lonlat = _point_centroid_lonlat(comp_mask, inp.transform, inp.crs)
            hit = _whitelist_hit(lonlat, inp.observed_at, whitelist)
            compliance = _compliance(hit, authorized)
            if compliance.get("authorized"):
                authorized.append({"type": "Feature", "geometry": comp.get("geometry"),
                                   "properties": {"target": "water_anomaly", "subtype": subtype,
                                                  "center_lonlat": lonlat, **compliance}})
                continue
            local_metrics = dict(metrics)
            for key in list(local_metrics):
                if isinstance(local_metrics[key], np.ndarray):
                    local_metrics[key] = round(float(_nanmean(local_metrics[key], comp_mask) or 0), 4)
            sar_value, sar_metrics = _sample_sar_evidence(
                inp, comp_mask, zone_w, cfg)
            local_metrics.update(sar_metrics)
            out.append(_candidate(
                target="water_anomaly", subtype=subtype, comp=comp,
                transform=inp.transform, crs=inp.crs, observed_at=inp.observed_at,
                metrics=local_metrics,
                evidence={"opt": round(min(1.0, max(0.0, opt_value)), 3), "sar": sar_value,
                          "persist": _persist_evidence(inp, cfg), "hr": None,
                          "persistence_scenes": _persistence_scenes(inp)},
                gating=gating, quality=quality, compliance=compliance,
                caveat=caveat, cfg=cfg,
            ))

    # C1 藻华：FAI / NDCI
    fai_post = post.get("fai")
    ndci_post = post.get("ndci")
    ndvi_post = post.get("ndvi")
    if fai_post is not None:
        mndwi_post = post.get("mndwi")
        water_ok = balance.w_post.copy()
        if mndwi_post is not None:
            water_ok |= np.nan_to_num(mndwi_post, nan=-1.0) > 0.0
        valid = balance.valid_mask & zone_w & water_ok & np.isfinite(fai_post)
        valid = _drop_glint(valid)
        fai_hit = valid & (fai_post > cfg.c1_fai)
        ndci_hit = np.zeros(fai_post.shape, dtype=bool)
        if ndci_post is not None and np.isfinite(ndci_post[zone_w]).any():
            med, sigma = _robust_stats(ndci_post[zone_w])
            zmap = np.clip((ndci_post - med) / sigma, -99.0, 99.0)
            ndci_hit = valid & np.isfinite(zmap) & (zmap > cfg.c1_z)
        mask = fai_hit | ndci_hit
        if ndvi_post is not None:
            mask &= np.nan_to_num(ndvi_post, nan=0.0) > 0.0
        c1_metrics = {"fai": fai_post, "ndvi_water": ndvi_post}
        if ndci_post is not None:
            c1_metrics["ndci"] = ndci_post
        emit(mask, "C1_algae", c1_metrics,
             lambda m: (float(_nanmean(fai_post, m) or 0)
                        / max(cfg.c1_fai, 1e-6) * 0.5 + 0.5),
             "藻华/富营养化线索；需排除浅水沙底、岸边植被混合像元与太阳耀斑。")

    # C2 高浑浊：ΔNDTI + 上游参照
    ndti_post = post.get("ndti")
    ndti_pre = pre.get("ndti")
    if ndti_post is not None:
        valid = balance.valid_mask & zone_w & balance.w_post & np.isfinite(ndti_post)
        valid = _drop_glint(valid)
        d_ndti = ndti_post - np.where(np.isfinite(ndti_pre), ndti_pre, np.nan) \
            if ndti_pre is not None else None
        if d_ndti is not None:
            med, sigma = _robust_stats(ndti_post[zone_w])
            zmap = np.clip((ndti_post - med) / sigma, -99.0, 99.0)
            mask = valid & np.isfinite(d_ndti) & (d_ndti > cfg.c2_delta_ndti) & (zmap > cfg.c2_z)
            if gating.get("rain_7d_mm") is not None and gating["rain_7d_mm"] >= cfg.rain_storm_mm:
                # 暴雨窗口：只保留占常年水面很小的局部羽流
                zone_px = max(int(zone_w.sum()), 1)
                lab, n = ndi.label(mask, structure=np.ones((3, 3), dtype=int))
                keep = np.zeros_like(mask)
                for cid in range(1, n + 1):
                    comp = lab == cid
                    if comp.sum() / zone_px <= 0.05:
                        keep |= comp
                mask = keep
            emit(mask, "C2_turbidity",
                 {"ndti_post": ndti_post, "delta_ndti": d_ndti,
                  "z_ndti": zmap if d_ndti is not None else None},
                 lambda m: (float(_nanmean(d_ndti, m) or 0)
                            / max(cfg.c2_delta_ndti, 1e-6) * 0.6 + 0.4),
                 "高浑浊/泥沙羽流线索；已与同季基线差分，暴雨窗口自动降权。")

    # C3 黑臭：BOI 显著偏低 + 低反射率 + 光谱马氏距离
    if post.get("boi") is not None:
        boi_post = post["boi"]
        blue = post.get("blue")
        green = post.get("green")
        red = post.get("red")
        valid = balance.valid_mask & zone_w & balance.w_post & np.isfinite(boi_post)
        med, sigma = _robust_stats(boi_post[zone_w])
        boi_z = np.clip((boi_post - med) / sigma, -99.0, 99.0)
        boi_anom = boi_z < cfg.c3_z
        masks = valid & boi_anom
        if blue is not None and green is not None and red is not None:
            refl = (np.nan_to_num(blue, nan=0.0) + np.nan_to_num(green, nan=0.0)
                    + np.nan_to_num(red, nan=0.0)) / 3.0
            masks &= refl < cfg.c3_low_reflectance
            # 马氏距离：用基线水面光谱协方差
            try:
                base_blue = pre.get("blue", blue)
                base_green = pre.get("green", green)
                base_red = pre.get("red", red)
                sample = np.column_stack([
                    base_blue[zone_w], base_green[zone_w], base_red[zone_w]
                ]).astype("float64")
                sample = sample[np.isfinite(sample).all(axis=1)]
                if sample.shape[0] >= 50:
                    mean = sample.mean(axis=0)
                    cov = np.cov(sample.T)
                    inv = np.linalg.pinv(cov)
                    stack = np.column_stack([
                        blue.ravel(), green.ravel(), red.ravel()
                    ]).astype("float64")
                    ok = np.isfinite(stack).all(axis=1)
                    dist = np.full(stack.shape[0], np.nan)
                    diff = stack[ok] - mean
                    dist[ok] = np.einsum("ij,jk,ik->i", diff, inv, diff)
                    dist = dist.reshape(boi_post.shape)
                    threshold = float(chi2.ppf(cfg.c3_chi2_p, df=3))
                    masks &= np.isfinite(dist) & (dist > threshold)
            except Exception:
                pass
        masks = _drop_glint(masks)
        emit(masks, "C3_black_odorous",
             {"boi": boi_post, "boi_z": boi_z},
             1.0 if masks.any() else 0.0,
             "疑似黑臭/排污色度异常线索；需排除山影、云影与河底暗色基质。")
    # 太阳耀斑：强反射会制造假浑浊/假藻华，C1–C3 已统一剔除。

    # C4 油膜：SAR 暗斑 + 风速门控
    if inp.vv_post is not None and zone_w.any():
        wind = inp.wind_ms
        if wind is None:
            quality.setdefault("suppressed", []).append("C4：缺少风速，按方案不输出油膜候选")
            return out
        if not (cfg.c4_wind_min <= float(wind) <= cfg.c4_wind_max):
            quality.setdefault("suppressed", []).append(
                f"C4：风速 {wind} m/s 不在 3–10 m/s 有效窗口，暗斑不判油膜")
            return out
        vv = np.asarray(inp.vv_post, dtype="float64")
        bg = float(np.nanmedian(vv[zone_w])) if np.isfinite(vv[zone_w]).any() else None
        if bg is not None:
            valid = balance.valid_mask & zone_w & balance.w_post & np.isfinite(vv)
            mask = valid & ((vv - bg) < cfg.c4_dark_contrast_db)
            mask = _drop_glint(mask)
            emit(mask, "C4_oil_film",
                 {"vv_db": vv, "vv_bg_db": np.full(vv.shape, bg), "wind_ms": np.full(vv.shape, float(wind))},
                 abs(cfg.c4_dark_contrast_db) / 3.5 * 0.5 + 0.5,
                 "疑似油膜/漂浮物暗斑；仅在 3–10 m/s 风速窗口内有效，需排除低风速天然暗斑与水生植被。")
    return out


# ------------------------------------------------------------------- 辅助
def _mask_or_empty(mask: np.ndarray | None, shape: tuple[int, int]) -> np.ndarray:
    return np.asarray(mask, dtype=bool) if mask is not None else np.zeros(shape, dtype=bool)


def _persistence_scenes(inp: RiverModelInputs) -> int:
    return int(max(1, (inp.persistence or {}).get("scenes") or 1))


def _persist_evidence(inp: RiverModelInputs, cfg: RiverModelConfig) -> float | None:
    scenes = _persistence_scenes(inp)
    if scenes <= 1:
        return 0.0
    return round(min(1.0, (scenes - 1) / max(cfg.persist_sat_scenes - 1, 1)), 3)


def _sample_sar_evidence(inp: RiverModelInputs, comp_mask: np.ndarray,
                         zone_w: np.ndarray | None,
                         cfg: RiverModelConfig) -> tuple[float | None, dict]:
    """候选级 SAR 证据采样（方案二 D2.3）。

    优先用前后两期 VV 差分的斑块均值 ``delta_vv_db`` 归一化（仅正向增亮计为
    同向佐证，反向不补 0）；仅有目标期 VV 时退回相对常年水面背景中位数的
    对比度。返回 ``(sar 置信度, 需并入 metrics 的字典)``；斑块内无有效 SAR
    像元时保持 ``(None, {})``，不伪造 0。
    """
    mask = np.asarray(comp_mask, dtype=bool)
    post = inp.vv_post
    pre = inp.vv_pre
    if post is not None and pre is not None:
        d_vv = np.asarray(post, dtype="float64") - np.asarray(pre, dtype="float64")
        delta = _nanmean(d_vv, mask)
        if delta is None or not np.isfinite(delta):
            return None, {}
        scale = max(float(cfg.b_delta_vv_db), 1e-6)
        sar = min(1.0, max(0.0, float(delta) / scale)) if delta > 0 else None
        return (None if sar is None else round(sar, 3),
                {"delta_vv_db": round(float(delta), 2)})
    if post is None:
        return None, {}
    post_arr = np.asarray(post, dtype="float64")
    local = _nanmean(post_arr, mask)
    if local is None or zone_w is None:
        return None, {}
    background = post_arr[np.asarray(zone_w, dtype=bool)]
    background = background[np.isfinite(background)]
    if background.size == 0:
        return None, {}
    contrast = float(local) - float(np.median(background))
    scale = max(float(cfg.a2_bright_contrast_db), 1e-6)
    sar = min(1.0, max(0.0, contrast / scale))
    return round(sar, 3), {"vv_contrast_db": round(contrast, 2)}


def _night_light(inp: RiverModelInputs, mask: np.ndarray) -> dict:
    if inp.viirs_night_delta is None:
        return {"delta": None}
    arr = np.asarray(inp.viirs_night_delta, dtype="float64")
    if inp.viirs_cf_cvg is not None:
        ok = np.asarray(inp.viirs_cf_cvg) >= 3
        arr = np.where(ok, arr, np.nan)
    return {"delta": round(float(_nanmean(arr, mask) or 0), 4)}


def _compliance(hit: dict | None, authorized: list) -> dict:
    if not hit:
        return {"status": "待核查合规性", "authorized": False, "hit": None,
                "note": "未接入河道蓝线/采砂许可/清淤白名单，合规性待核。"}
    if hit.get("authorized"):
        return {"status": "白名单命中（授权作业，需核对范围）", "authorized": True,
                "hit": hit, "note": hit.get("note")}
    return {"status": "河道蓝线内，待核查许可", "authorized": False, "hit": hit,
            "note": hit.get("note")}


def _index_arrays(bands: dict[str, np.ndarray] | None,
                  scl: np.ndarray | None, valid: np.ndarray | None) -> dict[str, np.ndarray]:
    if not bands:
        return {}
    if valid is None and scl is not None:
        valid = idx.valid_mask(scl, channel="river")
    bands = idx.sanitize_reflectance(bands, valid)
    out = {
        "blue": bands["blue"], "green": bands["green"], "red": bands["red"],
        "nir": bands["nir"], "swir16": bands["swir16"], "swir22": bands["swir22"],
        "ndvi": idx.ndvi(bands),
        "bsi": idx.bsi(bands),
        "ndbi": idx.ndbi(bands),
        "mndwi": idx.mndwi(bands),
        "ndwi": idx.ndwi(bands),
        "ndti": idx.ndti(bands),
        "fai": idx.fai(bands),
        "boi": idx.boi(bands),
        "ndci": idx.ndci(bands),
        "pgi": idx.pgi(bands),
        "ngi": idx.ngi(bands),
    }
    if valid is not None:
        out["valid"] = np.asarray(valid, dtype=bool)
    elif scl is not None:
        out["valid"] = idx.valid_mask(scl, channel="river")
    return out


def apply_persistence(features: list[dict], prior_features: list[dict],
                      max_dist_m: float = 150.0) -> list[dict]:
    """用上一期候选做 150 m 邻域匹配，累计 persistence_scenes。"""
    if not prior_features:
        for feat in features:
            feat["properties"]["evidence"]["persistence_scenes"] = 1
            feat["properties"]["evidence"]["persist"] = 0.0
        return features
    prior = []
    for feat in prior_features:
        props = feat.get("properties") or {}
        center = props.get("center_lonlat")
        if center:
            prior.append((center[0], center[1],
                          int((props.get("evidence") or {}).get("persistence_scenes") or 1)))
    for feat in features:
        props = feat["properties"]
        center = props.get("center_lonlat")
        if not center or not prior:
            continue
        best = None
        for lon, lat, scenes in prior:
            dx = (center[0] - lon) * 111_320.0 * np.cos(np.radians(center[1]))
            dy = (center[1] - lat) * 110_540.0
            dist = float(np.hypot(dx, dy))
            if dist <= max_dist_m and (best is None or dist < best[0]):
                best = (dist, scenes)
        if best:
            props["evidence"]["persistence_scenes"] = best[1] + 1
            props["evidence"]["persist"] = round(
                min(1.0, best[1] / 2.0), 3)
            props["persistence_matched"] = True
    return features


def recompute_scores(features: list[dict],
                     config: RiverModelConfig | None = None) -> list[dict]:
    """持久性更新后重算排序分与三级流转，避免沿用旧 evidence 权重。"""
    cfg = config or RiverModelConfig()
    for feat in features:
        props = feat.get("properties") or {}
        evidence = props.get("evidence") or {}
        weights = {
            "opt": cfg.w_opt if evidence.get("opt") is not None else 0.0,
            "sar": cfg.w_sar if evidence.get("sar") is not None else 0.0,
            "persist": cfg.w_persist if evidence.get("persist") is not None else 0.0,
            "hr": cfg.w_hr if evidence.get("hr") is not None else 0.0,
        }
        total = sum(weights.values())
        score = 0.0 if total <= 0 else 100.0 * sum(
            weights[key] * float(evidence.get(key) or 0.0) for key in weights) / total
        score = max(0.0, score - float(props.get("gating_penalty") or 0.0))
        props["rank_score"] = round(score, 2)
        observation = props.get("observation") or {}
        blocked = bool((props.get("natural_disturbance") or {}).get("hydro_disturbance")) and \
            float((props.get("natural_disturbance") or {}).get("rain_7d_mm") or 0) >= cfg.rain_storm_mm
        opt_ok = (evidence.get("opt") or 0.0) > 0
        sar_ok = (evidence.get("sar") or 0.0) > 0
        scenes = int(evidence.get("persistence_scenes") or 1)
        if opt_ok and sar_ok and scenes >= 2 and not blocked:
            props["tier"] = "一级"
        elif (opt_ok or sar_ok) and not blocked:
            props["tier"] = "二级"
        else:
            props["tier"] = "三级"
        if observation.get("observation_status") == "gap" or observation.get("scale_tier") == "scale_limited":
            props["tier"] = "三级"
        elif observation.get("observation_status") != "valid" and props["tier"] == "一级":
            props["tier"] = "二级"
    return features


# --------------------------------------------------------------------- 主入口
def _dedup_river_candidates(candidates: list[dict],
                            iou_threshold: float = 0.85) -> list[dict]:
    """A2_dredging 与 C2_turbidity 同一物理斑块合并，避免双计数。

    仅当 IoU >= 0.85 或几何完全一致时合并；保留 A2 为主 subtype，
    C2 记入 co_detected_subtypes，指标并入 metrics。
    """
    if len(candidates) < 2:
        return candidates
    from shapely.geometry import shape

    def _geom(feature: dict):
        geometry = feature.get("geometry")
        if not geometry:
            return None
        try:
            geom = shape(geometry)
            return geom.buffer(0) if not geom.is_valid else geom
        except Exception:
            return None

    a2_items = [f for f in candidates
                if (f.get("properties") or {}).get("subtype") == "A2_dredging"]
    c2_items = [f for f in candidates
                if (f.get("properties") or {}).get("subtype") == "C2_turbidity"]
    if not a2_items or not c2_items:
        return candidates
    removed: set[int] = set()
    for a2 in a2_items:
        ga = _geom(a2)
        if ga is None:
            continue
        a_props = a2.setdefault("properties", {})
        for c2 in c2_items:
            if id(c2) in removed:
                continue
            gc = _geom(c2)
            if gc is None:
                continue
            union = ga.union(gc).area
            overlap = float(ga.intersection(gc).area / union) if union > 0 else 0.0
            if overlap < iou_threshold:
                continue
            c_props = c2.get("properties") or {}
            a_props.setdefault("co_detected_subtypes", [])
            if "C2_turbidity" not in a_props["co_detected_subtypes"]:
                a_props["co_detected_subtypes"].append("C2_turbidity")
            a_metrics = a_props.setdefault("metrics", {})
            c_metrics = c_props.get("metrics") or {}
            a_props.setdefault("co_detected_metrics", {})["C2_turbidity"] = c_metrics
            for key, value in c_metrics.items():
                if a_metrics.get(key) is None and value is not None:
                    a_metrics[key] = value
                if a_props.get(key) is None and value is not None:
                    a_props[key] = value
            a_props["dedup_iou"] = round(overlap, 4)
            a_props["area_ha"] = max(float(a_props.get("area_ha") or 0),
                                     float(c_props.get("area_ha") or 0))
            a_props["area_m2_utm32651"] = max(
                float(a_props.get("area_m2_utm32651") or 0),
                float(c_props.get("area_m2_utm32651") or 0))
            a_props["rank_score"] = max(float(a_props.get("rank_score") or 0),
                                        float(c_props.get("rank_score") or 0))
            a_evidence = a_props.setdefault("evidence", {})
            c_evidence = c_props.get("evidence") or {}
            a_evidence["opt"] = max(float(a_evidence.get("opt") or 0),
                                    float(c_evidence.get("opt") or 0))
            removed.add(id(c2))
    if not removed:
        return candidates
    return [feature for feature in candidates if id(feature) not in removed]


def analyze_river_models(inp: RiverModelInputs,
                         config: RiverModelConfig | None = None,
                         whitelist: list[dict] | None = None) -> dict[str, Any]:
    cfg = config or RiverModelConfig()
    if not inp.bands_post:
        raise ValueError("缺少目标期波段，不能运行三目标模型")
    whitelist = whitelist or []
    post = _index_arrays(inp.bands_post, inp.scl_post, inp.valid_post)
    pre = _index_arrays(inp.bands_pre, inp.scl_pre, inp.valid_pre)
    if inp.bands_pre is None:
        pre = {}
    balance = compute_water_balance(
        inp.corridor_mask,
        pixel_size_m=inp.pixel_size_m,
        vv_pre=inp.vv_pre,
        vv_post=inp.vv_post,
        ndwi_pre=pre.get("ndwi"),
        mndwi_pre=pre.get("mndwi"),
        mndwi_post=post.get("mndwi"),
        dndvi=(post.get("ndvi") - pre.get("ndvi")) if (post.get("ndvi") is not None and pre.get("ndvi") is not None) else None,
        opt_valid_pre=pre.get("valid"),
        opt_valid_post=post.get("valid"),
        jrc_occ=inp.jrc_occ,
        mmu_px=cfg.mmu_px,
    )
    d_bsi = post["bsi"] - pre["bsi"] if (post.get("bsi") is not None and pre.get("bsi") is not None) else None
    d_ndvi = post["ndvi"] - pre["ndvi"] if (post.get("ndvi") is not None and pre.get("ndvi") is not None) else None
    d_ndbi = post["ndbi"] - pre["ndbi"] if (post.get("ndbi") is not None and pre.get("ndbi") is not None) else None
    d_pgi = post["pgi"] - pre["pgi"] if (post.get("pgi") is not None and pre.get("pgi") is not None) else None
    d_ngi = post["ngi"] - pre["ngi"] if (post.get("ngi") is not None and pre.get("ngi") is not None) else None
    if d_bsi is None or d_ndvi is None:
        raise ValueError("缺少前后两期光学波段，无法计算变化量")

    gating = _rain_gate(inp.rain_7d_mm, cfg)
    gating["wind_ms"] = inp.wind_ms
    quality = {
        "source_mode": inp.source_mode or balance.stats.get("source_mode"),
        "valid_ratio": balance.stats.get("valid_ratio"),
        "observation_status": balance.stats.get("observation_status"),
        "unknown_km2": balance.stats.get("unknown_km2"),
        "scale_tier": balance.stats.get("scale_tier"),
        "median_width_m": balance.stats.get("median_width_m"),
        "water_balance": {k: balance.stats.get(k) for k in
                          ("A_N_km2", "A_R_km2", "A_net_km2", "isolated_pit_water_ha")},
        **(inp.quality or {}),
    }
    if quality["observation_status"] == "gap":
        quality.setdefault("suppressed", []).append("观测盲窗占比过高，不输出告警级候选")
    authorized: list[dict] = []
    candidates: list[dict] = []

    brightness_pre = idx.sand_brightness(inp.bands_pre) if inp.bands_pre else None
    brightness_post = idx.sand_brightness(inp.bands_post)
    if inp.bands_pre is not None:
        candidates += _model_a1(inp, cfg, balance, d_bsi, d_ndvi,
                                brightness_pre, brightness_post,
                                gating, quality, whitelist, authorized)
        candidates += _model_a2(inp, cfg, balance, pre.get("ndti", np.full_like(d_bsi, np.nan)),
                                post["ndti"], gating, quality, whitelist, authorized)
        candidates += _model_b(inp, cfg, balance, d_ndbi, d_bsi, d_ndvi,
                               d_pgi, d_ngi, post.get("mndwi"), gating, quality,
                               whitelist, authorized)
        candidates += _model_c(inp, cfg, balance, post, pre,
                               gating, quality, whitelist, authorized)

    # 按方案 §5：盲窗/窄河不进入派单级；降级观测最多到二级。
    if quality["observation_status"] == "gap" or quality.get("scale_tier") == "scale_limited":
        for feat in candidates:
            feat["properties"]["tier"] = "三级"
    elif quality["observation_status"] != "valid":
        for feat in candidates:
            if feat["properties"]["tier"] == "一级":
                feat["properties"]["tier"] = "二级"

    # 河道必须携带同季真实基线日与观测质量标签，融合链路不得回退陆地基线。
    quality_tags = list(quality.get("data_quality_tags") or [])
    if quality.get("observation_status") == "gap":
        quality_tags.append("gap_observation")
    elif quality.get("observation_status") not in (None, "valid"):
        quality_tags.append("degraded_observation")
    if quality.get("scale_tier") == "scale_limited":
        quality_tags.append("scale_limited")
    for feat in candidates:
        props = feat.setdefault("properties", {})
        props.setdefault("baseline_at", inp.baseline_at)
        props.setdefault("window_start", inp.baseline_at)
        props.setdefault("window_end", inp.observed_at)
        props.setdefault("segment_id", inp.segment_id)
        props.setdefault("valid_frac", quality.get("valid_ratio"))
        if inp.scene_ids:
            props.setdefault("scene_ids", list(inp.scene_ids))
        if quality_tags:
            props["data_quality_tags"] = sorted(set(
                list(props.get("data_quality_tags") or []) + quality_tags))

    # A2/C2 同一物理斑块合并，必须在写 ID 前去重，避免双计数。
    candidates = _dedup_river_candidates(candidates)

    for index, feat in enumerate(candidates, start=1):
        props = feat["properties"]
        segment = _segment_code(inp.segment_id or "unknown")
        target = str(props.get("target") or "x")[:3].upper()
        observed = (inp.observed_at or date.today().isoformat()).replace("-", "")
        props["id"] = f"RIV-{segment}-{target}-{observed}-{index:04d}"
        if feat.get("geometry") is None:
            feat["geometry"] = props.pop("geometry", None)
        else:
            props.pop("geometry", None)

    ids = [str(f["properties"].get("id")) for f in candidates]
    if len(ids) != len(set(ids)):
        raise ValueError("河道候选 ID 不唯一：禁止写出去重前的 GeoJSON")

    summary = {
        "sand": sum(1 for f in candidates if f["properties"]["target"] == "sand"),
        "encroach": sum(1 for f in candidates if f["properties"]["target"] == "encroach"),
        "water_anomaly": sum(1 for f in candidates if f["properties"]["target"] == "water_anomaly"),
        "authorized": len(authorized),
        "tier_1": sum(1 for f in candidates if f["properties"]["tier"] == "一级"),
        "tier_2": sum(1 for f in candidates if f["properties"]["tier"] == "二级"),
        "tier_3": sum(1 for f in candidates if f["properties"]["tier"] == "三级"),
    }
    return {
        "candidates": candidates,
        "authorized": authorized,
        "gating": gating,
        "quality": quality,
        "summary": summary,
        "water_balance": balance,
        "whitelist_status": "已接入" if whitelist else "未接入",
    }