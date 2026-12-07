"""生成 60 点位×时相双盲试炼批次（方案 3 第 2 步）。

设计要点：
- 与现有 42 条已核验样本保持 >=2 km 空间缓冲，盲点之间 >=800 m；
- 四层抽样（方案二 D4.1，25/15/10/10）：已知点外模型报警区 / 未报警随机对照 /
  空间留出（栖霞）/ 时间留出期（P2 目标期 2026）；
- 每点绑定一个跨期“时相组合”（P1 同季回顾、P2 未来时间留出、P3 跨期），
  其中 qixia（栖霞，无现有样本）作为独立空间留出片区；
- 复核任务表不含模型分数、已知点名称、候选排名与抽样层，答案键单独存放；
- 可用 `--chips` 从 Esri Wayback 拉取标准 1 km 两期图幅并生成并排对比图。

用法：
  .venv/Scripts/python.exe scripts/yantai_blind60_build.py
  .venv/Scripts/python.exe scripts/yantai_blind60_build.py --chips
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import random
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "data" / "yantai_samples"
QUEUE = SAMPLES / "labeling_queue_60.csv"
RASTER_DIR = ROOT / "data" / "yantai_gee" / "inbox" / "20261203"
OUT = SAMPLES / "blind60"
CACHE = ROOT / ".tmp" / "blind60_tile_cache"
WAYBACK_CONFIG = ROOT / ".tmp" / "waybackconfig.json"

# 时相组合：日期为该期 Wayback 释放日，release 为 Esri Wayback 版本号。
PHASES: dict[str, dict[str, Any]] = {
    "P1_2023_2025_same_season": {
        "kind": "same_season_retrospective",
        "baseline": {"date": "2023-06-13", "release": "25982"},
        "target": {"date": "2025-06-26", "release": "48925"},
    },
    "P2_2024_2026_temporal_holdout": {
        "kind": "temporal_holdout_future",
        "baseline": {"date": "2024-06-06", "release": "12428"},
        "target": {"date": "2026-06-30", "release": "32246"},
    },
    "P3_2022_2025_cross_period": {
        "kind": "cross_period",
        "baseline": {"date": "2022-09-21", "release": "47471"},
        "target": {"date": "2025-09-25", "release": "58924"},
    },
}
PHASE_ORDER = list(PHASES)
STRATA = ["out_of_known_alarm", "unalerted_control",
          "spatial_holdout_qixia", "temporal_holdout"]
STRATUM_CN = {
    "out_of_known_alarm": "已知点外模型报警区",
    "unalerted_control": "未报警随机对照",
    "spatial_holdout_qixia": "空间留出（栖霞）",
    "temporal_holdout": "时间留出期（P2 目标期 2026）",
}
# 方案二 D4.1 四层配额；合计 60。
STRATUM_QUOTA = {
    "out_of_known_alarm": 25,
    "unalerted_control": 15,
    "spatial_holdout_qixia": 10,
    "temporal_holdout": 10,
}
AOI_RASTERS = {
    "laizhou": "20261203_land_raster_laizhou.tif",
    "longkou": "20261203_land_raster_longkou.tif",
    "penglai": "20261203_land_raster_penglai.tif",
    "qixia": "20261203_land_raster_qixia.tif",
    "zhaoyuan": "20261203_land_raster_zhaoyuan.tif",
    "p07_pilot": "20261203_land_raster_p07_pilot.tif",
}
SPATIAL_HOLDOUT_AOIS = {"qixia"}

HIGH_CONFIGS = [
    {"bsi_pct": 90, "r_bsi_pct": 75, "ndvi_pct": 25, "alarm": 2, "min_dense": 5},
    {"bsi_pct": 85, "r_bsi_pct": 60, "ndvi_pct": 35, "alarm": 1, "min_dense": 4},
    {"bsi_pct": 75, "r_bsi_pct": 50, "ndvi_pct": 50, "alarm": 1, "min_dense": 3},
]
CONS_CONFIGS = [
    {"bsi_pct": 75, "ndvi_pct": 50, "alarm": 1, "slope_max": 4.0, "min_dense": 5},
    {"bsi_pct": 65, "ndvi_pct": 60, "alarm": 0, "slope_max": 6.0, "min_dense": 3},
    {"bsi_pct": 50, "ndvi_pct": 70, "alarm": 0, "slope_max": 8.0, "min_dense": 3},
]
FOREST_CONFIGS = [
    {"ndvi_pct": 60, "bsi_pct": 25, "min_dense": 9},
    {"ndvi_pct": 50, "bsi_pct": 40, "min_dense": 5},
]


# ---------------------------------------------------------------- SRTM slope
class Srtm:
    def __init__(self, root: Path):
        self.tiles: dict[str, np.ndarray] = {}
        self.root = root / "data" / "cache" / "srtm"

    def _tile(self, lon: int, lat: int) -> np.ndarray | None:
        key = f"N{lat:02d}E{lon:03d}"
        if key in self.tiles:
            return self.tiles[key]
        path = self.root / f"{key}.hgt"
        if not path.is_file():
            self.tiles[key] = None  # type: ignore[assignment]
            return None
        data = np.fromfile(path, dtype=">i2").reshape(3601, 3601).astype("float32")
        data[data < -1000] = np.nan
        self.tiles[key] = data
        return data

    def elevation(self, lon: float, lat: float) -> float | None:
        tile = self._tile(math.floor(lon), math.floor(lat))
        if tile is None:
            return None
        col = int(round((lon - math.floor(lon)) * 3600))
        row = int(round((math.ceil(lat) - lat) * 3600))
        col = min(max(col, 1), 3599)
        row = min(max(row, 1), 3599)
        val = float(tile[row, col])
        return val if math.isfinite(val) else None

    def slope_deg(self, lon: float, lat: float) -> float | None:
        tile = self._tile(math.floor(lon), math.floor(lat))
        if tile is None:
            return None
        col = int(round((lon - math.floor(lon)) * 3600))
        row = int(round((math.ceil(lat) - lat) * 3600))
        col = min(max(col, 1), 3599)
        row = min(max(row, 1), 3599)
        window = tile[row - 1:row + 2, col - 1:col + 2]
        if not np.all(np.isfinite(window)):
            return None
        dz_dy = (window[2, 1] - window[0, 1]) / (2 * 92.7)
        dz_dx = (window[1, 2] - window[1, 0]) / (2 * 92.7 * max(math.cos(math.radians(lat)), 0.2))
        return float(math.degrees(math.atan(math.hypot(dz_dx, dz_dy))))


def _dense(mask: np.ndarray, min_count: int) -> np.ndarray:
    if min_count <= 1:
        return mask
    acc = np.zeros(mask.shape, dtype="uint8")
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            acc += np.roll(np.roll(mask, dy, axis=0), dx, axis=1).astype("uint8")
    return mask & (acc >= min_count)


def _pct(values: np.ndarray, p: float) -> float:
    finite = values[np.isfinite(values)]
    return float(np.percentile(finite, p)) if finite.size else float("nan")


def _read_labeled() -> tuple[list[dict], np.ndarray]:
    rows = []
    with QUEUE.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            if not str(row.get("label") or "").strip():
                continue
            if row.get("lon") and row.get("lat"):
                rows.append(row)
    pts = np.array([(float(r["lon"]), float(r["lat"])) for r in rows], dtype=float)
    return rows, pts


def _far(lon: float, lat: float, pts: np.ndarray, buffer_m: float) -> bool:
    if pts.size == 0:
        return True
    dx = (lon - pts[:, 0]) * 111320.0 * math.cos(math.radians(lat))
    dy = (lat - pts[:, 1]) * 110540.0
    return bool(np.all(np.hypot(dx, dy) > buffer_m))


def _candidates_for_raster(path: Path, aoi: str, cfg: dict, kind: str,
                           stratum_name: str, rng: np.random.Generator, srtm: Srtm,
                           labeled: np.ndarray, buffer_m: float,
                           sample_cap: int = 4000) -> list[dict]:
    import rasterio
    from pyproj import Transformer

    with rasterio.open(path) as ds:
        bands = ds.read().astype("float32")
        transformer = Transformer.from_crs(ds.crs, 4326, always_xy=True)
        alarm, _span, r_bsi, d_ndvi, bsi, ndvi, mndwi = bands[:7]
        valid = (np.isfinite(bsi) & np.isfinite(ndvi) & (mndwi < 0))
        b_thr = _pct(bsi[valid], cfg.get("bsi_pct", 90))
        n_thr = _pct(ndvi[valid], cfg.get("ndvi_pct", 25))
        if kind == "high":
            r_thr = _pct(r_bsi[valid], cfg.get("r_bsi_pct", 75))
            mask = (valid & (bsi >= b_thr) & (r_bsi >= r_thr)
                    & (ndvi <= n_thr) & (alarm >= cfg.get("alarm", 2)))
            score = (bsi - b_thr) + (r_bsi - r_thr) + 0.05 * alarm - (ndvi - n_thr)
        elif kind == "construction":
            mask = (valid & (bsi >= b_thr) & (ndvi <= n_thr)
                    & (alarm >= cfg.get("alarm", 1)))
            score = (bsi - b_thr) + np.maximum(-d_ndvi, 0)
        else:
            mask = (valid & (ndvi >= n_thr) & (bsi <= b_thr)
                    & (alarm <= cfg.get("alarm_max", 0)))
            score = (ndvi - n_thr) - (bsi - b_thr)
        mask = _dense(mask, int(cfg.get("min_dense", 3)))
        idx = np.argwhere(mask)
        if len(idx) == 0:
            return []
        if len(idx) > sample_cap:
            pick = rng.choice(len(idx), size=sample_cap, replace=False)
            idx = idx[pick]
        out: list[dict] = []
        for row, col in idx:
            x, y = rasterio.transform.xy(ds.transform, row, col)
            lon, lat = transformer.transform(x, y)
            if not _far(lon, lat, labeled, buffer_m):
                continue
            slope = srtm.slope_deg(lon, lat)
            if kind == "construction":
                smax = cfg.get("slope_max")
                if smax is not None and (slope is None or slope > smax):
                    continue
            out.append({
                "aoi": aoi,
                "stratum": stratum_name,
                "alerted": "no" if kind == "forest" else "yes",
                "lon": round(float(lon), 7),
                "lat": round(float(lat), 7),
                "selection_score": round(float(score[row, col]), 5),
                "bsi": round(float(bsi[row, col]), 4),
                "ndvi": round(float(ndvi[row, col]), 4),
                "r_bsi": round(float(r_bsi[row, col]), 4),
                "alarm_scenes": int(alarm[row, col]) if np.isfinite(alarm[row, col]) else 0,
                "slope_deg": round(slope, 2) if slope is not None else "",
            })
        return out


def _thin(pool: list[dict], need: int, rng: random.Random, min_spacing_m: float,
          selected: list[dict], cap_by_aoi: int) -> list[dict]:
    rng.shuffle(pool)
    chosen: list[dict] = []
    aoi_count: dict[str, int] = {}
    for cand in pool:
        if len(chosen) >= need:
            break
        if aoi_count.get(cand["aoi"], 0) >= cap_by_aoi:
            continue
        if any(_distance(cand, other) < min_spacing_m for other in selected + chosen):
            continue
        chosen.append(cand)
        aoi_count[cand["aoi"]] = aoi_count.get(cand["aoi"], 0) + 1
    return chosen


def _distance(a: dict, b: dict) -> float:
    dx = (a["lon"] - b["lon"]) * 111320.0 * math.cos(math.radians(a["lat"]))
    dy = (a["lat"] - b["lat"]) * 110540.0
    return math.hypot(dx, dy)


def select_points(labeled: np.ndarray, seed: int, buffer_m: float,
                  min_spacing_m: float) -> list[dict]:
    """按方案二 D4.1 四层配额选点：25 报警区 / 15 未报警对照 / 10 栖霞 / 10 时间留出。

    报警池 = 高怀疑 + 施工混淆（模型有报警）；对照池 = 林地低变化且 alarm=0。
    各层互斥，合计 60；先保空间留出与时间留出，再补报警区与对照。
    """
    rng = np.random.default_rng(seed)
    prng = random.Random(seed)
    srtm = Srtm(ROOT)
    alarm_pool: list[dict] = []
    control_pool: list[dict] = []
    for cfg in HIGH_CONFIGS + CONS_CONFIGS:
        for aoi, name in AOI_RASTERS.items():
            path = RASTER_DIR / name
            if not path.is_file():
                continue
            kind = "high" if cfg in HIGH_CONFIGS else "construction"
            alarm_pool.extend(_candidates_for_raster(
                path, aoi, cfg, kind, "alarm_pool", rng, srtm,
                labeled, buffer_m))
        if len(alarm_pool) >= 160:
            break
    for cfg in FOREST_CONFIGS:
        for aoi, name in AOI_RASTERS.items():
            path = RASTER_DIR / name
            if not path.is_file():
                continue
            control_pool.extend(_candidates_for_raster(
                path, aoi, cfg, "forest", "unalerted_control", rng, srtm,
                labeled, buffer_m))
        if len(control_pool) >= 80:
            break
    print(f"[select] alarm_pool={len(alarm_pool)} control_pool={len(control_pool)}",
          flush=True)

    selected: list[dict] = []

    def _take(pool: list[dict], stratum: str, need: int,
              phases: list[str]) -> None:
        chosen = _thin(pool, need, prng, min_spacing_m, selected, cap_by_aoi=99)
        if len(chosen) < need:
            raise SystemExit(
                f"{stratum} 仅选到 {len(chosen)}/{need} 个盲点；"
                f"请放宽阈值/缩小间距，禁止用其他层凑数")
        for index, cand in enumerate(chosen):
            cand["stratum"] = stratum
            cand["phase_id"] = phases[index % len(phases)]
        selected.extend(chosen)
        print(f"[select] {stratum} chosen={len(chosen)}", flush=True)

    qixia_alarm = [c for c in alarm_pool if c["aoi"] in SPATIAL_HOLDOUT_AOIS]
    _take(qixia_alarm, "spatial_holdout_qixia",
          STRATUM_QUOTA["spatial_holdout_qixia"],
          ["P1_2023_2025_same_season", "P3_2022_2025_cross_period"])
    temporal_pool = [c for c in alarm_pool if c["aoi"] not in SPATIAL_HOLDOUT_AOIS]
    _take(temporal_pool, "temporal_holdout", STRATUM_QUOTA["temporal_holdout"],
          ["P2_2024_2026_temporal_holdout"])
    remaining_alarm = [c for c in alarm_pool if c not in selected]
    _take(remaining_alarm, "out_of_known_alarm",
          STRATUM_QUOTA["out_of_known_alarm"],
          ["P1_2023_2025_same_season", "P3_2022_2025_cross_period"])
    _take(control_pool, "unalerted_control", STRATUM_QUOTA["unalerted_control"],
          ["P1_2023_2025_same_season", "P3_2022_2025_cross_period"])
    if len(selected) != sum(STRATUM_QUOTA.values()):
        raise SystemExit(f"选点总数 {len(selected)} != 60")
    prng.shuffle(selected)
    for i, cand in enumerate(selected, 1):
        cand["blind_id"] = f"B60-{i:04d}"
        cand["spatial_holdout"] = (
            "yes" if cand["aoi"] in SPATIAL_HOLDOUT_AOIS else "no")
        cand["temporal_holdout"] = (
            "yes" if cand["stratum"] == "temporal_holdout" else "no")
        cand["is_out_of_known"] = "yes"
    return selected


# ---------------------------------------------------------------- wayback/chips
def _tile_url(release: str, z: int, x: int, y: int) -> str:
    return ("https://wayback.maptiles.arcgis.com/arcgis/rest/services/World_Imagery/"
            f"WMTS/1.0.0/default028mm/MapServer/tile/{release}/{z}/{y}/{x}")


def _fetch(url: str, path: Path) -> bool:
    if path.is_file() and path.stat().st_size > 512:
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 police-rs-blind60"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
            if len(data) < 512:
                return False
            path.write_bytes(data)
            return True
        except (urllib.error.URLError, OSError, TimeoutError):
            time.sleep(0.6 * (attempt + 1))
    return False


def _global_pixel(lon: float, lat: float, z: int) -> tuple[float, float]:
    n = 2 ** z * 256
    px = (lon + 180.0) / 360.0 * n
    sin_lat = math.sin(math.radians(lat))
    py = (0.5 - math.log((1 + sin_lat) / (1 - sin_lat)) / (4 * math.pi)) * n
    return px, py


def build_chip(lon: float, lat: float, release: str, out_path: Path,
               z: int = 16, crop_px: int = 512) -> dict:
    from PIL import Image, ImageDraw
    px, py = _global_pixel(lon, lat, z)
    tx, ty = int(px // 256), int(py // 256)
    mosaic = Image.new("RGB", (768, 768), (40, 40, 40))
    missing = 0
    for dyy in (-1, 0, 1):
        for dxx in (-1, 0, 1):
            x, y = tx + dxx, ty + dyy
            cache = CACHE / release / str(z) / f"{x}_{y}.jpg"
            ok = _fetch(_tile_url(release, z, x, y), cache)
            if not ok:
                missing += 1
                continue
            try:
                tile = Image.open(cache).convert("RGB")
            except OSError:
                missing += 1
                continue
            mosaic.paste(tile, ((dxx + 1) * 256, (dyy + 1) * 256))
    left = int(px - (tx - 1) * 256)
    top = int(py - (ty - 1) * 256)
    box = (max(0, left - crop_px // 2), max(0, top - crop_px // 2),
           max(0, left - crop_px // 2) + crop_px, max(0, top - crop_px // 2) + crop_px)
    chip = mosaic.crop(box)
    draw = ImageDraw.Draw(chip)
    cx, cy = crop_px // 2, crop_px // 2
    draw.line([(cx - 24, cy), (cx + 24, cy)], fill=(255, 40, 40), width=2)
    draw.line([(cx, cy - 24), (cx, cy + 24)], fill=(255, 40, 40), width=2)
    draw.text((8, 8), f"Wayback {release}", fill=(255, 255, 255))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    chip.save(out_path)
    return {"path": out_path, "missing_tiles": missing, "zoom": z,
            "size_px": crop_px}


def build_compare(baseline: Path, target: Path, out_path: Path,
                  baseline_date: str, target_date: str) -> Path:
    from PIL import Image, ImageDraw
    a = Image.open(baseline).convert("RGB")
    b = Image.open(target).convert("RGB")
    canvas = Image.new("RGB", (a.width + b.width + 4, max(a.height, b.height)), (255, 255, 255))
    canvas.paste(a, (0, 0))
    canvas.paste(b, (a.width + 4, 0))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([0, 0, canvas.width, 22], fill=(0, 0, 0))
    draw.text((8, 5), f"BASELINE {baseline_date}", fill=(255, 255, 0))
    draw.text((a.width + 12, 5), f"TARGET {target_date}", fill=(255, 255, 0))
    canvas.save(out_path)
    return out_path


def download_all(tasks: list[dict], workers: int = 8) -> dict[str, Any]:
    jobs = []
    results: dict[str, dict] = {}
    for task in tasks:
        for side in ("baseline", "target"):
            phase = PHASES[task["phase_id"]][side]
            out = OUT / "chips" / f"{task['blind_id']}_{side}.png"
            jobs.append((task["blind_id"], side, task["lon"], task["lat"],
                         phase["release"], out))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(build_chip, lon, lat, release, out): (bid, side)
                   for bid, side, lon, lat, release, out in jobs}
        for i, future in enumerate(as_completed(futures), 1):
            bid, side = futures[future]
            try:
                results[f"{bid}_{side}"] = future.result()
            except Exception as exc:  # noqa: BLE001 - 单幅失败不拖垮整批
                results[f"{bid}_{side}"] = {"error": str(exc)}
            if i % 10 == 0:
                print(f"[chips] {i}/{len(jobs)}", flush=True)
    compares = 0
    for task in tasks:
        base = OUT / "chips" / f"{task['blind_id']}_baseline.png"
        target = OUT / "chips" / f"{task['blind_id']}_target.png"
        if base.is_file() and target.is_file():
            build_compare(base, target, OUT / "chips" / f"{task['blind_id']}_compare.png",
                          PHASES[task["phase_id"]]["baseline"]["date"],
                          PHASES[task["phase_id"]]["target"]["date"])
            compares += 1
    missing = sum(1 for v in results.values() if v.get("missing_tiles") or v.get("error"))
    return {"chips": len(jobs), "compares": compares, "with_missing_tiles": missing}


# ---------------------------------------------------------------- output
def _wayback_url(lon: float, lat: float, release: str) -> str:
    return (f"https://livingatlas.arcgis.com/wayback/#active={release}"
            f"&mapCenter={lon}%2C{lat}%2C16")


def _copernicus_url(lon: float, lat: float) -> str:
    return (f"https://browser.dataspace.copernicus.eu/?zoom=16&lat={lat:.5f}&lng={lon:.5f}"
            "&datasetId=S2_L2A_CDAS")


def write_outputs(tasks: list[dict], manifest: dict) -> dict[str, Path]:
    OUT.mkdir(parents=True, exist_ok=True)
    review = OUT / "review"
    admin = OUT / "admin"
    review.mkdir(exist_ok=True)
    admin.mkdir(exist_ok=True)
    task_fields = [
        "blind_id", "phase_id", "baseline_window", "target_window", "chip_size_km",
        "lon", "lat", "chip_baseline", "chip_target", "chip_compare",
        "wayback_url_baseline", "wayback_url_target", "copernicus_url",
        "label", "reason_code", "note", "reviewer", "decision_time_min",
        "truth_source", "polygon_wkt",
    ]
    key_fields = [
        "blind_id", "stratum", "stratum_cn", "phase_id", "phase_kind", "aoi",
        "spatial_holdout", "temporal_holdout", "is_out_of_known", "is_alerted",
        "lon", "lat", "selection_score", "bsi", "ndvi",
        "r_bsi", "alarm_scenes", "slope_deg", "baseline_release", "target_release",
        "baseline_date", "target_date", "reference_polygon_wkt",
    ]
    task_rows = []
    key_rows = []
    for task in sorted(tasks, key=lambda t: t["blind_id"]):
        phase = PHASES[task["phase_id"]]
        task_rows.append({
            "blind_id": task["blind_id"], "phase_id": task["phase_id"],
            "baseline_window": phase["baseline"]["date"],
            "target_window": phase["target"]["date"], "chip_size_km": "1.0",
            "lon": task["lon"], "lat": task["lat"],
            "chip_baseline": f"chips/{task['blind_id']}_baseline.png",
            "chip_target": f"chips/{task['blind_id']}_target.png",
            "chip_compare": f"chips/{task['blind_id']}_compare.png",
            "wayback_url_baseline": _wayback_url(task["lon"], task["lat"],
                                                 phase["baseline"]["release"]),
            "wayback_url_target": _wayback_url(task["lon"], task["lat"],
                                               phase["target"]["release"]),
            "copernicus_url": _copernicus_url(task["lon"], task["lat"]),
            "label": "", "reason_code": "", "note": "", "reviewer": "",
            "decision_time_min": "", "truth_source": "", "polygon_wkt": "",
        })
        key_rows.append({
            "blind_id": task["blind_id"], "stratum": task["stratum"],
            "stratum_cn": STRATUM_CN[task["stratum"]], "phase_id": task["phase_id"],
            "phase_kind": phase["kind"], "aoi": task["aoi"],
            "spatial_holdout": task["spatial_holdout"],
            "temporal_holdout": task["temporal_holdout"],
            "is_out_of_known": task["is_out_of_known"],
            "is_alerted": task["alerted"],
            "lon": task["lon"],
            "lat": task["lat"], "selection_score": task["selection_score"],
            "bsi": task["bsi"], "ndvi": task["ndvi"], "r_bsi": task["r_bsi"],
            "alarm_scenes": task["alarm_scenes"], "slope_deg": task["slope_deg"],
            "baseline_release": phase["baseline"]["release"],
            "target_release": phase["target"]["release"],
            "baseline_date": phase["baseline"]["date"],
            "target_date": phase["target"]["date"],
            "reference_polygon_wkt": "",
        })
    task_path = review / "blind_60_tasks.csv"
    key_path = admin / "blind_60_answer_key.csv"
    scores_template = review / "blind_60_scores_template.csv"
    with scores_template.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["blind_id", "score"])
        writer.writeheader()
        writer.writerows({"blind_id": row["blind_id"], "score": ""} for row in task_rows)
    recon_path = review / "blind_60_reconciliation_template.csv"
    recon_fields = ["blind_id", "reviewer_1", "label_1", "reason_1", "time_1",
                    "reviewer_2", "label_2", "reason_2", "time_2", "agreement",
                    "adjudicator", "final_label", "final_reason"]
    with recon_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=recon_fields)
        writer.writeheader()
        writer.writerows({"blind_id": row["blind_id"]} for row in task_rows)
    with task_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=task_fields)
        writer.writeheader()
        writer.writerows(task_rows)
    with key_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=key_fields)
        writer.writeheader()
        writer.writerows(key_rows)
    features = []
    for task, key in zip(sorted(tasks, key=lambda t: t["blind_id"]),
                         sorted(key_rows, key=lambda r: r["blind_id"])):
        features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [task["lon"], task["lat"]]},
            "properties": {k: key[k] for k in key_fields if k not in {"lon", "lat"}},
        })
    geojson_path = admin / "blind_60_tasks.geojson"
    geojson_path.write_text(json.dumps({"type": "FeatureCollection",
                                        "features": features}, ensure_ascii=False,
                                       indent=2), encoding="utf-8")
    manifest_path = OUT / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    checks = {}
    for path in (task_path, key_path, geojson_path):
        checks[path.relative_to(OUT).as_posix()] = hashlib.sha256(
            path.read_bytes()).hexdigest()
    manifest["sha256"] = checks
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    return {"tasks": task_path, "key": key_path, "geojson": geojson_path,
            "manifest": manifest_path}


def write_protocol(manifest: dict) -> Path:
    path = OUT / "README_双盲协议.md"
    strata_lines = "\n".join(
        f"| `{s}` | {STRATUM_CN[s]} | {manifest['counts_by_stratum'].get(s, 0)} |"
        for s in STRATA)
    phase_lines = "\n".join(
        f"| `{p}` | {v['kind']} | {v['baseline']['date']} (`{v['baseline']['release']}`) "
        f"| {v['target']['date']} (`{v['target']['release']}`) "
        f"| {manifest['counts_by_phase'].get(p, 0)} |"
        for p, v in PHASES.items())
    path.write_text(f"""# 60 点位×时相双盲试炼协议（方案 3 第 2 步）

