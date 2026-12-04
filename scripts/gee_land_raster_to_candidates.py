"""把 GEE 导出的陆地候选统计栅格矢量化成本地 L1 候选 GeoJSON。

GEE 端 `reduceToVectors` 在海量碎斑时会触发 batch 内存上限，因此改为
`Export.image.toDrive` 导出 9 波段统计栅格；本脚本负责：
  1) 阈值筛选（跨景持续性 + ΔBSI + ΔNDVI + BSI + 非水体）；
  2) 形态学闭运算 + 连通域最小像元数过滤（去碎斑）；
  3) 按连通域矢量化、面积过滤、统计量汇总；
  4) 输出与 GEE 候选同契约的 `candidates_land_<aoi>.geojson`。

用法：
  .venv\\Scripts\\python.exe scripts/gee_land_raster_to_candidates.py \
      --src data/yantai_gee/inbox/20261203
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BANDS = ["alarm_scenes", "span_days", "r_bsi", "d_ndvi", "BSI",
         "NDVI", "MNDWI", "NDTI", "IRON"]
MIN_AREA_M2 = 3000.0
MIN_PIXELS = 12
ALARM_MIN = 3
SPAN_MIN = 15
R_BSI_MIN = 0.15
D_NDVI_MAX = -0.10
BSI_MIN = 0.30
MNDWI_MAX = 0.0


def _load_manifest_date(src: Path) -> str:
    for name in ("manifest_gee.geojson", "20261203_manifest_gee.geojson"):
        path = src / name
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            props = (data.get("features") or [{}])[0].get("properties") or {}
            value = str(props.get("target_end") or props.get("data_date") or "")
            if len(value) >= 10:
                return value[:10]
        except Exception:
            continue
    return date.today().isoformat()


def _aoi_from_name(path: Path) -> str:
    stem = path.stem
    marker = "land_raster_"
    if marker in stem:
        return stem.split(marker, 1)[1]
    return stem


def convert_raster(path: Path, *, out_dir: Path, observed_at: str,
                   aoi_name: str | None = None) -> dict:
    import rasterio
    from rasterio import features
    from rasterio.warp import transform as warp_transform
    from scipy import ndimage as ndi
    from shapely.geometry import mapping, shape

    with rasterio.open(path) as ds:
        if ds.count < len(BANDS):
            raise ValueError(f"{path} 只有 {ds.count} 个波段，需要 {len(BANDS)}")
        data = ds.read().astype("float64")
        transform = ds.transform
        crs = ds.crs
    alarm, span, r_bsi, d_ndvi, bsi, ndvi, mndwi, ndti, iron = data[:9]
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
    if not mask.any():
        return {"path": str(path), "candidates": 0, "skipped": "无满足阈值像元"}
    mask = ndi.binary_closing(mask, structure=np.ones((3, 3), dtype=bool), iterations=1)
    lab, n = ndi.label(mask, structure=np.ones((3, 3), dtype=int))
    if n == 0:
        return {"path": str(path), "candidates": 0, "skipped": "闭运算后无连通域"}
    counts = np.bincount(lab.ravel(), minlength=n + 1)
    px_area = abs(float(transform.a) * float(transform.e))
    aoi = _aoi_from_name(path) if aoi_name is None else aoi_name
    features_out: list[dict] = []
    idx = 0
    for cid in range(1, n + 1):
        if counts[cid] < MIN_PIXELS:
            continue
        area_m2 = float(counts[cid]) * px_area
        if area_m2 < MIN_AREA_M2:
            continue
        comp = lab == cid
        gj = None
        for geom_json, _val in features.shapes(
                comp.astype("uint8"), mask=comp, transform=transform, connectivity=8):
            geom = shape(geom_json)
            if geom.is_empty:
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
        props = {
            "id": f"GEE-L-{aoi}-{idx:05d}",
            "aoi": aoi,
            "aoi_name": aoi,
            "channel": "land",
            "layer": "mine_candidate",
            "layer_reason": "GEE 统计栅格本地矢量化：跨景持续 + ΔBSI/ΔNDVI + 裸地阈值",
            "area_m2_utm32651": round(area_m2, 1),
            "area_ha": round(area_m2 / 10000.0, 4),
            "delta_bsi": round(float(np.nanmean(r_bsi[comp])), 4),
            "r_bsi": round(float(np.nanmean(r_bsi[comp])), 4),
            "d_ndvi": round(float(np.nanmean(d_ndvi[comp])), 4),
            "BSI": round(float(np.nanmean(bsi[comp])), 4),
            "NDVI": round(float(np.nanmean(ndvi[comp])), 4),
            "MNDWI": round(float(np.nanmean(mndwi[comp])), 4),
            "NDTI": round(float(np.nanmean(ndti[comp])), 4),
            "IRON": round(float(np.nanmean(iron[comp])), 4),
            "alarm_scenes": int(np.nanmax(alarm[comp])),
            "span_days": int(np.nanmax(span[comp])),
            "valid_dates_count": int(np.nanmax(alarm[comp])),
            "observed_at": observed_at,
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
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"candidates_land_{aoi}.geojson"
    out_path.write_text(json.dumps({
        "type": "FeatureCollection",
        "name": f"candidates_land_{aoi}",
        "features": features_out,
    }, ensure_ascii=False), encoding="utf-8")
    return {"path": str(path), "out": str(out_path), "candidates": len(features_out),
            "aoi": aoi}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GEE 陆地统计栅格 → L1 候选 GeoJSON")
    parser.add_argument("--src", type=Path, required=True,
                        help="含 *_land_raster_*.tif 的目录")
    parser.add_argument("--out", type=Path, default=None,
                        help="输出目录；默认与 src 相同")
    parser.add_argument("--observed-at", default=None,
                        help="观测日期；默认读 manifest_gee.geojson 的 target_end")
    parser.add_argument("--aoi", default=None, help="只处理指定 AOI")
    args = parser.parse_args(argv)

    if not args.src.is_dir():
        print(f"目录不存在：{args.src}", file=sys.stderr)
        return 2
    observed_at = args.observed_at or _load_manifest_date(args.src)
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
            results.append(convert_raster(path, out_dir=out_dir,
                                          observed_at=observed_at))
            print(json.dumps(results[-1], ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"path": str(path), "error": str(exc)},
                             ensure_ascii=False), file=sys.stderr)
            results.append({"path": str(path), "error": str(exc)})
    total = sum(r.get("candidates", 0) for r in results)
    print(f"完成：{len(results)} 个栅格，共 {total} 个陆地候选 → {out_dir}")
    return 0 if total > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())