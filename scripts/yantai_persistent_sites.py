"""存量老坑监管轨（track=persistent_site）离线产物。

读取 9 波段谐波参数包，生成持续裸地核心（已剔除建成区/水体/大棚并过
地形门控），按 L4 InSAR / S1 纹理 / 季度 BSI 增量评分，输出独立 GeoJSON。
不与单日 NRT 新增线索混轨。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_persistent_sites.py --aoi mining_belt
  ... --insar-grid data/yantai_layers/L4_sar_insar/<ver>/insar_los_vel_utm32651.tif
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_optional(path: Path | None, shape, what: str):
    if path is None:
        return None
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.warp import reproject

    with rasterio.open(path) as ds:
        data = ds.read(1).astype("float32")
        dst = np.full(shape, np.nan, dtype="float32")
        reproject(source=data, destination=dst,
                  src_transform=ds.transform, src_crs=ds.crs,
                  dst_transform=_GRID[0], dst_crs=_GRID[1],
                  resampling=Resampling.bilinear)
    print(f"[track3] {what}: {path}")
    return dst


_GRID = (None, None)


def main() -> int:
    parser = argparse.ArgumentParser(description="存量老坑监管轨")
    parser.add_argument("--aoi", required=True)
    parser.add_argument("--packs-dir", type=Path,
                        default=ROOT / "data" / "yantai_harmonic")
    parser.add_argument("--out-dir", type=Path,
                        default=ROOT / "data" / "yantai_stage2" / "persistent_sites")
    parser.add_argument("--insar-grid", type=Path, default=None)
    parser.add_argument("--s1-texture-grid", type=Path, default=None)
    parser.add_argument("--min-area-m2", type=float, default=5000.0)
    parser.add_argument("--no-terrain", action="store_true")
    args = parser.parse_args()

    from mining_watch import harmonic_baseline, layer_features, remining_zone
    from mining_watch import persistent_site

    bsi = harmonic_baseline.read_parameter_pack(
        args.packs_dir / f"harmonic_baseline_{args.aoi}_bsi.tif")
    ndvi = harmonic_baseline.read_parameter_pack(
        args.packs_dir / f"harmonic_baseline_{args.aoi}_ndvi.tif")
    global _GRID
    _GRID = (bsi.transform, bsi.crs)
    h, w = bsi.shape
    bbox = layer_features.wgs84_bbox(bsi.transform, w, h) if hasattr(
        layer_features, "wgs84_bbox") else None
    if bbox is None:
        from rasterio.warp import transform_bounds

        bbox = list(transform_bounds(bsi.crs, "EPSG:4326",
                                     *rasterio_bounds(bsi.transform, w, h)))
    slope = layer_features.load_grid(
        "L5_terrain_dem", "dem_slope_tpi_utm32651.tif", bbox, w, h,
        bsi.transform, band=1, resampling="bilinear")
    tpi = layer_features.load_grid(
        "L5_terrain_dem", "dem_slope_tpi_utm32651.tif", bbox, w, h,
        bsi.transform, band=2, resampling="bilinear")
    zone = remining_zone.build_remining_zone(
        bsi, ndvi, slope_deg=slope, tpi=tpi,
        require_terrain=not args.no_terrain,
        pixel_area_m2=abs(float(bsi.transform.a) * float(bsi.transform.e)))

    insar = _load_optional(args.insar_grid, (h, w), "InSAR LOS 速率")
    texture = _load_optional(args.s1_texture_grid, (h, w), "S1 纹理增量")
    bsi_b0 = np.asarray(bsi.beta)[..., 0]
    ndvi_amp2 = np.hypot(np.asarray(ndvi.beta)[..., 4],
                         np.asarray(ndvi.beta)[..., 5])
    sites = persistent_site.detect_persistent_sites(
        zone.persistent_core, bsi.transform, bsi.crs,
        bsi_b0=bsi_b0, ndvi_amp2=ndvi_amp2, bsi_rmad=bsi.resid_mad,
        insar_vel_mm_yr=insar, s1_texture_delta=texture,
        min_area_m2=args.min_area_m2,
        prefix=f"PERSIST-{args.aoi.upper()}")

    from rasterio.warp import transform_geom

    features = []
    for site in sites:
        feature = site.as_feature()
        try:
            feature["geometry"] = transform_geom(
                bsi.crs, "EPSG:4326", feature["geometry"])
        except Exception:
            pass
        features.append(feature)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    target = args.out_dir / f"persistent_site_{args.aoi}.geojson"
    target.write_text(json.dumps({
        "type": "FeatureCollection",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "aoi": args.aoi,
        "zone": zone.diagnostics,
        "features": features,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[track3] {args.aoi}: {len(features)} 个存量矿场 -> {target}")
    return 0


def rasterio_bounds(transform, w: int, h: int):
    from rasterio.transform import array_bounds

    return array_bounds(h, w, transform)


if __name__ == "__main__":
    raise SystemExit(main())