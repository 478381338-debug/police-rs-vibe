"""烟台试点：Sentinel-2 L2A 双时相 10 m 裸土/地表扰动检测（演示/筛查，不下执法结论）。"""
from __future__ import annotations
import argparse, json, os, re, sys, time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mining_watch import indices as mw_indices  # noqa: E402
from mining_watch.landcover import (  # noqa: E402
    classify_disturbance_patch,
    landcover_fractions,
    load_worldcover_grid,
    patch_morphology,
)

# Windows 中文路径下 GDAL 的 CA 路径无法解码；必须在 import rasterio 前指定 ASCII 证书。
_CA = r"C:\Users\lenovo\cacert.pem"
if Path(_CA).exists():
    for _k in ("GDAL_CURL_CA_BUNDLE", "PROJ_CURL_CA_BUNDLE", "GDAL_HTTP_CAINFO"):
        os.environ[_k] = _CA

import numpy as np
import requests
import rasterio
from rasterio.features import shapes, geometry_mask
from rasterio.transform import from_bounds
from rasterio.warp import transform_bounds, transform as warp_transform, transform_geom, reproject, Resampling
from rasterio.windows import from_bounds as window_from_bounds
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from shapely.geometry import shape, mapping

STAC = "https://planetarycomputer.microsoft.com/api/stac/v1"
ITEMS = {
    "now": "S2C_MSIL2A_20261111T024931_R132_T51STB_20261111T055708",
    "base": "S2B_MSIL2A_20231102T024849_R132_T51STB_20231102T061854",
}
BANDS = ["B02", "B03", "B04", "B08", "B11", "SCL"]
VALID_SCL = {4, 5, 6, 7}

# 系统代理会让 STAC 请求卡在 SSL handshake；显式绕开代理。
SESSION = requests.Session()
SESSION.trust_env = False
SESSION.headers.update({"User-Agent": "police-rs-p07-detect/1.0"})


def item_date(item_id: str) -> str | None:
    match = re.search(r"(20\d{2})(\d{2})(\d{2})T", item_id)
    if not match:
        return None
    return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"


def latest_item(bbox: list[float], max_cloud: float = 40.0) -> dict:
    """在 STAC 中按时间倒序取最新可用景；先查 180 天，没有再放宽到两年。"""
    for days in (180, 730):
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=days)
        payload = {
            "collections": ["sentinel-2-l2a"],
            "bbox": bbox,
            "datetime": f"{start:%Y-%m-%dT%H:%M:%SZ}/{end:%Y-%m-%dT%H:%M:%SZ}",
            "limit": 30,
            "query": {"eo:cloud_cover": {"lt": max_cloud}},
            "sortby": [{"field": "datetime", "direction": "desc"}],
        }
        resp = SESSION.post(f"{STAC}/search", json=payload, timeout=90)
        resp.raise_for_status()
        features = resp.json().get("features") or []
        if features:
            best = features[0]
            print(f"latest item {best['id']} {best['properties'].get('datetime')} "
                  f"cloud={best['properties'].get('eo:cloud_cover')} ({days}d window)", flush=True)
            return best
    raise SystemExit("近两年没有满足云量条件的 Sentinel-2 L2A 景")


def signed_urls(item_id: str) -> dict[str, str]:
    item = SESSION.get(f"{STAC}/collections/sentinel-2-l2a/items/{item_id}",
                       timeout=60).json()
    out = {}
    for b in BANDS:
        href = (item.get("assets") or {}).get(b, {}).get("href")
        if not href:
            raise RuntimeError(f"{item_id} 缺少波段 {b} 的 asset href")
        last = ""
        for attempt in range(5):
            resp = SESSION.get(
                "https://planetarycomputer.microsoft.com/api/sas/v1/sign",
                params={"href": href}, timeout=60,
            )
            if resp.ok:
                signed = resp.json().get("href")
                if signed:
                    out[b] = signed
                    time.sleep(3.5)  # Planetary Computer 签名接口约 10 次/分钟
                    break
                last = f"响应缺少 href：{resp.text[:160]}"
            else:
                last = f"HTTP {resp.status_code}：{resp.text[:160]}"
                if resp.status_code == 429:
                    m = re.search(r"in (\d+) seconds", resp.text)
                    time.sleep((int(m.group(1)) if m else 15) + 1)
                    continue
            time.sleep(2.0 * (attempt + 1))
        else:
            raise RuntimeError(f"{item_id} 波段 {b} 签名失败（已重试）：{last}")
    return out


