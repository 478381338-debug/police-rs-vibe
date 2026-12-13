"""遥感预警主动查漏：固定抽样框、分组抽样、盲审回执与规则反哺台账。

方案 1 的工程实现（docs/比赛方案/AI应用创新实施方案_20261209/方案1_遥感预警主动查漏.md）。

边界：
1. 候选单元只表示“有效观测但未告警”范围内的复查对象，不是违法概率；
2. 只使用当前发布批次、同版本掩膜和快照内证据 ID；后端核验每个引用；
3. 分组、分数和模型理由在盲审视图中不返回；只对评估端开放；
4. 数据缺口不得归为算法漏检；`data_uncovered` 单列，不计入算法漏检；
5. AgentArts 不可用时 C 组退回确定性规则，仍保留运行记录与失败类型。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Literal

import numpy as np
import rasterio
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from PIL import Image
from pydantic import BaseModel, Field
from rasterio.features import rasterize
from rasterio.transform import from_origin
from rasterio.warp import Resampling, reproject, transform_bounds, transform_geom
from scipy import ndimage
from shapely.geometry import box, mapping, shape
from shapely.ops import unary_union

from app import case_api, config, yantai_release

router = APIRouter(prefix="/api/yantai/missed-alert-audits", tags=["yantai-audit"])

AUDIT_DIR = config.DATA / "yantai_audits"
VERIFIED_BASE = config.DATA / "yantai_verified_2025_2026"
P07_DIR = config.DATA / "yantai_rs" / "p07_2023b"
P07_BBOX = [120.185, 37.125, 120.245, 37.175]
P07_BEFORE_DATE = "2023-11-02"
P07_AFTER_DATE = "2026-11-11"
SUPPRESSED_CANDIDATES = (
    config.DATA / "yantai_rs" / "p07_runs" / "20261201_filtered" / "suppressed_patches.geojson",
    config.DATA / "yantai_rs" / "p07_2023b" / "patches.geojson",
)

GRID_VERSION = "yt-audit-grid-100m-32651-v1"
GRID_ORIGIN = (200_000.0, 4_000_000.0)
GRID_CELL_M = 100.0
PIXEL_M = 10.0
MIN_VALID_RATIO = 0.70
RULE_VERSION = "yt-missed-alert-rules-v1"
RULES = {
    "grid_version": GRID_VERSION,
    "grid_cell_m": GRID_CELL_M,
    "analysis_pixel_m": PIXEL_M,
    "min_valid_ratio": MIN_VALID_RATIO,
    "signal_bsi_delta": 0.10,
    "signal_ndvi_drop": 0.10,
    "p07_red_gain": 0.05,
    "min_component_px": 1,
    "alarm_buffer_px": 1,
    "suppression_proximity_m": 100.0,
    "alarm_context_m": 500.0,
    "units_per_group": 10,
    "seed": 20261209,
    "budget_minutes": 120,
}
RULE_DIGEST = hashlib.sha256(
    json.dumps(RULES, sort_keys=True, ensure_ascii=False).encode("utf-8")
).hexdigest()[:12]

_CAUSE_CODES = {
    "suppression_false_negative": "压制误杀",
    "threshold_shortfall": "阈值不足",
    "data_uncovered": "数据未覆盖",
    "attribution_unclear": "归因不明",
}
_OUTCOMES = {"confirmed", "rejected", "insufficient"}
_GROUP_ORDER = ("A", "B", "B+", "C")
_GROUP_LABELS = {
    "A": "A 分层随机",
    "B": "B 规则排序",
    "B+": "B+ 上下文规则",
    "C": "C AgentArts/证据组合",
}
_UNIT_RE = re.compile(r"^MU-[0-9a-f]{12}$")
_AUDIT_RE = re.compile(r"^MAA-[0-9a-f]{12}$")
_OCCURRENCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,63}$")
_DOMAIN_RE = re.compile(r"^[a-z0-9_]+$")

_LOCK = threading.Lock()
_ACTIVE_BUILD: str | None = None


class AuditError(ValueError):
    """可预期的审计创建/回执错误。"""


@dataclass(frozen=True)
class Grid:
    left: float
    top: float
    width: int
    height: int
    res: float = PIXEL_M

    @property
    def right(self) -> float:
        return self.left + self.width * self.res

    @property
    def bottom(self) -> float:
        return self.top - self.height * self.res

    @property
    def transform(self):
        return from_origin(self.left, self.top, self.res, self.res)

    @property
    def cols(self) -> int:
        return int(round(self.width / (GRID_CELL_M / self.res)))

    @property
    def rows(self) -> int:
        return int(round(self.height / (GRID_CELL_M / self.res)))

    def cell_bounds(self, row: int, col: int) -> tuple[float, float, float, float]:
        left = self.left + col * GRID_CELL_M
        top = self.top - row * GRID_CELL_M
        return left, top - GRID_CELL_M, left + GRID_CELL_M, top

    def cell_id(self, row: int, col: int) -> str:
        return f"C{col:05d}_{row:05d}"

    def cell_at(self, x: float, y: float) -> tuple[int | None, int | None]:
        if not (self.left <= x < self.right and self.bottom < y <= self.top):
            return None, None
        col = int((x - self.left) // GRID_CELL_M)
        row = int((self.top - y) // GRID_CELL_M)
        if 0 <= row < self.rows and 0 <= col < self.cols:
            return row, col
        return None, None


class AuditCreateIn(BaseModel):
    release_id: str | None = Field(default=None, max_length=120)
    aoi: Literal["all", "mining_belt", "p07"] = "all"
    seed: int = Field(default=20261209, ge=0, le=2_000_000_000)
    budget_minutes: int = Field(default=120, ge=10, le=1440)
    units_per_group: int = Field(default=10, ge=1, le=50)
    use_agentarts: bool = False


class ReviewIn(BaseModel):
    unit_id: str = Field(min_length=8, max_length=80)
    outcome: Literal["confirmed", "rejected", "insufficient"]
    occurrence_id: str | None = Field(default=None, max_length=64)
    elapsed_seconds: float = Field(ge=1, le=7200)
    evidence_refs: list[str] = Field(default_factory=list, max_length=20)
    cause_code: str | None = Field(default=None, max_length=64)
    note: str | None = Field(default=None, max_length=2000)


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _sha256_bytes(*parts: bytes) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part)
    return digest.hexdigest()


def _pack_bits(array: np.ndarray) -> bytes:
    return np.packbits(np.ascontiguousarray(array, dtype=bool)).tobytes()


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _round(value: Any, digits: int = 4) -> float | None:
    number = _finite(value)
    return None if number is None else round(number, digits)


def _nanmean(values: np.ndarray) -> float | None:
    finite = values[np.isfinite(values)]
    return float(np.mean(finite)) if finite.size else None


def _safe_audit_id(audit_id: str) -> str:
    if not _AUDIT_RE.fullmatch(audit_id or ""):
        raise AuditError("审计编号不合法")
    return audit_id


@contextmanager
def _file_lock(path: Path, timeout: float = 30.0):
    """跨进程写锁；Redis 不可用时也可用。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    start = time.monotonic()
    fd: int | None = None
    while fd is None:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 180:
                    lock.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() - start > timeout:
                raise AuditError("审计文件正在被其他请求更新，请稍后重试")
            time.sleep(0.12)
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)
        try:
            lock.unlink(missing_ok=True)
        except OSError:
            pass


def _audit_path(audit_id: str) -> Path:
    return AUDIT_DIR / _safe_audit_id(audit_id) / "audit.json"


def _load_audit(audit_id: str) -> dict:
    path = _audit_path(audit_id)
    data = _read_json(path)
    if not data:
        raise AuditError("审计批次不存在")
    return data


def _save_audit(audit: dict) -> None:
    audit["updated_at"] = now_iso()
    _write_json(_audit_path(audit["audit_id"]), audit)


# ---------------------------------------------------------------------------
# 数据源与掩膜
# ---------------------------------------------------------------------------


def _read_suppressed() -> list[dict]:
    for path in SUPPRESSED_CANDIDATES:
        data = _read_json(path, {})
        features = data.get("features") or []
        if not features:
            continue
        items = []
        for index, feature in enumerate(features):
            props = feature.get("properties") or {}
            if not props.get("suppressed"):
                continue
            geom = props.get("geometry_utm") or feature.get("geometry")
            if not geom:
                continue
            items.append({
                "id": str(props.get("id") or f"SUP-{index + 1:03d}"),
                "geometry_utm": geom,
                "layer": props.get("layer"),
                "layer_reason": props.get("layer_reason"),
                "cropland_frac": _finite(props.get("cropland_frac")),
                "area_ha": _finite(props.get("area_ha")),
                "rule_score": _finite(props.get("rule_score")),
                "source": str(path.relative_to(config.ROOT)) if path.is_relative_to(config.ROOT) else str(path),
            })
        if items:
            return items
    return []


def _discover_sources(aoi: str) -> tuple[list[dict], list[dict]]:
    sources: list[dict] = []
    skipped: list[dict] = []
    if aoi in ("all", "mining_belt"):
        if not VERIFIED_BASE.is_dir():
            skipped.append({"kind": "verified_2025_2026", "reason": "目录不存在"})
        else:
            for directory in sorted(VERIFIED_BASE.glob("MINING-BELT-*")):
                if not directory.is_dir():
                    continue
                t0 = directory / "T0_2024_baseline.tif"
                t3 = directory / "T3_2026_latest.tif"
                if not (t0.is_file() and t3.is_file()):
                    skipped.append({"kind": "chip", "id": directory.name,
                                    "reason": "缺少 T0/T3 两期栅格"})
                    continue
                evidence = _read_json(directory / "evidence.json", {})
                phases = {p.get("phase"): p for p in evidence.get("phases") or []
                          if p.get("status") == "ok"}
                sources.append({
                    "kind": "verified",
                    "id": directory.name,
                    "directory": directory,
                    "t0": t0,
                    "t3": t3,
                    "t1": directory / "T1_2025_summer.tif",
                    "t2": directory / "T2_2025_autumn.tif",
                    "evidence": evidence,
                    "phases": phases,
                    "before_date": (phases.get("T0_2024_baseline") or {}).get("date"),
                    "after_date": (phases.get("T3_2026_latest") or {}).get("date"),
                })
    if aoi in ("all", "p07"):
        before = P07_DIR / "before.png"
        after = P07_DIR / "after.png"
        if before.is_file() and after.is_file():
            sources.append({
                "kind": "p07_pair",
                "id": "p07_2023b",
                "directory": P07_DIR,
                "before": before,
                "after": after,
                "before_date": P07_BEFORE_DATE,
                "after_date": P07_AFTER_DATE,
            })
        else:
            skipped.append({"kind": "p07_pair", "reason": "缺少 before/after 预览图"})
    return sources, skipped


def _source_bounds(source: dict) -> tuple[float, float, float, float]:
    if source["kind"] == "verified":
        with rasterio.open(source["t0"]) as dataset:
            if dataset.crs is None or dataset.crs.to_epsg() != 32651:
                raise AuditError(f"{source['id']} 不是 EPSG:32651")
            if abs(dataset.res[0] - PIXEL_M) > 1e-6 or abs(dataset.res[1] - PIXEL_M) > 1e-6:
                raise AuditError(f"{source['id']} 分辨率不是 10 m")
            b = dataset.bounds
            return float(b.left), float(b.bottom), float(b.right), float(b.top)
    west, south, east, north = P07_BBOX
    left, bottom, right, top = transform_bounds(
        "EPSG:4326", "EPSG:32651", west, south, east, north)
    return float(left), float(bottom), float(right), float(top)


def _build_global_grid(bounds: list[tuple[float, float, float, float]]) -> Grid:
    if not bounds:
        raise AuditError("没有可用的两期有效掩膜数据源")
    min_x = min(item[0] for item in bounds)
    min_y = min(item[1] for item in bounds)
    max_x = max(item[2] for item in bounds)
    max_y = max(item[3] for item in bounds)
    left = GRID_ORIGIN[0] + math.floor((min_x - GRID_ORIGIN[0]) / GRID_CELL_M) * GRID_CELL_M
    top = GRID_ORIGIN[1] + math.ceil((max_y - GRID_ORIGIN[1]) / GRID_CELL_M) * GRID_CELL_M
    width = int(math.ceil((max_x - left) / PIXEL_M))
    height = int(math.ceil((top - min_y) / PIXEL_M))
    width = int(math.ceil(width / (GRID_CELL_M / PIXEL_M)) * (GRID_CELL_M / PIXEL_M))
    height = int(math.ceil(height / (GRID_CELL_M / PIXEL_M)) * (GRID_CELL_M / PIXEL_M))
    return Grid(left=left, top=top, width=width, height=height)


