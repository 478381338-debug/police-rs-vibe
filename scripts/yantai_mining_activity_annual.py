"""年度合成检测：白色采石场扩边与 2026 持续活动（albedo + NDVI）。

输入 `scripts/gee/export_mining_activity_2025_2026.py` 导出的年度 GeoTIFF
（B2,B3,B4,B8,B11,B12，20 m，EPSG:32651）。

判据（针对白色/浅色露天采石场，BSI 近 0 不适用）：
  采石面 = albedo≥0.22 且 NDVI≤0.20；
  核区   = 2022–2024 中至少 2 年采石面；
  扩边   = 2025（或 2026）采石面 相对 2024 新增，且位于核区 300 m 内；
  成图   = 连通域 ≥0.5 ha，坡度≥5° 或 |TPI|≥1.2 m。

输出候选 + summary，不直接发布。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_mining_activity_annual.py --aoi mining_belt
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

import numpy as np
import yaml
from affine import Affine
from rasterio.features import shapes as raster_shapes
from rasterio.warp import transform as warp_transform
from rasterio.warp import transform_bounds
from scipy import ndimage
from shapely.geometry import shape as shp_shape

ROOT = Path(__file__).resolve().parents[1]
GEE_DIR = ROOT / "data" / "yantai_gee" / "mining_activity"
SLOPE_TPI = ROOT / "data" / "yantai_layers" / "static_merged" / "dem_slope_tpi_utm32651.tif"
OUT_DIR = ROOT / "data" / "yantai_2025_v2"

ALBEDO_MIN = 0.22
NDVI_MAX = 0.20
CORE_BUFFER_M = 300
MIN_AREA_HA = 0.5
SLOPE_MIN_DEG = 5.0
TPI_MIN_ABS = 1.2
PIXEL_M = 20.0


def _load_year(year: int, aoi: str) -> dict | None:
    import rasterio

    path = GEE_DIR / f"{aoi}_{year}.tif"
    if not path.is_file():
        return None
    with rasterio.open(path) as src:
        arr = src.read().astype("float32") / 10000.0
        transform = src.transform
        crs = src.crs
    arr[arr <= 0] = np.nan
    blue, green, red, nir, swir1 = arr[0], arr[1], arr[2], arr[3], arr[4]
    with np.errstate(all="ignore"):
        albedo = (blue + green + red + nir) / 4.0
        ndvi = (nir - red) / (nir + red)
    return {"albedo": albedo, "ndvi": ndvi, "transform": transform, "crs": crs,
            "shape": albedo.shape}


def _quarry(year: dict) -> np.ndarray:
    with np.errstate(all="ignore"):
        mask = (year["albedo"] >= ALBEDO_MIN) & (year["ndvi"] <= NDVI_MAX)
    return np.nan_to_num(mask, nan=False).astype(bool)


def _read_terrain(transform: Affine, shape_: tuple[int, int]) -> tuple[np.ndarray, np.ndarray]:
    import rasterio
    from rasterio.warp import reproject, Resampling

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
    for band, dest in ((0, slope), (1, tpi)):
        reproject(source=data[band], destination=dest,
                  src_transform=win_transform, src_crs="EPSG:32651",
                  dst_transform=transform, dst_crs="EPSG:32651",
                  src_nodata=np.nan, dst_nodata=np.nan,
                  resampling=Resampling.bilinear)
    return slope, tpi


def _pixel_lonlat(transform: Affine, row: float, col: float) -> list[float]:
    x, y = transform * (col + 0.5, row + 0.5)
    lon, lat = warp_transform("EPSG:32651", "EPSG:4326", [x], [y])
    return [round(lon[0], 6), round(lat[0], 6)]


def _cluster(features: list[dict], eps_m: float = 250.0) -> list[dict]:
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

    def dist(a: dict, b: dict) -> float:
        lon1, lat1 = a["properties"]["centroid_lonlat"]
        lon2, lat2 = b["properties"]["centroid_lonlat"]
        dx = (lon2 - lon1) * 111320 * np.cos(np.radians((lat1 + lat2) / 2))
        dy = (lat2 - lat1) * 110540
        return float(np.hypot(dx, dy))

    for i in range(len(features)):
        for j in range(i + 1, len(features)):
            if dist(features[i], features[j]) <= eps_m:
                union(i, j)

    groups: dict[int, list[dict]] = {}
    for i, feature in enumerate(features):
        groups.setdefault(find(i), []).append(feature)

    merged = []
    for items_ in groups.values():
        if len(items_) == 1:
            merged.append(items_[0])
            continue
        area = sum(f["properties"]["area_ha"] for f in items_)
        geom = unary_union([shp(f["geometry"]).buffer(0.00005) for f in items_]).buffer(-0.00005)
        if geom.is_empty:
            geom = unary_union([shp(f["geometry"]) for f in items_])
        props = dict(items_[0]["properties"])
        for key in ("albedo_2024", "albedo_2025", "albedo_2026",
                    "delta_albedo_2025", "delta_albedo_2026", "delta_ndvi_2025"):
            values = [f["properties"].get(key) for f in items_
                      if f["properties"].get(key) is not None]
            props[key] = round(float(np.mean(values)), 4) if values else None
        slopes = [f["properties"]["slope_deg"] for f in items_
                  if f["properties"].get("slope_deg") is not None]
        tpis = [f["properties"]["tpi_abs_m"] for f in items_
                if f["properties"].get("tpi_abs_m") is not None]
        firsts = sorted(f["properties"]["first_alarm"] for f in items_
                        if f["properties"].get("first_alarm"))
        props.update({
            "area_ha": round(area, 2),
            "slope_deg": round(float(np.mean(slopes)), 2) if slopes else None,
            "tpi_abs_m": round(float(np.mean(tpis)), 2) if tpis else None,
            "first_alarm": firsts[0] if firsts else None,
            "change_period": (f"{firsts[0]} → 2026-09-30" if firsts
                              else "2024-08 → 2026-08"),
            "merged_patches": len(items_),
        })
        merged.append({"type": "Feature",
                       "geometry": json.loads(json.dumps(geom.__geo_interface__)),
                       "properties": props})
    merged.sort(key=lambda f: -f["properties"]["area_ha"])
    for i, feature in enumerate(merged, start=1):
        feature["properties"]["event_id"] = (
            f"{feature['properties']['aoi'].upper().replace('_', '-')}-ANN-{i:02d}")
    return merged


def detect(aoi: str, out_path: Path) -> dict:
    years = {year: _load_year(year, aoi) for year in (2022, 2023, 2024, 2025, 2026)}
    missing = [str(y) for y, v in years.items() if v is None]
    if missing:
        raise SystemExit(f"缺少年度合成：{missing}")
    shape_ = years[2025]["shape"]
    transform = years[2025]["transform"]

    masks = {year: _quarry(data) for year, data in years.items()}
    core_years = masks[2022].astype("uint8") + masks[2023] + masks[2024]
    core = core_years >= 2
    buffer_px = max(1, int(CORE_BUFFER_M / PIXEL_M))
    near_core = ndimage.binary_dilation(core, iterations=buffer_px)

    expansion = (masks[2025] | masks[2026]) & ~masks[2024] & near_core
    labels, count = ndimage.label(expansion, structure=np.ones((3, 3)))
    slope, tpi = _read_terrain(transform, shape_)
    min_px = int(np.ceil(MIN_AREA_HA * 10000 / (PIXEL_M * PIXEL_M)))

    def _mean(arr: np.ndarray, patch: np.ndarray) -> float | None:
        values = arr[patch]
        finite = values[np.isfinite(values)]
        return round(float(finite.mean()), 4) if finite.size else None

    features, dropped = [], {"area": 0, "terrain": 0}
    seq = 0
    for label in range(1, count + 1):
        patch = labels == label
        if patch.sum() < min_px:
            dropped["area"] += 1
            continue
        mean_slope = _mean(slope, patch)
        mean_tpi = _mean(np.abs(tpi), patch)
        if mean_slope is not None and mean_tpi is not None:
            if mean_slope < SLOPE_MIN_DEG and mean_tpi < TPI_MIN_ABS:
                dropped["terrain"] += 1
                continue
        area_ha = round(float(patch.sum()) * PIXEL_M * PIXEL_M / 10000, 2)
        rows, cols = np.where(patch)
        center = _pixel_lonlat(transform, rows.mean(), cols.mean())
        poly4326, xs, ys = [], [], []
        for geom, value in raster_shapes(patch.astype("uint8"), mask=patch,
                                         transform=transform):
            if int(value) != 1:
                continue
            poly = shp_shape(geom)
            xs.extend([poly.bounds[0], poly.bounds[2]])
            ys.extend([poly.bounds[1], poly.bounds[3]])
            coords = list(poly.exterior.coords)
            lon, lat = warp_transform("EPSG:32651", "EPSG:4326",
                                      [c[0] for c in coords], [c[1] for c in coords])
            poly4326.append([[round(a, 6), round(b, 6)] for a, b in zip(lon, lat)])
        if not poly4326:
            continue
        lons, lats = warp_transform("EPSG:32651", "EPSG:4326",
                                    [min(xs), max(xs)], [min(ys), max(ys)])
        seq += 1
        alb25 = _mean(years[2025]["albedo"], patch)
        alb26 = _mean(years[2026]["albedo"], patch)
        alb24 = _mean(years[2024]["albedo"], patch)
        ndvi25 = _mean(years[2025]["ndvi"], patch)
        ndvi24 = _mean(years[2024]["ndvi"], patch)
        first = "2026-05" if (masks[2026][patch].mean() > masks[2025][patch].mean()) else "2025-05"
        features.append({
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [poly4326[0]]},
            "properties": {
                "event_id": f"{aoi.upper().replace('_', '-')}-ANN-{seq:02d}",
                "aoi": aoi,
                "scene_type": "S1_expand",
                "area_ha": area_ha,
                "albedo_2024": alb24,
                "albedo_2025": alb25,
                "albedo_2026": alb26,
                "delta_albedo_2025": (round(alb25 - alb24, 4)
                                      if alb25 is not None and alb24 is not None else None),
                "delta_albedo_2026": (round(alb26 - alb24, 4)
                                      if alb26 is not None and alb24 is not None else None),
                "delta_ndvi_2025": (round(ndvi25 - ndvi24, 4)
                                    if ndvi25 is not None and ndvi24 is not None else None),
                "ndvi_2025": ndvi25,
                "persistent_2026": bool(masks[2026][patch].mean() >= 0.5),
                "slope_deg": mean_slope,
                "tpi_abs_m": mean_tpi,
                "hist_bare_years": int(core_years[patch].max()),
                "first_alarm": first,
                "change_period": f"{first} → 2026-09-30",
                "centroid_lonlat": center,
                "bbox_wgs84": [round(min(lons), 6), round(min(lats), 6),
                               round(max(lons), 6), round(max(lats), 6)],
                "activity_status": "待核（年度合成检出采石面扩边）",
                "source": "Sentinel-2 年度夏季合成（albedo/NDVI）",
                "detection": "亮度+低NDVI 采石面扩边（2025/2026 对比 2024）",
            },
        })

    features = _cluster(features)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps({"type": "FeatureCollection",
                                    "name": out_path.stem,
                                    "features": features},
                                   ensure_ascii=False, indent=1), encoding="utf-8")
    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "aoi": aoi, "grid": list(shape_[::-1]),
        "thresholds": {"albedo_min": ALBEDO_MIN, "ndvi_max": NDVI_MAX,
                       "min_area_ha": MIN_AREA_HA, "slope_deg": SLOPE_MIN_DEG,
                       "tpi_abs_m": TPI_MIN_ABS},
        "pixels": {"core": int(core.sum()), "quarry_2024": int(masks[2024].sum()),
                   "quarry_2025": int(masks[2025].sum()),
                   "quarry_2026": int(masks[2026].sum()),
                   "expansion": int(expansion.sum())},
        "events": len(features),
        "persistent_2026": sum(1 for f in features
                               if f["properties"].get("persistent_2026")),
        "dropped": dropped,
        "out": str(out_path.relative_to(ROOT)),
    }
    out_path.with_suffix(".summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--aoi", default="mining_belt")
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    out = (Path(args.out) if args.out else
           OUT_DIR / f"mining_activity_annual_{args.aoi}.geojson")
    print(json.dumps(detect(args.aoi, out), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()