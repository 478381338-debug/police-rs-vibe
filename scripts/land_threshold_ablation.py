"""B2：陆地 BSI / r_bsi 本地单变量阈值消融（不改生产配置）。"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import gee_land_raster_to_candidates as vec  # noqa: E402

OUT = ROOT / "outputs" / "识别算法优化_20261206" / "land_ablation_local.csv"
QUARRIES = ROOT / "data" / "yantai_rs" / "osm_quarries.json"
BSI_GRID = (0.30, 0.25, 0.20, None)
R_BSI_GRID = (0.15, 0.12)
MIN_PIXELS = 12


def _quarry_centers() -> list[tuple[float, float]]:
    data = json.loads(QUARRIES.read_text(encoding="utf-8"))
    out = []
    for item in data.get("elements") or []:
        center = item.get("center") or {}
        if center.get("lon") is not None and center.get("lat") is not None:
            out.append((float(center["lon"]), float(center["lat"])))
    # 已知历史矿点：labeling_queue 中 stratum=known_site_ref 的坐标。
    import csv

    queue = ROOT / "data" / "yantai_samples" / "labeling_queue_60.csv"
    if queue.is_file():
        with queue.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                if str(row.get("stratum") or "") != "known_site_ref":
                    continue
                try:
                    lon = float(row.get("lon"))
                    lat = float(row.get("lat"))
                except (TypeError, ValueError):
                    continue
                if (lon, lat) not in out:
                    out.append((lon, lat))
    return out


def _mask(data: np.ndarray, bsi_min: float | None, r_bsi_min: float) -> np.ndarray:
    alarm, span, r_bsi, d_ndvi, bsi, _ndvi, mndwi = data[:7]
    valid = (np.isfinite(alarm) & np.isfinite(span) & np.isfinite(r_bsi)
             & np.isfinite(d_ndvi) & np.isfinite(bsi) & np.isfinite(mndwi))
    mask = (valid & (alarm >= vec.ALARM_MIN) & (span >= vec.SPAN_MIN)
            & (r_bsi >= r_bsi_min) & (d_ndvi <= vec.D_NDVI_MAX)
            & (mndwi <= vec.MNDWI_MAX))
    if bsi_min is not None:
        mask &= bsi >= bsi_min
    return mask


def _components(mask: np.ndarray, transform) -> list[tuple[int, object]]:
    from scipy import ndimage as ndi
    from shapely.geometry import shape
    from rasterio import features

    lab, n = ndi.label(mask, structure=np.ones((3, 3), dtype=int))
    counts = np.bincount(lab.ravel(), minlength=n + 1)
    out = []
    for cid in range(1, n + 1):
        if counts[cid] < MIN_PIXELS:
            continue
        comp = lab == cid
        geometry = None
        for geom_json, _val in features.shapes(
                comp.astype("uint8"), mask=comp, transform=transform,
                connectivity=8):
            geometry = shape(geom_json)
            break
        if geometry is not None:
            out.append((int(counts[cid]), geometry))
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--src", type=Path,
                        default=ROOT / "data" / "yantai_gee" / "inbox" / "20261203")
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    import rasterio
    from pyproj import Transformer

    quarries = _quarry_centers()
    rows: list[dict] = []
    for bsi_min in BSI_GRID:
        for r_bsi_min in R_BSI_GRID:
            total_patches = 0
            total_ha = 0.0
            max_ha = 0.0
            total_hits = 0
            for path in sorted(args.src.glob("*land_raster_*.tif")):
                with rasterio.open(path) as ds:
                    data = ds.read().astype("float64")
                    transform = ds.transform
                    index = vec._band_index(tuple(ds.descriptions), vec.LEGACY_BANDS)
                ordered = np.stack([data[index[name]] for name in vec.LEGACY_BANDS])
                mask = _mask(ordered, bsi_min, r_bsi_min)
                comps = _components(mask, transform)
                px_area = abs(float(transform.a) * float(transform.e))
                patches = 0
                area_ha = 0.0
                max_patch = 0.0
                hits = 0
                for pixels, geometry in comps:
                    area = pixels * px_area / 10000.0
                    if area < 0.48:
                        continue
                    patches += 1
                    area_ha += area
                    max_patch = max(max_patch, area)
                    # geometry 已是 UTM；质心转回经纬度后与 OSM 采石场比较。
                    x, y = geometry.centroid.x, geometry.centroid.y
                    lon, lat = Transformer.from_crs("EPSG:32651", "EPSG:4326",
                                                    always_xy=True).transform(x, y)
                    if any(
                        (lambda q: ((lon - q[0]) * 111320 * np.cos(np.radians(lat))) ** 2
                         + ((lat - q[1]) * 110540) ** 2)(q) <= 300.0 ** 2
                        for q in quarries
                    ):
                        hits += 1
                rows.append({
                    "bsi_min": "None" if bsi_min is None else f"{bsi_min:.2f}",
                    "r_bsi_min": f"{r_bsi_min:.2f}",
                    "raster": path.name,
                    "patches": patches,
                    "total_ha": round(area_ha, 2),
                    "max_patch_ha": round(max_patch, 2),
                    "known_site_hits": hits,
                })
                total_patches += patches
                total_ha += area_ha
                max_ha = max(max_ha, max_patch)
                total_hits += hits
            rows.append({
                "bsi_min": "None" if bsi_min is None else f"{bsi_min:.2f}",
                "r_bsi_min": f"{r_bsi_min:.2f}",
                "raster": "ALL",
                "patches": total_patches,
                "total_ha": round(total_ha, 2),
                "max_patch_ha": round(max_ha, 2),
                "known_site_hits": total_hits,
            })
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print(f"written: {args.out} ({len(rows)} rows)")
    for row in rows:
        if row["raster"] == "ALL":
            print(row)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())