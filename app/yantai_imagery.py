"""烟台同步影像精查：影像对清单、不可变版本图层与格网点查/选区统计。

与 ``app/yantai_api.py`` 的 ``/regions``、``/asset`` 保持向后兼容：
- 有 ``data/yantai_rs/pairs/{pair_id}/current.json`` 时返回版本化外扩清单；
- 尚未生成新资产时降级返回旧 PNG 预览清单（``preview_only``）；
- ``data/yantai_verified_2025_2026`` 的定年证据包按 ``event_pack`` 适配，
  使用 ``pairs/events/{event_id}/`` 下像素级对齐的真彩 PNG。

口径见 docs/烟台同步影像精查满幅与真实影像放大优化实施方案-20261209.md：
10 m 网格算 NDVI，20 m 网格算 BSI；共同有效像元才计差值，缺测不按 0 处理。
"""
from __future__ import annotations

import json
import math
import re
import threading
from pathlib import Path
from typing import Literal

import numpy as np
import rasterio
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from rasterio.features import rasterize
from rasterio.warp import transform as warp_transform, transform_bounds, transform_geom
from rasterio.windows import Window
from shapely.geometry import shape
from starlette.concurrency import run_in_threadpool

from app import config

router = APIRouter(prefix="/api/yantai/imagery", tags=["yantai-imagery"])

DATA_DIR = config.DATA / "yantai_rs"
PAIRS_ROOT = DATA_DIR / "pairs"
EVENTS_ROOT = PAIRS_ROOT / "events"
VERIFIED_DIR = config.DATA / "yantai_verified_2025_2026"

CRS = "EPSG:32651"
PAIR_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,39}$")
VERSION_RE = re.compile(r"^v[0-9]{8}_[0-9]{2}$")
EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
EVENT_LAYER_RE = re.compile(r"^T[0-9]+_[A-Za-z0-9_]+_rgb\.png$")

LAYERS = {"before_rgb.png", "after_rgb.png", "mask_base.png", "mask_now.png",
          "mask_base20.png", "mask_now20.png", "d_ndvi.png", "d_bsi.png",
          "mask_gaps.geojson"}
LAYER_MEDIA = {".png": "image/png", ".geojson": "application/geo+json"}

REGION_SPECS = [
    {"id": "p07_2023b", "dir": DATA_DIR / "p07_2023b", "label": "P07 样区 · 跨三年"},
    {"id": "p07_recent", "dir": DATA_DIR / "p07", "label": "P07 样区 · 近一年"},
    {"id": "p01", "dir": DATA_DIR / "p01", "label": "P01 样区"},
]
REGION_SPECS_BY_ID = {spec["id"]: spec for spec in REGION_SPECS}

MASK_LABELS = {0: "有效陆地", 1: "无覆盖/NoData", 2: "云", 3: "云影",
               4: "冰雪", 5: "水体", 6: "暗像元/地形阴影"}
COVERAGE_GATE = 0.8
MAX_POLYGON_VERTICES = 500
MAX_POLYGON_AREA_KM2 = 50.0

_MANIFEST_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_LOCK = threading.Lock()


def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {} if default is None else default


def _current_version(pair_id: str) -> str | None:
    pointer = _read_json(PAIRS_ROOT / pair_id / "current.json")
    version = pointer.get("version_id")
    return version if version and VERSION_RE.fullmatch(version) else None


def _manifest(pair_id: str, version: str | None = None) -> dict | None:
    if not PAIR_ID_RE.fullmatch(pair_id):
        return None
    version = version or _current_version(pair_id)
    if not version or not VERSION_RE.fullmatch(version):
        return None
    path = PAIRS_ROOT / pair_id / "versions" / version / "manifest.json"
    if not path.is_file():
        return None
    mtime = path.stat().st_mtime
    key = f"{pair_id}/{version}"
    with _CACHE_LOCK:
        cached = _MANIFEST_CACHE.get(key)
        if cached and cached[0] == mtime:
            return cached[1]
    manifest = _read_json(path)
    if manifest.get("version_id") != version:
        return None
    with _CACHE_LOCK:
        _MANIFEST_CACHE[key] = (mtime, manifest)
    return manifest