def _stretch(rgb: np.ndarray) -> np.ndarray:
    """逐波段 2–98 百分位拉伸到 0–255。"""
    out = np.zeros(rgb.shape, dtype=np.uint8)
    for band in range(rgb.shape[2]):
        values = rgb[:, :, band].astype(np.float32)
        finite = values[np.isfinite(values)]
        if finite.size == 0:
            continue
        low, high = np.percentile(finite, [2, 98])
        if high <= low:
            high = low + 1.0
        out[:, :, band] = np.clip((values - low) / (high - low) * 255.0, 0, 255).astype(np.uint8)
    return out


def _paste(dst: np.ndarray, src: np.ndarray, row: int, col: int, *, mode: str = "overwrite") -> None:
    height, width = src.shape[:2]
    if row < 0 or col < 0 or row + height > dst.shape[0] or col + width > dst.shape[1]:
        raise AuditError("栅格与全局网格不对齐")
    view = dst[row:row + height, col:col + width]
    if mode == "or":
        view |= src
    elif mode == "max":
        np.maximum(view, src, out=view)
    elif mode == "nan_fill":
        mask = np.isfinite(src) & ~np.isfinite(view)
        view[mask] = src[mask]
    elif mode == "rgb_fill":
        mask = np.any(src != 0, axis=-1) & ~np.any(view != 0, axis=-1)
        view[mask] = src[mask]
    else:
        view[...] = src


def _offset(grid: Grid, source: dict) -> tuple[int, int]:
    left, _bottom, _right, top = _source_bounds(source)
    col = int(round((left - grid.left) / PIXEL_M))
    row = int(round((grid.top - top) / PIXEL_M))
    return row, col


def _bsi(bands: np.ndarray) -> np.ndarray:
    # TIF 波段顺序：B4(red), B3(green), B2(blue), B11(SWIR1), B8(NIR), B12(SWIR2)
    red, blue, swir, nir = bands[0], bands[2], bands[3], bands[4]
    denominator = swir + red + nir + blue
    with np.errstate(divide="ignore", invalid="ignore"):
        result = ((swir + red) - (nir + blue)) / denominator
    result[~np.isfinite(result) | (denominator <= 0)] = np.nan
    return result


def _ndvi(bands: np.ndarray) -> np.ndarray:
    red, nir = bands[0], bands[4]
    denominator = nir + red
    with np.errstate(divide="ignore", invalid="ignore"):
        result = (nir - red) / denominator
    result[~np.isfinite(result) | (denominator <= 0)] = np.nan
    return result


def _phase_signal(t0: np.ndarray, phase: np.ndarray, valid: np.ndarray) -> np.ndarray:
    delta_bsi = _bsi(phase) - _bsi(t0)
    delta_ndvi = _ndvi(phase) - _ndvi(t0)
    signal = (np.nan_to_num(delta_bsi, nan=-9.0) >= RULES["signal_bsi_delta"]) | (
        np.nan_to_num(delta_ndvi, nan=9.0) <= -RULES["signal_ndvi_drop"])
    return signal & valid


def _load_verified(source: dict, grid: Grid, arrays: dict) -> dict:
    with rasterio.open(source["t0"]) as dataset:
        t0 = dataset.read().astype(np.float32)
        transform = dataset.transform
        shape_t0 = t0.shape
    with rasterio.open(source["t3"]) as dataset:
        t3 = dataset.read().astype(np.float32)
        transform_t3 = dataset.transform
        shape_t3 = t3.shape
    if shape_t0 != shape_t3 or not np.allclose(
            np.array(transform)[:6], np.array(transform_t3)[:6], atol=1e-6):
        raise AuditError(f"{source['id']} 两期栅格网格不一致")
    if t0.shape[0] < 5:
        raise AuditError(f"{source['id']} 波段不足")
    valid_before = np.all(np.isfinite(t0) & (t0 > 0), axis=0)
    valid_after = np.all(np.isfinite(t3) & (t3 > 0), axis=0)
    valid = valid_before & valid_after
    signal = _phase_signal(t0, t3, valid)
    persistence = np.zeros_like(valid, dtype=np.uint8)
    persistence[signal] = 1
    phase_bits = np.zeros_like(valid, dtype=np.uint8)
    phase_bits[signal] |= 1  # bit0 = T3
    phases_with_signal = ["T3_2026_latest"]
    for tag, bit, key in (("T1_2025_summer", 2, "t1"), ("T2_2025_autumn", 4, "t2")):
        path = source.get(key)
        if not path or not Path(path).is_file():
            continue
        with rasterio.open(path) as dataset:
            phase = dataset.read().astype(np.float32)
        if phase.shape != t0.shape:
            continue
        phase_signal = _phase_signal(t0, phase, valid)
        persistence[phase_signal] += 1
        phase_bits[phase_signal] |= bit
        if phase_signal.any():
            phases_with_signal.append(tag)
    delta_bsi = _bsi(t3) - _bsi(t0)
    delta_ndvi = _ndvi(t3) - _ndvi(t0)
    rgb_before = _stretch(np.dstack([t0[0], t0[1], t0[2]]))
    rgb_after = _stretch(np.dstack([t3[0], t3[1], t3[2]]))
    row, col = _offset(grid, source)
    _paste(arrays["valid_before"], valid_before, row, col, mode="or")
    _paste(arrays["valid_after"], valid_after, row, col, mode="or")
    _paste(arrays["valid"], valid, row, col, mode="or")
    _paste(arrays["signal"], signal, row, col, mode="or")
    _paste(arrays["persistence"], persistence, row, col, mode="max")
    _paste(arrays["phase_bits"], phase_bits, row, col, mode="or")
    _paste(arrays["delta_bsi"], delta_bsi, row, col, mode="nan_fill")
    _paste(arrays["delta_ndvi"], delta_ndvi, row, col, mode="nan_fill")
    _paste(arrays["rgb_before"], rgb_before, row, col)
    _paste(arrays["rgb_after"], rgb_after, row, col)
    return {
        "id": source["id"],
        "kind": "verified",
        "valid_ratio": round(float(valid.mean()), 4),
        "before_date": source.get("before_date"),
        "after_date": source.get("after_date"),
        "phases": phases_with_signal,
        "persistence_basis": "T0 基线 vs T1/T2/T3",
        "mask_basis": "Sentinel-2 T0/T3 有效像元交集（波段>0 且有限）",
    }


def _reproject_band(source: np.ndarray, src_transform, dst_shape: tuple[int, int],
                    dst_transform, dst_crs: str = "EPSG:32651",
                    resampling: Resampling = Resampling.bilinear,
                    dst_nodata: float = 0.0) -> np.ndarray:
    destination = np.full(dst_shape, dst_nodata, dtype=np.float32)
    reproject(
        source=source.astype(np.float32),
        destination=destination,
        src_transform=src_transform,
        src_crs="EPSG:4326",
        dst_transform=dst_transform,
        dst_crs=dst_crs,
        resampling=resampling,
        dst_nodata=dst_nodata,
    )
    return destination


def _load_p07(source: dict, grid: Grid, arrays: dict) -> dict:
    before = np.asarray(Image.open(source["before"]).convert("RGB"), dtype=np.float32) / 255.0
    after = np.asarray(Image.open(source["after"]).convert("RGB"), dtype=np.float32) / 255.0
    if before.shape != after.shape:
        raise AuditError("P07 before/after 尺寸不一致")
    height, width = before.shape[:2]
    west, south, east, north = P07_BBOX
    src_transform = from_origin(west, north, (east - west) / width,
                                (north - south) / height)
    dst_shape = (grid.height, grid.width)
    bands_before = [_reproject_band(before[:, :, index], src_transform, dst_shape,
                                    grid.transform) for index in range(3)]
    bands_after = [_reproject_band(after[:, :, index], src_transform, dst_shape,
                                   grid.transform) for index in range(3)]
    valid_before = _reproject_band(before.sum(axis=2) > 0.02, src_transform, dst_shape,
                                   grid.transform, resampling=Resampling.nearest) > 0.5
    valid_after = _reproject_band(after.sum(axis=2) > 0.02, src_transform, dst_shape,
                                  grid.transform, resampling=Resampling.nearest) > 0.5
    valid = valid_before & valid_after
    footprint = _reproject_band(
        np.ones((height, width), dtype=np.float32), src_transform, dst_shape,
        grid.transform, resampling=Resampling.nearest) > 0.5
    red_gain = bands_after[0] - bands_before[0]
    brightness_gain = np.mean(bands_after, axis=0) - np.mean(bands_before, axis=0)
    signal = ((red_gain >= RULES["p07_red_gain"])
              | (brightness_gain >= RULES["p07_red_gain"])) & valid
    persistence = np.zeros_like(valid, dtype=np.uint8)
    persistence[signal] = 1
    phase_bits = np.zeros_like(valid, dtype=np.uint8)
    phase_bits[signal] |= 1
    rgb_before = np.dstack([np.clip(band * 255.0, 0, 255).astype(np.uint8)
                            for band in bands_before])
    rgb_after = np.dstack([np.clip(band * 255.0, 0, 255).astype(np.uint8)
                           for band in bands_after])
    _paste(arrays["valid_before"], valid_before, 0, 0, mode="or")
    _paste(arrays["valid_after"], valid_after, 0, 0, mode="or")
    _paste(arrays["valid"], valid, 0, 0, mode="or")
    _paste(arrays["signal"], signal, 0, 0, mode="or")
    _paste(arrays["persistence"], persistence, 0, 0, mode="max")
    _paste(arrays["phase_bits"], phase_bits, 0, 0, mode="or")
    _paste(arrays["delta_bsi"], red_gain, 0, 0, mode="nan_fill")
    _paste(arrays["delta_ndvi"], np.full_like(red_gain, np.nan), 0, 0, mode="nan_fill")
    _paste(arrays["rgb_before"], rgb_before, 0, 0, mode="rgb_fill")
    _paste(arrays["rgb_after"], rgb_after, 0, 0, mode="rgb_fill")
    return {
        "id": source["id"],
        "kind": "p07_pair",
        "valid_ratio": round(float(valid.sum()) / max(1, int(footprint.sum())), 4),
        "before_date": source["before_date"],
        "after_date": source["after_date"],
        "phases": ["T3_2026_latest"],
        "persistence_basis": "P07 产品双期（2023-11-02 vs 2026-11-11），仅一期变化",
        "mask_basis": "P07 双期渲染图非黑像元交集；云掩膜未单独提供",
    }


def _empty_arrays(grid: Grid) -> dict:
    shape = (grid.height, grid.width)
    return {
        "valid_before": np.zeros(shape, dtype=bool),
        "valid_after": np.zeros(shape, dtype=bool),
        "valid": np.zeros(shape, dtype=bool),
        "signal": np.zeros(shape, dtype=bool),
        "persistence": np.zeros(shape, dtype=np.uint8),
        "phase_bits": np.zeros(shape, dtype=np.uint8),
        "delta_bsi": np.full(shape, np.nan, dtype=np.float32),
        "delta_ndvi": np.full(shape, np.nan, dtype=np.float32),
        "rgb_before": np.zeros((*shape, 3), dtype=np.uint8),
        "rgb_after": np.zeros((*shape, 3), dtype=np.uint8),
    }


def _geometry_utm(geometry: dict | None):
    if not geometry:
        return None
    try:
        projected = transform_geom("EPSG:4326", "EPSG:32651", geometry)
        geom = shape(projected)
    except Exception:  # noqa: BLE001 - 单个坏几何不阻断整批
        return None
    if geom.is_empty:
        return None
    return geom.buffer(0) if not geom.is_valid else geom


def _geom_to_wgs84(geom) -> dict | None:
    if geom is None or geom.is_empty:
        return None
    try:
        return transform_geom("EPSG:32651", "EPSG:4326", mapping(geom))
    except Exception:  # noqa: BLE001
        return None


