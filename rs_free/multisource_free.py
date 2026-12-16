"""T02/T03/T05/T06 免费多源自动补数与扩展监测模块。

涵盖手册要求但原试运行尚未落地的免费通道：
1. 王河静态层（MPC Copernicus GLO-30 DEM/坡度/派生HAND + JRC GSW occurrence/seasonality）
   与同相对轨道 Sentinel-1 RTC（前后期匹配 relative_orbit + pass_direction）
2. 五龙河 / 界河 30 天扩窗低云 S2 检索（严格受 as_of 约束）
3. 矿带 2026-09-22 之后近实时更新（2026-09-23~2026-12-16）与冬季同季基线
4. 矿带 Landsat Collection 2 L2 历史多年度序列参考（按传感器缩放与 QA 掩膜）
5. 龙口近岸海砂实验分支 S5-4（光学水色 + 雷达亮靶，缺 AIS/潮位/测深保留海面异常）
6. 过境时刻 24h / 72h / 168h 累积雨量关联（本地 data/climate/open_meteo.json）
"""
from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
from scipy import ndimage

from .util import now_iso, rel, sha256_file, sha256_text, write_json

LANDSAT_SCALE = 0.0000275
LANDSAT_OFFSET = -0.2


def _write_single_band_tif(path: Path, arr: np.ndarray, crs: Any, transform: Any,
                           nodata: float = -9999.0, dtype: str = "float32",
                           desc: str = "band1") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tif.tmp")
    out = np.where(np.isfinite(arr), arr, nodata).astype(dtype)
    profile = {
        "driver": "GTiff",
        "height": int(arr.shape[0]),
        "width": int(arr.shape[1]),
        "count": 1,
        "dtype": dtype,
        "crs": crs,
        "transform": transform,
        "nodata": nodata,
        "compress": "deflate",
    }
    with rasterio.open(tmp, "w", **profile) as dst:
        dst.write(out, 1)
        dst.set_band_description(1, desc)
    tmp.replace(path)
    return sha256_file(path)


def _write_two_band_tif(path: Path, b1: np.ndarray, b2: np.ndarray,
                        crs: Any, transform: Any, names: tuple[str, str],
                        nodata: float = -9999.0) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tif.tmp")
    stack = np.stack([
        np.where(np.isfinite(b1), b1, nodata).astype("float32"),
        np.where(np.isfinite(b2), b2, nodata).astype("float32"),
    ])
    profile = {
        "driver": "GTiff",
        "height": int(b1.shape[0]),
        "width": int(b1.shape[1]),
        "count": 2,
        "dtype": "float32",
        "crs": crs,
        "transform": transform,
        "nodata": nodata,
        "compress": "deflate",
    }
    with rasterio.open(tmp, "w", **profile) as dst:
        dst.write(stack)
        for i, nm in enumerate(names, start=1):
            dst.set_band_description(i, nm)
    tmp.replace(path)
    return sha256_file(path)


def _compute_slope_deg(dem: np.ndarray, px_x: float, px_y: float) -> np.ndarray:
    gy, gx = np.gradient(dem.astype("float64"), abs(px_y), abs(px_x))
    slope = np.degrees(np.arctan(np.hypot(gx, gy))).astype("float32")
    slope[~np.isfinite(dem)] = np.nan
    return slope


def _compute_derived_hand(dem: np.ndarray, river_mask: np.ndarray) -> np.ndarray:
    """用河道中心线掩膜及最近河道高程计算相对高差（非 MERIT Hydro HAND）。"""
    valid_riv = river_mask & np.isfinite(dem)
    if not valid_riv.any():
        return np.full(dem.shape, np.nan, dtype="float32")
    _, indices = ndimage.distance_transform_edt(~valid_riv, return_indices=True)
    nearest_elev = dem[indices[0], indices[1]]
    hand = (dem - nearest_elev).astype("float32")
    hand[~np.isfinite(dem)] = np.nan
    return hand