- 批次：`{manifest['batch_id']}`，生成于 `{manifest['generated_at']}`，随机种子 `{manifest['seed']}`
- 规模：`{manifest['n_tasks']}` 个“点位×时相”任务；每点两期标准 1 km 图幅
- 空间隔离：距现有 42 条已核验样本 `>={manifest['buffer_from_labeled_m']}` m；盲点之间 `>={manifest['min_spacing_m']}` m
- 独立空间留出：`{', '.join(sorted(SPATIAL_HOLDOUT_AOIS))}`（无现有训练样本）
- 未来时间留出：`P2_2024_2026_temporal_holdout`（目标期 2026-06，晚于现有样本）

## 1. 盲测规则（必须遵守）

1. **复核员只见** `review/blind_60_tasks.csv` 与 `chips/*.png`：中心坐标、两期图幅、客观编号；
   不得查看 `admin/`、`manifest.json` 中的抽样层、候选分数、AOI 名称或既有已知点名称。
2. **算法组在 60 条全部锁定前不得查看已填 `label`**；模型分数在标注锁定后由算法组一次性提交
   `blind_60_scores.csv`（`blind_id,score`），再运行评分脚本。封存分已提前生成在
   `admin/blind_60_scores_frozen.csv`（60/60，仅管理员可见），开标后复制到 `review/` 参与评分。
