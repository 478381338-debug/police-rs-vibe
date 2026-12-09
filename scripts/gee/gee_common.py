"""GEE 导出计划的公共定义：AOI、Collection、阈值与口径。

不联网、不需要 GEE 账号；`plan_yantai_exports.py` 只依赖本文件生成可复核的
导出清单，真正导出由 export_yantai_*.py 在具备凭据的环境执行。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CONFIG_YAML = ROOT / "config_yantai.yaml"
RIVERS_JSON = ROOT / "data" / "yantai_rs" / "rivers.json"
GEE_BASE = ROOT / "data" / "yantai_gee"

COLLECTIONS = {
    "s2_sr_harmonized": "COPERNICUS/S2_SR_HARMONIZED",
    "cloud_score_plus": "GOOGLE/CLOUD_SCORE_PLUS/V1/S2_HARMONIZED",
    "dynamic_world": "GOOGLE/DYNAMICWORLD/V1",
    "s1_grd": "COPERNICUS/S1_GRD",
    "viirs_dnb": "NOAA/VIIRS/DNB/MONTHLY_V1/VCMSLCFG",
    "jrc_water": "JRC/GSW1_4/GlobalSurfaceWater",
}

BANDS = ("B2", "B3", "B4", "B8", "B11", "B12", "SCL")
SCALE = 0.0001  # S2_SR_HARMONIZED 已对齐基线：只用 *0.0001，不再减 0.1

# 与 mining_watch/indices.py 完全对齐
INDEX_FORMULAS = {
    "BSI": "((B11 + B4) - (B8 + B2)) / ((B11 + B4) + (B8 + B2))",
    "NDVI": "(B8 - B4) / (B8 + B4)",
    "NDBI": "(B11 - B8) / (B11 + B8)",
    "MNDWI": "(B3 - B11) / (B3 + B11)",
    "NDTI": "(B4 - B3) / (B4 + B3)",
    "IRON": "B4 / B2",
    "HYDROXYL": "B11 / B12",
}

THRESHOLDS = {
    "cloud_score_cdf": 0.60,
    "land_scl": [4, 5, 7],
    "river_scl": [4, 5, 6, 7],
    "land_mndwi_max": 0.0,
    "water_occurrence_max": 20,
    "baseline_water_frac_max": 0.30,
    "min_valid_land_scenes": 3,
    "delta_bsi_residual": 0.12,
    "delta_ndvi": -0.10,
    "bsi_abs": 0.25,
    "z_bsi": 3.0,
    "min_area_m2": 2000,
    "min_pixels": None,
    "persistence_scenes": 2,
    "persistence_min_span_days": 15,
    "river_valid_ratio": {"valid": 0.80, "degraded": 0.30},
    "dw_crops_p50_n02": 0.45,
    "dw_crops_max_n02": 0.70,
    "n01_recovery_ratio": 0.80,
    "negative_strength": 0.67,
    "viirs_cf_cvg_min": 3,
    "viirs_reliability": 0.35,
}

# 陆地口径唯一权威表：config_land_thresholds.json。这里只做键映射，
# 不在代码里保留第二份默认值；文件缺失或字段不全时直接失败。
LAND_THRESHOLDS_PATH = ROOT / "config_land_thresholds.json"


def _apply_land_thresholds() -> dict:
    if not LAND_THRESHOLDS_PATH.is_file():
        raise FileNotFoundError(
            f"缺少陆地阈值权威表：{LAND_THRESHOLDS_PATH}；不得回退到代码内置旧阈值")
    data = json.loads(LAND_THRESHOLDS_PATH.read_text(encoding="utf-8"))
    expected_area = float(data["min_pixels"]) * float(data["pixel_size_m"]) ** 2
    if abs(float(data["min_area_m2"]) - expected_area) > 1e-6:
        raise ValueError(
            f"min_area_m2={data['min_area_m2']} 与 "
            f"min_pixels*pixel_size_m^2={expected_area} 不一致")
    THRESHOLDS.update({
        "cloud_score_cdf": data["cs_cdf_min"],
        "land_scl": list(data["land_scl"]),
        "river_scl": list(data["river_scl"]),
        "land_mndwi_max": data["land_mndwi_max"],
        "water_occurrence_max": data["water_occurrence_max"],
        "baseline_water_frac_max": data["baseline_water_frac_max"],
        "min_valid_land_scenes": data["min_valid_land_scenes"],
        "delta_bsi_residual": data["r_bsi_min"],
        "delta_ndvi": data["d_ndvi_max"],
        "bsi_abs": data["bsi_min"],
        "z_bsi": data["z_bsi_min"],
        "min_pixels": data["min_pixels"],
        "min_area_m2": data["min_area_m2"],
        "persistence_scenes": data["alarm_min"],
        "persistence_min_span_days": data["span_min_days"],
        "history_bsi_min": data["history_bsi_min"],
        "window_days": data["window_days"],
    })
    return data


LAND_THRESHOLDS = _apply_land_thresholds()

DATE_WINDOWS = {
    "baseline": "2022-01-01/2024-12-31",
    "target": "2025-01-01/2026-12-31",
    "viirs": "2023-01-01/2026-12-31",
    "s1": "2024-01-01/2026-12-31",
}

GEE_AUTH_NOTE = (
    "需要 GEE 凭据：设置 GEE_PROJECT 与 GOOGLE_APPLICATION_CREDENTIALS"
    "（Service Account JSON），或先执行 earthengine authenticate。"
    "凭据只从环境变量/本地私有路径读取，不写入仓库或日志。"
)


def _load_yaml(path: Path) -> dict:
    import yaml

    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _river_geometries() -> list[dict]:
    """读取 OSM 河段中心线；rivers.json 的 coords 是 [lat, lon]。"""
    raw = json.loads(RIVERS_JSON.read_text(encoding="utf-8")) if RIVERS_JSON.exists() else {}
    out = []
    for item in raw.get("items") or []:
        coords = item.get("coords") or []
        lonlat = [[float(c[1]), float(c[0])] for c in coords if len(c) >= 2]
        if len(lonlat) < 2:
            continue
        out.append({
            "id": item.get("id") or item.get("name"),
            "name": item.get("name") or item.get("id"),
            "line_lonlat": lonlat,
            "bbox_wgs84": _bbox(lonlat),
        })
    return out


def _bbox(coords: list[list[float]]) -> list[float]:
    xs = [c[0] for c in coords]
    ys = [c[1] for c in coords]
    return [min(xs), min(ys), max(xs), max(ys)]


def _buffer_bbox(line_lonlat: list[list[float]], meters: float = 150.0) -> list[float]:
    """把中心线外扩 150 m，返回 WGS84 bbox；优先按 UTM 精确计算。"""
    try:
        from pyproj import Transformer
        from shapely.geometry import LineString
        from shapely.ops import transform as shp_transform

        to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
        to_wgs = Transformer.from_crs("EPSG:32651", "EPSG:4326", always_xy=True)
        line = LineString(line_lonlat)
        projected = shp_transform(to_utm.transform, line).buffer(meters)
        wgs = shp_transform(to_wgs.transform, projected)
        minx, miny, maxx, maxy = wgs.bounds
        return [round(minx, 6), round(miny, 6), round(maxx, 6), round(maxy, 6)]
    except Exception:
        # 兜底：约 150 m 的经纬度外扩，仅用于计划，不用于面积计算。
        dlat = meters / 111_320.0
        dlon = meters / (111_320.0 * 0.8)
        b = _bbox(line_lonlat)
        return [round(b[0] - dlon, 6), round(b[1] - dlat, 6),
                round(b[2] + dlon, 6), round(b[3] + dlat, 6)]


def build_aois() -> dict:
    """7 个重点 AOI + p07 + 3 条河道缓冲带。"""
    cfg = _load_yaml(CONFIG_YAML) if CONFIG_YAML.exists() else {}
    aois = []
    for key, spec in (cfg.get("aois") or {}).items():
        aois.append({
            "id": key,
            "name": spec.get("name") or key,
            "kind": "land" if key not in ("jiehe", "wulonghe") else "river_bbox",
            "bbox_wgs84": [float(v) for v in spec.get("bbox") or []],
            "channel": "land" if key not in ("jiehe", "wulonghe") else "river",
        })
    aois.append({
        "id": "p07_pilot",
        "name": "P07 试点对照区",
        "kind": "land",
        "bbox_wgs84": [120.185, 37.125, 120.245, 37.175],
        "channel": "land",
    })
    rivers = []
    for river in _river_geometries():
        rivers.append({
            "id": river["id"],
            "name": river["name"],
            "kind": "river_centerline",
            "buffer_m": 150,
            "bbox_wgs84": _buffer_bbox(river["line_lonlat"], 150),
            "line_lonlat": river["line_lonlat"],
            "channel": "river",
        })
    return {"aois": aois, "rivers": rivers}


def build_plan(run_id: str) -> dict:
    return {
        "run_id": run_id,
        "generated_at": __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds"),
        "platform": "gee",
        "role": "全市广域时序初筛 + 河道观测日历 + 动态负样本压制",
        "collections": COLLECTIONS,
        "bands": list(BANDS),
        "scale": {"reflectance": "DN * 0.0001", "scale": SCALE,
                  "note": "S2_SR_HARMONIZED 已对齐基线，禁止再减 0.1"},
        "index_formulas": INDEX_FORMULAS,
        "thresholds": THRESHOLDS,
        "date_windows": DATE_WINDOWS,
        "aois": build_aois(),
        "outputs": {
            "land": ["candidates_land.geojson"],
            "river": ["candidates_river.geojson", "river_observations.json"],
            "viirs": ["viirs_f09.json"],
        },
        "auth": GEE_AUTH_NOTE,
    }


def write_plan(run_id: str, *, status: str = "planned") -> Path:
    """写 `data/yantai_gee/<run_id>/` 的计划清单与 manifest。"""
    from mining_watch import multisource

    directory = GEE_BASE / run_id
    plan = build_plan(run_id)
    multisource.write_json(directory / "export_plan.json", plan)
    manifest = {
        "run_id": run_id,
        "platform": "gee",
        "status": status,
        "as_of": __import__("datetime").datetime.now().astimezone().date().isoformat(),
        "crs": {"display": "EPSG:4326", "analysis": "EPSG:32651"},
        "scale_offset": {
            "reflectance": "DN * 0.0001",
            "boa_add_offset": 0,
            "note": "GEE COPERNICUS/S2_SR_HARMONIZED 已对齐基线",
        },
        "datasets": COLLECTIONS,
        "date_windows": DATE_WINDOWS,
        "thresholds": THRESHOLDS,
        "limitations": [
            "计划阶段：尚未执行 GEE 导出，不含观测数据，不能作为监测结论。",
            "原生 SWIR B11/B12 为 20 m，不宣称真实 10 m SWIR。",
            "SSH/CS+ 阈值为初筛，不是违法概率或精度指标。",
            "Dynamic World 只做软降权，不硬删除候选。",
        ],
        "generated_at": __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    multisource.write_json(directory / "manifest.json", manifest)
    multisource.register_run(GEE_BASE, {
        "run_id": run_id, "platform": "gee", "status": status,
        "as_of": manifest["as_of"], "directory": str(directory),
        "note": "export plan only",
    })
    return directory


def ee_init():
    """初始化 Earth Engine；失败时给出明确凭据指引，不静默降级。"""
    try:
        import ee  # type: ignore
    except ImportError as exc:  # pragma: no cover - 依赖环境
        raise SystemExit(
            "未安装 earthengine-api。安装：\n"
            '  .venv\\Scripts\\python.exe -m pip install earthengine-api\n'
            + GEE_AUTH_NOTE
        ) from exc
    import os

    project = os.environ.get("GEE_PROJECT")
    try:
        if project:
            ee.Initialize(project=project)
        else:
            ee.Initialize()
    except Exception as exc:  # pragma: no cover - 依赖外部凭据
        raise SystemExit(f"GEE 初始化失败：{exc}\n{GEE_AUTH_NOTE}") from exc
    return ee