def fetch_wanghe_static_and_s1(root: str | Path, adapter,
                               run_dir: str | Path) -> dict[str, Any]:
    """从 MPC 免费拉取王河 GLO-30 DEM、JRC 水体及同轨 S1 RTC（幂等复用）。"""
    root = Path(root).resolve()
    run_dir = Path(run_dir)
    out_dir = run_dir / "river_wanghe" / "2026-12-04"
    rep_path = run_dir / "wanghe_multisource_report.json"
    if rep_path.is_file():
        try:
            prev = json.loads(rep_path.read_text(encoding="utf-8"))
            if prev.get("status") in ("partial_free_filled", "resolved") and all(
                (root / p).is_file() for p in (prev.get("output_files") or {}).values() if p
            ):
                prev["reused_cached"] = True
                return prev
        except Exception:  # noqa: BLE001
            pass

    ref_tif = out_dir / "target_s2_t00.tif"
    if not ref_tif.is_file():
        return {"status": "blocked", "reason": "wanghe_target_s2_missing"}

    with rasterio.open(ref_tif) as src:
        crs = str(src.crs)
        transform = src.transform
        height, width = src.height, src.width

    from .river import wanghe_bbox, river_segments
    from scripts import run_river_pipeline as rp

    bbox = wanghe_bbox(root)
    segs = {s["id"]: s for s in river_segments(root)}
    line_geom, _ = rp._utm_geometry(segs["R-王河"]["line_lonlat"], 300.0)
    from rasterio.features import rasterize
    river_line_mask = rasterize(
        [(line_geom, 1)], out_shape=(height, width), transform=transform,
        fill=0, dtype="uint8", all_touched=True).astype(bool)

    output_files: dict[str, str] = {}
    details: dict[str, Any] = {}

    # 1) Copernicus GLO-30 DEM -> elevation, slope, derived HAND
    try:
        dem_res = adapter.search_mpc(bbox, None, collection="cop-dem-glo-30", max_items=10)
        dem_items = dem_res.get("items") or []
        dem_acc = []
        for it in dem_items[:4]:
            href = (it.get("assets") or {}).get("data", {}).get("href")
            if not href:
                continue
            arr, info = adapter.read_cog_window(
                href, "mpc", crs, transform, width, height,
                resampling="bilinear", sign_mpc=True, dtype="float32")
            dem_acc.append(arr)
        if dem_acc:
            dem = np.nanmedian(np.stack(dem_acc), axis=0).astype("float32")
            slope = _compute_slope_deg(dem, transform.a, transform.e)
            hand = _compute_derived_hand(dem, river_line_mask)
            _write_single_band_tif(out_dir / "elevation.tif", dem, crs, transform, desc="elevation_m")
            _write_single_band_tif(out_dir / "slope.tif", slope, crs, transform, desc="slope_deg")
            _write_single_band_tif(out_dir / "hand_derived.tif", hand, crs, transform, desc="hand_derived_m")
            output_files["elevation"] = rel(out_dir / "elevation.tif", root)
            output_files["slope"] = rel(out_dir / "slope.tif", root)
            output_files["hand_derived"] = rel(out_dir / "hand_derived.tif", root)
            fin = dem[np.isfinite(dem)]
            details["dem_glo30"] = {
                "status": "ok",
                "provider": "mpc_cop_dem_glo_30",
                "items": [it.get("id") for it in dem_items[:4]],
                "elev_min_m": round(float(fin.min()), 2) if fin.size else None,
                "elev_max_m": round(float(fin.max()), 2) if fin.size else None,
                "hand_note": "由 GLO-30 DEM 与河中心线高程差派生，非 GEE MERIT HAND",
            }
        else:
            details["dem_glo30"] = {"status": "unresolved", "reason": "no_items"}
    except Exception as exc:  # noqa: BLE001
        details["dem_glo30"] = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"}

    # 2) JRC Global Surface Water -> occurrence, seasonality
    try:
        jrc_res = adapter.search_mpc(bbox, None, collection="jrc-gsw", max_items=10)
        jrc_items = jrc_res.get("items") or []
        occ_list, sea_list = [], []
        for it in jrc_items[:4]:
            assets = it.get("assets") or {}
            if assets.get("occurrence", {}).get("href"):
                a, _ = adapter.read_cog_window(
                    assets["occurrence"]["href"], "mpc", crs, transform, width, height,
                    resampling="nearest", sign_mpc=True, dtype="float32", nodata_val=255)
                occ_list.append(np.where(a <= 100, a, np.nan))
            if assets.get("seasonality", {}).get("href"):
                s, _ = adapter.read_cog_window(
                    assets["seasonality"]["href"], "mpc", crs, transform, width, height,
                    resampling="nearest", sign_mpc=True, dtype="float32", nodata_val=255)
                sea_list.append(np.where(s <= 12, s, np.nan))
        if occ_list:
            occ = np.nanmean(np.stack(occ_list), axis=0).astype("float32")
            _write_single_band_tif(out_dir / "occurrence.tif", occ, crs, transform, desc="jrc_occurrence_pct")
            output_files["occurrence"] = rel(out_dir / "occurrence.tif", root)
        if sea_list:
            sea = np.nanmean(np.stack(sea_list), axis=0).astype("float32")
            _write_single_band_tif(out_dir / "seasonality.tif", sea, crs, transform, desc="jrc_seasonality_months")
            output_files["seasonality"] = rel(out_dir / "seasonality.tif", root)
        details["jrc_gsw"] = {
            "status": "ok" if occ_list else "unresolved",
            "provider": "mpc_jrc_gsw",
            "items": [it.get("id") for it in jrc_items[:4]],
            "occurrence_valid_frac": round(float(np.isfinite(occ).mean()), 4) if occ_list else 0.0,
        }
    except Exception as exc:  # noqa: BLE001
        details["jrc_gsw"] = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"}

    # 3) Sentinel-1 RTC (matching relative orbit & pass direction)
    try:
        t_res = adapter.search_mpc(bbox, "2026-11-15/2026-12-08",
                                   collection="sentinel-1-rtc", max_items=20)
        b_res = adapter.search_mpc(bbox, "2025-11-15/2025-12-20",
                                   collection="sentinel-1-rtc", max_items=20)
        t_items = t_res.get("items") or []
        b_items = b_res.get("items") or []
        pair = None
        for ti in t_items:
            t_orb = (ti.get("properties") or {}).get("sat:relative_orbit")
            t_dir = (ti.get("properties") or {}).get("sat:orbit_state")
            for bi in b_items:
                b_orb = (bi.get("properties") or {}).get("sat:relative_orbit")
                b_dir = (bi.get("properties") or {}).get("sat:orbit_state")
                if t_orb is not None and t_orb == b_orb and t_dir == b_dir:
                    pair = (bi, ti, t_orb, t_dir)
                    break
            if pair:
                break
        if pair:
            bi, ti, rel_orb, orb_dir = pair
            loaded = {}
            for role, it in (("baseline", bi), ("target", ti)):
                assets = it.get("assets") or {}
                vv_lin, _ = adapter.read_cog_window(
                    assets["vv"]["href"], "mpc", crs, transform, width, height,
                    resampling="bilinear", sign_mpc=True, dtype="float32")
                vh_lin, _ = adapter.read_cog_window(
                    assets["vh"]["href"], "mpc", crs, transform, width, height,
                    resampling="bilinear", sign_mpc=True, dtype="float32")
                vv_db = np.where(vv_lin > 0, 10.0 * np.log10(np.maximum(vv_lin, 1e-6)), np.nan).astype("float32")
                vh_db = np.where(vh_lin > 0, 10.0 * np.log10(np.maximum(vh_lin, 1e-6)), np.nan).astype("float32")
                dest = out_dir / f"{role}_s1_rtc.tif"
                _write_two_band_tif(dest, vv_db, vh_db, crs, transform, ("VV_db", "VH_db"))
                output_files[f"{role}_s1_rtc"] = rel(dest, root)
                loaded[role] = {
                    "scene_id": it.get("id"),
                    "date": str((it.get("properties") or {}).get("datetime") or "")[:10],
                    "relative_orbit": rel_orb,
                    "pass_direction": orb_dir,
                    "product_type": "RTC_gamma0_db",
                    "valid_ratio": round(float(np.isfinite(vv_db).mean()), 4),
                    "vv_db_median": round(float(np.nanmedian(vv_db)), 2) if np.isfinite(vv_db).any() else None,
                }
            details["sentinel_1_rtc"] = {"status": "ok", "provider": "mpc_sentinel_1_rtc",
                                         "relative_orbit": rel_orb, "pass_direction": orb_dir,
                                         "roles": loaded}
        else:
            details["sentinel_1_rtc"] = {"status": "unresolved", "reason": "no_same_orbit_pair",
                                         "target_found": len(t_items), "baseline_found": len(b_items)}
    except Exception as exc:  # noqa: BLE001
        details["sentinel_1_rtc"] = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"}

    ok_static = "elevation" in output_files and "occurrence" in output_files
    ok_s1 = "target_s1_rtc" in output_files and "baseline_s1_rtc" in output_files
    status = "resolved" if (ok_static and ok_s1) else ("partial_free_filled" if (ok_static or ok_s1) else "unresolved")
    report = {
        "task_id": "T03-wanghe-multisource",
        "generated_at": now_iso(),
        "segment_id": "R-王河",
        "status": status,
        "output_files": output_files,
        "details": details,
        "limitations": [
            "HAND 由 GLO-30 DEM 与河中心线高程差派生，与 GEE MERIT HAND 算法来源不同",
            "S1 为 MPC RTC gamma0 dB，不可直接跨产品套用 GEE GRD sigma0 阈值",
            "仍缺水利实测水位与许可台账",
        ],
    }
    write_json(rep_path, report)
    return report