3. 任务表不含模型打分、候选排名、已知点名称；如发现泄露，本批结果作废。
4. 拿不准的任务填 `label=uncertain`，不得硬猜；`truth_source` 只能填
   `highres_visual_wayback`，**严禁**把目视写成 `field_survey`。
5. 建议 20% 任务由第二名复核员独立判读，分歧由第三人裁决并记录。

## 2. 抽样层（仅管理员可见，四层配额合计 60）

| 层 ID | 含义 | 任务数 |
|---|---|---|
{strata_lines}

四层定义与方案二 D4.1 一致：`out_of_known_alarm` 为已知点外模型报警区（≥25）、
`unalerted_control` 为未报警随机对照（≥15）、`spatial_holdout_qixia` 为空间留出县区（≥10）、
`temporal_holdout` 为时间留出期（≥10，统一 P2 目标期 2026-06）。各层互斥，禁止用其他层凑数。
抽样层只是选择先验，不是真值；真值以复核员两期目视判读为准。

## 3. 时相组合

| 相位 | 类型 | 基线期 | 目标期 | 任务数 |
|---|---|---|---|---|
{phase_lines}

## 4. 复核字段

- `label`：`positive` / `negative` / `uncertain`
- `reason_code`：`MINE_PIT` / `MINE_STOCKPILE` / `SAND_BARGE` / `CONSTRUCTION` /
  `GREENHOUSE` / `AGRI_CLEARING` / `WATER_GLINT` / `NATURAL_BARE` / `OTHER`