def _layer_urls(pair_id: str, version: str) -> dict[str, str]:
    base = f"/api/yantai/imagery/{pair_id}/v/{version}"
    return {name.rsplit(".", 1)[0]: f"{base}/{name}" for name in LAYERS}


def _region_pair_item(spec: dict) -> dict | None:
    manifest = _manifest(spec["id"])
    if manifest:
        version = manifest["version_id"]
        item = {
            "pair_id": spec["id"],
            "kind": "region_pair",
            "label": manifest.get("label") or spec["label"],
            "version_id": version,
            "status": manifest.get("status"),
            "quant_ready": bool(manifest.get("quant_ready")),
            "crs_analysis": manifest.get("crs_analysis") or CRS,
            "aoi_bounds_utm": manifest.get("aoi_bounds_utm"),
            "extent_bounds_utm": manifest.get("extent_bounds_utm"),
            "grids": manifest.get("grids"),
            "phases": manifest.get("phases"),
            "registration": manifest.get("registration"),
            "layers": _layer_urls(spec["id"], version),
            "mask_codes": manifest.get("mask_codes"),
            "created_at": manifest.get("created_at"),
        }
        return item

    summary = _read_json(spec["dir"] / "summary.json")
    bbox = summary.get("bbox_wgs84")
    if not bbox or len(bbox) != 4:
        return None
    before = spec["dir"] / "before.png"
    after = spec["dir"] / "after.png"
    if not before.is_file() or not after.is_file():
        return None
    ub = transform_bounds("EPSG:4326", CRS, *bbox, densify_pts=21)
    width = max(1, round((ub[2] - ub[0]) / 10))
    height = max(1, round((ub[3] - ub[1]) / 10))
    dates = summary.get("dates") or {}
    items = summary.get("items") or {}
    base_url = f"/api/yantai/asset/{spec['id']}"
    return {
        "pair_id": spec["id"],
        "kind": "region_pair",
        "label": spec["label"],
        "version_id": None,
        "status": "preview_only",
        "quant_ready": False,
        "crs_analysis": CRS,
        "aoi_bounds_utm": [round(v, 3) for v in ub],
        "extent_bounds_utm": [round(v, 3) for v in ub],
        "grids": {
            "g10": {"width": width, "height": height, "gsd_m": 10,
                    "transform": [10.0, 0.0, round(ub[0], 3), 0.0, -10.0, round(ub[3], 3)]},
            "g20": None,
        },
        "phases": [
            {"role": "base", "date": dates.get("base"), "item_id": items.get("base")},
            {"role": "now", "date": dates.get("now"), "item_id": items.get("now")},
        ],
        "registration": {"passed": None, "note": "旧 PNG 预览，未做配准评估"},
        "layers": {"before_rgb": f"{base_url}/before.png",
                   "after_rgb": f"{base_url}/after.png"},
        "mask_codes": None,
        "created_at": None,
    }