def bbox_from_lonlat_line(line_lonlat: list[list[float]], pad_deg: float = 0.01,
                         allowed_pilot_bbox: list[float] | None = None) -> list[float]:
    """从 [lon, lat] 折线生成合法 WGS84 外包框并强制检验经纬顺序与范围。"""
    if not line_lonlat:
        raise ValueError("empty_line_lonlat")
    lons = [float(p[0]) for p in line_lonlat]
    lats = [float(p[1]) for p in line_lonlat]
    for lon, lat in zip(lons, lats):
        if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
            raise ValueError(f"invalid_lonlat_order_or_range:({lon},{lat})")
    bbox = [round(min(lons) - pad_deg, 5), round(min(lats) - pad_deg, 5),
            round(max(lons) + pad_deg, 5), round(max(lats) + pad_deg, 5)]
    if not (bbox[0] < bbox[2] and bbox[1] < bbox[3]):
        raise ValueError(f"degenerate_bbox:{bbox}")
    pilot = allowed_pilot_bbox or [119.5, 36.2, 122.2, 38.5]
    if bbox[2] < pilot[0] or bbox[0] > pilot[2] or bbox[3] < pilot[1] or bbox[1] > pilot[3]:
        raise ValueError(f"bbox_outside_pilot_scope:{bbox}")
    return bbox


def _line_geom_sha(line_lonlat: list[list[float]]) -> str:
    return sha256_text(json.dumps(line_lonlat, separators=(",", ":")))[:16]


def search_wulong_jiehe_s2(root: str | Path, adapter, run_dir: str | Path,
                           as_of: str = "2026-12-08",
                           allow_network: bool = True) -> dict[str, Any]:
    """在 30 天扩窗（严格 <= as_of）内按正确 [lon, lat] 为五龙河/界河搜索低云免费 S2。"""
    root = Path(root).resolve()
    run_dir = Path(run_dir)
    out_p = run_dir / "wulong_jiehe_optical_search.json"

    from .river import river_segments
    from shapely.geometry import LineString, box as shp_box, shape as shp_shape
    segs = {s["id"]: s for s in river_segments(root)}
    coord_rule_ver = "v2_lonlat_verified"

    geom_hashes = {
        sid: _line_geom_sha(segs[sid]["line_lonlat"]) if sid in segs else None
        for sid in ("R-五龙河", "R-界河")
    }
    if out_p.is_file():
        try:
            prev = json.loads(out_p.read_text(encoding="utf-8"))
            if (
                prev.get("as_of") == as_of
                and prev.get("coord_rule_version") == coord_rule_ver
                and prev.get("geom_hashes") == geom_hashes
                and prev.get("segments")
            ):
                prev["reused_cached"] = True
                return prev
        except Exception:  # noqa: BLE001
            pass

    results = {}
    for sid in ("R-五龙河", "R-界河"):
        seg = segs.get(sid)
        if not seg:
            results[sid] = {"status": "missing_geometry"}
            continue
        bbox = bbox_from_lonlat_line(seg["line_lonlat"], pad_deg=0.01)
        line_buf = LineString(seg["line_lonlat"]).buffer(0.003)  # ~300m 缓冲交集判定
        cache_key = f"{sid}|{geom_hashes[sid]}|{as_of}|{coord_rule_ver}"
        win_res = {}
        for role, dt_range in (("target_30d", f"2026-11-08/{as_of}"),
                               ("baseline_30d", "2025-11-08/2025-12-20")):
            w_start, w_end = dt_range.split("/")
            if not allow_network:
                win_res[role] = {"window": dt_range, "found": 0, "excluded": [],
                                 "status": "blocked_offline", "top_candidates": []}
                continue
            es = adapter.search_earth_search(bbox, dt_range, max_items=30)
            kept = []
            excluded = []
            seen_pass: set[str] = set()
            for it in es.get("items") or []:
                props = it.get("properties") or {}
                dt = str(props.get("datetime") or "")[:10]
                cc = props.get("eo:cloud_cover")
                if not dt or dt < w_start or dt > w_end or dt > as_of:
                    excluded.append({"scene_id": it.get("id"), "reason": f"date_out_of_window:{dt}"})
                    continue
                fp_geom = it.get("geometry")
                try:
                    g_it = shp_shape(fp_geom) if fp_geom else shp_box(*(it.get("bbox") or bbox))
                    intersects = g_it.intersects(line_buf)
                except Exception:  # noqa: BLE001
                    intersects = False
                if not intersects:
                    excluded.append({"scene_id": it.get("id"), "reason": "footprint_no_intersection"})
                    continue
                assets = it.get("assets") or {}
                if not all(k in assets for k in ("blue", "green", "red", "nir", "swir16", "scl")):
                    excluded.append({"scene_id": it.get("id"), "reason": "missing_required_bands"})
                    continue
                if cc is not None and float(cc) >= 99.9:
                    excluded.append({"scene_id": it.get("id"), "reason": "all_cloud"})
                    continue
                pass_key = f"{dt}|{props.get('s2:relative_orbit') or props.get('sat:relative_orbit') or ''}|{it.get('id','')[:10]}"
                if pass_key in seen_pass:
                    excluded.append({"scene_id": it.get("id"), "reason": "duplicate_overpass"})
                    continue
                seen_pass.add(pass_key)
                kept.append({
                    "scene_id": it.get("id"),
                    "date": dt,
                    "cloud_cover": cc,
                    "footprint_intersects": True,
                })
            kept.sort(key=lambda x: (x["cloud_cover"] if x["cloud_cover"] is not None else 100.0, x["date"]))
            win_res[role] = {
                "window": dt_range, "found": len(kept),
                "excluded_count": len(excluded), "excluded_sample": excluded[:10],
                "top_candidates": kept[:5],
            }
        results[sid] = {"bbox": bbox, "cache_key": cache_key, "windows": win_res}
    doc = {
        "task_id": "T03-wulong-jiehe-search",
        "generated_at": now_iso(),
        "as_of": as_of,
        "coord_rule_version": coord_rule_ver,
        "geom_hashes": geom_hashes,
        "segments": results,
        "note": "已按 [lon, lat] 修复坐标并核验 footprint 交集与窗口边界；不混入旧批冻结结果",
    }
    write_json(out_p, doc)
    return doc