- `decision_time_min`：从打开图幅到做出判读的分钟数（用于业务提效对照）
- `polygon_wkt`：可选，勾绘疑似斑块轮廓（用于 IoU；无参考面时不计算）

## 5. 评分口径

- 排序：`P@5`、`P@20`、`R@20`、`AP`（未校准排序分，不是违法概率）；
- 误报：`Top-20` 内负样本数 / 图幅并集面积 × 100（`FP/100 km²`）；
- 业务：人工复核中位耗时，及相对纯人工基线的变化率（目标 `>=20%`，且 `R@20` 损失 `<=5` 个百分点）；
- 斑块：有参考多边形时计算 IoU，无参考时报告 `null`，禁止编造；
- 分组：按抽样层、时相、空间留出（qixia）与未来时间留出分别报告；
- **抽样边界**：`out_of_known_alarm`/`temporal_holdout`/`spatial_holdout_qixia` 按 2026-12-03 变化栅格分位阈值抽样，
  `unalerted_control` 为低变化且 alarm=0 的随机对照，因此 `P@20`、`FP/100 km²` 只在本分层样本内可解释，
  **不是全市总体估计**；报告须同时给出分层构成与样本量。

## 6. 通过条件与 M2 联动

`scripts/yantai_blind60_score.py` 的通过条件：60 条全部复核（`positive/negative/uncertain`）、
可用正样本 `>=10`、指标可计算、无协议泄露、`R@20 >= {manifest['reference_r20']*100:.2f}% - 5pp`、
**提供纯人工阅图中位耗时基线且复核耗时降幅 `>=20%`**、
空间留出与未来时间留出均有报告。满足后可用 `--write-evidence` 写入
`data/yantai_samples/m2_gate_evidence.json`；M2 仍需总数 `>=100`、现地 `>=30`、
独立片区正样本占比 `>=30%`，缺一自动锁在 M1。