def _event_item(event_id: str) -> dict | None:
    if not EVENT_ID_RE.fullmatch(event_id):
        return None
    index = _read_json(EVENTS_ROOT / event_id / "index.json")
    records = index.get("phases") or []
    if not records:
        return None
    phases = []
    for record in records:
        bounds = record.get("bounds_utm")
        if not bounds or len(bounds) != 4:
            continue
        phases.append({
            "role": record.get("phase"),
            "date": str(record.get("date") or "")[:10] or None,
            "sensor": "S2",
            "item_id": record.get("scene_id"),
            "image": f"/api/yantai/imagery/events/{event_id}/{record.get('rgb')}",
            "bounds_utm": bounds,
            "width": record.get("width"),
            "height": record.get("height"),
            "valid_ratio": record.get("valid_ratio"),
            "ndvi_median": record.get("ndvi_median"),
            "bsi_median": record.get("bsi_median"),
        })
    if not phases:
        return None
    status = "ready_pair" if len(phases) >= 2 else "single_phase"
    extent = [min(p["bounds_utm"][0] for p in phases),
              min(p["bounds_utm"][1] for p in phases),
              max(p["bounds_utm"][2] for p in phases),
              max(p["bounds_utm"][3] for p in phases)]
    first, last = phases[0], phases[-1]
    return {
        "pair_id": event_id,
        "kind": "event_pack",
        "label": event_id,
        "version_id": "events_v1",
        "status": status,
        "quant_ready": len(phases) >= 2,
        "crs_analysis": CRS,
        "aoi_bounds_utm": extent,
        "extent_bounds_utm": extent,
        "grids": None,
        "phases": phases,
        "registration": {"passed": None, "note": "年度证据包，未做配准评估"},
        "layers": {"before_rgb": first["image"], "after_rgb": last["image"]},
        "mask_codes": None,
        "created_at": index.get("generated_at"),
    }


def pair_items(event_id: str | None = None, region_id: str | None = None) -> list[dict]:
    items: list[dict] = []
    if event_id:
        item = _event_item(event_id)
        return [item] if item else []
    if region_id:
        spec = next((s for s in REGION_SPECS if s["id"] == region_id), None)
        item = _region_pair_item(spec) if spec else None
        return [item] if item else []
    for spec in REGION_SPECS:
        item = _region_pair_item(spec)
        if item:
            items.append(item)
    if EVENTS_ROOT.is_dir():
        for directory in sorted(EVENTS_ROOT.iterdir()):
            item = _event_item(directory.name)
            if item:
                items.append(item)
    return items


# --------------------------------------------------------------------------- 路由
@router.get("/pairs")
def lists_pairs(event_id: str | None = Query(default=None, max_length=64),
                region_id: str | None = Query(default=None, max_length=40)):
    return {
        "items": pair_items(event_id=event_id, region_id=region_id),
        "coverage_gate": COVERAGE_GATE,
        "note": ("ready_pair 可做定量统计；preview_only 仅供目视；"
                 "event_pack 为年度定年证据包。缺测不按 0 处理。"),
    }


@router.get("/pairs/{pair_id}")
def pair_detail(pair_id: str):
    if not PAIR_ID_RE.fullmatch(pair_id) and not EVENT_ID_RE.fullmatch(pair_id):
        raise HTTPException(404, "影像对不存在")
    item = None
    if EVENT_ID_RE.fullmatch(pair_id):
        item = _event_item(pair_id)
    if item is None and PAIR_ID_RE.fullmatch(pair_id):
        item = _region_pair_item({"id": pair_id,
                                  "dir": REGION_SPECS_BY_ID.get(pair_id, {}).get(
                                      "dir", PAIRS_ROOT / pair_id),
                                  "label": pair_id})
    if item is None:
        raise HTTPException(404, "影像对不存在")
    return item


@router.get("/events/{event_id}/{name}")
def event_layer(event_id: str, name: str):
    if not (EVENT_ID_RE.fullmatch(event_id) and EVENT_LAYER_RE.fullmatch(name)):
        raise HTTPException(404, "图层不存在")
    path = EVENTS_ROOT / event_id / name
    if not path.is_file():
        raise HTTPException(404, "图层不存在")
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})


@router.get("/{pair_id}/v/{version_id}/{layer}")
def pair_layer(pair_id: str, version_id: str, layer: str):
    if not (PAIR_ID_RE.fullmatch(pair_id) and VERSION_RE.fullmatch(version_id)
            and layer in LAYERS):
        raise HTTPException(404, "图层不存在")
    manifest = _manifest(pair_id, version_id)
    if manifest is None or layer not in (manifest.get("files") or {}):
        raise HTTPException(404, "图层不存在")
    path = (PAIRS_ROOT / pair_id / "versions" / version_id / layer).resolve()
    root = (PAIRS_ROOT / pair_id / "versions" / version_id).resolve()
    if root not in path.parents or not path.is_file():
        raise HTTPException(404, "图层不存在")
    media = LAYER_MEDIA.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(path, media_type=media,
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})