def run_mining_nrt_update(root: str | Path, adapter, run_dir: str | Path,
                          as_of: str = "2026-12-16") -> dict[str, Any]:
    """矿带 2026-09-22 之后近实时更新与前一年冬季同季基线检测（严格隔离目录）。"""
    root = Path(root).resolve()
    run_dir = Path(run_dir)
    nrt_dir = run_dir / "mining_nrt_update"
    rep_p = nrt_dir / "nrt_update_report.json"
    if rep_p.is_file():
        try:
            prev = json.loads(rep_p.read_text(encoding="utf-8"))
            if prev.get("as_of") == as_of and prev.get("status") in ("valid_clear", "candidate", "degraded"):
                prev["reused_cached"] = True
                return prev
        except Exception:  # noqa: BLE001
            pass

    nrt_dir.mkdir(parents=True, exist_ok=True)
    bbox = [120.15, 37.08, 120.36, 37.21]
    from mining_watch import fetch
    from scripts import yantai_fetch_open_s2 as yf
    from .preprocess import validate_chip
    from .sources import BANDS
    from .mining import _to_wgs84_geojson, _robust_z

    fetch.configure_transport(verbose=False)
    transform, H, W = fetch._grid_for(bbox, "EPSG:32651", 20)
    grid = ("EPSG:32651", transform, H, W)

    windows = {
        "winter_baseline": "2025-09-23/2025-12-16",
        "nrt_target": f"2026-09-23/{as_of}",
    }
    picked: dict[str, Any] = {}
    for role, dt_range in windows.items():
        res = adapter.search_earth_search(bbox, dt_range, max_items=30)
        items = [it for it in (res.get("items") or [])
                 if fetch.overlap_fraction(it, bbox) >= 0.5
                 and str((it.get("properties") or {}).get("datetime") or "")[:10] <= as_of]
        items.sort(key=lambda it: (float((it.get("properties") or {}).get("eo:cloud_cover") or 100.0),
                                   str((it.get("properties") or {}).get("datetime") or "")[:10]))
        best = None
        for it in items[:4]:
            sid = it["id"]
            dt = str((it.get("properties") or {}).get("datetime") or "")[:10]
            dest = nrt_dir / "chips" / role / f"{sid}.tif"
            if dest.is_file() and validate_chip(dest, list(BANDS)).get("ok"):
                with rasterio.open(dest) as src:
                    scl = src.read(src.count).astype("int16")
                    ratio, water = yf.valid_ratio_of(scl)
                best = {"scene_id": sid, "date": dt, "chip": rel(dest, root),
                        "sha256": sha256_file(dest), "valid_ratio": round(ratio, 4),
                        "water_ratio": round(water, 4), "reused": True}
                break
            try:
                hrefs = {b: fetch.asset_href(it, b) for b in BANDS}
                if any(not h for h in hrefs.values()):
                    continue
                for b, href in hrefs.items():
                    pr = adapter.range_probe(href, "earth_search", 512)
                    if not pr.get("ok"):
                        raise RuntimeError(f"probe_failed:{b}")
                scl = yf.read_scl_only(it, bbox, grid)
                ratio, water = yf.valid_ratio_of(scl)
                if ratio < 0.70 and best is not None:
                    continue
                stack = fetch.read_stack([it], bbox, resolution=20, grid=grid, bands=BANDS, workers=2)
                yf.write_chip(dest, stack, scl)
                chk = validate_chip(dest, list(BANDS))
                if not chk.get("ok"):
                    dest.unlink(missing_ok=True)
                    continue
                adapter.policy.record_transfer("earth_search", "nrt_update_chip",
                                               hrefs["scl"], dest.stat().st_size, "ok", role)
                best = {"scene_id": sid, "date": dt, "chip": rel(dest, root),
                        "sha256": sha256_file(dest), "valid_ratio": round(ratio, 4),
                        "water_ratio": round(water, 4), "reused": False,
                        "cloud_cover": (it.get("properties") or {}).get("eo:cloud_cover")}
                if ratio >= 0.85:
                    break
            except Exception:  # noqa: BLE001
                continue
        picked[role] = best

    b_info, t_info = picked.get("winter_baseline"), picked.get("nrt_target")
    if not b_info or not t_info:
        rep = {"task_id": "T03-T05-mining-nrt", "generated_at": now_iso(), "as_of": as_of,
               "status": "gap", "picked": picked, "events": []}
        write_json(rep_p, rep)
        return rep

    def _load_idx(p: Path):
        with rasterio.open(p) as src:
            arr = src.read().astype("float32")
            nodata = src.nodata if src.nodata is not None else -32768
        scl = arr[-1].astype("int16")
        valid = np.isin(scl, [2, 4, 5, 6, 7]) & (arr[0] != nodata)
        opt = np.where(arr[:-1] != nodata, arr[:-1] / 10000.0, np.nan)
        blue, green, red, nir, swir1, _ = opt
        with np.errstate(all="ignore"):
            ndvi = (nir - red) / (nir + red)
            bsi = ((swir1 + red) - (nir + blue)) / ((swir1 + red) + (nir + blue))
            mndwi = (green - swir1) / (green + swir1)
            albedo = (blue + green + red + nir + swir1) / 5.0
        return {"valid": valid, "ndvi": ndvi, "bsi": bsi, "mndwi": mndwi, "albedo": albedo}

    b_arr = _load_idx(root / b_info["chip"])
    t_arr = _load_idx(root / t_info["chip"])
    common_valid = b_arr["valid"] & t_arr["valid"]
    common_ratio = round(float(common_valid.mean()), 4)
    with np.errstate(all="ignore"):
        d_bsi = t_arr["bsi"] - b_arr["bsi"]
        d_ndvi = t_arr["ndvi"] - b_arr["ndvi"]
        d_alb = t_arr["albedo"] - b_arr["albedo"]
    z = _robust_z(d_bsi, common_valid)
    cand = (common_valid & (d_bsi > 0.15) & (d_ndvi < -0.15) & (d_alb > 0.04)
            & (np.nan_to_num(t_arr["mndwi"], nan=0.0) <= 0.0)
            & (np.nan_to_num(z, nan=0.0) > 3.0))
    labels, count = ndimage.label(cand, structure=np.ones((3, 3)))
    min_px = int(np.ceil(0.5 * 10000 / 400))
    events = []
    for lab in range(1, count + 1):
        comp = labels == lab
        if int(comp.sum()) < min_px:
            continue
        geoms = _to_wgs84_geojson(comp, transform)
        if not geoms:
            continue
        from shapely.ops import unary_union
        from shapely.geometry import mapping
        g = unary_union(geoms)
        area_ha = round(float(comp.sum()) * 400.0 / 10000.0, 3)
        events.append({
            "type": "Feature",
            "geometry": mapping(g),
            "properties": {
                "event_id": f"NRT-MB-{t_info['date'].replace('-', '')}-{lab:03d}",
                "area_ha": area_ha,
                "baseline_date": b_info["date"],
                "target_date": t_info["date"],
                "d_bsi_mean": round(float(np.nanmean(d_bsi[comp])), 4),
                "d_ndvi_mean": round(float(np.nanmean(d_ndvi[comp])), 4),
                "note": "单对冬季同季基线近实时异常；仅作 E1 线索，需连续两期确认",
            },
        })
    write_json(nrt_dir / "nrt_candidates.geojson", {"type": "FeatureCollection", "features": events})
    rep = {
        "task_id": "T03-T05-mining-nrt",
        "generated_at": now_iso(),
        "as_of": as_of,
        "status": "candidate" if events else ("valid_clear" if common_ratio >= 0.70 else "degraded"),
        "window_rule": "冬季同季基线（2025-09-23/2025-12-16）vs 2026-09-23 后最近低云景",
        "picked": picked,
        "common_valid_ratio": common_ratio,
        "raw_candidate_pixels": int(cand.sum()),
        "events_count": len(events),
        "events": events[:20],
        "note": "独立近实时更新任务；不替换 2026-09-22 历史回放，单景 E1 线索需多期复核",
    }
    write_json(rep_p, rep)
    return rep


