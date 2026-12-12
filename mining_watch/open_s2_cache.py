"""公开 Sentinel-2 本地缓存的读取、逐像元质控与合成。

Phase 0 的 `scripts/yantai_fetch_open_s2.py` 把每景裁切到 AOI、对齐到
EPSG:32651 20 m 后写成 7 波段 int16 GeoTIFF（反射率 ×10000，SCL 原码）。
本模块只读缓存，不访问网络，保证断网后可完整重算。

波段顺序：blue, green, red, nir, swir16, swir22, scl。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import rasterio

BAND_ORDER = ("blue", "green", "red", "nir", "swir16", "swir22", "scl")
OPTICAL = BAND_ORDER[:-1]
SCALE = 10000.0
NODATA = -32768
# 与执行方案 §Phase1 一致：NoData/饱和/云影/中高云/薄卷云/雪
BAD_SCL = {0, 1, 3, 8, 9, 10, 11}
VALID_SCL = {2, 4, 5, 6, 7} - BAD_SCL


def read_chip(path: str | Path) -> dict[str, Any]:
    """读取单景芯片：光学波段换算回反射率（NaN=无效），SCL 保留整数码。"""
    with rasterio.open(path) as src:
        raw = src.read().astype("float32")
        transform = src.transform
        crs = src.crs
    raw[raw == NODATA] = np.nan
    optical = raw[: len(OPTICAL)] / SCALE
    scl = np.nan_to_num(raw[-1], nan=0.0).astype("int16")
    scl[~np.isin(scl, list(VALID_SCL))] = 0
    return {"bands": dict(zip(OPTICAL, optical)), "scl": scl,
            "transform": transform, "crs": crs,
            "shape": (int(raw.shape[1]), int(raw.shape[2]))}


def indices_of(chip: dict[str, Any]) -> dict[str, np.ndarray]:
    """按统一口径计算 albedo/ndvi/bsi/mndwi 与有效/水体掩膜。

    B2：无效像元（SCL 非植被/裸地/水体/云外类别，或指数分母为 0）在**聚合前**
    就把四项指数置 NaN。旧实现只在多景融合分支置 NaN，单景日会把 SCL 无效
    像元的有限亮度假装成观测；实测 2022-09-08 有 166,931 个、2026-06-24 有
    47,961 个这样的像元。NaN 不等于 0，后续 nanmedian/掩膜统一跳过。
    """
    b = chip["bands"]
    blue, green, red, nir = b["blue"], b["green"], b["red"], b["nir"]
    swir16 = b["swir16"]
    with np.errstate(all="ignore"):
        albedo = (blue + green + red + nir) / 4.0
        ndvi = (nir - red) / (nir + red)
        bsi = ((swir16 + red) - (nir + blue)) / ((swir16 + red) + (nir + blue))
        mndwi = (green - swir16) / (green + swir16)
    valid = np.isin(chip["scl"], list(VALID_SCL))
    valid &= np.isfinite(albedo) & np.isfinite(ndvi) & np.isfinite(bsi)
    water = (chip["scl"] == 6) | (np.nan_to_num(mndwi, nan=0.0) > 0.0)
    out = {}
    for name, arr in (("albedo", albedo), ("ndvi", ndvi),
                      ("bsi", bsi), ("mndwi", mndwi)):
        out[name] = np.where(valid & np.isfinite(arr), arr, np.nan)
    out.update({"valid": valid, "water": water & valid, "scl": chip["scl"]})
    return out


def load_manifest(directory: str | Path, years: Iterable[int] | None = None) -> dict:
    directory = Path(directory)
    paths = sorted(directory.glob("manifest_*.json"))
    if not paths:
        raise FileNotFoundError(f"{directory} 下无 manifest_*.json")
    merged: dict[str, Any] = {}
    scenes: dict[str, dict] = {}
    for path in paths:
        data = json.loads(path.read_text(encoding="utf-8"))
        merged = {k: v for k, v in data.items() if k != "scenes"}
        for scene in data.get("scenes") or []:
            scenes[scene["scene_id"]] = scene
    if years is not None:
        wanted = {int(y) for y in years}
        scenes = {k: v for k, v in scenes.items() if int(v.get("year") or 0) in wanted}
    merged["scenes"] = sorted(scenes.values(),
                              key=lambda s: (s.get("date") or "", s["scene_id"]))
    return merged


def scene_path(manifest_dir: str | Path, scene: dict) -> Path:
    return Path(manifest_dir) / scene["chip"]


def stack_scenes(manifest_dir: str | Path,
                 scenes: list[dict]) -> list[dict[str, Any]]:
    out = []
    for scene in scenes:
        chip = read_chip(scene_path(manifest_dir, scene))
        idx = indices_of(chip)
        idx.update({"scene": scene, "group": scene.get("dup_group")
                    or scene.get("date")})
        out.append(idx)
    return out


def merge_group(items: list[dict[str, Any]]) -> dict[str, Any]:
    """同日跨 UTM 带多景融合：逐像元取首个有效观测（SCL 有效优先）。

    两景都已重投影到同一 32651 网格，等价于“有效像元互补”。B2：
    - 单景也走同一套无效值置 NaN，不再绕过；
    - 同日多景按（有效像元数降序, scene_id 升序）固定顺序，避免输入次序
      改变结果；记录重叠像元、水体判断冲突数与选用来源，冲突单列审计。
    """
    if not items:
        raise ValueError("空观测组")
    items = sorted(items, key=lambda it: (
        -int(np.count_nonzero(it["valid"])), str(it["scene"].get("scene_id") or "")))
    names = ("albedo", "ndvi", "bsi", "mndwi")
    valid = np.array(items[0]["valid"], copy=True)
    out = {name: np.where(valid, np.asarray(items[0][name], dtype="float32"),
                          np.nan) for name in names}
    water = np.array(items[0]["water"], copy=True) & valid
    scl = np.array(items[0]["scl"], copy=True)
    overlap_px = int(valid.sum())
    water_conflicts = 0
    for item in items[1:]:
        fill = item["valid"] & ~valid
        # 两景都有效的像元：若水体判断不一致，单列冲突，仍保留首景判断。
        both = item["valid"] & valid
        if both.any():
            water_conflicts += int((both & (item["water"] != water)).sum())
        for name in names:
            out[name][fill] = item[name][fill]
        water |= item["water"] & fill
        scl[fill] = item["scl"][fill]
        valid |= item["valid"]
    for name in names:
        out[name][~valid] = np.nan
    meta = {"valid": valid, "water": water & valid, "scl": scl,
            "scene": items[0]["scene"], "group": items[0]["group"],
            "scene_ids": [it["scene"]["scene_id"] for it in items],
            "tile_count": len(items)}
    if len(items) > 1:
        meta.update({"overlap_pixels": overlap_px,
                     "water_conflict_pixels": water_conflicts})
    return {**out, **meta}


def daily_observations(manifest_dir: str | Path,
                       scenes: list[dict]) -> list[dict[str, Any]]:
    """按成像日融合成独立观测（同日跨 UTM 带两景按有效像元互补）。

    执行方案 §Phase0.3：同一天覆盖 T50SQG 与 T51STB 时，先对齐到同一
    32651 网格再合成单日观测，避免一次过境被算成两次独立确认。
    """
    groups: dict[str, list[dict]] = {}
    for idx in stack_scenes(manifest_dir, scenes):
        key = str(idx["scene"].get("date") or "")
        groups.setdefault(key, []).append(idx)
    merged = [merge_group(items) for items in groups.values()]
    merged.sort(key=lambda it: str(it["scene"].get("date") or ""))
    return merged


def annual_composite(observations: list[dict[str, Any]],
                     year: int) -> dict[str, Any]:
    """按年做 5–9 月中位合成，并统计有效观测数与水体频率。"""
    subset = [ob for ob in observations
              if int(ob["scene"].get("year") or 0) == year]
    if not subset:
        raise ValueError(f"{year} 年无有效观测")
    shape = subset[0]["albedo"].shape
    names = ("albedo", "ndvi", "bsi", "mndwi")
    stack = {name: np.stack([ob[name] for ob in subset]) for name in names}
    valid = np.stack([ob["valid"] for ob in subset])
    water = np.stack([ob["water"] for ob in subset])
    out = {}
    for name, arr in stack.items():
        out[name] = np.nanmedian(arr, axis=0)
    out["valid_obs_count"] = valid.sum(axis=0).astype("int16")
    with np.errstate(all="ignore"):
        out["water_freq"] = np.where(valid.sum(axis=0) > 0,
                                     water.sum(axis=0) / np.maximum(valid.sum(axis=0), 1),
                                     np.nan)
    out["obs_count"] = len(subset)
    out["scene_ids"] = [ob["scene"]["scene_id"] for ob in subset]
    # 全年都无有效观测的像元记为 NaN
    none = out["valid_obs_count"] == 0
    for name in names:
        out[name][none] = np.nan
    return out


def save_raster(path: str | Path, arrays: dict[str, np.ndarray],
                order: list[str], transform: Any, crs: Any = "EPSG:32651",
                dtype: str = "float32", nodata: float = -9999.0) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = np.stack([arrays[name] for name in order]).astype(dtype)
    if np.issubdtype(np.dtype(dtype), np.floating):
        data = np.where(np.isfinite(data), data, nodata)
    with rasterio.open(
        path, "w", driver="GTiff", height=data.shape[1], width=data.shape[2],
        count=data.shape[0], dtype=dtype, crs=crs, transform=transform,
        nodata=nodata, compress="deflate",
    ) as dst:
        dst.write(data)
        for index, name in enumerate(order, start=1):
            dst.set_band_description(index, name)


def stable_drift(composites: dict[int, dict[str, Any]],
                 baseline_years=(2022, 2023, 2024),
                 monitor_years=(2025, 2026)) -> dict[str, float]:
    """稳定地物反射率漂移：取基线期植被稳定像元，比较前后期中位反射率。"""
    base = [composites[y] for y in baseline_years if y in composites]
    mon = [composites[y] for y in monitor_years if y in composites]
    if not base or not mon:
        return {}
    ndvi = np.nanmedian(np.stack([c["ndvi"] for c in base]), axis=0)
    albedo = np.nanmedian(np.stack([c["albedo"] for c in base]), axis=0)
    stable = (ndvi >= 0.45) & np.isfinite(albedo)
    if int(np.count_nonzero(stable)) < 100:
        # 采石带内稳定植被稀少时退化为全部有效像元，仍只比较“不变地物”中位
        stable = np.isfinite(albedo)
    if not np.any(stable):
        return {}
    drift = {}
    for name in ("albedo", "ndvi", "bsi", "mndwi"):
        before = np.nanmedian(np.concatenate([c[name][stable] for c in base]))
        after = np.nanmedian(np.concatenate([c[name][stable] for c in mon]))
        drift[name] = float(abs(after - before))
    return drift