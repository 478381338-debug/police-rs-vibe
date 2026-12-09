"""S7 历史/废弃矿山复采检测（本地年度合成，无需外网）。

判据：
  2022 年为采石面（albedo≥0.22、NDVI≤0.20）；
  2023–2024 已返绿/复垦（两年都不满足采石面）；
  2025 或 2026 重新成为采石面，且位于 2022 采石面 200 m 内；
  连通域 ≥0.5 ha，坡度≥5° 或 |TPI|≥1.2 m；
  排除农田：Dynamic World crops 概率（本地静态层）均值 ≥0.45 的图斑。

输出 `data/yantai_2025_v2/mining_remining_annual_<aoi>.geojson`。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_mining_remining_annual.py --aoi mining_belt
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

import numpy as np
import rasterio
from affine import Affine
from rasterio.features import shapes as raster_shapes
from rasterio.warp import transform as warp_transform
from scipy import ndimage
from shapely.geometry import shape as shp_shape

ROOT = Path(__file__).resolve().parents[1]
GEE_DIR = ROOT / "data" / "yantai_gee" / "mining_activity"
STATIC = ROOT / "data" / "yantai_layers" / "static_merged"
OUT_DIR = ROOT / "data" / "yantai_2025_v2"

ALBEDO_MIN = 0.22
NDVI_MAX = 0.20
RECOVER_DIST_M = 200
MIN_AREA_HA = 0.5
MAX_CROPS = 0.45
SLOPE_MIN_DEG = 5.0
TPI_MIN_ABS = 1.2
PIXEL_M = 20.0


def _load_year(year: int, aoi: str):
    path = GEE_DIR / f"{aoi}_{year}.tif"
    if not path.is_file():
        return None
    with rasterio.open(path) as src:
        arr = src.read().astype("float32") / 10000.0
        transform, crs = src.transform, src.crs
    arr[arr <= 0] = np.nan
    blue, green, red, nir = arr[0], arr[1], arr[2], arr[3]
    with np.errstate(all="ignore"):
        albedo = (blue + green + red + nir) / 4.0
        ndvi = (nir - red) / (nir + red)
    return {"albedo": albedo, "ndvi": ndvi, "transform": transform,
            "crs": crs, "shape": albedo.shape}


def _quarry(year) -> np.ndarray:
    with np.errstate(all="ignore"):
        mask = (year["albedo"] >= ALBEDO_MIN) & (year["ndvi"] <= NDVI_MAX)
    return np.nan_to_num(mask, nan=False).astype(bool)


def _read_layer(path: Path, transform, shape_) -> np.ndarray:
    out = np.full(shape_, np.nan, dtype="float32")
    if not path.is_file():
        return out
    from rasterio.warp import Resampling, reproject

    with rasterio.open(path) as src:
        data = src.read(1).astype("float32")
        reproject(source=data, destination=out,
                  src_transform=src.transform, src_crs=src.crs,
                  dst_transform=transform, dst_crs="EPSG:32651",
                  src_nodata=src.nodata, dst_nodata=np.nan,
                  resampling=Resampling.bilinear)
    return out


def _cluster(features: list[dict], eps_m: float = 250.0) -> list[dict]:
    if not features:
        return features
    from shapely.geometry import shape as shp
    from shapely.ops import unary_union

    parent = list(range(len(features)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(features)):
        for j in range(i + 1, len(features)):
            lon1, lat1 = features[i]["properties"]["centroid_lonlat"]
            lon2, lat2 = features[j]["properties"]["centroid_lonlat"]
            dx = (lon2 - lon1) * 111320 * np.cos(np.radians((lat1 + lat2) / 2))
            dy = (lat2 - lat1) * 110540
            if np.hypot(dx, dy) <= eps_m:
                ra, rb = find(i), find(j)
                if ra != rb:
                    parent[rb] = ra
    groups: dict[int, list[dict]] = {}
    for i, feature in enumerate(features):
        groups.setdefault(find(i), []).append(feature)
    merged = []
    for items_ in groups.values():
        if len(items_) == 1:
            merged.append(items_[0])
            continue
        area = sum(f["properties"]["area_ha"] for f in items_)
        geom = unary_union([shp(f["geometry"]) for f in items_])
        props = dict(items_[0]["properties"])
        props.update({"area_ha": round(area, 2), "merged_patches": len(items_)})
        merged.append({"type": "Feature",
                       "geometry": json.loads(json.dumps(geom.__geo_interface__)),
                       "properties": props})
    merged.sort(key=lambda f: -f["properties"]["area_ha"])
    for i, feature in enumerate(merged, start=1):
        feature["properties"]["event_id"] = (
            f"{feature['properties']['aoi'].upper().replace('_', '-')}-S7-{i:02d}")
    return merged


def detect(aoi: str, out_path: Path) -> dict:
    years = {y: _load_year(y, aoi) for y in (2022, 2023, 2024, 2025, 2026)}
    missing = [str(y) for y, v in years.items() if v is None]
    if missing:
        raise SystemExit(f"缺少年度合成：{missing}")
    shape_ = years[2025]["shape"]
    transform = years[2025]["transform"]
    masks = {y: _quarry(v) for y, v in years.items()}

    recovered = (~masks[2023]) & (~masks[2024])
    near_2022 = ndimage.binary_dilation(masks[2022], iterations=10)
    rebare = ((masks[2025] | masks[2026]) & recovered & near_2022)
    labels, count = ndimage.label(rebare, structure=np.ones((3, 3)))

    crops = _read_layer(STATIC / "dw_crops_prob.tif", transform, shape_)
    slope = _read_layer(STATIC / "dem_slope_tpi_utm32651.tif", transform, shape_)
    # slope 文件第 2 波段才是 TPI；单独读
    tpi = np.full(shape_, np.nan, dtype="float32")
    tpi_path = STATIC / "dem_slope_tpi_utm32651.tif"
    if tpi_path.is_file():
        from rasterio.warp import Resampling, reproject

        with rasterio.open(tpi_path) as src:
            data = src.read(2).astype("float32")
            reproject(source=data, destination=tpi,
                      src_transform=src.transform, src_crs=src.crs,
                      dst_transform=transform, dst_crs="EPSG:32651",
                      src_nodata=src.nodata, dst_nodata=np.nan,
                      resampling=Resampling.bilinear)

    min_px = int(np.ceil(MIN_AREA_HA * 10000 / (PIXEL_M * PIXEL_M)))
    features, dropped = [], {"area": 0, "crops": 0, "terrain": 0}
    seq = 0
    for label in range(1, count + 1):
        patch = labels == label
        if patch.sum() < min_px:
            dropped["area"] += 1
            continue
        # 真复采：2022 年该图斑本身就是采石面；否则归 S1 扩边，不重复计。
        if masks[2022][patch].mean() < 0.30:
            dropped.setdefault("not_2022_quarry", 0)
            dropped["not_2022_quarry"] += 1
            continue
        crop_mean = float(np.nanmean(crops[patch])) if np.isfinite(crops[patch]).any() else None
        if crop_mean is not None and crop_mean >= MAX_CROPS:
            dropped["crops"] += 1
            continue
        slope_mean = float(np.nanmean(slope[patch])) if np.isfinite(slope[patch]).any() else None
        tpi_mean = float(np.nanmean(np.abs(tpi[patch]))) if np.isfinite(tpi[patch]).any() else None
        if slope_mean is not None and tpi_mean is not None:
            if slope_mean < SLOPE_MIN_DEG and tpi_mean < TPI_MIN_ABS:
                dropped["terrain"] += 1
                continue
        rows, cols = np.where(patch)
        x, y = transform * (cols.mean() + 0.5, rows.mean() + 0.5)
        lon, lat = warp_transform("EPSG:32651", "EPSG:4326", [x], [y])
        poly = []
        for geom, value in raster_shapes(patch.astype("uint8"), mask=patch,
                                         transform=transform):
            if int(value) != 1:
                continue
            coords = list(shp_shape(geom).exterior.coords)
            glon, glat = warp_transform("EPSG:32651", "EPSG:4326",
                                        [c[0] for c in coords], [c[1] for c in coords])
            poly.append([[round(a, 6), round(b, 6)] for a, b in zip(glon, glat)])
        if not poly:
            continue
        seq += 1
        features.append({
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [poly[0]]},
            "properties": {
                "event_id": f"{aoi.upper().replace('_', '-')}-S7-{seq:02d}",
                "aoi": aoi,
                "scene_type": "S7_remining",
                "area_ha": round(float(patch.sum()) * PIXEL_M * PIXEL_M / 10000, 2),
                "recovered_2023_2024": True,
                "quarry_2022_frac": round(float(masks[2022][patch].mean()), 3),
                "quarry_2025_frac": round(float(masks[2025][patch].mean()), 3),
                "quarry_2026_frac": round(float(masks[2026][patch].mean()), 3),
                "albedo_2024": round(float(np.nanmean(years[2024]["albedo"][patch])), 4),
                "albedo_2025": round(float(np.nanmean(years[2025]["albedo"][patch])), 4),
                "albedo_2026": round(float(np.nanmean(years[2026]["albedo"][patch])), 4),
                "ndvi_2024": round(float(np.nanmean(years[2024]["ndvi"][patch])), 4),
                "ndvi_2026": round(float(np.nanmean(years[2026]["ndvi"][patch])), 4),
                "persistent_2026": bool(masks[2026][patch].mean() >= 0.5),
                "dw_crops": None if crop_mean is None else round(crop_mean, 3),
                "slope_deg": None if slope_mean is None else round(slope_mean, 2),
                "tpi_abs_m": None if tpi_mean is None else round(tpi_mean, 2),
                "first_alarm": "2025-05" if masks[2025][patch].mean() >= 0.3 else "2026-05",
                "change_period": "2024-09 → 2026-09",
                "centroid_lonlat": [round(lon[0], 6), round(lat[0], 6)],
                "activity_status": "待核（老采坑返绿后复采/复挖）",
                "source": "Sentinel-2 年度合成（albedo/NDVI）",
                "detection": "S7 历史采石面 2023–2024 返绿后 2025/2026 复采",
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
        "aoi": aoi, "scene_type": "S7_remining",
        "recovered_pixels": int(recovered.sum()),
        "rebare_pixels": int(rebare.sum()),
        "events": len(features),
        "persistent_2026": sum(1 for f in features
                               if f["properties"].get("persistent_2026")),
        "dropped": dropped,
        "thresholds": {"albedo_min": ALBEDO_MIN, "ndvi_max": NDVI_MAX,
                       "max_crops": MAX_CROPS, "min_area_ha": MIN_AREA_HA},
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
           OUT_DIR / f"mining_remining_annual_{args.aoi}.geojson")
    print(json.dumps(detect(args.aoi, out), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()