def fetch_mining_landsat_history(root: str | Path, adapter,
                                 run_dir: str | Path) -> dict[str, Any]:
    """从 MPC Landsat Collection 2 L2 检索矿带历史年度观测（含 QA 掩膜与标准缩放）。"""
    root = Path(root).resolve()
    run_dir = Path(run_dir)
    rep_p = run_dir / "landsat_history_report.json"
    if rep_p.is_file():
        try:
            prev = json.loads(rep_p.read_text(encoding="utf-8"))
            if prev.get("status") == "ok" and prev.get("years"):
                prev["reused_cached"] = True
                return prev
        except Exception:  # noqa: BLE001
            pass

    from mining_watch import fetch
    bbox = [120.15, 37.08, 120.36, 37.21]
    transform, H, W = fetch._grid_for(bbox, "EPSG:32651", 30)
    years_out = {}
    for yr in (2022, 2023, 2024):
        res = adapter.search_mpc(bbox, f"{yr}-05-01/{yr}-09-30",
                                 collection="landsat-c2-l2", max_items=15)
        items = sorted(res.get("items") or [],
                       key=lambda it: float((it.get("properties") or {}).get("eo:cloud_cover") or 100.0))
        if not items:
            years_out[str(yr)] = {"status": "gap", "items_found": 0}
            continue
        it = items[0]
        assets = it.get("assets") or {}
        try:
            qa, _ = adapter.read_cog_window(
                assets["qa_pixel"]["href"], "mpc", "EPSG:32651", transform, W, H,
                resampling="nearest", sign_mpc=True, dtype="float32")
            red_dn, _ = adapter.read_cog_window(
                assets["red"]["href"], "mpc", "EPSG:32651", transform, W, H,
                resampling="bilinear", sign_mpc=True, dtype="float32")
            nir_dn, _ = adapter.read_cog_window(
                assets["nir08"]["href"], "mpc", "EPSG:32651", transform, W, H,
                resampling="bilinear", sign_mpc=True, dtype="float32")
            swir_dn, _ = adapter.read_cog_window(
                assets["swir16"]["href"], "mpc", "EPSG:32651", transform, W, H,
                resampling="bilinear", sign_mpc=True, dtype="float32")
            qa_i = np.nan_to_num(qa, nan=1.0).astype("uint16")
            # Landsat C2 QA_PIXEL: bit0 fill, bit1 dilated cloud, bit2 cirrus, bit3 cloud, bit4 cloud shadow
            clear = (qa_i & ((1 << 0) | (1 << 1) | (1 << 2) | (1 << 3) | (1 << 4))) == 0
            red = np.where(clear & (red_dn > 0), red_dn * LANDSAT_SCALE + LANDSAT_OFFSET, np.nan)
            nir = np.where(clear & (nir_dn > 0), nir_dn * LANDSAT_SCALE + LANDSAT_OFFSET, np.nan)
            swir = np.where(clear & (swir_dn > 0), swir_dn * LANDSAT_SCALE + LANDSAT_OFFSET, np.nan)
            with np.errstate(all="ignore"):
                ndvi = (nir - red) / (nir + red)
                ndbi = (swir - nir) / (swir + nir)
            years_out[str(yr)] = {
                "status": "ok",
                "scene_id": it.get("id"),
                "platform": (it.get("properties") or {}).get("platform"),
                "date": str((it.get("properties") or {}).get("datetime") or "")[:10],
                "cloud_cover": (it.get("properties") or {}).get("eo:cloud_cover"),
                "valid_ratio": round(float(clear.mean()), 4),
                "ndvi_median": round(float(np.nanmedian(ndvi)), 4) if np.isfinite(ndvi).any() else None,
                "ndbi_median": round(float(np.nanmedian(ndbi)), 4) if np.isfinite(ndbi).any() else None,
                "scale_formula": f"{LANDSAT_SCALE} * DN + ({LANDSAT_OFFSET})",
            }
        except Exception as exc:  # noqa: BLE001
            years_out[str(yr)] = {"status": "failed", "scene_id": it.get("id"),
                                  "reason": f"{type(exc).__name__}: {exc}"}
    ok_years = sum(1 for v in years_out.values() if v.get("status") == "ok")
    doc = {
        "task_id": "T03-landsat-history",
        "generated_at": now_iso(),
        "status": "ok" if ok_years >= 2 else ("degraded" if ok_years == 1 else "gap"),
        "provider": "mpc_landsat_c2_l2",
        "years": years_out,
        "note": "Landsat C2 L2（30m）仅作历史趋势与跨传感器参考，不替代米级设备识别",
    }
    write_json(rep_p, doc)
    return doc