## 7. 复现

```bash
.venv/Scripts/python.exe scripts/yantai_blind60_build.py --chips
.venv/Scripts/python.exe scripts/yantai_blind60_score.py \\
  --tasks data/yantai_samples/blind60/review/blind_60_tasks.csv \\
  --key data/yantai_samples/blind60/admin/blind_60_answer_key.csv \\
  --scores data/yantai_samples/blind60/review/blind_60_scores.csv
```

## 8. 边界

- 抽样层由 2026-12-03 GEE 变化栅格的分位阈值生成，仅用于分层，不是真值；
- 图幅来自 Esri Wayback 对应释放版；释放日不等于该点位实际拍摄日，复核时须在 `note` 记录图幅可见日期/季节；可能有云与镶嵌差异；
- 现有 42 条样本的 `wayback_url` 曾统一指向 `active=3692`（2026-11-18 释放版），与 `capture_date` 不一致；复核旧样本时须按 `capture_date` 重选释放版，本批已按日期使用正确 release；
- 2026-12-06 20:55 方案 1 隔离 2026-12-03 河道批次 5 条负样本（见 `../quarantine_20261203/`），live 样本降为 37 条；本批盲点仍按生成时 42 条计算空间缓冲；
- 封存分来自生成时的生效发布（见 `admin/blind_60_scores_frozen.meta.json` 的 `release_id` 与 `n_matched_events`）：
  点位落在陆地事件多边形内或边界 <=50 m 才取模型分，无覆盖记 0（未报警），不补伪分；
  正式人工标注前如模型换版，须重跑 `yantai_blind60_freeze_scores.py` 并保留旧得分表；
