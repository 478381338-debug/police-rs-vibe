"""Stage 2 已知点真值目视核验切片（WP-1）。

对 `B-quarry-1/2` 周边 1 km × 1 km 范围，按指定日期导出 Sentinel-2 L2A
真彩（B04/B03/B02）与 SWIR 假彩（B12/B08/B04）切片，供人工/高分底图核验
“采石扩边/清表/堆料”还是“相邻农田农事活动”。

日期无当日景时在 ±window 天内取日期最近、云量最低、覆盖 AOI >=0.6 的景；
每期同时落 PNG（2%–98% 拉伸）与 3 波段 GeoTIFF，并在 summary.json 记录
实际景 ID、日期、云量与偏移天数。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_stage2_qc_slices.py \
    --sites B-quarry-1,B-quarry-2 \
    --dates 2025-04-25,2025-05-20,2025-06-11,2025-07-24 \
    --out data/yantai_stage2/qc_slices --half-km 0.5 --window-days 5
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SITES = {
    "B-quarry-1": (120.30465, 37.11278),
    "B-quarry-2": (120.33115, 37.11626),
}

TRUE_COLOR = ("red", "green", "blue")
SWIR_FALSE = ("swir22", "nir", "red")


def _bbox(lon: float, lat: float, half_km: float) -> list[float]:
    dlat = half_km / 111.32
    dlon = half_km / (111.32 * max(0.1, np.cos(np.deg2rad(lat))))
    return [lon - dlon, lat - dlat, lon + dlon, lat + dlat]


def _pick_item(items: list[dict], target: date, window_days: int) -> tuple[dict, int]:
    best = None
    for item in items:
        day = (item.get("properties") or {}).get("datetime") or ""
        try:
            item_day = date.fromisoformat(str(day)[:10])
        except ValueError:
            continue
        offset = abs((item_day - target).days)
        if offset > window_days:
            continue
        cloud = float((item.get("properties") or {}).get("eo:cloud_cover") or 100.0)
        key = (offset, cloud)
        if best is None or key < best[0]:
            best = (key, item, offset)
    if best is None:
        raise RuntimeError(f"{target} 前后 {window_days} 天无可用景")
    return best[1], best[2]


def _stretch(arr: np.ndarray) -> np.ndarray:
    finite = arr[np.isfinite(arr)]
    if not finite.size:
        return np.zeros(arr.shape, dtype=np.uint8)
    lo, hi = np.percentile(finite, [2.0, 98.0])
    if hi <= lo:
        hi = lo + 1e-6
    out = (arr - lo) / (hi - lo)
    out = np.clip(np.nan_to_num(out, nan=0.0), 0.0, 1.0)
    return (out * 255).astype(np.uint8)


def _write_png(path: Path, rgb: np.ndarray, title: str, scale: int = 1) -> None:
    from PIL import Image, ImageDraw

    image = Image.fromarray(np.transpose(rgb, (1, 2, 0)))
    if scale > 1:
        image = image.resize((image.width * scale, image.height * scale),
                             Image.Resampling.NEAREST)
    canvas = Image.new("RGB", (image.width, image.height + 18), (255, 255, 255))
    canvas.paste(image, (0, 18))
    draw = ImageDraw.Draw(canvas)
    draw.text((4, 3), title, fill=(0, 0, 0))
    cx, cy = image.width // 2, 18 + image.height // 2
    draw.line([(cx - 12, cy), (cx + 12, cy)], fill=(255, 0, 0), width=2)
    draw.line([(cx, cy - 12), (cx, cy + 12)], fill=(255, 0, 0), width=2)
    canvas.save(path)


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 2 已知点目视核验切片")
    parser.add_argument("--sites", default=",".join(SITES))
    parser.add_argument("--dates", required=True)
    parser.add_argument("--out", type=Path,
                        default=ROOT / "data" / "yantai_stage2" / "qc_slices")
    parser.add_argument("--half-km", type=float, default=0.5)
    parser.add_argument("--window-days", type=int, default=5)
    parser.add_argument("--max-cloud", type=float, default=60.0)
    parser.add_argument("--resolution", type=int, default=10)
    parser.add_argument("--png-scale", type=int, default=4,
                        help="PNG 放大倍数（最近邻），便于目视核验")
    args = parser.parse_args()

    from mining_watch import fetch, settings

    fetch.configure_transport()
    cfg = settings.load_config()
    args.out.mkdir(parents=True, exist_ok=True)
    wanted_sites = [s.strip() for s in args.sites.split(",") if s.strip()]
    dates = [s.strip() for s in args.dates.split(",") if s.strip()]
    summary = {"generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
               "sites": {}, "endpoint": cfg.stac_endpoint,
               "collection": cfg.collection, "half_km": args.half_km}
    for site in wanted_sites:
        if site not in SITES:
            raise SystemExit(f"未知站点 {site}；可选：{','.join(SITES)}")
        lon, lat = SITES[site]
        bbox = _bbox(lon, lat, args.half_km)
        summary["sites"][site] = {"center": [lon, lat], "bbox": bbox, "dates": {}}
        for day_text in dates:
            target = date.fromisoformat(day_text)
            start = (target - timedelta(days=args.window_days)).isoformat()
            end = (target + timedelta(days=args.window_days)).isoformat()
            try:
                items = fetch.search_items(
                    cfg.stac_endpoint, cfg.collection, bbox,
                    f"{start}/{end}", max_cloud=args.max_cloud)
                items = [it for it in items
                         if fetch.overlap_fraction(it, bbox) >= 0.6]
                item, offset = _pick_item(items, target, args.window_days)
                stack = fetch.read_stack([item], bbox,
                                         resolution=args.resolution, workers=1)
            except Exception as exc:  # noqa: BLE001 - 单日失败不阻断其他切片
                print(f"[qc] {site} {day_text} 失败：{exc}", flush=True)
                summary["sites"][site]["dates"][day_text] = {"error": str(exc)}
                continue
            bands = stack["bands"]
            observed = stack["dates"][0]
            prefix = f"{site}_{day_text}"
            for tag, order in (("truecolor", TRUE_COLOR),
                               ("swir_false", SWIR_FALSE)):
                rgb = np.stack([bands[b][0] for b in order])
                _write_png(args.out / f"{prefix}_{tag}.png",
                           _stretch(rgb), f"{site} {observed} {tag}",
                           scale=args.png_scale)
                profile = {
                    "driver": "GTiff", "height": rgb.shape[1],
                    "width": rgb.shape[2], "count": 3, "dtype": "float32",
                    "crs": stack["crs"], "transform": stack["transform"],
                    "nodata": np.nan, "compress": "deflate",
                }
                import rasterio

                with rasterio.open(args.out / f"{prefix}_{tag}.tif", "w",
                                   **profile) as ds:
                    ds.write(rgb.astype("float32"))
                    ds.update_tags(site=site, target_date=day_text,
                                   observed_date=observed,
                                   bands=",".join(order),
                                   scene_id=str(item.get("id")),
                                   scale_note="BOA offset 按供方元数据自动应用")
            props = item.get("properties") or {}
            summary["sites"][site]["dates"][day_text] = {
                "scene_id": item.get("id"),
                "observed_date": observed,
                "date_offset_days": offset,
                "cloud_cover": props.get("eo:cloud_cover"),
                "processing_baseline": props.get("_processing_baseline"),
                "scale_verified": props.get("_scale_verified"),
            }
            print(f"[qc] {site} {day_text} -> {observed} "
                  f"(offset={offset}d, cloud={props.get('eo:cloud_cover')})",
                  flush=True)
    (args.out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[qc] 完成 -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())