def classify_sea_quality_status(
    target_sea_px: int,
    covered_sea_px: int,
    valid_sea_px: int,
    events_count: int,
    min_usable_ratio: float = 0.30,
) -> dict[str, Any]:
    """根据原始海面像元分母与质检有效像元判定状态；有效像元为零绝不输出 valid_clear。"""
    if int(target_sea_px) <= 0:
        return {
            "status": "gap", "sea_valid_ratio": None, "coverage_ratio": None,
            "target_sea_px": 0, "covered_sea_px": int(covered_sea_px),
            "valid_sea_px": int(valid_sea_px), "reason": "empty_target_sea_mask",
        }
    t_px = int(target_sea_px)
    c_px = int(covered_sea_px)
    v_px = int(valid_sea_px)
    cov_ratio = round(c_px / t_px, 4)
    val_ratio = round(v_px / t_px, 4)
    if v_px <= 0:
        return {
            "status": "gap", "sea_valid_ratio": 0.0, "coverage_ratio": cov_ratio,
            "target_sea_px": t_px, "covered_sea_px": c_px, "valid_sea_px": 0,
            "reason": "zero_valid_sea_pixels",
        }
    if (v_px / t_px) < min_usable_ratio:
        return {
            "status": "candidate" if events_count > 0 else "degraded",
            "sea_valid_ratio": val_ratio, "coverage_ratio": cov_ratio,
            "target_sea_px": t_px, "covered_sea_px": c_px, "valid_sea_px": v_px,
            "reason": f"sea_valid_below_{min_usable_ratio}",
        }
    return {
        "status": "candidate" if events_count > 0 else "valid_clear",
        "sea_valid_ratio": val_ratio, "coverage_ratio": cov_ratio,
        "target_sea_px": t_px, "covered_sea_px": c_px, "valid_sea_px": v_px,
        "reason": None,
    }


