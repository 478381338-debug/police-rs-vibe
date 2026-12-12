"""把 GEE 导出的陆地候选统计栅格矢量化成本地 L1 候选 GeoJSON。

GEE 端 `reduceToVectors` 在海量碎斑时会触发 batch 内存上限，因此改为
`Export.image.toDrive` 导出统计栅格；本脚本负责：
  1) 阈值筛选（跨景持续性 + ΔBSI + ΔNDVI + BSI + 非水体）；
  2) 连通域最小像元数过滤（去碎斑；默认不做闭运算）；
  3) 按连通域矢量化、面积过滤、统计量汇总；
  4) 输出与 GEE 候选同契约的 `candidates_land_<aoi>.geojson`。

口径唯一权威表：仓库根目录 `config_land_thresholds.json`（由
`mining_watch.land_thresholds` 读取）。`MIN_AREA_M2` 必须等于
`MIN_PIXELS * pixel_size_m^2`，不再允许两个门限各自取值。

`valid_dates_count` 单独读取栅格同名波段；旧版 9 波段导出没有该波段时写
null 并在 `valid_dates_count_status` 显式标记缺口，绝不再用
`alarm_scenes` 顶替。

用法：
  .venv\\Scripts\\python.exe scripts/gee_land_raster_to_candidates.py \
      --src data/yantai_gee/inbox/20261203 \
      --out outputs/方案2_陆地重算_20261206
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import land_thresholds  # noqa: E402

THR = land_thresholds.load()

# 按波段描述解析；旧版 9 波段导出（无 valid_dates_count）仍可读。
LEGACY_BANDS = ["alarm_scenes", "span_days", "r_bsi", "d_ndvi", "BSI",
                "NDVI", "MNDWI", "NDTI", "IRON"]
OPTIONAL_BANDS = ["valid_dates_count", "baseline_ndvi",
                  "hist_bare_years", "first_bare_year", "base_water_frac",
                  "target_scene_count"]
MIN_AREA_M2 = float(THR["min_area_m2"])
MIN_PIXELS = int(THR["min_pixels"])
MIN_VALID_LAND_SCENES = int(THR["min_valid_land_scenes"])
BASE_WATER_FRAC_MAX = float(THR["baseline_water_frac_max"])
ALARM_MIN = float(THR["alarm_min"])
SPAN_MIN = float(THR["span_min_days"])
R_BSI_MIN = float(THR["r_bsi_min"])
D_NDVI_MAX = float(THR["d_ndvi_max"])
BSI_MIN = float(THR["bsi_min"])
MNDWI_MAX = float(THR["land_mndwi_max"])
CLOSING_KERNEL = THR["closing_kernel"]


def _manifest_props(src: Path) -> dict:
    # 批次 manifest 文件名带导出日期（如 20261207_manifest_gee.geojson），按时间取最新。
    candidates = sorted(src.glob("*manifest_gee.geojson"), reverse=True)
    exact = src / "manifest_gee.geojson"
    if exact.is_file():
        candidates.insert(0, exact)
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return (data.get("features") or [{}])[0].get("properties") or {}
        except Exception:
            continue
    return {}


def _resolve_observed_at(src: Path, explicit: str | None = None) -> tuple[str, str | None]:
    """返回 (observed_at, window_end_planned)。

    优先真实 data_date/actual_end_date；只有导出窗上界 target_end 时，
    observed_at 强制取 min(target_end, 当日)，上界另存 window_end_planned。
    """
    props = _manifest_props(src)
    actual = str(props.get("data_date") or props.get("actual_end_date") or "")[:10]
    planned = str(props.get("target_end") or "")[:10] or None
    if explicit:
        observed = explicit[:10]
    elif actual:
        observed = actual
    elif planned:
        observed = min(planned, date.today().isoformat())
    else:
        observed = date.today().isoformat()
    return observed, planned


def _load_manifest_window(src: Path) -> dict:
    candidates = sorted(src.glob("*manifest_gee.geojson"), reverse=True)
    exact = src / "manifest_gee.geojson"
    if exact.is_file():
        candidates.insert(0, exact)
    for path in candidates:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            props = (data.get("features") or [{}])[0].get("properties") or {}
            return {
                "target_start": str(props.get("target_start") or THR["target_start"])[:10],
                "target_end": str(props.get("target_end") or "")[:10] or None,
                "window_days": props.get("window_days", THR.get("window_days")),
                "window_mode": props.get("window_mode",
                                         THR.get("target_start_mode")),
                "baseline_start": str(props.get("baseline_start") or THR["baseline_start"])[:10],
                "baseline_end": str(props.get("baseline_end") or THR["baseline_end"])[:10],
            }
        except Exception:
            continue
    return {
        "target_start": THR["target_start"],
        "target_end": None,
        "baseline_start": THR["baseline_start"],
        "baseline_end": THR["baseline_end"],
    }


def _aoi_from_name(path: Path) -> str:
    stem = path.stem
    marker = "land_raster_"
    if marker in stem:
        return stem.split(marker, 1)[1]
    return stem


def _band_index(descriptions: tuple, names: list[str]) -> dict[str, int]:
    """按波段描述解析索引；缺描述时退回旧版固定顺序。"""
    desc = [str(value or "") for value in descriptions]
    if any(desc):
        index: dict[str, int] = {}
        for position, name in enumerate(desc):
            if name and name not in index:
                index[name] = position
        return index
    return {name: position for position, name in enumerate(names)}


def _nan_mean(values: np.ndarray) -> float | None:
    arr = np.asarray(values, dtype="float64")
    arr = arr[np.isfinite(arr)]
    return None if arr.size == 0 else float(arr.mean())


def _nan_median(values: np.ndarray) -> float | None:
    arr = np.asarray(values, dtype="float64")
    arr = arr[np.isfinite(arr)]
    return None if arr.size == 0 else float(np.median(arr))


def _nan_min(values: np.ndarray) -> int | None:
    arr = np.asarray(values, dtype="float64")
    arr = arr[np.isfinite(arr)]
    return None if arr.size == 0 else int(np.min(arr))


def _nan_max(values: np.ndarray) -> int | None:
    arr = np.asarray(values, dtype="float64")
    arr = arr[np.isfinite(arr)]
    return None if arr.size == 0 else int(np.max(arr))


def _disturbance_class(hist_years: float | None) -> str:
    """历史裸地年数 → 新近扰动/历史持续迹地软分类（不参与硬过滤）。"""
    if hist_years is None:
        return "unknown_missing_band"
    if hist_years >= 2:
        return "historical_persistent"
    if hist_years <= 0:
        return "new_recent"
    return "recent_intermittent"


def _round(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(float(value), digits)


def _stable_spatial_id(aoi: str, centroid) -> tuple[str, str]:
    """50 m 量化质心 -> SHA-1 前 8 位；跨批次重排连通域序号也不漂移。"""
    x_bin = int(round(float(centroid.x) / 50.0))
    y_bin = int(round(float(centroid.y) / 50.0))
    key = f"{aoi}|{x_bin}|{y_bin}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
    return f"GEE-L-{aoi}-{digest}", f"{x_bin}:{y_bin}"


def convert_raster(path: Path, *, out_dir: Path, observed_at: str,
                   aoi_name: str | None = None,
                   window: dict | None = None) -> dict:
    import rasterio
    from rasterio import features
    from rasterio.warp import transform as warp_transform
    from scipy import ndimage as ndi
    from shapely.geometry import mapping, shape

    with rasterio.open(path) as ds:
        if ds.count < len(LEGACY_BANDS):
            raise ValueError(f"{path} 只有 {ds.count} 个波段，至少需要 {len(LEGACY_BANDS)}")
        data = ds.read().astype("float64")
        transform = ds.transform
        crs = ds.crs
        band_index = _band_index(tuple(ds.descriptions), LEGACY_BANDS)

    def band(name: str) -> np.ndarray | None:
        position = band_index.get(name)
        return None if position is None else data[position]

    alarm, span, r_bsi, d_ndvi, bsi, ndvi, mndwi, ndti, iron = (
        data[band_index[name]] for name in LEGACY_BANDS)
    valid_dates = band("valid_dates_count")
    baseline_ndvi = band("baseline_ndvi")
    hist_bare = band("hist_bare_years")
    first_bare = band("first_bare_year")
    base_water = band("base_water_frac")
    valid = (
        np.isfinite(alarm) & np.isfinite(span) & np.isfinite(r_bsi)
        & np.isfinite(d_ndvi) & np.isfinite(bsi) & np.isfinite(mndwi)
    )
    mask = (
        valid
        & (alarm >= ALARM_MIN)
        & (span >= SPAN_MIN)
        & (r_bsi >= R_BSI_MIN)
        & (d_ndvi <= D_NDVI_MAX)
        & (bsi >= BSI_MIN)
        & (mndwi <= MNDWI_MAX)
    )
    if valid_dates is not None:
        # v4：90 天窗内有效陆地观测不足的像元不进入候选，杜绝退水异常单景。
        mask = mask & np.isfinite(valid_dates) & (
            valid_dates >= MIN_VALID_LAND_SCENES)
    if base_water is not None:
        # v4：2022–2024 基线水体频率超限的像元直接屏蔽。
        mask = mask & np.isfinite(base_water) & (
            base_water < BASE_WATER_FRAC_MAX)
    if not mask.any():
        return {"path": str(path), "candidates": 0, "skipped": "无满足阈值像元"}

    # 闭运算只作为审计对照：默认不参与最终几何（见 config 的 closing_kernel）。
    closed_mask = mask
    if CLOSING_KERNEL:
        closed_mask = ndi.binary_closing(
            mask, structure=np.ones(tuple(CLOSING_KERNEL), dtype=bool), iterations=1)

    lab, n = ndi.label(closed_mask, structure=np.ones((3, 3), dtype=int))
    if n == 0:
        return {"path": str(path), "candidates": 0, "skipped": "无连通域"}
    counts = np.bincount(lab.ravel(), minlength=n + 1)
    px_area = abs(float(transform.a) * float(transform.e))
    if abs(px_area - float(THR["pixel_size_m"]) ** 2) > 1e-6:
        print(f"[warn] {path.name} 像元面积 {px_area:.1f} m² 与配置 "
              f"{THR['pixel_size_m']} m 不一致", file=sys.stderr)
    aoi = _aoi_from_name(path) if aoi_name is None else aoi_name
    win = {
        "target_start": THR["target_start"],
        "target_end": None,
        "window_days": THR.get("window_days"),
        "window_mode": THR.get("target_start_mode"),
        "baseline_start": THR["baseline_start"],
        "baseline_end": THR["baseline_end"],
        **(window or {}),
    }
    # 无 manifest 时按滚动口径回推窗口；有 manifest 一律以导出记录为准。
    if not win.get("target_end") and win.get("window_mode") == "rolling":
        win["target_start"] = (
            date.fromisoformat(observed_at)
            - timedelta(days=int(win["window_days"]))).isoformat()
    features_out: list[dict] = []
    audit: list[dict] = []
    idx = 0
    for cid in range(1, n + 1):
        if counts[cid] < MIN_PIXELS:
            continue
        area_m2 = float(counts[cid]) * px_area
        if area_m2 < MIN_AREA_M2:
            continue
        comp = lab == cid
        # 闭运算前后对照：同一连通域在原始掩膜里的像元数（可能更少/更碎）。
        raw_pixels = int((mask & comp).sum())
        gj = None
        for geom_json, _val in features.shapes(
                comp.astype("uint8"), mask=comp, transform=transform, connectivity=8):
            geom = shape(geom_json)
            if geom.is_empty:
                continue
            if not geom.is_valid:
                # 8 邻域连通域在斜角相接处会产生自相交环；先修复再写出。
                geom = geom.buffer(0)
                if geom.is_empty or geom.geom_type not in ("Polygon", "MultiPolygon"):
                    continue
            gj = geom
            break
        if gj is None:
            continue
        centroid = gj.centroid
        try:
            xs, ys = warp_transform(crs, "EPSG:4326", [centroid.x], [centroid.y])
            lon, lat = round(xs[0], 6), round(ys[0], 6)
        except Exception:
            lon = lat = None
        idx += 1
        valid_mean = _nan_mean(valid_dates[comp]) if valid_dates is not None else None
        valid_median = _nan_median(valid_dates[comp]) if valid_dates is not None else None
        valid_min = _nan_min(valid_dates[comp]) if valid_dates is not None else None
        valid_max = (int(np.nanmax(valid_dates[comp]))
                     if valid_dates is not None else None)
        # B6：区域有效观测占比 = 斑块内平均有效景数 / 窗口内目标景总数。
        # 分母来自 target_scene_count 波段（导出时写入），不能移用整景云量。
        scene_count_band = band("target_scene_count")
        scene_count = (_nan_median(scene_count_band[comp])
                       if scene_count_band is not None else None)
        valid_frac = None
        if valid_mean is not None and scene_count is not None and scene_count > 0:
            valid_frac = round(float(valid_mean) / float(scene_count), 4)
        valid_frac_status = "ok"
        valid_frac_reason = None
        if valid_dates is None:
            valid_frac_status = "missing_valid_dates_band_legacy_export"
            valid_frac_reason = "旧版导出无 valid_dates_count 波段，无法计算有效观测占比"
        elif scene_count_band is None:
            valid_frac_status = "missing_target_scene_count_band"
            valid_frac_reason = ("导出无 target_scene_count 波段，缺少目标景总数分母；"
                                 "不得改用整景云量代替")
        elif not scene_count or scene_count <= 0:
            valid_frac_status = "invalid_target_scene_count"
            valid_frac_reason = f"target_scene_count 非法 {scene_count!r}"
        alarm_max = int(np.nanmax(alarm[comp]))
        hist_median = (_nan_median(hist_bare[comp])
                       if hist_bare is not None else None)
        hist_max = _nan_max(hist_bare[comp]) if hist_bare is not None else None
        first_bare_min = (_nan_min(first_bare[comp])
                          if first_bare is not None else None)
        stable_id, spatial_key = _stable_spatial_id(aoi, centroid)
        props = {
            "id": stable_id,
            "legacy_sequential_id": f"GEE-L-{aoi}-{idx:05d}",
            "spatial_key_50m": spatial_key,
            "id_scheme": "spatial_hash_50m_sha1_8",
            "aoi": aoi,
            "aoi_name": aoi,
            "channel": "land",
            "layer": "mine_candidate",
            "layer_reason": ("GEE 统计栅格本地矢量化：跨景持续 + ΔBSI/ΔNDVI + 裸地阈值"
                            f"（r_bsi≥{R_BSI_MIN:g}、BSI≥{BSI_MIN:g}、"
                            f"alarm≥{ALARM_MIN:g} 景、span≥{SPAN_MIN:g} 天）"),
            "area_m2_utm32651": round(area_m2, 1),
            "area_ha": round(area_m2 / 10000.0, 4),
            "area_m2_raw": round(raw_pixels * px_area, 1),
            "area_ha_raw": round(raw_pixels * px_area / 10000.0, 4),
            "area_m2_closed": round(area_m2, 1) if CLOSING_KERNEL else None,
            "closing_gain_m2": (round(area_m2 - raw_pixels * px_area, 1)
                                if CLOSING_KERNEL else 0.0),
            "pixel_count": int(counts[cid]),
            "delta_bsi": _round(_nan_mean(r_bsi[comp])),
            "r_bsi": _round(_nan_mean(r_bsi[comp])),
            "d_ndvi": _round(_nan_mean(d_ndvi[comp])),
            "BSI": _round(_nan_mean(bsi[comp])),
            "NDVI": _round(_nan_mean(ndvi[comp])),
            "MNDWI": _round(_nan_mean(mndwi[comp])),
            "NDTI": _round(_nan_mean(ndti[comp])),
            "IRON": _round(_nan_mean(iron[comp])),
            "baseline_ndvi": (_round(_nan_median(baseline_ndvi[comp]))
                              if baseline_ndvi is not None else None),
            "alarm_scenes": alarm_max,
            "alarm_scenes_median": _round(_nan_median(alarm[comp])),
            "span_days": int(np.nanmax(span[comp])),
            "valid_dates_count": valid_max,
            "valid_dates_count_scope": "patch_max（斑块内单像元最多有效无云景数）",
            "valid_dates_count_mean": _round(valid_mean, 3),
            "valid_dates_count_median": _round(valid_median, 3),
            "valid_dates_count_min": valid_min,
            "valid_frac": valid_frac,
            "valid_frac_status": valid_frac_status,
            "valid_frac_reason": valid_frac_reason,
            "valid_frac_scope": ("区域有效观测占比 = 斑块内平均有效景数 / "
                                 "窗口内目标景总数（target_scene_count）"),
            "valid_frac_denominator": (None if scene_count is None
                                       else round(float(scene_count), 3)),
            "valid_dates_count_status": (
                "ok" if valid_dates is not None else
                "missing_band_legacy_export"),
            "valid_dates_count_note": (
                "取自栅格 valid_dates_count 波段：headline 为斑块内最大值"
                "（= 该斑块有有效观测的景数，恒 >= alarm_scenes），"
                "均值/中位/最小另列；与 alarm_scenes 独立，不再互相赋值。"
                if valid_dates is not None else
                "旧版 9 波段栅格未导出 valid_dates_count 波段：本轮不写数值，"
                "标记缺口；需用带该波段的导出重算后再填。"),
            "min_valid_land_scenes": MIN_VALID_LAND_SCENES,
            "base_water_frac": (_round(_nan_mean(base_water[comp]))
                                if base_water is not None else None),
            "base_water_frac_max": BASE_WATER_FRAC_MAX,
            "base_water_frac_status": (
                "ok" if base_water is not None
                else "missing_band_legacy_export"),
            "base_water_frac_note": (
                "2022–2024 无云像元中 SCL=6 或 MNDWI>0 的占比；"
                f">={BASE_WATER_FRAC_MAX:g} 的像元在 v4 矢量化前已屏蔽。"
                if base_water is not None else
                "旧版导出无 base_water_frac 波段：本轮不做像素级水体频率门控，"
                "仅靠 N06/L2 水体证据兜底。"),
            "hist_bare_years": (_round(hist_median, 3)
                                if hist_median is not None else None),
            "hist_bare_years_max": hist_max,
            "hist_bare_years_scope": "2022–2024 年逐年夏季合成 BSI≥"
                                     f"{THR['history_bsi_min']:g} 的年数（0–3）",
            "first_bare_year": first_bare_min,
            "history_status": ("ok" if hist_bare is not None
                               else "missing_band_legacy_export"),
            "disturbance_class": _disturbance_class(hist_median),
            "disturbance_class_note": (
                "软属性，不参与硬过滤：hist_bare_years>=2 为历史持续迹地，"
                "0 为新近扰动，1 为间断；缺失波段时为 unknown_missing_band。"),
            "observed_at": observed_at,
            "window_start": win.get("target_start"),
            "window_end": win.get("target_end") or observed_at,
            "window_days": win.get("window_days"),
            "window_end_planned": win.get("target_end_planned"),
            "window_end_is_export_boundary": bool(
                win.get("target_end_planned")
                and observed_at < win.get("target_end_planned")),
            "baseline_at": win.get("baseline_start"),
            "baseline_end": win.get("baseline_end"),
            "baseline_mode": "gee_multiyear_same_season_median",
            "threshold_profile": THR["profile"],
            "threshold_config": THR["version"],
            "center_lonlat": [lon, lat] if lon is not None else None,
            "platform": "gee",
            "source": "GEE S2_SR_HARMONIZED + Cloud Score+（raster→vector）",
            "crs_display": "EPSG:4326",
            "crs_analysis": "EPSG:32651",
        }
        features_out.append({
            "type": "Feature",
            "geometry": mapping(gj),
            "properties": props,
        })
        audit.append({
            "id": props["id"],
            "area_ha": props["area_ha"],
            "area_ha_raw": props["area_ha_raw"],
            "pixel_count": props["pixel_count"],
            "raw_pixel_count": raw_pixels,
            "alarm_scenes": alarm_max,
            "valid_dates_count": valid_max,
            "valid_dates_count_mean": _round(valid_mean, 3),
            "hist_bare_years": props["hist_bare_years"],
            "first_bare_year": first_bare_min,
            "disturbance_class": props["disturbance_class"],
            "base_water_frac": props["base_water_frac"],
        })
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"candidates_land_{aoi}.geojson"
    out_path.write_text(json.dumps({
        "type": "FeatureCollection",
        "name": f"candidates_land_{aoi}",
        "features": features_out,
    }, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    total_ha = round(sum(item["area_ha"] for item in audit), 4)
    raw_ha = round(sum(item["area_ha_raw"] for item in audit), 4)
    max_item = max(audit, key=lambda item: item["area_ha"], default=None)
    return {
        "path": str(path),
        "out": str(out_path),
        "candidates": len(features_out),
        "aoi": aoi,
        "total_ha": total_ha,
        "total_ha_raw": raw_ha,
        "closing_enabled": bool(CLOSING_KERNEL),
        "max_patch": max_item,
        "valid_dates_band": valid_dates is not None,
        "history_bands": hist_bare is not None and first_bare is not None,
        "audit": audit,
    }


def _feature_center(feature: dict) -> tuple[float, float] | None:
    from shapely.geometry import shape

    center = (feature.get("properties") or {}).get("center_lonlat")
    if center and len(center) >= 2:
        return float(center[0]), float(center[1])
    geometry = feature.get("geometry")
    if not geometry:
        return None
    point = shape(geometry).centroid
    return float(point.x), float(point.y)


def _default_legacy_geojson() -> Path | None:
    candidates = [
        ROOT / "outputs" / "方案2_陆地重算_20261206" / "candidates_land_before_degrade.geojson",
        ROOT / "outputs" / "方案2_陆地重算_20261206" / "candidates_land_marked_degraded.geojson",
    ]
    for path in candidates:
        if path.is_file():
            return path
    try:
        from app import yantai_layers

        entry = yantai_layers.active_entry("L1_optical_change")
        if entry:
            path = Path(entry["directory"]) / "candidates_land.geojson"
            if path.is_file():
                return path
    except Exception:
        pass
    return None


def build_id_migration_map(out_dir: Path, legacy_path: Path,
                           *, radius_m: float = 300.0) -> dict:
    """按质心距离把新稳定 ID 映射到旧序号 ID；>radius 标记 shifted_unmatched。"""
    from pyproj import Transformer

    new_features: list[dict] = []
    for path in sorted(out_dir.glob("candidates_land_*.geojson")):
        if "before_degrade" in path.name or "marked" in path.name:
            continue
        new_features.extend(
            json.loads(path.read_text(encoding="utf-8")).get("features") or [])
    old_features = json.loads(
        legacy_path.read_text(encoding="utf-8-sig")).get("features") or []
    to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True).transform

    def _utm(feature: dict):
        center = _feature_center(feature)
        return None if center is None else to_utm(center[0], center[1])

    new_items = [(f, (f.get("properties") or {}).get("id"), _utm(f))
                 for f in new_features]
    old_items = [(f, (f.get("properties") or {}).get("id"), _utm(f))
                 for f in old_features]
    mappings = []
    unmatched_new = []
    for feature, new_id, new_xy in new_items:
        if new_xy is None:
            unmatched_new.append({"new_id": new_id, "reason": "missing_centroid"})
            continue
        best = None
        for old_feature, old_id, old_xy in old_items:
            if old_xy is None:
                continue
            distance = float(np.hypot(new_xy[0] - old_xy[0], new_xy[1] - old_xy[1]))
            if best is None or distance < best[0]:
                best = (distance, old_id, old_feature)
        if best is None:
            unmatched_new.append({"new_id": new_id, "reason": "no_legacy_features"})
            continue
        distance, old_id, old_feature = best
        entry = {
            "new_id": new_id,
            "legacy_id": old_id,
            "legacy_sequential_id": (feature.get("properties") or {}).get(
                "legacy_sequential_id"),
            "distance_m": round(distance, 2),
            "new_center_lonlat": (feature.get("properties") or {}).get("center_lonlat"),
            "legacy_center_lonlat": (old_feature.get("properties") or {}).get("center_lonlat"),
        }
        if distance <= radius_m:
            mappings.append(entry)
        else:
            entry["reason"] = f"centroid_shift_over_{int(radius_m)}m"
            unmatched_new.append(entry)
    mapped_old = {item["legacy_id"] for item in mappings}
    shifted_legacy = []
    for _feature, old_id, old_xy in old_items:
        if old_id in mapped_old:
            continue
        nearest = None
        if old_xy is not None:
            for _new_feature, new_id, new_xy in new_items:
                if new_xy is None:
                    continue
                distance = float(np.hypot(new_xy[0] - old_xy[0],
                                          new_xy[1] - old_xy[1]))
                if nearest is None or distance < nearest[0]:
                    nearest = (distance, new_id)
        shifted_legacy.append({
            "legacy_id": old_id,
            "nearest_new_id": nearest[1] if nearest else None,
            "distance_m": round(nearest[0], 2) if nearest else None,
            "reason": "shifted_unmatched",
        })
    labels_path = ROOT / "data" / "yantai_samples" / "verified_labels.csv"
    labeled_ids = set()
    if labels_path.is_file():
        import csv

        with labels_path.open("r", encoding="utf-8-sig", newline="") as fh:
            labeled_ids = {row.get("event_id") for row in csv.DictReader(fh)}
    legacy_ids = {old_id for _f, old_id, _xy in old_items}
    report = {
        "generated_at": date.today().isoformat(),
        "legacy_geojson": str(legacy_path),
        "match_radius_m": radius_m,
        "new_candidates": len(new_features),
        "legacy_candidates": len(old_features),
        "mapped": len(mappings),
        "shifted_unmatched": len(unmatched_new),
        "mappings": sorted(mappings, key=lambda item: item["distance_m"]),
        "unmatched_new": unmatched_new,
        "shifted_legacy": shifted_legacy,
        "label_impact": {
            "labeled_legacy_ids": sorted(legacy_ids & labeled_ids),
            "labeled_ids_without_mapping": sorted(
                (legacy_ids & labeled_ids) - mapped_old),
        },
    }
    (out_dir / "id_migration_map.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GEE 陆地统计栅格 → L1 候选 GeoJSON")
    parser.add_argument("--src", type=Path, required=True,
                        help="含 *_land_raster_*.tif 的目录")
    parser.add_argument("--out", type=Path, default=None,
                        help="输出目录；默认与 src 相同")
    parser.add_argument("--observed-at", default=None,
                        help="观测日期；默认读 manifest_gee.geojson 的 target_end")
    parser.add_argument("--aoi", default=None, help="只处理指定 AOI")
    parser.add_argument("--audit-out", type=Path, default=None,
                        help="汇总审计 JSON（闭运算前后面积、单斑最大）输出路径")
    parser.add_argument("--legacy-geojson", type=Path, default=None,
                        help="旧候选 GeoJSON：生成 id_migration_map.json 用；缺省自动查找旧 29 条备份")
    args = parser.parse_args(argv)

    if not args.src.is_dir():
        print(f"目录不存在：{args.src}", file=sys.stderr)
        return 2
    window = _load_manifest_window(args.src)
    observed_at, planned_end = _resolve_observed_at(args.src, args.observed_at)
    if planned_end:
        window["target_end_planned"] = planned_end
        window["target_end"] = observed_at
    rasters = sorted(args.src.glob("*land_raster_*.tif"))
    if args.aoi:
        rasters = [p for p in rasters if args.aoi in p.stem]
    if not rasters:
        print(f"{args.src} 下没有 *land_raster_*.tif", file=sys.stderr)
        return 2
    out_dir = args.out or args.src
    results = []
    for path in rasters:
        try:
            result = convert_raster(path, out_dir=out_dir,
                                    observed_at=observed_at, window=window)
            results.append(result)
            print(json.dumps({key: result[key] for key in
                              ("path", "out", "candidates", "aoi", "total_ha",
                               "total_ha_raw", "max_patch") if key in result},
                             ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"path": str(path), "error": str(exc)},
                             ensure_ascii=False), file=sys.stderr)
            results.append({"path": str(path), "error": str(exc)})
    total = sum(r.get("candidates", 0) for r in results)
    if args.audit_out:
        args.audit_out.parent.mkdir(parents=True, exist_ok=True)
        args.audit_out.write_text(json.dumps({
            "generated_at": date.today().isoformat(),
            "threshold_profile": THR["profile"],
            "threshold_config": THR["version"],
            "observed_at": observed_at,
            "window": window,
            "closing_enabled": bool(CLOSING_KERNEL),
            "min_pixels": MIN_PIXELS,
            "min_area_m2": MIN_AREA_M2,
            "results": results,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    legacy_path = args.legacy_geojson or _default_legacy_geojson()
    if legacy_path and Path(legacy_path).is_file():
        migration = build_id_migration_map(out_dir, Path(legacy_path))
        print(json.dumps({
            "id_migration": {
                "legacy": str(legacy_path),
                "mapped": migration["mapped"],
                "shifted_unmatched": migration["shifted_unmatched"],
                "labeled_ids_without_mapping":
                    migration["label_impact"]["labeled_ids_without_mapping"],
            }
        }, ensure_ascii=False))
    print(f"完成：{len(results)} 个栅格，共 {total} 个陆地候选 → {out_dir}")
    return 0 if total > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())