# --------------------------------------------------------------------------- 统计
class StatsIn(BaseModel):
    version_id: str | None = Field(default=None, max_length=32)
    mode: Literal["point", "polygon"]
    geometry: dict
    crs: str = Field(default="EPSG:4326", max_length=32)
    scope: Literal["aoi", "extent"] = "extent"
    base_phase: str | None = Field(default=None, max_length=64)
    now_phase: str | None = Field(default=None, max_length=64)


def _utm_geometry(raw: dict, crs: str) -> dict:
    if not raw or raw.get("type") not in ("Point", "Polygon", "MultiPolygon"):
        raise HTTPException(400, "geometry 仅支持 Point/Polygon/MultiPolygon")
    try:
        if crs.upper() in ("EPSG:32651", "32651"):
            return raw
        return transform_geom(crs, CRS, raw)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"geometry 无法投影到 {CRS}: {exc}") from exc


def _count_vertices(geom: dict) -> int:
    if geom.get("type") == "Point":
        return 1
    polygons = [geom.get("coordinates")] if geom.get("type") == "Polygon" \
        else geom.get("coordinates") or []
    total = 0
    for poly in polygons:
        for ring in poly:
            total += len(ring)
    return total


def _mask_breakdown(array: np.ndarray) -> dict[str, int]:
    values, counts = np.unique(array[np.isfinite(array)].astype("int16"),
                               return_counts=True)
    return {str(int(v)): int(c) for v, c in zip(values, counts)}


def _pair_stats(pair_id: str, version: str, body: StatsIn) -> dict:
    manifest = _manifest(pair_id, version)
    if manifest is None:
        raise HTTPException(404, "影像对版本不存在")
    root = PAIRS_ROOT / pair_id / "versions" / version
    if not (root / "grid10m.tif").is_file() or not (root / "grid20m.tif").is_file():
        raise HTTPException(409, "该版本缺少定量网格")
    geom_utm = _utm_geometry(body.geometry, body.crs)
    return _compute_grid_stats(
        manifest=manifest, geom=geom_utm, mode=body.mode,
        grid10=root / "grid10m.tif", grid20=root / "grid20m.tif",
        pair_id=pair_id, version=version, kind="region_pair",
        scope=body.scope,
    )


def _event_stats(event_id: str, body: StatsIn) -> dict:
    index = _read_json(EVENTS_ROOT / event_id / "index.json")
    records = [r for r in (index.get("phases") or [])
               if (VERIFIED_DIR / event_id / str(r.get("tif") or "")).is_file()]
    if len(records) < 2:
        raise HTTPException(409, "该事件少于两期可定量影像")
    by_phase = {str(r.get("phase")): r for r in records}
    base = by_phase.get(body.base_phase or "") or records[0]
    now = by_phase.get(body.now_phase or "") or records[-1]
    if base is now:
        raise HTTPException(400, "基线期与当前期不能相同")
    ordered = [record for record in records
               if record["phase"] in (base.get("phase"), now.get("phase"))]
    geom_utm = _utm_geometry(body.geometry, body.crs)
    base_path = VERIFIED_DIR / event_id / base["tif"]
    now_path = VERIFIED_DIR / event_id / now["tif"]
    return _compute_event_stats(
        event_id=event_id, records=ordered, geom=geom_utm, mode=body.mode,
        base_path=base_path, now_path=now_path, scope=body.scope,
    )


def _resolve_pair_id(pair_id: str, version: str | None) -> tuple[str, str, str]:
    if PAIR_ID_RE.fullmatch(pair_id):
        if version and _manifest(pair_id, version):
            return "region_pair", pair_id, version
        current = _current_version(pair_id)
        if current:
            return "region_pair", pair_id, current
    if EVENT_ID_RE.fullmatch(pair_id):
        return "event_pack", pair_id, "events_v1"
    raise HTTPException(404, "影像对不存在")