def run_longkou_sea_sand_pilot(root: str | Path, adapter,
                               run_dir: str | Path,
                               as_of: str = "2026-12-08") -> dict[str, Any]:
    """T06 S5-4 近岸海砂实验分支（龙口海域：独立海面掩膜分母与质检前置，零有效记 gap）。"""
    root = Path(root).resolve()
    run_dir = Path(run_dir)
    out_dir = run_dir / "sea_sand_longkou"
    rep_p = out_dir / "sea_sand_report.json"
    if rep_p.is_file():
        try:
            prev = json.loads(rep_p.read_text(encoding="utf-8"))
            opt_prev = prev.get("optical") or {}
            sar_prev = prev.get("sar") or {}
            # 仅当包含完整质检分母字段且非旧 bug（valid_clear + sea_valid_ratio=0）才复用
            if (
                opt_prev.get("target_sea_px") is not None
                and sar_prev.get("status") != "failed"
                and not (opt_prev.get("status") == "valid_clear" and (opt_prev.get("valid_sea_px") or 0) == 0)
            ):
                prev["reused_cached"] = True
                return prev
        except Exception:  # noqa: BLE001
            pass

    out_dir.mkdir(parents=True, exist_ok=True)
    bbox = [120.35, 37.55, 120.60, 37.75]
    # 龙口西北部离岸水域边界（避开陆域岸滩，显式海面分母）
    offshore_lonlat = [
        [120.35, 37.64], [120.48, 37.65], [120.58, 37.70],
        [120.58, 37.75], [120.35, 37.75], [120.35, 37.64],
    ]
    from mining_watch import fetch
    from .mining import _to_wgs84_geojson, _robust_z
    from rasterio.features import rasterize
    from shapely.geometry import Polygon
    from shapely.ops import transform as shp_transform
    from pyproj import Transformer

    fetch.configure_transport(verbose=False)
    transform, H, W = fetch._grid_for(bbox, "EPSG:32651", 40)
    fwd = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
    sea_poly_utm = shp_transform(fwd.transform, Polygon(offshore_lonlat))
    target_sea_mask = rasterize(
        [(sea_poly_utm, 1)], out_shape=(H, W), transform=transform, fill=0, dtype="uint8"
    ).astype(bool)
    target_sea_px = int(target_sea_mask.sum())

    # 1) S2 光学水色/泥沙异常
    s2_res = adapter.search_earth_search(bbox, f"2026-11-01/{as_of}", max_items=20)
    s2_items = [it for it in (s2_res.get("items") or []) if fetch.overlap_fraction(it, bbox) >= 0.5]
    s2_items.sort(key=lambda it: float((it.get("properties") or {}).get("eo:cloud_cover") or 100.0))

    optical_summary: dict[str, Any] = {
        **classify_sea_quality_status(target_sea_px, 0, 0, 0),
        "events": [],
    }
    if s2_items:
        it = s2_items[0]
        try:
            green, _ = adapter.read_cog_window(fetch.asset_href(it, "green"), "earth_search",
                                               "EPSG:32651", transform, W, H, resampling="bilinear")
            red, _ = adapter.read_cog_window(fetch.asset_href(it, "red"), "earth_search",
                                             "EPSG:32651", transform, W, H, resampling="bilinear")
            swir, _ = adapter.read_cog_window(fetch.asset_href(it, "swir16"), "earth_search",
                                              "EPSG:32651", transform, W, H, resampling="bilinear")
            scl, _ = adapter.read_cog_window(fetch.asset_href(it, "scl"), "earth_search",
                                             "EPSG:32651", transform, W, H, resampling="nearest")
            with np.errstate(all="ignore"):
                mndwi = (green - swir) / (green + swir)
                ndti = (red - green) / (red + green)
            covered_sea = target_sea_mask & np.isfinite(scl)
            scl_i = np.nan_to_num(scl, nan=-1).astype("int16")
            valid_scl = np.isin(scl_i, [2, 4, 5, 6, 7])
            valid_sea = covered_sea & valid_scl & np.isfinite(mndwi) & (mndwi > 0.25) & np.isfinite(ndti)
            covered_sea_px = int(covered_sea.sum())
            valid_sea_px = int(valid_sea.sum())
            feats = []
            if valid_sea_px > 0:
                z = _robust_z(ndti, valid_sea)
                plume = valid_sea & (np.nan_to_num(z, nan=0.0) > 3.5) & (ndti > -0.05)
                labels, count = ndimage.label(plume, structure=np.ones((3, 3)))
                for lab in range(1, count + 1):
                    comp = labels == lab
                    if int(comp.sum()) < 10:
                        continue
                    geoms = _to_wgs84_geojson(comp, transform)
                    if not geoms:
                        continue
                    from shapely.ops import unary_union
                    from shapely.geometry import mapping
                    g = unary_union(geoms)
                    feats.append({
                        "type": "Feature", "geometry": mapping(g),
                        "properties": {
                            "event_id": f"RSFREE-S5-4-OPT-{lab:03d}",
                            "behavior_type": "nearshore_sea_sand",
                            "behavior_code": "S5-4",
                            "area_ha": round(float(comp.sum()) * 1600.0 / 10000.0, 2),
                            "ndti_z_max": round(float(np.nanmax(z[comp])), 2),
                            "observed_at": str((it.get("properties") or {}).get("datetime") or "")[:10],
                            "evidence_grade": "E1",
                            "note": "海面光学浑浊异常（缺潮位/AIS/测深，未确认海砂开采）",
                        },
                    })
            q = classify_sea_quality_status(target_sea_px, covered_sea_px, valid_sea_px, len(feats))
            optical_summary = {
                **q,
                "scene_id": it.get("id"),
                "date": str((it.get("properties") or {}).get("datetime") or "")[:10],
                "events": feats[:20],
                "events_count": len(feats),
            }
        except Exception as exc:  # noqa: BLE001
            optical_summary = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}",
                               "target_sea_px": target_sea_px, "events": []}

    # 2) S1 RTC 海面强散射雷达目标（同样基于 target_sea_mask 分母判质量）
    s1_res = adapter.search_mpc(bbox, f"2026-11-15/{as_of}", collection="sentinel-1-rtc", max_items=10)
    s1_items = s1_res.get("items") or []
    sar_summary: dict[str, Any] = {
        **classify_sea_quality_status(target_sea_px, 0, 0, 0),
        "targets": [],
    }
    if s1_items:
        it = s1_items[0]
        try:
            vv_lin, _ = adapter.read_cog_window(
                it["assets"]["vv"]["href"], "mpc", "EPSG:32651", transform, W, H,
                resampling="bilinear", sign_mpc=True, dtype="float32")
            vv_db = np.where(vv_lin > 0, 10.0 * np.log10(np.maximum(vv_lin, 1e-6)), np.nan).astype("float32")
            covered_sar = target_sea_mask & np.isfinite(vv_db)
            valid_sar = covered_sar & (vv_db > -40.0) & (vv_db < 15.0)
            targs = []
            count = 0
            if int(valid_sar.sum()) > 0:
                local_med = ndimage.uniform_filter(np.where(valid_sar, vv_db, -22.0), size=11)
                bright = valid_sar & (vv_db - local_med > 7.0) & (vv_db > -10.0)
                labels, count = ndimage.label(bright, structure=np.ones((3, 3)))
                to_wgs = Transformer.from_crs("EPSG:32651", "EPSG:4326", always_xy=True)
                for lab in range(1, min(count + 1, 31)):
                    comp = labels == lab
                    ys, xs = np.where(comp)
                    ux, uy = transform * (float(xs.mean()) + 0.5, float(ys.mean()) + 0.5)
                    lon, lat = to_wgs.transform(ux, uy)
                    targs.append({
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]},
                        "properties": {
                            "target_id": f"RSFREE-S5-4-SAR-{lab:03d}",
                            "behavior_type": "nearshore_sea_sand",
                            "behavior_code": "S5-4",
                            "vv_db_max": round(float(np.nanmax(vv_db[comp])), 2),
                            "observed_at": str((it.get("properties") or {}).get("datetime") or "")[:10],
                            "note": "海面雷达强散射目标（未剔除养殖区/航道船舶/礁石，缺 AIS/潮位）",
                        },
                    })
            qs = classify_sea_quality_status(target_sea_px, int(covered_sar.sum()), int(valid_sar.sum()), count)
            sar_summary = {
                **qs,
                "scene_id": it.get("id"),
                "date": str((it.get("properties") or {}).get("datetime") or "")[:10],
                "targets_count": count,
                "targets": targs,
            }
        except Exception as exc:  # noqa: BLE001
            sar_summary = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}",
                           "target_sea_px": target_sea_px, "targets": []}

    opt_date = optical_summary.get("date")
    sar_date = sar_summary.get("date")
    gap_days = None
    if opt_date and sar_date:
        from datetime import date
        gap_days = abs((date.fromisoformat(sar_date) - date.fromisoformat(opt_date)).days)

    all_feats = (optical_summary.get("events") or []) + (sar_summary.get("targets") or [])
    write_json(out_dir / "sea_sand_candidates.geojson", {"type": "FeatureCollection", "features": all_feats})
    doc = {
        "task_id": "T06-S5-4-sea-sand",
        "generated_at": now_iso(),
        "scope_id": "longkou_marine",
        "bbox_wgs84": bbox,
        "status": "degraded" if (optical_summary.get("status") != "gap" or sar_summary.get("status") != "gap") else "gap",
        "optical_sar_gap_days": gap_days,
        "optical": {k: v for k, v in optical_summary.items() if k != "events"},
        "sar": {k: v for k, v in sar_summary.items() if k != "targets"},
        "missing_independent_evidence": ["ais_vessel_tracks", "tide_gauge", "bathymetry_and_wave"],
        "note": "S5-4 实验分支已修复海面分母与零有效状态判定（零有效记 gap，绝不误报 valid_clear）；缺 AIS/潮位，SAR 强散射目标不计为采砂船",
    }
    write_json(rep_p, doc)
    return doc


