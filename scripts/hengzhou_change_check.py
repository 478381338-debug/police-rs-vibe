"""广西横州双样区（HZ-E-2026-001 河湾堆砂 / HZ-E-2026-002 茉莉花田负样本）
真实 Sentinel-2 L2A 双时相变化指标计算脚本（只读 Earth Search COG，不修改现有 API 契约）。

输出：
  - data/hengzhou_rs/change_metrics_20261129.json
  - data/hengzhou_rs/qc_hz_20241107_20261129.png
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import rasterio
from PIL import Image, ImageDraw
from pyproj import Transformer
from pystac_client import Client
from rasterio.enums import Resampling
from rasterio.mask import mask as rio_mask
from rasterio.warp import reproject
from rasterio.windows import from_bounds
from shapely.geometry import mapping, shape
from shapely.ops import transform as shp_transform

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import fetch as mw_fetch  # noqa: E402

HZ_DIR = ROOT / "data" / "hengzhou_rs"
STAC_URL = "https://earth-search.aws.element84.com/v1"
BBOX_WGS84 = (109.238, 22.670, 109.272, 22.692)


def _scale_s2(arr: np.ndarray, boa_applied: bool, pb_str: str | None) -> np.ndarray:
    out = arr.astype("float32")
    out[arr == 0] = np.nan
    out = out * 0.0001
    if not boa_applied:
        try:
            if pb_str and float(pb_str) >= 4.0:
                out = out - 0.1
        except ValueError:
            pass
    return np.clip(out, -0.05, 1.5)


def _read_scene(item) -> dict:
    boa = bool(item.properties.get("earthsearch:boa_offset_applied"))
    pb = item.properties.get("s2:processing_baseline")
    assets = item.assets
    with rasterio.Env(**mw_fetch._env()):
        with rasterio.open(mw_fetch._href(assets["red"].href)) as ref:
            crs = ref.crs
            to_utm = Transformer.from_crs("EPSG:4326", crs, always_xy=True).transform
            minx, miny = to_utm(BBOX_WGS84[0], BBOX_WGS84[1])
            maxx, maxy = to_utm(BBOX_WGS84[2], BBOX_WGS84[3])
            win = from_bounds(minx, miny, maxx, maxy, ref.transform).round_offsets().round_lengths()
            transform = ref.window_transform(win)
            h, w = int(win.height), int(win.width)
            red = _scale_s2(ref.read(1, window=win), boa, pb)

        def _read_match(key: str, is_scl: bool = False) -> np.ndarray:
            with rasterio.open(mw_fetch._href(assets[key].href)) as src:
                swin = from_bounds(minx, miny, maxx, maxy, src.transform).round_offsets().round_lengths()
                # 多扩 2 像元避免 20m->10m 边缘双线性插值缺失
                swin = rasterio.windows.Window(
                    max(0, swin.col_off - 2),
                    max(0, swin.row_off - 2),
                    min(src.width - max(0, swin.col_off - 2), swin.width + 4),
                    min(src.height - max(0, swin.row_off - 2), swin.height + 4),
                )
                raw = src.read(1, window=swin)
                st = src.window_transform(swin)
                arr_in = raw if is_scl else _scale_s2(raw, boa, pb)
                dst = np.zeros((h, w), dtype=arr_in.dtype)
                reproject(
                    source=arr_in,
                    destination=dst,
                    src_transform=st,
                    src_crs=src.crs,
                    dst_transform=transform,
                    dst_crs=crs,
                    src_nodata=0 if is_scl else np.nan,
                    dst_nodata=0 if is_scl else np.nan,
                    resampling=Resampling.nearest if is_scl else Resampling.bilinear,
                )
                return dst

        blue = _read_match("blue")
        green = _read_match("green")
        nir = _read_match("nir")
        swir16 = _read_match("swir16")
        scl = _read_match("scl", is_scl=True)
    # 陆地+水体有效像元：SCL in {4,5,6,7}
    valid = np.isin(scl, [4, 5, 6, 7]) & np.isfinite(red) & np.isfinite(nir) & np.isfinite(swir16)
    eps = 1e-6
    ndvi = np.where(valid, (nir - red) / (nir + red + eps), np.nan)
    bsi = np.where(valid, ((swir16 + red) - (nir + blue)) / ((swir16 + red) + (nir + blue) + eps), np.nan)
    mndwi = np.where(valid, (green - swir16) / (green + swir16 + eps), np.nan)
    ndti = np.where(valid, (red - green) / (red + green + eps), np.nan)
    rgb = np.stack([red, green, blue], axis=-1)
    rgb_u8 = np.clip(np.nan_to_num(rgb, nan=0.0) / 0.28 * 255.0, 0, 255).astype("uint8")
    return {
        "id": item.id,
        "date": str(item.datetime)[:10],
        "cloud_cover_pct": round(float(item.properties.get("eo:cloud_cover") or 0.0), 4),
        "boa_offset_applied": boa,
        "processing_baseline": pb,
        "crs": str(crs),
        "transform": transform,
        "shape": (h, w),
        "valid": valid,
        "scl": scl,
        "ndvi": ndvi,
        "bsi": bsi,
        "mndwi": mndwi,
        "ndti": ndti,
        "rgb": rgb_u8,
    }


def _poly_stats(scene: dict, geom_wgs84: dict) -> dict:
    from rasterio.features import geometry_mask

    to_utm = Transformer.from_crs("EPSG:4326", scene["crs"], always_xy=True).transform
    geom_utm = shp_transform(to_utm, shape(geom_wgs84))
    inside = ~geometry_mask([mapping(geom_utm)], out_shape=scene["shape"], transform=scene["transform"], all_touched=True)
    total_px = int(inside.sum())
    valid_px = inside & scene["valid"]
    n_valid = int(valid_px.sum())
    water_px = int((inside & (scene["scl"] == 6)).sum())
    land_valid = inside & np.isin(scene["scl"], [4, 5, 7]) & scene["valid"]

    def _med(arr: np.ndarray, m: np.ndarray) -> float | None:
        v = arr[m]
        v = v[np.isfinite(v)]
        return round(float(np.median(v)), 4) if v.size else None

    return {
        "total_px_10m": total_px,
        "valid_px_10m": n_valid,
        "valid_ratio": round(n_valid / total_px, 4) if total_px else None,
        "water_px_10m": water_px,
        "water_frac": round(water_px / n_valid, 4) if n_valid else None,
        "ndvi_median": _med(scene["ndvi"], valid_px),
        "bsi_median": _med(scene["bsi"], valid_px),
        "land_bsi_median": _med(scene["bsi"], land_valid),
        "land_ndvi_median": _med(scene["ndvi"], land_valid),
        "mndwi_median": _med(scene["mndwi"], valid_px),
        "ndti_water_median": _med(scene["ndti"], inside & (scene["scl"] == 6)),
    }


def main() -> int:
    mw_fetch.configure_transport(verbose=True)
    cat = Client.open(STAC_URL)
    base_item = next(iter(cat.search(collections=["sentinel-2-l2a"], ids=["S2A_49QCF_20241107_0_L2A"]).items()))
    curr_item = next(iter(cat.search(collections=["sentinel-2-l2a"], ids=["S2A_49QCF_20261129_0_L2A"]).items()))
    s_base = _read_scene(base_item)
    s_curr = _read_scene(curr_item)

    fc = json.loads((HZ_DIR / "candidates.geojson").read_text(encoding="utf-8"))
    results = []
    for feat in fc.get("features") or []:
        props = feat["properties"]
        b = _poly_stats(s_base, feat["geometry"])
        c = _poly_stats(s_curr, feat["geometry"])

        def _diff(k: str) -> float | None:
            if b.get(k) is None or c.get(k) is None:
                return None
            return round(c[k] - b[k], 4)

        results.append({
            "event_id": props["event_id"],
            "patch_id": props["patch_id"],
            "domain": props["domain"],
            "area_ha": props["area_ha"],
            "note": props["note"],
            "baseline": b,
            "current": c,
            "delta": {
                "ndvi": _diff("ndvi_median"),
                "bsi": _diff("bsi_median"),
                "land_bsi": _diff("land_bsi_median"),
                "land_ndvi": _diff("land_ndvi_median"),
                "mndwi": _diff("mndwi_median"),
                "water_frac": _diff("water_frac"),
                "ndti_water": _diff("ndti_water_median"),
            },
        })

    # 保存双时相 RGB 对比缩略图
    im_b = Image.fromarray(s_base["rgb"])
    im_c = Image.fromarray(s_curr["rgb"])
    w, h = im_b.size
    scale = 2
    im_b = im_b.resize((w * scale, h * scale), Image.NEAREST)
    im_c = im_c.resize((w * scale, h * scale), Image.NEAREST)
    canvas = Image.new("RGB", (w * scale * 2 + 12, h * scale + 32), (18, 22, 28))
    canvas.paste(im_b, (0, 32))
    canvas.paste(im_c, (w * scale + 12, 32))
    draw = ImageDraw.Draw(canvas)
    draw.text((8, 8), f"Baseline {s_base['date']} ({s_base['id']}) cloud={s_base['cloud_cover_pct']}%", fill=(230, 240, 250))
    draw.text((w * scale + 20, 8), f"Current {s_curr['date']} ({s_curr['id']}) cloud={s_curr['cloud_cover_pct']}%", fill=(230, 240, 250))
    png_path = HZ_DIR / "qc_hz_20241107_20261129.png"
    canvas.save(png_path)

    payload = {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "region": "hengzhou",
        "source": "Earth Search Sentinel-2 L2A (10 m; earthsearch:boa_offset_applied verified)",
        "bbox_wgs84": list(BBOX_WGS84),
        "baseline_scene": {k: s_base[k] for k in ("id", "date", "cloud_cover_pct", "boa_offset_applied", "processing_baseline", "crs")},
        "current_scene": {k: s_curr[k] for k in ("id", "date", "cloud_cover_pct", "boa_offset_applied", "processing_baseline", "crs")},
        "qc_image": png_path.name,
        "boundary": "同季双时相 10 m 光学光谱对比，仅用于跨区域迁移验证与负样本对照，不替代现场核查或违法定性。",
        "sites": results,
    }
    out_json = HZ_DIR / "change_metrics_20261129.json"
    out_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
