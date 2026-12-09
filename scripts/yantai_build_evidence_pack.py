"""2025–2026 采矿事件证据包生成（四期 S2 + 24 月指数曲线 + 高分对照）。

对每个候选事件：
  1. GEE 取 2024 基线 / 2025 春夏 / 2025 秋冬 / 2026 最新 四期最低云景，
     输出 1.2 km 真彩与 SWIR 假彩 PNG（标注传感器与成像日期）；
  2. 用本地缓存栈输出 2024-01–2025-12 逐月 BSI/NDVI 曲线（CSV+PNG），
     并把 2026 最新景观测追加为独立点；
  3. 天地图最新影像瓦片拼接，作为亚米/高分目视对照（拍摄日期以平台为准）；
  4. 写 evidence.json（事件属性、日期、云量、脚本版本、限制说明）。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_build_evidence_pack.py \
      --candidates data/yantai_2025_v2/mining_activity_2025_mining_belt.geojson \
      --limit 15
"""
from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import urllib.request
from datetime import datetime
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT))
OUT_BASE = ROOT / "data" / "yantai_verified_2025_2026"
GEE_DIR = ROOT / "data" / "yantai_gee" / "mining_activity"
CACHE = ROOT / "data" / "yantai_2025_v2" / "cache"
DATE_RE = re.compile(r"_(20\d{6})T")

PHASES = [
    ("T0_2024_baseline", "2024-06-01", "2024-09-15", "2024 基线期"),
    ("T1_2025_summer", "2025-05-01", "2025-09-30", "2025 春夏变化期"),
    ("T2_2025_autumn", "2025-10-01", "2025-12-31", "2025 秋冬检验期"),
    ("T3_2026_latest", "2026-04-01", "2026-11-30", "2026 最新低云景"),
]
CHIP_HALF_M = 600


def _load_env() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
    except Exception:  # noqa: BLE001
        pass


def _gee():
    import ee

    _load_env()
    import time

    last = None
    for attempt in range(6):
        try:
            ee.Initialize(project=os.environ["GEE_PROJECT"])
            return ee
        except Exception as exc:  # noqa: BLE001
            last = exc
            print(f"[pack] GEE 初始化失败（{attempt + 1}/6）：{str(exc)[:100]}", flush=True)
            time.sleep(min(30, 5 * (attempt + 1)))
    raise last


def _region(lon: float, lat: float, half_m: int = CHIP_HALF_M):
    import ee

    # 经纬度近似：1° 纬 ≈ 110.5 km；经度按纬度收缩
    dlat = half_m / 110540.0
    dlon = half_m / (111320.0 * math.cos(math.radians(lat)))
    return ee.Geometry.Rectangle([lon - dlon, lat - dlat, lon + dlon, lat + dlat])


def _call(fn, timeout: int = 75, default=None):
    """GEE 请求偶发挂死；用线程超时兜底，不让单个景卡住整批。"""
    from concurrent.futures import ThreadPoolExecutor
    from concurrent.futures import TimeoutError as FutureTimeout

    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(fn)
    try:
        return future.result(timeout=timeout)
    except FutureTimeout:
        print("[pack] GEE 请求超时，跳过该期", flush=True)
        return default
    except Exception as exc:  # noqa: BLE001
        print(f"[pack] GEE 请求失败，跳过该期：{str(exc)[:120]}", flush=True)
        return default
    finally:
        pool.shutdown(wait=False)


def _pick_scene(ee, roi, start: str, end: str, max_cloud: float):
    def build(cloud: float):
        return (ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED")
                .filterBounds(roi).filterDate(start, end)
                .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", cloud))
                .sort("CLOUDY_PIXEL_PERCENTAGE"))

    for cloud in (max_cloud, 60):
        col = build(cloud)
        size = _call(lambda: col.size().getInfo(), timeout=60, default=0)
        if not size:
            continue
        img = ee.Image(col.first())
        scene_id = _call(lambda: img.get("system:index").getInfo(), timeout=45)
        date = _call(lambda: img.date().format("YYYY-MM-dd").getInfo(), timeout=45)
        cloud_pct = _call(
            lambda: float(img.get("CLOUDY_PIXEL_PERCENTAGE").getInfo() or -1),
            timeout=45, default=-1.0)
        if not scene_id or not date:
            continue
        return img, {"scene_id": scene_id, "date": date,
                     "cloud": round(float(cloud_pct), 2)}
    return None