def correlate_overpass_rainfall(root: str | Path, temporal_meta: dict[str, dict],
                                run_dir: str | Path) -> dict[str, Any]:
    """按实际卫星过境日期关联本地 Open-Meteo Archive 24h / 72h / 168h 过境前雨量，并输出逐河段水文站点对照表。"""
    root = Path(root).resolve()
    run_dir = Path(run_dir)
    climate_map = {
        "R-大沽夹河": root / "data/climate/dagujiahe/open_meteo.json",
        "R-五龙河": root / "data/climate/wulonghe/open_meteo.json",
        "R-界河": root / "data/climate/zhaoyuan/open_meteo.json",
        "R-王河": root / "data/climate/laizhou/open_meteo.json",
    }
    out = {}
    hydro_rows = []
    missing_measured = []
    for sid, tm in temporal_meta.items():
        cp = climate_map.get(sid)
        dt = tm.get("target_acquisition_date")
        row_base = {
            "segment_id": sid, "overpass_date": dt,
            "station_id": None, "upstream_downstream": None,
            "station_distance_km": None, "tz": "Asia/Shanghai", "datum": None,
            "precision": "daily_grid_pre_overpass",
            "water_level_measured": None,
        }
        if not cp or not cp.is_file() or not dt:
            missing_measured.append(sid)
            entry = {**row_base, "rain_24h_mm": None, "rain_72h_mm": None,
                     "rain_168h_mm": None, "source": None,
                     "note": "缺少对应日期的本地气象档案；模拟降雨不等于实测水位"}
            out[sid] = entry
            hydro_rows.append(entry)
            continue
        doc = json.loads(cp.read_text(encoding="utf-8"))
        daily = doc.get("daily") or {}
        times = daily.get("time") or []
        prec = daily.get("precipitation_sum") or []
        # 严格只取 <= overpass_date 的历史日数，绝不使用过境后雨量
        valid_pairs = [(t, prec[i]) for i, t in enumerate(times) if t <= dt and i < len(prec)]
        excluded_post = sum(1 for t in times if t > dt)
        missing_measured.append(sid)
        if not valid_pairs or valid_pairs[-1][0] != dt:
            entry = {**row_base, "rain_24h_mm": None, "rain_72h_mm": None,
                     "rain_168h_mm": None,
                     "excluded_post_overpass_days": excluded_post,
                     "all_rainfall_on_or_before_target": True,
                     "source": rel(cp, root),
                     "note": f"气候档案覆盖到 {times[-1] if times else None}，不含过境日 {dt}"}
            out[sid] = entry
            hydro_rows.append(entry)
            continue
        def _sum_pre_days(n: int) -> float:
            sl = [v for _, v in valid_pairs[-n:]]
            return round(sum(float(v or 0.0) for v in sl), 2)
        entry = {
            **row_base,
            "rain_24h_mm": _sum_pre_days(1),
            "rain_72h_mm": _sum_pre_days(3),
            "rain_168h_mm": _sum_pre_days(7),
            "excluded_post_overpass_days": excluded_post,
            "all_rainfall_on_or_before_target": True,
            "source": rel(cp, root),
            "provider": (doc.get("meta") or {}).get("provider"),
            "note": "基于过境前<=dt 格点日雨量档案（不使用过境后雨量）；仍缺水文站实测水位",
        }
        out[sid] = entry
        hydro_rows.append(entry)
    rep = {"generated_at": now_iso(), "segments": out}
    write_json(run_dir / "river_rainfall_correlation.json", rep)
    write_json(run_dir / "river_hydrology_table.json", {
        "generated_at": now_iso(),
        "all_segments_measured": False,
        "missing_measured_segments": missing_measured,
        "rows": hydro_rows,
        "note": "各河段过境时刻水文与气象核对表；模型格点雨量不替代实测水位",
    })
    return rep
