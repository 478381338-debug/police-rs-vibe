"""ESA WorldCover 10 m 地类先验。

只做一件事：把 WorldCover 瓦片按 AOI 网格窗口读出类别码，供矿区对象做
农田/园地软抑制。数据是 2021 年静态产品，不能代替目标年动态地类；它的作用
是给“这个图斑大概率是耕地/园地”一个先验，最终仍由夏季物候和变化证据决定。

瓦片命名：ESA_WorldCover_10m_2021_v200_N36E120_Map.tif
下载：
  https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map/ESA_WorldCover_10m_2021_v200_N36E120_Map.tif
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.warp import transform_bounds
from rasterio.windows import from_bounds as window_from_bounds

# WorldCover v200 类别
TREE = 10
SHRUB = 20
GRASS = 30
CROPLAND = 40
BUILT = 50
BARE = 60
WATER = 80
WETLAND = 90

VEGETATED = {TREE, SHRUB, GRASS, CROPLAND}
CROPLAND_LIKE = {TREE, SHRUB, GRASS, CROPLAND}


def tile_name(bbox: list[float]) -> str:
    """返回覆盖 bbox 左下角的 3°×3° WorldCover 瓦片名。"""
    lon, lat = bbox[0], bbox[1]
    lat0 = int(math.floor(lat / 3.0) * 3)
    lon0 = int(math.floor(lon / 3.0) * 3)
    ns = "N" if lat0 >= 0 else "S"
    ew = "E" if lon0 >= 0 else "W"
    return f"{ns}{abs(lat0):02d}{ew}{abs(lon0):03d}"


def default_tile_path(root: Path, bbox: list[float]) -> Path:
    return root / f"ESA_WorldCover_10m_2021_v200_{tile_name(bbox)}_Map.tif"


def load_worldcover_grid(
    bbox: list[float],
    w: int,
    h: int,
    transform,
    root: Path = Path("data/landcover"),
    path: Path | None = None,
) -> np.ndarray | None:
    """把 WorldCover 类别重采样到 AOI 网格；瓦片不存在时返回 None。"""
    src = Path(path) if path else default_tile_path(Path(root), bbox)
    if not src.exists():
        return None
    with rasterio.open(src) as ds:
        wb = transform_bounds("EPSG:4326", ds.crs, *bbox)
        win = window_from_bounds(*wb, ds.transform).round_offsets().round_lengths()
        arr = ds.read(
            1,
            window=win,
            out_shape=(h, w),
            boundless=True,
            fill_value=0,
            resampling=Resampling.nearest,
        )
    return arr.astype(np.uint8)


def land_mask_from_worldcover(lc: np.ndarray | None) -> np.ndarray | None:
    """WorldCover 陆地掩膜：剔除水体与瓦片外 nodata，保留滩涂/湿地。"""
    if lc is None:
        return None
    arr = np.asarray(lc)
    return (arr != 0) & (arr != WATER)


def valid_ratio_land(valid: np.ndarray, bbox: list[float], transform,
                     root: Path = Path("data/landcover"),
                     lc: np.ndarray | None = None) -> dict:
    """陆地有效率：分母只算 WorldCover 陆地像元。

    沿海 AOI（penglai）或含水库的 AOI（A_control）用全图分母会被水面
    系统性压低；验收门禁应看“陆地上有多少像元可用”，同时保留全图口径。
    lc 可由调用方直接传入，便于单元测试与复用已读出的地类网格。
    """
    v = np.asarray(valid, dtype=bool)
    if v.ndim != 2:
        raise ValueError("valid 必须是 2D 掩膜")
    h, w = v.shape
    if lc is None:
        lc = load_worldcover_grid(bbox, w, h, transform, root=root)
    else:
        lc = np.asarray(lc)
        if lc.shape != v.shape:
            raise ValueError(f"lc 形状 {lc.shape} 与 valid {v.shape} 不一致")
    if lc is None:
        return {
            "valid_ratio": float(v.mean()),
            "valid_ratio_land": None,
            "valid_ratio_all": float(v.mean()),
            "land_fraction": None,
            "denominator": "all_no_worldcover",
        }
    land = land_mask_from_worldcover(lc)
    if land is None or not land.any():
        return {
            "valid_ratio": float(v.mean()),
            "valid_ratio_land": None,
            "valid_ratio_all": float(v.mean()),
            "land_fraction": 0.0,
            "denominator": "all_no_land",
        }
    land_valid = float((v & land).sum() / land.sum())
    return {
        "valid_ratio": land_valid,
        "valid_ratio_land": land_valid,
        "valid_ratio_all": float(v.mean()),
        "land_fraction": float(land.mean()),
        "denominator": "land",
    }


def landcover_fractions(classes: np.ndarray, mask: np.ndarray) -> dict:
    """对象内 WorldCover 类别占比；mask 是对象像元布尔数组。"""
    lc = classes[mask]
    lc = lc[lc > 0]
    if lc.size == 0:
        return {
            "cropland_frac": None,
            "vegetated_frac": None,
            "bare_landcover_frac": None,
            "built_frac": None,
            "water_frac": None,
            "landcover_n": 0,
        }
    return {
        "cropland_frac": round(float(np.mean(lc == CROPLAND)), 3),
        "vegetated_frac": round(float(np.mean(np.isin(lc, list(VEGETATED)))), 3),
        "bare_landcover_frac": round(float(np.mean(lc == BARE)), 3),
        "built_frac": round(float(np.mean(lc == BUILT)), 3),
        "water_frac": round(float(np.mean(lc == WATER)), 3),
        "landcover_n": int(lc.size),
    }


def patch_morphology(geom) -> dict[str, float]:
    """计算图斑形态学特征：矩形度、长宽比、紧凑度，用于识别规则条田与大棚。"""
    if geom is None or geom.is_empty:
        return {"rectangularity": 0.0, "aspect_ratio": 1.0, "compactness": 0.0}
    area = float(geom.area)
    perim = float(geom.length)
    compact = (4.0 * math.pi * area / (perim * perim)) if perim > 0 else 0.0
    try:
        mrr = geom.minimum_rotated_rectangle
        mrr_area = float(mrr.area) if mrr is not None else 0.0
        rect = (area / mrr_area) if mrr_area > 0 else 0.0
        coords = list(mrr.exterior.coords) if hasattr(mrr, "exterior") else []
        if len(coords) >= 4:
            e1 = math.hypot(coords[1][0] - coords[0][0], coords[1][1] - coords[0][1])
            e2 = math.hypot(coords[2][0] - coords[1][0], coords[2][1] - coords[1][1])
            short_e = max(min(e1, e2), 1e-6)
            aspect = max(e1, e2) / short_e
        else:
            aspect = 1.0
    except Exception:
        rect = 0.0
        aspect = 1.0
    return {
        "rectangularity": round(min(1.0, max(0.0, rect)), 3),
        "aspect_ratio": round(max(1.0, aspect), 2),
        "compactness": round(min(1.0, max(0.0, compact)), 3),
    }


def greenhouse_likelihood(
    *,
    cropland_frac: float | None,
    rectangularity: float,
    aspect_ratio: float,
    d_pgi: float | None = None,
    d_ngi: float | None = None,
    d_lum: float | None = None,
) -> float:
    """估计图斑属于塑料大棚/农业设施清表扰动的规则分 [0, 1]（未校准）。"""
    score = 0.0
    if cropland_frac is not None:
        if cropland_frac >= 0.60:
            score += 0.42
        elif cropland_frac >= 0.30:
            score += 0.22
    if rectangularity >= 0.72:
        score += 0.26
    elif rectangularity >= 0.60:
        score += 0.14
    if aspect_ratio >= 1.8:
        score += 0.12
    if d_pgi is not None and d_pgi > 0.5:
        score += 0.14
    elif d_ngi is not None and d_ngi > 0.04:
        score += 0.14
    elif d_lum is not None and d_lum > 0.05:
        score += 0.10
    return round(min(1.0, score), 3)


def classify_disturbance_patch(
    *,
    lc_fracs: dict,
    morph: dict[str, float],
    d_pgi: float | None = None,
    d_ngi: float | None = None,
    d_lum: float | None = None,
    summer_bare: bool | None = None,
    persistent_bare: bool | None = None,
    dyn_crops_p50: float | None = None,
    dyn_crops_max: float | None = None,
    ae_cosine_dist: float | None = None,
    slope_deg: float | None = None,
    tpi: float | None = None,
    hist_bare_years: float | None = None,
) -> dict:
    """融合 WorldCover 地类先验、动态地类、多模态语义与地形，判定图斑属性。

    动态地类（L2）优先于静态 2021 WorldCover；两者都缺失时不做耕地推断。
    AlphaEarth（L3）与 DEM（L5）只用于抑制/保留判断，不单独构成采矿证据。
    """
    crop_static = lc_fracs.get("cropland_frac")
    crop_dynamic = dyn_crops_p50
    if crop_dynamic is None and dyn_crops_max is not None:
        crop_dynamic = None  # max 只作辅助，不单独当先验
    # 动态地类（L2 Dynamic World 目标期）优先；WorldCover 2021 只能作为
    # “5 年前历史基底”，不得屏蔽新替换进来的 L2 槽位。
    if crop_dynamic is not None:
        crop = crop_dynamic
        crop_source = "Dynamic World 目标期"
    elif crop_static is not None:
        crop = crop_static
        crop_source = "WorldCover 2021"
    else:
        crop = None
        crop_source = None
    bare_lc = lc_fracs.get("bare_landcover_frac") or 0.0
    built_lc = lc_fracs.get("built_frac") or 0.0
    rect = float(morph.get("rectangularity") or 0.0)
    aspect = float(morph.get("aspect_ratio") or 1.0)
    gh_score = greenhouse_likelihood(
        cropland_frac=crop,
        rectangularity=rect,
        aspect_ratio=aspect,
        d_pgi=d_pgi,
        d_ngi=d_ngi,
        d_lum=d_lum,
    )

    if crop is None:
        if gh_score >= 0.55 and rect >= 0.72:
            layer, reason = "greenhouse_clearing", "规则矩形高亮度扰动，疑似温室/设施清表"
        else:
            layer, reason = "mine_candidate", "无地类先验，保留待核"
    elif crop >= 0.60:
        if summer_bare and persistent_bare and bare_lc >= 0.15:
            layer, reason = "farmland_destruction_suspect", "耕地内持续多年夏季裸露，疑似毁田采矿"
        elif gh_score >= 0.68 or (rect >= 0.72 and (d_pgi or 0) > 0.5):
            layer, reason = "greenhouse_clearing", "耕地先验高且呈规则条块/大棚光谱特征，剔除为温室清表"
        else:
            layer, reason = "farmland_management", "耕地占比≥60%，抑制为农田耕作/清表"
    elif crop >= 0.30:
        if bare_lc >= 0.20:
            layer, reason = "mine_candidate", "混合地类含裸地基底≥20%，保留采矿候选"
        elif gh_score >= 0.60:
            layer, reason = "greenhouse_clearing", "混合耕地呈规则设施形态，倾向温室/条田扰动"
        else:
            layer, reason = "uncertain", "耕地占比 30%–60% 混合区，需高分影像复核"
    else:
        if built_lc >= 0.50 and bare_lc < 0.10:
            layer, reason = "other_bare", "建成区占比≥50%，倾向施工场地而非采矿"
        else:
            layer, reason = "mine_candidate", "非耕地主导区，保留采矿/取土候选"

    terrain_class = None
    semantic_note = None
    if slope_deg is not None:
        try:
            slope_value = float(slope_deg)
        except (TypeError, ValueError):
            slope_value = None
        if slope_value is not None:
            terrain_class = ("flat" if slope_value < 3.0 else
                             "hillslope" if slope_value >= 8.0 else "gentle")
            # 平坦、规则、长条形：优先按平原条田/连片大棚解释（仍需耕地或建成先验）。
            if (slope_value < 3.0 and rect >= 0.72 and aspect >= 1.5
                    and (crop or 0.0) >= 0.30 and layer in
                    ("mine_candidate", "uncertain")):
                layer = "farmland_management"
                reason = (f"坡度 {slope_value:.1f}°、矩形度 {rect:.2f}、长宽比 {aspect:.1f}，"
                          "平坦规则条田优先按农田管理解释")
            # 丘陵坡地 + 多模态语义跃迁：避免被静态耕地先验误压掉。
            if (slope_value >= 8.0 and ae_cosine_dist is not None
                    and float(ae_cosine_dist) >= 0.20
                    and layer in ("farmland_management", "greenhouse_clearing")):
                layer = ("uncertain" if (crop or 0.0) >= 0.45 else "mine_candidate")
                reason = (f"坡度 {slope_value:.1f}° 且 AlphaEarth 余弦变化 "
                          f"{float(ae_cosine_dist):.2f}≥0.20，保留待高分复核")
                semantic_note = "丘陵坡地语义跃迁，防止被普通农田负样本压掉"
    if ae_cosine_dist is not None and semantic_note is None:
        try:
            if float(ae_cosine_dist) < 0.10 and (crop or 0.0) >= 0.45:
                semantic_note = "多模态年度嵌入变化小，支持常规农事解释"
        except (TypeError, ValueError):
            pass
    if hist_bare_years is not None:
        try:
            if float(hist_bare_years) >= 3:
                semantic_note = ((semantic_note + "；") if semantic_note else "") + \
                    f"历史裸地 {float(hist_bare_years):.0f} 年，需区分老坑与复采"
        except (TypeError, ValueError):
            pass

    suppressed = layer in {"farmland_management", "greenhouse_clearing", "other_bare"}
    return {
        "layer": layer,
        "layer_reason": reason,
        "greenhouse_score": gh_score,
        "suppressed": suppressed,
        "crop_prior_source": crop_source,
        "terrain_class": terrain_class,
        "semantic_note": semantic_note,
    }