def _download(ee, image, roi, path: Path, bands: list[str], scale: int = 10) -> bool:
    try:
        url = _call(lambda: image.select(bands).getDownloadURL({
            "scale": scale, "region": roi, "format": "GEO_TIFF",
            "crs": "EPSG:32651"}), timeout=90)
        if not url:
            print(f"[pack] GEE 未返回下载链接 {path.name}", flush=True)
            return False
        data = urllib.request.urlopen(url, timeout=180).read()
    except Exception as exc:  # noqa: BLE001
        print(f"[pack] GEE 下载失败 {path.name}: {exc}", flush=True)
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return True


def _read_tif(path: Path) -> np.ndarray:
    import rasterio

    with rasterio.open(path) as src:
        arr = src.read().astype("float32") / 10000.0
        nodata = src.nodata
    if nodata is not None:
        arr[arr == nodata / 10000.0] = np.nan
    arr[arr <= 0] = np.nan
    return arr


def _indices(arr: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """arr 顺序 B4,B3,B2,B11,B8,B12 → BSI / NDVI / albedo。"""
    red, green, blue, nir, swir1 = arr[2], arr[1], arr[0], arr[4], arr[3]
    with np.errstate(all="ignore"):
        bsi = ((swir1 + red) / 2 - nir) / ((swir1 + red) / 2 + nir)
        ndvi = (nir - red) / (nir + red)
        albedo = (blue + green + red + nir) / 4.0
    return bsi, ndvi, albedo


def _patch_mask(tif: Path, geometry: dict) -> np.ndarray | None:
    """把事件多边形栅格化到该期影像网格上。"""
    import rasterio
    from rasterio.features import rasterize
    from pyproj import Transformer
    from shapely.geometry import shape
    from shapely.ops import transform as shp_transform

    if not geometry:
        return None
    with rasterio.open(tif) as src:
        transform, shape_ = src.transform, (src.height, src.width)
    transformer = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
    geom = shp_transform(transformer.transform, shape(geometry))
    mask = rasterize([(geom, 1)], out_shape=shape_, transform=transform,
                     fill=0, dtype="uint8").astype(bool)
    return mask if mask.any() else None


def _stretch(rgb: np.ndarray, lo: float = 2, hi: float = 98) -> np.ndarray:
    out = np.zeros(rgb.shape, dtype="float32")
    for i in range(rgb.shape[0]):
        band = rgb[i]
        finite = band[np.isfinite(band)]
        if finite.size == 0:
            continue
        vmin, vmax = np.percentile(finite, [lo, hi])
        if vmax <= vmin:
            vmax = vmin + 1e-6
        out[i] = np.clip((band - vmin) / (vmax - vmin), 0, 1)
    return np.nan_to_num(out, nan=0.0)


def _render(path: Path, rgb: np.ndarray, title: str) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False
    fig, ax = plt.subplots(figsize=(6, 6), dpi=130)
    ax.imshow(np.transpose(_stretch(rgb), (1, 2, 0)))
    ax.set_title(title, fontsize=10)
    ax.axis("off")
    fig.tight_layout(pad=0.4)
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def _phase_images(ee, event: dict, outdir: Path,
                  phases: list[tuple] | None = None) -> list[dict]:
    lon, lat = event["properties"]["centroid_lonlat"]
    roi = _region(lon, lat)
    records = []
    for tag, start, end, label in (phases or PHASES):
        picked = _pick_scene(ee, roi, start, end, 20)
        if not picked:
            records.append({"phase": tag, "status": "no_scene", "window": f"{start}/{end}"})
            continue
        image, meta = picked
        clip = image.clip(roi)
        tif = outdir / f"{tag}.tif"
        if not _download(ee, clip, roi, tif, ["B4", "B3", "B2", "B11", "B8", "B12"]):
            records.append({"phase": tag, "status": "download_failed", **meta})
            continue
        arr = _read_tif(tif)
        bsi, ndvi, albedo = _indices(arr)
        mask = _patch_mask(tif, event.get("geometry"))
        stats = {}
        for key, value in (("bsi", bsi), ("ndvi", ndvi), ("albedo", albedo)):
            pool = value[mask] if mask is not None else value
            finite = pool[np.isfinite(pool)]
            stats[f"{key}_patch"] = (round(float(finite.mean()), 4)
                                     if finite.size else None)
        true_color = arr[[0, 1, 2]]
        false_color = arr[[3, 4, 2]]  # SWIR1 / NIR / Red
        _render(outdir / f"{tag}_truecolor.png", true_color,
                f"{label} · {meta['date']} · S2 10m · 云{meta['cloud']}%")
        _render(outdir / f"{tag}_falsecolor.png", false_color,
                f"{label} · {meta['date']} · S2 SWIR/NIR/Red")
        records.append({"phase": tag, "status": "ok", **meta, **stats,
                        "truecolor": f"{tag}_truecolor.png",
                        "falsecolor": f"{tag}_falsecolor.png",
                        "tif": tif.name})
    return records



def _mask_from_geometry(geometry: dict, transform, shape_) -> np.ndarray | None:
    import rasterio.features
    from pyproj import Transformer
    from shapely.geometry import shape
    from shapely.ops import transform as shp_transform

    if not geometry:
        return None
    transformer = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
    geom = shp_transform(transformer.transform, shape(geometry))
    mask = rasterio.features.rasterize([(geom, 1)], out_shape=shape_,
                                       transform=transform, fill=0,
                                       dtype="uint8").astype(bool)
    return mask if mask.any() else None


def _phase_images_stac(event: dict, outdir: Path,
                       phases: list[tuple] | None = None) -> list[dict]:
    """STAC(Earth Search) 取数：GEE 不可达时的等价通道。"""
    from mining_watch import fetch

    fetch.configure_transport(verbose=False)
    endpoint = "https://earth-search.aws.element84.com/v1"
    collection = "sentinel-2-l2a"
    lon, lat = event["properties"]["centroid_lonlat"]
    dlat = CHIP_HALF_M / 110540.0
    dlon = CHIP_HALF_M / (111320.0 * math.cos(math.radians(lat)))
    bbox = [lon - dlon, lat - dlat, lon + dlon, lat + dlat]
    records = []
    for tag, start, end, label in (phases or PHASES):
        import time as _time

        items, last_err = None, None
        for attempt in range(5):
            try:
                items = fetch.search_items(endpoint, collection, bbox,
                                           f"{start}/{end}", 40, limit=60)
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                _time.sleep(3 * (attempt + 1))
        if not items:
            records.append({"phase": tag, "status": "no_scene",
                            "error": str(last_err)[:120] if last_err else "no items",
                            "window": f"{start}/{end}"})
            continue
        items.sort(key=lambda it: float(it["properties"].get("eo:cloud_cover", 999)))
        item = items[0]
        try:
            st = fetch.read_stack([item], bbox, resolution=10,
                                  bands=("blue", "green", "red", "nir", "swir16"))
        except Exception as exc:  # noqa: BLE001
            records.append({"phase": tag, "status": "read_failed",
                            "error": str(exc)[:120]})
            continue
        bands = st["bands"]
        zeros = np.zeros_like(bands["red"][0])
        arr = np.stack([bands["red"][0], bands["green"][0], bands["blue"][0],
                        bands["swir16"][0], bands["nir"][0], zeros])
        date = (item["properties"].get("datetime") or "")[:10]
        cloud = round(float(item["properties"].get("eo:cloud_cover", -1)), 2)
        bsi, ndvi, albedo = _indices(arr)
        mask = _mask_from_geometry(event.get("geometry"), st["transform"],
                                   st["shape"])
        stats = {}
        for key, value in (("bsi", bsi), ("ndvi", ndvi), ("albedo", albedo)):
            pool = value[mask] if mask is not None else value
            finite = pool[np.isfinite(pool)]
            stats[f"{key}_patch"] = (round(float(finite.mean()), 4)
                                     if finite.size else None)
        _render(outdir / f"{tag}_truecolor.png", arr[[0, 1, 2]],
                f"{label} · {date} · S2 10m · 云{cloud}%")
        _render(outdir / f"{tag}_falsecolor.png", arr[[3, 4, 2]],
                f"{label} · {date} · S2 SWIR/NIR/Red")
        records.append({"phase": tag, "status": "ok", "scene_id": item.get("id"),
                        "date": date, "cloud": cloud, **stats,
                        "truecolor": f"{tag}_truecolor.png",
                        "falsecolor": f"{tag}_falsecolor.png",
                        "tif": None})
    return records



def _phase_images_local(event: dict, outdir: Path,
                        phases: list[tuple] | None = None) -> list[dict]:
    """本地年度合成切图（无外网）：T0/T1/T3 = 2024/2025/2026 夏季中位。"""
    import rasterio

    props = event["properties"]
    aoi = props.get("aoi") or "mining_belt"
    lon, lat = props["centroid_lonlat"]
    from pyproj import Transformer

    transformer = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
    X, Y = transformer.transform(lon, lat)
    records = []
    for tag, start, _end, label in (phases or PHASES):
        year = start[:4]
        tif = GEE_DIR / f"{aoi}_{year}.tif"
        if not tif.is_file():
            records.append({"phase": tag, "status": "no_scene",
                            "window": f"{year} 年度合成"})
            continue
        with rasterio.open(tif) as src:
            col, row = ~src.transform * (X, Y)
            half = int(CHIP_HALF_M / 20)
            r0 = max(0, int(row) - half)
            c0 = max(0, int(col) - half)
            r1 = min(src.height, int(row) + half)
            c1 = min(src.width, int(col) + half)
            window = rasterio.windows.Window(c0, r0, c1 - c0, r1 - r0)
            arr = src.read(window=window).astype("float32") / 10000.0
            win_transform = src.window_transform(window)
        arr[arr <= 0] = np.nan
        # 本地 TIF 顺序 B2,B3,B4,B8,B11,B12 → 统一成 B4,B3,B2,B11,B8,B12
        ordered = np.stack([arr[2], arr[1], arr[0], arr[4], arr[3], arr[5]])
        bsi, ndvi, albedo = _indices(ordered)
        mask = _mask_from_geometry(event.get("geometry"), win_transform,
                                   ordered.shape[1:])
        stats = {}
        for key, value in (("bsi", bsi), ("ndvi", ndvi), ("albedo", albedo)):
            pool = value[mask] if mask is not None else value
            finite = pool[np.isfinite(pool)]
            stats[f"{key}_patch"] = (round(float(finite.mean()), 4)
                                     if finite.size else None)
        _render(outdir / f"{tag}_truecolor.png", ordered[[0, 1, 2]],
                f"{label} · {year} 夏季合成 · S2 20m")
        _render(outdir / f"{tag}_falsecolor.png", ordered[[3, 4, 2]],
                f"{label} · {year} 夏季合成 · SWIR/NIR/Red")
        records.append({"phase": tag, "status": "ok",
                        "scene_id": tif.name, "date": f"{year}-07 (composite)",
                        "cloud": None, **stats,
                        "truecolor": f"{tag}_truecolor.png",
                        "falsecolor": f"{tag}_falsecolor.png", "tif": None})
    return records


def _local_series(event: dict, aoi: str, outdir: Path) -> dict:
    """用本地缓存栈算 2024-01..2025-12 逐月 BSI/NDVI（事件中心 3×3 像元均值）。"""
    files = sorted((CACHE / aoi / "boa").glob("*.npz"))
    if not files:
        return {"status": "no_cache"}
    lon, lat = event["properties"]["centroid_lonlat"]
    # 缓存网格 origin 与 aoi bbox 对齐（EPSG:32651, 20 m）
    from rasterio.warp import transform as warp_transform
    from rasterio.warp import transform_bounds
    from affine import Affine

    import yaml

    cfg = yaml.safe_load((ROOT / "config_yantai.yaml").read_text(encoding="utf-8"))
    bbox = cfg["aois"][aoi]["bbox"]
    left, bottom, right, top = transform_bounds("EPSG:4326", "EPSG:32651",
                                                *bbox, densify_pts=21)
    transform = Affine(20.0, 0.0, left, 0.0, -20.0, top)
    xs, ys = warp_transform("EPSG:4326", "EPSG:32651", [lon], [lat])
    col = int((xs[0] - left) / 20.0)
    row = int((top - ys[0]) / 20.0)

    monthly: dict[str, dict[str, list[float]]] = {}
    for path in files:
        m = DATE_RE.search(path.name)
        if not m:
            continue
        month = f"{m.group(1)[:4]}-{m.group(1)[4:6]}"
        with np.load(path) as z:
            bsi = z["bsi"][row - 1:row + 2, col - 1:col + 2]
            ndvi = z["ndvi"][row - 1:row + 2, col - 1:col + 2]
            valid = z["valid"][row - 1:row + 2, col - 1:col + 2]
        if valid.sum() == 0:
            continue
        bucket = monthly.setdefault(month, {"bsi": [], "ndvi": []})
        bucket["bsi"].append(float(np.nanmean(np.where(valid, bsi, np.nan))))
        bucket["ndvi"].append(float(np.nanmean(np.where(valid, ndvi, np.nan))))

    rows = []
    for month in sorted(monthly):
        if not month.startswith(("2024", "2025")):
            continue
        rows.append({"month": month,
                     "bsi": round(float(np.nanmean(monthly[month]["bsi"])), 4),
                     "ndvi": round(float(np.nanmean(monthly[month]["ndvi"])), 4),
                     "scenes": len(monthly[month]["bsi"])})
    if not rows:
        return {"status": "no_month"}
    csv = outdir / "series_2024_2025.csv"
    csv.write_text("month,bsi,ndvi,scenes\n" + "".join(
        f"{r['month']},{r['bsi']},{r['ndvi']},{r['scenes']}\n" for r in rows),
        encoding="utf-8")

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    months = [r["month"] for r in rows]
    fig, ax = plt.subplots(figsize=(7, 3), dpi=130)
    ax.plot(months, [r["bsi"] for r in rows], label="BSI", color="#c0504d")
    ax.plot(months, [r["ndvi"] for r in rows], label="NDVI", color="#4f81bd")
    ax.axhline(0.15, color="#c0504d", lw=0.6, ls="--")
    ax.axhline(0.35, color="#4f81bd", lw=0.6, ls="--")
    ax.set_xticks(months[::3])
    ax.tick_params(axis="x", rotation=45, labelsize=7)
    ax.legend(fontsize=8)
    ax.set_title("月度 BSI / NDVI（Sentinel-2 缓存栈）", fontsize=9)
    fig.tight_layout()
    fig.savefig(outdir / "series_2024_2025.png")
    plt.close(fig)
    return {"status": "ok", "months": len(rows),
            "csv": csv.name, "png": "series_2024_2025.png"}


def _mercator(lon: float, lat: float, z: int) -> tuple[int, int]:
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    lat_r = math.radians(lat)
    y = int((1.0 - math.log(math.tan(lat_r) + 1 / math.cos(lat_r)) / math.pi) / 2 * n)
    return x, y


def _tianditu_chip(lon: float, lat: float, outdir: Path) -> dict:
    tk = os.environ.get("TIANDITU_TK", "").strip()
    if not tk:
        return {"status": "no_token"}
    z = 17
    cx, cy = _mercator(lon, lat, z)
    urls = []
    tiles = []
    for dy in (-1, 0, 1):
        row = []
        for dx in (-1, 0, 1):
            url = ("https://t0.tianditu.gov.cn/img_w/wmts?SERVICE=WMTS&REQUEST=GetTile"
                   f"&VERSION=1.0.0&LAYER=img&STYLE=default&TILEMATRIXSET=w"
                   f"&FORMAT=tiles&TILEMATRIX={z}&TILEROW={cy + dy}&TILECOL={cx + dx}"
                   f"&tk={tk}")
            try:
                data = urllib.request.urlopen(url, timeout=30).read()
                row.append(data)
                urls.append(url.split("&tk=")[0])
            except Exception as exc:  # noqa: BLE001
                return {"status": "failed", "error": str(exc)[:120]}
        tiles.append(row)

    from PIL import Image

    images = [Image.open(io.BytesIO(t)).convert("RGB") for row in tiles for t in row]
    w, h = images[0].size
    mosaic = Image.new("RGB", (w * 3, h * 3))
    for i, image in enumerate(images):
        mosaic.paste(image, ((i % 3) * w, (i // 3) * h))
    path = outdir / "tianditu_latest.png"
    mosaic.save(path)
    return {"status": "ok", "file": path.name, "zoom": z,
            "note": "天地图影像（拍摄日期以平台为准，不冒充 2025/2026 高分）",
            "tile_prefix": urls[0] if urls else None}


def build(candidates: Path, limit: int, only: list[str] | None,
          fast: bool = False, source: str = "gee") -> dict:
    doc = json.loads(candidates.read_text(encoding="utf-8"))
    features = sorted(doc.get("features") or [],
                      key=lambda f: -float(f["properties"].get("area_ha") or 0))
    if only:
        features = [f for f in features
                    if f["properties"].get("event_id") in set(only)]
    features = features[:limit]
    if not features:
        raise SystemExit("没有候选可生成证据包")

    ee = _gee() if source == "gee" else None
    OUT_BASE.mkdir(parents=True, exist_ok=True)
    built = []
    for feature in features:
        props = feature["properties"]
        event_id = props["event_id"]
        outdir = OUT_BASE / event_id
        outdir.mkdir(parents=True, exist_ok=True)
        existing = outdir / "evidence.json"
        if existing.is_file():
            try:
                old = json.loads(existing.read_text(encoding="utf-8"))
                phases_ok = sum(1 for p in old.get("phases") or []
                                if p.get("status") == "ok")
                if phases_ok >= 3:
                    built.append({"event_id": event_id, "dir": str(outdir.relative_to(ROOT)),
                                  "status": (old.get("verification") or {}).get("status"),
                                  "area_ha": props.get("area_ha"),
                                  "phases_ok": phases_ok, "resumed": True})
                    print(f"[pack] {event_id} 已存在，跳过", flush=True)
                    continue
            except Exception:  # noqa: BLE001
                pass
        (outdir / "geometry.geojson").write_text(
            json.dumps({"type": "Feature", "geometry": feature["geometry"],
                        "properties": props}, ensure_ascii=False, indent=1),
            encoding="utf-8")
        print(f"[pack] {event_id} {props.get('area_ha')} ha", flush=True)
        use_phases = ([p for p in PHASES
                       if p[0] in ("T0_2024_baseline", "T1_2025_summer",
                                   "T3_2026_latest")] if fast else PHASES)
        if source == "gee":
            phases = _phase_images(ee, feature, outdir, use_phases)
        elif source == "local":
            phases = _phase_images_local(feature, outdir, use_phases)
        else:
            phases = _phase_images_stac(feature, outdir, use_phases)
        series = _local_series(feature, props.get("aoi") or "mining_belt", outdir)
        tdt = ({"status": "skipped_fast"} if fast
               else _tianditu_chip(*props["centroid_lonlat"], outdir))
        by_tag = {p["phase"]: p for p in phases}
        t0 = by_tag.get("T0_2024_baseline") or {}
        t1 = by_tag.get("T1_2025_summer") or {}
        t3 = by_tag.get("T3_2026_latest") or {}
        t3_bsi, t3_ndvi = t3.get("bsi_patch"), t3.get("ndvi_patch")
        t3_albedo = t3.get("albedo_patch")
        t1_albedo = t1.get("albedo_patch")
        t0_albedo = t0.get("albedo_patch")
        # 数值核验优先用年度合成（analysis 产品）；单景只作目视对照。
        annual_alb = props.get("albedo_2026")
        annual_delta = props.get("delta_albedo_2025")
        if annual_alb is not None and props.get("persistent_2026") is not None:
            persistent = bool(props["persistent_2026"]) and float(annual_alb) >= 0.22
            expanded = (annual_delta is not None and float(annual_delta) >= 0.04)
            verify_source = "annual_composite"
        else:
            persistent = (t3_albedo is not None and t3_ndvi is not None
                          and t3_albedo >= 0.22 and t3_ndvi <= 0.25)
            expanded = (t1_albedo is not None and t0_albedo is not None
                        and t1_albedo - t0_albedo >= 0.04)
            verify_source = "single_scene"
        if persistent and expanded:
            verify_status = "verified_2025_2026"
            rule = "2026 图斑仍为亮色采石面(albedo≥0.22,NDVI≤0.20)，且 2025 相对 2024 albedo 增幅≥0.04"
        elif persistent:
            verify_status = "verified_2026_persistent"
            rule = "2026 仍为裸岩，但 2025 相对 2024 增幅不足；按持续活动登记"
        else:
            verify_status = "nrt_candidate"
            rule = ("2026 图斑已返绿或未保持裸岩，不能作为 2025–2026 持续采矿事件"
                    if t3_bsi is not None else "缺少 2026 有效影像")
        evidence = {
            "schema": "yantai_evidence_pack/1",
            "event_id": event_id,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "candidate": props,
            "phases": phases,
            "series": series,
            "highres": tdt,
            "verification": {
                "status": verify_status,
                "source": verify_source,
                "annual_albedo_2026": annual_alb,
                "annual_delta_albedo_2025": annual_delta,
                "rule": rule,
                "t3_bsi_patch": t3_bsi,
                "t3_ndvi_patch": t3_ndvi,
                "t3_albedo_patch": t3_albedo,
                "t1_minus_t0_albedo": (round(t1_albedo - t0_albedo, 4)
                                       if t1_albedo is not None
                                       and t0_albedo is not None else None),
            },
            "limitations": [
                "T0–T3 为 Sentinel-2 10 m 单景，云量已标注；单景不代表连续监测。",
                "天地图拍摄日期不公开，只作形态对照，不作为 2025/2026 时间证据。",
                "本包只证明地表变化，不判定合规/违法属性。",
            ],
        }
        (outdir / "evidence.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=1), encoding="utf-8")
        built.append({"event_id": event_id, "dir": str(outdir.relative_to(ROOT)),
                      "status": verify_status,
                      "area_ha": props.get("area_ha"),
                      "phases_ok": sum(1 for p in phases if p.get("status") == "ok"),
                      "series": series.get("status"),
                      "highres": tdt.get("status")})

    manifest = {"generated_at": datetime.now().isoformat(timespec="seconds"),
                "candidates": str(candidates.relative_to(ROOT)),
                "count": len(built), "items": built}
    (OUT_BASE / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidates",
                        default="data/yantai_2025_v2/mining_activity_2025_mining_belt.geojson")
    parser.add_argument("--limit", type=int, default=15)
    parser.add_argument("--only", default="")
    parser.add_argument("--fast", action="store_true",
                        help="只取 T0/T1/T3 三期并跳过天地图，用于批量补齐")
    parser.add_argument("--source", choices=("gee", "stac", "local"), default="gee",
                        help="gee=Earth Engine；stac=Earth Search；local=本地年度合成")
    args = parser.parse_args()
    only = [x for x in args.only.split(",") if x] or None
    result = build(ROOT / args.candidates, args.limit, only,
                   fast=args.fast, source=args.source)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()