def read_band(url: str, bbox: list[float], width: int, height: int,
              dst_transform, resampling=Resampling.bilinear) -> np.ndarray:
    with rasterio.open(url) as ds:
        b = transform_bounds("EPSG:4326", ds.crs, *bbox)
        win = window_from_bounds(*b, transform=ds.transform).round_offsets().round_lengths()
        src = ds.read(1, window=win, boundless=True, fill_value=0)
        dst = np.zeros((height, width), dtype=np.float32)
        reproject(src, dst, src_transform=ds.window_transform(win), src_crs=ds.crs,
                  dst_transform=dst_transform, dst_crs="EPSG:32651",
                  resampling=resampling, src_nodata=0, dst_nodata=0)
    return dst


def stretch(rgb: np.ndarray) -> np.ndarray:
    out = np.zeros_like(rgb, dtype=np.float32)
    for i in range(3):
        ch = rgb[..., i]
        v = ch[np.isfinite(ch)]
        lo, hi = np.percentile(v, [2, 98]) if v.size else (0, 1)
        out[..., i] = np.clip((ch - lo) / max(hi - lo, 1e-6), 0, 1)
    return np.clip(out ** 0.9, 0, 1)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bbox", default=None)
    ap.add_argument("--now-item", default="latest",
                    help="latest/auto 自动取最新景，或填写完整 S2 产品 ID")
    ap.add_argument("--base-item", default=None, help="基线景 ID；缺省用内置基线")
    ap.add_argument("--max-cloud", type=float, default=40.0,
                    help="自动取最新景时的云量上限（%%）")
    ap.add_argument("--dbsi", type=float, default=0.12)
    ap.add_argument("--dndvi", type=float, default=-0.10)
    ap.add_argument("--min-bsi", type=float, default=0.0,
                    help="当前地物 BSI 下限；0 表示只用变化量，避免把已恢复的农田误排")
    ap.add_argument("--dl", type=float, default=0.02)
    ap.add_argument("--out", default="data/yantai_rs")
    ap.add_argument("--worldcover-dir", default="data/landcover")
    ap.add_argument("--reprocess-npz", default=None,
                    help="可选：直接基于已有 analysis.npz（及同目录 before.png/after.png）重算图斑与地类/大棚抑制")
    args = ap.parse_args()
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    started = time.time()

    src_summary = {}
    if args.reprocess_npz:
        npz_path = Path(args.reprocess_npz)
        if not npz_path.is_file():
            raise SystemExit(f"找不到 analysis.npz：{npz_path}")
        try:
            src_summary = json.loads((npz_path.parent / "summary.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            src_summary = {}

    if args.bbox:
        bbox = [float(x) for x in args.bbox.split(",")]
    elif src_summary.get("bbox_wgs84"):
        bbox = [float(x) for x in src_summary["bbox_wgs84"]]
    else:
        bbox = [120.355, 37.195, 120.415, 37.245]

    ub = transform_bounds("EPSG:4326", "EPSG:32651", *bbox)
    width = max(1, round((ub[2] - ub[0]) / 10))
    height = max(1, round((ub[3] - ub[1]) / 10))
    tr = from_bounds(*ub, width, height)

    now_cloud = None
    refl = None
    if args.reprocess_npz:
        z = np.load(npz_path)
        valid = z["valid"]
        height, width = valid.shape
        tr = from_bounds(*ub, width, height)
        bsi_now, bsi_base = z["bsi_now"], z["bsi_base"]
        ndvi_now, ndvi_base = z["ndvi_now"], z["ndvi_base"]
        d_bsi, d_ndvi = z["d_bsi"], z["d_ndvi"]
        lum_now, lum_base = z["lum_now"], z["lum_base"]
        d_pgi = (z["pgi_now"] - z["pgi_base"]) if ("pgi_now" in z and "pgi_base" in z) else None
        d_ngi = (z["ngi_now"] - z["ngi_base"]) if ("ngi_now" in z and "ngi_base" in z) else None
        if src_summary.get("items"):
            ITEMS.update(src_summary["items"])
        # 旧 summary 的 dates 可能把整景产品 ID 写进 base；统一回落为 YYYY-MM-DD
        raw_dates = src_summary.get("dates") or {}
        dates = {
            "now": item_date(raw_dates.get("now") or "") or item_date(ITEMS["now"]),
            "base": item_date(raw_dates.get("base") or "") or item_date(ITEMS["base"]),
        }
        now_cloud = src_summary.get("now_cloud_pct")
        print(f"reprocess npz={npz_path} ({width}x{height} @10m)", flush=True)
    else:
        if args.now_item.lower() in ("latest", "auto"):
            best = latest_item(bbox, args.max_cloud)
            ITEMS["now"] = best["id"]
            now_cloud = best["properties"].get("eo:cloud_cover")
        else:
            ITEMS["now"] = args.now_item
        ITEMS["base"] = args.base_item or ITEMS["base"]
        dates = {"now": item_date(ITEMS["now"]), "base": item_date(ITEMS["base"])}
        print(f"now={ITEMS['now']} ({dates['now']}) base={ITEMS['base']} ({dates['base']})", flush=True)
        print(f"AOI {bbox} -> {width}x{height} @10m", flush=True)

        data = {}
        for tag, item in ITEMS.items():
            urls = signed_urls(item)
            data[tag] = {}
            for b in BANDS:
                t = time.time()
                arr = read_band(urls[b], bbox, width, height, tr,
                                Resampling.nearest if b == "SCL" else Resampling.bilinear)
                data[tag][b] = arr
                print(f"{tag} {b} {arr.shape} {time.time()-t:.1f}s", flush=True)

        refl = {}
        for tag in ITEMS:
            refl[tag] = {}
            for b in ["B02", "B03", "B04", "B08", "B11"]:
                # Sentinel-2 L2A BOA: DN*0.0001 - 0.1；负值截到 0。
                refl[tag][b] = np.clip(data[tag][b] * 0.0001 - 0.1, 0, 1)

        def indices(t):
            b2, b3, b4, b8, b11 = (refl[t]["B02"], refl[t]["B03"], refl[t]["B04"], refl[t]["B08"], refl[t]["B11"])
            bsi = ((b11 + b4) - (b8 + b2)) / np.maximum((b11 + b4) + (b8 + b2), 1e-6)
            ndvi = (b8 - b4) / np.maximum(b8 + b4, 1e-6)
            band_dict = {"blue": b2, "green": b3, "red": b4, "nir": b8, "swir16": b11}
            pgi_val = mw_indices.pgi(band_dict)
            ngi_val = mw_indices.ngi(band_dict)
            return bsi, ndvi, pgi_val, ngi_val

        bsi_now, ndvi_now, pgi_now, ngi_now = indices("now")
        bsi_base, ndvi_base, pgi_base, ngi_base = indices("base")
        scl_now, scl_base = data["now"]["SCL"], data["base"]["SCL"]
        valid = (np.isin(scl_now, list(VALID_SCL)) & np.isin(scl_base, list(VALID_SCL))
                 & (scl_now != 6) & (scl_base != 6))
        d_bsi = bsi_now - bsi_base
        d_ndvi = ndvi_now - ndvi_base
        d_pgi = pgi_now - pgi_base
        d_ngi = ngi_now - ngi_base
        lum_now = 0.2126 * refl["now"]["B04"] + 0.7152 * refl["now"]["B03"] + 0.0722 * refl["now"]["B02"]
        lum_base = 0.2126 * refl["base"]["B04"] + 0.7152 * refl["base"]["B03"] + 0.0722 * refl["base"]["B02"]

    landcover = load_worldcover_grid(bbox, width, height, tr, root=Path(args.worldcover_dir))
    print(f"worldcover={'yes' if landcover is not None else 'no'}", flush=True)

    mask = valid & (d_bsi > args.dbsi) & (d_ndvi < args.dndvi) & (bsi_now > args.min_bsi) & (lum_now - lum_base > args.dl)
    condition_counts = {
        "valid": int(valid.sum()),
        "dbsi": int((valid & (d_bsi > args.dbsi)).sum()),
        "dndvi": int((valid & (d_ndvi < args.dndvi)).sum()),
        "bsi": int((valid & (bsi_now > args.min_bsi)).sum()),
        "lum": int((valid & (lum_now - lum_base > args.dl)).sum()),
        "mask_raw": int(mask.sum()),
    }
    m = Image.fromarray((mask * 255).astype("uint8")).filter(ImageFilter.MinFilter(3)).filter(ImageFilter.MaxFilter(3))
    mask = np.asarray(m) > 128
    condition_counts["mask_clean"] = int(mask.sum())
    print("COND", json.dumps(condition_counts, ensure_ascii=False), flush=True)
    if not args.reprocess_npz:
        np.savez_compressed(
            out / "analysis.npz", valid=valid, bsi_now=bsi_now, bsi_base=bsi_base,
            ndvi_now=ndvi_now, ndvi_base=ndvi_base, d_bsi=d_bsi, d_ndvi=d_ndvi,
            lum_now=lum_now, lum_base=lum_base, pgi_now=pgi_now, pgi_base=pgi_base,
            ngi_now=ngi_now, ngi_base=ngi_base,
        )

    patches = []
    for geom, value in shapes(mask.astype("uint8"), transform=tr):
        # 只对前景（变化像元=1）矢量化；背景连通区不得进入候选。
        if value != 1:
            continue
        g = shape(geom)
        geom_area = g.area
        if geom_area < 1000 or geom_area > 1_000_000:
            continue
        # 在真实图斑内统计，不用质心邻域近似。
        inside = geometry_mask([mapping(g)], out_shape=(height, width), transform=tr,
                               invert=True, all_touched=False)
        inside &= mask
        px = int(inside.sum())
        if px <= 0:
            continue
        area_ha = px * 100.0 / 10000.0
        c = g.centroid
        lon, lat = warp_transform("EPSG:32651", "EPSG:4326", [c.x], [c.y])
        disp = transform_geom("EPSG:32651", "EPSG:4326", mapping(g), precision=8)
        minx, miny, maxx, maxy = g.bounds
        lon0, lat0 = warp_transform("EPSG:32651", "EPSG:4326", [minx, maxx], [miny, maxy])
        lon_w = [float(min(lon0[0], lon0[1])), float(max(lon0[0], lon0[1]))]
        lat_w = [float(min(lat0[0], lat0[1])), float(max(lat0[0], lat0[1]))]
        d_bsi_px = float(np.nanmean(d_bsi[inside]))
        d_ndvi_px = float(np.nanmean(d_ndvi[inside]))
        d_lum_px = float(np.nanmean((lum_now - lum_base)[inside]))
        d_pgi_px = float(np.nanmean(d_pgi[inside])) if d_pgi is not None and np.isfinite(d_pgi[inside]).any() else None
        d_ngi_px = float(np.nanmean(d_ngi[inside])) if d_ngi is not None and np.isfinite(d_ngi[inside]).any() else None
        morph = patch_morphology(g)
        lc_fracs = (
            landcover_fractions(landcover, inside)
            if landcover is not None
            else {"cropland_frac": None, "vegetated_frac": None, "bare_landcover_frac": None,
                  "built_frac": None, "water_frac": None, "landcover_n": 0}
        )
        cls_info = classify_disturbance_patch(
            lc_fracs=lc_fracs,
            morph=morph,
            d_pgi=d_pgi_px,
            d_ngi=d_ngi_px,
            d_lum=d_lum_px,
        )
        patches.append({
            "area_ha": round(area_ha, 2),
            "area_ha_geom": round(geom_area / 10000.0, 2),
            "pixel_count": px,
            "center_lonlat": [round(float(lon[0]), 5), round(float(lat[0]), 5)],
            "bbox_wgs84": [round(lon_w[0], 5), round(lat_w[0], 5), round(lon_w[1], 5), round(lat_w[1], 5)],
            "d_bsi": round(d_bsi_px, 3),
            "d_ndvi": round(d_ndvi_px, 3),
            "d_lum": round(d_lum_px, 3),
            "d_pgi": round(d_pgi_px, 3) if d_pgi_px is not None else None,
            "d_ngi": round(d_ngi_px, 3) if d_ngi_px is not None else None,
            **lc_fracs,
            **morph,
            **cls_info,
            # 这是规则评分，不是概率；未做样本校准，页面不得称“置信度”。
            "rule_score": round(min(0.96, 0.6 + min(0.2, area_ha / 50000) + max(0, d_bsi_px) * 0.4), 2),
            "geometry": disp,
            "geometry_utm": mapping(g),
            "crs_analysis": "EPSG:32651",
            "crs_display": "EPSG:4326",
        })
    patches.sort(key=lambda x: x["area_ha"], reverse=True)
    for i, p in enumerate(patches, 1):
        p["id"] = f"YT-{i:03d}"

    # RGB 与叠加图
    if refl is not None:
        rgb_now = stretch(np.dstack([refl["now"]["B04"], refl["now"]["B03"], refl["now"]["B02"]]))
        rgb_base = stretch(np.dstack([refl["base"]["B04"], refl["base"]["B03"], refl["base"]["B02"]]))
        Image.fromarray((rgb_now * 255).astype("uint8")).save(out / "after.png")
        Image.fromarray((rgb_base * 255).astype("uint8")).save(out / "before.png")
        ov = Image.fromarray((rgb_now * 255).astype("uint8"))
    else:
        src_dir = Path(args.reprocess_npz).parent
        for fn in ("before.png", "after.png"):
            src_img = src_dir / fn
            dst_img = out / fn
            if src_img.is_file() and src_img.resolve() != dst_img.resolve():
                dst_img.write_bytes(src_img.read_bytes())
        after_img = out / "after.png"
        ov = Image.open(after_img).convert("RGB") if after_img.is_file() else Image.new("RGB", (width, height), (24, 30, 38))

    try:
        font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 18)
    except Exception:
        font = ImageFont.load_default()
    d = ImageDraw.Draw(ov)
    for p in patches[:20]:
        g = shape(p["geometry_utm"]); minx, miny, maxx, maxy = g.bounds
        px0 = (minx - ub[0]) / (ub[2] - ub[0]) * width; px1 = (maxx - ub[0]) / (ub[2] - ub[0]) * width
        py0 = (ub[3] - maxy) / (ub[3] - ub[1]) * height; py1 = (ub[3] - miny) / (ub[3] - ub[1]) * height
        color = (148, 163, 184) if p.get("suppressed") else (255, 45, 45)
        text_color = (203, 213, 225) if p.get("suppressed") else (255, 255, 0)
        d.rectangle([px0, py0, px1, py1], outline=color, width=2 if p.get("suppressed") else 3)
        d.text((px0 + 3, py0 + 1), p["id"], fill=text_color, font=font)
    ov.save(out / "overlay.png")

    heat = np.clip((d_bsi + 0.1) / 0.5, 0, 1)
    Image.fromarray((heat * 255).astype("uint8")).save(out / "diff_bsi.png")

    def _write_fc(path: Path, subset: list[dict]) -> None:
        fc = {"type": "FeatureCollection", "features": [
            {"type": "Feature", "properties": {k: v for k, v in p.items() if k != "geometry"}, "geometry": p["geometry"]}
            for p in subset
        ]}
        path.write_text(json.dumps(fc, ensure_ascii=False, indent=2), encoding="utf-8")

    _write_fc(out / "patches.geojson", patches)
    retained = [p for p in patches if not p.get("suppressed")]
    suppressed = [p for p in patches if p.get("suppressed")]
    _write_fc(out / "mine_patches.geojson", retained)
    _write_fc(out / "suppressed_patches.geojson", suppressed)

    layer_counts: dict[str, dict[str, float | int]] = {}
    for p in patches:
        lyr = str(p.get("layer") or "uncertain")
        bucket = layer_counts.setdefault(lyr, {"count": 0, "area_ha": 0.0})
        bucket["count"] += 1
        bucket["area_ha"] = round(float(bucket["area_ha"]) + float(p["area_ha"]), 2)
    raw_area_ha = round(sum(float(p["area_ha"]) for p in patches), 2)
    suppressed_area_ha = round(sum(float(p["area_ha"]) for p in suppressed), 2)
    retained_area_ha = round(sum(float(p["area_ha"]) for p in retained), 2)

    summary = {
        "region": "烟台莱州—招远矿山集中区试点",
        "bbox_wgs84": bbox,
        "dates": dates,
        "items": ITEMS,
        "now_cloud_pct": now_cloud,
        "params": {
            "dbsi": args.dbsi,
            "dndvi": args.dndvi,
            "min_bsi": args.min_bsi,
            "dl": args.dl,
            "max_cloud": args.max_cloud,
        },
        "resolution_m": 10,
        "algorithm": f"BSI/NDVI 双时相变化 + SCL 云/水掩膜 + WorldCover/大棚形态抑制作业；dBSI>{args.dbsi} 且 dNDVI<{args.dndvi}",
        "worldcover_applied": landcover is not None,
        "valid_pixels": int(valid.sum()),
        "condition_counts": condition_counts,
        "anomaly_pixels": int(mask.sum()),
        "anomaly_area_ha": round(float(mask.sum()) * 100 / 10000, 1),
        "rule_score_note": "规则评分未做概率校准，仅用于排序，不代表违法概率。",
        "patch_count": len(patches),
        "retained_patch_count": len(retained),
        "retained_area_ha": retained_area_ha,
        "suppressed_patch_count": len(suppressed),
        "suppressed_area_ha": suppressed_area_ha,
        "suppression_rate_area": round(suppressed_area_ha / raw_area_ha, 4) if raw_area_ha else 0.0,
        "layer_counts": layer_counts,
        "patches": patches[:20],
        "disclaimer": "仅为公开卫星影像的疑似地表扰动筛查，不能据此认定违法采矿；需人工复核和现场核查。",
        "elapsed_s": round(time.time() - started, 1),
    }
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    # 保留启动时写入的 params/started_at，只补运行结果，供页面回看这次识别。
    run_meta = {}
    try:
        run_meta = json.loads((out / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    run_meta.update({
        "id": run_meta.get("id") or out.name,
        "status": "done",
        "finished_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "dates": dates,
        "items": ITEMS,
        "patch_count": len(patches),
        "elapsed_s": summary["elapsed_s"],
    })
    (out / "run.json").write_text(json.dumps(run_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "patches"}, ensure_ascii=False, indent=2), flush=True)
    print("TOP", json.dumps([{k: p[k] for k in ("id", "area_ha", "center_lonlat", "d_bsi", "d_ndvi", "rule_score")} for p in patches[:8]], ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