def _rasterize_geometries(geometries: Iterable, grid: Grid, *, buffer_m: float = 0.0) -> np.ndarray:
    shapes = []
    for geom in geometries:
        if geom is None or geom.is_empty:
            continue
        prepared = geom.buffer(buffer_m) if buffer_m else geom
        if not prepared.is_empty:
            shapes.append((mapping(prepared), 1))
    if not shapes:
        return np.zeros((grid.height, grid.width), dtype=bool)
    burned = rasterize(
        shapes,
        out_shape=(grid.height, grid.width),
        transform=grid.transform,
        fill=0,
        all_touched=False,
        dtype="uint8",
    )
    return burned.astype(bool)


def _release_events(release_id: str) -> tuple[dict, list[dict]]:
    try:
        detail = yantai_release.get_release(release_id)
    except (ValueError, LookupError) as exc:
        raise AuditError(f"发布批次不可用：{exc}") from exc
    events = (detail.get("events") or {}).get("items") or []
    return detail, events


def _load_small_candidates(release_id: str) -> tuple[list[dict], str | None]:
    """A1：读取 B5 未发布小斑候选（原生 20 m 尺度），仅作关联与压制标注。"""
    directory = yantai_release.release_dir(release_id)
    if directory is None:
        return [], "release_dir_missing"
    path = Path(directory) / "small_candidates.geojson"
    if not path.is_file():
        return [], "small_candidates_missing"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], f"small_candidates_invalid:{str(exc)[:80]}"
    items: list[dict] = []
    for feature in doc.get("features") or []:
        props = feature.get("properties") or {}
        geom = _geometry_utm(feature.get("geometry"))
        if geom is None or geom.is_empty:
            items.append({"candidate_id": props.get("candidate_id"),
                          "status": "geometry_unavailable"})
            continue
        native = _finite(props.get("area_px_ha"))
        projected = round(float(geom.area) / 10_000.0, 4)
        rel = (abs(projected - native) / native) if native else None
        items.append({
            "candidate_id": props.get("candidate_id"),
            "candidate_pool": props.get("candidate_pool") or "small_candidate",
            "area_native_ha": native,
            "area_projected_ha": projected,
            "area_rel_error": round(rel, 5) if rel is not None else None,
            "native_pixel_m": 20.0,
            "analysis_pixel_m": PIXEL_M,
            "geometry": geom,
            "status": "linked_pending_cell",
            "exclusion_role": "not_an_alarm",
            "suppression_reason": None,
        })
    return items, None


def _suppression_union(suppressed: list[dict]):
    geometries = []
    for item in suppressed:
        try:
            geom = shape(item["geometry_utm"])
        except Exception:  # noqa: BLE001
            continue
        if geom.is_empty:
            continue
        if not geom.is_valid:
            geom = geom.buffer(0)
        geometries.append(geom)
    return unary_union(geometries) if geometries else None


# ---------------------------------------------------------------------------
# 单元构建
# ---------------------------------------------------------------------------


class _DSU:
    def __init__(self):
        self.parent: dict[str, str] = {}

    def find(self, item: str) -> str:
        self.parent.setdefault(item, item)
        root = item
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[item] != root:
            self.parent[item], item = root, self.parent[item]
        return root

    def union(self, left: str, right: str) -> None:
        a, b = self.find(left), self.find(right)
        if a != b:
            self.parent[max(a, b)] = min(a, b)


def _edge_has_component(labels: np.ndarray, valid: np.ndarray, row: int, col: int,
                        row2: int, col2: int, component: int, size: int) -> bool:
    top = row * size
    left = col * size
    top2 = row2 * size
    left2 = col2 * size
    if row2 == row and col2 == col + 1:
        first = labels[top:top + size, left + size - 1]
        second = labels[top2:top2 + size, left2]
        first_valid = valid[top:top + size, left + size - 1]
        second_valid = valid[top2:top2 + size, left2]
    else:
        first = labels[top + size - 1, left:left + size]
        second = labels[top2, left2:left2 + size]
        first_valid = valid[top + size - 1, left:left + size]
        second_valid = valid[top2, left2:left2 + size]
    return bool(np.any((first == component) & (second == component)
                       & first_valid & second_valid))


def _build_units(grid: Grid, arrays: dict, suppressed: list[dict]) -> list[dict]:
    size = int(GRID_CELL_M / PIXEL_M)
    rows = grid.rows
    cols = grid.cols
    valid = arrays["valid"]
    signal = arrays["signal"]
    structure = np.array([[0, 1, 0], [1, 1, 1], [0, 1, 0]], dtype=np.uint8)
    labels, component_count = ndimage.label(signal, structure=structure)
    valid_blocks = valid.reshape(rows, size, cols, size)
    cell_valid = valid_blocks.sum(axis=(1, 3))
    cell_ratio = cell_valid / float(size * size)
    keep = (cell_ratio >= MIN_VALID_RATIO) & (cell_valid > 0)

    dominant = np.zeros((rows, cols), dtype=np.int32)
    kept_coords = list(zip(*np.where(keep)))
    for row, col in kept_coords:
        block = labels[row * size:(row + 1) * size, col * size:(col + 1) * size]
        block_valid = valid[row * size:(row + 1) * size, col * size:(col + 1) * size]
        values = block[(block > 0) & block_valid]
        if values.size == 0:
            continue
        counts = np.bincount(values, minlength=component_count + 1)
        counts[0] = 0
        dominant[row, col] = int(counts.argmax())

    dsu = _DSU()
    for row, col in kept_coords:
        dsu.find(grid.cell_id(row, col))
    for row, col in kept_coords:
        component = int(dominant[row, col])
        if component <= 0:
            continue
        for row2, col2 in ((row, col + 1), (row + 1, col)):
            if row2 >= rows or col2 >= cols or not keep[row2, col2]:
                continue
            if int(dominant[row2, col2]) != component:
                continue
            if _edge_has_component(labels, valid, row, col, row2, col2, component, size):
                dsu.union(grid.cell_id(row, col), grid.cell_id(row2, col2))

    groups: dict[str, list[tuple[int, int]]] = {}
    for row, col in kept_coords:
        root = dsu.find(grid.cell_id(row, col))
        groups.setdefault(root, []).append((row, col))

    suppression_geoms = []
    for item in suppressed:
        try:
            geom = shape(item["geometry_utm"])
        except Exception:  # noqa: BLE001
            continue
        suppression_geoms.append((item, geom if geom.is_valid else geom.buffer(0)))
    suppression_union = _suppression_union(suppressed)

    alarm_ids: list[str] = arrays.get("alarm_ids") or []
    alarm_geoms = arrays.get("alarm_geoms") or []

    units = []
    for cells in groups.values():
        cells.sort()
        cell_ids = [grid.cell_id(row, col) for row, col in cells]
        cell_boxes = [box(*grid.cell_bounds(row, col)) for row, col in cells]
        geometry = unary_union(cell_boxes)
        if geometry.is_empty:
            continue
        valid_pixels = int(sum(int(cell_valid[row, col]) for row, col in cells))
        ratio = valid_pixels / float(size * size * len(cells))
        row_min = int(min(row for row, _ in cells))
        col_min = int(min(col for _, col in cells))
        row_max = int(max(row for row, _ in cells))
        col_max = int(max(col for _, col in cells))
        top = row_min * size
        left = col_min * size
        bottom = (row_max + 1) * size
        right = (col_max + 1) * size
        block_valid = valid[top:bottom, left:right]
        block_signal = signal[top:bottom, left:right]
        block_persistence = arrays["persistence"][top:bottom, left:right]
        block_phase_bits = arrays["phase_bits"][top:bottom, left:right]
        block_delta_bsi = arrays["delta_bsi"][top:bottom, left:right]
        block_delta_ndvi = arrays["delta_ndvi"][top:bottom, left:right]
        valid_values = block_valid
        mean_delta_bsi = _round(_nanmean(block_delta_bsi[valid_values])) if valid_values.any() else None
        mean_delta_ndvi = _round(_nanmean(block_delta_ndvi[valid_values])) if valid_values.any() else None
        persistence_max = int(block_persistence[block_valid].max()) if block_valid.any() else 0
        persistence_mean = _round(np.mean(block_persistence[block_valid])) if block_valid.any() else 0.0
        signal_pixels = int(block_signal.sum())

        suppression_ids = []
        suppression_area = 0.0
        nearest_suppression = None
        if suppression_union is not None:
            for item, geom in suppression_geoms:
                if geom.is_empty:
                    continue
                distance = geometry.distance(geom)
                nearest_suppression = distance if nearest_suppression is None else min(
                    nearest_suppression, distance)
                if distance <= RULES["suppression_proximity_m"]:
                    suppression_ids.append(item["id"])
                try:
                    overlap = geometry.intersection(geom).area
                except Exception:  # noqa: BLE001 - 拓扑异常按无重叠处理
                    overlap = 0.0
                if overlap > 0:
                    suppression_area += overlap
                    if item["id"] not in suppression_ids:
                        suppression_ids.append(item["id"])
        alarm_id = None
        alarm_distance = None
        for event_id, alarm_geom in zip(alarm_ids, alarm_geoms):
            if alarm_geom is None or alarm_geom.is_empty:
                continue
            distance = geometry.distance(alarm_geom)
            if alarm_distance is None or distance < alarm_distance:
                alarm_distance = distance
                alarm_id = event_id

        if mean_delta_bsi is not None and mean_delta_ndvi is not None:
            margin = max(mean_delta_bsi - RULES["signal_bsi_delta"],
                         -mean_delta_ndvi - RULES["signal_ndvi_drop"])
        elif mean_delta_bsi is not None:
            margin = mean_delta_bsi - RULES["p07_red_gain"]
        else:
            margin = None
        unit_id = "MU-" + _sha256_bytes(
            (GRID_VERSION + "|" + ",".join(cell_ids)).encode("utf-8"))[:12]
        feature_refs = [
            f"grid:{GRID_VERSION}",
            "mask:valid_intersection",
            "mask:signal_low_threshold",
            f"image:{unit_id}:before",
            f"image:{unit_id}:after",
        ]
        for item_id in suppression_ids[:4]:
            feature_refs.append(f"suppression:{item_id}")
        if alarm_id and alarm_distance is not None and alarm_distance <= RULES["alarm_context_m"]:
            feature_refs.append(f"alarm:{alarm_id}")
        phase_hits = []
        if block_valid.any():
            bits = int(block_phase_bits[block_valid].max())
            if bits & 1:
                phase_hits.append("T3_2026_latest")
            if bits & 2:
                phase_hits.append("T1_2025_summer")
            if bits & 4:
                phase_hits.append("T2_2025_autumn")
        for tag in phase_hits:
            feature_refs.append(f"phase:{tag}")
        units.append({
            "unit_id": unit_id,
            "cell_ids": cell_ids,
            "cell_count": len(cells),
            "row_min": row_min,
            "col_min": col_min,
            "geometry_utm": mapping(geometry),
            "geometry_wgs84": _geom_to_wgs84(geometry),
            "valid_ratio": round(ratio, 4),
            "valid_area_ha": round(valid_pixels * (PIXEL_M * PIXEL_M) / 10_000.0, 3),
            "signal_pixels": signal_pixels,
            "persistence_max": persistence_max,
            "persistence_mean": persistence_mean,
            "phase_hits": phase_hits,
            "mean_delta_bsi": mean_delta_bsi,
            "mean_delta_ndvi": mean_delta_ndvi,
            "signal_margin": _round(margin),
            "suppression_ids": suppression_ids,
            "suppression_overlap_m2": round(suppression_area, 1),
            "nearest_suppression_m": _round(nearest_suppression, 1),
            "nearest_alarm_id": alarm_id,
            "nearest_alarm_m": _round(alarm_distance, 1),
            "feature_refs": feature_refs,
            "missing_features": ["road_change", "sensor_divergence"],
        })
    units.sort(key=lambda item: (item["row_min"], item["col_min"], item["unit_id"]))
    return units


# ---------------------------------------------------------------------------
# 特征、分组和假设
# ---------------------------------------------------------------------------


def _normalize(value: Any, values: list[float]) -> float:
    number = _finite(value)
    if number is None or not values:
        return 0.0
    low, high = min(values), max(values)
    if high <= low:
        return 0.5
    return max(0.0, min(1.0, (number - low) / (high - low)))


