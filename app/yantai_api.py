"""烟台专题：矿产资源、河段与疑似采掘/采砂线索的展示与研判记录。

设计边界（与《烟台非法采矿与河道采砂真实预警实施方案》一致）：
1. 资源点只表示公开资料中的位置，不代表许可范围或违法状态；
2. 观测质量、活动判断、合规判断、处置状态分开保存，不生成“违法概率”；
3. 没有许可、监测或现场材料时写“待核/无法判断”，不用 0 代替缺失；
4. 当前只有 P07 一个 10 m 样区（120.185–120.245°E, 37.125–37.175°N），不能宣称全市实时监测；
5. 图斑展示几何为 WGS84（EPSG:4326），分析几何保留 EPSG:32651，面积按像元数计算；
6. 规则证据分未校准，只用于排序，不称“置信度/概率”；
7. 样区一律用编号与经纬度范围表述，不使用未经行政区划核实的地名；
8. 原版、v2 小试、v2 全年是三次不同运行，必须分开陈述，不能合并成一组数字。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
import rasterio
from rasterio.warp import transform, transform_bounds, transform_geom
from shapely.geometry import mapping, shape
from shapely.ops import unary_union

from app import (cache, case_api, config, obslog, review_planner, warning_store,
                 yantai_layer_pipeline, yantai_layers, yantai_nrt, yantai_release,
                 yantai_watch)
from mining_watch import evidence as evidence_mod
from mining_watch import layer_features, multisource

router = APIRouter(prefix="/api/yantai", tags=["yantai"])

DATA_DIR = config.DATA / "yantai_rs"
GEE_DIR = config.DATA / "yantai_gee"
CDSE_DIR = config.DATA / "yantai_cdse"
GSCLOUD_DIR = config.DATA / "yantai_gscloud"
MULTISOURCE_DIR = config.DATA / "yantai_multisource"
HENGZHOU_DIR = config.DATA / "hengzhou_rs"
INSTANCE = Path(config.ROOT / "instance")
REVIEW_PATH = INSTANCE / "yantai_reviews.json"
CHECK_PATH = INSTANCE / "yantai_check.json"
P07_DIR = DATA_DIR / "p07_2023b"
P07_RUNS = DATA_DIR / "p07_runs"
P07_SCRIPT = config.ROOT / "scripts" / "yantai_change_detect.py"
P07_MINING_V2 = config.DATA / "yantai_2025_v2" / "mine_candidates_mining_belt.geojson"
P07_MINING = P07_MINING_V2 if P07_MINING_V2.is_file() else (config.DATA / "yantai_2025" / "candidates_mining_belt.geojson")
P07_BBOX = [120.185, 37.125, 120.245, 37.175]
P07_REAL_DIRS = (config.ROOT / "web" / "assets" / "p07", config.ROOT / "out" / "p07_3d")
TERRAIN_ROOT = DATA_DIR / "terrain"
_TERRAIN_AOI = {"p07", "p01", "dagujia"}
_TERRAIN_VERSION_RE = re.compile(r"^v\d{8}_\d{2}$")
_TERRAIN_ASSET_RE = re.compile(
    r"^(dsm_utm30\.(?:cog\.tif|f32)|"
    r"rgb_\d{8}\.(?:webp|png|cog\.tif)|"
    r"scl_\d{8}\.cog\.tif|"
    r"valid_mask_\d{8}\.tif|"
    r"patches_utm\.geojson|qc_report\.json|manifest\.json)$"
)
_TERRAIN_MEDIA = {
    ".f32": "application/octet-stream",
    ".webp": "image/webp",
    ".png": "image/png",
    ".tif": "image/tiff",
    ".geojson": "application/geo+json",
    ".json": "application/json",
}


def _terrain_current(aoi: str) -> dict:
    if aoi not in _TERRAIN_AOI:
        raise HTTPException(404, "该区域暂无版本化地形资产")
    return _read_json(TERRAIN_ROOT / aoi / "current.json", {}) or {}


def _terrain_manifest_path(aoi: str, version: str | None = None) -> Path:
    if aoi not in _TERRAIN_AOI:
        raise HTTPException(404, "该区域暂无版本化地形资产")
    if version and not _TERRAIN_VERSION_RE.fullmatch(version):
        raise HTTPException(400, "版本号不合法")
    current = _terrain_current(aoi)
    candidates = [version] if version else []
    candidates += [current.get("active_version"), current.get("previous_version")]
    for item in candidates:
        if not item or not _TERRAIN_VERSION_RE.fullmatch(str(item)):
            continue
        path = TERRAIN_ROOT / aoi / str(item) / "manifest.json"
        if not path.is_file():
            continue
        payload = _read_json(path, {}) or {}
        # 清单缺字段视为损坏，继续尝试 previous_version（线上零中断回滚）
        if payload.get("dem") and payload.get("crs") and payload.get("imagery"):
            return path
        print(f"[yantai] 地形清单损坏，跳过 {path}", flush=True)
    raise HTTPException(404, "地形清单尚未生成")


@router.get("/terrain/{aoi}/manifest")
def terrain_manifest(aoi: str, version: str | None = Query(default=None)):
    path = _terrain_manifest_path(aoi, version)
    payload = _read_json(path, {})
    if not payload:
        raise HTTPException(404, "地形清单不可读")
    payload["manifest_url"] = f"/api/yantai/terrain/{aoi}/manifest"
    return payload


@router.get("/terrain/{aoi}/{version}/{filename}")
def terrain_asset(aoi: str, version: str, filename: str):
    if aoi not in _TERRAIN_AOI:
        raise HTTPException(404, "该区域暂无版本化地形资产")
    if not _TERRAIN_VERSION_RE.fullmatch(version):
        raise HTTPException(400, "版本号不合法")
    if not _TERRAIN_ASSET_RE.fullmatch(filename):
        raise HTTPException(404, "资产不存在")
    base = (TERRAIN_ROOT / aoi / version).resolve()
    path = (base / filename).resolve()
    if base not in path.parents or not path.is_file():
        raise HTTPException(404, "资产不存在")
    suffix = ".tif" if filename.endswith(".cog.tif") else path.suffix
    media = _TERRAIN_MEDIA.get(suffix, "application/octet-stream")
    headers = {"Cache-Control": "public, max-age=31536000, immutable"}
    return FileResponse(path, media_type=media, headers=headers)


class TerrainProfileIn(BaseModel):
    from_utm: list[float] = Field(min_length=2, max_length=2)
    to_utm: list[float] = Field(min_length=2, max_length=2)
    step_m: float = Field(default=15.0, ge=5, le=100)
    crs: Literal["EPSG:32651", "EPSG:4326"] = "EPSG:32651"


@router.post("/terrain/{aoi}/profile")
def terrain_profile(aoi: str, body: TerrainProfileIn):
    """服务端从 dsm_utm30.cog.tif 双线性采样，供前端 A–B 剖面回归对拍。"""
    import numpy as np

    manifest_path = _terrain_manifest_path(aoi)
    manifest = _read_json(manifest_path, {}) or {}
    if not manifest:
        raise HTTPException(404, "地形清单不可读")
    manifest["manifest_url"] = f"/api/yantai/terrain/{aoi}/manifest"
    name = str((manifest.get("dem") or {}).get("cog_url", "")).rsplit("/", 1)[-1]
    if not name:
        raise HTTPException(404, "地形栅格未登记")
    path = (TERRAIN_ROOT / aoi / manifest["version"] / name).resolve()
    if not path.is_file():
        raise HTTPException(404, "地形栅格不存在")
    if body.crs == "EPSG:4326":
        xs, ys = transform("EPSG:4326", "EPSG:32651",
                           [body.from_utm[0], body.to_utm[0]],
                           [body.from_utm[1], body.to_utm[1]])
        e0, n0, e1, n1 = xs[0], ys[0], xs[1], ys[1]
    else:
        e0, n0 = body.from_utm
        e1, n1 = body.to_utm
    length = float(math.hypot(e1 - e0, n1 - n0))
    if length <= 0:
        raise HTTPException(400, "起止点重合")
    count = int(length // body.step_m) + 2
    if count > 2000:
        raise HTTPException(400, "剖面步长过小，点数超过 2000")
    dem = manifest.get("dem") or {}
    a0 = float(dem["affine"][0])
    a2 = float(dem["affine"][2])
    a4 = float(dem["affine"][4])
    a5 = float(dem["affine"][5])
    nodata = float(dem.get("nodata", -9999.0))
    with rasterio.open(path) as src:
        arr = src.read(1).astype("float64")
    rows, cols = arr.shape
    points = []
    for index in range(count):
        ratio = min(1.0, index / max(1, count - 1))
        east = e0 + (e1 - e0) * ratio
        north = n0 + (n1 - n0) * ratio
        fx = (east - a2) / a0 - 0.5
        fy = (north - a5) / a4 - 0.5
        ix = int(math.floor(fx))
        iy = int(math.floor(fy))
        value = None
        if 0 <= ix < cols - 1 and 0 <= iy < rows - 1:
            tx = fx - ix
            ty = fy - iy
            patch = arr[iy:iy + 2, ix:ix + 2]
            if not (np.any(patch == nodata) or not np.all(np.isfinite(patch))):
                value = (patch[0, 0] * (1 - tx) + patch[0, 1] * tx) * (1 - ty) + \
                        (patch[1, 0] * (1 - tx) + patch[1, 1] * tx) * ty
        points.append({
            "dist_m": round(ratio * length, 2),
            "utm_e": round(east, 2),
            "utm_n": round(north, 2),
            "elev_m": round(float(value), 2) if value is not None else None,
            "valid": value is not None,
        })
    return {
        "ok": True,
        "version": manifest["version"],
        "length_m": round(length, 2),
        "step_m": body.step_m,
        "points": points,
        "elev_min_m": min((p["elev_m"] for p in points if p["elev_m"] is not None), default=None),
        "elev_max_m": max((p["elev_m"] for p in points if p["elev_m"] is not None), default=None),
    }


def _p07_real_path(name: str) -> Path:
    for base in P07_REAL_DIRS:
        path = base / name
        if path.is_file():
            return path
    return P07_REAL_DIRS[0] / name
_DETECT_LOCK = threading.Lock()
_DETECT_JOBS: dict[str, dict] = {}
_DETECT_ACTIVE: str | None = None

# 只有本地同时具备同范围基线/当前影像的样区才进入前端下拉；
# 其他分析结果没有成对影像，不能在这里拼出“变化图”。
_REGION_SPECS = [
    {
        "id": "p07_2023b",
        "dir": P07_DIR,
        "label": "P07 样区 · 跨三年",
        "role": "矿山集中区试点",
        "caveat": "两期差异，不是逐景持续监测；差异起始日未知，不能当作近期新增。",
    },
    {
        "id": "p07_recent",
        "dir": DATA_DIR / "p07",
        "label": "P07 样区 · 近一年",
        "role": "同区近期窗口",
        "caveat": "与跨三年结果同范围、不同窗口；近期 0 个候选不代表 2023—2026 的累积变化没有发生。",
    },
    {
        "id": "p01",
        "dir": DATA_DIR / "p01",
        "label": "P01 样区",
        "role": "年度同季对比",
        "caveat": "同季年度对比；只代表本次规则阈值的筛查结果。",
    },
]

# 三次运行必须分开：原版全年、v2 小试、v2 全年。
# 优先使用全年 v2；全年尚未写完时回退到小试，但页面必须标注当前展示的是哪一个。
ASSESS_ORIG_DIR = config.DATA / "yantai_2025"
ASSESS_TEST_DIR = config.DATA / "yantai_2025_v2_test"
ASSESS_DIR = config.DATA / "yantai_2025_v2"
ASSESS_FULL_DIR = ASSESS_DIR
ASSESS_REPORT = config.ROOT / "docs" / "烟台2025全年采矿活动遥感分析报告-v2.md"
ASSESS_TEST_REPORT = config.ROOT / "docs" / "_v2_test_report.md"
ASSESS_MODEL_CARD = config.ROOT / "docs" / "烟台2025试点模型卡-v2.md"

# 气候增强层：由 scripts/yantai_climate_pipeline.py 生成，独立于 v2 主结果。
CLIMATE_DIR = config.DATA / "yantai_climate"
CLIMATE_SUMMARY = CLIMATE_DIR / "summary.json"
CLIMATE_REPORT = CLIMATE_DIR / "summary.md"
CLIMATE_TYPES = CLIMATE_DIR / "type_methods.json"
CLIMATE_TIER_LABELS = {"A": "A 证据较全", "B": "B 多族支持",
                       "C": "C 单源/受限", "D": "D 证据不足"}

# The assessment's 10 findings and how the v2 run answers them. This is a
# method audit, not a legal conclusion.
ASSESSMENT_FIXES = [
    {"id": 1, "title": "季节预测未进入标准化",
     "before": "predict() 定义后未调用，zscore 用原始值减基线中位数",
     "after": "先算 r=index−seasonal_prediction(t)，再以基线残差的 median/MAD 标准化",
     "effect": "E1 不再把季节物候误当作活动；候选时间序列可解释"},
    {"id": 2, "title": "L2A 反射率偏移未核实",
     "before": "直接使用 PC COG DN，未确认 BOA_ADD_OFFSET",
     "after": "按产品 MTD_MSIL2A.xml 的 BOA_ADD_OFFSET=-1000 做 (DN−1000)/10000，并写入运行清单",
     "effect": "水体/裸地指数不再整体偏高；指数阈值可复现"},
    {"id": 3, "title": "覆盖率按场景而非对象",
     "before": "有效次数/目标景数；最长缺口只按景日期",
     "after": "每个候选对象算逐日期有效比例、q≥0.8 日期数、首尾缺口与对象级最长空窗",
     "effect": "能区分“场景有云”与“这个图斑没看清”"},
    {"id": 4, "title": "t0/首次报警/末次报警口径混用",
     "before": "last_alarm 取像元首次报警的最大值；t0 被当成事件起点",
     "after": "分开 first_alarm、last_alarm、alarm_span_days、t0(last below before alarm)，并标注 t0 不是物理起点",
     "effect": "候选带可核对的报警区间，不再把算法状态写成事件日期"},
    {"id": 5, "title": "h 标定不可比且触上限",
     "before": "12 景 2024 标定对 45 景 2025，h 99.5 分位夹在 [1,20]，A 触顶",
     "after": "保留 h 并报 h_sensitivity(12/15/20)、h_at_upper_bound；不把 h 称为误报率",
     "effect": "读者能看到阈值敏感性，不会把 20 当成 0.5% 误报率"},
    {"id": 6, "title": "重采样口径不一致",
     "before": "模型卡写双线性，脚本用 Resampling.average",
     "after": "统一为 average，并写入 summary 与模型卡",
     "effect": "方法描述与代码一致"},
    {"id": 7, "title": "NBR 波段口径不一致",
     "before": "方案写 B8A，脚本用 B08",
     "after": "明确 NBR 使用 B08(10 m)，并记录该偏差；不再声称使用 B8A",
     "effect": "波段与分辨率可追溯"},
    {"id": 8, "title": "最小面积表述不精确",
     "before": "MIN_AREA_HA=0.5，实际 13 px×400 m²=0.52 ha",
     "after": "输出 min_area_px=13、min_area_actual_ha=0.52，并在报告写明",
     "effect": "面积门槛不再被四舍五入成 0.5 ha"},
    {"id": 9, "title": "高优先级混入已知点邻近",
     "before": "priority = ΔBSI≥0.10 or 距已知采石点≤1 km",
     "after": "priority 只保留 ΔBSI≥0.10；near_known 仅作上下文展示，不参与排序",
     "effect": "不会把先验点位当成遥感命中"},
    {"id": 10, "title": "基线月合成日期固定 15 日、基线不足未标未知",
     "before": "每月合成强制记为 15 日；基线有效月数不足时仍可能给出候选",
     "after": "用该月实际成像日期均值；AOI 基线少于 8 个月报错；逐像元基线有效月数 <8 标 unknown，不参与候选",
     "effect": "季节相位更接近真实观测，背景不足区域不再被当作“无变化”或强行出候选"},
]

_LOCK = threading.Lock()
_REVIEW_ROLES = {"admin", "commander", "reviewer"}
# 试点期 /assist 只对具备研判/复核职责的角色开放，避免无权限账号消耗云端预算。
_ASSIST_ROLES = {"admin", "reviewer", "commander"}
_PRIORITY_ORDER = {"P1": 0, "P2": 1, "P3": 2, "Q": 3}


def _queue_sort_key(event: dict) -> tuple:
    """队列口径：核验层级 → 优先级 → 连续细排分（缺分排后，同分保持原序）。"""
    try:
        rank = float(event.get("rank_score_continuous") or 0.0)
    except (TypeError, ValueError):
        rank = 0.0
    return (_TIER_RANK.get(event.get("verification_tier"), 3),
            _PRIORITY_ORDER.get(event.get("priority", "Q"), 9),
            -rank)

# 固定记录本次试点的产品与观测质量；2025 年严格阈值未检出，不等于没有活动。
OBSERVATIONS = [
    {
        "id": "OBS-2023-11-02",
        "role": "baseline",
        "acquired_at": "2023-11-02",
        "scene_id": "S2B_MSIL2A_20231102T024849_R132_T51STB_20231102T061854",
        "sensor": "Sentinel-2B MSI",
        "resolution_m": 10,
        "swir_m": 20,
        "cloud_pct": 0.01,
        "status": "有效",
        "quality_note": "基线期；同季、无雪；SCL 有效类 4/5/6/7",
    },
    {
        "id": "OBS-2025-11-21",
        "role": "mid",
        "acquired_at": "2025-11-21",
        "scene_id": "S2B_MSIL2A_20251121T024919_R132_T51STB_20251121T044654",
        "sensor": "Sentinel-2B MSI",
        "resolution_m": 10,
        "swir_m": 20,
        "cloud_pct": 0.022,
        "status": "有效；严格阈值未检出",
        "quality_note": "严格阈值未检出，不能据此证明 2025—2026 无活动；未做逐景连续性检验",
    },
    {
        "id": "OBS-2026-11-11",
        "role": "current",
        "acquired_at": "2026-11-11",
        "scene_id": "S2C_MSIL2A_20261111T024931_R132_T51STB_20261111T055708",
        "sensor": "Sentinel-2C MSI",
        "resolution_m": 10,
        "swir_m": 20,
        "cloud_pct": 1.543,
        "status": "有效",
        "quality_note": "当前期；分析窗口 549×571 像元，云/水掩膜后有效像元 306,024",
    },
]

RIVER_SEGMENTS = [
    {"id": "R-界河", "name": "界河", "length_km": 22.91, "segments": 1},
    {"id": "R-王河", "name": "王河", "length_km": 36.53, "segments": 1},
    {"id": "R-大沽夹河", "name": "大沽夹河", "length_km": 32.44, "segments": 1},
]


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _load_resources() -> list[dict]:
    return _read_json(DATA_DIR / "resources.json", {}).get("items", [])


def _load_rivers() -> list[dict]:
    return _read_json(DATA_DIR / "rivers.json", {}).get("items", [])


def _load_patches() -> list[dict]:
    return _read_json(P07_DIR / "patches.geojson", {}).get("features", [])


def _patch_map() -> dict[str, dict]:
    out = {}
    for feature in _load_patches():
        props = feature.get("properties") or {}
        if props.get("id"):
            out[props["id"]] = feature
    return out


def _summary() -> dict:
    return _read_json(P07_DIR / "summary.json", {})


def _latest_platform_run(platform: str) -> Path | None:
    base = {"gee": GEE_DIR, "cdse": CDSE_DIR, "gscloud": GSCLOUD_DIR,
            "multisource": MULTISOURCE_DIR}.get(platform)
    if not base:
        return None
    return multisource.latest_run(base)


def _platform_state() -> dict:
    """三平台最新已验收运行；只暴露 accepted，planned/failed 不进入结论。"""
    out = {}
    for platform in ("gee", "cdse", "gscloud", "multisource"):
        directory = _latest_platform_run(platform)
        if not directory:
            out[platform] = None
            continue
        manifest = multisource.manifest_of(directory)
        out[platform] = {
            "run_id": directory.name,
            "as_of": manifest.get("as_of"),
            "status": manifest.get("status"),
            "counts": manifest.get("counts") or {},
            "limitations": manifest.get("limitations") or [],
            "directory": str(directory),
        }
    return out


def _ensure_release_runs_synced(run: str | None = None) -> None:
    """确保发布版本中的有效预警批次已同步进 warning_store（跨库部署/重部署不丢事件）。"""
    try:
        candidates: list[str] = []
        if run and run not in ("all", "base"):
            candidates.append(str(run))
        else:
            active = yantai_release.latest().get("active_run_id")
            if active:
                candidates.append(str(active))
            newest_warning = yantai_release.latest_warning_run_id()
            if newest_warning and newest_warning not in candidates:
                candidates.append(newest_warning)
        for rid in candidates:
            yantai_release.ensure_release_synced(rid)
    except Exception as exc:
        print(f"[yantai] 发布批次同步失败：{exc}", flush=True)


def _available_runs() -> dict:
    items: list[dict] = []
    _ensure_release_runs_synced()
    try:
        for row in warning_store.list_warning_runs(50):
            items.append({
                "run_id": row.get("run_id"),
                "kind": "warning_events",
                "product": row.get("product"),
                "model_version": row.get("model_version"),
                "source_as_of": row.get("source_as_of"),
                "candidate_count": row.get("candidate_count"),
                "status": row.get("status"),
            })
    except Exception as exc:
        print(f"[yantai] 运行记录读取失败：{exc}", flush=True)
    for platform in ("gee", "cdse", "gscloud", "multisource"):
        directory = _latest_platform_run(platform)
        if not directory:
            continue
        manifest = multisource.manifest_of(directory)
        items.append({
            "run_id": directory.name,
            "kind": platform,
            "product": f"{platform}_products",
            "model_version": None,
            "source_as_of": manifest.get("as_of"),
            "candidate_count": (manifest.get("counts") or {}).get("candidates_land"),
            "status": manifest.get("status"),
        })
    base_runs = [spec["run_id"] for spec in REGION_RUNS.values()]
    return {
        "items": items,
        "base_runs": base_runs,
        "note": ("切换运行只改变展示口径；不同运行的候选数不能相加。"
                 "平台运行（gee/cdse/gscloud）是数据产品，不是预警事件批次。"),
    }


def _river_observations() -> tuple[list[dict], list[dict], dict]:
    """合并 GEE 河道观测矩阵与 CDSE S2 增量场景；没有数据就返回空列表。"""
    gee = _latest_platform_run("gee")
    cdse = _latest_platform_run("cdse")
    segments: list[dict] = []
    if gee:
        payload = multisource.normalize_river_observation(
            _read_json(gee / "river_observations.json", {})
        )
        segments = payload.get("segments") or []
    scenes = []
    if cdse:
        payload = _read_json(cdse / "s2_incremental_scenes.json", {})
        scenes = payload.get("items") or []
    runs = {
        "gee": gee.name if gee else None,
        "cdse": cdse.name if cdse else None,
        "gee_as_of": multisource.manifest_of(gee).get("as_of") if gee else None,
        "cdse_as_of": multisource.manifest_of(cdse).get("as_of") if cdse else None,
    }
    return segments, scenes, runs


def _multisource_coverage() -> dict:
    """三类覆盖必须分开：广域 10 m / InSAR 相干 / 高分复核。"""
    state = _platform_state()
    gee = _latest_platform_run("gee")
    cdse = _latest_platform_run("cdse")
    gscloud = _latest_platform_run("gscloud")
    wide = None
    if gee:
        land = _read_json(gee / "candidates_land.geojson", {}).get("features") or []
        river = _read_json(gee / "candidates_river.geojson", {}).get("features") or []
        area_m2 = sum(float((f.get("properties") or {}).get("area_m2_utm32651") or 0)
                      for f in land + river)
        manifest = multisource.manifest_of(gee)
        wide = {
            "label": "广域 10 m 光学初筛（GEE）",
            "run_id": gee.name,
            "as_of": manifest.get("as_of"),
            "aoi_count": len(
                (_read_json(gee / "export_plan.json", {}).get("aois", {}).get("aois") or [])
            ) or (manifest.get("counts") or {}).get("aoi_count"),
            "candidate_count": len(land) + len(river),
            "candidate_area_km2": round(area_m2 / 1_000_000, 4),
            "note": "候选面积是变化像元聚类面积；不等同于逐日连续观测面积。",
        }
    insar = None
    if cdse:
        manifest = multisource.manifest_of(cdse)
        stats = manifest.get("raster_stats") or {}
        insar = {
            "label": "InSAR 相干覆盖（CDSE S1 SLC）",
            "run_id": cdse.name,
            "as_of": manifest.get("as_of"),
            "coherent_area_km2": stats.get("coherent_area_km2"),
            "coherent_ratio": stats.get("coherent_ratio"),
            "orbit_direction": (manifest.get("insar") or {}).get("orbit_direction"),
            "relative_orbit": (manifest.get("insar") or {}).get("relative_orbit"),
            "unit": (manifest.get("insar") or {}).get("unit"),
            "note": "只统计相干像元；单轨 LOS，非垂直沉降。",
        }
    hr = None
    if gscloud:
        manifest = multisource.manifest_of(gscloud)
        counts = manifest.get("counts") or {}
        review = manifest.get("review_counts") or {}
        hr = {
            "label": "高分复核覆盖（地理空间数据云 GF-1/GF-2）",
            "run_id": gscloud.name,
            "as_of": manifest.get("as_of"),
            "patch_events": counts.get("patches"),
            "reviewed_events": review.get("items") or 0,
            "verified_labels": review.get("labels") or 0,
            "note": "高分目视复核覆盖；不等于全市连续覆盖，也不等于现场核查。",
        }
    return {"wide_10m": wide, "insar_coherent": insar, "hr_review": hr,
            "runs": state,
            "note": "三类覆盖口径不同，禁止相加或互相替代。"}


def _coverage_gaps(ms: dict) -> list[dict]:
    wide = ms.get("wide_10m") or {}
    insar = ms.get("insar_coherent") or {}
    hr = ms.get("hr_review") or {}
    gaps = [
        {"area": "烟台全市", "reason": "未接入逐景 Sentinel-2 目录与自动处理", "status": "观测缺口"},
        {"area": "界河/王河/大沽夹河", "reason": "未取得管理范围、许可、水文与逐景影像", "status": "资料待核"},
        {"area": "地下开采", "reason": "InSAR 旧结果语义问题未修正，不作为告警依据", "status": "不纳入一期"},
    ]
    if wide:
        gaps[0] = {
            "area": "烟台全市",
            "reason": (f"GEE 广域初筛已接入（{wide.get('run_id')}，"
                       f"{wide.get('candidate_count')} 个候选、"
                       f"{wide.get('candidate_area_km2')} km² 候选面积）；"
                       "仍是候选面积，不是逐日连续观测面积"),
            "status": "初筛已接入",
        }
    if hr:
        river_ready = "河道观测矩阵已接入 GEE（逐景 valid/degraded/gap）；" if wide else ""
        gaps[1] = {
            "area": "界河/王河/大沽夹河",
            "reason": (river_ready +
                       f"高分复核 {hr.get('patch_events') or 0} 个图斑、"
                       f"已判读 {hr.get('reviewed_events') or 0} 个；"
                       "许可/水位/流量仍未取得"),
            "status": "观测已接入，资料待核",
        }
    if insar:
        gaps[2] = {
            "area": "地下开采",
            "reason": (f"CDSE 同轨 InSAR 已接入（{insar.get('run_id')}，"
                       f"相干覆盖 {insar.get('coherent_area_km2')} km²）；"
                       "单轨 LOS 非垂直沉降，仍需许可与现场"),
            "status": "形变已接入",
        }
    return gaps


def _family_sources(event: dict) -> dict:
    sources = dict(event.get("evidence_family_sources") or {})
    if sources:
        return sources
    for item in event.get("evidence_factors") or []:
        family = item.get("family")
        if family and family not in sources and item.get("source"):
            sources[family] = item["source"]
    return sources


def _bbox_of(features: list[dict]) -> list[float] | None:
    boxes = [(f.get("properties") or {}).get("bbox_wgs84") for f in features]
    boxes = [b for b in boxes if b and len(b) == 4]
    if not boxes:
        return None
    return [min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes)]


def _union_geometry(features: list[dict]) -> dict | None:
    geoms = [shape(f["geometry"]) for f in features if f.get("geometry")]
    if not geoms:
        return None
    return mapping(unary_union(geoms))


def _region_norm_ring(ring: list, ub) -> list:
    return [
        [round((x - ub[0]) / (ub[2] - ub[0]), 5),
         round((ub[3] - y) / (ub[3] - ub[1]), 5)]
        for x, y in ring
    ]


def _region_patch(feature: dict, ub) -> dict | None:
    props = feature.get("properties") or {}
    geom = props.get("geometry_utm")
    if geom is None and feature.get("geometry"):
        geom = transform_geom("EPSG:4326", "EPSG:32651", feature["geometry"])
    if not geom:
        return None
    polygons = geom.get("coordinates") or []
    if geom.get("type") == "Polygon":
        polygons = [polygons]
    rings = [_region_norm_ring(ring, ub) for poly in polygons for ring in poly]
    rings = [ring for ring in rings if len(ring) >= 3]
    if not rings:
        return None
    center = props.get("center_lonlat")
    center_norm = None
    center_utm = None
    if center and len(center) == 2:
        xs, ys = transform("EPSG:4326", "EPSG:32651", [center[0]], [center[1]])
        center_utm = [round(xs[0], 3), round(ys[0], 3)]
        center_norm = [
            round((xs[0] - ub[0]) / (ub[2] - ub[0]), 5),
            round((ub[3] - ys[0]) / (ub[3] - ub[1]), 5),
        ]
    return {
        "id": props.get("id"),
        "area_ha": props.get("area_ha"),
        "area_ha_utm": round(shape(geom).area / 10000.0, 4),
        "pixel_count": props.get("pixel_count"),
        "center_lonlat": center,
        "center_norm": center_norm,
        "center_utm": center_utm,
        "bbox_wgs84": props.get("bbox_wgs84"),
        "d_bsi": props.get("d_bsi"),
        "d_ndvi": props.get("d_ndvi"),
        "rule_score": props.get("rule_score"),
        "rings": rings,
        "geometry_utm": geom,
    }


def _scene_date(value) -> str | None:
    """日期字段可能是 YYYY-MM-DD，也可能误写成整景产品 ID；两种都按真实内容解析。"""
    if not value:
        return None
    text = str(value)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    match = re.search(r"(20\d{2})(\d{2})(\d{2})T", text)
    if match:
        return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return None


def _days_between(start: str | None, end: str | None) -> int | None:
    if not start or not end:
        return None
    try:
        return (date.fromisoformat(str(end)) - date.fromisoformat(str(start))).days
    except ValueError:
        return None


def _span(dates: dict) -> dict | None:
    """按真实观测日期算间隔；缺日期就返回 None，不用默认值补。"""
    days = _days_between(dates.get("base"), dates.get("now"))
    if days is None:
        return None
    return {
        "base": dates.get("base"),
        "now": dates.get("now"),
        "days": days,
        "years": round(days / 365.25, 2),
    }


def _terrain_brief(aoi: str) -> dict | None:
    """当前通过验收的地形版本摘要；分别核验地形、影像、投影与对比就绪，不凭目录存在返回可用。"""
    try:
        current = _terrain_current(aoi)
    except HTTPException:
        return None
    version = current.get("active_version")
    if not version or not _TERRAIN_VERSION_RE.fullmatch(str(version)):
        return None
    ver_dir = TERRAIN_ROOT / aoi / str(version)
    manifest = _read_json(ver_dir / "manifest.json", {}) or {}
    if not manifest:
        return None
    imagery = manifest.get("imagery") or {}
    dem = manifest.get("dem") or {}
    crs = manifest.get("crs") or {}
    missing_assets: list[str] = []

    # 1. 投影有效性检查
    ub = crs.get("utm_bounds")
    projection_valid = bool(
        crs.get("horizontal")
        and isinstance(ub, list)
        and len(ub) == 4
        and all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in ub)
        and float(ub[2]) > float(ub[0])
        and float(ub[3]) > float(ub[1])
    )
    if not projection_valid:
        missing_assets.append("invalid_utm_bounds")

    # 2. DEM 缓冲与 COG 完整性检查
    buf_name = str(dem.get("buffer_url") or "").rsplit("/", 1)[-1]
    cog_name = str(dem.get("cog_url") or "").rsplit("/", 1)[-1]
    buf_path = ver_dir / buf_name if buf_name else None
    cog_path = ver_dir / cog_name if cog_name else None
    try:
        expected_buf_bytes = int(dem.get("width") or 0) * int(dem.get("height") or 0) * 4
    except (TypeError, ValueError):
        expected_buf_bytes = 0
    buf_ok = bool(buf_path and buf_path.is_file() and expected_buf_bytes > 0 and buf_path.stat().st_size == expected_buf_bytes)
    cog_ok = bool(cog_path and cog_path.is_file() and cog_path.stat().st_size > 0)
    if not buf_ok:
        missing_assets.append(f"dem_buffer:{buf_name or 'unset'}")
    if not cog_ok:
        missing_assets.append(f"dem_cog:{cog_name or 'unset'}")
    terrain_available = buf_ok and cog_ok

    # 3. 逐期影像存在性检查（不得用其他日期图片顶替）
    raw_scenes = imagery.get("scenes") or []
    checked_scenes = []
    available_scene_count = 0
    for scene in raw_scenes:
        sc_url = str(scene.get("url") or "")
        sc_name = sc_url.rsplit("/", 1)[-1] if sc_url else ""
        sc_ok = bool(sc_name and (ver_dir / sc_name).is_file() and scene.get("status", "available") == "available")
        if sc_ok:
            available_scene_count += 1
        else:
            missing_assets.append(f"scene:{scene.get('id') or sc_name or 'unknown'}")
        checked_scenes.append({
            "id": scene.get("id"),
            "role": scene.get("role"),
            "status": "available" if sc_ok else "missing",
            "valid_ratio": scene.get("valid_ratio"),
            "product_id": scene.get("product_id"),
            "acquired_date": scene.get("acquired_date"),
        })
    imagery_available = bool(raw_scenes) and available_scene_count == len(raw_scenes)
    comparison_ready = bool(
        imagery.get("comparison_ready")
        and terrain_available
        and projection_valid
        and imagery_available
        and available_scene_count >= 2
    )

    return {
        "aoi_id": aoi,
        "version": version,
        "manifest_url": f"/api/yantai/terrain/{aoi}/manifest",
        "generated_at": manifest.get("generated_at"),
        "terrain_available": terrain_available,
        "imagery_available": imagery_available,
        "projection_valid": projection_valid,
        "missing_assets": missing_assets,
        "comparison_ready": comparison_ready,
        "default_scene_id": imagery.get("default_scene_id"),
        "joint_valid_ratio": imagery.get("joint_valid_ratio"),
        "registration_status": imagery.get("registration_status"),
        "registration_gcp_rmse_m": imagery.get("registration_gcp_rmse_m"),
        "registration_gcp_status": imagery.get("registration_gcp_status"),
        "gcp_count": imagery.get("gcp_count"),
        "grid_resolution_m": dem.get("grid_resolution_m"),
        "elev_min_m": dem.get("elev_min_m"),
        "elev_max_m": dem.get("elev_max_m"),
        "scenes": checked_scenes,
    }


def _region_record(spec: dict) -> dict | None:
    directory = spec["dir"]
    summary = _read_json(directory / "summary.json", {})
    bbox = summary.get("bbox_wgs84")
    if not summary or not bbox or len(bbox) != 4:
        return None
    if not (directory / "before.png").exists() or not (directory / "after.png").exists():
        return None
    patches_path = directory / "patches.geojson"
    if summary.get("patch_count") and not patches_path.exists():
        return None
    try:
        ub = transform_bounds("EPSG:4326", "EPSG:32651", *bbox)
    except Exception:
        return None
    width = max(1, round((ub[2] - ub[0]) / 10))
    height = max(1, round((ub[3] - ub[1]) / 10))
    patches = []
    for feature in _read_json(patches_path, {}).get("features", []):
        patch = _region_patch(feature, ub)
        if patch:
            patches.append(patch)
    valid = int(summary.get("valid_pixels") or 0)
    patch_area = round(sum((p.get("area_ha") or 0) for p in patches), 2)
    raw_dates = summary.get("dates") or {}
    items = summary.get("items") or {}
    dates = {
        "base": _scene_date(raw_dates.get("base")) or _scene_date(items.get("base")),
        "now": _scene_date(raw_dates.get("now")) or _scene_date(items.get("now")),
    }
    base = f"/api/yantai/asset/{spec['id']}"
    images = {"before": f"{base}/before.png", "after": f"{base}/after.png"}
    if (directory / "overlay.png").exists():
        images["overlay"] = f"{base}/overlay.png"
    aoi_id = "p07" if spec["id"] == "p07_2023b" else spec["id"]
    brief = _terrain_brief(aoi_id) if aoi_id in _TERRAIN_AOI else None
    return {
        "id": spec["id"],
        "label": spec["label"],
        "role": spec["role"],
        "caveat": spec["caveat"],
        "scope": summary.get("region"),
        "bbox_wgs84": bbox,
        "dates": dates,
        "span": _span(dates),
        "resolution_m": summary.get("resolution_m") or 10,
        "swir_m": 20,
        "algorithm": summary.get("algorithm"),
        "width": width,
        "height": height,
        "window_km2": round((ub[2] - ub[0]) * (ub[3] - ub[1]) / 1_000_000, 3),
        "valid_pixels": valid or None,
        "valid_ratio": round(valid / (width * height), 4) if valid else None,
        "patch_count": len(patches),
        "patch_area_ha": patch_area,
        "anomaly_area_ha": summary.get("anomaly_area_ha"),
        "rule_score_note": summary.get("rule_score_note"),
        "disclaimer": summary.get("disclaimer"),
        "zero_note": (
            "本次规则阈值下 0 个规则候选；0 不等于无采矿，未接入的观测不能当作排除依据。"
            if not patches else None
        ),
        "data_state": "no_change" if not patches else "ok",
        "images": images,
        "patches": patches,
        "aoi_id": brief["aoi_id"] if brief else None,
        "terrain_manifest_url": brief["manifest_url"] if brief else None,
        "fallback_mode": None if brief else "neutral_terrain",
        "terrain_brief": brief,
    }


def _regions() -> list[dict]:
    records = []
    for spec in _REGION_SPECS:
        record = _region_record(spec)
        if record:
            records.append(record)
    return records


def _analysis_sites() -> list[dict]:
    """已分析地点的统一清单：影像对样区 + 2025 全年时序 AOI。

    影像对样区可以进“同步影像精查”；年度时序 AOI 只有候选矢量，
    没有成对真彩影像，这里明确标注，不拼假影像。
    """
    sites = []
    for region in _regions():
        span = region.get("span") or {}
        sites.append({
            "id": region["id"],
            "place": region["label"],
            "role": region["role"],
            "method": "双时相影像对",
            "date_from": (region.get("dates") or {}).get("base"),
            "date_to": (region.get("dates") or {}).get("now"),
            "span_days": span.get("days"),
            "span_years": span.get("years"),
            "result_count": region.get("patch_count"),
            "result_area_ha": region.get("patch_area_ha"),
            "mine_candidate_count": None,
            "mine_candidate_area_ha": None,
            "region_id": region["id"],
            "bbox_wgs84": region.get("bbox_wgs84"),
            "note": region.get("zero_note") or region.get("caveat"),
        })
    summary = _read_json(ASSESS_FULL_DIR / "summary.json", {})
    for aoi in summary.get("aois") or []:
        bbox = aoi.get("bbox")
        if not bbox or len(bbox) != 4:
            continue
        target = aoi.get("target_range") or []
        start = target[0] if len(target) > 0 else None
        end = target[1] if len(target) > 1 else None
        mine = (aoi.get("layer_counts") or {}).get("mine_candidate") or {}
        days = _days_between(start, end)
        sites.append({
            "id": "annual_" + str(aoi.get("name")),
            "place": aoi.get("label") or aoi.get("name"),
            "role": "2025 全年时序",
            "method": "年度时序（无成对影像）",
            "date_from": start,
            "date_to": end,
            "span_days": days,
            "span_years": round(days / 365.25, 2) if days is not None else None,
            "result_count": aoi.get("candidates"),
            "result_area_ha": None,
            "mine_candidate_count": mine.get("count"),
            "mine_candidate_area_ha": mine.get("area_ha"),
            "region_id": None,
            "bbox_wgs84": bbox,
            "note": "2025 全年逐景时序分析；只有候选矢量，没有成对真彩影像，不能放进卷帘对比。",
        })
    return sites


def _review_store() -> dict:
    return _read_json(REVIEW_PATH, {})


def _review_entry(event_id: str) -> tuple[dict | None, list[dict]]:
    """兼容旧结构：旧版直接存一条意见；新版存 history/current。"""
    raw = _review_store().get(event_id)
    if not raw:
        return None, []
    if isinstance(raw, dict) and isinstance(raw.get("history"), list):
        return raw.get("current") or {}, raw["history"]
    return raw, [raw]


def _apply_review(event: dict) -> dict:
    current, history = _review_entry(event["id"])
    if not current:
        return event
    event = dict(event)
    event["review"] = current
    event["review_history"] = history
    event["lifecycle"] = current.get("lifecycle") or event.get("lifecycle")
    event["disposition_status"] = event["lifecycle"]
    if current.get("decision") == "非采掘变化":
        event["activity_status"] = "非采掘变化（已研判）"
    return event


def _yantai_base_events() -> list[dict]:
    """分析侧事件常量：只描述观测事实，不含人工研判记录。"""
    patches = _patch_map()
    p7 = patches.get("YT-007", {})
    p7p = p7.get("properties") or {}
    cluster_ids = ("YT-001", "YT-002", "YT-003")
    cluster = [patches.get(i) for i in cluster_ids]
    cluster = [p for p in cluster if p]
    cluster_area = round(sum((p.get("properties") or {}).get("area_ha", 0) for p in cluster), 2)
    cluster_score = max(((p.get("properties") or {}).get("rule_score") or 0) for p in cluster) if cluster else None
    cluster_center = [120.222, 37.132]
    cluster_bbox = _bbox_of(cluster)
    cluster_geom = _union_geometry(cluster)
    p7_area = p7p.get("area_ha")
    p7_score = p7p.get("rule_score")

    events = [
        {
            "id": "YT-E-2026-001",
            "domain": "mining",
            "domain_label": "倾向农田管理",
            "title": "P07 农田清表/裸化（非采掘变化，待排除）",
            "subtitle": f"YT-007 · {p7_area if p7_area is not None else '待重算'} 公顷 · 规则证据分（未校准）",
            "activity_status": "非采掘变化（农田管理）",
            "compliance_status": "不适用（非采掘变化）",
            "disposition_status": "待排除",
            "priority": "Q",
            "legacy_priority": "P2",
            "lifecycle": "待排除",
            "area_ha": p7_area,
            "center_lonlat": p7p.get("center_lonlat"),
            "bbox": p7p.get("bbox_wgs84"),
            "geometry": p7.get("geometry"),
            "geometry_analysis": p7p.get("geometry_utm"),
            "crs_display": "EPSG:4326",
            "crs_analysis": "EPSG:32651",
            "observed_at": "2026-11-11",
            "baseline_at": "2023-11-02",
            "window": "2023-11-02 至 2026-11-11",
            "rule_score": p7_score,
            "score_label": "规则证据分（未校准）",
            "score_note": "由面积、dBSI 和常数构成，未做概率校准；只用于排序，不代表违法概率。",
            "rule": (
                f"BSI 上升 {p7p.get('d_bsi', '—')}、NDVI 下降 {abs(p7p.get('d_ndvi', 0)):.3f}；"
                f"变化面积 {p7_area} 公顷；WorldCover 2021 图斑内 100% 为耕地，影像为梯田/条田"
            ),
            "activity_note": "现有影像倾向农田管理：变化与秋收后翻耕/清表一致，未见坑口、堆场、道路或机械证据；尚未取得承包与农事记录，结论待复核。",
            "compliance_note": "暂不评估：若复核确认为农田管理，则不涉及采矿许可；若发现采矿活动，再调取采矿许可与用地手续。",
            "time_note": "差异存在于 2023-11-02 至 2026-11-11 之间；2025-11-21 严格阈值未检出，支持季节性农田变化，但不能据此证明没有其他活动。",
            "quality": {
                "resolution_m": 10,
                "swir_m": 20,
                "valid_pixels": 306024,
                "valid_ratio": 0.976,
                "cloud_pct_now": 1.543,
                "cloud_pct_base": 0.01,
                "registration_error_m": "未评估",
            },
            "counter_evidence": [
                "ESA WorldCover 2021 该图斑 82/82 像元为耕地（class 40）",
                "影像为梯田/条田，变化与秋收后翻耕/清表一致",
                "紧邻采石场不等于图斑内发生采矿；10 m 看不到坑口、台阶或机械",
                "2023 与 2026 是两期差异，不是逐景持续监测",
            ],
            "missing": [
                "地块承包/农业项目与秋收翻耕记录",
                "逐景影像（确认农事周期）",
                "仅在有采矿疑点时补高分/现场核查",
            ],
            "recommended_actions": ["核对承包/农业项目资料", "补逐景影像", "有采矿疑点再补高分/现场"],
            "permits": [],
            "source": "Sentinel-2 L2A · P07 样区（120.185–120.245°E / 37.125–37.175°N）",
            "images": {
                "before": "/api/yantai/asset/p07_before.png",
                "after": "/api/yantai/asset/p07_after.png",
                "overlay": "/api/yantai/asset/p07_overlay.png",
                "cluster": "/api/yantai/asset/p07_cluster.png",
            },
            "region_id": "p07_2023b",
            "focus_patches": ["YT-007"],
        },
        {
            "id": "YT-E-2026-002",
            "domain": "mining",
            "domain_label": "倾向农田/清表",
            "title": "大面积清表/裸化候选（非采掘变化，待排除）",
            "subtitle": f"YT-001/002/003 相邻簇 · {cluster_area} 公顷 · 待排除",
            "activity_status": "非采掘变化（农田管理）",
            "compliance_status": "不适用（非采掘变化）",
            "disposition_status": "待排除",
            "priority": "Q",
            "legacy_priority": "P3",
            "lifecycle": "待排除",
            "area_ha": cluster_area,
            "center_lonlat": cluster_center,
            "bbox": cluster_bbox,
            "geometry": cluster_geom,
            "geometry_analysis": [p.get("properties", {}).get("geometry_utm") for p in cluster],
            "crs_display": "EPSG:4326",
            "crs_analysis": "EPSG:32651",
            "observed_at": "2026-11-11",
            "baseline_at": "2023-11-02",
            "window": "2023-11-02 至 2026-11-11",
            "rule_score": cluster_score,
            "score_label": "规则证据分（未校准）",
            "score_note": "该簇是规则高分候选，但公开底图目视更似农田/温室清表；不是已确认负样本。",
            "rule": "BSI 显著上升、NDVI 显著下降；公开底图目视更似农田/温室清表",
            "activity_note": "该簇是规则候选，倾向农业/清表；公开底图日期未知，需用时相和现场材料核实，不提前写成确定负样本。",
            "compliance_note": "暂不评估：底图日期未知，无法判断是否涉及许可；面积大不等于违法。",
            "time_note": "差异存在于 2023-11-02 至 2026-11-11 之间；无法确定起始日。",
            "quality": {
                "resolution_m": 10,
                "valid_pixels": 306024,
                "valid_ratio": 0.976,
                "cloud_pct_now": 1.543,
                "cloud_pct_base": 0.01,
                "registration_error_m": "未评估",
            },
            "counter_evidence": [
                "公开底图目视更像农田、温室或清表",
                "公开底图没有可核实的拍摄日期",
                "同一景多指数不构成独立证据",
            ],
            "missing": ["有日期的农业/工程材料", "现场核验", "逐时相影像"],
            "recommended_actions": ["补时相核实", "作为困难负样本保留", "必要时现场核查"],
            "permits": [],
            "source": "Sentinel-2 L2A · P07 样区（120.185–120.245°E / 37.125–37.175°N）",
            "images": {
                "before": "/api/yantai/asset/p07_before.png",
                "after": "/api/yantai/asset/p07_after.png",
                "overlay": "/api/yantai/asset/p07_overlay.png",
                "cluster": "/api/yantai/asset/p07_cluster.png",
            },
            "region_id": "p07_2023b",
            "focus_patches": ["YT-001", "YT-002", "YT-003"],
        },
        {
            "id": "YT-E-2026-003",
            "domain": "river",
            "domain_label": "河道采砂",
            "title": "大沽夹河试点段观测缺口",
            "subtitle": "未取得许可、水文与逐景影像",
            "activity_status": "无法判断",
            "compliance_status": "暂不评估（资料未取得）",
            "disposition_status": "待补资料",
            "priority": "Q",
            "legacy_priority": "Q",
            "lifecycle": "待补资料",
            "area_ha": None,
            "center_lonlat": [121.15, 37.12],
            "bbox": None,
            "geometry": None,
            "geometry_analysis": None,
            "crs_display": "EPSG:4326",
            "crs_analysis": None,
            "observed_at": None,
            "baseline_at": None,
            "window": "尚未建立有效观测区间",
            "rule_score": None,
            "score_label": "不评分",
            "score_note": "没有有效观测，不能用规则证据分代替观测。",
            "rule": "资料不足：没有采砂许可、禁采期、水文条件和有效影像对比",
            "activity_note": "活动无法判断：当前没有有效观测，不能判断是否存在采砂活动；没有观测不等于没有活动。",
            "compliance_note": "许可资料未取得，暂不评估；未取得水利部门管理范围与许可台账，不能生成“非法采砂”结论。",
            "time_note": "无有效观测日；仅记录资料缺口。",
            "quality": None,
            "counter_evidence": ["没有观测，不存在可反向解释的变化"],
            "missing": ["水利管理范围", "采砂许可/禁采期", "水位/流量", "逐景影像"],
            "recommended_actions": ["补水利资料", "补逐景影像", "补水位对照"],
            "permits": [],
            "source": "OpenStreetMap 河段 + 待接入水利资料",
            "images": {},
            "region_id": None,
            "focus_patches": [],
            "river_ids": ["R-大沽夹河"],
        },
    ]
    try:
        events = evidence_mod.attach_events(events)
    except Exception as exc:  # 证据层失败不应让整页 500；错误随事件返回，便于定位
        for event in events:
            event["evidence_error"] = f"多源佐证计算失败：{exc}"
    return events


REGIONS = ("yantai", "hengzhou")
REGION_RUNS = {
    "yantai": {
        "run_id": "yt-events-2026-11-15",
        "product": "yantai_curated_events",
        "region": "烟台 P07 试点",
        "model_version": "yantai-evidence-v1",
        "source_as_of": "2026-11-15",
    },
    "hengzhou": {
        "run_id": "hz-events-2026-11-15",
        "product": "hengzhou_benchmark_events",
        "region": "横州郁江样区",
        "model_version": "hengzhou-benchmark-v1",
        "source_as_of": "2026-11-15",
    },
}


def _region_of(event_id: str) -> str:
    return "hengzhou" if str(event_id or "").upper().startswith("HZ") else "yantai"


def _hengzhou_base_events() -> list[dict]:
    """横州基准事件：manifest 描述 + candidates.geojson 几何，不虚构遥感指数。"""
    manifest = _read_json(HENGZHOU_DIR / "manifest.json", {})
    geo = _read_json(HENGZHOU_DIR / "candidates.geojson", {})
    shapes = {}
    for feature in geo.get("features") or []:
        props = feature.get("properties") or {}
        if props.get("event_id"):
            shapes[props["event_id"]] = feature.get("geometry")
    events = []
    for item in manifest.get("events") or []:
        event = dict(item)
        event["geometry"] = shapes.get(event["id"])
        if not event.get("geometry"):
            event["activity_note"] = (
                event.get("activity_note", "") + "（几何缺失：仅登记资料缺口）"
            ).strip()
        events.append(event)
    return events


def _base_events(region: str = "yantai") -> list[dict]:
    region = (region or "yantai").strip().lower()
    if region == "yantai":
        return _yantai_base_events()
    if region == "hengzhou":
        return _hengzhou_base_events()
    if region == "all":
        return _yantai_base_events() + _hengzhou_base_events()
    raise ValueError(f"未知区域：{region}")


QC_CONTROL_IDS = {"YT-E-2026-001", "YT-E-2026-002", "YT-E-2026-003"}
VERIFICATION_TIERS = ("verified_2025_2026", "nrt_candidate", "negative_control")
_TIER_RANK = {"verified_2025_2026": 0, "nrt_candidate": 1, "negative_control": 2}


def _with_verification_tier(event: dict) -> dict:
    """给事件补 verification_tier；只认显式证据包/现场核验，不靠日期猜。"""
    event = dict(event)
    tier = event.get("verification_tier")
    if not tier:
        eid = str(event.get("id") or "")
        if eid in QC_CONTROL_IDS or event.get("category") == "qc_control_sample":
            tier = "negative_control"
            event.setdefault("category", "qc_control_sample")
        elif (event.get("evidence_pack")
              or event.get("truth_source") == "field_verified"
              or str(event.get("label_batch") or "").startswith(
                  "verified_2025_2026")):
            tier = "verified_2025_2026"
        elif eid.upper().startswith("HZ"):
            return event  # 横州基准样本不计入烟台核验层级
        else:
            tier = "nrt_candidate"
    event["verification_tier"] = tier
    return event


def _event_years(event: dict) -> set[int]:
    """从变化时段/观测日抽取年份，供 year= 过滤。"""
    years: set[int] = set()
    for key in ("change_period", "window", "observed_at", "baseline_at"):
        text = str(event.get(key) or "")
        for token in text.replace("–", "-").replace("—", "-").split():
            token = token.strip("()（）,:;，。")
            head = token[:4]
            if head.isdigit() and 2000 <= int(head) <= 2100:
                years.add(int(head))
    return years


def _filter_run(events: list[dict], run: str | None) -> list[dict]:
    if not run or run == "all":
        return events
    if run == "base":
        base_runs = {spec["run_id"] for spec in REGION_RUNS.values()}
        return [e for e in events
                if e.get("run_id") in base_runs or not e.get("run_id")]
    if not multisource.RUN_ID_RE.fullmatch(str(run)):
        return []
    return [e for e in events if e.get("run_id") == run]


_SEED_CHECKED_AT = 0.0
_SEED_CHECK_SECONDS = 60.0


def seed_event_store(force: bool = False) -> dict:
    """确保分析常量里的基准事件都在 warning_events 中。

    启动钩子调用一次；请求热路径只做低频兜底（60 秒），不再每次 GET 扫库比对。
    """
    global _SEED_CHECKED_AT
    now = time.monotonic()
    if not force and now - _SEED_CHECKED_AT < _SEED_CHECK_SECONDS:
        return {"skipped": True, "synced": []}
    synced: list[str] = []
    stored = warning_store.list_warning_events(include_geometry=False)
    for scope in REGIONS:
        base = _base_events(scope)
        base_ids = {e.get("id") for e in base}
        stored_ids = {e.get("id") for e in stored if _region_of(e.get("id", "")) == scope}
        # 多源事件是额外的，不因“集合不等”反复触发基准事件同步。
        if not base_ids.issubset(stored_ids):
            warning_store.sync_events(base, **REGION_RUNS[scope])
            stored = warning_store.list_warning_events(include_geometry=False)
            synced.append(scope)
    _SEED_CHECKED_AT = time.monotonic()
    return {"skipped": False, "synced": synced}


_SLIM_KEEP = frozenset({
    "id", "title", "subtitle", "domain", "domain_label", "priority",
    "priority_label", "activity_status", "compliance_status",
    "observation_status", "disposition_status", "lifecycle", "area_ha",
    "rule_score", "evidence_score", "score_calibrated", "run_id",
    "first_seen_at", "last_seen_at", "observed_at", "baseline_at",
    "change_period", "window", "window_start", "window_end",
    "center_lonlat", "bbox", "case_ref", "verification_tier",
    "source_type", "source", "data_platforms", "activity_note",
    "evidence_tier", "rank_score_continuous", "evidence_coverage",
    "coverage_label", "score_note", "change_state", "change_state_note",
    "site_track_id", "episode_id", "polygon_ver_id",
    "first_visible_date", "last_unseen_date", "latest_active_date",
    "change_interval", "edge_adjacency", "core_min_dist_m",
    "superseded_at", "superseded_by_run", "superseded_priority",
})


def _slim_event(event: dict) -> dict:
    """列表/计数口径：只保留列表必需字段；几何与证据长文本仍走 /events/{id}。"""
    return {k: v for k, v in event.items() if k in _SLIM_KEEP}


def _events(region: str = "yantai", run: str | None = None, *,
            include_quarantined: bool = False,
            include_geometry: bool = True) -> list[dict]:
    """事件来源：warning_events（快照 + 人工研判），分析常量只用于首次播种。

    事件号集合变化时自动同步新事件；已有事件的快照和研判保持冻结，
    避免页面每次刷新覆盖历史结论。region 默认 yantai，保持既有口径。
    run: None/all 返回全部；base 只返回原版事件；其他按 warning_runs.run_id 过滤。
    批次健康门禁：隔离批次的河道事件默认不返回；显式按 run_id 查询或
    include_quarantined=True 时放行（仅供审计复现）。
    include_geometry=False 时不返回大体积多边形，用于列表/计数。
    """
    region = (region or "yantai").strip().lower()
    if region not in (*REGIONS, "all"):
        raise ValueError(f"未知区域：{region}")
    try:
        if run and run not in ("all", "base"):
            _ensure_release_runs_synced(run)
        seed_event_store()
        stored = warning_store.list_warning_events(include_geometry=include_geometry)
        scoped = [e for e in stored if region == "all" or _region_of(e.get("id", "")) == region]
        scoped = _filter_run(scoped, run)
        if not include_quarantined:
            from mining_watch import quality_gates

            registry = quality_gates.load_quarantine_registry()
            explicit_audit = bool(run and run in quality_gates.quarantined_run_ids(registry))
            if not explicit_audit:
                scoped, _dropped = quality_gates.filter_quarantined_events(
                    scoped, registry=registry)
        scoped = [_with_verification_tier(event) for event in scoped]
        refs = warning_store.list_case_refs_by_warning_events(
            [event["id"] for event in scoped])
        for event in scoped:
            event["case_ref"] = refs.get(event["id"])
        if not include_geometry:
            scoped = [_slim_event(event) for event in scoped]
        return scoped
    except Exception as exc:  # 数据库不可用时保持只读可用，但显式报错
        print(f"[yantai] 预警事件库不可用，回退到分析常量：{exc}", flush=True)
        return [_with_verification_tier(e) for e in
                _filter_run([_apply_review(x) for x in _base_events(region)], run)]


def _counts(events: list[dict]) -> dict:
    def count(key, value):
        return sum(1 for e in events if e.get(key) == value)
    return {
        "total": len(events),
        "p1": count("priority", "P1"),
        "p2": count("priority", "P2"),
        "p3": count("priority", "P3"),
        "q": count("priority", "Q"),
        "mining": count("domain", "mining"),
        "river": count("domain", "river"),
        "pending": sum(1 for e in events if e.get("lifecycle") in ("待研判", "待核查", "待补资料", "待排除")),
        "verified_2025_2026": count("verification_tier", "verified_2025_2026"),
        "nrt_candidate": count("verification_tier", "nrt_candidate"),
        "negative_control": count("verification_tier", "negative_control"),
    }


def _coverage(events: list[dict]) -> dict:
    summary = _summary()
    patches = _load_patches()
    multisource_coverage = _multisource_coverage()
    valid = int(summary.get("valid_pixels") or 306024)
    bbox = summary.get("bbox_wgs84") or [120.185, 37.125, 120.245, 37.175]
    # 549×571 像元、10 m：分析窗口面积约 31.35 km²；有效像元面积约 30.60 km²。
    window_km2 = 31.35
    valid_km2 = round(valid * 100 / 1_000_000, 2)
    patch_area_ha = round(sum(float(f["properties"].get("area_ha") or 0) for f in patches), 2)
    return {
        "as_of": "2026-11-15",
        "latest_observation": "2026-11-11",
        "baseline": "2023-11-02",
        "observation_age_days": max(0, (date.today() - date(2026, 11, 11)).days),
        "monitored_area": "P07 样区 5.5×5.7 km（120.185–120.245°E / 37.125–37.175°N）",
        "monitored_area_km2": window_km2,
        "sample_site": {
            "id": "P07",
            "bbox_wgs84": bbox,
            "grid": "549×571",
            "resolution_m": 10,
            "swir_m": 20,
        },
        "valid_area_km2": valid_km2,
        "valid_ratio": round(valid_km2 / window_km2, 4),
        "valid_pixels": valid,
        "bbox_wgs84": bbox,
        "rule_candidates": int(summary.get("patch_count") or 43),
        "rule_candidate_area_ha": float(summary.get("anomaly_area_ha") or 24.0),
        "patch_area_ha": patch_area_ha,
        "rule_candidate_note": "规则候选仅用于排查，未做独立样本验证；只有 2 条进入事件队列。",
        "coverage_note": "P07 为本地 10 m 双时相；GEE/CDSE/高分三平台覆盖按各自口径单列，不相加。",
        "scope_note": "P07 之外的历史结论不并入三平台覆盖；广域初筛、InSAR 相干、高分复核必须分开看。",
        "citywide_covered": bool(multisource_coverage.get("wide_10m")),
        "multisource": multisource_coverage,
        "threshold_note": "99.5% 是历史分位阈值，不等于 0.5% 业务误报率；严格阈值未检出也不等于没有活动。",
        "gaps": _coverage_gaps(multisource_coverage),
        "events": len(events),
        "data_contract": {
            "as_of": "2026-11-15",
            "run_id": "yt-coverage-2026-11-15",
            "coverage_types": ["P07 10 m 双时相", "GEE 广域候选", "CDSE InSAR 相干",
                               "地理空间数据云高分复核"],
            "rule": "三类覆盖口径不同，禁止相加；候选面积不是逐日观测面积。",
            "limitations": ["未取得许可/管理范围时合规状态保持暂不评估。",
                            "InSAR 为单轨 LOS，不是垂直沉降。"],
        },
    }


def _check_state() -> dict:
    state = _read_json(CHECK_PATH, {})
    return {
        "checked_at": state.get("checked_at"),
        "check_count": int(state.get("check_count") or 0),
        "data_fingerprint": state.get("data_fingerprint"),
    }


def _fingerprint() -> str:
    h = hashlib.sha256()
    for path in (P07_DIR / "patches.geojson", P07_DIR / "summary.json"):
        try:
            h.update(path.read_bytes())
        except OSError:
            pass
    return h.hexdigest()[:16]


def _catalog() -> dict:
    return _read_json(DATA_DIR / "catalog.json", {
        "status": "missing",
        "note": "数据台账未生成；不得据此声称可追溯。",
    })


_BEHAVIOR_CLASSES = [
    {
        "id": "BC1",
        "name": "露天采石 / 取土（坡面新增裸化）",
        "target": "坡面、台阶、坑缘新增裸化斑块",
        "primary": "BSI 上升 + NDVI 下降 + NBR 下降；坡向坡度约束",
        "secondary": "Sentinel-1 VV/VH 变化；高分目视；可得时 DEM 差分",
        "method": "季节谐波残差 + CUSUM 持续超阈，要求连续 ≥2 期",
        "min_target": "≥13 px @20 m ≈0.52 ha；0.8 m 高分可到 0.02 ha 量级（取决于采购覆盖）",
        "confusion": "火灾、滑坡、施工清表、农田翻耕",
        "not_concluded": "不认定违法；候选面积不是测绘面积",
        "status_key": "runnable",
        "status": "可运行（原版与 v2 小试只覆盖此类）",
    },
    {
        "id": "BC2",
        "name": "堆场 / 尾矿 / 弃渣新增",
        "target": "平坦堆体边界扩张、料堆增高",
        "primary": "对象面积增长率 + 边缘外扩距离 + 亮度/纹理",
        "secondary": "高分时序轮廓；可得时 DSM/DEM 高差",
        "method": "对象级轮廓扩张追踪，不用全区像元阈值",
        "min_target": "20 m 只能发现成片扩张；小堆场需 0.8 m 高分",
        "confusion": "合法排土场、物料周转、建筑渣土",
        "not_concluded": "不能区分合法排土与非法弃渣，必须叠加许可",
        "status_key": "partial",
        "status": "未单独建模（仅在候选目视抽样中见到）",
    },
    {
        "id": "BC3",
        "name": "地下开采硐口 / 井口及附属扰动",
        "target": "小面积硐口、井口平台、运输便道",
        "primary": "0.8 m 高分目视 + 平台/便道新增；20 m 光学不可靠",
        "secondary": "InSAR 形变仅作线索（相对参考点的视线向分量）",
        "method": "高分复查为主，形变时序为辅；不作活动真值",
        "min_target": "20 m 明确漏检；需高分专项覆盖",
        "confusion": "其他地下工程、边坡失稳",
        "not_concluded": "LiCSAR sltd 是对流层延迟，不是位移；当前未建模",
        "status_key": "not_modeled",
        "status": "未建模（报告列为缺口）",
    },
    {
        "id": "BC4",
        "name": "河道采砂 / 疏浚",
        "target": "河床挖深、砂堆、临时便道、水体浊度",
        "primary": "水体边界变化 + 砂堆/裸露 + NDWI/NDTI 浊度",
        "secondary": "SAR 水体提取（云雨条件）；高分；采砂许可与禁采期",
        "method": "先按水位/流量归一化再比，不能直接跨季节比较",
        "min_target": "需 10 m 多光谱叠加高分；当前三条河段有效覆盖 0 km²",
        "confusion": "自然冲淤、汛期、合法清淤",
        "not_concluded": "当前无有效影像，不能给出任何河段结论",
        "status_key": "no_data",
        "status": "无有效数据（界河/王河/大沽夹河均未形成逐景覆盖）",
    },
    {
        "id": "BC5",
        "name": "洗选 / 加工厂区扩张",
        "target": "厂区硬化、料棚、沉淀池",
        "primary": "NDBI 等不透水面指数 + 裸地指数组合",
        "secondary": "高分目视；可得时用地/环评/工商资料",
        "method": "对象级扩张 + 不透水面变化，单靠 BSI 会误判",
        "min_target": "10 m 可发现厂区级扩张；小构筑物需高分",
        "confusion": "其他工业用地、仓储物流",
        "not_concluded": "需用地与环评资料，遥感不能单独定性",
        "status_key": "not_modeled",
        "status": "未建模",
    },
    {
        "id": "BC6",
        "name": "运输便道 / 线性扰动",
        "target": "新增或加宽的线性裸化",
        "primary": "沿线 NDVI 下降/裸化 + 宽度与长度",
        "secondary": "高分目视；路网与林区道路数据",
        "method": "线性对象追踪，不做面状聚类",
        "min_target": "10 m 可发现主干便道；窄便道需高分",
        "confusion": "防火道、施工便道、农田道路",
        "not_concluded": "不能单独作为采矿证据，只作旁证",
        "status_key": "not_modeled",
        "status": "未建模",
    },
]


def _overview(run: str | None = None, events: list[dict] | None = None) -> dict:
    resources = _load_resources()
    rivers = _load_rivers()
    if events is None:
        events = _events("yantai", run, include_geometry=False)
    state = _check_state()
    summary = _summary()
    return {
        "as_of": "2026-11-15",
        "product": "烟台专题 · 非法采矿与河道采砂遥感预警",
        "version": "0.2.0-pilot",
        "data_status": "试点 / 资料待核",
        "stage": "F1 阶段 · 方法可运行（项目层级，不是 F1 分数）",
        "capability_note": "小范围历史遥感分析 + 有结果的算法原型 + 可记录研判的业务平台；"
                           "尚未达到全市持续运行、精度经独立验证、自动生成并闭环处置新增预警。",
        "disclaimer": "遥感只能发现地表活动迹象，不能独立认定违法；未取得许可与现场材料时一律标“待核/无法判断”。",
        "capability_boundary": {
            "sensor_resolution": ("10–20 m 多光谱与当前 InSAR 产品只支持地表扰动线索提示，"
                                 "不支持单台作业设备（挖掘机/装载机/采砂船）识别；"
                                 "设备级识别需 0.8 m 级高分影像人工目视或现场核查。"),
            "hengzhou_role": ("横州仅作为单一跨区验证样例（口径迁移检查），"
                              "不表述为第二个常态化监测区，也不与烟台候选数相加。"),
            "change_states": ["新近扰动", "历史持续迹地", "归属未知"],
            "change_state_note": ("三类变化状态分列；历史持续迹地是既有迹地上下文，"
                                  "不按新增扰动计；归属未知不推断权属或违法主体。"),
            "score_separation": ("静态 AHP/灾害先验分与动态变化检测分拆列存放："
                                 "score_columns.static_prior 未接入时写 null，"
                                 "score_columns.dynamic_change 为未校准排序分。"),
            "grid_registration": ("所有可叠加图层统一到 EPSG:32651 / 20 m 分析网格；"
                                  "10 m 光学、20 m SWIR、30 m DEM 与 InSAR 产品"
                                  "重采样到同一网格后再参与判定。"),
        },
        "behavior_classes": _BEHAVIOR_CLASSES,
        "behavior_note": "不同行为类别的观测对象、主指标与最小可识别尺度不同：当前只有 BC1（露天坡面裸化）有可运行方法，其余类别不能直接套用同一套 BSI+CUSUM 阈值。",
        "behavior_coverage": {"total": len(_BEHAVIOR_CLASSES), "runnable": 1},
        "resources_count": len(resources),
        "rivers_count": len(rivers),
        "events_count": len(events),
        "counts": _counts(events),
        "coverage": _coverage(events),
        "monitor": {
            "checked_at": state["checked_at"],
            "check_count": state["check_count"],
            "mode": "本地试点数据检查（非实时卫星推送）",
            "latest_observation": "2026-11-11",
            "data_fingerprint": _fingerprint(),
            "data_generated_at": summary.get("generated_at") or None,
        },
        "observations": OBSERVATIONS,
        "platform_runs": _platform_state(),
        "multisource_note": "三平台覆盖口径不同：GEE 广域候选、CDSE InSAR 相干、高分复核分开陈述。",
        "permit_status": "未取得",
        "permit_note": "未取得正式采矿权、采砂许可、禁采期与河道管理范围；不显示违法概率。",
        "data_contract": {
            "as_of": "2026-11-15",
            "run_id": "yt-overview-2026-11-15",
            "run_filter": run,
            "platforms": list(_platform_state().keys()),
            "limitations": ["平台运行是数据产品，不是预警事件批次。",
                            "多源排序分未校准，不是违法概率。"],
        },
    }


def _workspace(run: str | None = None) -> dict:
    events = _events("yantai", run)
    overview = _overview(run, events=events)
    events = sorted(events, key=_queue_sort_key)
    segments, scenes, _ = _river_observations()
    return {
        "overview": overview,
        "events": events,
        "river_observations": segments,
        "incremental_scenes": scenes,
        "runs": _available_runs(),
        "resources": _load_resources(),
        "rivers": _load_rivers(),
        "observations": OBSERVATIONS,
        "analysis_sites": _analysis_sites(),
        "river_segments": RIVER_SEGMENTS,
        "permits": {"items": [], "status": "未取得", "note": "正式许可台账未取得，全部合规结论保持待核。"},
        "catalog": _catalog(),
        "river_channel": _catalog().get("river_channel"),
        "layers": yantai_layers.layers_overview(),
        "data_contract": {
            "as_of": (max([str(e.get("observed_at") or "") for e in events])
                      if events else "2026-11-15"),
            "run_filter": run,
            "event_store": "warning_events",
            "platforms": list(_platform_state().keys()),
            "limitations": ["不同 run 的候选数不能相加；切换运行只改变展示口径。",
                            "缺失写 null，不补 0。"],
        },
    }


class ReviewIn(BaseModel):
    decision: Literal["需补许可", "需高分复核", "需现场核查", "非采掘变化"]
    note: str | None = Field(default=None, max_length=1000)
    basis: str | None = Field(default=None, max_length=1000)
    # 单事件研判也可带幂等键、前置版本与快照摘要；旧客户端不传时保持原行为。
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=80)
    expected_version: int | None = Field(default=None, ge=0)
    snapshot_digest: str | None = Field(default=None, max_length=64)


class CaseDraftIn(BaseModel):
    assignee_id: int | None = None
    due_at: str | None = Field(default=None, max_length=40)
    title: str | None = Field(default=None, max_length=120)
    summary: str | None = Field(default=None, max_length=2000)


class FeedbackIn(BaseModel):
    verdict: Literal["confirmed", "excluded", "inconclusive"]
    reason_code: str = Field(max_length=40)
    note: str | None = Field(default=None, max_length=2000)
    case_id: str | None = Field(default=None, max_length=60)
    kb_candidate: bool = False
    assist_run_id: str | None = Field(default=None, max_length=64)
    assessment: Literal["helpful", "needs_correction"] | None = None


class CurateIn(BaseModel):
    title: str | None = Field(default=None, max_length=160)
    exclusion_rule: str | None = Field(default=None, max_length=500)
    version: str | None = Field(default=None, max_length=40)
    features: dict | None = None


_LIFECYCLE = {
    "需补许可": "待补资料",
    "需高分复核": "待补资料",
    "需现场核查": "待核查",
    "非采掘变化": "已排除",
}


def _high_priority(directory: Path, aois: list[dict]) -> dict:
    """从候选 GeoJSON 统计高优先级。summary 没有该字段时不猜。"""
    total, area = 0, 0.0
    by_aoi: dict[str, dict] = {}
    for r in aois:
        gj = _read_json(directory / f"candidates_{r['name']}.geojson", {"features": []})
        high = [f for f in gj.get("features", [])
                if (f.get("properties") or {}).get("priority")]
        a = round(sum((f["properties"].get("area_ha") or 0) for f in high), 2)
        by_aoi[r.get("name")] = {"count": len(high), "area_ha": a}
        total += len(high)
        area += a
    return {"count": total, "area_ha": round(area, 2), "by_aoi": by_aoi}


def _run_record(directory: Path, key: str, label: str, status_label: str,
                period: str, note: str) -> dict:
    """一次运行只描述自己；缺 summary.json 就写未完成，不用别的运行补数。"""
    summary = _read_json(directory / "summary.json", {})
    aois = summary.get("aois") or []
    if not aois:
        return {
            "key": key, "label": label, "status": "missing",
            "status_label": status_label, "generated_at": None, "scope": None,
            "level": None, "scenes": None, "candidates": None, "area_ha": None,
            "high_priority": None, "high_priority_area_ha": None,
            "evidence_counts": None, "dispatchable": None,
            "period": period, "note": note,
            "files": sorted(p.name for p in directory.glob("*") if p.is_file())
            if directory.exists() else [],
        }
    high = _high_priority(directory, aois)
    pairs = sum(int(a.get("target_scenes") or 0) for a in aois)
    return {
        "key": key,
        "label": label,
        "status": "complete",
        "status_label": status_label,
        "generated_at": summary.get("generated_at"),
        "scope": summary.get("scope"),
        "level": summary.get("level"),
        # 两个样区共用同一组目标影像：按最大值计，不把 45 景写成 90 景。
        "scenes": max((int(a.get("target_scenes") or 0) for a in aois), default=0),
        "scene_pairs": pairs,
        "candidates": sum(int(a.get("candidates") or 0) for a in aois),
        "area_ha": round(sum(float(a.get("candidate_area_ha") or 0) for a in aois), 2),
        "high_priority": high["count"],
        "high_priority_area_ha": high["area_ha"],
        "evidence_counts": (summary.get("evidence_fusion") or {}).get("counts"),
        "dispatchable": ((int(((summary.get("evidence_fusion") or {}).get("priorities") or {}).get("P1", 0))
                          + int(((summary.get("evidence_fusion") or {}).get("priorities") or {}).get("P2", 0)))
                         if summary.get("evidence_fusion") else None),
        "period": period,
        "note": note,
    }


def _assessment_runs() -> list[dict]:
    return [
        _run_record(
            ASSESS_ORIG_DIR, "original", "原版 2025 全年（已归档，仅对照）",
            "已完成 · 方法有缺陷",
            "2025-01-05 至 2025-12-28",
            "当前「2025 全年分析」入口已改用 v2.1 全年结果；此行只供对照。"
            "两个样区各 45 景；68 个候选是规则线索，不是 68 起采矿事件，"
            "6 个高优先级也不是已核实案件。季节预测未进入标准化、h 触上限等问题未修正。",
        ),
        _run_record(
            ASSESS_TEST_DIR, "v2_test", "v2 修订版小试",
            "已完成 · 探索性（F1 阶段）",
            "2025-01-05 至 2025-02-24",
            "仅 A_control 一个样区、8 景；不是全年，也不是两个样区。"
            "可作为方法可运行的证据，不能作为精度结论。",
        ),
        _run_record(
            ASSESS_FULL_DIR, "v2_full", "v2 全年重跑",
            "已完成" if (ASSESS_FULL_DIR / "summary.json").exists() else "未完成",
            "2025-01-01 至 2025-12-31",
            ("两个试点样区、45 景目标；F1 探索性结果，不是全市，也不是非法认定。"
             if (ASSESS_FULL_DIR / "summary.json").exists() else
             "summary.json 缺失，只见到 mining_belt 候选 GeoJSON；"
             "不能作为完整结果展示，需要端到端修订后重跑并复核。"),
        ),
    ]


def _assessment() -> dict:
    # 全年结果优先；未写完时才显示小试，且文案必须明确当前范围。
    full_ready = (ASSESS_DIR / "summary.json").exists()
    data_dir = ASSESS_DIR if full_ready else ASSESS_TEST_DIR
    summary = _read_json(data_dir / "summary.json", {
        "status": "missing",
        "note": "v2 结果尚未生成；请先运行 scripts/yantai_2025_activity.py。",
    })
    if "aois" not in summary:
        return {"status": summary.get("status", "missing"), "summary": summary,
                "fixes": ASSESSMENT_FIXES, "runs": _assessment_runs()}
    features = []
    for r in summary["aois"]:
        gj = _read_json(data_dir / f"candidates_{r['name']}.geojson", {"features": []})
        for f in gj.get("features", []):
            props = dict(f.get("properties") or {})
            props["aoi"] = r["name"]
            props["label"] = r.get("label", r["name"])
            geom = f.get("geometry")
            try:
                # Candidate GeoJSON is written in the 20 m UTM analysis grid.
                geom = transform_geom("EPSG:32651", "EPSG:4326", geom)
            except Exception:  # noqa: BLE001
                pass
            features.append({"type": "Feature", "geometry": geom,
                             "properties": props})
    high = [f for f in features if f["properties"].get("priority")]
    ev_counts = {"A": 0, "B": 0, "C": 0, "D": 0}
    ev_pri = {"P1": 0, "P2": 0, "P3": 0, "Q": 0}
    for f in features:
        tier = f["properties"].get("evidence_tier")
        pri = f["properties"].get("evidence_priority")
        if tier in ev_counts:
            ev_counts[tier] += 1
        if pri in ev_pri:
            ev_pri[pri] += 1
    dispatch = [f for f in features
                if f["properties"].get("evidence_priority") in ("P1", "P2")]
    aois = []
    for r in summary["aois"]:
        cov = r.get("coverage") or {}
        own = [f for f in features if f["properties"].get("aoi") == r.get("name")]
        fusion = r.get("evidence_fusion") or {}
        own_pri = fusion.get("priorities") or {}
        aois.append({
            "name": r.get("name"), "label": r.get("label"), "bbox": r.get("bbox"),
            "target_scenes": r.get("target_scenes"),
            "target_range": r.get("target_range"),
            "h": r.get("h"),
            "h_at_upper_bound": r.get("h_at_upper_bound"),
            "h_sensitivity": r.get("h_sensitivity"),
            "candidates": r.get("candidates"), "candidate_area_ha": r.get("candidate_area_ha"),
            "high_priority": sum(1 for f in own if f["properties"].get("priority")),
            "high_priority_area_ha": round(sum(
                f["properties"].get("area_ha") or 0 for f in own
                if f["properties"].get("priority")), 2),
            "evidence_counts": fusion.get("counts") or {},
            "evidence_priorities": own_pri,
            "dispatchable": int(own_pri.get("P1", 0)) + int(own_pri.get("P2", 0)),
            "coverage": cov,
            "min_area_px": r.get("min_area_px"),
            "min_area_actual_ha": r.get("min_area_actual_ha"),
        })
    return {
        "status": "ok",
        "title": ("2025 采矿活动遥感评估 · v2 全年" if full_ready
                  else "2025 采矿活动遥感评估 · v2 小试"),
        "scope_label": ("两个试点样区 · 2025-01-01 至 2025-12-31" if full_ready
                        else "A_control 单样区 · 8 景 · 2025-01-05 至 2025-02-24"),
        "level": summary.get("level", "F1"),
        "level_note": "F1 是项目阶段层级（方法可运行），不是 F1 分数；F2（独立精度验证）未达成。",
        "generated_at": summary.get("generated_at"),
        "scope": summary.get("scope"),
        "data_status": ("2025 全年试点 / 方法可运行 / 未做合法性与精度认定" if full_ready
                        else "探索性小试 / 方法可运行 / 未做合法性与精度认定"),
        "disclaimer": "候选是地表变化线索，不是非法采矿认定。",
        "boundaries": [
            "原版 68 个候选不是 68 起采矿事件；6 个高优先级不是 6 起已核实案件。",
            "对照区候选不能直接计作误报；旧口径高优先级（ΔBSI≥0.10）自本版起只作对照，"
            "派单改为证据等级 P1/P2，邻近已知点仍只算上下文。",
            "2025 年单源光学最高只能到证据 C 级，可派单对象为 0 不是统计故障，而是缺台账/高分/现场证据。",
            "两个样区共用同一组目标影像，不能按 90 景独立观测计算。",
            "P07 跨三年变化不能定位为近期新增，也不能与 2025 候选相加。",
            ("本页展示 v2 全年试点（两个样区、45 景目标）；仍不是全市，也不是非法认定。"
             if full_ready else
             "本页展示 v2 小试（A_control、8 景）；v2 全年重跑尚未完成。"),
        ],
        "metrics": {
            "status": "not_evaluated",
            "status_label": "事件级指标未评定",
            "required": [
                "事件级 Precision / Recall / F1",
                "空间块或矿点留出、未来时段测试",
                "未知与缺测不计入 TN",
                "TP/FP/FN 相对明确类别与时段",
            ],
            "reason": "没有 2025 独立高分辨率参考样本，不能计算 precision/recall；"
                      "不能把候选当 TP、把负对照候选当 FP。",
            "sample_size_example": "Precision≈0.80、95% 区间半宽≈0.05 约需 246 个已判明预测正事件（规划量级，不是当前样本量）。",
        },
        "runs": _assessment_runs(),
        "catalog_items": summary.get("catalog_items"),
        "catalog_by_role": summary.get("catalog_by_role"),
        "parameters": summary.get("parameters"),
        "aois": aois,
        "e0": summary.get("e0", []),
        "e0_note": ("E0 仅用两期差分作敏感性对照；候选减少可能来自时间变短、影像减少、"
                    "处理变化或阈值变化，不能直接归因于模型更准确。"),
        "candidate_count": len(features),
        "candidate_area_ha": round(sum(f["properties"].get("area_ha") or 0
                                       for f in features), 2),
        "high_priority_count": len(high),
        "high_priority_area_ha": round(sum(f["properties"].get("area_ha") or 0
                                           for f in high), 2),
        "high_priority_note": "高优先级是 v2.1 旧口径（ΔBSI≥0.10），自证据评分上线后仅作对照，不用于派单。",
        "evidence_counts": ev_counts,
        "evidence_priorities": ev_pri,
        "evidence_as_of": (summary.get("evidence_fusion") or {}).get("as_of"),
        "dispatchable_count": len(dispatch),
        "dispatchable_area_ha": round(sum(f["properties"].get("area_ha") or 0
                                          for f in dispatch), 2),
        "evidence_note": "证据等级是七族证据（O/S/L/D/T/C/H）的完备度分档，不是概率；"
                         "2025 单源光学最高到 C 级，可派单指 P1+P2。",
        "candidates": {"type": "FeatureCollection", "features": features},
        "fixes": ASSESSMENT_FIXES,
        "report_url": ("/api/yantai/assessment/report"
                       if (ASSESS_REPORT if full_ready else ASSESS_TEST_REPORT).exists()
                       else None),
        "report_label": ("打开 v2 全年报告" if full_ready else "打开 v2 小试报告"),
        "report_note": ("v2 全年报告已生成；仍为 F1 探索性结果。"
                        if full_ready else "v2 全年报告尚未生成；此处是小试结果。"),
        "model_card_url": ("/api/yantai/assessment/model-card"
                           if ASSESS_MODEL_CARD.exists() else None),
        "model_card_note": ("v2 模型卡已生成；适用范围见卡片。"
                            if ASSESS_MODEL_CARD.exists()
                            else "v2 模型卡未生成；原版模型卡不适用于 v2 口径。"),
    }


def _parse_bbox(value: str | None) -> tuple[float, float, float, float] | None:
    if not value:
        return None
    parts = [p.strip() for p in value.split(",")]
    if len(parts) != 4:
        raise HTTPException(400, "bbox 必须是 min_lon,min_lat,max_lon,max_lat")
    try:
        minx, miny, maxx, maxy = (float(p) for p in parts)
    except ValueError as exc:
        raise HTTPException(400, "bbox 必须是四个数字") from exc
    if minx > maxx or miny > maxy:
        raise HTTPException(400, "bbox 最小值必须小于最大值")
    return minx, miny, maxx, maxy


def _event_hits_bbox(event: dict, box: tuple[float, float, float, float]) -> bool:
    minx, miny, maxx, maxy = box
    geom = event.get("geometry")
    if geom:
        try:
            bx0, by0, bx1, by1 = shape(geom).bounds
            return not (bx1 < minx or bx0 > maxx or by1 < miny or by0 > maxy)
        except Exception:  # noqa: BLE001 - 几何异常时退回中心点判断
            pass
    center = event.get("center_lonlat")
    if isinstance(center, (list, tuple)) and len(center) >= 2:
        try:
            return minx <= float(center[0]) <= maxx and miny <= float(center[1]) <= maxy
        except (TypeError, ValueError):
            return False
    return False


def _events_version() -> int:
    return cache.get_version("yantai:events")


def _overview_with_cache(run: str | None) -> dict:
    key = f"yantai:overview:{run or '-:all'}:v{_events_version()}"
    cached = cache.get_json(key)
    if cached is not None:
        return cached
    payload = _overview(run)
    cache.set_json(key, payload, 300)
    return payload


def warm_query_caches() -> None:
    """启动后预热常用查询，避免重启后首个用户请求走冷查询。"""
    try:
        _overview_with_cache(None)
        events(region="yantai", priority=None, domain=None, status=None,
               verification_tier=None, year=None, run=None,
               include_geometry=False, bbox=None, limit=None, offset=0)
    except Exception as exc:  # noqa: BLE001 - 预热失败不影响服务
        print(f"[yantai] 预热查询缓存失败：{exc}", flush=True)


@router.get("/overview")
def overview(run: str | None = Query(default=None, max_length=64)):
    return _overview_with_cache(run)


@router.get("/workspace")
def workspace(run: str | None = Query(default=None, max_length=64)):
    return _workspace(run)


@router.get("/runs")
def runs():
    payload = _available_runs()
    payload["data_contract"] = {
        "as_of": None,
        "run_id": "yantai-runs",
        "rule": "warning_events 运行是事件批次；gee/cdse/gscloud 是数据产品，不可混算。",
        "limitations": ["未通过 manifest 校验的运行不在此列出。"],
    }
    return payload


@router.get("/watch")
def watch_status():
    return {**yantai_watch.status(), "data_contract": {
        "as_of": yantai_watch.status().get("last_checked_at"),
        "run_id": "yantai-watch",
        "rule": "只报告新景到访，不判断异常，不生成违法结论。",
        "limitations": ["首次运行只建立基线；云量>40% 只登记降级，不触发检测。"],
    }}


@router.get("/releases")
def releases():
    status = yantai_release.status()
    contract = {
        "as_of": (status.get("active_manifest") or {}).get("source_as_of"),
        "run_id": status.get("active_run_id") or "yantai-releases",
        "event_store": "warning_events",
        "rule": "版本切换只改变展示与分析快照；不自动派单、不自动立案。",
        "limitations": ["checksums 校验失败的版本不参与回滚。",
                        "准实时版本只处理新景，不等于全市连续监测。"],
    }
    return {**status, "data_contract": contract}


@router.get("/releases/check/{job_id}")
def release_check_status(job_id: str):
    item = yantai_nrt.job(job_id)
    if not item:
        raise HTTPException(404, "检查任务不存在")
    return {**item, "data_contract": {
        "as_of": item.get("finished_at") or item.get("started_at"),
        "run_id": job_id,
        "rule": "后台任务状态；成功不等于一定有候选。",
        "limitations": ["任务失败时旧版本继续服务，LATEST 不移动。"],
    }}


@router.post("/releases/check")
def release_check(request: Request):
    user = case_api.current_user(request)
    case_api._require_role(user, "admin", "commander")
    item = yantai_nrt.start_async("cdse")
    if not item:
        raise HTTPException(409, "已有准实时检查在运行，请稍后再试")
    return {"ok": True, "job": item, "data_contract": {
        "as_of": item.get("started_at"),
        "run_id": item.get("job_id"),
        "rule": "后台检查新景并生成不可变版本；不自动派单。",
        "limitations": ["首次运行只建立基线。"],
    }}


@router.post("/releases/{run_id}/rollback")
def release_rollback(run_id: str, request: Request):
    user = case_api.current_user(request)
    case_api._require_role(user, "admin")
    try:
        latest_doc = yantai_release.rollback(run_id, actor=user)
    except yantai_release.ReleaseBlocked as exc:
        raise HTTPException(503, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"ok": True, "latest": latest_doc, "data_contract": {
        "as_of": latest_doc.get("updated_at"),
        "run_id": run_id,
        "rule": "回滚前校验 checksums；审计日志已写入。",
        "limitations": ["回滚不回滚数据库历史，只切换当前展示版本。"],
    }}


@router.get("/releases/{run_id}")
def release_detail(run_id: str):
    try:
        item = yantai_release.get_release(run_id)
    except yantai_release.ReleaseBlocked as exc:
        raise HTTPException(503, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    item["data_contract"] = {
        "as_of": (item.get("manifest") or {}).get("source_as_of"),
        "run_id": run_id,
        "checksums_ok": item.get("checksums_ok"),
        "rule": "版本目录不可变；checksums 可复核。",
        "limitations": ["快照只代表该次运行，不合并后续版本。"],
    }
    return item


@router.get("/releases/{run_id}/diff")
def release_diff_stored(run_id: str):
    if not yantai_release._safe_run_id(run_id):
        raise HTTPException(400, "非法 run_id")
    path = yantai_release.RELEASE_BASE / run_id / "diff_vs_prev.json"
    data = multisource.read_json(path, {})
    if not data:
        raise HTTPException(404, "该版本没有替换差异卡（不是槽位热替换发布）")
    data["data_contract"] = _layer_contract(run_id, as_of=None)
    return data


class LayerRefreshIn(BaseModel):
    slots: list[str] | None = None
    source: Literal["cdse", "gee", "gscloud"] = "cdse"
    date_from: str | None = Field(default=None, max_length=10)
    date_to: str | None = Field(default=None, max_length=10)
    aois: list[str] | None = None
    force: bool = False


def _layer_contract(run_id: str, as_of: str | None = None, **extra) -> dict:
    return {
        "as_of": as_of,
        "run_id": run_id,
        "rule": ("槽位替换只改变数据输入与版本快照；不自动派单、不自动立案，"
                 "人工 disposition_status 不被覆盖。"),
        "limitations": [
            "缺失写 null，不补 0；合规状态在许可资料未取得时保持暂不评估。",
            "槽位版本只代表所给时相与覆盖范围，不等于连续监测。",
            "排序分未校准，不是违法概率。",
        ],
        **extra,
    }


@router.get("/layers")
def layers_status():
    overview = yantai_layers.layers_overview()
    return {**overview, "data_contract": _layer_contract(
        "yantai-layers", as_of=(overview.get("layers") or [{}])[0].get("data_date"))}


@router.post("/layers/refresh", status_code=202)
def layers_refresh(body: LayerRefreshIn, request: Request):
    user = case_api.current_user(request)
    case_api._require_role(user, "admin", "commander")
    try:
        item = yantai_layer_pipeline.start_refresh(
            body.slots, body.source, date_from=body.date_from,
            date_to=body.date_to, aois=body.aois, force=body.force, actor=user)
    except yantai_layer_pipeline.PipelineError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "job": item, "data_contract": _layer_contract(
        item.get("job_id") or "layer-job", as_of=item.get("started_at"))}


@router.get("/layers/jobs/{job_id}")
def layer_job(job_id: str):
    item = yantai_layer_pipeline.job(job_id)
    if not item:
        raise HTTPException(404, "图层任务不存在")
    return {**item, "data_contract": _layer_contract(
        job_id, as_of=item.get("finished_at") or item.get("started_at"))}


@router.get("/layers/procurement.zip")
def layers_procurement():
    try:
        payload, filename = yantai_layer_pipeline.build_procurement_package(25)
    except yantai_layer_pipeline.PipelineError as exc:
        raise HTTPException(404, str(exc)) from exc
    return StreamingResponse(
        __import__("io").BytesIO(payload), media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _safe_local_dir(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = config.ROOT / path
    resolved = path.resolve()
    root = config.ROOT.resolve()
    if resolved != root and root not in resolved.parents:
        raise HTTPException(400, "本地目录必须位于工作区内")
    if any(part in {".git", "instance"} for part in resolved.parts):
        raise HTTPException(400, "不允许从 .git / instance 目录读取")
    if not resolved.is_dir() and not (resolved.is_file() and resolved.suffix.lower() == ".zip"):
        raise HTTPException(404, f"目录或 zip 不存在：{value}")
    return resolved


@router.post("/layers/{slot_id}/replace", status_code=202)
async def layer_replace(
    slot_id: str,
    request: Request,
    files: list[UploadFile] = File(default=[]),
    local_dir: str | None = Form(default=None),
    source: str = Form(default="upload"),
    data_date: str | None = Form(default=None),
    manifest: str | None = Form(default=None),
    reanalyze: bool = Form(default=True),
):
    user = case_api.current_user(request)
    case_api._require_role(user, "admin", "commander")
    manifest_doc = None
    if manifest:
        try:
            manifest_doc = json.loads(manifest)
        except ValueError as exc:
            raise HTTPException(400, "manifest 必须是 JSON 对象") from exc
        if not isinstance(manifest_doc, dict):
            raise HTTPException(400, "manifest 必须是 JSON 对象")
    try:
        if local_dir:
            item = yantai_layer_pipeline.start_replace_dir(
                slot_id, _safe_local_dir(local_dir), source=source or "local",
                manifest=manifest_doc, data_date=data_date,
                reanalyze=reanalyze, actor=user)
        else:
            payload: dict[str, bytes] = {}
            total = 0
            for upload in files or []:
                content = await upload.read()
                total += len(content)
                if total > 200 * 1024 * 1024:
                    raise HTTPException(413, "上传文件总大小超过 200 MB")
                payload[upload.filename or f"upload-{len(payload)}"] = content
            if not payload:
                raise HTTPException(400, "请上传文件，或指定工作区内的 local_dir")
            item = yantai_layer_pipeline.start_replace(
                slot_id, payload, source=source or "upload", manifest=manifest_doc,
                data_date=data_date, reanalyze=reanalyze, actor=user)
    except yantai_layer_pipeline.PipelineError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "job": item, "data_contract": _layer_contract(
        item.get("job_id") or "layer-job", as_of=item.get("started_at"))}


@router.get("/layers/{slot_id}/preview")
def layer_preview(slot_id: str):
    try:
        data = yantai_layers.preview_geojson(slot_id)
    except yantai_layers.LayerError as exc:
        raise HTTPException(404, str(exc)) from exc
    data["data_contract"] = _layer_contract(
        f"{slot_id}-{data.get('version')}", as_of=data.get("version"))
    return data


@router.get("/releases/{run_id}/diff/{prev_run_id}")
def release_diff(run_id: str, prev_run_id: str):
    try:
        diff = yantai_layer_pipeline.compare_releases(run_id, prev_run_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    diff["data_contract"] = _layer_contract(
        run_id, as_of=None, prev_run_id=prev_run_id,
        note="diff 只描述版本差异，不是精度验证。",
    )
    return diff


@router.get("/catalog")
def catalog():
    return _catalog()


@router.get("/observations")
def observations():
    segments, scenes, runs = _river_observations()
    contract = {
        "as_of": max([x for x in (runs.get("gee_as_of"), runs.get("cdse_as_of")) if x] or
                     ["2026-11-15"]),
        "run_id": runs.get("gee") or "p07-observations-2026-11-15",
        "sources": ["P07 Sentinel-2 双时相"] + (["GEE 河道观测矩阵"] if segments else [])
                   + (["CDSE S2 增量场景"] if scenes else []),
        "quality": {"status": "pilot" if not segments else "multisource"},
        "limitations": [
            "valid/degraded/gap 只表达观测有无，不表达是否存在采砂。",
            "河道未叠加采砂许可、禁采期与水位/流量时不能定性。",
            "不同运行日期不能直接拼成连续观测。",
        ],
    }
    payload = {
        "items": OBSERVATIONS,
        "river_segments": RIVER_SEGMENTS,
        "river_observations": segments,
        "incremental_scenes": scenes,
        "runs": runs,
        "data_contract": contract,
        "note": ("P07 为双时相；河道矩阵来自 GEE 逐景观测，gap 表示缺测。"
                 if segments else
                 "只有 P07 有有效双时相；河段尚无已验收的逐景观测，显示缺测。"),
    }
    return payload


@router.get("/permits")
def permits():
    """L8 台账即插即用：未激活/无条目时保持“未取得”，不补造。"""
    from mining_watch import layer_features

    info = layer_features.active_layers().get("L8_permits_boundary")
    if not info:
        return {"items": [], "status": "未取得",
                "note": "正式采矿权、采砂许可、禁采期与河道管理范围未取得，不生成违法结论。"}
    directory = Path(str(info.get("dir")))
    items = []
    for filename, kind in (("mining_permits.geojson", "mining_permit"),
                           ("river_redline.geojson", "river_redline")):
        path = directory / filename
        if not path.is_file():
            continue
        payload = _read_json(path, {})
        for feature in payload.get("features") or []:
            props = feature.get("properties") or {}
            items.append({
                "kind": kind,
                "name": props.get("name") or props.get("permit_id") or props.get("river"),
                "permit_no": props.get("permit_no"),
                "valid_from": props.get("valid_from") or props.get("start_date"),
                "valid_to": props.get("valid_to") or props.get("valid_until")
                            or props.get("expire_date"),
                "source": props.get("_source") or props.get("source"),
            })
    if not items:
        return {"items": [], "status": "未取得", "slot_version": info.get("version"),
                "note": "L8 已激活但尚未导入采矿许可/河道蓝线多边形，不补造条目。"}
    return {"items": items, "status": "已接入", "slot_version": info.get("version"),
            "count": len(items),
            "note": "台账条目只用于空间比对；权属与许可以主管部门正式批件为准。"}


@router.get("/coverage")
def coverage():
    return _coverage(_events())


@router.get("/assessment")
def assessment():
    return _assessment()


_LAYER_LABELS = {
    "mine_candidate": "矿区候选",
    "farmland_destruction_suspect": "毁田采矿疑似",
    "farmland_management": "农田管理（移出矿区层）",
    "other_bare": "其他裸地",
    "uncertain": "不确定",
}


def _candidate_reason(p: dict, aoi: dict) -> list[dict]:
    """把候选的属性翻译成可核对的“为什么被标记”。"""
    h = aoi.get("h")
    v2 = p.get("layer") is not None
    pb = p.get("delta_bsi") is None and bool(p.get("persistent_bare"))
    items = [
        {"label": "面积", "value": f"{float(p.get('area_ha') or 0):.2f} ha（20 m 网格聚类；0.5 ha 是筛选门槛，不是稳定识别能力）"},
    ]
    if pb:
        items.append({"label": "来源", "value": "持续裸土规则补全（非 CUSUM 报警对象，无 ΔBSI/报警统计）"})
        items.append({"label": "基线持续裸",
                      "value": f"基线 {int(p.get('baseline_summer_bare_years') or 0)} 年夏季裸"})
    else:
        items += [
            {"label": "BSI 变化", "value": f"{float(p.get('delta_bsi') or 0):+.3f}（相对 2022–2024 基线）"},
            {"label": "报警窗口", "value": f"{p.get('first_alarm') or '—'} — {p.get('last_alarm') or '—'}，平均 {float(p.get('mean_n_alarm') or 0):.1f} 个有效日期触发"},
            {"label": "CUSUM 峰值", "value": (f"{float(p.get('max_cusum') or 0):.1f}（阈值 h={float(h):.2f}）" if h else f"{float(p.get('max_cusum') or 0):.1f}")},
            {"label": "有效观测", "value": f"{float(p.get('valid_frac') or 0):.0%}（q≥0.8 日期少时，证据依赖少数晴天）"},
        ]
    if v2:
        layer = p.get("layer")
        items.insert(1, {"label": "地类分层",
                         "value": f"{_LAYER_LABELS.get(layer, layer)}（{p.get('layer_reason') or '—'}）"})
        if p.get("evidence_tier"):
            score = p.get("evidence_score")
            items.insert(2, {"label": "证据等级",
                             "value": f"{p['evidence_tier']} 级 / 派单 {p.get('evidence_priority') or 'Q'}"
                                      + (f"（排序分 {float(score):.1f}，未校准，不是概率）" if score is not None else "")})
        if p.get("summer_ndvi") is not None:
            items.append({"label": "夏季物候",
                          "value": f"NDVI {float(p['summer_ndvi']):+.2f} · BSI {float(p.get('summer_bsi') or 0):+.2f} · "
                                   f"裸土 {float(p.get('summer_bare_frac') or 0):.0%} → {p.get('phenology_class') or '—'}"})
        items.append({"label": "持续裸土",
                      "value": ("是（规则版矿区补全）" if p.get("persistent_bare")
                                else f"否（基线夏季裸 {int(p.get('baseline_summer_bare_years') or 0)} 年）")})
    if p.get("nearest_known"):
        d = p.get("distance_known_m")
        items.append({"label": "最近已知点",
                      "value": f"{p.get('nearest_known')}（{p.get('nearest_known_kind') or '未知类型'}）" +
                               (f"，{float(d) / 1000:.1f} km" if d is not None else "") + "；只作上下文"})
    if v2:
        items.append({"label": "旧口径高优先级",
                      "value": ("是（ΔBSI≥0.10，仅作对照，不用于派单）" if p.get("priority") else "否")})
    else:
        items.append({"label": "高优先级",
                      "value": ("是（原版口径含已知点邻近，见修订第 9 项）" if p.get("priority")
                                else "否")})
    d_bsi = float(p.get("delta_bsi") or 0)
    if not v2 and p.get("priority") and d_bsi < 0.02:
        items.append({"label": "判读提示",
                      "value": f"高优先级主要由 CUSUM 累计报警触发，ΔBSI 仅 {d_bsi:+.3f}；"
                               "原版未扣季节项，需人工排除季节性（修订第 1 项）"})
    if not v2 and p.get("priority") and p.get("near_known"):
        items.append({"label": "口径提示",
                      "value": "原版 priority 含“邻近已知点”规则，v2 已改为仅 ΔBSI≥0.10；"
                               "两者不能直接比较"})
    return items


def _analysis2025() -> dict:
    """2025 全年结果：优先现行 v2.1；v2 缺失时回退原版并明确标注。"""
    full_ready = (ASSESS_FULL_DIR / "summary.json").exists()
    data_dir = ASSESS_FULL_DIR if full_ready else ASSESS_ORIG_DIR
    summary = _read_json(data_dir / "summary.json", {})
    aois = summary.get("aois") or []
    if not aois:
        return {"status": "missing",
                "note": "2025 全年结果不存在；先运行 scripts/yantai_2025_activity.py。"}
    high = _high_priority(data_dir, aois)
    features, per_aoi = [], []
    for r in aois:
        name = r.get("name")
        gj = _read_json(data_dir / f"candidates_{name}.geojson", {"features": []})
        for f in gj.get("features", []):
            props = dict(f.get("properties") or {})
            geom = f.get("geometry")
            try:
                geom = transform_geom("EPSG:32651", "EPSG:4326", geom)
            except Exception:  # noqa: BLE001
                pass
            props["aoi"] = name
            props["aoi_label"] = r.get("label")
            props["high"] = bool(props.get("priority"))
            props["reason"] = _candidate_reason(props, r)
            features.append({"type": "Feature", "geometry": geom, "properties": props})
        hi = high["by_aoi"].get(name) or {}
        fusion = r.get("evidence_fusion") or {}
        pri = fusion.get("priorities") or {}
        per_aoi.append({
            "name": name, "label": r.get("label"), "bbox": r.get("bbox"),
            "grid": r.get("grid"), "target_scenes": r.get("target_scenes"),
            "target_range": r.get("target_range"), "h": r.get("h"),
            "h_at_upper_bound": r.get("h_at_upper_bound"),
            "candidates": r.get("candidates"),
            "candidate_area_ha": r.get("candidate_area_ha"),
            "high_priority": hi.get("count"),
            "high_priority_area_ha": hi.get("area_ha"),
            "layer_counts": r.get("layer_counts"),
            "evidence_counts": fusion.get("counts") or {},
            "evidence_priorities": pri,
            "dispatchable": int(pri.get("P1", 0)) + int(pri.get("P2", 0)),
            "min_area_actual_ha": r.get("min_area_actual_ha"),
            "coverage": r.get("coverage") or {},
        })
    layer_counts: dict[str, dict] = {}
    ev_counts = {"A": 0, "B": 0, "C": 0, "D": 0}
    ev_pri = {"P1": 0, "P2": 0, "P3": 0, "Q": 0}
    for f in features:
        p = f["properties"]
        layer = p.get("layer") or "unclassified"
        cell = layer_counts.setdefault(layer, {"count": 0, "area_ha": 0.0})
        cell["count"] += 1
        cell["area_ha"] += float(p.get("area_ha") or 0)
        if p.get("evidence_tier") in ev_counts:
            ev_counts[p["evidence_tier"]] += 1
        if p.get("evidence_priority") in ev_pri:
            ev_pri[p["evidence_priority"]] += 1
    for cell in layer_counts.values():
        cell["area_ha"] = round(cell["area_ha"], 2)
    mine = layer_counts.get("mine_candidate") or {"count": 0, "area_ha": 0.0}
    fm = layer_counts.get("farmland_management") or {"count": 0, "area_ha": 0.0}
    ob = layer_counts.get("other_bare") or {"count": 0, "area_ha": 0.0}
    un = layer_counts.get("uncertain") or {"count": 0, "area_ha": 0.0}
    total_area = round(sum(float(f["properties"].get("area_ha") or 0) for f in features), 2)
    dispatchable = ev_pri["P1"] + ev_pri["P2"]
    scenes = max((int(a.get("target_scenes") or 0) for a in aois), default=0)
    upper = [str(a.get("name")) for a in aois if a.get("h_at_upper_bound")]
    h_bits = "、".join(f"{a.get('name')} h={float(a.get('h')):.2f}"
                       for a in aois if a.get("h") is not None)
    if full_ready:
        title = "2025 全年采矿活动遥感分析 · v2.1（现行方法）"
        method = {
            "name": "季节基线 + CUSUM + 夏季物候/地类分层 + 七族证据融合（v2.1）",
            "steps": [
                "1) 以 2022-01-01—2024-12-31 可见观测构造逐像元季节基线（趋势 + 年周期项）",
                "2) 先扣季节预测再标准化：z=(残差−基线残差中位数)/max(1.4826·MAD, s_min)",
                f"3) 逐像元 CUSUM（k={float((summary.get('parameters') or {}).get('k') or 0.5):.2f}），"
                f"h 用基线残差分位标定（{h_bits or '各样区分别标定'}）"
                + (f"；{'、'.join(upper)} 的 h 触上限 20.0" if upper else ""),
                "4) 20 m 网格聚类，最小面积 0.5 ha（13 px）；对象级统计 ΔBSI、报警窗口、最大 CUSUM、有效观测比例",
                "5) 夏季物候（6—8 月 NDVI/BSI/裸土占比）：夏季返绿按物候或农事解释，不再直接当采矿",
                "6) ESA WorldCover 2021 地类先验：耕地且夏季返绿→farmland_management；"
                "耕地内夏季裸但持续性未确认→uncertain；非耕地返绿→other_bare；其余→mine_candidate",
                "7) 持续裸土补全：基线≥2 年夏季裸 + 目标年仍裸 + 距已知矿区≤3 km；规则版，仅用于已知矿区周边",
                "8) 证据融合（config_yantai_evidence.yaml v1.0）：七族证据评 A/B/C/D 与 P1/P2/P3/Q；"
                "缺许可台账、高分结构证据、现场核查时最高只能到 C 级",
            ],
            "formula": [
                "x(t)=a+b·t+Σ[c_k·sin(2πkt)+d_k·cos(2πkt)]+ε(t)",
                "z(t)=[x(t)−x̂(t)−median(ε_base)]/max(1.4826·MAD(ε_base), s_min)",
                "G(t)=max(0, G(t−1)+z_direction(t)−k)",
            ],
            "note": "面积与阈值按 20 m 网格换算；h 仍按样区标定，跨区使用需重新标定。"
                    "证据等级表示证据完备度，不是概率；缺失族按 0 计分，只表示证据不足。",
        }
        caveats = [
            f"候选是地表变化线索，不是非法采矿认定，也不是事件数：{len(features)} 个图斑不等于 {len(features)} 起事件；"
            "证据等级 A/B/C/D 是证据完备度，不是概率。",
            f"候选面积 {total_area:.2f} ha 中，矿区候选 {mine['count']} 个 / {mine['area_ha']:.2f} ha，"
            f"农田管理 {fm['count']} 个 / {fm['area_ha']:.2f} ha，其他裸地 {ob['count']} 个 / {ob['area_ha']:.2f} ha，"
            f"不确定 {un['count']} 个 / {un['area_ha']:.2f} ha；这些是候选面积，不是违法面积，"
            "不能与 P07 的 24.0 ha 相加。",
            f"可派单 P1+P2 = {dispatchable} 个不是统计故障：2025 年只有单源光学，"
            "缺许可台账、高分结构证据和现场核查，最高只能到 C 级。",
            "两个样区共用同一组 45 景目标影像，不是 90 景独立观测；差异主要来自样区位置。",
            ("A_control 的 h 标定触上限 20.0，阈值敏感性见样区表；" if upper else "")
            + "F2（独立精度验证）未达成，不计算 precision / recall。",
        ]
        hp_note = (f"旧口径高优先级（ΔBSI≥0.10）{high['count']} 个 / {high['area_ha']:.2f} ha，"
                   f"只作与原版对照，不用于派单；本轮证据派单 P1+P2 = {dispatchable} 个。")
    else:
        title = "2025 全年采矿活动遥感分析 · 原版（v2 结果缺失）"
        method = {
            "name": "基线中位数 / MAD 标准化 + CUSUM 持续超阈（原版）",
            "steps": [
                "1) 以 2022-01-01—2024-12-31 全部可见观测构造逐像元基线",
                "2) 用基线中位数与 MAD 把当期指数标准化为 z（原版未扣季节预测）",
                "3) 按方向累计 CUSUM，连续超阈才保留，降低单景噪声",
                "4) 20 m 网格聚类，≥0.5 ha 才输出对象",
                "5) 对象级统计面积、ΔBSI、报警起止、最大 CUSUM、有效观测比例",
            ],
            "formula": [
                "x(t)=a+b·t+Σ[c_k·sin(2πkt)+d_k·cos(2πkt)]+ε(t)",
                "z(t)=[x(t)−x̂(t)−median(ε_base)]/max(1.4826·MAD(ε_base), s_min)",
                "G(t)=max(0, G(t−1)+z_direction(t)−k)",
            ],
            "note": "原版 z 未扣季节预测，阈值也未做端到端校准；本板块用于定位和复核，不作为精度结论。",
        }
        caveats = [
            "v2 全年结果缺失，当前显示原版；不得用这组结果做验收或对外承诺。",
            "候选是地表变化线索，不是非法采矿认定，也不是事件数。",
            "两个样区各 45 景来自同一组目标影像，不是 90 景独立观测。",
            "没有 2025 年独立高分参考，F2 未达成，不计算 precision / recall。",
        ]
        hp_note = (f"原版口径高优先级 {high['count']} 个 / {high['area_ha']:.2f} ha，"
                   "含 CUSUM 累计报警与邻近已知点规则，只作参考。")
    return {
        "status": "ok",
        "title": title,
        "generated_at": summary.get("generated_at"),
        "level": summary.get("level", "F1"),
        "level_note": "F1 是项目阶段层级（方法可运行），不是 F1 分数；F2（独立验证）未达成。",
        "scope": summary.get("scope"),
        "parameters": summary.get("parameters"),
        "candidate_count": len(features),
        "candidate_area_ha": total_area,
        "mine_candidate_count": mine["count"],
        "mine_candidate_area_ha": mine["area_ha"],
        "layer_counts": layer_counts,
        "evidence_counts": ev_counts,
        "evidence_priorities": ev_pri,
        "dispatchable_count": dispatchable,
        "persistent_bare_count": sum(1 for f in features
                                     if f["properties"].get("persistent_bare")),
        "high_priority_count": high["count"],
        "high_priority_area_ha": high["area_ha"],
        "high_priority_note": hp_note,
        "scene_count": scenes,
        "scene_note": "两个样区各 45 景，但共用同一组 2025 目标影像；不能按 90 景独立观测计算。",
        "aois": per_aoi,
        "candidates": {"type": "FeatureCollection", "features": features},
        "method": method,
        "caveats": caveats,
        "fixes_url": "/api/yantai/assessment",
    }


@router.get("/analysis2025")
def analysis2025():
    return _analysis2025()


def _climate_reason(p: dict) -> list[dict]:
    """把气候增强字段翻译成页面可核对的短句。"""
    items: list[dict] = []
    raw = p.get("climate_delta_bsi_raw")
    adj = p.get("climate_delta_bsi")
    shift = p.get("climate_weather_shift_bsi")
    if raw is not None and adj is not None:
        items.append({"label": "ΔBSI 天气校正",
                      "value": f"{float(raw):+.3f} → {float(adj):+.3f}"
                               f"（扣除天气偏移 {float(shift or 0):+.3f}）"})
    elif p.get("persistent_bare"):
        items.append({"label": "ΔBSI 天气校正",
                      "value": "持续裸土候选无告警日，改用目标年夏季聚合观测"})
    cloud = p.get("climate_cloud_frac")
    snow = p.get("climate_snow_frac")
    rain = p.get("climate_rain_7d_mm")
    suit = p.get("climate_optical_suitability")
    items.append({"label": "观测条件",
                  "value": f"云 {float(cloud or 0):.0%} · 雪 {float(snow or 0):.0%} · "
                           f"近 7 日雨 {float(rain or 0):.1f} mm · 光学适用性 {float(suit or 0):.2f}"})
    level = p.get("climate_observation_level") or "—"
    power = p.get("climate_detection_power")
    samples = p.get("climate_observation_samples")
    basis = ("目标年夏季聚合" if p.get("climate_observation_basis") == "target_year_summer_aggregate"
             else "告警日场景")
    items.append({"label": "探测能力",
                  "value": f"{level}（power {float(power or 0):.2f}，{basis}，"
                           f"{samples if samples is not None else '—'} 次可用观测）"})
    explanations = p.get("climate_explanations") or []
    if explanations:
        items.append({"label": "天气解释",
                      "value": "；".join(str(x.get("text")) for x in explanations[:3])})
    conf = p.get("climate_confounder_combined")
    if conf is not None and float(conf) >= 0.25:
        items.append({"label": "天气混淆",
                      "value": f"综合强度 {float(conf):.2f}（雨/雪/云影/土壤湿度）"})
    flags = p.get("climate_flags") or []
    if flags:
        items.append({"label": "标记", "value": "、".join(str(x) for x in flags)})
    items.append({"label": "排序分",
                  "value": f"证据 {p.get('evidence_tier') or '—'}/{p.get('evidence_priority') or 'Q'} · "
                           f"校正前 {float(p.get('climate_pre_score') or 0):.2f} → "
                           f"校正后 {float(p.get('climate_adjusted_score') or 0):.2f}"
                           f"（排序分，不是概率）"})
    return items


def _climate() -> dict:
    summary = _read_json(CLIMATE_SUMMARY, {})
    aois = summary.get("aois") or {}
    if not aois:
        return {"status": "missing",
                "note": "气候增强结果不存在；先运行 scripts/yantai_climate_pipeline.py --stage all。"}
    types = _read_json(CLIMATE_TYPES, {})
    tier_order = {"A": 0, "B": 1, "C": 2, "D": 3}
    features: list[dict] = []
    per_aoi: list[dict] = []
    models: list[dict] = []
    for name, info in aois.items():
        gj = _read_json(CLIMATE_DIR / name / "candidates_climate.geojson", {"features": []})
        for f in gj.get("features", []):
            props = dict(f.get("properties") or {})
            geom = f.get("geometry")
            try:
                geom = transform_geom("EPSG:32651", "EPSG:4326", geom)
            except Exception:  # noqa: BLE001
                pass
            props["aoi"] = name
            props["aoi_label"] = info.get("label")
            props["climate_tier_label"] = CLIMATE_TIER_LABELS.get(props.get("climate_tier"), "—")
            props["reason"] = _climate_reason(props)
            features.append({"type": "Feature", "geometry": geom, "properties": props})
        obs = info.get("observation") or {}
        det = obs.get("detection") or {}
        ev = info.get("evaluation") or {}
        nc = ev.get("negative_control") or {}
        known = ev.get("known_sites") or {}
        per_aoi.append({
            "name": name,
            "label": info.get("label"),
            "type": info.get("type"),
            "bbox": info.get("bbox"),
            "n_scenes": info.get("n_scenes"),
            "n_candidates": info.get("n_candidates"),
            "model": info.get("model") or {},
            "observation": {
                "n_scenes": obs.get("n_scenes"),
                "n_usable": obs.get("n_usable"),
                "max_gap_days": obs.get("max_gap_days"),
                "level": det.get("level"),
                "power": det.get("power"),
                "required": det.get("required"),
            },
            "target_weather": info.get("target_weather") or {},
            "known_sites": known,
            "negative_control": nc,
            "rain_correlation": ev.get("rain_correlation") or {},
            "score_distribution": ev.get("score_distribution") or {},
        })
        for index_name, model in (info.get("model") or {}).items():
            models.append({
                "aoi": name,
                "aoi_label": info.get("label"),
                "index": index_name,
                "n": model.get("n"),
                "applied": bool(model.get("applied")),
                "improvement_pct": model.get("improvement_pct"),
                "harmonic_r2": model.get("harmonic_r2"),
                "full_r2": model.get("full_r2"),
                "reason": model.get("reason"),
            })
    features.sort(key=lambda f: (tier_order.get(f["properties"].get("climate_tier"), 9),
                                 -float(f["properties"].get("climate_adjusted_score") or 0),
                                 -float(f["properties"].get("area_ha") or 0)))
    threshold = 25.0
    for info in per_aoi:
        threshold = float((info.get("rain_correlation") or {}).get("threshold") or threshold)
    total_area = round(sum(float(f["properties"].get("area_ha") or 0) for f in features), 2)
    above = sum(1 for f in features
                if float(f["properties"].get("climate_adjusted_score") or 0) >= threshold)
    weather = sum(1 for f in features
                  if "weather_explained" in (f["properties"].get("climate_flags") or []))
    blind = sum(1 for f in features
                if (f["properties"].get("climate_observation_level") or "adequate") != "adequate")
    enabled = [m for m in models if m["applied"]]
    no_model = sorted({i["name"] for i in per_aoi
                       if not any(m["applied"] for m in models if m["aoi"] == i["name"])})
    caveats = [
        summary.get("disclaimer") or "排序分不是概率，不构成精度或命中率。",
        f"候选面积 {total_area:.2f} ha 是变化像元聚类面积，不是违法面积；候选不是事件数。",
        f"校正后 ≥{threshold:.0f} 分 {above} 个、天气降级 {weather} 个、观测不足 {blind} 个；"
        "这些是排序与降级计数，不是 TP/FP。",
    ]
    if no_model:
        caveats.append(f"{'、'.join(no_model)} 的天气项未通过 LOO-CV，保留原始观测；"
                       "这是数据诚信回退，不是链路故障。")
    if any(i["name"] == "A_control" for i in per_aoi):
        caveats.append("A_control 是无矿农田负对照，只用于观察降级；其候选不能当作 FP。")
    return {
        "status": "ok",
        "title": "烟台 2025 气候增强分析 · 云 / 雨 / 雪",
        "generated_at": summary.get("generated_at"),
        "target_year": summary.get("target_year"),
        "disclaimer": summary.get("disclaimer"),
        "data_sources": summary.get("data_sources") or {},
        "candidate_count": len(features),
        "candidate_area_ha": total_area,
        "threshold": threshold,
        "above_threshold": above,
        "weather_explained": weather,
        "observation_blind": blind,
        "model_enabled": len(enabled),
        "model_total": len(models),
        "aois": per_aoi,
        "models": models,
        "types": types,
        "candidates": {"type": "FeatureCollection", "features": features},
        "caveats": caveats,
        "report_url": "/api/yantai/climate/report",
    }


@router.get("/climate")
def climate():
    return _climate()


@router.get("/climate/report")
def climate_report():
    if not CLIMATE_REPORT.exists():
        raise HTTPException(404, "气候增强报告尚未生成")
    return FileResponse(CLIMATE_REPORT, media_type="text/markdown; charset=utf-8",
                        headers={"Cache-Control": "private, max-age=60"})


@router.get("/assessment/report")
def assessment_report():
    path = ASSESS_REPORT if ASSESS_REPORT.exists() else ASSESS_TEST_REPORT
    if not path.exists():
        raise HTTPException(404, "v2 报告尚未生成")
    return FileResponse(path, media_type="text/markdown; charset=utf-8",
                        headers={"Cache-Control": "private, max-age=60"})


@router.get("/assessment/model-card")
def assessment_model_card():
    if not ASSESS_MODEL_CARD.exists():
        raise HTTPException(404, "v2 模型卡尚未生成；原版模型卡口径不同，不在此提供")
    return FileResponse(ASSESS_MODEL_CARD, media_type="text/markdown; charset=utf-8",
                        headers={"Cache-Control": "private, max-age=60"})


@router.get("/resources")
def resources():
    return {"as_of": "2026-11-15", "items": _load_resources(),
            "data_status": "OSM 公开采石场 + 遥感识别点，位置示意，待核"}


@router.get("/rivers")
def rivers():
    return {"as_of": "2026-11-15", "items": _load_rivers(),
            "data_status": "OSM 河段中心线，非法定管理范围，待水利确认"}


@router.get("/events")
def events(region: str = Query(default="yantai"),
           priority: str | None = Query(default=None),
           domain: str | None = Query(default=None),
           status: str | None = Query(default=None),
           verification_tier: str | None = Query(default=None),
           year: int | None = Query(default=None, ge=2000, le=2100),
           run: str | None = Query(default=None, max_length=64),
           include_geometry: bool = Query(default=False),
           bbox: str | None = Query(default=None, max_length=80),
           limit: int | None = Query(default=None, ge=1, le=5000),
           offset: int = Query(default=0, ge=0)):
    region = (region or "yantai").strip().lower()
    if region not in (*REGIONS, "all"):
        raise HTTPException(400, "region 只能是 yantai、hengzhou 或 all")
    if run and run not in ("all", "base") and not multisource.RUN_ID_RE.fullmatch(run):
        raise HTTPException(400, "run 只能是 all、base 或合法 run_id")
    if verification_tier and verification_tier not in VERIFICATION_TIERS:
        raise HTTPException(400, "verification_tier 只能是 "
                                 + "/".join(VERIFICATION_TIERS))
    box = _parse_bbox(bbox)
    cache_key = None
    core = None
    if not include_geometry:
        # 缓存“过滤后完整列表”，分页只切内存；键含版本号，写库后自动失效。
        raw = json.dumps([region, priority, domain, status, verification_tier,
                          year, run, bbox], ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
        cache_key = f"yantai:events:{digest}:v{_events_version()}"
        core = cache.get_json(cache_key)
    if core is None:
        items = _events(region, run, include_geometry=include_geometry)
        if verification_tier:
            items = [e for e in items if e.get("verification_tier") == verification_tier]
        if year:
            items = [e for e in items if year in _event_years(e)]
        if priority:
            items = [e for e in items if e.get("priority") == priority]
        if domain:
            items = [e for e in items if e.get("domain") == domain]
        if status:
            items = [e for e in items if e.get("activity_status") == status]
        if box:
            items = [e for e in items if _event_hits_bbox(e, box)]
        items.sort(key=_queue_sort_key)
        source = {
            "yantai": "烟台试点事件台账（人工研判 + 影像证据）",
            "hengzhou": "横州郁江样区基准事件（公开元数据 + 基准多边形）",
            "all": "烟台试点 + 横州郁江样区事件台账",
        }[region]
        run_id = run if run and run not in ("all", "base") else {
            "yantai": "yt-events-2026-11-15",
            "hengzhou": "hz-events-2026-11-15",
            "all": "yt+hz-events-2026-11-15",
        }[region]
        derived_as_of = (max([str(e.get("observed_at") or "") for e in items])
                         if items else "2026-11-15")
        contract = {
            "as_of": "2026-11-15" if not run else derived_as_of,
            "region": region,
            "source_age_hours": None,
            "analysis_run_id": run_id,
            "run_id": run_id,
            "run_filter": run,
            "include_geometry": include_geometry,
            "bbox": box,
            "model_version": ("yantai-evidence-v2-multisource"
                              if run and run.startswith("multisource-")
                              else ("yantai-evidence-v1" if region == "yantai" else "benchmark-v1")),
            "source": source,
            "event_store": "warning_events",
            "quality": {"status": "curated" if region == "yantai" else "benchmark",
                        "label_quality": "rule_score_uncalibrated"},
            "limitations": ["事件证据完备度不等同违法认定", "规则证据分未校准" if region == "yantai" else "横州未做本地变化检测"],
        }
        core = {"items": items, "counts": _counts(items), "contract": contract}
        if cache_key:
            cache.set_json(cache_key, core, 300)
    items = core["items"]
    contract = core["contract"]
    total = len(items)
    page = items[offset:offset + limit] if limit else items[offset:]
    return {
        **contract,
        "data_contract": contract,
        "items": page,
        "counts": core["counts"],
        "total": total,
        "count": total,
        "offset": offset,
        "limit": limit,
        "page_count": ((total + limit - 1) // limit) if limit else 1,
    }


AOI_BBOX = {
    "p07": P07_BBOX,
    "p01": [120.07, 37.41, 120.12, 37.45],
    "dagujia": [121.108, 37.086, 121.192, 37.154],
}


def _aoi_for_point(lon: float, lat: float) -> str | None:
    for aoi, bbox in AOI_BBOX.items():
        if bbox[0] <= lon <= bbox[2] and bbox[1] <= lat <= bbox[3]:
            return aoi
    return None


def _event_terrain_fields(event: dict) -> dict:
    """事件的空间归属、地形清单与米制重算面积；缺数据时显式降级。"""
    center = event.get("center_lonlat")
    aoi = None
    if center and len(center) == 2:
        aoi = _aoi_for_point(center[0], center[1])
    brief = _terrain_brief(aoi) if aoi else None
    out = {
        "aoi_id": aoi,
        "terrain_manifest_url": brief["manifest_url"] if brief else None,
        "fallback_mode": None if brief else "neutral_terrain",
        "data_state": "ok" if brief else "missing_imagery",
        "terrain_brief": brief,
    }
    geom = event.get("geometry")
    if geom:
        try:
            utm_geom = transform_geom("EPSG:4326", "EPSG:32651", geom)
            out["geometry_utm"] = utm_geom
            out["area_ha_original"] = event.get("area_ha")
            out["area_ha"] = round(shape(utm_geom).area / 10000.0, 4)
        except Exception:  # noqa: BLE001
            out["geometry_utm"] = None
    return out


@router.get("/events/{event_id}")
def event_detail(event_id: str, request: Request):
    user = case_api.optional_user(request)
    for item in _events("all"):
        if item["id"] == event_id:
            detail = dict(item)
            detail.update(_event_terrain_fields(detail))
            case = warning_store.get_case_by_warning_event(event_id)
            if case and user:
                try:
                    case_api.store.get_case(case["id"], user)
                except (LookupError, PermissionError):
                    case = {"id": case["id"], "case_no": case["case_no"], "status": case["status"], "restricted": True}
            elif case:
                case = {"id": case["id"], "case_no": case["case_no"], "status": case["status"], "restricted": True}
            detail["case_ref"] = case
            detail["feedback"] = warning_store.list_review_feedback(event_id=event_id, limit=5) if user else []
            if user:
                detail["review_history"] = warning_store.list_warning_reviews(event_id)
                detail["latest_assist"] = warning_store.get_event_assist(event_id)
            detail["evidence_sources"] = _family_sources(detail)
            detail["data_contract"] = {
                "as_of": detail.get("observed_at"),
                "run_id": detail.get("run_id"),
                "model_version": "yantai-evidence-v2-multisource"
                                 if detail.get("source_type") == "yantai_multisource"
                                 else "yantai-evidence-v1",
                "platforms": detail.get("data_platforms") or ["local"],
                "limitations": [
                    "排序分不是违法概率；合规状态在许可资料未取得时保持暂不评估。",
                    "高分切片只用于目视复核，图角日期/传感器/分辨率不得裁剪。",
                    "InSAR 为单轨 LOS 位移，非垂直沉降，不能单独证明地下开采。",
                ],
            }
            return detail
    raise HTTPException(404, "事件不存在")


def _assist_rate_limit(user: dict) -> tuple[str, int]:
    """独立限流桶：每用户 6 次/分钟、全局 20 次/分钟（可配置）。"""
    per_user = max(1, int(os.getenv("POLICE_RATE_ASSIST_PER_USER_PER_MIN", "6")))
    global_limit = max(1, int(os.getenv("POLICE_RATE_ASSIST_GLOBAL_PER_MIN", "20")))
    who = str(user.get("id") or user.get("username") or "unknown")
    if cache.incr(f"rate:assist:user:{who}", 60) > per_user:
        return "per_user", 60
    if cache.incr("rate:assist:global", 60) > global_limit:
        return "global", 60
    return "", 0


def _assist_budget_ok() -> tuple[bool, int, int]:
    """按 UTC 自然日计数的调用预算；超限熔断，人工流程不受影响。"""
    limit = max(1, int(os.getenv("POLICE_ASSIST_DAILY_BUDGET", "200")))
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    key = f"assist:budget:{day}"
    used = cache.get_int(key, 0)
    if used >= limit:
        return False, used, limit
    cache.set_int(key, used + 1, ttl=90000)
    return True, used + 1, limit


def assist_budget_snapshot() -> dict:
    """只读预算快照，不递增计数；供健康页与系统说明展示。"""
    limit = max(1, int(os.getenv("POLICE_ASSIST_DAILY_BUDGET", "200")))
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    used = cache.get_int(f"assist:budget:{day}", 0)
    return {"used": used, "limit": limit, "remaining": max(0, limit - used), "day_utc": day}


@router.post("/events/{event_id}/assist")
async def assist_event(event_id: str, request: Request):
    from app import agent_api, agent_runtime, event_assist

    user = case_api.current_user(request)
    if user.get("role") not in _ASSIST_ROLES:
        obslog.emit("event_assist_blocked", event_id=event_id, role=user.get("role"),
                    blocked_reason="role_denied")
        raise HTTPException(403, "当前角色无辅助判读权限")
    bucket, retry = _assist_rate_limit(user)
    if bucket:
        obslog.emit("event_assist_blocked", event_id=event_id, role=user.get("role"),
                    blocked_reason=f"rate_{bucket}")
        raise HTTPException(429, "辅助判读请求过于频繁，请稍后再试",
                            headers={"Retry-After": str(retry)})
    events = await run_in_threadpool(_events, _region_of(event_id))
    event = next((e for e in events if e["id"] == event_id), None)
    if event is None:
        raise HTTPException(404, "事件不存在或不在当前可研判批次")
    source_run_id = str(event.get("run_id") or "")
    lock_name = f"assist:{event_id}:{source_run_id}"
    token = cache.acquire_lock(lock_name, ttl=int(agent_runtime.outer_chat_timeout_s()) + 30)
    if not token:
        obslog.emit("event_assist_blocked", event_id=event_id, source_run_id=source_run_id,
                    role=user.get("role"), blocked_reason="inflight")
        raise HTTPException(429, "该事件正在生成辅助判读，请勿重复提交")
    started = time.monotonic()
    try:
        allowed, used, limit = _assist_budget_ok()
        if not allowed:
            obslog.emit("event_assist_blocked", event_id=event_id, source_run_id=source_run_id,
                        role=user.get("role"), blocked_reason="daily_budget")
            raise HTTPException(
                429, f"今日辅助判读预算已用完（{used}/{limit}），人工研判与复核照常可用")
        # inputs/studio 契约只传 query，因此对象标识也须进入实际送云的提问。
        message = (f"请辅助判读事件 {event_id} 的遥感变化。先读取本事件及其分析批次，再检查干扰类型、"
                   "已有反证、相似人工反馈及缺失材料，给出下一步核对建议。缺观测时停止推断。")
        result = await agent_api.chat(agent_api.ChatIn(event_id=event_id, message=message), user)
        brief = event_assist.make_brief(event, result)
        brief["latency_ms"] = int((time.monotonic() - started) * 1000)
        if not brief["agent_run_id"]:
            raise HTTPException(503, "运行审计未保存，无法生成可引用的判读卡")
        await run_in_threadpool(warning_store.save_event_assist, brief)
        obslog.emit("event_assist", agent_run_id=brief["agent_run_id"], event_id=event_id,
                    source_run_id=brief["source_run_id"], execution_env=brief["execution_env"],
                    gate=brief["gate"], latency_ms=brief["latency_ms"],
                    role=user.get("role"), tool_count=len(brief.get("tools") or []))
        return brief
    finally:
        cache.release_lock(lock_name, token)


@router.get("/events/{event_id}/assists/{run_id}")
def saved_assist(event_id: str, run_id: str, request: Request):
    case_api.current_user(request)
    brief = warning_store.get_event_assist(event_id, run_id)
    if brief is None:
        raise HTTPException(404, "未找到该事件的判读记录")
    return brief


@router.get("/regions")
def regions():
    items = _regions()
    return {
        "as_of": "2026-11-15",
        "items": items,
        "note": "只列出本地同时具备同范围基线/当前影像的样区；没有影像对的地区不生成变化图。",
        "data_status": "本地 Sentinel-2 L2A 双时相试点数据",
    }


@router.post("/events/{event_id}/review")
def review(event_id: str, body: ReviewIn, request: Request):
    event = next((e for e in _events("all") if e["id"] == event_id), None)
    if not event:
        raise HTTPException(404, "事件不存在")
    from app import review_planner

    current_digest = review_planner.stable_digest({
        key: event.get(key) for key in
        ("id", "run_id", "observed_at", "window", "observation_status",
         "activity_status", "compliance_status", "change_state", "area_ha",
         "center_lonlat", "bbox", "quality")
    })
    if body.snapshot_digest and body.snapshot_digest != current_digest:
        raise HTTPException(409, "事件快照已变化，请刷新后重新研判")
    user = case_api.current_user(request)
    try:
        entry = warning_store.record_warning_review(
            user, event_id, body.decision, body.note, body.basis,
            idempotency_key=body.idempotency_key,
            snapshot_digest=body.snapshot_digest or current_digest,
            expected_version=body.expected_version,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "review": entry, "snapshot_digest": current_digest,
            "event": event_detail(event_id, request)}


@router.get("/events/{event_id}/case")
def event_case(event_id: str, request: Request):
    """预警事件关联的案件摘要；详情仍按案件工作台权限查看。"""
    if not any(e["id"] == event_id for e in _events("all")):
        raise HTTPException(404, "事件不存在")
    user = case_api.optional_user(request)
    case = warning_store.get_case_by_warning_event(event_id)
    if case:
        allowed = False
        if user:
            try:
                case_api.store.get_case(case["id"], user)
                allowed = True
            except (LookupError, PermissionError):
                allowed = False
        if not allowed:
            case = {"id": case["id"], "case_no": case["case_no"], "status": case["status"], "restricted": True}
    return {
        "event_id": event_id,
        "has_case": bool(case),
        "case": case,
        "note": "一个预警事件最多关联一个主案件；摘要只显示编号、状态和计数，详情需在工作台按权限查看。",
    }


@router.post("/events/{event_id}/case-draft")
def event_case_draft(event_id: str, body: CaseDraftIn, request: Request):
    """创建案件草稿：只建案并冻结事件快照，不派单、不写证据。"""
    if not any(e["id"] == event_id for e in _events("all")):
        raise HTTPException(404, "事件不存在")
    user = case_api.current_user(request)
    try:
        case = warning_store.create_case_from_warning_event(
            user,
            event_id,
            assignee_id=body.assignee_id,
            due_at=body.due_at,
            title=body.title,
            summary=body.summary,
            draft=True,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "case": case, "note": "案件草稿已创建；派单与证据上传需在工作台执行。"}


@router.get("/events/{event_id}/timeline")
def event_timeline(event_id: str, request: Request):
    user = case_api.optional_user(request)
    try:
        return warning_store.event_timeline(event_id, user)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/events/{event_id}/feedback")
def event_feedback(event_id: str, request: Request):
    case_api.current_user(request)
    try:
        warning_store.get_warning_event(event_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {
        "event_id": event_id,
        "items": warning_store.list_review_feedback(event_id=event_id),
        "stats": warning_store.feedback_stats(),
        "note": "反馈只来自人工复核；进入反证库或评测集前仍需人工策展。",
    }


@router.post("/events/{event_id}/feedback")
def write_event_feedback(event_id: str, body: FeedbackIn, request: Request):
    user = case_api.current_user(request)
    try:
        item = warning_store.record_review_feedback(
            user,
            body.verdict,
            body.reason_code,
            event_id=event_id,
            case_id=body.case_id,
            note=body.note,
            kb_candidate=body.kb_candidate,
            assist_run_id=body.assist_run_id,
            assessment=body.assessment,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "feedback": item}


@router.post("/feedback/{feedback_id}/curate")
def curate_feedback(feedback_id: str, body: "CurateIn", request: Request):
    user = case_api.current_user(request)
    try:
        item = warning_store.curate_feedback_to_memory(
            feedback_id,
            user,
            title=body.title,
            exclusion_rule=body.exclusion_rule,
            features=body.features,
            version=body.version,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "ok": True,
        "memory": item,
        "note": "已晋升为可检索记忆；不训练模型权重，可按版本回滚。",
    }


@router.post("/learning/memory/{version}/deactivate")
def deactivate_memory_version(version: str, request: Request):
    """按版本整批停用策展记忆；历史判读卡中的冻结引用保持不变。"""
    user = case_api.current_user(request)
    if user.get("role") not in ("admin", "reviewer"):
        raise HTTPException(403, "只有审核员/管理员可以停用记忆版本")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", version):
        raise HTTPException(400, "记忆版本号格式不合法")
    count = warning_store.deactivate_memory_version(version)
    obslog.emit("memory_version_deactivated", version=version, role=user.get("role"))
    return {"ok": True, "version": version, "deactivated": count}


@router.get("/learning/feedback-export")
def feedback_export(request: Request, since: str | None = Query(default=None, max_length=40),
                    until: str | None = Query(default=None, max_length=40),
                    limit: int = Query(default=500, ge=1, le=2000)):
    """导出本周需纠正/无法判定反馈摘要，供业务复盘；不含个人信息。"""
    user = case_api.current_user(request)
    if user.get("role") not in ("admin", "reviewer"):
        raise HTTPException(403, "只有审核员/管理员可以导出反馈清单")
    items = warning_store.export_review_feedback(since=since, until=until, limit=limit)
    return {
        "items": items,
        "count": len(items),
        "note": "仅含脱敏事件号、分析批次、原因码与复核说明；不含复核人姓名与附件。",
    }


@router.get("/learning/metrics")
def learning_metrics(request: Request):
    case_api.current_user(request)
    return warning_store.learning_metrics()


@router.get("/learning/runtime-stats")
def learning_runtime_stats(request: Request, days: int = Query(default=7, ge=1, le=30)):
    """近 N 天智能体运行统计（需登录）；只读聚合，不含提问正文。"""
    case_api.current_user(request)
    return warning_store.runtime_stats(days=days)


@router.get("/labels")
def labels():
    """高分复核样本统计（只返回聚合，不回显 reviewer 姓名）。"""
    raw = warning_store.load_verified_labels()
    return {
        "status": raw.get("status"),
        "total": raw.get("total"),
        "by_label": raw.get("by_label"),
        "by_truth_source": raw.get("by_truth_source"),
        "note": raw.get("note"),
    }


@router.post("/check")
def check(request: Request):
    user = case_api.current_user(request)
    case_api._require_role(user, "admin", "commander", "reviewer")
    with _LOCK:
        state = _check_state()
        fingerprint = _fingerprint()
        changed = bool(state.get("data_fingerprint") and state["data_fingerprint"] != fingerprint)
        state["checked_at"] = _now()
        state["check_count"] += 1
        state["data_fingerprint"] = fingerprint
        _write_json(CHECK_PATH, state)
    return {
        "ok": True,
        "checked_at": state["checked_at"],
        "check_count": state["check_count"],
        "new_events": 0,
        "data_changed": changed,
        "checked_by": (user or {}).get("username") or "未登录检查",
        "note": "已检查本地试点文件；未接入实时卫星目录，不把“检查完成”写成“无异常”。",
        "coverage": _coverage(_events()),
    }


_ASSETS = {
    "p07_before.png": P07_DIR / "before.png",
    "p07_after.png": P07_DIR / "after.png",
    "p07_overlay.png": P07_DIR / "overlay.png",
    "p07_diff.png": P07_DIR / "diff_bsi.png",
    "p07_cluster.png": P07_DIR / "result_top_cluster.png",
}


@router.get("/asset/{name}")
def asset(name: str):
    path = _ASSETS.get(name)
    if not path or not path.exists():
        raise HTTPException(404, "影像不存在")
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "private, max-age=3600"})


VERIFIED_EVIDENCE_DIR = config.DATA / "yantai_verified_2025_2026"
_EVIDENCE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$")


@router.get("/evidence/{event_id}")
def evidence_pack(event_id: str):
    if not _EVIDENCE_NAME_RE.fullmatch(event_id):
        raise HTTPException(404, "证据包不存在")
    path = VERIFIED_EVIDENCE_DIR / event_id / "evidence.json"
    if not path.is_file():
        raise HTTPException(404, "证据包不存在")
    return _read_json(path, {})


@router.get("/evidence/{event_id}/{name}")
def evidence_asset(event_id: str, name: str):
    if not (_EVIDENCE_NAME_RE.fullmatch(event_id) and _EVIDENCE_NAME_RE.fullmatch(name)):
        raise HTTPException(404, "证据文件不存在")
    path = VERIFIED_EVIDENCE_DIR / event_id / name
    if not path.is_file():
        raise HTTPException(404, "证据文件不存在")
    suffix = path.suffix.lower()
    media = {".png": "image/png", ".json": "application/json",
             ".csv": "text/csv; charset=utf-8", ".geojson": "application/geo+json",
             ".tif": "image/tiff"}.get(suffix, "application/octet-stream")
    return FileResponse(path, media_type=media,
                        headers={"Cache-Control": "private, max-age=3600"})


_REGION_ASSET_FILES = {"before.png", "after.png", "overlay.png", "diff_bsi.png"}


@router.get("/asset/{region_id}/{kind}")
def region_asset(region_id: str, kind: str):
    spec = next((s for s in _REGION_SPECS if s["id"] == region_id), None)
    if not spec or kind not in _REGION_ASSET_FILES:
        raise HTTPException(404, "影像不存在")
    path = spec["dir"] / kind
    if not path.exists():
        raise HTTPException(404, "影像不存在")
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "private, max-age=3600"})


_GSCLOUD_ASSET_KINDS = {"before_hr.png", "after_hr.png", "side_by_side.png",
                        "preannotated.png", "meta.json"}


_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_HIGHRES_RUN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_HIGHRES_DOMAINS = {"mining", "river"}
_STRENGTH_CHOICES = {0.0, 0.33, 0.67, 1.0}
_REASON_CODES = {
    "mining": {"MINE_PIT", "MINE_STOCKPILE", "MINE_ROAD_EXPAND", "MINE_REMINING"},
    "river": {"RIVER_SAND_BEACH", "RIVER_SAND_DREDGER", "RIVER_ENCROACH",
              "RIVER_WATER_POLLUTION"},
    "negative": {"AGRI_CLEARING", "GREENHOUSE", "CONSTRUCTION", "NATURAL_BARE",
                 "HYDRO_LOW_WATER", "LEGAL_DREDGING"},
}


def _highres_runs() -> list[dict]:
    from mining_watch import highres_state

    out: list[dict] = []
    if not GSCLOUD_DIR.is_dir():
        return out
    for directory in sorted(GSCLOUD_DIR.iterdir(), reverse=True):
        if not directory.is_dir():
            continue
        if not (directory / highres_state.STATE_FILE).is_file() \
                and not (directory / "patches").is_dir():
            continue
        manifest = multisource.read_json(directory / "manifest.json", {})
        state = highres_state.summary(directory)
        out.append({
            "run_id": directory.name,
            "status": manifest.get("status") or (
                "awaiting_review" if state.get("awaiting_review") else "planned"),
            "as_of": manifest.get("as_of"),
            "scenes": (manifest.get("counts") or {}).get("scenes"),
            "patches": (manifest.get("counts") or {}).get("patches"),
            "review_state": state.get("counts") or {},
            "reviewed_count": state.get("reviewed", 0),
            "total": state.get("total", 0),
            "committed_l7_version": None,
        })
    return out


def _highres_run_dir(run_id: str) -> Path:
    if not _HIGHRES_RUN_RE.fullmatch(str(run_id or "")):
        raise HTTPException(404, "高分批次不存在")
    directory = GSCLOUD_DIR / run_id
    if not directory.is_dir():
        raise HTTPException(404, "高分批次不存在")
    return directory


def _highres_meta(directory: Path, event_id: str) -> dict:
    return multisource.read_json(directory / "patches" / event_id / "meta.json", {})


def _highres_urls(run_id: str, event_id: str, meta: dict) -> dict:
    patches = meta.get("patches") or {}
    base = f"/api/yantai/asset/gscloud/{event_id}"
    urls = {"meta": f"{base}/meta.json?run_id={run_id}"}
    if (patches.get("before") or {}).get("png"):
        urls["before_hr"] = f"{base}/before_hr.png?run_id={run_id}"
    if (patches.get("after") or {}).get("png"):
        urls["after_hr"] = f"{base}/after_hr.png?run_id={run_id}"
    if (patches.get("side_by_side") or {}).get("png"):
        urls["side_by_side"] = f"{base}/side_by_side.png?run_id={run_id}"
    if (patches.get("preannotated") or {}).get("png"):
        urls["preannotated"] = f"{base}/preannotated.png?run_id={run_id}"
    return urls


def _highres_item(directory: Path, event_id: str, record: dict) -> dict:
    meta = _highres_meta(directory, event_id)
    after = (meta.get("patches") or {}).get("after") or {}
    before = (meta.get("patches") or {}).get("before") or {}
    return {
        "event_id": event_id,
        "run_id": directory.name,
        "status": record.get("status") or "awaiting_review",
        "domain": record.get("domain") or meta.get("domain") or "mining",
        "center_lonlat": record.get("center_lonlat")
                         or meta.get("center_lonlat"),
        "label": record.get("label"),
        "reason_code": record.get("reason_code"),
        "sensor": record.get("sensor") or after.get("sensor"),
        "sensor_gsd_m": record.get("sensor_gsd_m", after.get("sensor_gsd_m")),
        "capture_date_before": record.get("capture_date_before")
                               or before.get("capture_date"),
        "capture_date_after": record.get("capture_date") or after.get("capture_date"),
        "f07_allowed": bool(meta.get("f07_allowed")),
        "registration": meta.get("registration") or record.get("registration"),
        "pre_annotations": meta.get("pre_annotations") or record.get("pre_annotations"),
        "urls": _highres_urls(directory.name, event_id, meta),
        "review": record,
    }


def _find_highres_run(event_id: str, run_id: str | None = None) -> tuple[Path, dict]:
    from mining_watch import highres_state

    if run_id:
        directory = _highres_run_dir(run_id)
        record = (highres_state.read(directory).get("items") or {}).get(event_id)
        if record is None:
            raise HTTPException(404, "该批次没有此事件")
        return directory, record
    for summary in _highres_runs():
        directory = GSCLOUD_DIR / summary["run_id"]
        record = (highres_state.read(directory).get("items") or {}).get(event_id)
        if record is not None:
            return directory, record
    raise HTTPException(404, "没有该事件的高分复核记录")


class HighresReviewIn(BaseModel):
    run_id: str = Field(min_length=1, max_length=80)
    status: Literal["review_draft", "reviewed"] = "reviewed"
    factors: dict[str, float | None] = Field(default_factory=dict)
    label: Literal["confirmed", "excluded", "inconclusive"] | None = None
    reason_code: str | None = Field(default=None, max_length=64)
    note: str | None = Field(default=None, max_length=2000)
    write_to_samples: bool = True
    domain: Literal["mining", "river"] | None = None


@router.get("/highres/runs")
def highres_runs(request: Request):
    case_api.current_user(request)
    items = _highres_runs()
    return {"status": "ok", "count": len(items), "items": items,
            "note": "高分批次是数据产品；只有 reviewed 项提交后才进入 L7 与评分。"}


@router.get("/highres/queue")
def highres_queue(request: Request, run_id: str | None = None,
                  domain: str | None = None,
                  status: str | None = None):
    from mining_watch import highres_state

    case_api.current_user(request)
    if domain not in (None, "mining", "river"):
        raise HTTPException(400, "domain 只能是 mining/river")
    if status not in (None, "awaiting_review", "review_draft", "reviewed",
                      "committed_l7"):
        raise HTTPException(400, "status 取值非法")
    runs = _highres_runs()
    if run_id:
        runs = [item for item in runs if item["run_id"] == run_id]
        if not runs:
            raise HTTPException(404, "高分批次不存在")
    items = []
    for summary in runs:
        directory = GSCLOUD_DIR / summary["run_id"]
        state = highres_state.read(directory)
        for event_id, record in (state.get("items") or {}).items():
            item = _highres_item(directory, event_id, record)
            if domain and item["domain"] != domain:
                continue
            if status and item["status"] != status:
                continue
            items.append(item)
    items.sort(key=lambda x: (x["status"] != "awaiting_review", x["event_id"]))
    counts: dict[str, int] = {}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {"status": "ok", "count": len(items), "counts": counts, "items": items,
            "note": "待复核仅展示、不参与评分；提交入 L7 后才进入证据融合。"}


@router.get("/highres/items/{event_id}")
def highres_item(event_id: str, request: Request, run_id: str | None = None):
    case_api.current_user(request)
    if not _EVENT_ID_RE.fullmatch(event_id or ""):
        raise HTTPException(404, "事件不存在")
    directory, record = _find_highres_run(event_id, run_id)
    payload = _highres_item(directory, event_id, record)
    related = None
    try:
        active = yantai_release.latest().get("active_run_id")
        if active:
            detail = yantai_release.get_release(active)
            event = next((e for e in (detail.get("events") or {}).get("items") or []
                          if e.get("id") == event_id), None)
            if event:
                related = {key: event.get(key) for key in
                           ("id", "domain", "area_ha", "observed_at",
                            "evidence_tier", "evidence_priority", "evidence_score",
                            "activity_status", "change_state")}
                related["multisource_note"] = (
                    "L1–L6 仅作辅助；高分因子需人工确认后提交 L7 才计分。")
    except (ValueError, LookupError):
        related = None
    payload["related"] = related
    payload["data_contract"] = {
        "open_highres": True,
        "f07_rule": "F07 仅在 sensor_gsd_m<=1.0 m 时允许填写；否则保持 null。",
        "sample_rule": "confirmed→positive、excluded→negative；inconclusive 不入训练表。",
    }
    return payload


@router.post("/highres/items/{event_id}/review")
def highres_review(event_id: str, body: HighresReviewIn, request: Request):
    from mining_watch import highres_labels, highres_state

    user = case_api.current_user(request)
    case_api._require_role(user, *_REVIEW_ROLES)
    if not _EVENT_ID_RE.fullmatch(event_id or ""):
        raise HTTPException(404, "事件不存在")
    directory = _highres_run_dir(body.run_id)
    meta = _highres_meta(directory, event_id)
    if not meta:
        raise HTTPException(404, "该批次没有此事件的高分切片")
    clean: dict[str, float] = {}
    for fid, value in (body.factors or {}).items():
        fid = str(fid).upper()
        if fid not in {"F02", "F04", "F05", "F06", "F07", "F13"}:
            raise HTTPException(400, f"不支持的因子：{fid}")
        if value is None:
            continue
        try:
            strength = float(value)
        except (TypeError, ValueError):
            raise HTTPException(400, f"{fid} 强度必须是数值或 null")
        if strength not in _STRENGTH_CHOICES:
            raise HTTPException(400, f"{fid} 强度只能是 0 / 0.33 / 0.67 / 1.0")
        if fid == "F07" and not meta.get("f07_allowed"):
            raise HTTPException(
                400, "该事件 sensor_gsd_m > 1.0 m 或未知，禁止填写 F07；请保持 null")
        clean[fid] = strength
    if body.status == "reviewed" and body.label is None:
        raise HTTPException(400, "status=reviewed 必须给出判读结论 label")
    if body.reason_code:
        allowed = (_REASON_CODES["mining"] | _REASON_CODES["river"]
                   | _REASON_CODES["negative"])
        if body.reason_code not in allowed:
            raise HTTPException(400, "reason_code 不在允许枚举内")
    domain = body.domain or meta.get("domain") or "mining"
    reviewer = user.get("display_name") or user.get("username") or "未知用户"
    record = highres_state.upsert_item(directory, event_id, {
        "domain": domain,
        "sensor": (meta.get("patches") or {}).get("after", {}).get("sensor"),
        "sensor_gsd_m": (meta.get("patches") or {}).get("after", {}).get("sensor_gsd_m"),
        "capture_date": (meta.get("patches") or {}).get("after", {}).get("capture_date"),
        "capture_date_before": (meta.get("patches") or {}).get("before", {}).get(
            "capture_date"),
        "registration": meta.get("registration"),
        "f07_allowed": bool(meta.get("f07_allowed")),
        "reviewer": reviewer,
        "reviewer_id": user.get("id"),
        "label": body.label,
        "reason_code": body.reason_code,
        "note": body.note,
        "factors_json": clean,
        "saved_at": multisource.now_iso(),
    }, status=body.status)
    samples = None
    if body.write_to_samples and body.status == "reviewed" and body.label:
        samples = highres_labels.upsert_verified_labels([{
            "event_id": event_id,
            "sensor": record.get("sensor"),
            "sensor_gsd_m": record.get("sensor_gsd_m"),
            "capture_date": record.get("capture_date"),
            "label": body.label,
            "stratum": "highres_review",
            "reason_code": body.reason_code,
            "reviewer": reviewer,
            "note": body.note,
            "domain": domain,
        }], config.DATA / "yantai_samples" / "verified_labels.csv")
    try:
        from app import case_store

        case_store.record_audit(user, "highres_review", "highres_event", event_id, {
            "run_id": body.run_id, "status": body.status, "label": body.label,
            "factors": clean, "reason_code": body.reason_code,
        })
    except Exception:  # noqa: BLE001 - 审计失败不回滚已保存判读
        pass
    return {"ok": True, "item": _highres_item(directory, event_id, record),
            "samples": samples}


@router.post("/highres/runs/{run_id}/commit", status_code=202)
def highres_commit(run_id: str, request: Request):
    user = case_api.current_user(request)
    case_api._require_role(user, *_REVIEW_ROLES)
    _highres_run_dir(run_id)
    try:
        item = yantai_layer_pipeline.start_highres_commit(run_id, actor=user)
    except yantai_layer_pipeline.PipelineError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "job": item, "data_contract": _layer_contract(
        item.get("job_id") or "highres-commit", as_of=item.get("started_at"))}


@router.get("/asset/gscloud/{event_id}/{kind}")
def gscloud_asset(event_id: str, kind: str,
                  run_id: str | None = Query(default=None)):
    """高分复核切片：严格白名单 + 目录边界校验，防路径穿越。

    查找顺序：指定 run_id → 当前激活 L7 不可变版本 → 最新平台运行 → 其他运行
    （支持 awaiting_review 阶段在线预览）。
    """
    if not _EVENT_ID_RE.fullmatch(event_id or "") or kind not in _GSCLOUD_ASSET_KINDS:
        raise HTTPException(404, "切片不存在")
    if run_id is not None and not _HIGHRES_RUN_RE.fullmatch(run_id):
        raise HTTPException(404, "切片不存在")
    bases: list[Path] = []
    if run_id:
        bases.append(GSCLOUD_DIR / run_id / "patches" / event_id)
    try:
        l7 = yantai_layers.active_entry("L7_highres_verify")
        if l7:
            bases.append(Path(l7["directory"]) / "patches" / event_id)
    except Exception:  # noqa: BLE001 - 槽位不可用不阻断平台运行回退
        pass
    latest = _latest_platform_run("gscloud")
    if latest:
        bases.append(latest / "patches" / event_id)
    if GSCLOUD_DIR.is_dir():
        for directory in sorted(GSCLOUD_DIR.iterdir(), reverse=True):
            if directory.is_dir():
                bases.append(directory / "patches" / event_id)
    seen: set[Path] = set()
    for base in bases:
        try:
            resolved_base = base.resolve()
        except OSError:
            continue
        if resolved_base in seen:
            continue
        seen.add(resolved_base)
        path = (resolved_base / kind).resolve()
        if not path.is_relative_to(resolved_base) or not path.is_file():
            continue
        media = "application/json; charset=utf-8" if kind.endswith(".json") \
            else "image/png"
        return FileResponse(path, media_type=media,
                            headers={"Cache-Control": "private, max-age=600"})
    raise HTTPException(404, "切片不存在")


# ---------------------------------------------------------------------------
# P07 动态三维沙盘：地形/影像/变化图斑/采动候选统一从本地文件读取；
# 识别结果是文件而不是静态截图，重新识别后前端重新挂载即可更新。
# ---------------------------------------------------------------------------

_P07_RUN_ID = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_P07_ASSET_KINDS = {"before.png", "after.png", "overlay.png", "diff_bsi.png",
                    "result_top_cluster.png"}


def _p07_dates(summary: dict) -> dict:
    raw = summary.get("dates") or {}
    items = summary.get("items") or {}
    return {
        "base": _scene_date(raw.get("base")) or _scene_date(items.get("base")),
        "now": _scene_date(raw.get("now")) or _scene_date(items.get("now")),
    }


def _p07_run_dirs() -> list[Path]:
    if not P07_RUNS.is_dir():
        return []
    dirs = [d for d in P07_RUNS.iterdir()
            if d.is_dir() and (d / "run.json").exists()]
    return sorted(dirs, key=lambda p: p.name, reverse=True)


def _p07_run_meta(directory: Path, run_id: str) -> dict:
    summary = _read_json(directory / "summary.json", {})
    run = _read_json(directory / "run.json", {})
    features = _read_json(directory / "patches.geojson", {}).get("features", [])
    area = round(sum(float((f.get("properties") or {}).get("area_ha") or 0)
                     for f in features), 2)
    return {
        "id": run_id,
        "status": run.get("status") or ("done" if summary else "unknown"),
        "started_at": run.get("started_at"),
        "finished_at": run.get("finished_at"),
        "generated_at": summary.get("generated_at"),
        "dates": _p07_dates(summary),
        "patch_count": len(features) if features else summary.get("patch_count"),
        "area_ha": area if features else summary.get("anomaly_area_ha"),
        "error": run.get("error"),
    }


def _p07_source(run_id: str | None) -> tuple[Path, str, str]:
    """返回 (目录, 运行号, 类型)。只有同时有 patches 与 summary 的运行才算可用。"""
    if run_id == "baseline":
        return P07_DIR, "baseline", "baseline"
    if run_id:
        if not _P07_RUN_ID.fullmatch(run_id):
            raise HTTPException(400, "运行号不合法")
        directory = P07_RUNS / run_id
        if not (directory / "patches.geojson").exists() or not (directory / "summary.json").exists():
            raise HTTPException(404, "该识别运行不存在或未完成")
        return directory, run_id, "run"
    for directory in _p07_run_dirs():
        if (directory / "patches.geojson").exists() and (directory / "summary.json").exists():
            return directory, directory.name, "run"
    return P07_DIR, "baseline", "baseline"


_LAYER_LABELS = {
    "mine_candidate": "矿区/采石候选",
    "farmland_destruction_suspect": "毁田采矿疑似",
    "greenhouse_clearing": "大棚/设施清表（已抑制）",
    "farmland_management": "农田耕作/清表（已抑制）",
    "other_bare": "其他非采矿裸地（已抑制）",
    "uncertain": "混合待复核",
}


def _p07_changes(directory: Path, ub) -> list[dict]:
    out = []
    for feature in _read_json(directory / "patches.geojson", {}).get("features", []):
        patch = _region_patch(feature, ub)
        if not patch:
            continue
        props = feature.get("properties") or {}
        layer = props.get("layer") or "uncertain"
        suppressed = bool(props.get("suppressed"))
        patch["kind"] = "change"
        patch["layer"] = layer
        patch["layer_reason"] = props.get("layer_reason") or ""
        patch["suppressed"] = suppressed
        patch["greenhouse_score"] = props.get("greenhouse_score")
        patch["cropland_frac"] = props.get("cropland_frac")
        patch["rectangularity"] = props.get("rectangularity")
        patch["aspect_ratio"] = props.get("aspect_ratio")
        patch["label"] = _LAYER_LABELS.get(layer, "地表变化 · 待复核")
        patch["priority"] = bool(props.get("priority"))
        out.append(patch)
    return out


def _p07_mining_candidates(ub) -> list[dict]:
    """2025 全年时序候选只保留 P07 范围内的图斑；几何为 EPSG:32651。"""
    out = []
    for feature in _read_json(P07_MINING, {}).get("features", []):
        props = feature.get("properties") or {}
        center = props.get("centroid_lonlat")
        if not center or len(center) != 2:
            continue
        lon, lat = center
        if not (P07_BBOX[0] <= lon <= P07_BBOX[2] and P07_BBOX[1] <= lat <= P07_BBOX[3]):
            continue
        geom = feature.get("geometry") or {}
        if geom.get("type") == "Polygon":
            polygons = [geom.get("coordinates") or []]
        elif geom.get("type") == "MultiPolygon":
            polygons = geom.get("coordinates") or []
        else:
            continue
        rings = [_region_norm_ring(ring, ub) for poly in polygons for ring in poly]
        rings = [ring for ring in rings if len(ring) >= 3]
        if not rings:
            continue
        xs, ys = transform("EPSG:4326", "EPSG:32651", [lon], [lat])
        out.append({
            "id": None,
            "kind": "mining",
            "label": "采动候选 · 2025 时序",
            "area_ha": props.get("area_ha"),
            "center_lonlat": center,
            "center_norm": [
                round((xs[0] - ub[0]) / (ub[2] - ub[0]), 5),
                round((ub[3] - ys[0]) / (ub[3] - ub[1]), 5),
            ],
            "priority": bool(props.get("priority")),
            "delta_bsi": props.get("delta_bsi"),
            "t0": props.get("t0"),
            "first_alarm": props.get("first_alarm"),
            "last_alarm": props.get("last_alarm"),
            "mean_max_cusum": props.get("mean_max_cusum"),
            "valid_frac": props.get("valid_frac"),
            "nearest_known": props.get("nearest_known"),
            "distance_known_m": props.get("distance_known_m"),
            "rings": rings,
        })
    out.sort(key=lambda p: (not p["priority"], -(float(p.get("area_ha") or 0))))
    for index, item in enumerate(out, 1):
        item["id"] = f"MC-{index:02d}"
    return out


def _p07_state(run_id: str | None = None) -> dict:
    directory, source_id, source_kind = _p07_source(run_id)
    summary = _read_json(directory / "summary.json", {})
    bbox = summary.get("bbox_wgs84") or P07_BBOX
    try:
        ub = transform_bounds("EPSG:4326", "EPSG:32651", *bbox)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"P07 范围投影失败：{exc}") from exc
    changes = _p07_changes(directory, ub)
    mining = _p07_mining_candidates(ub)
    width = max(1, round((ub[2] - ub[0]) / 10))
    height = max(1, round((ub[3] - ub[1]) / 10))
    valid = int(summary.get("valid_pixels") or 0)
    images = {}
    for kind, filename in (("before", "before.png"), ("after", "after.png"),
                           ("overlay", "overlay.png"), ("diff", "diff_bsi.png")):
        if (directory / filename).exists():
            images[kind] = f"/api/yantai/p07/run/{source_id}/{filename}"
    change_area = round(sum(float(p.get("area_ha") or 0) for p in changes), 2)
    retained_changes = [p for p in changes if not p.get("suppressed")]
    suppressed_changes = [p for p in changes if p.get("suppressed")]
    retained_area = round(sum(float(p.get("area_ha") or 0) for p in retained_changes), 2)
    suppressed_area = round(sum(float(p.get("area_ha") or 0) for p in suppressed_changes), 2)
    mining_area = round(sum(float(p.get("area_ha") or 0) for p in mining), 2)
    baseline_summary = _read_json(P07_DIR / "summary.json", {})
    baseline_features = _read_json(P07_DIR / "patches.geojson", {}).get("features", [])
    runs = [{
        "id": "baseline",
        "status": "baseline",
        "generated_at": baseline_summary.get("generated_at"),
        "dates": _p07_dates(baseline_summary),
        "patch_count": len(baseline_features),
        "area_ha": round(sum(float((f.get("properties") or {}).get("area_ha") or 0)
                             for f in baseline_features), 2),
        "error": None,
    }]
    runs += [_p07_run_meta(d, d.name) for d in _p07_run_dirs()[:12]]
    params = summary.get("params") or {}
    algorithm = summary.get("algorithm") or (
        "BSI/NDVI 双时相变化 + SCL 云/水掩膜；"
        f"dBSI>{params.get('dbsi', 0.12):g} 且 dNDVI<{params.get('dndvi', -0.10):g}"
    )
    with _DETECT_LOCK:
        active = _DETECT_ACTIVE
        job = dict(_DETECT_JOBS[active]) if active and active in _DETECT_JOBS else None
    brief = _terrain_brief("p07")
    if not summary:
        data_state = "missing_data"
    elif not brief or not brief.get("scenes"):
        data_state = "missing_imagery"
    elif not changes:
        data_state = "no_change"
    else:
        data_state = "ok"
    terrain = {"id": "p07_site", "url": "/assets/terrain/p07_site.json"}
    if brief:
        terrain["manifest_url"] = brief["manifest_url"]
        terrain["grid_resolution_m"] = brief.get("grid_resolution_m")
        terrain["elev_min_m"] = brief.get("elev_min_m")
        terrain["elev_max_m"] = brief.get("elev_max_m")
    return {
        "status": "ok",
        "aoi": {
            "id": "p07",
            "label": "P07 采石群样区",
            "bbox_wgs84": bbox,
            "center": [round((bbox[0] + bbox[2]) / 2, 6),
                       round((bbox[1] + bbox[3]) / 2, 6)],
            "window_km2": round((ub[2] - ub[0]) * (ub[3] - ub[1]) / 1_000_000, 3),
        },
        "data_state": data_state,
        "terrain": terrain,
        "terrain_manifest_url": brief["manifest_url"] if brief else None,
        "imagery_manifest": brief,
        "source": {
            "id": source_id,
            "kind": source_kind,
            "generated_at": summary.get("generated_at"),
            "dates": _p07_dates(summary),
            "algorithm": algorithm,
            "worldcover_applied": bool(summary.get("worldcover_applied")),
            "resolution_m": summary.get("resolution_m") or 10,
            "valid_pixels": valid or None,
            "valid_ratio": round(valid / (width * height), 4) if valid else None,
            "width": width,
            "height": height,
        },
        "images": images,
        "changes": changes,
        "mining_candidates": mining,
        "stats": {
            "change_count": len(changes),
            "change_area_ha": change_area,
            "retained_change_count": len(retained_changes),
            "retained_change_area_ha": retained_area,
            "suppressed_change_count": len(suppressed_changes),
            "suppressed_change_area_ha": suppressed_area,
            "suppression_rate_area": round(suppressed_area / change_area, 4) if change_area else 0.0,
            "layer_counts": summary.get("layer_counts") or {},
            "mining_count": len(mining),
            "mining_area_ha": mining_area,
            "priority_count": sum(1 for p in mining if p["priority"]),
        },
        "runs": runs,
        "detect": {"active": active, "job": job},
        "notes": [
            "已接入 ESA WorldCover 耕地先验与大棚光谱/形态学抑制，自动将农田翻耕与温室清表从矿区候选中剥离。",
            "采动候选已切换至 v2.1 物候过滤后的 mine_candidates_mining_belt（排除农田与季相伪影）。",
            "两套结果不能相加，也不能把候选面积当作违法面积。",
        ],
    }


@router.get("/p07/suppression-compare")
def p07_suppression_compare():
    """对比 P07 原始规则输出（未抑制）与农田/大棚抑制后的分层输出。"""
    baseline_sum = _read_json(P07_DIR / "summary.json", {})
    baseline_feats = _read_json(P07_DIR / "patches.geojson", {}).get("features", [])
    baseline_area = round(sum(float((f.get("properties") or {}).get("area_ha") or 0) for f in baseline_feats), 2)
    cur_dir, cur_id, _ = _p07_source(None)
    cur_sum = _read_json(cur_dir / "summary.json", {})
    cur_feats = _read_json(cur_dir / "patches.geojson", {}).get("features", [])
    retained = [f for f in cur_feats if not (f.get("properties") or {}).get("suppressed")]
    suppressed = [f for f in cur_feats if (f.get("properties") or {}).get("suppressed")]
    return {
        "ok": True,
        "baseline": {
            "id": "baseline",
            "patch_count": len(baseline_feats) or baseline_sum.get("patch_count"),
            "area_ha": baseline_area,
            "top_cluster": "YT-001/002/003（农田/温室清表，11.67 ha）",
        },
        "filtered": {
            "id": cur_id,
            "patch_count": len(cur_feats),
            "retained_count": len(retained),
            "retained_area_ha": round(sum(float((f.get("properties") or {}).get("area_ha") or 0) for f in retained), 2),
            "suppressed_count": len(suppressed),
            "suppressed_area_ha": round(sum(float((f.get("properties") or {}).get("area_ha") or 0) for f in suppressed), 2),
            "suppression_rate_area": cur_sum.get("suppression_rate_area"),
            "layer_counts": cur_sum.get("layer_counts") or {},
        },
        "v2_mine_candidates_in_p07": len(_p07_mining_candidates(transform_bounds("EPSG:4326", "EPSG:32651", *P07_BBOX))),
    }


@router.get("/p07/sandbox")
def p07_sandbox(run: str | None = Query(default=None)):
    return _p07_state(run)


@router.get("/p07/run/{run_id}/{kind}")
def p07_run_asset(run_id: str, kind: str):
    if kind not in _P07_ASSET_KINDS:
        raise HTTPException(404, "影像不存在")
    if run_id == "baseline":
        directory = P07_DIR
    elif _P07_RUN_ID.fullmatch(run_id):
        directory = P07_RUNS / run_id
    else:
        raise HTTPException(400, "运行号不合法")
    path = directory / kind
    if not path.exists():
        raise HTTPException(404, "影像不存在")
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "private, max-age=60"})


class P07DetectIn(BaseModel):
    now_item: str = Field(default="latest", max_length=160)
    base_item: str | None = Field(default=None, max_length=160)
    dbsi: float = Field(default=0.12, ge=0.0, le=1.0)
    dndvi: float = Field(default=-0.10, ge=-1.0, le=0.0)
    min_bsi: float = Field(default=0.0, ge=0.0, le=1.0)
    dl: float = Field(default=0.02, ge=-0.5, le=0.5)


def _p07_item_ok(value: str) -> bool:
    return bool(re.fullmatch(r"(latest|auto|S2[ABC]_MSIL2A_[A-Za-z0-9_]+)", value))


def _p07_log_tail(directory: Path, limit: int = 80) -> str:
    try:
        text = (directory / "log.txt").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-limit:])[-8000:]


def _p07_job_public(job: dict, directory: Path | None = None) -> dict:
    item = dict(job)
    item["log"] = _p07_log_tail(directory) if directory else (item.get("log") or "")
    return item


def _run_p07_detect(job_id: str, run_dir: Path, params: dict) -> None:
    global _DETECT_ACTIVE
    log_path = run_dir / "log.txt"
    cmd = [
        sys.executable, "-u", str(P07_SCRIPT),
        "--bbox", ",".join(f"{v:.6f}" for v in P07_BBOX),
        "--out", str(run_dir),
        "--now-item", params["now_item"],
        "--dbsi", str(params["dbsi"]),
        "--dndvi", str(params["dndvi"]),
        "--min-bsi", str(params["min_bsi"]),
        "--dl", str(params["dl"]),
    ]
    if params.get("base_item"):
        cmd += ["--base-item", params["base_item"]]
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    status, error = "error", None
    try:
        with log_path.open("w", encoding="utf-8", errors="replace") as log:
            log.write("$ " + " ".join(cmd) + "\n\n")
            log.flush()
            proc = subprocess.Popen(cmd, cwd=str(config.ROOT), stdout=log,
                                    stderr=subprocess.STDOUT, env=env)
            code = proc.wait()
        summary = _read_json(run_dir / "summary.json", {})
        if code == 0 and summary:
            status = "done"
        else:
            error = f"识别脚本退出码 {code}" + ("" if summary else "，未生成 summary.json")
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
    finally:
        finished = _now()
        summary = _read_json(run_dir / "summary.json", {})
        meta = _read_json(run_dir / "run.json", {})
        meta.update({
            "id": job_id,
            "status": status,
            "finished_at": finished,
            "error": error,
            "dates": _p07_dates(summary),
            "patch_count": len(_read_json(run_dir / "patches.geojson", {}).get("features", [])),
        })
        _write_json(run_dir / "run.json", meta)
        with _DETECT_LOCK:
            job = _DETECT_JOBS.get(job_id)
            if job:
                job.update({
                    "status": status, "finished_at": finished, "error": error,
                    "dates": meta["dates"], "patch_count": meta["patch_count"],
                })
            _DETECT_ACTIVE = None


@router.post("/p07/detect")
def p07_detect(body: P07DetectIn, request: Request):
    global _DETECT_ACTIVE
    user = case_api.current_user(request)
    case_api._require_role(user, "admin", "commander")
    if not P07_SCRIPT.exists():
        raise HTTPException(500, "识别脚本缺失，无法重新识别")
    if not _p07_item_ok(body.now_item):
        raise HTTPException(400, "now_item 不合法")
    if body.base_item and not _p07_item_ok(body.base_item):
        raise HTTPException(400, "base_item 不合法")
    with _DETECT_LOCK:
        if _DETECT_ACTIVE:
            raise HTTPException(409, "已有识别任务在运行，请等待完成")
        job_id = datetime.now().strftime("%Y%m%d_%H%M%S")
        run_dir = P07_RUNS / job_id
        suffix = 2
        while run_dir.exists():
            job_id = f"{datetime.now():%Y%m%d_%H%M%S}_{suffix}"
            run_dir = P07_RUNS / job_id
            suffix += 1
        run_dir.mkdir(parents=True, exist_ok=True)
        started = _now()
        job = {
            "id": job_id,
            "status": "running",
            "started_at": started,
            "finished_at": None,
            "dates": None,
            "patch_count": None,
            "error": None,
            "params": body.model_dump(),
            "log": "",
        }
        _DETECT_JOBS[job_id] = job
        _DETECT_ACTIVE = job_id
        _write_json(run_dir / "run.json", {
            "id": job_id,
            "status": "running",
            "started_at": started,
            "params": body.model_dump(),
        })
    threading.Thread(target=_run_p07_detect,
                     args=(job_id, run_dir, body.model_dump()),
                     daemon=True).start()
    return {"ok": True, "job": dict(job)}


@router.get("/p07/detect")
def p07_detect_latest():
    with _DETECT_LOCK:
        job_id = _DETECT_ACTIVE or (sorted(_DETECT_JOBS)[-1] if _DETECT_JOBS else None)
    if not job_id:
        return {"ok": True, "job": None}
    return p07_detect_status(job_id)


@router.get("/p07/detect/{job_id}")
def p07_detect_status(job_id: str):
    if not _P07_RUN_ID.fullmatch(job_id):
        raise HTTPException(400, "任务号不合法")
    directory = P07_RUNS / job_id
    with _DETECT_LOCK:
        job = _DETECT_JOBS.get(job_id)
        if job:
            return {"ok": True, "job": _p07_job_public(job, directory)}
    if not directory.is_dir():
        raise HTTPException(404, "任务不存在")
    meta = _read_json(directory / "run.json", {})
    if not meta:
        raise HTTPException(404, "任务记录不存在")
    meta.setdefault("id", job_id)
    return {"ok": True, "job": _p07_job_public(meta, directory)}

@router.get("/p07/real")
def p07_real_state():
    """实景沙盘元信息：真实建筑轮廓统计与 GLB 模型地址。"""
    path = _p07_real_path("buildings_extracted.geojson")
    count = 0
    kinds, sources = {}, {}
    area = 0.0
    if path.is_file():
        data = _read_json(path, {})
        for feat in data.get("features", []):
            props = feat.get("properties") or {}
            count += 1
            area += float(props.get("area_m2") or 0)
            kind = props.get("kind") or "residential"
            src = props.get("source") or "unknown"
            kinds[kind] = kinds.get(kind, 0) + 1
            sources[src] = sources.get(src, 0) + 1
    model = _p07_real_path("p07_real.glb")
    return {
        "ok": True,
        "model": "/api/yantai/p07/real.glb",
        "available": model.is_file(),
        "model_mb": round(model.stat().st_size / 1048576, 1) if model.is_file() else 0,
        "count": count,
        "area_m2": round(area),
        "kinds": kinds,
        "sources": sources,
        "aoi": [120.205, 37.135, 120.245, 37.165],
        "imagery": "Esri World Imagery z18 · 约 0.5 m",
        "terrain": "Copernicus GLO-30 · 30 m",
        "is_prototype": True,
        "building_height_source": "rule_estimated_from_footprint",
        "elevation_note": "建筑高度为面积与用途规则估算，仅作布局原型，非实测高程",
        "note": "建筑轮廓由 0.5 m 正射影像自动提取，用于态势研判，不作为产权或测绘依据。",
    }


@router.get("/p07/real.glb")
def p07_real_model():
    path = _p07_real_path("p07_real.glb")
    if not path.is_file():
        raise HTTPException(404, "实景模型尚未生成")
    return FileResponse(path, media_type="model/gltf-binary", filename="p07_real.glb")


# ------------------------------------------------------------ 班次补查计划
class ReviewPlanIn(BaseModel):
    run_id: str | None = Field(default=None, max_length=80)
    event_ids: list[str] = Field(default_factory=list, max_length=60)
    image_scenes: int = Field(default=1, ge=0, le=50)
    analyst_minutes: int = Field(default=30, ge=0, le=480)
    field_hours: float = Field(default=0, ge=0, le=24)
    deadline: str | None = Field(default=None, max_length=40)
    use_agent: bool = False
    note: str | None = Field(default=None, max_length=500)


class ReviewConfirmIn(BaseModel):
    version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=80)
    note: str | None = Field(default=None, max_length=500)


class ReviewReceiptIn(BaseModel):
    action_id: str = Field(min_length=1, max_length=120)
    evidence_version: str = Field(min_length=1, max_length=120)
    source_class: Literal["live_return", "historical_observation",
                          "public_register_excerpt", "controlled_fixture"]
    captured_at: str | None = Field(default=None, max_length=40)
    provider_date: str | None = Field(default=None, max_length=40)
    outcomes_by_gap: dict[str, Literal["resolved", "unresolved", "needs_review"]]
    actual_resources: dict[str, float] = Field(default_factory=dict)
    note: str | None = Field(default=None, max_length=1000)


class ReviewCancelIn(BaseModel):
    version: int = Field(ge=1)
    note: str | None = Field(default=None, max_length=500)


def _plan_contract(plan: dict) -> dict:
    return {
        "as_of": (plan.get("snapshot_summary") or {}).get("as_of"),
        "run_id": plan.get("run_id"),
        "plan_id": plan.get("plan_id"),
        "version": plan.get("version"),
        "snapshot_digest": plan.get("snapshot_digest"),
        "policy_version": plan.get("policy_version"),
        "workflow_version": plan.get("workflow_version"),
        "rule": "计划只排序补查动作，不认定违法；确认与回执都不自动派单或立案。",
        "limitations": [
            "证据适配分是专家档位，不是概率。",
            "高分报价为估计值，正式采购另走授权流程。",
            "许可台账未取得时保持“许可待核”。",
        ],
    }


def _public_plan(plan: dict) -> dict:
    payload = {key: value for key, value in plan.items() if key != "snapshot"}
    payload["data_contract"] = _plan_contract(payload)
    return payload




class MaterialAckIn(BaseModel):
    event_id: str = Field(min_length=1, max_length=80)
    decision: str = Field(pattern="^(request_review|reuse|hold)$")
    note: str | None = Field(default=None, max_length=500)
    expected_version: int = Field(ge=0)
    idempotency_key: str = Field(min_length=8, max_length=80)
    execution_id: str | None = Field(default=None, max_length=80)
    snapshot_digest: str | None = Field(default=None, max_length=80)


def _material_store_readonly():
    from app import agent_tools, material_impact

    status = agent_tools.material_store_status()
    if not status["connected"]:
        return None
    path = agent_tools.material_store_path()
    if not path.exists():
        return None
    return material_impact.ImpactStore(path)


@router.get("/material-status")
def material_status():
    """资料源与演练开关；页面据此决定默认真实模式，不靠下拉框冒充授权数据。"""
    from app import agent_tools

    status = agent_tools.material_store_status()
    return {
        "ok": True,
        "mode": status.get("mode"),
        "demo_enabled": status.get("mode") == "demo",
        "connected": bool(status.get("connected")),
        "reason": status.get("reason"),
        "source_whitelist_count": len(status.get("source_whitelist") or []),
        "read_only": True,
    }


@router.get("/material-revisions")
def material_revisions(request: Request, run_id: str | None = None,
                       region: str = "yantai", event_ids: str | None = None,
                       asset: str | None = None, as_of: str | None = None,
                       limit: int = Query(default=20, ge=1, le=50)):
    """工作台只读：当前范围内可见的更正列表（由登录用户授权过滤）。"""
    from app import review_scope

    user = case_api.current_user(request)
    wanted = [item.strip() for item in (event_ids or "").split(",") if item.strip()]
    try:
        scope = review_scope.resolve_scope(user, region=region, run_id=run_id,
                                          event_ids=wanted, require_selection=True)
    except review_scope.ScopeError as exc:
        raise HTTPException(400, exc.message) from exc
    store = _material_store_readonly()
    if store is None:
        from app import agent_tools

        material = agent_tools.material_store_status()
        return {"ok": True, "total": 0, "items": [],
                "material": material,
                "scope": review_scope.scope_summary(scope),
                "note": material.get("reason") or "没有可读取的更正资料记录。"}
    visible = set(scope["event_ids"])
    items = []
    from app import material_impact

    for change_id, revision in store.state["revisions"].items():
        if revision.get("region") != scope.get("region"):
            continue
        if asset and str(revision.get("asset")) != asset:
            continue
        if as_of and str(revision.get("available_at") or "") > as_of:
            continue
        explanation = material_impact.explain_revision(
            store=store, change_id=change_id, region=scope.get("region"),
            business_run_id=scope.get("run_id"),
            event_ids=sorted(visible), as_of=as_of)
        coverage = explanation.get("coverage") or {}
        decisions = explanation.get("decisions") or []
        counts = {"needs_review": 0, "missing_basis": 0, "recompute_only": 0,
                  "referenced_unaffected": 0, "unreferenced": 0}
        for row in decisions:
            status = str(row.get("assessment") or "")
            if status in (material_impact.SUPPORT_CHANGED, material_impact.SUPPORT_LOST):
                counts["needs_review"] += 1
            elif status in (material_impact.SUPPORT_UNDETERMINED, material_impact.SUPPORT_BLOCKED):
                counts["missing_basis"] += 1
            elif status == material_impact.SUPPORT_RECOMPUTE:
                counts["recompute_only"] += 1
            elif status == material_impact.SUPPORT_REUSABLE:
                counts["referenced_unaffected"] += 1
            elif status == material_impact.SUPPORT_UNRELATED:
                counts["unreferenced"] += 1
            else:
                counts["missing_basis"] += 1
        judgement = next((key for key in ("needs_review", "missing_basis", "recompute_only",
                                          "referenced_unaffected", "unreferenced")
                          if counts[key]), "no_rows" if not decisions else "unreferenced")
        actionable = [item for item in decisions
                      if item.get("assessment") not in
                      (material_impact.SUPPORT_UNRELATED, material_impact.SUPPORT_REUSABLE)]
        # 只有全部对象都明确未引用且覆盖完整时才从候选列表隐藏；
        # “已引用但未受影响”必须保留，供复核员核对可沿用的依据。
        if not actionable and coverage.get("coverage_complete") and not counts["referenced_unaffected"]:
            continue
        items.append({
            "change_id": change_id,
            "asset_alias": revision.get("asset"),
            "from_version": revision.get("from_version"),
            "to_version": revision.get("to_version"),
            "effective_at": revision.get("effective_at"),
            "available_at": revision.get("available_at"),
            "reason": revision.get("reason"),
            "status": revision.get("status"),
            "assessment": explanation.get("status"),
            "judgement": judgement,
            "needs_review_count": counts["needs_review"],
            "unaffected_count": counts["referenced_unaffected"],
            "missing_count": counts["missing_basis"],
            "unreferenced_count": counts["unreferenced"],
            "recompute_count": counts["recompute_only"],
            "coverage_complete": bool(coverage.get("coverage_complete")),
            "mask_ref": revision.get("mask_ref"),
            "object_key": revision.get("object_key"),
            "visible_event_count": len(decisions),
        })
    items.sort(key=lambda item: (str(item.get("available_at") or ""),
                                 str(item.get("change_id") or "")))
    return {"ok": True, "total": len(items), "items": items[:limit],
            "scope": review_scope.scope_summary(scope),
            "read_only": True}


@router.get("/material-revisions/{change_id}/impact")
def material_revision_impact(change_id: str, request: Request,
                             run_id: str | None = None, region: str = "yantai",
                             event_ids: str | None = None):
    """工作台只读：某次更正对当前范围事件的影响与依据差异。"""
    from app import review_scope

    user = case_api.current_user(request)
    wanted = [item.strip() for item in (event_ids or "").split(",") if item.strip()]
    try:
        scope = review_scope.resolve_scope(user, region=region, run_id=run_id,
                                          event_ids=wanted, require_selection=True)
    except review_scope.ScopeError as exc:
        raise HTTPException(400, exc.message) from exc
    store = _material_store_readonly()
    if store is None:
        from app import agent_tools

        material = agent_tools.material_store_status()
        return {"ok": True, "found": False, "change_id": change_id,
                "items": [], "decisions": [], "objects": [], "acks": [],
                "material": material,
                "scope": review_scope.scope_summary(scope),
                "read_only": True,
                "note": material.get("reason") or "没有可读取的更正资料记录。"}
    revision = (store.state["revisions"].get(change_id) if store else None)
    if not revision or revision.get("region") != scope.get("region"):
        raise HTTPException(404, "没有该更正记录或无权读取")
    impact = store.impact(change_id, visible_events=set(scope["event_ids"]))
    from app import material_impact

    explanation = material_impact.explain_revision(
        store=store, change_id=change_id, region=scope.get("region"),
        business_run_id=scope.get("run_id"),
        event_ids=sorted(scope["event_ids"]))
    acks = warning_store.list_material_acks(change_id=change_id)
    snapshot = revision.get("snapshot") or {}
    fact_rows = [fact for fact in snapshot.get("facts") or []
                 if str(fact.get("event_id")) in set(scope["event_ids"])]
    has_geometry = any(isinstance(fact.get("geometry"), dict) and
                       str(fact["geometry"].get("type") or "") in ("Polygon", "MultiPolygon")
                       for fact in fact_rows)
    prefixes = sorted({str(cell).split(":", 1)[0] for cell in
                       (explanation.get("removed_cells") or [])
                       if ":" in str(cell)})
    spatial = {
        "available": has_geometry,
        "reason": None if has_geometry else "no_authorized_layer",
        "grid_prefixes": prefixes,
        "cell_count": len(explanation.get("removed_cells") or []),
        "note": ("有受控几何，可按该事件与事实读取裁剪图层。" if has_geometry
                 else "没有受控空间图层：只列格号与事实，不画推测边界。"),
    }
    return {
        "ok": True,
        "change_id": change_id,
        "region": revision.get("region"),
        "asset_alias": revision.get("asset"),
        "from_version": revision.get("from_version"),
        "to_version": revision.get("to_version"),
        "status": revision.get("status"),
        "source": revision.get("source"),
        "assessment": explanation.get("status"),
        "mask_ref": revision.get("mask_ref"),
        "object_key": revision.get("object_key"),
        "items": impact["items"],
        "decisions": explanation.get("decisions") or [],
        "coverage": explanation.get("coverage") or {},
        "snapshot_digest": explanation.get("snapshot_digest"),
        "removed_cells": explanation.get("removed_cells") or [],
        "added_cells": explanation.get("added_cells") or [],
        "acks": acks,
        "spatial": spatial,
        "grid": {"prefixes": prefixes,
                 "definition": "按更正单与引用快照登记的格号；未登记投影时不解释为地理坐标。"},
        "scope": review_scope.scope_summary(scope),
        "read_only": True,
        "note": "只读影响与依据差异；人工确认只记录结论，不改写事件或计划。",
    }


@router.get("/material-revisions/{change_id}/layer")
def material_revision_layer(change_id: str, request: Request,
                            event_id: str, fact_id: str | None = None,
                            region: str = "yantai", run_id: str | None = None):
    """受控空间图层：只返回该事件与事实的快照几何；没有就不画。

    服务端重新核对登录用户、范围与快照；不返回对象存储路径或签名。
    """
    from app import review_scope

    user = case_api.current_user(request)
    try:
        scope = review_scope.resolve_scope(user, region=region, run_id=run_id,
                                           event_ids=[event_id],
                                           require_selection=True)
    except review_scope.ScopeError as exc:
        raise HTTPException(400, exc.message) from exc
    store = _material_store_readonly()
    revision = store.state["revisions"].get(change_id) if store else None
    if not revision or revision.get("region") != scope.get("region"):
        raise HTTPException(404, "没有该更正记录或无权读取")
    snapshot = revision.get("snapshot") or {}
    facts = [fact for fact in snapshot.get("facts") or []
             if str(fact.get("event_id")) == str(event_id) and
             (not fact_id or str(fact.get("fact_id")) == str(fact_id))]
    if not facts:
        return {"ok": True, "available": False, "reason": "no_citation",
                "event_id": event_id, "fact_id": fact_id,
                "note": "该事件没有登记原始引用，不能画相交区域。"}
    features = []
    for fact in facts:
        geometry = fact.get("geometry")
        if isinstance(geometry, dict) and str(geometry.get("type") or "") in (
                "Polygon", "MultiPolygon"):
            features.append({
                "type": "Feature",
                "geometry": geometry,
                "properties": {"event_id": event_id, "fact_id": fact.get("fact_id"),
                               "version": fact.get("referenced_version") or
                               snapshot.get("from_version")},
            })
    if not features:
        return {"ok": True, "available": False, "reason": "no_authorized_layer",
                "event_id": event_id, "fact_id": fact_id,
                "cells": [cell for fact in facts for cell in fact.get("used_cells") or []],
                "note": "有文字依据但无受控几何；只列格号与事实，不画推测边界。"}
    return {"ok": True, "available": True,
            "type": "FeatureCollection", "features": features,
            "snapshot_digest": snapshot.get("index_digest"),
            "read_only": True}


@router.get("/material-revisions/{change_id}/counterfactual")
def material_revision_counterfactual(change_id: str, request: Request,
                                     run_id: str | None = None,
                                     region: str = "yantai",
                                     event_ids: str | None = None,
                                     cells: str | None = None,
                                     as_of: str | None = None):
    """T09-A 只读假设对照：补哪类材料会/不会改变建议；不可签收。"""
    from app import review_counterfactual, review_scope

    user = case_api.current_user(request)
    wanted = [item.strip() for item in (event_ids or "").split(",") if item.strip()]
    try:
        scope = review_scope.resolve_scope(user, region=region, run_id=run_id,
                                          event_ids=wanted, require_selection=True)
    except review_scope.ScopeError as exc:
        raise HTTPException(400, exc.message) from exc
    store = _material_store_readonly()
    if store is None or change_id not in store.state["revisions"]:
        raise HTTPException(404, "没有该更正记录或无权读取")
    scenarios = None
    if cells:
        # 允许调用方固定“只补这些格”，其余条件仍按三种默认场景。
        fixed = [item.strip() for item in cells.split(",") if item.strip()]
        scenarios = [{**item, "cells": fixed}
                     for item in review_counterfactual.DEFAULT_SCENARIOS]
    result = review_counterfactual.compare(
        store=store, change_id=change_id, region=scope.get("region"),
        business_run_id=scope.get("run_id"),
        event_ids=sorted(scope["event_ids"]), scenarios=scenarios, as_of=as_of)
    return {"ok": True, **result, "scope": review_scope.scope_summary(scope),
            "read_only": True}


@router.post("/material-revisions/{change_id}/acks", status_code=201)
def material_revision_ack(change_id: str, body: MaterialAckIn,
                          request: Request, region: str = "yantai",
                          run_id: str | None = None):
    """人工确认/退回更正影响：权限、乐观版本与幂等；MCP 不暴露此接口。"""
    from app import review_scope

    user = case_api.current_user(request)
    case_api._require_role(user, *_REVIEW_ROLES)
    store = _material_store_readonly()
    if store is None or change_id not in store.state["revisions"]:
        raise HTTPException(404, "没有该更正记录或无权读取")
    try:
        scope = review_scope.resolve_scope(user, region=region, run_id=run_id,
                                          event_ids=[body.event_id],
                                          require_selection=True)
    except review_scope.ScopeError as exc:
        raise HTTPException(400, exc.message) from exc
    impact = store.impact(change_id, visible_events=set(scope["event_ids"]))
    if not any(str(item.get("event_id")) == body.event_id for item in impact["items"]):
        raise HTTPException(400, "该事件不在本次更正影响清单内")
    # 后端重新计算允许动作：界面上能点的不等于服务端允许写。
    from app import material_impact

    explanation = material_impact.explain_revision(
        store=store, change_id=change_id, region=scope.get("region"),
        business_run_id=scope.get("run_id"), event_ids=[body.event_id])
    decision = next((item for item in explanation.get("decisions") or []
                     if str(item.get("event_id")) == body.event_id), None)
    allowed = list((decision or {}).get("allowed_actions") or [])
    if body.decision not in allowed:
        raise HTTPException(
            409, "服务端不允许对该对象使用此动作；当前允许：" +
            ("、".join(allowed) if allowed else "无（依据不完整，需先补资料）"))
    if not (explanation.get("coverage") or {}).get("coverage_complete"):
        raise HTTPException(409, "本次更正引用不完整，暂不能签收；请先补齐资料。")
    if body.execution_id:
        from app import review_execution

        try:
            execution = review_execution.store().get(body.execution_id, user)
        except review_execution.ExecutionError as exc:
            raise HTTPException(exc.status_code, exc.message) from exc
        expected = (execution.get("result") or {}).get("snapshot_digest") \
            or execution.get("scope_digest")
        if body.snapshot_digest and str(body.snapshot_digest) != str(expected):
            raise HTTPException(409, "执行快照与签收快照不一致，请重新读取本次结果")
    try:
        result = warning_store.record_material_ack(
            change_id=change_id, event_id=body.event_id, decision=body.decision,
            note=body.note, expected_version=body.expected_version,
            idempotency_key=body.idempotency_key, actor=user,
            region=region, run_id=run_id, execution_id=body.execution_id,
            snapshot_digest=body.snapshot_digest or explanation.get("snapshot_digest"))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, **result}

@router.get("/review-plans")
def review_plan_list(request: Request, run_id: str | None = None,
                     limit: int = Query(default=20, ge=1, le=100)):
    case_api.current_user(request)
    items = warning_store.list_review_plans(run_id, limit)
    return {"items": items, "count": len(items),
            "note": "计划状态只描述补查草案与回执，不代表预警或案件结论。"}


@router.post("/review-plans", status_code=201)
def review_plan_create(body: ReviewPlanIn, request: Request):
    user = case_api.current_user(request)
    case_api._require_role(user, *_REVIEW_ROLES)
    if not body.event_ids:
        raise HTTPException(400, "必须选定至少一条候选")
    # C01：批次解析与 MCP 工具共用 review_scope，避免两条路径取到不同 release_id。
    from app import review_scope

    try:
        scope = review_scope.resolve_scope(
            user, region="yantai", run_id=body.run_id,
            event_ids=[str(event_id) for event_id in body.event_ids],
            require_selection=True)
    except review_scope.ScopeError as exc:
        raise HTTPException(400, exc.message) from exc
    selected = scope["events"]
    run_id = scope["run_id"]
    # S1：release_id 必须取自所选事件所在批次；全局活动槽位可能指向另一
    # 产品（如全域 layers），用它覆盖矿带会串批。
    release_id = scope["release_id"]
    try:
        snapshot = review_planner.plan_snapshot(
            selected, run_id=run_id, release_id=release_id,
            slot_snapshot=yantai_layers.snapshot(),
        )
        plan = review_planner.build_plan(
            selected, run_id=run_id, release_id=snapshot.get("release_id"),
            budget={"image_scenes": body.image_scenes,
                    "analyst_minutes": body.analyst_minutes,
                    "field_hours": body.field_hours},
            deadline=body.deadline,
            slot_snapshot=snapshot.get("layer_snapshot"),
            created_by=str(user.get("display_name") or user.get("username") or ""),
        )
    except review_planner.PlanError as exc:
        raise HTTPException(400, str(exc)) from exc
    if body.use_agent:
        payload, meta = review_planner.request_agent_gaps(selected, user)
        if payload:
            # B4：只接受本次已选事件范围内的建议；AI 失败或全被拒时保留原规则疑点。
            plan["gaps"], report = review_planner.merge_agent_gaps(
                plan["gaps"], payload, {str(event.get("id")) for event in selected})
            meta = {**meta, **report}
            # S2：同一快照再算一份“经校验建议”草案，只记录差异，默认展示规则版。
            overrides = {
                gap["gap_id"]: {key: gap[key] for key in
                                ("test_question", "expected_finding",
                                 "next_if_positive", "next_if_negative",
                                 "material_refs") if key in gap}
                for gap in plan["gaps"]
            }
            advice_plan = review_planner.build_plan(
                selected, run_id=run_id, release_id=snapshot.get("release_id"),
                budget=plan["budget"], deadline=plan["deadline"],
                slot_snapshot=snapshot.get("layer_snapshot"),
                created_by=plan.get("created_by"),
                gap_overrides=overrides)
            plan["suggestion_diff"] = review_planner.compare_selection(
                plan, advice_plan)
        plan["agent"] = meta
    stored = warning_store.create_review_plan(plan, snapshot, user)
    try:
        from app import case_store

        case_store.record_audit(user, "review_plan_create", "review_plan",
                                plan["plan_id"], {
                                    "run_id": run_id,
                                    "snapshot_digest": plan["snapshot_digest"],
                                    "event_count": len(selected),
                                    "budget": plan["budget"],
                                })
    except Exception:  # noqa: BLE001 - 审计失败不回滚草案
        pass
    obslog.emit("review_plan_create", plan_id=plan["plan_id"], run_id=run_id,
                event_count=len(selected), snapshot_digest=plan["snapshot_digest"],
                selected=len(plan.get("selected") or []), role=user.get("role"))
    return _public_plan(stored)


@router.get("/review-plans/{plan_id}")
def review_plan_detail(plan_id: str, request: Request,
                       version: int | None = Query(default=None, ge=1)):
    case_api.current_user(request)
    try:
        plan = warning_store.get_review_plan(plan_id, version)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return _public_plan(plan)


@router.post("/review-plans/{plan_id}/confirm")
def review_plan_confirm(plan_id: str, body: ReviewConfirmIn, request: Request):
    user = case_api.current_user(request)
    case_api._require_role(user, *_REVIEW_ROLES)
    try:
        plan, created = warning_store.confirm_review_plan(
            plan_id, body.version, body.idempotency_key, user, body.note)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except warning_store.PlanVersionConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except warning_store.PlanStateError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if created:
        try:
            from app import case_store

            case_store.record_audit(user, "review_plan_confirm", "review_plan",
                                    plan_id, {
                                        "version": body.version,
                                        "idempotency_key": body.idempotency_key,
                                        "reserved": (plan.get("confirmed") or {}).get(
                                            "ledger_reserved"),
                                    })
        except Exception:  # noqa: BLE001
            pass
    plan.pop("snapshot", None)
    plan["current_version"] = plan.get("version")
    plan["current_status"] = plan.get("status")
    return {"ok": True, "created": created, "plan": _public_plan(plan)}


@router.post("/review-plans/{plan_id}/receipts")
def review_plan_receipt(plan_id: str, body: ReviewReceiptIn, request: Request):
    user = case_api.current_user(request)
    case_api._require_role(user, *_REVIEW_ROLES)
    try:
        current = warning_store.get_review_plan(plan_id, include_snapshot=True)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    duplicate = next(
        (item for item in current.get("receipts") or []
         if item["action_id"] == body.action_id
         and item["evidence_version"] == body.evidence_version), None)
    if duplicate:
        current.pop("snapshot", None)
        return {"ok": True, "created": False, "receipt": duplicate,
                "plan": _public_plan(current)}
    if current.get("current_status") not in ("confirmed", "executing", "partial"):
        raise HTTPException(409, "计划尚未确认，或已结束；不能追加回执")
    actions = {item["action_id"]: item for item in current.get("actions") or []}
    planner_receipts = []
    for item in current.get("receipts") or []:
        action = actions.get(item["action_id"])
        if action:
            planner_receipts.append({**item, "action": action})
    snapshot = current.get("snapshot") or {}
    try:
        new_plan = review_planner.apply_receipt(
            current, snapshot.get("events") or [], planner_receipts,
            body.model_dump(),
            budget=current.get("budget") or {},
            deadline=current.get("deadline"),
            slot_snapshot=snapshot.get("layer_snapshot"),
        )
    except review_planner.PlanError as exc:
        raise HTTPException(400, str(exc)) from exc
    clean = (new_plan.get("receipts_summary") or [{}])[-1]
    head, stored, created = warning_store.add_review_receipt(
        plan_id, clean, new_plan, user)
    updated = warning_store.get_review_plan(plan_id)
    obslog.emit("review_plan_receipt", plan_id=plan_id,
                action_id=body.action_id, created=created,
                new_version=updated.get("current_version"),
                status=updated.get("current_status"), role=user.get("role"))
    return {"ok": True, "created": created, "receipt": stored,
            "replanned": bool(new_plan), "plan": _public_plan(updated)}


@router.post("/review-plans/{plan_id}/cancel")
def review_plan_cancel(plan_id: str, body: ReviewCancelIn, request: Request):
    user = case_api.current_user(request)
    case_api._require_role(user, *_REVIEW_ROLES)
    try:
        warning_store.cancel_review_plan(plan_id, body.version, user, body.note)
        plan = warning_store.get_review_plan(plan_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (warning_store.PlanVersionConflict, warning_store.PlanStateError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "plan": _public_plan(plan)}


@router.get("/review-plans/{plan_id}/replay")
def review_plan_replay(plan_id: str, request: Request,
                       version: int | None = Query(default=None, ge=1)):
    user = case_api.current_user(request)
    try:
        current = warning_store.get_review_plan(plan_id, include_snapshot=True)
        target = warning_store.get_review_plan(plan_id, version)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    snapshot = current.get("snapshot") or {}
    replayed = review_planner.replay(
        snapshot, budget=target.get("budget") or {},
        deadline=target.get("deadline"),
        resolved_gap_ids=target.get("resolved_gap_ids") or [])
    expected = sorted(item["action_id"] for item in target.get("selected") or [])
    actual = sorted(item["action_id"] for item in replayed.get("selected") or [])
    comparison = review_planner.compare_replay(target, replayed)
    try:
        from app import case_store

        case_store.record_audit(user, "review_plan_replay", "review_plan",
                                plan_id, {"version": target.get("version"),
                                          "match": comparison["match"]})
    except Exception:  # noqa: BLE001
        pass
    return {
        "ok": True,
        "plan_id": plan_id,
        "version": target.get("version"),
        "snapshot_digest": target.get("snapshot_digest"),
        "policy_version": target.get("policy_version"),
        "workflow_version": target.get("workflow_version"),
        "match": comparison["match"],
        "diff_fields": comparison["diff_fields"],
        "expected_selected": expected,
        "replayed_selected": actual,
        "comparison": comparison,
        "replayed_ledger": replayed.get("ledger"),
    }


@router.get("/review-plans/{plan_id}/export")
def review_plan_export(plan_id: str, request: Request,
                       version: int | None = Query(default=None, ge=1)):
    user = case_api.current_user(request)
    try:
        plan = warning_store.get_review_plan(plan_id, version)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    exported = {
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "plan_id": plan.get("plan_id"),
        "release_id": plan.get("release_id"),
        "run_id": plan.get("run_id"),
        "snapshot_digest": plan.get("snapshot_digest"),
        "policy_version": plan.get("policy_version"),
        "workflow_version": plan.get("workflow_version"),
        "version": plan.get("version"),
        "status": plan.get("status"),
        "budget": plan.get("budget"),
        "ledger": plan.get("ledger"),
        "coverage": plan.get("coverage"),
        "agent": plan.get("agent"),
        "gaps": [
            {key: gap.get(key) for key in
             ("gap_id", "event_id", "question_type", "label", "status",
              "weight", "resolved_by")}
            for gap in plan.get("gaps") or []
        ],
        "selected": [
            {
                "action_id": action.get("action_id"),
                "type": action.get("type"),
                "asset_key": action.get("asset_key"),
                "event_ids": action.get("event_ids"),
                "gap_links": action.get("gap_links"),
                "resource_quote": action.get("resource_quote"),
                "source_class": action.get("source_class"),
                "acceptance_checks": action.get("acceptance_checks"),
            }
            for action in plan.get("selected") or []
        ],
        "receipts": plan.get("receipts") or [],
        "data_contract": _plan_contract(plan),
    }
    try:
        from app import case_store

        case_store.record_audit(user, "review_plan_export", "review_plan",
                                plan_id, {"version": plan.get("version")})
    except Exception:  # noqa: BLE001
        pass
    filename = f"{plan_id}-v{plan.get('version')}.json"
    return Response(
        content=json.dumps(exported, ensure_ascii=False, indent=1),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _rs_free_latest_dir() -> Path | None:
    base = config.ROOT / "outputs" / "rs_free"
    if not base.is_dir():
        return None
    dirs = sorted(
        [p for p in base.iterdir() if p.is_dir() and (p / "run_manifest.json").is_file()],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if dirs:
        return dirs[0]
    dirs = sorted([p for p in base.iterdir() if p.is_dir()],
                  key=lambda p: p.stat().st_mtime, reverse=True)
    return dirs[0] if dirs else None


def _rs_free_read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


@router.get("/rs-free/latest")
def rs_free_latest():
    """只读：返回最新零费用自动补数隔离试运行摘要、三图层配置与非空间待办。"""
    rdir = _rs_free_latest_dir()
    if rdir is None:
        return {"available": False, "run_id": None, "note": "尚未生成 outputs/rs_free 试运行产物"}
    return {
        "available": True,
        "run_id": rdir.name,
        "isolated": True,
        "manifest": _read_json(rdir / "run_manifest.json", {}),
        "progress": _read_json(rdir / "progress.json", {}),
        "gate_report": _read_json(rdir / "gate_report.json", {}),
        "map_layers": _read_json(rdir / "map_layers.json", {}),
        "map_consistency": _read_json(rdir / "map_consistency.json", {}),
        "comparison": _read_json(rdir / "comparison.json", {}),
        "nonspatial_gaps": _rs_free_read_jsonl(rdir / "gap_tasks_nonspatial.jsonl"),
        "receipts": _rs_free_read_jsonl(rdir / "gap_receipts.jsonl")[-5:],
        "sampling_frame": _read_json(rdir / "sampling_frame.json", {}),
        "baseline_comparison": _read_json(rdir / "mining_baseline_comparison.json", {}),
        "ablation_summary": _read_json(rdir / "mining_ablation_report.json", {}),
        "nrt_update": _read_json(rdir / "mining_nrt_update/nrt_update_report.json", {}),
        "sea_sand": _read_json(rdir / "sea_sand_longkou/sea_sand_report.json", {}),
        "wanghe_multisource": _read_json(rdir / "wanghe_multisource_report.json", {}),
        "rainfall_correlation": _read_json(rdir / "river_rainfall_correlation.json", {}),
        "rebuilt_audit": _read_json(rdir / "rebuilt_equivalence_audit.json", {}),
    }


_RS_FREE_LAYERS = {
    "candidates": "candidates.geojson",
    "coverage": "coverage.geojson",
    "gaps": "gaps.geojson",
    "s5_3_bank": "river_s5_3_bank_excavation.geojson",
    "s5_4_sea": "sea_sand_longkou/sea_sand_candidates.geojson",
    "nrt_candidates": "mining_nrt_update/nrt_candidates.geojson",
}


@router.get("/rs-free/layer/{layer_name}")
def rs_free_layer(layer_name: str):
    """只读：返回零费用试运行三张核心地图图层及扩展实验图层（GeoJSON）。"""
    rel_name = _RS_FREE_LAYERS.get(layer_name)
    if not rel_name:
        raise HTTPException(404, "图层不存在")
    rdir = _rs_free_latest_dir()
    if rdir is None:
        raise HTTPException(404, "尚未生成零费用试运行产物")
    path = rdir / rel_name
    if not path.is_file():
        return {"type": "FeatureCollection", "features": [], "run_id": rdir.name}
    data = _read_json(path, {"type": "FeatureCollection", "features": []})
    if isinstance(data, dict):
        data["run_id"] = rdir.name
    return data


@router.get("/rs-free/evidence/{event_id}")
def rs_free_evidence(event_id: str):
    """只读：返回试运行单条线索的完整证据包、时间线、反证与前后预览图路径。"""
    if not _EVIDENCE_NAME_RE.fullmatch(event_id or ""):
        raise HTTPException(404, "事件不存在")
    rdir = _rs_free_latest_dir()
    if rdir is None:
        raise HTTPException(404, "尚未生成零费用试运行产物")
    ev_dir = rdir / "evidence" / event_id
    if not ev_dir.is_dir():
        raise HTTPException(404, "试运行证据目录不存在")
    ev = _read_json(ev_dir / "event.json", {})
    ch = _read_json(ev_dir / "changes_metrics.json", {})
    tl = _read_json(ev_dir / "timeline.json", {})
    mf = _read_json(ev_dir / "evidence_manifest.json", {})
    previews = []
    for name in ("baseline_preview.png", "target_preview.png"):
        if (ev_dir / name).is_file():
            previews.append({
                "name": name,
                "url": f"/api/yantai/rs-free/evidence/{event_id}/{name}",
            })
    return {
        "run_id": rdir.name,
        "event_id": event_id,
        "event": ev,
        "changes": ch,
        "timeline": tl,
        "manifest": mf,
        "previews": previews,
    }


@router.get("/rs-free/evidence/{event_id}/{filename}")
def rs_free_evidence_asset(event_id: str, filename: str):
    """只读：返回试运行事件证据目录内图片或文件。"""
    if not (_EVIDENCE_NAME_RE.fullmatch(event_id or "") and _EVIDENCE_NAME_RE.fullmatch(filename or "")):
        raise HTTPException(404, "文件不存在")
    rdir = _rs_free_latest_dir()
    if rdir is None:
        raise HTTPException(404, "试运行目录不存在")
    path = rdir / "evidence" / event_id / filename
    if not path.is_file():
        raise HTTPException(404, "文件不存在")
    suffix = path.suffix.lower()
    media = {".png": "image/png", ".json": "application/json",
             ".geojson": "application/geo+json"}.get(suffix, "application/octet-stream")
    return FileResponse(path, media_type=media,
                        headers={"Cache-Control": "private, max-age=3600"})