@router.post("/{pair_id}/stats")
async def pair_stats(pair_id: str, body: StatsIn):
    kind, key, version = _resolve_pair_id(pair_id, body.version_id)
    if body.mode == "polygon":
        if _count_vertices(body.geometry) > MAX_POLYGON_VERTICES:
            raise HTTPException(400, f"多边形顶点数超过 {MAX_POLYGON_VERTICES}")
        try:
            area = shape(_utm_geometry(body.geometry, body.crs)).area / 1_000_000.0
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, f"geometry 无效: {exc}") from exc
        if area > MAX_POLYGON_AREA_KM2:
            raise HTTPException(400, f"选区面积超过 {MAX_POLYGON_AREA_KM2:g} km²")
    if kind == "region_pair":
        result = await run_in_threadpool(_pair_stats, key, version, body)
    else:
        result = await run_in_threadpool(_event_stats, key, body)
    result["pair_id"] = pair_id
    result["version_id"] = version
    return result


# --------------------------------------------------------------------------- 网格计算
def _window(src, bounds):
    win = src.window(*bounds)
    win = win.round_offsets().round_lengths()
    col0 = max(0, int(win.col_off))
    row0 = max(0, int(win.row_off))
    col1 = min(src.width, int(win.col_off + win.width))
    row1 = min(src.height, int(win.row_off + win.height))
    if col1 <= col0 or row1 <= row0:
        return None
    return Window(col0, row0, col1 - col0, row1 - row0)


def _read_band(src, name: str, win):
    try:
        index = src.indexes[list(src.descriptions).index(name)]
    except ValueError as exc:
        raise HTTPException(500, f"栅格缺少波段 {name}") from exc
    return src.read(index, window=win).astype("float32")


def _median_stats(base: np.ndarray, now: np.ndarray,
                  mask_base: np.ndarray | None, mask_now: np.ndarray | None,
                  valid_union: np.ndarray | None = None) -> dict:
    finite = np.isfinite(base) & np.isfinite(now)
    if mask_base is not None:
        finite &= mask_base == 0
    if mask_now is not None:
        finite &= mask_now == 0
    total = int(base.size)
    common = int(finite.sum())
    out = {
        "total_pixels": total,
        "valid_base": int((np.isfinite(base) & ((mask_base == 0)
                          if mask_base is not None else True)).sum()),
        "valid_now": int((np.isfinite(now) & ((mask_now == 0)
                         if mask_now is not None else True)).sum()),
        "valid_common": common,
        "common_ratio": round(common / total, 4) if total else 0.0,
        "meets_coverage_gate": bool(total and common / total >= COVERAGE_GATE),
        "base_median": None, "now_median": None, "diff_median": None,
    }
    if common:
        out["base_median"] = round(float(np.median(base[finite])), 6)
        out["now_median"] = round(float(np.median(now[finite])), 6)
        out["diff_median"] = round(float(np.median(now[finite] - base[finite])), 6)
    return out


def _point_value(src, win, name):
    try:
        index = list(src.descriptions).index(name) + 1
    except ValueError:
        return None
    value = src.read(index, window=win)[0, 0]
    return float(value) if np.isfinite(value) else None