def _base_scores(units: list[dict]) -> None:
    suppression_values = [float(item["suppression_overlap_m2"] or 0) for item in units]
    margin_values = [float(item["signal_margin"]) for item in units
                     if _finite(item.get("signal_margin")) is not None]
    for item in units:
        suppression_norm = _normalize(item["suppression_overlap_m2"], suppression_values)
        margin_norm = _normalize(item.get("signal_margin"), margin_values)
        item["b_score"] = round(0.65 * suppression_norm + 0.35 * margin_norm, 4)
        distance = item.get("nearest_suppression_m")
        proximity = 1.0 / (1.0 + float(distance) / 200.0) if distance is not None else 0.0
        persistence = min(1.0, float(item.get("persistence_max") or 0) / 3.0)
        alarm_distance = item.get("nearest_alarm_m")
        alarm_context = (1.0 / (1.0 + float(alarm_distance) / 300.0)
                         if alarm_distance is not None else 0.0)
        item["bp_score"] = round(
            0.30 * proximity + 0.35 * persistence + 0.25 * margin_norm
            + 0.10 * alarm_context, 4)
        item["c_pool"] = (item.get("persistence_max") or 0) >= 2 or bool(
            item.get("suppression_ids"))


def _hypothesis_text(item: dict) -> dict:
    persistence = int(item.get("persistence_max") or 0)
    suppression = bool(item.get("suppression_ids"))
    margin = _finite(item.get("signal_margin"))
    counter_note = ""
    alarm_near = (item.get("nearest_alarm_id") is not None
                  and _finite(item.get("nearest_alarm_m")) is not None
                  and float(item["nearest_alarm_m"]) <= RULES["alarm_context_m"])
    if suppression and persistence >= 2:
        code = "H1_suppression_edge_persistent"
        question = ("该单元紧邻历史压制图斑且多期持续出现低门槛裸土/扰动信号。"
                    "请核对是否为采掘扩边或便道延伸；若为农田季节性翻耕，请用耕地反证否决。")
    elif suppression:
        code = "H2_suppression_edge"
        question = ("该单元位于历史压制图斑边缘或邻近范围内。"
                    "请核对压制原因是否仍成立，以及当期是否出现越过压制边界的延伸。")
    elif alarm_near and persistence >= 2:
        code = "H5_historical_edge_persistent"
        question = ("该单元邻近已发布告警的历史扰动边缘，且多期持续出现低门槛信号。"
                    "请核对是否为同一采掘面的扩边或便道延伸，并区分季节性裸土。")
    elif persistence >= 2:
        code = "H3_persistent_offrule"
        question = ("该单元不在常规告警内，但多期持续出现低门槛扰动信号。"
                    "请核对是否为未入规则的小型采掘、堆场或便道扩展。")
    elif margin is not None and margin >= -RULES["signal_bsi_delta"] * 0.2:
        code = "H4_threshold_borderline"
        question = ("该单元接近现有规则阈值边缘。"
                    "请核对低对比度扰动是否被阈值漏掉，并记录可复验的影像证据。")
    else:
        code = "A1_insufficient_evidence"
        question = "当前快照没有足够证据支持复查，请保持未入选并记录缺失项。"
    return {
        "hypothesis_code": code,
        "check_question": question,
        "counter_note": counter_note,
    }


def _local_hypotheses(units: list[dict], suppressed: list[dict]) -> dict[str, dict]:
    suppression_map = {item["id"]: item for item in suppressed}
    results = {}
    for item in units:
        refs = [f"grid:{GRID_VERSION}", "mask:valid_intersection",
                "mask:signal_low_threshold"]
        counter_refs: list[str] = []
        cropland = None
        for suppression_id in item.get("suppression_ids") or []:
            refs.append(f"suppression:{suppression_id}")
            source = suppression_map.get(suppression_id) or {}
            if _finite(source.get("cropland_frac")) is not None:
                cropland = max(cropland or 0.0, float(source["cropland_frac"]))
        alarm_id = item.get("nearest_alarm_id")
        alarm_m = _finite(item.get("nearest_alarm_m"))
        if alarm_id and alarm_m is not None and alarm_m <= RULES["alarm_context_m"]:
            refs.append(f"alarm:{alarm_id}")
        if item.get("persistence_max", 0) >= 2:
            refs.append("phase:multi_period")
        elif item.get("persistence_max", 0) == 1:
            counter_refs.append("phase:single_period")
        if item.get("mean_delta_bsi") is not None and item.get("mean_delta_ndvi") is not None:
            if item["mean_delta_bsi"] > 0 and item["mean_delta_ndvi"] >= 0:
                counter_refs.append("index:divergent")
        if cropland is not None and cropland >= 0.6 and (item.get("persistence_max") or 0) < 2:
            counter_refs.append("suppression:cropland_dominant")
        text = _hypothesis_text(item)
        code = text["hypothesis_code"]
        abstain = None
        if cropland is not None and cropland >= 0.6 and (item.get("persistence_max") or 0) < 2:
            code = "A2_farmland_counter_evidence"
            abstain = "压制图斑耕地占比≥0.6，优先按农田季节性变化反证"
        elif code == "A1_insufficient_evidence":
            abstain = "仅有低门槛信号，缺少压制边缘或多期持续证据"
        if not refs:
            abstain = "没有可核验的快照证据引用"
        results[item["unit_id"]] = {
            "hypothesis_code": code,
            "evidence_refs": refs if not abstain else [],
            "counter_refs": counter_refs,
            "check_question": text["check_question"],
            "abstain_reason": abstain,
            "requested_engine": "local_rules_v1",
            "actual_engine": "local_rules_v1",
            "status": "abstained" if abstain else "ok",
            "engine": "local_rules_v1",
        }
    return results


_HYPOTHESIS_CODES = {
    "H1_suppression_edge_persistent", "H2_suppression_edge",
    "H5_historical_edge_persistent", "H3_persistent_offrule",
    "H4_threshold_borderline", "A1_insufficient_evidence",
    "A2_farmland_counter_evidence",
}
_RUNTIME_CHUNK = 60
_RUNTIME_MAX_UNITS = 240


def _runtime_hypotheses(units: list[dict], suppressed: list[dict],
                        user: dict, audit_id: str,
                        fingerprint: str | None = None
                        ) -> tuple[dict[str, dict] | None, dict]:
    """可选的 AgentArts 调用；失败时返回 None，由本地规则兜底。

    A2：按 ≤60 个单元分批，全部单元共用同一请求指纹；超过 240 个时预先
    冻结共同评估子集并披露覆盖率。每批单独记录 run_id、耗时与状态；任何
    一批失败或空返回都标记 mixed，不能把回退结果算作纯云端对照。
    """
    if (os.getenv("POLICE_AUDIT_AGENTARTS", "0").strip().lower()
            not in {"1", "true", "yes", "on"}):
        return None, {"engine": "local_rules_v1", "reason": "POLICE_AUDIT_AGENTARTS 未开启",
                      "requested_engine": "agentarts_runtime"}
    try:
        from app import agent_runtime

        if not agent_runtime.remote_configured():
            return None, {"engine": "local_rules_v1", "reason": "AgentArts Runtime 未配置",
                          "requested_engine": "agentarts_runtime"}
        allowed_ids = {item["unit_id"] for item in units}
        frozen_subset = units[:_RUNTIME_MAX_UNITS]
        chunks = [frozen_subset[start:start + _RUNTIME_CHUNK]
                  for start in range(0, len(frozen_subset), _RUNTIME_CHUNK)]
        by_unit: dict[str, dict] = {}
        batch_meta: list[dict] = []
        rejected = {"duplicate": 0, "unknown_unit": 0, "invalid_code": 0,
                    "invalid_refs": 0, "out_of_range": 0, "cross_unit_ref": 0}
        for index, chunk in enumerate(chunks, start=1):
            payload = {
                "task": "missed_alert_evidence_combination",
                "fingerprint": fingerprint,
                "batch": index,
                "contract": {
                    "output": ("只返回 JSON 数组，每项包含 unit_id/hypothesis_code/"
                               "evidence_refs/counter_refs/check_question/abstain_reason"),
                    "rule": ("evidence_refs 只能使用该单元 available_refs 中的引用；"
                             "没有证据就 abstain，不得编造引用、日期或跨单元引用"),
                },
                "units": [{
                    "unit_id": item["unit_id"],
                    "valid_ratio": item["valid_ratio"],
                    "area_ha": item["valid_area_ha"],
                    "persistence_max": item["persistence_max"],
                    "mean_delta_bsi": item.get("mean_delta_bsi"),
                    "mean_delta_ndvi": item.get("mean_delta_ndvi"),
                    "suppression_ids": item.get("suppression_ids") or [],
                    "nearest_alarm_id": item.get("nearest_alarm_id"),
                    "nearest_alarm_m": item.get("nearest_alarm_m"),
                    "available_refs": item.get("feature_refs") or [],
                    "missing_features": item.get("missing_features") or [],
                } for item in chunk],
            }
            started = time.monotonic()
            try:
                instruction = ("你是漏检审计助手。只输出 JSON 数组，不要解释、"
                               "不要使用 Markdown 表格；每项必须含 unit_id、"
                               "hypothesis_code、evidence_refs、counter_refs、"
                               "check_question、abstain_reason。\n")
                result = agent_runtime.call_runtime(
                    instruction + json.dumps(payload, ensure_ascii=False), user)
                answer = result.answer or ""
                parsed = _extract_json_array(answer)
                latency = int((time.monotonic() - started) * 1000)
            except Exception as exc:  # noqa: BLE001 - 单批失败不阻断其余批次
                batch_meta.append({"batch": index, "units": len(chunk),
                                   "status": "failed",
                                   "reason": f"{type(exc).__name__}: {str(exc)[:160]}"})
                continue
            if not parsed:
                batch_meta.append({"batch": index, "units": len(chunk),
                                   "status": "unparsed", "run_id": result.run_id,
                                   "latency_ms": latency,
                                   "answer_excerpt": answer[:200]})
                continue
            accepted = 0
            chunk_ids = {item["unit_id"] for item in chunk}
            allowed_refs = {item["unit_id"]: set(item.get("feature_refs") or [])
                            for item in chunk}
            for item in parsed:
                if not isinstance(item, dict):
                    rejected["unknown_unit"] += 1
                    continue
                unit_id = str(item.get("unit_id") or "")
                if unit_id not in chunk_ids or unit_id not in allowed_ids:
                    rejected["unknown_unit"] += 1
                    continue
                if unit_id in by_unit:
                    rejected["duplicate"] += 1
                    continue
                code = str(item.get("hypothesis_code")
                           or "A1_insufficient_evidence")
                if code not in _HYPOTHESIS_CODES:
                    rejected["invalid_code"] += 1
                    code = "A1_insufficient_evidence"
                refs = [str(x) for x in (item.get("evidence_refs") or [])][:12]
                counters = [str(x) for x in (item.get("counter_refs") or [])][:8]
                valid_refs = [ref for ref in refs if ref in allowed_refs[unit_id]]
                valid_counters = [ref for ref in counters
                                  if ref in allowed_refs[unit_id]]
                rejected["invalid_refs"] += len(refs) - len(valid_refs)
                rejected["cross_unit_ref"] += sum(
                    1 for ref in refs if ref not in allowed_refs[unit_id]
                    and any(ref in other for other in allowed_refs.values()))
                abstain = item.get("abstain_reason")
                if not valid_refs and abstain is None:
                    abstain = "模型引用无法在该单元快照核验"
                by_unit[unit_id] = {
                    "hypothesis_code": code,
                    "evidence_refs": valid_refs,
                    "counter_refs": valid_counters,
                    "check_question": str(item.get("check_question") or "")[:500],
                    "abstain_reason": abstain,
                    "requested_engine": "agentarts_runtime",
                    "actual_engine": "agentarts_runtime",
                    "status": "abstained" if abstain else "ok",
                    "engine": "agentarts_runtime",
                    "agent_run_id": result.run_id,
                    "latency_ms": latency,
                    "contract_version": "maa-hypothesis-v2",
                }
                accepted += 1
            batch_meta.append({"batch": index, "units": len(chunk),
                               "status": "ok" if accepted else "empty",
                               "accepted": accepted, "run_id": result.run_id,
                               "latency_ms": latency})
        if not by_unit:
            return None, {"engine": "local_rules_v1",
                          "reason": "Runtime 未返回可核验单元",
                          "requested_engine": "agentarts_runtime",
                          "request_fingerprint": fingerprint,
                          "batches": batch_meta, "rejected": rejected}
        failed = any(item["status"] != "ok" for item in batch_meta)
        coverage = round(len(frozen_subset) / max(len(units), 1), 4)
        return by_unit, {
            "engine": "mixed_local_fallback" if failed else "agentarts_runtime",
            "requested_engine": "agentarts_runtime",
            "actual_engine": "mixed_local_fallback" if failed else "agentarts_runtime",
            "status": "mixed" if failed else "ok",
            "request_fingerprint": fingerprint,
            "unit_coverage": coverage,
            "frozen_units": len(frozen_subset),
            "total_units": len(units),
            "batches": batch_meta,
            "parsed": len(by_unit),
            "rejected": rejected,
        }
    except Exception as exc:  # noqa: BLE001 - 云端失败不阻断本地审计
        return None, {"engine": "local_rules_v1",
                      "reason": f"{type(exc).__name__}: {exc}"[:300],
                      "requested_engine": "agentarts_runtime",
                      "request_fingerprint": fingerprint}


