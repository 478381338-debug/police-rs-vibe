"""多源槽位特征读取：把 L2–L8 的轻量产物挂到候选/事件上。

只做读取与连接，不做结论：
- `active_layers()` 读 `data/yantai_layers/registry.json` 的 active 指针；
- `enrich_feature()` 按 event_id 或 aoi 把动态地类、AlphaEarth、SAR/InSAR、
  地形、历史老坑、高分复核与许可台账并入候选属性；
- 缺失槽位/缺失字段保持不写（调用方按“缺证据”处理），不补 0。

槽位 JSON 约定（均可用 items/by_id/aois 之一承载）：
  dw_lulc_summary.json         id→dw_crops_p50/dw_crops_max/dw_bare_p50/dw_trees_p50/dw_built_p50/dw_recovery
                               以及 dw_water_p50/dw_water_max/dw_base_water_p50/dw_flooded_veg_p50
  embedding_scores.json        id→ae_cosine_dist/ae_mine_similarity/ae_farmland_similarity
  insar_f10.json               id→coherence/vel_mm_yr/strength/orbit_direction/relative_orbit/unit
  s1_change.json               id→dvv_db/dvh_db/strength
  terrain_stats.json           id→slope_deg/tpi/roughness
  history_bare_2000_2024.json  id→hist_bare_years/first_bare_year/reexploitation
  viirs_f09.json               id→month/yoy_delta/yoy_ratio/cf_cvg
  hr_factors.json              id→sensor/sensor_gsd_m/capture_date/factors/registration_error_px
  mining_permits.geojson       FeatureCollection（按空间相交匹配）
  river_redline.geojson        FeatureCollection（按空间相交匹配）
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
LAYER_BASE = ROOT / "data" / "yantai_layers"
REGISTRY_PATH = LAYER_BASE / "registry.json"

L2_FIELDS = ("dw_crops_p50", "dw_crops_max", "dw_bare_p50", "dw_trees_p50",
             "dw_built_p50", "dw_recovery", "dw_crops_p10",
             "dw_water_p50", "dw_water_max", "dw_base_water_p50",
             "dw_flooded_veg_p50")
L3_FIELDS = ("ae_cosine_dist", "ae_mine_similarity", "ae_farmland_similarity",
             "ae_confounder_similarity", "ae_prototype_margin",
             "ae_mining_direction")
L4_SAR_FIELDS = ("dvv_db", "dvh_db", "s1_strength")
L5_FIELDS = ("slope_deg", "tpi", "roughness")
L6_FIELDS = ("hist_bare_years", "first_bare_year", "reexploitation")

_CACHE: dict[str, Any] = {"key": None, "layers": {}}
_JSON_CACHE: dict[tuple[str, int, int], Any] = {}
_INDEX_CACHE: dict[int, tuple[Any, dict[str, dict]]] = {}


def _read_json(path: Path, default: Any) -> Any:
    try:
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        if key in _JSON_CACHE:
            return _JSON_CACHE[key]
        value = json.loads(path.read_text(encoding="utf-8"))
        _JSON_CACHE[key] = value
        return value
    except (OSError, ValueError):
        return default


def _registry_path() -> Path:
    return Path(REGISTRY_PATH)


def _cache_key() -> tuple:
    path = _registry_path()
    try:
        stat = path.stat()
        return (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (str(path), 0, 0)


def read_registry() -> dict:
    data = _read_json(_registry_path(), {})
    return data if isinstance(data, dict) else {}


def active_layers(refresh: bool = False) -> dict[str, dict]:
    """返回 {slot_id: {version, dir, manifest, files}}；无 registry 时为空。"""
    key = _cache_key()
    if not refresh and _CACHE["key"] == key:
        return _CACHE["layers"]
    registry = read_registry()
    base = Path(LAYER_BASE)
    out: dict[str, dict] = {}
    for slot_id, entry in (registry.get("slots") or {}).items():
        version = (entry or {}).get("active_version")
        if not version:
            continue
        directory = base / slot_id / str(version)
        if not directory.is_dir():
            continue
        out[slot_id] = {
            "version": version,
            "dir": directory,
            "manifest": _read_json(directory / "manifest.json", {}),
            "files": (entry or {}).get("files") or [],
        }
    _CACHE["key"] = key
    _CACHE["layers"] = out
    return out


def slot_json(slot_id: str, filename: str, *, layers: dict | None = None) -> dict:
    layers = layers if layers is not None else active_layers()
    info = layers.get(slot_id)
    if not info:
        return {}
    path = Path(info["dir"]) / filename
    data = _read_json(path, {})
    return data if isinstance(data, dict) else {}


def items_index(payload: Any) -> dict[str, dict]:
    """统一 items/by_id/aois 三种承载方式，键为 id 或 aoi。"""
    if not isinstance(payload, dict):
        return {}
    cached = _INDEX_CACHE.get(id(payload))
    if cached is not None and cached[0] is payload:
        return cached[1]
    raw = payload.get("items")
    if raw is None:
        raw = payload.get("by_id")
    if raw is None:
        raw = payload.get("aois")
    if raw is None:
        raw = payload.get("features")
    out: dict[str, dict] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, dict):
                out[str(key)] = value
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "Feature":
                item = item.get("properties") or {}
            key = item.get("event_id") or item.get("id") or item.get("aoi") or item.get("name")
            if key:
                out[str(key)] = item
    _INDEX_CACHE[id(payload)] = (payload, out)
    return out


def _pick(index: dict[str, dict], values: tuple[str, ...]) -> dict | None:
    """按候选 id/event_id/aoi 的取值匹配槽位条目。"""
    for value in values:
        if value and str(value) in index:
            return index[str(value)]
    return None


def _copy_fields(item: dict, props: dict, fields: tuple[str, ...]) -> None:
    for field in fields:
        if field in item and item[field] is not None:
            props[field] = item[field]


def _geometry(props: dict) -> dict | None:
    return props.get("geometry_wgs84") or props.get("geometry")


def _load_permit_features(info: dict | None, filename: str) -> list[dict]:
    if not info:
        return []
    data = _read_json(Path(info["dir"]) / filename, {})
    return data.get("features") or []


def _permit_match(props: dict, layers: dict) -> dict | None:
    geometry = _geometry(props)
    if not geometry:
        return None
    l8 = layers.get("L8_permits_boundary")
    permits = _load_permit_features(l8, "mining_permits.geojson")
    redlines = _load_permit_features(l8, "river_redline.geojson")
    if not permits and not redlines:
        return None
    try:
        from shapely.geometry import Point, shape

        target = shape(geometry)
        if target.is_empty:
            return None
    except Exception:
        return None

    try:
        from rasterio.warp import transform_geom

        target_utm = shape(transform_geom("EPSG:4326", "EPSG:32651", geometry))
        target_area = float(target_utm.area)

        def project_geom(geom: dict):
            return shape(transform_geom("EPSG:4326", "EPSG:32651", geom))
    except Exception:
        return None

    observed_at = str(props.get("observed_at") or props.get("last_alarm") or "")[:10]
    best: dict | None = None
    best_overlap = -1.0
    best_metrics: dict | None = None
    for feature in permits:
        try:
            permit_geom = project_geom(feature.get("geometry"))
            if not target_utm.intersects(permit_geom):
                continue
            inter_area = float(target_utm.intersection(permit_geom).area)
            overlap = inter_area / target_area if target_area > 0 else 0.0
            if overlap <= best_overlap:
                continue
            def _iter_coords(geom):
                if geom.geom_type == "Polygon":
                    return list(geom.exterior.coords)
                parts = getattr(geom, "geoms", None)
                if parts is not None:
                    return [c for part in parts for c in _iter_coords(part)]
                return []

            outside = target_utm.difference(permit_geom)
            outside_area = float(outside.area)
            max_dist = 0.0
            if not outside.is_empty:
                boundary = permit_geom.boundary
                coords = _iter_coords(outside)
                max_dist = max((boundary.distance(Point(c)) for c in coords),
                               default=0.0)
            best = feature.get("properties") or {}
            best_overlap = overlap
            best_metrics = {
                "overlap_ratio": round(overlap, 4),
                "outside_area_m2": round(outside_area, 1),
                "max_encroach_dist_m": round(float(max_dist), 1),
            }
        except Exception:
            continue

    if best is not None and best_metrics is not None:
        valid_until = str(best.get("valid_until") or best.get("expire_date") or "")[:10]
        expired = bool(valid_until and observed_at and valid_until < observed_at)
        overlap = best_metrics["overlap_ratio"]
        if overlap >= 0.90:
            inside = True
            status = ("许可记录已过有效期（触发 F15，待核换证）" if expired
                      else "许可界内作业（转合规观察 N03）")
        else:
            inside = False
            if (best_metrics["max_encroach_dist_m"] >= 20.0
                    or overlap < 0.90):
                status = "疑似越界扩张（高优复核，不触发 N03 降权）"
            else:
                status = "部分重叠（边界待核）"
        return {
            "inside_permit": inside,
            "overlap_ratio": overlap,
            "outside_area_m2": best_metrics["outside_area_m2"],
            "max_encroach_dist_m": best_metrics["max_encroach_dist_m"],
            "compliance_status": status,
            "permit_name": best.get("name") or best.get("permit_id"),
            "permit_mineral": best.get("mineral") or best.get("mineral_type"),
            "permit_valid_until": valid_until or None,
            "permit_source": "L8 mining_permits.geojson",
        }

    for feature in redlines:
        try:
            if target.intersects(shape(feature.get("geometry"))):
                red = feature.get("properties") or {}
                return {
                    "inside_permit": False,
                    "river_redline": True,
                    "compliance_status": "位于已导入河道蓝线范围内（不等于许可）",
                    "redline_name": red.get("name") or red.get("river"),
                    "permit_source": "L8 river_redline.geojson",
                }
        except Exception:
            continue
    return {
        "inside_permit": False,
        "compliance_status": "未与已导入台账相交（记录台账覆盖盲区声明，不直接定性无证）",
        "permit_source": "L8（未与已导入许可/蓝线相交）",
    }


def enrich_feature(feature: dict, *, layers: dict | None = None,
                   refresh: bool = False) -> dict:
    """就地补充候选属性；返回同一 dict，便于链式调用。"""
    layers = layers if layers is not None else active_layers(refresh=refresh)
    if not layers:
        return feature
    props = feature.get("properties")
    if props is None:
        props = feature["properties"] = {}
    keys = (str(props.get("id") or ""), str(props.get("event_id") or ""),
            str(props.get("aoi") or ""), str(props.get("aoi_name") or ""))

    l2 = items_index(slot_json("L2_dynamic_lulc", "dw_lulc_summary.json", layers=layers))
    item = _pick(l2, keys)
    if item:
        _copy_fields(item, props, L2_FIELDS)

    l3 = items_index(slot_json("L3_alphaearth_emb", "embedding_scores.json", layers=layers))
    item = _pick(l3, keys)
    if item:
        _copy_fields(item, props, L3_FIELDS)

    l4_insar = items_index(slot_json("L4_sar_insar", "insar_f10.json", layers=layers))
    item = _pick(l4_insar, keys)
    if item:
        props["insar"] = item
        if item.get("coherence") is not None:
            props["insar_coherence"] = item.get("coherence")
        if item.get("vel_mm_yr") is not None:
            props["insar_vel_mm_yr"] = item.get("vel_mm_yr")
    l4_sar = items_index(slot_json("L4_sar_insar", "s1_change.json", layers=layers))
    item = _pick(l4_sar, keys)
    if item:
        _copy_fields(item, props, L4_SAR_FIELDS)

    l5 = items_index(slot_json("L5_terrain_dem", "terrain_stats.json", layers=layers))
    item = _pick(l5, keys)
    if item:
        _copy_fields(item, props, L5_FIELDS)

    l6_hist = items_index(
        slot_json("L6_history_night", "history_bare_2000_2024.json", layers=layers))
    item = _pick(l6_hist, keys)
    if item:
        _copy_fields(item, props, L6_FIELDS)
    l6_viirs = items_index(slot_json("L6_history_night", "viirs_f09.json", layers=layers))
    item = _pick(l6_viirs, keys)
    if item:
        props["viirs"] = item

    l7 = items_index(slot_json("L7_highres_verify", "hr_factors.json", layers=layers))
    item = _pick(l7, keys)
    if item:
        props["highres"] = item
        if item.get("sensor_gsd_m") is not None:
            props["sensor_gsd_m"] = item.get("sensor_gsd_m")
        if item.get("capture_date"):
            props["highres_capture_date"] = item.get("capture_date")

    permit = _permit_match(props, layers)
    if permit is not None:
        props["permit"] = permit
        props["permit_status"] = (
            permit.get("compliance_status")
            or ("许可范围内（待核矿种/有效期）" if permit.get("inside_permit")
                else "未与已导入许可相交"))
        for key in ("overlap_ratio", "outside_area_m2", "max_encroach_dist_m"):
            if permit.get(key) is not None:
                props[key] = permit[key]
    return feature


def enrich_candidates(features: list[dict], *, layers: dict | None = None) -> list[dict]:
    layers = layers if layers is not None else active_layers()
    for feature in features:
        enrich_feature(feature, layers=layers)
    return features


def load_grid(slot_id: str, filename: str, bbox: list[float], w: int, h: int,
              transform, *, band: int = 1, resampling: str = "nearest",
              layers: dict | None = None):
    """把槽位 GeoTIFF 重采样到 AOI 网格；缺失时返回 None。"""
    layers = layers if layers is not None else active_layers()
    info = layers.get(slot_id)
    if not info:
        return None
    path = Path(info["dir"]) / filename
    if not path.is_file():
        return None
    try:
        import numpy as np
        import rasterio
        from rasterio.enums import Resampling
        from rasterio.warp import transform_bounds
        from rasterio.windows import from_bounds as window_from_bounds

        mode = getattr(Resampling, resampling, Resampling.nearest)
        with rasterio.open(path) as ds:
            wb = transform_bounds("EPSG:4326", ds.crs, *bbox)
            win = window_from_bounds(*wb, ds.transform).round_offsets().round_lengths()
            arr = ds.read(band, window=win, out_shape=(h, w), boundless=True,
                          fill_value=float("nan"), resampling=mode)
        return np.asarray(arr, dtype="float32")
    except Exception:
        return None


def layer_inventory(layers: dict | None = None) -> dict:
    layers = layers if layers is not None else active_layers()
    return {slot_id: {"version": info["version"],
                      "dir": str(info["dir"]),
                      "source": (info.get("manifest") or {}).get("source"),
                      "data_date": (info.get("manifest") or {}).get("data_date")}
            for slot_id, info in layers.items()}