def _compute_grid_stats(manifest: dict, geom: dict, mode: str, grid10: Path,
                        grid20: Path, pair_id: str, version: str, kind: str,
                        scope: str) -> dict:
    geom_shape = shape(geom)
    minx, miny, maxx, maxy = geom_shape.bounds
    registration_ok = bool((manifest.get("registration") or {}).get("passed"))
    phases = manifest.get("phases") or []
    result = {
        "kind": kind,
        "mode": mode,
        "scope": scope,
        "crs_analysis": CRS,
        "phases": [{"role": p.get("role"), "date": p.get("date"),
                    "item_id": p.get("item_id"), "sensor": p.get("sensor")}
                   for p in phases],
        "registration_passed": registration_ok,
        "registration": manifest.get("registration"),
        "mask_codes": manifest.get("mask_codes") or
                      {str(k): v for k, v in MASK_LABELS.items()},
        "geometry_utm": geom,
        "area_ha_geom": round(geom_shape.area / 10000.0, 4),
        "thresholds": {"coverage_gate": COVERAGE_GATE},
        "notes": [],
    }
    aoi = manifest.get("aoi_bounds_utm") or []
    if scope == "aoi" and len(aoi) == 4:
        inside = geom_shape.within(shape({"type": "Polygon", "coordinates": [[
            [aoi[0], aoi[1]], [aoi[2], aoi[1]], [aoi[2], aoi[3]],
            [aoi[0], aoi[3]], [aoi[0], aoi[1]]]]}))
        result["within_aoi"] = bool(inside)
    else:
        result["within_aoi"] = None

    with rasterio.open(grid10) as s10, rasterio.open(grid20) as s20:
        if mode == "point":
            col = int(math.floor((geom_shape.x - s10.transform.c) / 10.0))
            row = int(math.floor((s10.transform.f - geom_shape.y) / 10.0))
            if not (0 <= col < s10.width and 0 <= row < s10.height):
                raise HTTPException(400, "点位不在影像范围内")
            pw = Window(col, row, 1, 1)
            c20, r20 = col // 2, row // 2
            pw20 = Window(c20, r20, 1, 1)
            ndvi_base = _point_value(s10, pw, "ndvi_base")
            ndvi_now = _point_value(s10, pw, "ndvi_now")
            d_ndvi_ds = _point_value(s10, pw, "d_ndvi")
            bsi_base = _point_value(s20, pw20, "bsi_base")
            bsi_now = _point_value(s20, pw20, "bsi_now")
            d_bsi_ds = _point_value(s20, pw20, "d_bsi")
            mb = s10.read(list(s10.descriptions).index("mask_base") + 1, window=pw)[0, 0]
            mn = s10.read(list(s10.descriptions).index("mask_now") + 1, window=pw)[0, 0]
            mb20 = s20.read(list(s20.descriptions).index("mask_base") + 1, window=pw20)[0, 0]
            mn20 = s20.read(list(s20.descriptions).index("mask_now") + 1, window=pw20)[0, 0]
            code_b, code_n = int(mb), int(mn)
            valid = registration_ok and code_b == 0 and code_n == 0
            d_ndvi = (round(ndvi_now - ndvi_base, 6)
                      if valid and ndvi_base is not None and ndvi_now is not None else None)
            d_bsi = (round(bsi_now - bsi_base, 6)
                     if valid and bsi_base is not None and bsi_now is not None else None)
            reasons = []
            if not registration_ok:
                reasons.append("配准未达标，暂停发布差值")
            if code_b != 0 or code_n != 0:
                reasons.append(f"该点非共同有效像元（{MASK_LABELS.get(code_b, code_b)} / "
                               f"{MASK_LABELS.get(code_n, code_n)}），差值置空")
            return {
                **result,
                "point_utm": [round(geom_shape.x, 3), round(geom_shape.y, 3)],
                "pixel": {"g10": {"col": col, "row": row},
                          "g20": {"col": c20, "row": r20}},
                "ndvi": {"base": ndvi_base, "now": ndvi_now, "delta": d_ndvi,
                         "delta_dataset": d_ndvi_ds},
                "bsi": {"base": bsi_base, "now": bsi_now, "delta": d_bsi,
                        "delta_dataset": d_bsi_ds},
                "mask": {
                    "base_code": code_b, "base_label": MASK_LABELS.get(code_b, "未知"),
                    "now_code": code_n, "now_label": MASK_LABELS.get(code_n, "未知"),
                    "base_code_20m": int(mb20), "now_code_20m": int(mn20),
                },
                "valid": bool(valid),
                "reason": "；".join(reasons) or None,
            }
        w10 = _window(s10, (minx, miny, maxx, maxy))
        w20 = _window(s20, (minx, miny, maxx, maxy))
        if w10 is None or w20 is None:
            raise HTTPException(400, "选区不在影像范围内")
        # polygon：按像元中心入框
        tr10 = s10.window_transform(w10)
        tr20 = s20.window_transform(w20)
        m10 = rasterize([(geom, 1)], out_shape=(w10.height, w10.width),
                        transform=tr10, fill=0, dtype="uint8").astype(bool)
        m20 = rasterize([(geom, 1)], out_shape=(w20.height, w20.width),
                        transform=tr20, fill=0, dtype="uint8").astype(bool)
        if not m10.any() and not m20.any():
            raise HTTPException(400, "选区未覆盖任何分析像元")

        nb = _read_band(s10, "ndvi_base", w10)
        nn = _read_band(s10, "ndvi_now", w10)
        mb10 = _read_band(s10, "mask_base", w10)
        mn10 = _read_band(s10, "mask_now", w10)
        bb = _read_band(s20, "bsi_base", w20)
        bn = _read_band(s20, "bsi_now", w20)
        mb20 = _read_band(s20, "mask_base", w20)
        mn20 = _read_band(s20, "mask_now", w20)

        ndvi = _median_stats(np.where(m10, nb, np.nan), np.where(m10, nn, np.nan),
                             mb10, mn10)
        bsi = _median_stats(np.where(m20, bb, np.nan), np.where(m20, bn, np.nan),
                            mb20, mn20)
        result["ndvi"] = ndvi
        result["bsi"] = bsi
        result["mask_breakdown"] = {
            "base_10m": _mask_breakdown(mb10[m10]),
            "now_10m": _mask_breakdown(mn10[m10]),
            "base_20m": _mask_breakdown(mb20[m20]),
            "now_20m": _mask_breakdown(mn20[m20]),
        }
        if not registration_ok:
            for key in ("ndvi", "bsi"):
                result[key]["diff_median"] = None
            result["notes"].append("配准未达标，差值暂停发布，仅保留有效期数。")
        if not ndvi["meets_coverage_gate"] or not bsi["meets_coverage_gate"]:
            result["notes"].append("共同有效率低于 80%，差值仅供参考或已置空。")
        return result


