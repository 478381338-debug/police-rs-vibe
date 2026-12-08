"""2025 采矿活跃度检测（通道 B：既有矿坑扩边/复采）。

输入：`data/yantai_2025_v2/cache/<aoi>/boa/*.npz` 已缓存的 BSI/NDVI 逐景指数
（与 `scripts/yantai_2025_activity.py` 同一网格，EPSG:32651，20 m）。

逻辑：
  1. 2022–2024 逐夏（6–8 月）裸岩核区：BSI≥0.15 且 NDVI≤0.35，≥2 年；
  2. 2024 / 2025 夏末裸岩掩膜，2025 相对 2024 的扩面落在核区 300 m 缓冲内；
  3. 连通域 ≥0.5 ha，且 ΔBSI≥0.08（新鲜剥离比风化老坑更亮）；
  4. 地形门控：坡度 ≥5° 或 |TPI|≥1.2 m，排除平地工地；
  5. 输出候选 GeoJSON + summary，不直接发布。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_mining_activity_2025_2026.py \
      --aoi mining_belt --out data/yantai_2025_v2/mining_activity_2025.geojson
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path

import numpy as np
from affine import Affine
from rasterio.features import shapes as raster_shapes
from rasterio.warp import transform as warp_transform
from rasterio.warp import transform_bounds
from scipy import ndimage
from shapely.geometry import shape as shp_shape

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "data" / "yantai_2025_v2" / "cache"
SLOPE_TPI = ROOT / "data" / "yantai_layers" / "static_merged" / "dem_slope_tpi_utm32651.tif"

BARE_BSI = 0.15
BARE_NDVI = 0.35
HIST_YEARS_MIN = 2
CORE_BUFFER_M = 300
MIN_AREA_HA = 0.5
MIN_DBSI = 0.08
SLOPE_MIN_DEG = 5.0
TPI_MIN_ABS = 1.2
PIXEL_M = 20.0
DATE_RE = re.compile(r"_(20\d{6})T")


def _grid(bbox: list[float]) -> tuple[Affine, int, int]:
    left, bottom, right, top = transform_bounds(
        "EPSG:4326", "EPSG:32651", *bbox, densify_pts=21)
    W = max(1, int(round((right - left) / PIXEL_M)))
    H = max(1, int(round((top - bottom) / PIXEL_M)))
    return Affine(PIXEL_M, 0.0, left, 0.0, -PIXEL_M, top), H, W


def _load_stack(aoi: str) -> tuple[dict, list[str], list[dict]]:
    files = sorted((CACHE / aoi / "boa").glob("*.npz"))
    if not files:
        raise SystemExit(f"缺少缓存：{CACHE / aoi / 'boa'}")
    scenes: list[dict] = []
    for path in files:
        m = DATE_RE.search(path.name)
        if not m:
            continue
        with np.load(path) as z:
            scenes.append({
                "date": m.group(1),
                "bsi": z["bsi"].astype("float32"),
                "ndvi": z["ndvi"].astype("float32"),
                "valid": z["valid"].astype(bool),
            })
    if not scenes:
        raise SystemExit("缓存中无可解析日期的景")
    stack = {
        key: np.stack([s[key] for s in scenes])
        for key in ("bsi", "ndvi", "valid")
    }
    return stack, [s["date"] for s in scenes], scenes


def _year_composite(stack: dict, dates: list[str], year: str) -> dict | None:
    """夏季中位 + 全年裸岩持续度 + 全年 NDVI 高位。

    采石场全年裸岩、NDVI 峰值低；农田只有收获后裸，NDVI 峰值高。
    """
    summer = [i for i, d in enumerate(dates)
              if d.startswith(year) and 6 <= int(d[4:6]) <= 8]
    if len(summer) < 2:
        return None
    all_idx = [i for i, d in enumerate(dates) if d.startswith(year)]
    valid_s = stack["valid"][summer]
    bsi_s = np.where(valid_s, stack["bsi"][summer], np.nan)
    ndvi_s = np.where(valid_s, stack["ndvi"][summer], np.nan)
    with np.errstate(all="ignore"):
        bsi_med = np.nanmedian(bsi_s, axis=0)
        ndvi_med = np.nanmedian(ndvi_s, axis=0)
    n_valid = valid_s.sum(axis=0)
    valid_a = stack["valid"][all_idx]
    bare_a = ((stack["bsi"][all_idx] >= BARE_BSI)
              & (stack["ndvi"][all_idx] <= BARE_NDVI) & valid_a)
    counts = valid_a.sum(axis=0)
    with np.errstate(all="ignore"):
        bare_frac = np.where(counts > 0, bare_a.sum(axis=0) / counts, 0.0)
        ndvi_p90 = np.nanpercentile(
            np.where(valid_a, stack["ndvi"][all_idx], np.nan), 90, axis=0)
    return {"bsi": bsi_med, "ndvi": ndvi_med, "n": n_valid,
            "bare_frac": bare_frac, "ndvi_p90": ndvi_p90, "n_all": counts}


def _bare(comp: dict | None, min_obs: int = 2) -> np.ndarray:
    if comp is None:
        return np.zeros((0, 0), dtype=bool)
    with np.errstate(all="ignore"):
        mask = ((comp["bsi"] >= BARE_BSI) & (comp["ndvi"] <= BARE_NDVI)
                & (comp["n"] >= min_obs))
    return np.nan_to_num(mask, nan=False).astype(bool)


def _pixel_lonlat(transform: Affine, row: float, col: float) -> list[float]:
    x, y = transform * (col + 0.5, row + 0.5)
    lon, lat = warp_transform("EPSG:32651", "EPSG:4326", [x], [y])
    return [round(lon[0], 6), round(lat[0], 6)]


def _read_terrain(transform: Affine, shape_: tuple[int, int]) -> tuple[np.ndarray, np.ndarray]:
    import rasterio

    H, W = shape_
    slope = np.full((H, W), np.nan, dtype="float32")
    tpi = np.full((H, W), np.nan, dtype="float32")
    if not SLOPE_TPI.is_file():
        return slope, tpi
    x0, y0 = transform * (0, 0)
    x1, y1 = transform * (W, H)
    with rasterio.open(SLOPE_TPI) as src:
        left = max(x0, src.bounds.left)
        right = min(x1, src.bounds.right)
        bottom = max(y1, src.bounds.bottom)
        top = min(y0, src.bounds.top)
        if right <= left or top <= bottom:
            return slope, tpi
        window = rasterio.windows.from_bounds(left, bottom, right, top, src.transform)
        data = src.read([1, 2], window=window)
        win_transform = src.window_transform(window)
    from rasterio.warp import reproject, Resampling

    for band, dest in ((0, slope), (1, tpi)):
        reproject(
            source=data[band], destination=dest,
            src_transform=win_transform, src_crs="EPSG:32651",
            dst_transform=transform, dst_crs="EPSG:32651",
            src_nodata=np.nan, dst_nodata=np.nan,
            resampling=Resampling.bilinear,
        )
    return slope, tpi


def _first_alarm(dates: list[str], stack: dict, patch: np.ndarray) -> str | None:
    for i, date in enumerate(dates):
        if not date.startswith("2025"):
            continue
        with np.errstate(all="ignore"):
            hit = (stack["valid"][i][patch] & (stack["bsi"][i][patch] >= BARE_BSI)
                   & (stack["ndvi"][i][patch] <= BARE_NDVI))
        if hit.size and hit.mean() >= 0.5:
            return f"{date[:4]}-{date[4:6]}-{date[6:]}"
    return None



def _cluster_features(features: list[dict], eps_m: float = 250.0) -> list[dict]:
    """把相邻小图斑并成同一处采场，避免一条矿带碎成几十个事件。"""
    if not features:
        return features
    from shapely.geometry import shape as shp
    from shapely.ops import unary_union

    parent = list(range(len(features)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    def dist_m(a: dict, b: dict) -> float:
        lon1, lat1 = a["properties"]["centroid_lonlat"]
        lon2, lat2 = b["properties"]["centroid_lonlat"]
        dx = (lon2 - lon1) * 111320 * np.cos(np.radians((lat1 + lat2) / 2))
        dy = (lat2 - lat1) * 110540
        return float(np.hypot(dx, dy))

    for i in range(len(features)):
        for j in range(i + 1, len(features)):
            if dist_m(features[i], features[j]) <= eps_m:
                union(i, j)

    groups: dict[int, list[dict]] = {}
    for i, feature in enumerate(features):
        groups.setdefault(find(i), []).append(feature)

    merged: list[dict] = []
    for items_ in groups.values():
        if len(items_) == 1:
            merged.append(items_[0])
            continue
        area = sum(f["properties"]["area_ha"] for f in items_)
        dbsi = sum(f["properties"]["delta_bsi"] * f["properties"]["area_ha"]
                   for f in items_) / max(area, 1e-6)
        dndvi = sum((f["properties"]["delta_ndvi"] or 0) * f["properties"]["area_ha"]
                    for f in items_) / max(area, 1e-6)
        slopes = [f["properties"]["slope_deg"] for f in items_
                  if f["properties"]["slope_deg"] is not None]
        tpis = [f["properties"]["tpi_abs_m"] for f in items_
                if f["properties"]["tpi_abs_m"] is not None]
        firsts = sorted(f["properties"]["first_alarm"] for f in items_
                        if f["properties"]["first_alarm"])
        geom = unary_union([shp(f["geometry"]).buffer(0.00005) for f in items_]).buffer(-0.00005)
        if geom.is_empty:
            geom = unary_union([shp(f["geometry"]) for f in items_])
        base = dict(items_[0]["properties"])
        base.update({
            "area_ha": round(area, 2),
            "delta_bsi": round(dbsi, 4),
            "delta_ndvi": round(dndvi, 4),
            "slope_deg": round(float(np.mean(slopes)), 2) if slopes else None,
            "tpi_abs_m": round(float(np.mean(tpis)), 2) if tpis else None,
            "first_alarm": firsts[0] if firsts else None,
            "change_period": (f"{firsts[0]} → 2025-12-31" if firsts
                              else base.get("change_period")),
            "merged_patches": len(items_),
        })
        merged.append({"type": "Feature",
                       "geometry": json.loads(json.dumps(geom.__geo_interface__)),
                       "properties": base})

    merged.sort(key=lambda f: -f["properties"]["area_ha"])
    for i, feature in enumerate(merged, start=1):
        feature["properties"]["event_id"] = (
            f"{feature['properties']['aoi'].upper().replace('_', '-')}-EXP-{i:02d}")
    return merged


def detect(aoi: str, bbox: list[float], out_path: Path) -> dict:
    stack, dates, _ = _load_stack(aoi)
    transform, H, W = _grid(bbox)
    if stack["bsi"].shape[1:] != (H, W):
        raise SystemExit(f"缓存网格 {stack['bsi'].shape[1:]} 与 AOI 网格 {(H, W)} 不一致")

    comps = {year: _year_composite(stack, dates, year) for year in ("2022", "2023", "2024", "2025")}
    hist_bare = np.zeros((H, W), dtype="uint8")
    for year in ("2022", "2023", "2024"):
        comp = comps[year]
        if comp is None:
            continue
        with np.errstate(all="ignore"):
            year_bare = ((comp["bare_frac"] >= 0.5) & (comp["n_all"] >= 3)
                         & (comp["ndvi_p90"] <= 0.40))
            hist_bare += np.nan_to_num(year_bare, nan=False).astype("uint8")
    core = hist_bare >= HIST_YEARS_MIN

    bare_2024 = _bare(comps["2024"])
    bare_2025 = _bare(comps["2025"])
    with np.errstate(all="ignore"):
        bare_2025 &= np.nan_to_num(comps["2025"]["bare_frac"] >= 0.4, nan=False)
    if bare_2024.shape != (H, W):
        raise SystemExit("2024 夏景不足 2 景，无法建立扩边基线")

    buffer_px = max(1, int(CORE_BUFFER_M / PIXEL_M))
    near_core = ndimage.binary_dilation(core, iterations=buffer_px)
    expansion = bare_2025 & ~bare_2024 & near_core

    labels, count = ndimage.label(expansion, structure=np.ones((3, 3)))
    slope, tpi = _read_terrain(transform, (H, W))
    min_px = int(np.ceil(MIN_AREA_HA * 10000 / (PIXEL_M * PIXEL_M)))

    with np.errstate(all="ignore"):
        d_bsi = np.where(bare_2025, comps["2025"]["bsi"] - comps["2024"]["bsi"], np.nan)
        d_ndvi = comps["2025"]["ndvi"] - comps["2024"]["ndvi"]

    features, dropped = [], {"area": 0, "dbsi": 0, "terrain": 0}
    seq = 0
    for label in range(1, count + 1):
        patch = labels == label
        if patch.sum() < min_px:
            dropped["area"] += 1
            continue
        area_ha = round(float(patch.sum()) * PIXEL_M * PIXEL_M / 10000, 2)
        mean_dbsi = float(np.nanmean(d_bsi[patch]))
        if not np.isfinite(mean_dbsi) or mean_dbsi < MIN_DBSI:
            dropped["dbsi"] += 1
            continue
        mean_slope = float(np.nanmean(slope[patch]))
        mean_tpi = float(np.nanmean(np.abs(tpi[patch])))
        if np.isfinite(mean_slope) and np.isfinite(mean_tpi):
            if mean_slope < SLOPE_MIN_DEG and mean_tpi < TPI_MIN_ABS:
                dropped["terrain"] += 1
                continue
        mean_ndvi_delta = float(np.nanmean(d_ndvi[patch]))
        rows, cols = np.where(patch)
        cy, cx = rows.mean(), cols.mean()
        center = _pixel_lonlat(transform, cy, cx)
        xs, ys = [], []
        for geom, value in raster_shapes(patch.astype("uint8"), mask=patch,
                                         transform=transform):
            if int(value) == 1:
                poly = shp_shape(geom)
                xs.extend([poly.bounds[0], poly.bounds[2]])
                ys.extend([poly.bounds[1], poly.bounds[3]])
        if not xs:
            continue
        lons, lats = warp_transform("EPSG:32651", "EPSG:4326",
                                    [min(xs), max(xs)], [min(ys), max(ys)])
        lon_min, lon_max = min(lons), max(lons)
        lat_min, lat_max = min(lats), max(lats)
        seq += 1
        first = _first_alarm(dates, stack, patch)
        event_id = f"{aoi.upper().replace('_', '-')}-EXP-{seq:02d}"
        poly4326 = []
        for geom, value in raster_shapes(patch.astype("uint8"), mask=patch,
                                         transform=transform):
            if int(value) != 1:
                continue
            coords = list(shp_shape(geom).exterior.coords)
            lon, lat = warp_transform("EPSG:32651", "EPSG:4326",
                                      [c[0] for c in coords], [c[1] for c in coords])
            poly4326.append([[round(a, 6), round(b, 6)] for a, b in zip(lon, lat)])
        features.append({
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [poly4326[0]]},
            "properties": {
                "event_id": event_id,
                "aoi": aoi,
                "scene_type": "S1_expand",
                "area_ha": area_ha,
                "delta_bsi": round(mean_dbsi, 4),
                "delta_ndvi": round(mean_ndvi_delta, 4),
                "slope_deg": round(mean_slope, 2) if np.isfinite(mean_slope) else None,
                "tpi_abs_m": round(mean_tpi, 2) if np.isfinite(mean_tpi) else None,
                "hist_bare_years": int(np.nanmax(hist_bare[patch])),
                "first_alarm": first,
                "change_period": (f"{first} → 2025-12-31" if first
                                  else "2024-08 → 2025-08"),
                "centroid_lonlat": center,
                "bbox_wgs84": [round(lon_min, 6), round(lat_min, 6),
                               round(lon_max, 6), round(lat_max, 6)],
                "activity_status": "待核（2025 裸岩扩面，待高分/现场复核）",
                "source": "Sentinel-2 L2A 缓存栈 · 2024/2025 夏季合成",
                "detection": "通道B 既有矿坑扩边（裸岩扩面 + ΔBSI）",
            },
        })

    features = _cluster_features(features, eps_m=250.0)
    doc = {"type": "FeatureCollection", "name": f"{aoi}_mining_activity_2025",
           "features": features}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "aoi": aoi, "grid": [W, H], "scenes": len(dates),
        "scene_range": [dates[0], dates[-1]],
        "core_pixels": int(core.sum()), "bare_2025_pixels": int(bare_2025.sum()),
        "expansion_pixels": int(expansion.sum()),
        "events": len(features),
        "dropped": dropped,
        "thresholds": {"bare_bsi": BARE_BSI, "bare_ndvi": BARE_NDVI,
                       "min_area_ha": MIN_AREA_HA, "min_dbsi": MIN_DBSI,
                       "slope_deg": SLOPE_MIN_DEG, "tpi_abs_m": TPI_MIN_ABS},
        "out": str(out_path.relative_to(ROOT)),
    }
    summary_path = out_path.with_suffix(".summary.json")
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                            encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--aoi", default="mining_belt")
    parser.add_argument("--bbox", default="")
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    import yaml

    cfg = yaml.safe_load((ROOT / "config_yantai.yaml").read_text(encoding="utf-8"))
    spec = (cfg.get("aois") or {}).get(args.aoi)
    if not spec:
        raise SystemExit(f"config 中没有 aoi：{args.aoi}")
    bbox = ([float(v) for v in args.bbox.split(",")] if args.bbox
            else [float(v) for v in spec["bbox"]])
    out = Path(args.out) if args.out else (
        ROOT / "data" / "yantai_2025_v2" / f"mining_activity_2025_{args.aoi}.geojson")
    summary = detect(args.aoi, bbox, out)
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()