def _extract_json_array(text: str) -> list | None:
    """从回答中提取 JSON 数组：容忍前后解释、代码围栏与嵌套括号。"""
    if not text:
        return None
    text = text.strip()
    candidates = [text]
    # 代码围栏
    for block in re.findall(r"```(?:json)?\s*(.*?)```", text, re.S):
        candidates.append(block.strip())
    # 逐个起点找平衡的 [...]，避免把解释里的 [x] 与真正 JSON 拼在一起。
    for start, char in enumerate(text):
        if char != "[":
            continue
        depth = 0
        in_string = False
        escape = False
        for index in range(start, len(text)):
            token = text[index]
            if in_string:
                if escape:
                    escape = False
                elif token == "\\":
                    escape = True
                elif token == '"':
                    in_string = False
                continue
            if token == '"':
                in_string = True
            elif token == "[":
                depth += 1
            elif token == "]":
                depth -= 1
                if depth == 0:
                    candidates.append(text[start:index + 1])
                    break
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            for key in ("hypotheses", "units", "items", "result"):
                if isinstance(value.get(key), list):
                    return value[key]
    return None


def _validate_hypothesis_refs(hypotheses: dict[str, dict], units: list[dict],
                              allowed: set[str] | None = None) -> None:
    """A2：引用必须属于该单元自身的快照集合，错引其他单元一律剔除。

    `allowed` 保留为显式覆盖集合，仅供旧调用/测试指定当前批次可用引用。
    """
    allowed_by_unit = {
        item["unit_id"]: (set(allowed) if allowed is not None
                          else set(item.get("feature_refs") or []))
        for item in units
    }
    for unit_id, item in hypotheses.items():
        allowed = allowed_by_unit.get(str(unit_id)) or set()
        valid_refs = [ref for ref in item.get("evidence_refs") or []
                      if ref in allowed]
        valid_counter = [ref for ref in item.get("counter_refs") or []
                         if ref in allowed]
        item["evidence_refs"] = valid_refs
        item["counter_refs"] = valid_counter
        if item.get("hypothesis_code") not in _HYPOTHESIS_CODES:
            item["hypothesis_code"] = "A1_insufficient_evidence"
        if not valid_refs and item.get("abstain_reason") is None:
            item["abstain_reason"] = "模型引用无法在该单元快照核验"


# ---------------------------------------------------------------------------
# 抽样
# ---------------------------------------------------------------------------


def _take(units: list[dict], count: int, key: str) -> list[dict]:
    ordered = sorted(units, key=lambda item: (-float(item.get(key) or 0),
                                              item["unit_id"]))
    return ordered[:count]


def _stratified_random(units: list[dict], count: int, seed: int) -> tuple[list[dict], dict]:
    strata = {"low": [], "mid": [], "high": []}
    for item in units:
        ratio = float(item["valid_ratio"])
        key = "low" if ratio < 0.8 else ("mid" if ratio < 0.9 else "high")
        strata[key].append(item)
    active = [key for key in ("low", "mid", "high") if strata[key]]
    if not active:
        return [], {}
    if count >= len(units):
        chosen = list(units)
        probabilities = {item["unit_id"]: 1.0 for item in chosen}
    else:
        total = len(units)
        raw = {key: count * len(strata[key]) / total for key in active}
        allocation = {key: int(math.floor(raw[key])) for key in active}
        remainder = count - sum(allocation.values())
        for key in sorted(active, key=lambda name: (-(raw[name] - allocation[name]), name)):
            if remainder <= 0:
                break
            allocation[key] += 1
            remainder -= 1
        rng = random.Random(seed)
        chosen = []
        probabilities = {}
        for key in active:
            take = min(allocation[key], len(strata[key]))
            sample = rng.sample(strata[key], take) if take else []
            probability = take / len(strata[key]) if take else 0.0
            for item in sample:
                item["stratum"] = key
                item["sampling_probability"] = round(probability, 6)
                probabilities[item["unit_id"]] = round(probability, 6)
            chosen.extend(sample)
        # 某个层不足时，从其他层按稳定顺序补足
        if len(chosen) < count:
            chosen_ids = {item["unit_id"] for item in chosen}
            for item in sorted(units, key=lambda entry: entry["unit_id"]):
                if len(chosen) >= count:
                    break
                if item["unit_id"] not in chosen_ids:
                    item["stratum"] = item.get("stratum") or "supplement"
                    item["sampling_probability"] = 1.0
                    probabilities[item["unit_id"]] = 1.0
                    chosen.append(item)
    return chosen, probabilities


def _c_stratum(unit: dict) -> str:
    """A3：C 组分层的业务含义（不是分数高低）。

    independent：有独立可核验依据且未被充分解释；
    conflicting：支持与反证同时存在；
    observation_gap：证据不足，需补观测；
    weak：只有低门槛信号。
    """
    hypothesis = unit.get("hypothesis") or {}
    if hypothesis.get("abstain_reason"):
        return "observation_gap"
    if hypothesis.get("evidence_refs") and hypothesis.get("counter_refs"):
        return "conflicting"
    if hypothesis.get("evidence_refs") and (
            (unit.get("persistence_max") or 0) >= 2
            or unit.get("nearest_alarm_id")):
        return "independent"
    if not hypothesis.get("evidence_refs"):
        return "observation_gap"
    return "weak"


def _take_layered(units: list[dict], count: int) -> list[dict]:
    """按 independent → conflicting → observation_gap → weak 分层，层内按
    bp_score 降序、unit_id 升序；不足时从下一层补足。"""
    order = ("independent", "conflicting", "observation_gap", "weak")
    buckets: dict[str, list[dict]] = {key: [] for key in order}
    for unit in units:
        buckets[_c_stratum(unit)].append(unit)
    chosen: list[dict] = []
    for key in order:
        ranked = sorted(buckets[key], key=lambda item: (
            -float(item.get("bp_score") or 0), item["unit_id"]))
        chosen.extend(ranked[:max(0, count - len(chosen))])
        if len(chosen) >= count:
            break
    return chosen


def _select_groups(units: list[dict], count: int, seed: int) -> dict[str, list[str]]:
    selected_a, _ = _stratified_random(units, count, seed)
    selected_b = _take(units, count, "b_score")
    selected_bp = _take(units, count, "bp_score")
    selected_c = _take_layered(units, count)
    return {
        "A": [item["unit_id"] for item in selected_a],
        "B": [item["unit_id"] for item in selected_b],
        "B+": [item["unit_id"] for item in selected_bp],
        "C": [item["unit_id"] for item in selected_c],
    }


# ---------------------------------------------------------------------------
# 冻结快照
# ---------------------------------------------------------------------------


def _snapshot_evidence(units: list[dict], suppressed: list[dict], events: list[dict],
                       release_id: str) -> set[str]:
    evidence = {f"grid:{GRID_VERSION}", f"release:{release_id}",
                "mask:valid_intersection", "mask:signal_low_threshold",
                "phase:multi_period", "phase:single_period",
                "suppression:cropland_dominant", "index:divergent"}
    for item in suppressed:
        evidence.add(f"suppression:{item['id']}")
    for event in events:
        if event.get("id"):
            evidence.add(f"alarm:{event['id']}")
    for item in units:
        evidence.update(item.get("feature_refs") or [])
    return evidence