def _compute_event_stats(event_id: str, records: list[dict], geom: dict,
                         mode: str, base_path: Path, now_path: Path,
                         scope: str) -> dict:
    """年度证据包：波段顺序 B4,B3,B2,B11,B8,B12（uint16，/10000）。"""
    geom_shape = shape(geom)
    minx, miny, maxx, maxy = geom_shape.bounds
    result = {
        "kind": "event_pack",
        "mode": mode,
        "scope": scope,
        "crs_analysis": CRS,
        "phases": [{"role": r.get("phase"), "date": r.get("date"),
                    "item_id": r.get("scene_id"), "sensor": "S2"}
                   for r in (records[0], records[-1])],
        "registration_passed": None,
        "registration": {"passed": None, "note": "年度证据包，未做配准评估"},
        "mask_codes": None,
        "geometry_utm": geom,
        "area_ha_geom": round(geom_shape.area / 10000.0, 4),
        "thresholds": {"coverage_gate": COVERAGE_GATE},
        "notes": ["年度证据包按 10 m 原生网格统计；无 SCL，质量掩膜不可用。"],
    }
    with rasterio.open(base_path) as sb, rasterio.open(now_path) as sn:
        if mode == "point":
            col = int(math.floor((geom_shape.x - sb.transform.c) / 10.0))
            row = int(math.floor((sb.transform.f - geom_shape.y) / 10.0))
            col_n = int(math.floor((geom_shape.x - sn.transform.c) / 10.0))
            row_n = int(math.floor((sn.transform.f - geom_shape.y) / 10.0))
            if not (0 <= col < sb.width and 0 <= row < sb.height
                    and 0 <= col_n < sn.width and 0 <= row_n < sn.height):
                raise HTTPException(400, "点位不在影像范围内")

            def read_point(src, col, row):
                base = src.read(window=Window(col, row, 1, 1)).astype("float32") / 10000.0
                base[base <= 0] = np.nan
                red, blue, swir, nir = base[0], base[2], base[3], base[4]
                denom = nir + red
                nd = float(nir[0, 0] - red[0, 0]) / float(denom[0, 0])                     if denom[0, 0] > 1e-6 else None
                a, b = swir + red, nir + blue
                den2 = a + b
                bs = float(a[0, 0] - b[0, 0]) / float(den2[0, 0])                     if den2[0, 0] > 1e-6 else None
                return nd, bs

            nb, bb = read_point(sb, col, row)
            nn, bn = read_point(sn, col_n, row_n)
            valid = bool(nb is not None and nn is not None)
            return {
                **result,
                "point_utm": [round(geom_shape.x, 3), round(geom_shape.y, 3)],
                "pixel": {"g10": {"col": col, "row": row}},
                "ndvi": {"base": (round(nb, 6) if nb is not None else None),
                         "now": (round(nn, 6) if nn is not None else None),
                         "delta": (round(nn - nb, 6) if valid else None),
                         "delta_dataset": None},
                "bsi": {"base": (round(bb, 6) if bb is not None else None),
                        "now": (round(bn, 6) if bn is not None else None),
                        "delta": (round(bn - bb, 6)
                                  if bb is not None and bn is not None else None),
                        "delta_dataset": None},
                "mask": None, "valid": valid,
                "reason": None if valid else "该点至少一期无效（DN=0），差值置空",
            }
        wb = _window(sb, (minx, miny, maxx, maxy))
        wn = _window(sn, (minx, miny, maxx, maxy))
        if wb is None or wn is None:
            raise HTTPException(400, "选区不在影像范围内")

        def read_pair(src, win):
            base = src.read(window=win).astype("float32") / 10000.0
            base[base <= 0] = np.nan
            red, blue, swir, nir = base[0], base[2], base[3], base[4]
            denom = nir + red
            nd = np.full(red.shape, np.nan, dtype="float32")
            np.divide(nir - red, denom, out=nd, where=denom > 1e-6)
            a, b = swir + red, nir + blue
            den2 = a + b
            bs = np.full(a.shape, np.nan, dtype="float32")
            np.divide(a - b, den2, out=bs, where=den2 > 1e-6)
            return nd, bs

        trb = sb.window_transform(wb)
        trn = sn.window_transform(wn)
        mask_b = rasterize([(geom, 1)], out_shape=(wb.height, wb.width),
                           transform=trb, fill=0, dtype="uint8").astype(bool)
        mask_n = rasterize([(geom, 1)], out_shape=(wn.height, wn.width),
                           transform=trn, fill=0, dtype="uint8").astype(bool)
        nd_b, bs_b = read_pair(sb, wb)
        nd_n, bs_n = read_pair(sn, wn)
        # 两期网格若不同，按像元中心在 UTM 上重采样到共同交集网格代价高；
        # 年度包均为同范围同尺寸，直接按形状对齐，异常时退化为各自统计。
        if nd_b.shape == nd_n.shape:
            nd = _median_stats(np.where(mask_b, nd_b, np.nan),
                               np.where(mask_n, nd_n, np.nan), None, None)
            bs = _median_stats(np.where(mask_b, bs_b, np.nan),
                               np.where(mask_n, bs_n, np.nan), None, None)
        else:
            nd = _median_stats(nd_b, nd_n, None, None)
            bs = _median_stats(bs_b, bs_n, None, None)
            result["notes"].append("两期网格尺寸不一致，差值按全窗口统计。")
        result["ndvi"] = nd
        result["bsi"] = bs
        result["mask_breakdown"] = None
        return result