- 本批为**目视盲测**，不替代现地/无人机核查；`field_verified` 仍为 0 时不得称 M2。
""", encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    global OUT
    parser = argparse.ArgumentParser(description="生成 60 点位×时相双盲批次")
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--seed", type=int, default=20261206)
    parser.add_argument("--buffer-m", type=float, default=2000.0)
    parser.add_argument("--min-spacing-m", type=float, default=800.0)
    parser.add_argument("--chips", action="store_true", help="下载 Wayback 两期图幅")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args(argv)

    OUT = args.out
    labeled_rows, labeled = _read_labeled()
    print(f"[input] 已核验样本 {len(labeled_rows)} 条；buffer={args.buffer_m} m；"
          f"spacing={args.min_spacing_m} m", flush=True)
    tasks = select_points(labeled, args.seed, args.buffer_m, args.min_spacing_m)
    chip_info = {"chips": 0, "compares": 0, "with_missing_tiles": 0}
    if args.chips:
        chip_info = download_all(tasks, workers=args.workers)
    counts_by_stratum = {s: sum(1 for t in tasks if t["stratum"] == s) for s in STRATA}
    counts_by_phase = {p: sum(1 for t in tasks if t["phase_id"] == p) for p in PHASE_ORDER}
    counts_by_aoi: dict[str, int] = {}
    for task in tasks:
        counts_by_aoi[task["aoi"]] = counts_by_aoi.get(task["aoi"], 0) + 1
    manifest = {
        "batch_id": "YT-BLIND60-20261207-G4",
        "generated_at": "2026-12-07",
        "seed": args.seed,
        "n_tasks": len(tasks),
        "buffer_from_labeled_m": args.buffer_m,
        "min_spacing_m": args.min_spacing_m,
        "n_labeled_reference": len(labeled_rows),
        "counts_by_stratum": counts_by_stratum,
        "strata_quota": STRATUM_QUOTA,
        "selection_rules": {
            "out_of_known_alarm": "高怀疑/施工混淆池中 alarm>=1 且距已知样本 >=buffer_m，25 条",
            "unalerted_control": "林地低变化池且 alarm=0，15 条",
            "spatial_holdout_qixia": "栖霞 AOI 报警池，10 条",
            "temporal_holdout": "非栖霞报警池，统一 P2 目标期 2026-06，10 条",
        },
        "counts_by_phase": counts_by_phase,
        "counts_by_aoi": counts_by_aoi,
        "spatial_holdout_aois": sorted(SPATIAL_HOLDOUT_AOIS),
        "reference_r20": 0.7857,
        "r20_tolerance_pp": 5.0,
        "chip": {"zoom": 16, "crop_px": 512, "chip_km": 1.0,
                 "baseline_target": "Esri World Imagery Wayback"},
        "phases": PHASES,
        "strata": STRATUM_CN,
        "sources": [str((RASTER_DIR / name).relative_to(ROOT)) for name in AOI_RASTERS.values()],
        "chip_run": chip_info,
        "protocol": {
            "review_sheet_excludes": ["stratum", "score", "rank", "known_site", "aoi"],
            "scores_released_after_labels_locked": True,
            "field_verified": 0,
        },
    }
    paths = write_outputs(tasks, manifest)
    protocol = write_protocol(manifest)
    print(json.dumps({"tasks": str(paths["tasks"]), "key": str(paths["key"]),
                      "protocol": str(protocol), "chips": chip_info,
                      "counts_by_stratum": counts_by_stratum,
                      "counts_by_phase": counts_by_phase,
                      "counts_by_aoi": counts_by_aoi}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())