def _build_audit(body: AuditCreateIn, user: dict) -> dict:
    release_id = (body.release_id or "").strip()
    if not release_id:
        release_id = str(yantai_release.latest().get("active_run_id") or "")
    if not release_id:
        raise AuditError("没有生效的发布批次，请先发布或显式传入 release_id")
    _detail, events = _release_events(release_id)
    sources, skipped = _discover_sources(body.aoi)
    if not sources:
        raise AuditError("当前批次没有可用的两期有效掩膜数据源（检查 verified chip 与 P07 双期）")
    bounds = [_source_bounds(source) for source in sources]
    grid = _build_global_grid(bounds)
    arrays = _empty_arrays(grid)
    domains = []
    for source in sources:
        if source["kind"] == "verified":
            domains.append(_load_verified(source, grid, arrays))
        elif source["kind"] == "p07_pair":
            domains.append(_load_p07(source, grid, arrays))

    suppressed = _read_suppressed()
    suppression_union = _suppression_union(suppressed)
    source_as_of = str((_detail.get("manifest") or {}).get("source_as_of") or "")[:10]
    alarm_geoms = []
    alarm_ids = []
    alarm_after_source = 0
    for event in events:
        geom = _geometry_utm(event.get("geometry"))
        if geom is None:
            continue
        observed = str(event.get("observed_at") or event.get("confirmed_date")
                       or "")[:10]
        # A1：不允许用批次截止日之后的告警回填早期抽样框。
        if source_as_of and observed and observed > source_as_of:
            alarm_after_source += 1
            continue
        alarm_ids.append(event.get("id") or "")
        alarm_geoms.append(geom)
    arrays["alarm_ids"] = alarm_ids
    arrays["alarm_geoms"] = alarm_geoms
    small_candidates, small_status = _load_small_candidates(release_id)

    alarm_exclusion = _rasterize_geometries(alarm_geoms, grid, buffer_m=PIXEL_M)
    valid_before = arrays["valid_before"].copy()
    valid_after = arrays["valid_after"].copy()
    valid_intersection = arrays["valid"].copy()
    valid = valid_intersection & ~alarm_exclusion
    signal = arrays["signal"] & valid
    suppression_signal = np.zeros_like(signal, dtype=bool)
    if suppression_union is not None:
        suppression_raster = _rasterize_geometries(
            [shape(item["geometry_utm"]) for item in suppressed
             if item.get("geometry_utm")], grid)
        suppression_signal = suppression_raster & valid
        signal |= suppression_signal
    arrays["valid"] = valid
    arrays["signal"] = signal

    if not valid.any():
        raise AuditError("两期有效掩膜交集为空，不能建立抽样框")

    units = _build_units(grid, arrays, suppressed)
    if not units:
        raise AuditError("没有满足 70% 有效覆盖的 100 m 网格，不能建立审计批次")

    # A1：10 m 分析网格关联 20 m 小斑；未发布候选只记关联，不能当正式告警排除。
    unit_by_cell: dict[str, dict] = {}
    for unit in units:
        for cell in unit["cell_ids"]:
            unit_by_cell[cell] = unit
    small_suppressed = 0
    small_linked = 0
    for item in small_candidates:
        geom = item.get("geometry")
        if geom is None:
            continue
        centroid = geom.centroid
        row, col = grid.cell_at(centroid.x, centroid.y)
        if row is None or col is None:
            item["status"] = "outside_grid"
            continue
        cell = grid.cell_id(row, col)
        item["cell_id"] = cell
        unit = unit_by_cell.get(cell)
        if unit is None:
            item["status"] = "cell_without_audit_unit"
        else:
            unit.setdefault("small_candidate_ids", []).append(
                item.get("candidate_id"))
            item["unit_id"] = unit["unit_id"]
            item["status"] = "linked_candidate"
            small_linked += 1
        if suppression_union is not None and geom.intersects(suppression_union):
            item["suppression_reason"] = "overlaps_known_suppression"
            small_suppressed += 1
        else:
            item["suppression_reason"] = "none"

    _base_scores(units)
    # A3：云端与四组共用同一资格集合（稳定排序后按预算截断），
    # 四组排序前 ID 差集必须为 0，且不按返回成功与否筛选。
    eligible_units = sorted(units, key=lambda item: str(item["unit_id"]))[
        :_RUNTIME_MAX_UNITS]
    eligible_ids = [str(item["unit_id"]) for item in eligible_units]
    # A2：请求指纹在调用云端之前计算并查重；相同输入命中已冻结批次时不再付费。
    mask_digest = _sha256_bytes(
        json.dumps({"grid": [grid.left, grid.top, grid.width, grid.height],
                    "rules": RULES}, sort_keys=True).encode("utf-8"),
        _pack_bits(valid_before),
        _pack_bits(valid_after),
        _pack_bits(valid),
        _pack_bits(signal),
        arrays["persistence"].tobytes(),
    )
    requested_engine = "agentarts_runtime" if body.use_agentarts else "local_rules_v1"
    model_config_digest = _sha256_bytes(json.dumps({
        "requested_engine": requested_engine,
        "model": os.getenv("POLICE_AGENT_MODEL")
        or os.getenv("AGENTARTS_MODEL") or "default",
        "policy": os.getenv("POLICE_AGENT_RUNTIME_MODE") or "auto",
    }, sort_keys=True).encode("utf-8"))[:16]
    signature_core = {
        "release_id": release_id,
        "mask_digest": mask_digest,
        "rule_version": RULE_VERSION,
        "rule_digest": RULE_DIGEST,
        "grid_version": GRID_VERSION,
        "seed": body.seed,
        "budget_minutes": body.budget_minutes,
        "units_per_group": body.units_per_group,
        "aoi": body.aoi,
    }
    # 兼容：纯本地请求沿用旧指纹；只有请求云端时才把引擎/模型配置纳入，
    # 使历史 MAA-39be9ec83529 等旧批次仍能被同一输入命中（只读复用）。
    if requested_engine != "local_rules_v1":
        signature_core["requested_engine"] = requested_engine
        signature_core["model_config_digest"] = model_config_digest
    signature = _sha256_bytes(json.dumps(signature_core,
                                         sort_keys=True).encode("utf-8"))
    audit_id = "MAA-" + signature[:12]
    existing = _read_json(_audit_path(audit_id)) if _AUDIT_RE.fullmatch(audit_id) else None
    if existing:
        return existing, False

    evidence_index = _snapshot_evidence(units, suppressed, events, release_id)
    hypotheses = _local_hypotheses(units, suppressed)
    runtime_meta = {"engine": "local_rules_v1", "reason": "未请求云端",
                    "requested_engine": requested_engine,
                    "request_fingerprint": signature,
                    "model_config_digest": model_config_digest}
    if body.use_agentarts:
        runtime, runtime_meta = _runtime_hypotheses(
            eligible_units, suppressed, user, audit_id=audit_id,
            fingerprint=signature)
        if runtime:
            hypotheses.update(runtime)
    _validate_hypothesis_refs(hypotheses, units)
    for item in units:
        hypothesis = hypotheses.get(item["unit_id"]) or {}
        item["hypothesis"] = hypothesis
        strength = 0.0
        if hypothesis.get("evidence_refs"):
            strength += 0.5
        if (item.get("persistence_max") or 0) >= 2:
            strength += 0.3
        if item.get("suppression_ids"):
            strength += 0.2
        alarm_m = _finite(item.get("nearest_alarm_m"))
        if item.get("nearest_alarm_id") and alarm_m is not None and alarm_m <= RULES["alarm_context_m"]:
            strength += 0.1
        if hypothesis.get("abstain_reason"):
            strength = min(strength, 0.2)
        item["c_score"] = round(strength, 4)

    groups = _select_groups(eligible_units, body.units_per_group, body.seed)
    # 差集只应出现在“截断未入选”方向：任何入选 ID 都不允许来自资格集合之外。
    eligible_set = set(eligible_ids)
    a3_diff = {group: sorted(set(ids) - eligible_set)[:20]
               for group, ids in groups.items()}
    selected_ids = set()
    for ids in groups.values():
        selected_ids.update(ids)
    selected = [item for item in units if item["unit_id"] in selected_ids]

    size_px = int(GRID_CELL_M / PIXEL_M)

    def _cell_count(mask: np.ndarray) -> int:
        return int((mask.reshape(grid.rows, size_px, grid.cols, size_px)
                    .sum(axis=(1, 3)) > 0).sum())

    cell_valid_count = valid_intersection.reshape(
        grid.rows, size_px, grid.cols, size_px).sum(axis=(1, 3))
    cell_valid = (cell_valid_count >= MIN_VALID_RATIO * size_px * size_px) \
        & (cell_valid_count > 0)
    cell_signal = signal.reshape(
        grid.rows, size_px, grid.cols, size_px).sum(axis=(1, 3)) > 0
    frame_stats = {
        "grid_cell_count": int(grid.rows * grid.cols),
        "kept_cell_count": int(sum(len(item["cell_ids"]) for item in units)),
        "unique_cell_count": len({cell for item in units
                                  for cell in item["cell_ids"]}),
        "unit_count": len(units),
        "cells_no_observation": int(np.sum(~(cell_valid_count > 0))),
        "cells_alarm_excluded": _cell_count(valid_intersection & alarm_exclusion),
        "cells_valid_no_signal": int(np.sum(cell_valid & ~cell_signal)),
        "cells_valid_signal": int(np.sum(cell_valid & cell_signal)),
        "cells_suppressed_signal": _cell_count(suppression_signal),
        "alarm_used": len(alarm_geoms),
        "alarm_after_source_excluded": alarm_after_source,
        "source_as_of": source_as_of or None,
        "valid_area_ha": round(float(valid.sum()) * PIXEL_M * PIXEL_M / 10_000.0, 2),
        "alarm_excluded_area_ha": round(
            float((valid_intersection & alarm_exclusion).sum())
            * PIXEL_M * PIXEL_M / 10_000.0, 2),
        "signal_pixels": int(signal.sum()),
        "signal_area_ha": round(float(signal.sum()) * PIXEL_M * PIXEL_M / 10_000.0, 2),
        "grid": {"origin": list(GRID_ORIGIN), "cell_m": GRID_CELL_M,
                 "analysis_pixel_m": PIXEL_M, "version": GRID_VERSION,
                 "crs": "EPSG:32651"},
        "domains": domains,
        "skipped_sources": skipped,
        "small_candidates": {
            "loaded": len(small_candidates),
            "linked_to_units": small_linked,
            "suppressed_overlap": small_suppressed,
            "status": small_status or "loaded",
            "native_pixel_m": 20.0,
            "analysis_pixel_m": PIXEL_M,
            "note": "未发布小斑只做关联与压制原因标注，不参与告警排除。",
        },
    }
    audit = {
        "schema": "yantai_missed_alert_audit/1",
        "audit_id": audit_id,
        "release_id": release_id,
        "release_source_as_of": (_detail.get("manifest") or {}).get("source_as_of"),
        "mask_digest": mask_digest,
        "rule_version": RULE_VERSION,
        "rule_digest": RULE_DIGEST,
        "grid_version": GRID_VERSION,
        "seed": body.seed,
        "budget_minutes": body.budget_minutes,
        "units_per_group": body.units_per_group,
        "aoi": body.aoi,
        "status": "frozen",
        "created_at": now_iso(),
        "created_by": {"id": user.get("id"), "name": user.get("display_name")
                       or user.get("username") or "unknown"},
        "frame": frame_stats,
        "groups": groups,
        "eligible_unit_ids": eligible_ids,
        "group_selection": {
            "eligible_total": len(eligible_ids),
            "selection_method": "stable_unit_id_then_fixed_layers",
            "id_diff_vs_eligible": a3_diff,
            "id_diff_zero": all(not diff for diff in a3_diff.values()),
            "note": "四组只从同一资格集合抽取；未入选单元不外推、不按云端成功与否补选。",
        },
        "group_labels": _GROUP_LABELS,
        "units": units,
        "selected_unit_ids": sorted(selected_ids),
        "evidence_index": sorted(evidence_index),
        "suppressed": suppressed,
        "runtime": runtime_meta,
        "review_state": {},
        "metrics": {},
        "notes": [
            "单元是有效未告警范围内的复查对象，不是违法概率。",
            "A 组概率仅随分层随机抽样写入；B/B+/C 不写抽样概率。",
            "盲审视图不返回分组、分数、假设和抽样概率。",
            "数据缺口（data_uncovered）不计入算法漏检。",
            "P07 双期掩膜来自渲染产品非黑像元，云掩膜未单独提供，需在正式评估前补充。",
        ],
    }
    _write_json(_audit_path(audit_id), audit)
    _write_json(AUDIT_DIR / audit_id / "units.geojson", {
        "type": "FeatureCollection",
        "name": f"missed_alert_units_{audit_id}",
        "features": [{
            "type": "Feature",
            "id": item["unit_id"],
            "geometry": item["geometry_wgs84"],
            "properties": {
                "unit_id": item["unit_id"],
                "valid_ratio": item["valid_ratio"],
                "valid_area_ha": item["valid_area_ha"],
                "cell_count": item["cell_count"],
                "group": next((group for group, ids in groups.items()
                               if item["unit_id"] in ids), None),
            },
        } for item in units if item.get("geometry_wgs84")],
    })
    _write_json(AUDIT_DIR / audit_id / "frame_summary.json", frame_stats)
    # A2：逐单元路由与批次汇总（请求状态互斥计数相加等于总数）。
    unit_routes = []
    status_counts = {"accepted": 0, "abstained": 0, "failed": 0,
                     "not_requested": 0, "excluded_budget": 0}
    for item in units:
        unit_id = item["unit_id"]
        hyp = hypotheses.get(unit_id) or {}
        requested = str(runtime_meta.get("requested_engine") or "local_rules_v1")
        actual = str(hyp.get("actual_engine")
                     or runtime_meta.get("actual_engine") or "local_rules_v1")
        if unit_id not in set(eligible_ids):
            status = "excluded_budget"
        elif requested == "local_rules_v1":
            status = "not_requested"
        elif hyp.get("status") in {"ok", "abstained"}:
            status = "accepted" if hyp.get("status") == "ok" else "abstained"
        else:
            # 请求了云端但该单元没有可核验回执 → 失败并回退本地规则。
            status = "failed"
        status_counts[status] += 1
        unit_routes.append({
            "unit_id": unit_id,
            "requested_engine": requested,
            "actual_engine": actual,
            "status": status,
            "fallback": bool(requested == "agentarts_runtime"
                             and actual == "local_rules_v1"),
            "agent_run_id": hyp.get("agent_run_id") or runtime_meta.get("run_id"),
            "latency_ms": hyp.get("latency_ms"),
            "contract_version": hyp.get("contract_version") or "maa-hypothesis-v2",
        })
    batch_summary = {
        "audit_id": audit_id,
        "units_total": len(units),
        "eligible_units": len(eligible_ids),
        "status_counts": status_counts,
        "status_sum": sum(status_counts.values()),
        "fallback_units": sum(1 for r in unit_routes if r["fallback"]),
        "batches": runtime_meta.get("batches") or [],
        "mixed": str(runtime_meta.get("status") or "") == "mixed",
        "note": "请求状态互斥计数必须等于单元总数；回退是附加维度，不并入成功数。",
    }
    _write_json(AUDIT_DIR / audit_id / "unit_routes.json",
                {"audit_id": audit_id, "items": unit_routes})
    _write_json(AUDIT_DIR / audit_id / "batch_summary.json", batch_summary)
    audit["unit_routes"] = unit_routes
    audit["batch_summary"] = batch_summary
    _write_json(AUDIT_DIR / audit_id / "evidence_index.json", sorted(evidence_index))
    _write_json(AUDIT_DIR / audit_id / "reviews.json", {"audit_id": audit_id, "items": []})
    _generate_previews(audit, arrays, grid)
    return audit, True


