"""CDSE / HyP3 规范 InSAR 摄取与 F10 因子生成。

只接受：
- 带物理单位（mm 或 mm/yr）的 LOS 位移/速率栅格；
- 明确参考历元、相对轨道号、升降轨；
- 相干性栅格；相干性 < 0.35 的像元一律置 null 并标记 Q01。

明确拒绝 `*.sltd.*`（斜距对流层延迟，弧度，不是地表位移）。

两种输入路径：
  B1（推荐）：ASF HyP3 / ESA openEO 产出的 unw_phase + corr，脚本按波长换算
             为单期 LOS mm；速率产品用 --los-vel-mm-yr。
  B2（本地）：PyGMTSAR / MintPy 的 SBAS 速率 `vel_mm_yr.tif` + `coherence.tif`。

用法（无产品时只写 planned manifest）：
  .venv_mw\\Scripts\\python.exe scripts/yantai_cdse_insar_ingest.py \
      --run-id cdse-20261201-insar --no-product --orbit-direction DESCENDING \
      --relative-orbit 32 --reference-date 2025-01-01 --reference-lonlat 120.40 37.30

有产品时：
  ... --los-vel-mm-yr vel_mm_yr.tif --coherence coherence.tif \
      --candidates data/yantai_gee/<run>/candidates_land.geojson
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from mining_watch import modality_processors, multisource  # noqa: E402

CDSE_BASE = ROOT / "data" / "yantai_cdse"
S1_WAVELENGTH_M = 0.05546576  # Sentinel-1 C 波段
COHERENCE_MIN = 0.35
CAVEAT = "单轨 LOS 位移，非垂直沉降；不能单独证明地下开采，需结合许可、历史与现场。"


def _reject_sltd(path: Path) -> None:
    multisource.reject_sltd(path)


def _warp_to_utm(src_path: Path, dst_path: Path) -> dict:
    """把输入栅格重投影到 EPSG:32651，保持浮点与 NaN nodata。"""
    import rasterio
    from rasterio.warp import calculate_default_transform, reproject, Resampling

    _reject_sltd(src_path)
    with rasterio.open(src_path) as src:
        if src.crs is None:
            raise RuntimeError(f"{src_path.name} 缺少 CRS，拒绝作为位移证据")
        if str(src.crs).upper() in ("EPSG:32651",):
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            if src_path.resolve() != dst_path.resolve():
                dst_path.write_bytes(src_path.read_bytes())
            return {
                "crs": "EPSG:32651",
                "shape": [src.height, src.width],
                "transform": list(src.transform)[:6],
                "res": list(src.res),
                "dtype": src.dtypes[0],
            }
        transform, width, height = calculate_default_transform(
            src.crs, "EPSG:32651", src.width, src.height, *src.bounds
        )
        profile = src.profile.copy()
        profile.update(crs="EPSG:32651", transform=transform, width=width, height=height,
                       dtype="float32", nodata=np.nan, driver="GTiff")
        profile.pop("photometric", None)
        profile.pop("compress", None)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        with rasterio.open(dst_path, "w", **profile) as dst:
            for index in range(1, src.count + 1):
                reproject(
                    source=rasterio.band(src, index),
                    destination=rasterio.band(dst, index),
                    src_transform=src.transform,
                    src_crs=src.crs,
                    src_nodata=src.nodata,
                    dst_transform=transform,
                    dst_crs="EPSG:32651",
                    dst_nodata=np.nan,
                    resampling=Resampling.bilinear,
                )
        return {
            "crs": "EPSG:32651",
            "shape": [height, width],
            "transform": list(transform)[:6],
            "res": [abs(transform.a), abs(transform.e)],
            "dtype": "float32",
        }


def _read_aligned(vel_path: Path, coherence_path: Path | None):
    """读取速率与相干性，相干性按速率网格对齐。"""
    import rasterio
    from rasterio.warp import Resampling, reproject

    with rasterio.open(vel_path) as vel:
        velocity = vel.read(1).astype("float32")
        if vel.nodata is not None:
            velocity[velocity == vel.nodata] = np.nan
        profile = vel.profile.copy()
        transform, crs, shape = vel.transform, vel.crs, velocity.shape
        res = (abs(vel.transform.a), abs(vel.transform.e))
    coherence = None
    if coherence_path is not None:
        with rasterio.open(coherence_path) as coh:
            data = coh.read(1).astype("float32")
            if coh.nodata is not None:
                data[data == coh.nodata] = np.nan
            if data.shape == shape and coh.transform == transform:
                coherence = data
            else:
                out = np.full(shape, np.nan, dtype="float32")
                reproject(
                    source=data, destination=out,
                    src_transform=coh.transform, src_crs=coh.crs,
                    src_nodata=np.nan, dst_transform=transform, dst_crs=crs,
                    dst_nodata=np.nan, resampling=Resampling.bilinear,
                )
                coherence = out
    return velocity, coherence, profile, res


def _mask_coherence(velocity: np.ndarray, coherence: np.ndarray | None):
    if coherence is None:
        return velocity, np.zeros(velocity.shape, dtype=bool)
    ok = np.isfinite(coherence) & (coherence >= COHERENCE_MIN) & np.isfinite(velocity)
    masked = velocity.copy()
    masked[~ok] = np.nan
    return masked, ok


def _raster_stats(velocity: np.ndarray, coherence: np.ndarray | None,
                  coherent_ok: np.ndarray, res: tuple[float, float]) -> dict:
    finite = np.isfinite(velocity)
    count_finite = int(finite.sum())
    count_coh = int(coherent_ok.sum())
    pixel_m2 = float(res[0]) * float(res[1])
    valid = velocity[np.isfinite(velocity)]
    return {
        "finite_pixels": count_finite,
        "coherent_pixels": count_coh,
        "coherent_ratio": round(count_coh / count_finite, 4) if count_finite else None,
        "coherent_area_km2": round(count_coh * pixel_m2 / 1_000_000, 4),
        "vel_median_mm_yr": round(float(np.nanmedian(valid)), 3) if valid.size else None,
        "vel_p05_mm_yr": round(float(np.nanpercentile(valid, 5)), 3) if valid.size else None,
        "vel_p95_mm_yr": round(float(np.nanpercentile(valid, 95)), 3) if valid.size else None,
        "abs_vel_p95_mm_yr": round(float(np.nanpercentile(np.abs(valid), 95)), 3) if valid.size else None,
        "coherence_median": (round(float(np.nanmedian(coherence[np.isfinite(coherence)])), 3)
                             if coherence is not None and np.isfinite(coherence).any() else None),
        "pixel_m2": round(pixel_m2, 2),
    }


def _geometry_to_utm(geometry: dict) -> dict:
    coords = geometry.get("coordinates")
    while isinstance(coords, (list, tuple)) and coords and isinstance(coords[0], (list, tuple)):
        coords = coords[0]
    if isinstance(coords, (list, tuple)) and len(coords) >= 2 and abs(float(coords[0])) > 180:
        return geometry
    return multisource.transform_geometry(geometry, "EPSG:4326", "EPSG:32651")


def _sample_candidates(candidates_path: Path, velocity: np.ndarray,
                       coherence: np.ndarray | None, transform,
                       meta: dict | None = None, *,
                       ring_m: float = 300.0,
                       residual: np.ndarray | None = None) -> list[dict]:
    from rasterio.features import geometry_mask

    data = json.loads(candidates_path.read_text(encoding="utf-8"))
    features = data.get("features") or []
    items = []
    for feature in features:
        props = feature.get("properties") or {}
        event_id = props.get("id") or props.get("event_id")
        geometry = feature.get("geometry")
        if not event_id or not geometry:
            continue
        geometry = _geometry_to_utm(geometry)
        inside = geometry_mask([geometry], out_shape=velocity.shape, transform=transform,
                               invert=True, all_touched=False)
        if not inside.any():
            continue
        vel = velocity[inside]
        vel = vel[np.isfinite(vel)]
        coh = None
        if coherence is not None:
            values = coherence[inside]
            values = values[np.isfinite(values)]
            coh = float(np.median(values)) if values.size else None
            if coh is None:
                # 图斑内没有任何有限相干像元，无法评估；不生成无相干数的 F10 条目。
                continue
        vel_med = float(np.median(vel)) if vel.size else None
        valid_pixel_count = int(vel.size)
        span_days = None
        try:
            if (meta or {}).get("baseline_days") is not None:
                span_days = float(meta["baseline_days"])
        except (TypeError, ValueError):
            span_days = None
        low_support = (valid_pixel_count <= 2 or
                       (span_days is not None and span_days < 180.0))
        strength, note = multisource.strength_from_velocity(
            vel_med, coh, coherence_min=COHERENCE_MIN,
            valid_pixel_count=valid_pixel_count, span_days=span_days)
        d1: dict | None = None
        d2: dict | None = None
        f10_ccd = None
        if coherence is not None:
            ring = _ring_mask(geometry, velocity.shape, transform, ring_m)
            dual = modality_processors.process_insar_dual(
                velocity, coherence, inner_mask=inside, ring_mask=ring,
                coherence_min=COHERENCE_MIN, residual=residual)
            d1 = {
                "funnel_contrast_mm_yr": dual["d1_funnel_contrast_mm_yr"],
                "core_median_mm_yr": dual["d1_core_median_mm_yr"],
                "ring_median_mm_yr": dual["d1_ring_median_mm_yr"],
                "gradient_p90_mm_yr_per_px": dual["d1_gradient_p90_mm_yr_per_px"],
            }
            d2 = {
                "status": dual["d2_status"],
                "gamma_in": dual["d2_gamma_in"],
                "gamma_bg": dual["d2_gamma_bg"],
                "delta_gamma": dual["d2_delta_gamma"],
                "ccd": dual["d2_ccd"],
                "env_decorrelation": dual["d2_env_decorrelation"],
            }
            # D2 局地失相干单独作为 F10_ccd；无 pre-event 相干时保持 null。
            f10_ccd = (None if low_support else
                       ("local_ccd" if dual["d2_ccd"] else None))
        items.append({
            "event_id": event_id,
            "area_pixels": int(inside.sum()),
            "valid_pixel_count": valid_pixel_count,
            "span_days": span_days,
            "low_spatial_support": low_support,
            "velocity_semantics": (
                "短基线 LOS 视线向位移速率估算（非年垂直沉降）"
                if low_support or (span_days is not None and span_days < 365)
                else "年化 LOS 视线向速率（非垂直沉降）"),
            "vel_mm_yr": None if vel_med is None else round(vel_med, 3),
            "coherence": None if coh is None else round(coh, 3),
            "single_period_mm": None,
            "strength": strength,
            "f10_disp": strength,
            "f10_ccd": f10_ccd,
            "d1": d1,
            "d2": d2,
            "quality": "Q01" if (coh is not None and coh < COHERENCE_MIN) else None,
            "note": note,
            "source": "CDSE-S1-IW-SLC · 同轨道 SBAS/PSI",
            "orbit_direction": (meta or {}).get("orbit_direction"),
            "relative_orbit": (meta or {}).get("relative_orbit"),
            "reference_date": (meta or {}).get("reference_date"),
            "unit": (meta or {}).get("unit"),
            "caveat": (meta or {}).get("caveat"),
            "d1_ring_m": ring_m if coherence is not None else None,
        })
    return items


def _ring_mask(geometry: dict, shape: tuple[int, int], transform,
               ring_m: float) -> np.ndarray:
    """图斑外扩 ring_m 的环带掩膜；外扩失败时退化为空环带。"""
    from rasterio.features import geometry_mask

    empty = np.zeros(shape, dtype=bool)
    try:
        from shapely.geometry import mapping, shape as to_shape

        ring = to_shape(geometry).buffer(float(ring_m)).difference(to_shape(geometry))
        if ring.is_empty:
            return empty
        mask = geometry_mask([mapping(ring)], out_shape=shape, transform=transform,
                             invert=True, all_touched=False)
        return mask
    except Exception:  # noqa: BLE001 - 几何异常时 D1 环带记 null
        return empty


def _scene_record(item: dict) -> dict:
    props = item.get("properties") or {}
    scale = {
        "mode": props.get("_scale_mode"),
        "offset": props.get("_boa_add_offset"),
        "formula": None,
        "processing_baseline": props.get("_processing_baseline"),
        "source": props.get("_scale_source"),
        "verified": bool(props.get("_scale_verified")),
    }
    return {
        "id": item.get("id"),
        "datetime": (props.get("datetime") or "")[:10] or None,
        "cloud_cover": props.get("eo:cloud_cover"),
        "tile": props.get("s2:mgrs_tile"),
        "processing_baseline": props.get("_processing_baseline"),
        "boa_add_offset": props.get("_boa_add_offset"),
        "scale_mode": props.get("_scale_mode"),
        "scale_verified": bool(props.get("_scale_verified")),
        "assets": sorted((item.get("assets") or {}).keys()),
        "scale": scale,
    }


def _maybe_search_s2(bbox: list[float], start: str, end: str) -> list[dict]:
    from mining_watch.cdse_fetch import CDSEFetcher

    fetcher = CDSEFetcher()
    items = fetcher.search(bbox, f"{start}/{end}", max_cloud=30)
    return [_scene_record(item) for item in items]


def main() -> int:
    parser = argparse.ArgumentParser(description="CDSE 规范 InSAR 摄取与 F10 生成")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--as-of", default=date.today().isoformat())
    parser.add_argument("--los-vel-mm-yr", type=Path)
    parser.add_argument("--los-disp-mm", type=Path)
    parser.add_argument("--hyp3-unw-phase", type=Path, help="HyP3 unw_phase（弧度）")
    parser.add_argument("--coherence", type=Path)
    parser.add_argument("--wavelength-m", type=float, default=S1_WAVELENGTH_M)
    parser.add_argument("--candidates", type=Path)
    parser.add_argument("--orbit-direction", choices=["ASCENDING", "DESCENDING"])
    parser.add_argument("--relative-orbit", type=int)
    parser.add_argument("--incidence-angle", type=float)
    parser.add_argument("--reference-date")
    parser.add_argument("--reference-lonlat", nargs=2, type=float)
    parser.add_argument("--baseline-days", type=int)
    parser.add_argument("--no-product", action="store_true",
                        help="无合规产品时只登记 planned manifest")
    parser.add_argument("--d1-ring-m", type=float, default=300.0,
                        help="D1/D2 图斑外环带宽度（米，默认 300）")
    parser.add_argument("--s2-start")
    parser.add_argument("--s2-end")
    parser.add_argument("--s2-bbox", nargs=4, type=float)
    parser.add_argument("--s2-scenes", type=Path, help="已有 S2 场景清单 JSON")
    args = parser.parse_args()

    if not multisource.run_id_ok(args.run_id):
        print(f"非法 run_id：{args.run_id}", file=sys.stderr)
        return 2
    for path in (args.los_vel_mm_yr, args.los_disp_mm, args.hyp3_unw_phase, args.coherence):
        if path:
            try:
                _reject_sltd(path)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2

    directory = CDSE_BASE / args.run_id
    directory.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    if not args.no_product:
        for name, value in (("orbit-direction", args.orbit_direction),
                            ("relative-orbit", args.relative_orbit),
                            ("reference-date", args.reference_date),
                            ("reference-lonlat", args.reference_lonlat)):
            if value in (None, ""):
                errors.append(f"缺少 --{name}")
        if not (args.los_vel_mm_yr or args.los_disp_mm or args.hyp3_unw_phase):
            errors.append("缺少位移产品（--los-vel-mm-yr / --los-disp-mm / --hyp3-unw-phase）")
        if not args.coherence:
            errors.append("缺少相干性栅格 --coherence（失相干必须显式置 null）")
    if errors:
        print("InSAR 输入不完整：" + "；".join(errors), file=sys.stderr)
        return 2

    insar_meta = {
        "orbit_direction": args.orbit_direction,
        "relative_orbit": args.relative_orbit,
        "incidence_angle_deg": args.incidence_angle,
        "reference_lon_lat": args.reference_lonlat,
        "reference_date": args.reference_date,
        "unit": "mm/yr" if args.los_vel_mm_yr else "mm",
        "coherence_threshold": COHERENCE_MIN,
        "baseline_days": args.baseline_days,
        "wavelength_m": args.wavelength_m,
        "caveat": CAVEAT,
        "product": ("SBAS/PSI velocity" if args.los_vel_mm_yr else
                    "single-period LOS displacement"),
    }

    stats = {}
    f10_items: list[dict] = []
    if not args.no_product:
        source = (args.los_vel_mm_yr or args.los_disp_mm or args.hyp3_unw_phase)
        assert source is not None
        candidate_path = directory / "insar_input_utm32651.tif"
        if args.hyp3_unw_phase and not (args.los_vel_mm_yr or args.los_disp_mm):
            # HyP3 unw_phase（弧度）→ 单期 LOS 位移 mm：d = -phase * λ / (4π)
            import rasterio
            from rasterio.warp import calculate_default_transform, reproject, Resampling

            with rasterio.open(args.hyp3_unw_phase) as src:
                data = src.read(1).astype("float32")
                if src.nodata is not None:
                    data[data == src.nodata] = np.nan
                disp = -data * args.wavelength_m * 1000.0 / (4.0 * math.pi)
                transform, width, height = calculate_default_transform(
                    src.crs, "EPSG:32651", src.width, src.height, *src.bounds
                )
                profile = src.profile.copy()
                profile.update(crs="EPSG:32651", transform=transform, width=width,
                               height=height, dtype="float32", nodata=np.nan, driver="GTiff")
                for key in ("photometric", "compress"):
                    profile.pop(key, None)
                with rasterio.open(candidate_path, "w", **profile) as dst:
                    reproject(source=disp, destination=rasterio.band(dst, 1),
                              src_transform=src.transform, src_crs=src.crs,
                              src_nodata=np.nan, dst_transform=transform,
                              dst_crs="EPSG:32651", dst_nodata=np.nan,
                              resampling=Resampling.bilinear)
            insar_meta["unit"] = "mm"
            insar_meta["product"] = "HyP3 unw_phase → single-period LOS mm"
        else:
            _warp_to_utm(source, candidate_path)

        coherence_path = None
        if args.coherence:
            coherence_path = directory / "insar_coherence_utm32651.tif"
            _warp_to_utm(args.coherence, coherence_path)

        velocity, coherence, profile, res = _read_aligned(candidate_path, coherence_path)
        masked, ok = _mask_coherence(velocity, coherence)
        stats = _raster_stats(velocity, coherence, ok, res)
        stats["coherence_nulled_pixels"] = int((~ok).sum())
        # 输出只保留相干像元，失相干处为 NaN（null），不补 0。
        out_profile = profile.copy()
        out_profile.update(dtype="float32", nodata=np.nan, driver="GTiff")
        for key in ("photometric", "compress"):
            out_profile.pop(key, None)
        import rasterio
        with rasterio.open(directory / "insar_los_vel_utm32651.tif", "w", **out_profile) as dst:
            dst.write(masked.astype("float32"), 1)
        if coherence is not None and coherence_path is not None:
            target = directory / "insar_coherence_utm32651.tif"
            if coherence_path.resolve() != target.resolve():
                import shutil
                shutil.copyfile(coherence_path, target)
        residual = None
        if coherence is not None:
            # 全图只拟合一次去趋势平面，逐图斑复用残差算 D1 漏斗。
            residual = modality_processors.process_insar_dual(
                masked, coherence, coherence_min=COHERENCE_MIN
            )["d1_vel_residual"]
        if args.candidates:
            f10_items = _sample_candidates(
                args.candidates, masked, coherence, profile["transform"],
                insar_meta, ring_m=args.d1_ring_m, residual=residual)

    scenes = []
    if args.s2_scenes:
        payload = json.loads(args.s2_scenes.read_text(encoding="utf-8"))
        scenes = payload.get("items") if isinstance(payload, dict) else payload
    elif args.s2_bbox and args.s2_start and args.s2_end:
        try:
            scenes = _maybe_search_s2(list(args.s2_bbox), args.s2_start, args.s2_end)
        except Exception as exc:
            errors.append(f"S2 增量检索失败：{exc}")
    multisource.write_json(directory / "s2_incremental_scenes.json", {
        "items": scenes or [],
        "generated_at": multisource.now_iso(),
        "note": ("未执行 S2 检索" if not scenes else
                 "S2 增量场景；反射率口径见每景 processing_baseline/boa_add_offset"),
    })

    f10_payload = {
        "items": {item["event_id"]: item for item in f10_items},
        "summary": {
            "candidates": len(f10_items),
            "f10_valid": sum(1 for item in f10_items if item.get("strength") is not None),
            "f10_disp_valid": sum(1 for item in f10_items
                                  if item.get("f10_disp") is not None),
            "f10_ccd_local": sum(1 for item in f10_items
                                 if item.get("f10_ccd") is not None),
            "d1_funnel_valid": sum(1 for item in f10_items
                                   if ((item.get("d1") or {})
                                       .get("funnel_contrast_mm_yr") is not None)),
            "q01": sum(1 for item in f10_items if item.get("quality") == "Q01"),
        },
        "meta": insar_meta,
        "generated_at": multisource.now_iso(),
    }
    multisource.write_json(directory / "insar_f10.json", f10_payload)

    status = "planned" if args.no_product else ("accepted" if not errors else "failed")
    manifest = {
        "run_id": args.run_id,
        "platform": "cdse",
        "status": status,
        "as_of": args.as_of,
        "crs": {"display": "EPSG:4326", "analysis": "EPSG:32651"},
        "scale_offset": {
            "note": "InSAR 非光学产品；S2 增量场景各自记录 BOA_ADD_OFFSET",
            "s2_rule": "PB>=04.00 → (DN-1000)/10000；否则 DN/10000",
        },
        "insar": insar_meta,
        "raster_stats": stats,
        "s2_scene_count": len(scenes or []),
        "errors": errors,
        "limitations": [
            "单轨 LOS 位移，非垂直沉降；不能单独证明地下开采。",
            "coherence < 0.35 的像元为 null，不参与 F10，也不记 0。",
            "C 波段在果园/林地失相干，优先 11 月–次年 3 月低植被期。",
            "禁止混轨干涉；升降轨必须单独建序。",
            "拒绝 sltd（斜距对流层延迟）产物。",
            "D1 漏斗为相干区去趋势残差（内/外环带差），D2 局地 CCD 需 pre-event 相干，未给时只报 status，不伪造 CCD。",
        ],
        "generated_at": multisource.now_iso(),
    }
    if args.no_product:
        manifest_errors = multisource.validate_manifest(manifest, platform="cdse")
        manifest["status"] = "planned"
    else:
        manifest_errors = multisource.validate_insar_manifest(manifest)
        if manifest_errors:
            manifest["status"] = "failed"
    if manifest_errors:
        manifest["manifest_errors"] = manifest_errors
    multisource.write_json(directory / "manifest.json", manifest)
    multisource.register_run(CDSE_BASE, {
        "run_id": args.run_id, "platform": "cdse", "status": manifest["status"],
        "as_of": args.as_of, "directory": str(directory),
        "insar": bool(stats), "s2_scene_count": len(scenes or []),
    })
    print(f"写入 {directory} status={manifest['status']}")
    if stats:
        print(f"  相干覆盖 {stats['coherent_area_km2']} km² / "
              f"相干比例 {stats['coherent_ratio']} / F10 {f10_payload['summary']}")
    if errors:
        print("  错误：" + "；".join(errors))
    return 0 if manifest["status"] != "failed" else 1


if __name__ == "__main__":
    raise SystemExit(main())