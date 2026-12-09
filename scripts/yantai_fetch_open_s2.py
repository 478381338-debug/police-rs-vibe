"""Phase 0：公开 Sentinel-2 L2A 原景采集与本地缓存。

只走匿名公开源（Earth Search `sentinel-2-l2a` 主源、Planetary Computer 备源），
把裁切到 AOI、重投影到 EPSG:32651 20 m 的 7 个分析波段落盘，并写
`manifest_*.json` 记录每景来源、反射率口径与 SHA-256，供 Phase 1–2 离线重算。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_fetch_open_s2.py --aoi mining_belt
  ... --aoi mining_belt --years 2022-2026 --months 5-9 --max-cloud 40
  ... --bbox 120.315879,37.129761,120.323766,37.135887 --aoi ann02_probe
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import fetch  # noqa: E402

BANDS = ("blue", "green", "red", "nir", "swir16", "swir22", "scl")
CACHE_BASE = ROOT / "data" / "yantai_open_cache"
EARTH_SEARCH = "https://earth-search.aws.element84.com/v1"
MPC_STAC = "https://planetarycomputer.microsoft.com/api/stac/v1"
CLOUD_BAD = {0, 1, 3, 8, 9, 10, 11}
PAGE_LIMIT = 250
DEFAULT_YEARS = "2022-2026"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _post_json(url: str, body: dict) -> dict:
    req = fetch.urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "mining-watch/0.2"},
    )
    try:
        return fetch._open_json(req)
    except fetch.urllib.error.HTTPError as exc:  # type: ignore[attr-defined]
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise RuntimeError(f"STAC 检索失败 HTTP {exc.code}: {detail or exc.reason}") from exc


def search_all(endpoint: str, collection: str, bbox: list[float],
               dt_range: str, max_cloud: float,
               max_items: int = 2000) -> list[dict[str, Any]]:
    """POST /search 并跟随 next 分页。"""
    body: dict[str, Any] = {
        "collections": [collection],
        "bbox": list(bbox),
        "datetime": fetch.rfc3339_range(dt_range),
        "limit": PAGE_LIMIT,
        "query": {"eo:cloud_cover": {"lt": max_cloud}},
    }
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for _ in range(20):
        data = _post_json(f"{endpoint.rstrip('/')}/search", body)
        fresh = 0
        for item in data.get("features", []):
            if item.get("id") in seen:
                continue
            seen.add(item.get("id"))
            out.append(fetch.attach_scale_metadata(item))
            fresh += 1
        nxt = next((l for l in (data.get("links") or []) if l.get("rel") == "next"), None)
        if not nxt or not fresh or len(out) >= max_items:
            break
        body = dict(nxt.get("body") or {})
        if body.get("next") is None:
            break
    return out[:max_items]


def read_scl_only(item: dict, bbox: list[float],
                  grid: tuple[Any, Any, int, int]) -> np.ndarray:
    """只读 SCL，用于下载前筛掉大部分云景。"""
    stack = fetch.read_stack([item], bbox, resolution=20, grid=grid,
                             bands=("scl",), workers=1)
    return stack["bands"]["scl"][0]


def valid_ratio_of(scl: np.ndarray) -> tuple[float, float]:
    finite = np.isfinite(scl)
    codes = np.nan_to_num(scl, nan=-1).astype("int16")
    good = finite & ~np.isin(codes, list(CLOUD_BAD)) & (codes != -1)
    total = scl.size
    if not total:
        return 0.0, 0.0
    water = good & (codes == 6)
    return float(good.sum() / total), float(water.sum() / total)


def write_chip(path: Path, stack: dict, scl: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    arrays = []
    for band in BANDS[:-1]:
        arrays.append(stack["bands"][band][0])
    arrays.append(scl)
    data = np.stack(arrays).astype("float32")
    encoded = np.where(np.isfinite(data), np.round(data * 10000.0), -32768)
    encoded = np.clip(encoded, -32768, 32767).astype("int16")
    # SCL 是离散码，不能被 10000 缩放
    scl_scaled = np.where(np.isfinite(scl), np.round(scl), 0).astype("int16")
    encoded[-1] = np.where(scl_scaled > 0, scl_scaled, 0)
    profile = {
        "driver": "GTiff", "height": data.shape[1], "width": data.shape[2],
        "count": len(BANDS), "dtype": "int16", "crs": stack["crs"],
        "transform": stack["transform"], "nodata": -32768,
        "compress": "deflate", "predictor": 2, "zlevel": 6,
    }
    tmp = path.with_suffix(".tif.tmp")
    with rasterio.open(tmp, "w", **profile) as dst:
        dst.write(encoded)
        for index, band in enumerate(BANDS, start=1):
            dst.set_band_description(index, band)
    tmp.replace(path)


def group_key(item: dict) -> str:
    date = (item["properties"].get("datetime") or "")[:10]
    orbit = fetch.relative_orbit_of(item) or "?"
    return f"{date}|{orbit}"


def dedupe_days(items: list[dict]) -> list[dict]:
    """同 (日期, 相对轨道) 只留景 bbox 覆盖更高、云量更低的一景。

    跨 UTM 带的同日双景留给 Phase 1 逐像元融合：这里保留所有景，
    只标注 `duplicate_of`，避免把一次过境算成两次独立观测。
    """
    groups: dict[str, list[dict]] = {}
    for item in items:
        groups.setdefault(group_key(item), []).append(item)
    for key, members in groups.items():
        if len(members) < 2:
            continue
        members.sort(key=lambda it: (
            float(it["properties"].get("eo:cloud_cover", 100)), it["id"]))
        primary = members[0]["id"]
        for item in members[1:]:
            item["properties"]["_duplicate_of"] = primary
            item["properties"]["_dup_group"] = key
    return items


def build_entry(item: dict, chip: Path, year: int, out_dir: Path,
                ratio: float, water: float) -> dict:
    return {
        "scene_id": item["id"],
        "collection": "sentinel-2-l2a",
        "tile": fetch.tile_of(item),
        "relative_orbit": fetch.relative_orbit_of(item),
        "datetime": item["properties"].get("datetime"),
        "date": (item["properties"].get("datetime") or "")[:10],
        "year": year,
        "platform": item["properties"].get("platform"),
        "cloud_cover": item["properties"].get("eo:cloud_cover"),
        "processing_baseline": item["properties"].get("_processing_baseline"),
        "boa_offset_applied": item["properties"].get("earthsearch:boa_offset_applied"),
        "scale_mode": item["properties"].get("_scale_mode"),
        "scale_verified": item["properties"].get("_scale_verified"),
        "scale_source": item["properties"].get("_scale_source"),
        "valid_ratio": round(ratio, 4),
        "water_ratio": round(water, 4),
        "duplicate_of": item["properties"].get("_duplicate_of"),
        "dup_group": item["properties"].get("_dup_group"),
        "asset_hrefs": {band: fetch.asset_href(item, band) for band in BANDS},
        "chip": str(chip.relative_to(out_dir)).replace("\\", "/"),
        "sha256": _sha256(chip),
    }


def _spread_select(items: list[dict], max_dates: int) -> list[dict]:
    """按成像日均匀取样，保证整个 5–9 月季都有观测，而不是只取最早的几天。

    同一天的主/备两个 UTM 瓦片都保留：主瓦片云多时由备瓦片补。
    """
    if not max_dates:
        return items
    groups: dict[str, list[dict]] = {}
    for item in items:
        day = (item["properties"].get("datetime") or "")[:10]
        groups.setdefault(day, []).append(item)
    dates = sorted(groups)
    if len(dates) <= max_dates:
        chosen = dates
    elif max_dates <= 1:
        chosen = [dates[len(dates) // 2]]
    else:
        idx = [round(i * (len(dates) - 1) / (max_dates - 1))
               for i in range(max_dates)]
        chosen = sorted({dates[i] for i in idx})
    out: list[dict] = []
    for day in chosen:
        out.extend(sorted(groups[day],
                          key=lambda it: float(
                              it["properties"].get("eo:cloud_cover", 100))))
    return out


def cache_aoi(aoi: str, bbox: list[float], years: list[int], months: tuple[int, int],
              max_cloud: float, out_dir: Path, max_scenes_per_year: int,
              min_valid: float, scene_workers: int = 3) -> dict:
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    probe = search_all(EARTH_SEARCH, "sentinel-2-l2a", bbox,
                       f"{years[0]}-01-01/{years[-1]}-12-31", 100, max_items=1)
    if not probe:
        raise SystemExit(f"{aoi}: STAC 无任何影像")
    transform, H, W = fetch._grid_for(bbox, "EPSG:32651", 20)
    grid = ("EPSG:32651", transform, H, W)
    print(f"[grid] {W}x{H} @20m EPSG:32651", flush=True)

    manifest_path = out_dir / f"manifest_{years[0]}_{years[-1]}.json"
    manifest: dict[str, Any] = {
        "aoi": aoi, "bbox": list(bbox), "crs": "EPSG:32651", "resolution": 20,
        "years": years, "months": list(months),
        "collection": "sentinel-2-l2a",
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "band_order": list(BANDS),
        "scenes": [],
    }
    known: dict[str, dict] = {}
    if manifest_path.is_file():
        try:
            old = json.loads(manifest_path.read_text(encoding="utf-8"))
            known = {s["scene_id"]: s for s in old.get("scenes") or []}
        except (OSError, ValueError, KeyError):
            known = {}

    for year in years:
        dt_range = f"{year}-{months[0]:02d}-01/{year}-{months[1]:02d}-30"
        items = search_all(EARTH_SEARCH, "sentinel-2-l2a", bbox, dt_range, max_cloud)
        items = [it for it in items
                 if fetch.overlap_fraction(it, bbox) >= 0.5]
        items = dedupe_days(items)
        items.sort(key=lambda it: (it["properties"].get("datetime") or "",
                                   float(it["properties"].get("eo:cloud_cover", 100))))
        items = _spread_select(items, max_scenes_per_year)
        print(f"[search] {year}: {len(items)} 景（云量<{max_cloud}%，重叠≥0.5，"
              f"按季均匀取样≤{max_scenes_per_year or '全部'}日）", flush=True)
        kept = 0
        pending: list[dict] = []
        for item in items:
            scene_id = item["id"]
            chip = out_dir / "chips" / str(year) / f"{scene_id}.tif"
            entry = known.get(scene_id)
            if chip.is_file() and entry and entry.get("sha256"):
                if scene_id not in {s["scene_id"] for s in manifest["scenes"]}:
                    manifest["scenes"].append(entry)
                kept += 1
                continue
            if chip.is_file():
                # 芯片在但 manifest 丢失（多次中断续跑）：本地读 SCL 重建条目，
                # 绝不重复下载。
                try:
                    import rasterio as _rio

                    with _rio.open(chip) as src:
                        scl = src.read(len(BANDS)).astype("float32")
                    ratio, water = valid_ratio_of(scl)
                    entry = build_entry(item, chip, year, out_dir, ratio, water)
                    if scene_id not in {s["scene_id"] for s in manifest["scenes"]}:
                        manifest["scenes"].append(entry)
                    known[scene_id] = entry
                    kept += 1
                    continue
                except Exception:
                    pass
            pending.append(item)

        def process(item: dict) -> dict:
            scene_id = item["id"]
            chip = out_dir / "chips" / str(year) / f"{scene_id}.tif"
            scl = read_scl_only(item, bbox, grid)
            ratio, water = valid_ratio_of(scl)
            if ratio < min_valid:
                return {"status": "skip", "scene_id": scene_id, "ratio": ratio}
            t0 = time.time()
            stack = fetch.read_stack([item], bbox, resolution=20, grid=grid,
                                     bands=BANDS, workers=2)
            write_chip(chip, stack, scl)
            entry = build_entry(item, chip, year, out_dir, ratio, water)
            return {"status": "ok", "scene_id": scene_id, "ratio": ratio,
                    "seconds": time.time() - t0, "entry": entry}

        if pending:
            with ThreadPoolExecutor(max_workers=max(1, scene_workers)) as pool:
                futures = {pool.submit(process, it): it for it in pending}
                for future in as_completed(futures):
                    item = futures[future]
                    scene_id = item["id"]
                    try:
                        result = future.result()
                    except Exception as exc:  # 单景失败不拖垮整年
                        print(f"[warn] {scene_id} 失败：{type(exc).__name__}: {exc}",
                              flush=True)
                        continue
                    if result["status"] != "ok":
                        print(f"[skip] {scene_id} 有效像元 {result['ratio']:.2f} "
                              f"< {min_valid}", flush=True)
                        continue
                    if scene_id not in {s["scene_id"] for s in manifest["scenes"]}:
                        manifest["scenes"].append(result["entry"])
                    kept += 1
                    print(f"[chip] {scene_id} 有效 {result['ratio']:.2f} "
                          f"{result['seconds']:.1f}s", flush=True)
                    manifest_path.write_text(
                        json.dumps(manifest, ensure_ascii=False, indent=1),
                        encoding="utf-8")
        manifest["generated_at"] = datetime.now(
            timezone.utc).astimezone().isoformat(timespec="seconds")
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1),
                                 encoding="utf-8")
        print(f"[year] {year} 缓存 {kept} 景", flush=True)

    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1),
                             encoding="utf-8")
    return {"aoi": aoi, "manifest": str(manifest_path.relative_to(ROOT)),
            "scenes": len(manifest["scenes"])}


def load_aois(aoi_name: str) -> tuple[str, list[float]]:
    config = yaml.safe_load((ROOT / "config_yantai.yaml").read_text(encoding="utf-8"))
    pools = [config.get("aois") or {}, config.get("control_aois") or {}]
    for pool in pools:
        if aoi_name in pool:
            return aoi_name, [float(v) for v in pool[aoi_name]["bbox"]]
    raise SystemExit(f"config_yantai.yaml 无 AOI {aoi_name}")


def _parse_years(text: str) -> list[int]:
    if "-" in text and "," not in text:
        a, b = text.split("-", 1)
        return list(range(int(a), int(b) + 1))
    return [int(v) for v in text.split(",") if v.strip()]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--aoi", default="mining_belt")
    parser.add_argument("--bbox", default="", help="west,south,east,north 覆盖配置")
    parser.add_argument("--years", default=DEFAULT_YEARS)
    parser.add_argument("--months", default="5-9")
    parser.add_argument("--max-cloud", type=float, default=40.0)
    parser.add_argument("--max-scenes-per-year", type=int, default=0)
    parser.add_argument("--min-valid", type=float, default=0.4)
    parser.add_argument("--scene-workers", type=int, default=3)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    fetch.configure_transport()
    if args.bbox:
        aoi = args.aoi
        bbox = [float(v) for v in args.bbox.split(",")]
    else:
        aoi, bbox = load_aois(args.aoi)
    m0, m1 = (int(v) for v in args.months.split("-"))
    out_dir = Path(args.out) if args.out else CACHE_BASE / aoi
    result = cache_aoi(aoi, bbox, _parse_years(args.years), (m0, m1),
                       args.max_cloud, out_dir, args.max_scenes_per_year,
                       args.min_valid, args.scene_workers)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()