def _generate_previews(audit: dict, arrays: dict, grid: Grid) -> None:
    directory = AUDIT_DIR / audit["audit_id"] / "previews"
    directory.mkdir(parents=True, exist_ok=True)
    for item in audit["units"]:
        if item["unit_id"] not in set(audit["selected_unit_ids"]):
            continue
        bounds = shape(item["geometry_utm"]).bounds
        col0 = max(0, int((bounds[0] - grid.left) / PIXEL_M) - 8)
        col1 = min(grid.width, int((bounds[2] - grid.left) / PIXEL_M) + 8)
        row0 = max(0, int((grid.top - bounds[3]) / PIXEL_M) - 8)
        row1 = min(grid.height, int((grid.top - bounds[1]) / PIXEL_M) + 8)
        if col1 <= col0 or row1 <= row0:
            continue
        for kind, key in (("before", "rgb_before"), ("after", "rgb_after")):
            crop = arrays[key][row0:row1, col0:col1]
            if crop.size == 0:
                continue
            image = Image.fromarray(crop, mode="RGB")
            if image.width < 240 or image.height < 240:
                scale = max(240 / image.width, 240 / image.height)
                image = image.resize((max(1, int(image.width * scale)),
                                      max(1, int(image.height * scale))),
                                     Image.Resampling.NEAREST)
            image.save(directory / f"{item['unit_id']}_{kind}.png")


# ---------------------------------------------------------------------------
# 回执与指标
# ---------------------------------------------------------------------------


def _latest_reviews(items: list[dict]) -> dict[str, dict[str, dict]]:
    latest: dict[str, dict[str, dict]] = {}
    for item in items:
        unit_id = item.get("unit_id")
        reviewer_id = str(item.get("reviewer_id"))
        if not unit_id or not reviewer_id:
            continue
        current = latest.setdefault(unit_id, {}).get(reviewer_id)
        if current is None or int(item.get("version") or 0) >= int(current.get("version") or 0):
            latest[unit_id][reviewer_id] = item
    return latest


def _consensus(reviews: list[dict]) -> dict:
    """双人一致或第三人仲裁；结论或确认对象不一致都交仲裁。

    A4：旧实现只比较 outcome，两人都 confirmed 但 occurrence_id 不同也判
    agreed，会把跨格同一变化重复计数。现在按 (outcome, occurrence_id) 投票，
    未达成多数时显式 needs_adjudication，不以最后一条代替裁决。
    """
    if not reviews:
        return {"state": "pending", "outcome": None, "reviews": 0}
    if len(reviews) == 1:
        item = reviews[0]
        return {"state": "provisional", "outcome": item["outcome"],
                "reviews": 1, "review": item}
    counts: dict[tuple, list[dict]] = {}
    for item in reviews:
        key = (item["outcome"], item.get("occurrence_id"))
        counts.setdefault(key, []).append(item)
    best = max(len(value) for value in counts.values())
    winners = [key for key, value in counts.items() if len(value) == best]
    if len(winners) == 1 and best >= 2:
        winner = winners[0]
        selected = counts[winner]
        return {"state": "agreed", "outcome": winner[0],
                "occurrence_id": winner[1], "reviews": len(reviews),
                "review": selected[-1]}
    return {"state": "needs_adjudication", "outcome": None,
            "reviews": len(reviews)}


def _rule_feedback(audit: dict, latest: dict[str, dict[str, dict]]) -> dict:
    units = {item["unit_id"]: item for item in audit["units"]}
    buckets: dict[str, dict] = {}
    for unit_id, grouped in latest.items():
        reviews = list(grouped.values())
        consensus = _consensus(reviews)
        if consensus.get("state") != "agreed" or consensus.get("outcome") != "confirmed":
            continue
        review = consensus.get("review") or {}
        cause = review.get("cause_code") or "attribution_unclear"
        bucket = buckets.setdefault(cause, {
            "cause_code": cause,
            "cause_label": _CAUSE_CODES.get(cause, cause),
            "count": 0,
            "unit_ids": [],
            "occurrences": [],
            "evidence_refs": [],
            "not_algorithm_miss": cause == "data_uncovered",
        })
        bucket["count"] += 1
        bucket["unit_ids"].append(unit_id)
        if review.get("occurrence_id"):
            bucket["occurrences"].append(review["occurrence_id"])
        bucket["evidence_refs"].extend(review.get("evidence_refs") or [])
    for bucket in buckets.values():
        bucket["unit_ids"] = sorted(set(bucket["unit_ids"]))
        bucket["occurrences"] = sorted(set(bucket["occurrences"]))
        bucket["evidence_refs"] = sorted(set(bucket["evidence_refs"]))[:20]
        cause = bucket["cause_code"]
        unit_margins = [
            _finite((units.get(unit_id) or {}).get("signal_margin"))
            for unit_id in bucket["unit_ids"]
        ]
        unit_margins = [value for value in unit_margins if value is not None]
        if cause == "suppression_false_negative":
            bucket["proposed_change"] = {
                "kind": "suppression_exception",
                "value": "复核确认压制误杀；需用同版本压制几何做反事实复跑，确认放宽条件",
                "requires": "跨区跨期离线回归 + 误报护栏",
            }
        elif cause == "threshold_shortfall":
            bucket["proposed_change"] = {
                "kind": "threshold_relaxation_candidate",
                "value": ("复核确认阈值不足；候选单元 signal_margin 中位数 "
                          f"{round(float(np.median(unit_margins)), 4) if unit_margins else None}"),
                "requires": "开发集冻结阈值 + 跨区跨期回归",
            }
        elif cause == "data_uncovered":
            bucket["proposed_change"] = {
                "kind": "observation_or_mask_gap",
                "value": "补观测/补掩膜，不修改算法阈值",
                "requires": "下一批次复观",
            }
        else:
            bucket["proposed_change"] = {
                "kind": "manual_attribution",
                "value": "维持原配置，人工继续归因",
                "requires": "补充材料",
            }
        bucket["false_positive_risk"] = "未复验；不得直接上线"
    return {
        "rule_version": audit.get("rule_version"),
        "rule_digest": audit.get("rule_digest"),
        "items": sorted(buckets.values(), key=lambda item: item["cause_code"]),
        "note": "台账只记录证据、拟修改配置与误报风险；离线回归通过后由现有发布流程批准。",
    }


def _metrics(audit: dict, reviews: list[dict]) -> dict:
    """A4：正式指标只用双人一致或已仲裁项；单人结果只计进度。

    每组按冻结次序累加该单元全部解译员实际耗时，达到 budget_minutes 即停止；
    跨组共用单元在各组分别计时，项目总耗时另行去重。
    """
    latest = _latest_reviews(reviews)
    units = {item["unit_id"]: item for item in audit["units"]}
    budget = float(audit.get("budget_minutes") or 0)
    result = {}
    for group in _GROUP_ORDER:
        ids = audit["groups"].get(group) or []
        reviewed = 0
        provisional = 0
        needs_adjudication = 0
        confirmed_units = 0
        elapsed_seconds = 0.0
        within_budget = 0
        budget_exhausted = False
        person_seconds: list[float] = []
        occurrences = set()
        causes: dict[str, int] = {}
        algorithm_misses = 0
        for unit_id in ids:
            unit_reviews = list((latest.get(unit_id) or {}).values())
            unit_seconds = sum(float(item.get("elapsed_seconds") or 0)
                               for item in unit_reviews)
            if budget and (elapsed_seconds + unit_seconds) / 60.0 > budget + 1e-9:
                budget_exhausted = True
                break
            consensus = _consensus(unit_reviews)
            if consensus["state"] == "pending":
                continue
            if consensus["state"] == "provisional":
                provisional += 1
                continue
            if consensus["state"] == "needs_adjudication":
                needs_adjudication += 1
                continue
            # 只统计双人一致/已仲裁项。
            reviewed += 1
            within_budget += 1
            elapsed_seconds += unit_seconds
            person_seconds.append(unit_seconds)
            if consensus["outcome"] != "confirmed":
                continue
            confirmed_units += 1
            review = consensus.get("review") or {}
            cause = review.get("cause_code") or "attribution_unclear"
            causes[cause] = causes.get(cause, 0) + 1
            if cause in ("suppression_false_negative", "threshold_shortfall"):
                algorithm_misses += 1
            occurrence = review.get("occurrence_id") or f"unit:{unit_id}"
            occurrences.add(occurrence)
        area_ha = round(sum(float((units.get(unit_id) or {}).get("valid_area_ha") or 0)
                            for unit_id in ids), 2)
        elapsed_minutes = round(elapsed_seconds / 60.0, 2)
        result[group] = {
            "selected": len(ids),
            "reviewed": reviewed,
            "provisional_reviews": provisional,
            "needs_adjudication": needs_adjudication,
            "confirmed_units": confirmed_units,
            "unique_occurrences": len(occurrences),
            "algorithm_misses": algorithm_misses,
            "cause_counts": causes,
            "elapsed_minutes": elapsed_minutes,
            "budget_minutes": budget or None,
            "within_budget_reviews": within_budget,
            "budget_exhausted": budget_exhausted,
            "per_100_reviews": round(100.0 * len(occurrences) / reviewed, 2)
            if reviewed else None,
            "per_100_person_hours": round(6000.0 * len(occurrences) / elapsed_minutes, 2)
            if elapsed_minutes else None,
            "covered_area_ha": area_ha,
        }
    # 项目总耗时按实际工作去重：同一单元跨组只计一次。
    unit_seconds: dict[str, float] = {}
    for unit_id, grouped in latest.items():
        unit_seconds[unit_id] = sum(float(item.get("elapsed_seconds") or 0)
                                    for item in grouped.values())
    result["project_minutes_deduped"] = round(sum(unit_seconds.values()) / 60.0, 2)
    other_occurrences = set()
    for group in ("A", "B", "B+"):
        for unit_id in audit["groups"].get(group) or []:
            unit_reviews = list((latest.get(unit_id) or {}).values())
            consensus = _consensus(unit_reviews)
            if consensus["state"] == "agreed" and consensus["outcome"] == "confirmed":
                review = consensus.get("review") or {}
                other_occurrences.add(review.get("occurrence_id") or f"unit:{unit_id}")
    c_occurrences = set()
    for unit_id in audit["groups"].get("C") or []:
        unit_reviews = list((latest.get(unit_id) or {}).values())
        consensus = _consensus(unit_reviews)
        if consensus["state"] == "agreed" and consensus["outcome"] == "confirmed":
            review = consensus.get("review") or {}
            c_occurrences.add(review.get("occurrence_id") or f"unit:{unit_id}")
    result["C"]["unique_vs_other_groups"] = len(c_occurrences - other_occurrences)
    result["rule_feedback"] = _rule_feedback(audit, latest)
    result["status"] = "closed" if audit.get("status") == "closed" else "open"
    result["metric_scope"] = {
        "level": "unit_review_consensus",
        "rule": "仅双人一致或第三人仲裁；单人暂定只计进度",
        "dedupe": "cross_unit_same_occurrence_id",
        "version": "maa-metrics-v2",
    }
    return result


def _progress(audit: dict, reviews: list[dict]) -> dict:
    latest = _latest_reviews(reviews)
    selected = audit.get("selected_unit_ids") or []
    states = {"pending": 0, "provisional": 0, "agreed": 0, "needs_adjudication": 0}
    for unit_id in selected:
        consensus = _consensus(list((latest.get(unit_id) or {}).values()))
        states[consensus["state"]] = states.get(consensus["state"], 0) + 1
    return {"selected": len(selected), **states}


def _append_review(audit: dict, body: ReviewIn, user: dict) -> dict:
    if audit.get("status") == "closed":
        raise AuditError("审计批次已关闭，不能再提交回执")
    if body.unit_id not in set(audit.get("selected_unit_ids") or []):
        raise AuditError("该单元不在本批次抽样清单内")
    unit = next((item for item in audit["units"] if item["unit_id"] == body.unit_id), None)
    if unit is None:
        raise AuditError("审计单元不存在")
    if body.outcome not in _OUTCOMES:
        raise AuditError("回执结论不合法")
    cause = body.cause_code
    if body.outcome == "confirmed":
        if not body.occurrence_id or not _OCCURRENCE_RE.fullmatch(body.occurrence_id):
            raise AuditError("确认线索必须给出合法的 occurrence_id（3–64 位）")
        if cause not in _CAUSE_CODES:
            raise AuditError("确认线索必须给出原因码")
        if not body.evidence_refs:
            raise AuditError("确认线索必须至少引用一条快照证据")
    else:
        if body.occurrence_id:
            raise AuditError("非确认回执不应填写 occurrence_id")
        if cause:
            raise AuditError("非确认回执不应填写原因码")
    allowed = set(audit.get("evidence_index") or [])
    invalid = [ref for ref in body.evidence_refs if ref not in allowed]
    if invalid:
        raise AuditError(f"证据引用不在当前快照内：{invalid[:3]}")
    path = AUDIT_DIR / audit["audit_id"] / "reviews.json"
    with _file_lock(path):
        data = _read_json(path, {"audit_id": audit["audit_id"], "items": []})
        items = data.setdefault("items", [])
        reviewer_id = str(user.get("id") or user.get("username") or "unknown")
        previous = [item for item in items
                    if item.get("unit_id") == body.unit_id
                    and str(item.get("reviewer_id")) == reviewer_id]
        version = max([int(item.get("version") or 0) for item in previous], default=0) + 1
        record = {
            "review_id": "RV-" + _sha256_bytes(json.dumps({
                "audit_id": audit["audit_id"], "unit_id": body.unit_id,
                "reviewer_id": reviewer_id, "version": version,
                "at": now_iso(),
            }, sort_keys=True).encode("utf-8"))[:12],
            "audit_id": audit["audit_id"],
            "unit_id": body.unit_id,
            "reviewer_id": reviewer_id,
            "reviewer_name": user.get("display_name") or user.get("username") or "unknown",
            "outcome": body.outcome,
            "occurrence_id": body.occurrence_id,
            "elapsed_seconds": round(float(body.elapsed_seconds), 1),
            "evidence_refs": sorted(set(body.evidence_refs)),
            "cause_code": cause,
            "note": body.note,
            "version": version,
            "created_at": now_iso(),
        }
        items.append(record)
        data["updated_at"] = now_iso()
        _write_json(path, data)
    all_reviews = _read_json(path, {"items": []}).get("items", [])
    audit["review_state"] = _progress(audit, all_reviews)
    audit["metrics"] = _metrics(audit, all_reviews)
    if audit["review_state"].get("pending", 0) == 0:
        audit["status"] = "reviewed"
    elif audit["status"] == "frozen":
        audit["status"] = "reviewing"
    _save_audit(audit)
    try:
        from app import case_store

        case_store.record_audit(user, "missed_alert_review", "audit_unit",
                                f"{audit['audit_id']}/{body.unit_id}", {
                                    "outcome": body.outcome,
                                    "cause_code": cause,
                                    "occurrence_id": body.occurrence_id,
                                    "elapsed_seconds": body.elapsed_seconds,
                                })
    except Exception:  # noqa: BLE001 - 审计失败不回滚已保存回执
        pass
    return record


# ---------------------------------------------------------------------------
# 视图
# ---------------------------------------------------------------------------


def _public_unit(item: dict, *, design: bool) -> dict:
    payload = {
        "unit_id": item["unit_id"],
        "cell_ids": item["cell_ids"],
        "cell_count": item["cell_count"],
        "geometry": item.get("geometry_wgs84"),
        "valid_ratio": item["valid_ratio"],
        "valid_area_ha": item["valid_area_ha"],
        "signal_pixels": item.get("signal_pixels"),
        "feature_refs": item.get("feature_refs") or [],
        "missing_features": item.get("missing_features") or [],
        "images": {
            "before": f"/api/yantai/missed-alert-audits/__AUDIT__/units/{item['unit_id']}/before",
            "after": f"/api/yantai/missed-alert-audits/__AUDIT__/units/{item['unit_id']}/after",
        },
    }
    if design:
        payload.update({
            "groups": [group for group, ids in (item.get("_groups") or {}).items()
                       if item["unit_id"] in ids],
            "stratum": item.get("stratum"),
            "sampling_probability": item.get("sampling_probability"),
            "b_score": item.get("b_score"),
            "bp_score": item.get("bp_score"),
            "c_score": item.get("c_score"),
            "persistence_max": item.get("persistence_max"),
            "persistence_mean": item.get("persistence_mean"),
            "mean_delta_bsi": item.get("mean_delta_bsi"),
            "mean_delta_ndvi": item.get("mean_delta_ndvi"),
            "signal_margin": item.get("signal_margin"),
            "suppression_ids": item.get("suppression_ids") or [],
            "suppression_overlap_m2": item.get("suppression_overlap_m2"),
            "nearest_suppression_m": item.get("nearest_suppression_m"),
            "nearest_alarm_id": item.get("nearest_alarm_id"),
            "nearest_alarm_m": item.get("nearest_alarm_m"),
            "hypothesis": item.get("hypothesis"),
        })
    return payload


def _public_audit(audit: dict, *, design: bool, reviews: list[dict] | None = None,
                  unit_filter: set[str] | None = None,
                  user_id: str | None = None) -> dict:
    reviews = reviews or []
    latest = _latest_reviews(reviews)
    groups = audit.get("groups") or {}
    units = []
    for item in audit["units"]:
        if item["unit_id"] not in set(audit.get("selected_unit_ids") or []):
            continue
        if unit_filter is not None and item["unit_id"] not in unit_filter:
            continue
        enriched = dict(item)
        enriched["_groups"] = groups
        payload = _public_unit(enriched, design=design)
        payload["images"] = {
            key: url.replace("__AUDIT__", audit["audit_id"])
            for key, url in payload["images"].items()
        }
        unit_reviews = list((latest.get(item["unit_id"]) or {}).values())
        consensus = _consensus(unit_reviews)
        payload["review"] = {
            "state": consensus["state"],
            "outcome": consensus["outcome"],
            "reviews": consensus["reviews"],
        }
        payload["my_review"] = next(
            (record for record in unit_reviews
             if str(record.get("reviewer_id")) == str(user_id)),
            None) if not design and user_id else None
        units.append(payload)
    if design:
        units.sort(key=lambda item: (-(item.get("c_score") or 0), item["unit_id"]))
    else:
        units.sort(key=lambda item: _sha256_bytes(
            (audit["audit_id"] + item["unit_id"]).encode("utf-8")))
    payload = {
        "audit_id": audit["audit_id"],
        "release_id": audit["release_id"],
        "release_source_as_of": audit.get("release_source_as_of"),
        "mask_digest": audit["mask_digest"],
        "rule_version": audit["rule_version"],
        "rule_digest": audit.get("rule_digest"),
        "grid_version": audit["grid_version"],
        "seed": audit["seed"],
        "budget_minutes": audit["budget_minutes"],
        "units_per_group": audit["units_per_group"],
        "aoi": audit.get("aoi"),
        "status": audit.get("status"),
        "created_at": audit.get("created_at"),
        "created_by": audit.get("created_by"),
        "frame": audit.get("frame"),
        "progress": _progress(audit, reviews),
        "units": units,
        "notes": audit.get("notes") or [],
        "blind": not design,
        "evidence_index": audit.get("evidence_index") if design else None,
    }
    if design:
        payload["groups"] = groups
        payload["group_labels"] = audit.get("group_labels")
        payload["metrics"] = _metrics(audit, reviews) if reviews else audit.get("metrics")
        payload["runtime"] = audit.get("runtime")
    else:
        payload["review_guide"] = {
            "outcomes": ["confirmed", "rejected", "insufficient"],
            "cause_codes": _CAUSE_CODES,
            "rule": "盲审视图不显示分组、分数和模型理由；确认线索必须填写 occurrence_id 与原因码。",
        }
    return payload


def _can_design(user: dict) -> bool:
    return (user or {}).get("role") in ("admin", "commander")


def _list_audits(user: dict, limit: int = 20) -> list[dict]:
    items = []
    if not AUDIT_DIR.is_dir():
        return items
    for directory in AUDIT_DIR.iterdir():
        if not directory.is_dir():
            continue
        audit = _read_json(directory / "audit.json")
        if not audit:
            continue
        reviews = _read_json(directory / "reviews.json", {"items": []}).get("items", [])
        items.append({
            "audit_id": audit["audit_id"],
            "release_id": audit["release_id"],
            "status": audit.get("status"),
            "created_at": audit.get("created_at"),
            "aoi": audit.get("aoi"),
            "unit_count": len(audit.get("units") or []),
            "selected_count": len(audit.get("selected_unit_ids") or []),
            "progress": _progress(audit, reviews),
            "metrics_available": bool(audit.get("metrics")),
        })
    items.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return items[:limit]


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


@router.post("")
def create_audit(body: AuditCreateIn, request: Request):
    user = case_api.current_user(request)
    case_api._require_role(user, "admin", "commander")
    if not body.release_id:
        body.release_id = str(yantai_release.latest().get("active_run_id") or "") or None
    try:
        audit, created = _build_audit(body, user)
    except AuditError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "created": created, "audit": _public_audit(
        audit, design=True, reviews=[],
        user_id=str(user.get("id") or user.get("username") or ""))}


@router.get("")
def list_audits(request: Request, limit: int = Query(default=20, ge=1, le=100)):
    user = case_api.current_user(request)
    case_api._require_role(user, "admin", "commander", "reviewer")
    items = _list_audits(user, limit)
    return {"ok": True, "count": len(items), "items": items}


@router.get("/{audit_id}")
def get_audit(audit_id: str, request: Request, view: str = Query(default="queue")):
    user = case_api.current_user(request)
    case_api._require_role(user, "admin", "commander", "reviewer")
    try:
        audit = _load_audit(audit_id)
    except AuditError as exc:
        raise HTTPException(404, str(exc)) from exc
    reviews = _read_json(AUDIT_DIR / audit["audit_id"] / "reviews.json",
                         {"items": []}).get("items", [])
    design = _can_design(user) and view == "design"
    return {"ok": True, "audit": _public_audit(
        audit, design=design, reviews=reviews,
        user_id=str(user.get("id") or user.get("username") or ""))}


@router.post("/{audit_id}/reviews")
def create_review(audit_id: str, body: ReviewIn, request: Request):
    user = case_api.current_user(request)
    case_api._require_role(user, "admin", "commander", "reviewer")
    try:
        audit = _load_audit(audit_id)
        record = _append_review(audit, body, user)
        reviews = _read_json(AUDIT_DIR / audit["audit_id"] / "reviews.json",
                             {"items": []}).get("items", [])
    except AuditError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "review": record,
            "progress": _progress(audit, reviews),
            "metrics": _metrics(audit, reviews) if _can_design(user) else None}


@router.post("/{audit_id}/close")
def close_audit(audit_id: str, request: Request):
    user = case_api.current_user(request)
    case_api._require_role(user, "admin")
    try:
        audit = _load_audit(audit_id)
    except AuditError as exc:
        raise HTTPException(404, str(exc)) from exc
    if audit.get("status") == "closed":
        return {"ok": True, "audit_id": audit["audit_id"], "status": "closed"}
    reviews = _read_json(AUDIT_DIR / audit["audit_id"] / "reviews.json",
                         {"items": []}).get("items", [])
    audit["status"] = "closed"
    audit["closed_at"] = now_iso()
    audit["closed_by"] = user.get("username")
    audit["review_state"] = _progress(audit, reviews)
    audit["metrics"] = _metrics(audit, reviews)
    _save_audit(audit)
    return {"ok": True, "audit_id": audit["audit_id"], "status": "closed",
            "metrics": audit["metrics"]}


@router.get("/{audit_id}/units/{unit_id}/{kind}")
def unit_preview(audit_id: str, unit_id: str, kind: str, request: Request):
    case_api.current_user(request)
    if kind not in {"before", "after"}:
        raise HTTPException(404, "预览不存在")
    if not _UNIT_RE.fullmatch(unit_id or ""):
        raise HTTPException(404, "单元不存在")
    try:
        audit = _load_audit(audit_id)
    except AuditError as exc:
        raise HTTPException(404, str(exc)) from exc
    if unit_id not in set(audit.get("selected_unit_ids") or []):
        raise HTTPException(404, "单元不存在")
    base = AUDIT_DIR.resolve()
    path = (AUDIT_DIR / _safe_audit_id(audit_id) / "previews" / f"{unit_id}_{kind}.png").resolve()
    if base not in path.parents or not path.is_file():
        raise HTTPException(404, "预览不存在")
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "private, no-cache, max-age=0, must-revalidate"})