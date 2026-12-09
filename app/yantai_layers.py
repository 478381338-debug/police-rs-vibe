"""烟台多源图层槽位（Layer Slot）注册中心。

目录（不破坏既有 data/yantai_* 结构）：
  data/yantai_layers/registry.json                     原子指针
  data/yantai_layers/<slot_id>/<version>/               不可变版本目录
      manifest.json / checksums.sha256 / 标准数据文件

设计边界：
- 每个槽位版本目录写入后不再修改；校验失败的文件不进入版本目录；
- registry.json 用 os.replace 原子更新，只记录 active_version 与 sha256；
- 拒绝 `sltd` 产物、NaN/Inf、无日期高分、无单位 InSAR；
- 缺失写 null，不补 0；本模块不做识别结论，只做数据契约与版本管理。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import threading
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app import config

LAYER_BASE = config.DATA / "yantai_layers"
REGISTRY_PATH = LAYER_BASE / "registry.json"
RUNS_BASE = LAYER_BASE / "runs"
PRUNE_AUDIT_PATH = LAYER_BASE / "prune_audit.jsonl"
# 每个槽位默认保留最近 5 个版本（含当前激活版本）；可用环境变量覆盖。
try:
    KEEP_VERSIONS = max(1, min(100, int(os.environ.get("YANTAI_KEEP_VERSIONS", "5"))))
except ValueError:
    KEEP_VERSIONS = 5

SLOT_IDS = (
    "L1_optical_change",
    "L2_dynamic_lulc",
    "L3_alphaearth_emb",
    "L4_sar_insar",
    "L5_terrain_dem",
    "L6_history_night",
    "L7_highres_verify",
    "L8_permits_boundary",
)

RESOLUTION = {
    "L1_optical_change": "10 m / SWIR 20 m",
    "L2_dynamic_lulc": "10 m",
    "L3_alphaearth_emb": "10 m",
    "L4_sar_insar": "10 m GRD / 15–20 m SLC",
    "L5_terrain_dem": "30 m",
    "L6_history_night": "30 m（Landsat）/ 463 m（VIIRS）",
    "L7_highres_verify": "0.8–2 m",
    "L8_permits_boundary": "矢量台账",
}

SLOTS: dict[str, dict] = {
    "L1_optical_change": {
        "label": "光学谐波变化与蚀变层",
        "source": "GEE / CDSE S2",
        "role": "主初筛：谐波去趋势 r_bsi、持续性过滤、铁染/羟基蚀变、河道逐景观测矩阵",
        "required_any": [("candidates_land.geojson", "candidates_river.geojson")],
        "files": (
            "candidates_land.geojson", "candidates_river.geojson",
            "river_observations.json", "change_bsi.tif",
        ),
        "json": ("candidates_land.geojson", "candidates_river.geojson",
                 "river_observations.json"),
        "reflectance": True,
    },
    "L2_dynamic_lulc": {
        "label": "动态地类与农田抑制层",
        "source": "GEE Dynamic World",
        "role": "替代静态 2021 WorldCover，按目标年逐景概率触发 N01/N02 软降权",
        "required_any": [("dw_lulc_summary.json",)],
        "files": ("dw_lulc_summary.json", "dw_crops_prob.tif"),
        "json": ("dw_lulc_summary.json",),
        "reflectance": False,
    },
    "L3_alphaearth_emb": {
        "label": "AlphaEarth 多模态语义变化层",
        "source": "GEE AlphaEarth V1",
        "role": "10 m 多模态余弦变化距离 + 矿区/农田原型相似度，过滤高仿真误报",
        "required_any": [("embedding_scores.json",)],
        "files": ("embedding_scores.json", "embedding_change.tif"),
        "json": ("embedding_scores.json",),
        "reflectance": False,
    },
    "L4_sar_insar": {
        "label": "雷达散射变化与规范 InSAR 层",
        "source": "CDSE S1 SLC/GRD + GEE S1",
        "role": "阴雨季补盲、堆体/粗糙度突变、同轨沉降与失相干 F10（拒绝 sltd）",
        "required_any": [("insar_f10.json", "s1_change.json")],
        "files": ("insar_f10.json", "s1_change.json",
                  "insar_los_vel_utm32651.tif", "coherence.tif"),
        "json": ("insar_f10.json", "s1_change.json"),
        "reflectance": False,
    },
    "L5_terrain_dem": {
        "label": "地形坡度与地貌约束层",
        "source": "GEE GLO-30 / GSCloud ASTER",
        "role": "丘陵矿带斜坡/坑缘约束，压制平坦农田片状误报",
        "required_any": [("terrain_stats.json",)],
        "files": ("terrain_stats.json", "dem_slope_tpi_utm32651.tif"),
        "json": ("terrain_stats.json",),
        "reflectance": False,
    },
    "L6_history_night": {
        "label": "历史老坑本底与夜光异常层",
        "source": "GEE / GSCloud Landsat + VIIRS",
        "role": "区分老坑/复采/新挖（F13）+ 夜间照明弱线索（F09）",
        "required_any": [("history_bare_2000_2024.json", "viirs_f09.json")],
        "files": ("history_bare_2000_2024.json", "viirs_f09.json"),
        "json": ("history_bare_2000_2024.json", "viirs_f09.json"),
        "reflectance": False,
    },
    "L7_highres_verify": {
        "label": "亚米/2 m 高分复核与样本层",
        "source": "GSCloud GF-2 / GF-1",
        "role": "解封 F02/F04/F05/F06/F07，提供带拍摄日期的卷帘对比与真值样本",
        "required_any": [("hr_factors.json", "verified_labels.csv")],
        "files": ("hr_factors.json", "verified_labels.csv", "patches"),
        "json": ("hr_factors.json",),
        "reflectance": False,
    },
    "L8_permits_boundary": {
        "label": "矿权/采砂许可与蓝线台账层",
        "source": "业务方/自然资源/水利台账",
        "role": "未取得时保持暂不评估；导入即刻解锁 F14/F15 与合法作业白名单过滤",
        "required_any": [("mining_permits.geojson", "river_redline.geojson")],
        "files": ("mining_permits.geojson", "river_redline.geojson"),
        "json": ("mining_permits.geojson", "river_redline.geojson"),
        "reflectance": False,
    },
}

ALLOWED_SOURCES = {"gee", "cdse", "gscloud", "earth-search", "upload", "local", "manual"}
SLTD_RE = re.compile(r"sltd", re.IGNORECASE)
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SOURCE_RE = re.compile(r"[^A-Za-z0-9_-]+")

_LOCK = threading.RLock()


class LayerError(ValueError):
    """槽位操作失败；消息直接面向操作者，不含敏感信息。"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def slot_spec(slot_id: str) -> dict:
    spec = SLOTS.get(slot_id)
    if not spec:
        raise LayerError(f"未知槽位 {slot_id!r}；可选 {', '.join(SLOT_IDS)}")
    return spec


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_name(name: str) -> str:
    text = str(name or "").replace("\\", "/").lstrip("/")
    parts = [part for part in text.split("/") if part not in ("", ".", "..")]
    if not parts:
        raise LayerError(f"非法文件名：{name!r}")
    return "/".join(parts)


def canonical_name(name: str) -> str:
    """把导出分片/带批次后缀的文件名归一为标准文件名。"""
    clean = _safe_name(name)
    if clean.lower().startswith("patches/"):
        return clean
    base = clean.rsplit("/", 1)[-1]
    lower = base.lower()
    if lower.startswith("candidates_land"):
        return "candidates_land.geojson"
    if lower.startswith("candidates_river"):
        return "candidates_river.geojson"
    if lower.startswith("river_observations"):
        return "river_observations.json"
    if lower.startswith("viirs"):
        return "viirs_f09.json"
    if lower.startswith("dw_lulc_summary"):
        return "dw_lulc_summary.json"
    if lower.startswith("dw_crops"):
        return "dw_crops_prob.tif"
    if lower.startswith("embedding_scores"):
        return "embedding_scores.json"
    if lower.startswith("embedding_change"):
        return "embedding_change.tif"
    if lower.startswith("insar_f10"):
        return "insar_f10.json"
    if lower.startswith("s1_change"):
        return "s1_change.json"
    if lower.startswith("insar_los_vel"):
        return "insar_los_vel_utm32651.tif"
    if lower.startswith("coherence"):
        return "coherence.tif"
    if lower.startswith("terrain_stats"):
        return "terrain_stats.json"
    if lower.startswith("dem_slope"):
        return "dem_slope_tpi_utm32651.tif"
    if lower.startswith("history_bare"):
        return "history_bare_2000_2024.json"
    if lower.startswith("hr_factors"):
        return "hr_factors.json"
    if lower.startswith("verified_labels"):
        return "verified_labels.csv"
    if lower.startswith("mining_permits"):
        return "mining_permits.geojson"
    if lower.startswith("river_redline"):
        return "river_redline.geojson"
    if "manifest" in lower and lower.endswith((".json", ".geojson")):
        return "source_manifest.json"
    return clean


def slot_for_name(name: str) -> str | None:
    canonical = canonical_name(name)
    for slot_id, spec in SLOTS.items():
        if canonical in spec["files"] or canonical.startswith("patches/"):
            return slot_id
    return None


def detect_bundle_slots(names: Iterable[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for name in names:
        slot_id = slot_for_name(name)
        if slot_id:
            out.setdefault(slot_id, []).append(str(name))
    return out


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json_atomic(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1, default=str),
                   encoding="utf-8")
    os.replace(tmp, path)


# ------------------------------------------------------------------ registry
def read_registry() -> dict:
    data = _read_json(REGISTRY_PATH, {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("schema", 1)
    data.setdefault("updated_at", None)
    slots = data.get("slots")
    if not isinstance(slots, dict):
        slots = {}
    data["slots"] = slots
    return data


def _write_registry(data: dict) -> None:
    data["updated_at"] = now_iso()
    _write_json_atomic(REGISTRY_PATH, data)


def active_entry(slot_id: str) -> dict | None:
    entry = read_registry()["slots"].get(slot_id)
    if not isinstance(entry, dict) or not entry.get("active_version"):
        return None
    directory = LAYER_BASE / slot_id / str(entry["active_version"])
    if not directory.is_dir():
        return None
    return {**entry, "directory": str(directory)}


def snapshot() -> dict:
    """当前所有激活槽位的精确版本组合，供发布 manifest 记录与回滚。"""
    registry = read_registry()
    out = {}
    for slot_id in SLOT_IDS:
        entry = registry["slots"].get(slot_id)
        if not entry or not entry.get("active_version"):
            continue
        out[slot_id] = {
            "version": entry["active_version"],
            "source": entry.get("source"),
            "data_date": entry.get("data_date"),
            "sha256": entry.get("sha256") or {},
            "files": entry.get("files") or [],
        }
    return out


def version_dir(slot_id: str, version: str) -> Path:
    slot_spec(slot_id)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", str(version or "")):
        raise LayerError(f"非法版本号：{version!r}")
    return LAYER_BASE / slot_id / version


# --------------------------------------------------------------- pre-gate
def _scan_nonfinite(value: Any, path: str = "") -> list[str]:
    errors: list[str] = []
    if isinstance(value, bool) or value is None:
        return errors
    if isinstance(value, float):
        if not math.isfinite(value):
            errors.append(f"{path or 'value'} 含 NaN/Inf")
    elif isinstance(value, dict):
        for key, item in value.items():
            errors.extend(_scan_nonfinite(item, f"{path}.{key}" if path else str(key)))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            errors.extend(_scan_nonfinite(item, f"{path}[{index}]"))
    return errors


def _feature_area_ok(props: dict) -> tuple[bool, str | None]:
    for key in ("area_m2_utm32651", "area_m2"):
        if key not in props:
            continue
        try:
            area = float(props[key])
        except (TypeError, ValueError):
            return False, f"{key}={props[key]!r} 不是数字"
        if not math.isfinite(area) or area <= 0:
            return False, f"{key}={area!r} 非法（必须为有限正数）"
    return True, None


def _validate_geojson(name: str, data: Any, errors: list[str],
                      warnings: list[str]) -> None:
    if not isinstance(data, dict) or data.get("type") != "FeatureCollection":
        errors.append(f"{name}: 必须是 GeoJSON FeatureCollection")
        return
    features = data.get("features")
    if not isinstance(features, list):
        errors.append(f"{name}: features 必须是数组")
        return
    for index, feature in enumerate(features):
        fid = (feature.get("properties") or {}).get("id") or f"#{index}"
        geometry = feature.get("geometry")
        if not geometry or not geometry.get("coordinates"):
            errors.append(f"{name} {fid}: 缺少几何")
            continue
        if not _feature_area_ok(feature.get("properties") or {})[0]:
            errors.append(f"{name} {fid}: {_feature_area_ok(feature.get('properties') or {})[1]}")
        if name.startswith("candidates_") and not (
                (feature.get("properties") or {}).get("area_m2_utm32651")
                or (feature.get("properties") or {}).get("area_m2")):
            warnings.append(f"{name} {fid}: 未登记 EPSG:32651 投影面积")


def _validate_insar(payload: Any, manifest: dict, errors: list[str]) -> None:
    if not isinstance(payload, dict):
        errors.append("insar_f10.json 必须是 JSON 对象")
        return
    items = payload.get("items")
    if isinstance(items, dict):
        items = list(items.values())
    if not isinstance(items, list):
        errors.append("insar_f10.json 缺少 items 数组/对象")
        return
    meta = manifest.get("insar") or {}
    orbit = meta.get("orbit_direction")
    rel = meta.get("relative_orbit")
    unit = str(meta.get("unit") or "").lower()
    for index, item in enumerate(items):
        eid = item.get("event_id") or item.get("id") or f"#{index}"
        coherence = item.get("coherence")
        try:
            coh = float(coherence)
        except (TypeError, ValueError):
            errors.append(f"InSAR {eid}: 缺少数值 coherence")
            continue
        if not 0.0 <= coh <= 1.0:
            errors.append(f"InSAR {eid}: coherence 超出 0–1：{coh}")
        strength = item.get("strength")
        if coh < 0.35 and strength is not None:
            errors.append(f"InSAR {eid}: coherence<0.35 必须把 F10 记 null（当前 strength={strength}）")
        if not (item.get("orbit_direction") or orbit):
            errors.append(f"InSAR {eid}: 缺少 orbit_direction（同轨约束）")
        if item.get("relative_orbit") is None and rel is None:
            errors.append(f"InSAR {eid}: 缺少 relative_orbit（同轨约束）")
        item_unit = str(item.get("unit") or unit).lower()
        if item_unit not in ("mm", "mm/yr", "mm/year", "mm/yr."):
            errors.append(f"InSAR {eid}: 单位必须是 mm 或 mm/yr，收到 {item_unit!r}")


HR_FACTOR_IDS = {"F02", "F04", "F05", "F06", "F07", "F13"}
HR_DOMAINS = {"mining", "river"}


def _validate_hr(payload: Any, errors: list[str], warnings: list[str]) -> None:
    if not isinstance(payload, dict):
        errors.append("hr_factors.json 必须是 JSON 对象")
        return
    if payload.get("status") != "reviewed":
        errors.append("hr_factors.json 必须 status=reviewed；未复核的高分结果不得入槽")
    items = payload.get("items")
    if isinstance(items, list):
        items = {str(i.get("event_id") or i.get("id") or n): i for n, i in enumerate(items)}
    if not isinstance(items, dict) or not items:
        errors.append("hr_factors.json 缺少非空 items 对象")
        return
    for event_id, item in items.items():
        capture = str(item.get("capture_date") or "").strip()
        if not DATE_RE.match(capture):
            errors.append(f"高分 {event_id}: 缺少精确拍摄日期 capture_date（YYYY-MM-DD）")
        capture_before = str(item.get("capture_date_before") or "").strip()
        if capture_before:
            if not DATE_RE.match(capture_before):
                errors.append(f"高分 {event_id}: capture_date_before 必须是 YYYY-MM-DD")
            elif DATE_RE.match(capture) and capture_before > capture:
                errors.append(f"高分 {event_id}: capture_date_before={capture_before} "
                              f"晚于 capture_date={capture}")
        domain = str(item.get("domain") or "mining").strip().lower()
        if domain not in HR_DOMAINS:
            errors.append(f"高分 {event_id}: domain 只能是 mining/river，收到 {domain!r}")
        try:
            gsd = float(item.get("sensor_gsd_m"))
        except (TypeError, ValueError):
            errors.append(f"高分 {event_id}: 缺少 sensor_gsd_m")
            gsd = None
        if gsd is not None and gsd <= 0:
            errors.append(f"高分 {event_id}: sensor_gsd_m 必须 >0")
        factors = item.get("factors") or []
        if not isinstance(factors, list):
            errors.append(f"高分 {event_id}: factors 必须是数组")
            factors = []
        reviewer_item = str(item.get("reviewer") or "").strip()
        for factor in factors:
            if not isinstance(factor, dict):
                errors.append(f"高分 {event_id}: 因子必须是对象")
                continue
            fid = str(factor.get("id") or "").upper()
            if fid not in HR_FACTOR_IDS:
                errors.append(f"高分 {event_id}: 不支持的因子 {fid!r}（仅 "
                              f"{'/'.join(sorted(HR_FACTOR_IDS))}）")
            if factor.get("is_preannotation"):
                errors.append(f"高分 {event_id}: {fid} 标记为机器预标注，"
                              "必须人工确认后才能入槽")
            if not str(factor.get("reviewer") or "").strip() and not reviewer_item:
                errors.append(f"高分 {event_id}: {fid} 缺少 reviewer（人工判读责任人）")
            if fid == "F07":
                if gsd is None or gsd > 1.0:
                    errors.append(f"高分 {event_id}: F07 仅在 sensor_gsd_m<=1.0 时有效")
        quality = item.get("quality")
        if quality is not None and not isinstance(quality, list):
            errors.append(f"高分 {event_id}: quality 必须是数组")
            quality = None
        if item.get("registration_error_px") is not None:
            try:
                reg = float(item["registration_error_px"])
            except (TypeError, ValueError):
                warnings.append(f"高分 {event_id}: 配准误差不是数值")
                reg = None
            if reg is not None and reg > 1.0:
                ids = {str(q.get("id") or "").upper()
                       for q in (quality or []) if isinstance(q, dict)}
                if "Q01" not in ids:
                    item["quality"] = list(quality or []) + [{
                        "id": "Q01", "strength": 1.0,
                        "note": f"配准误差 {reg:.2f} px > 1.0，高分因子降权",
                    }]
                    warnings.append(f"高分 {event_id}: 配准误差 >1 px，已自动补 Q01")


def _validate_viirs(payload: Any, errors: list[str]) -> None:
    if not isinstance(payload, dict):
        errors.append("viirs_f09.json 必须是 JSON 对象")
        return
    items = payload.get("items")
    if items is not None and not isinstance(items, list):
        errors.append("viirs_f09.json items 必须是数组")


def _validate_slot_payload(slot_id: str, name: str, data: Any, manifest: dict,
                           errors: list[str], warnings: list[str]) -> None:
    if name.endswith(".geojson"):
        _validate_geojson(name, data, errors, warnings)
        return
    if slot_id == "L4_sar_insar" and name == "insar_f10.json":
        _validate_insar(data, manifest, errors)
        return
    if slot_id == "L7_highres_verify" and name == "hr_factors.json":
        _validate_hr(data, errors, warnings)
        return
    if slot_id == "L6_history_night" and name == "viirs_f09.json":
        _validate_viirs(data, errors)
        return
    if slot_id == "L2_dynamic_lulc" and name == "dw_lulc_summary.json":
        if not isinstance(data, dict) or not (data.get("items") or data.get("aois")):
            errors.append("dw_lulc_summary.json 需包含 items 或 aois")
        return
    if slot_id == "L3_alphaearth_emb" and name == "embedding_scores.json":
        if not isinstance(data, dict) or not (data.get("items") or data.get("by_id")):
            errors.append("embedding_scores.json 需包含 items 或 by_id")
        return
    if slot_id == "L5_terrain_dem" and name == "terrain_stats.json":
        if not isinstance(data, dict) or not (data.get("items") or data.get("aois")):
            errors.append("terrain_stats.json 需包含 items 或 aois")
        return
    if slot_id == "L6_history_night" and name == "history_bare_2000_2024.json":
        if not isinstance(data, dict) or not (data.get("items") or data.get("aois")):
            errors.append("history_bare_2000_2024.json 需包含 items 或 aois")
        return
    if slot_id == "L1_optical_change" and name == "river_observations.json":
        if not isinstance(data, dict) or not isinstance(
                data.get("segments", data.get("rivers")), list):
            errors.append("river_observations.json 需包含 segments/rivers 数组")
        return


def normalize_manifest(slot_id: str, manifest: dict | None, *, source: str | None,
                       data_date: str | None, files: list[str]) -> dict:
    spec = slot_spec(slot_id)
    raw = dict(manifest or {})
    source_value = str(raw.get("source") or source or "upload").strip()
    date_value = str(raw.get("data_date") or data_date or "").strip()
    out = {
        **raw,
        "slot": slot_id,
        "slot_label": spec["label"],
        "source": source_value,
        "data_date": date_value,
        "crs": raw.get("crs") or {"display": "EPSG:4326", "analysis": "EPSG:32651"},
        "scale_offset": raw.get("scale_offset") or (
            "GEE S2_SR_HARMONIZED：DN*0.0001；CDSE：按 BOA_ADD_OFFSET（PB>=04.00 减 1000）"
            if spec["reflectance"] else "本层不涉及反射率换算"
        ),
        "limitations": raw.get("limitations") or [
            "本层只代表所给时相与覆盖范围，不等于连续监测。",
            "缺失值写 null，不补 0；合规状态在许可资料未取得时保持暂不评估。",
        ],
        "files": sorted(files),
        "status": "accepted",
    }
    return out


def _manifest_errors(slot_id: str, manifest: dict) -> list[str]:
    errors: list[str] = []
    spec = slot_spec(slot_id)
    source = str(manifest.get("source") or "").strip()
    if not source:
        errors.append("manifest 缺少 source")
    elif source not in ALLOWED_SOURCES:
        errors.append(f"manifest.source={source!r} 不在允许值 {sorted(ALLOWED_SOURCES)}")
    data_date = str(manifest.get("data_date") or "").strip()
    if not data_date:
        errors.append("manifest 缺少 data_date（数据日期）")
    elif not DATE_RE.match(data_date[:10]):
        errors.append(f"manifest.data_date 必须是 YYYY-MM-DD：{data_date!r}")
    else:
        try:
            date.fromisoformat(data_date[:10])
        except ValueError:
            errors.append(f"manifest.data_date 不是合法日期：{data_date!r}")
    crs_text = json.dumps(manifest.get("crs") or {}, ensure_ascii=False).lower()
    if "4326" not in crs_text or "32651" not in crs_text:
        errors.append("manifest.crs 必须同时声明 EPSG:4326 展示与 EPSG:32651 分析")
    limitations = manifest.get("limitations")
    if not isinstance(limitations, list) or not limitations:
        errors.append("manifest.limitations 必须是非空列表")
    scale = json.dumps(manifest.get("scale_offset") or "", ensure_ascii=False)
    if spec["reflectance"]:
        if source == "gee" and "0.0001" not in scale:
            errors.append("GEE 光学层 scale_offset 必须写明 DN*0.0001（不得减 0.1）")
        if source == "cdse" and not re.search(r"boa|baseline|offset|0\.0001", scale, re.I):
            errors.append("CDSE 光学层 scale_offset 必须写明 BOA_ADD_OFFSET / processing_baseline 口径")
    return errors


def pre_gate(slot_id: str, files: dict[str, Path], *, manifest: dict | None = None,
             source: str | None = None, data_date: str | None = None) -> dict:
    """物理/格式/口径门禁；返回 ok/errors/warnings 与归一化 manifest。"""
    spec = slot_spec(slot_id)
    errors: list[str] = []
    warnings: list[str] = []
    canonical: dict[str, Path] = {}
    for raw_name, path in files.items():
        name = canonical_name(raw_name)
        if name == "source_manifest.json":
            continue
        if any(SLTD_RE.search(part) for part in name.split("/")):
            errors.append(f"拒绝 sltd 产物：{name}（斜距对流层延迟不是地表位移）")
            continue
        if name.startswith("patches/") and slot_id != "L7_highres_verify":
            errors.append(f"{name}: 只有 L7_highres_verify 接受 patches/ 切片")
            continue
        if name not in spec["files"] and not name.startswith("patches/"):
            warnings.append(f"{name}: 不属于 {slot_id} 标准文件名，已忽略")
            continue
        if name in canonical:
            warnings.append(f"{name}: 检测到多个分片同名，仅最后一份入槽")
        canonical[name] = Path(path)
    if not canonical:
        errors.append(f"{slot_id} 没有可入槽的标准文件")
    for group in spec["required_any"]:
        if not any(name in canonical for name in group):
            errors.append("缺少必需文件：" + " 或 ".join(group))
    norm_manifest = normalize_manifest(
        slot_id, manifest, source=source, data_date=data_date, files=list(canonical))
    errors.extend(_manifest_errors(slot_id, norm_manifest))
    insar_text = json.dumps(norm_manifest.get("insar") or {}, ensure_ascii=False)
    if SLTD_RE.search(insar_text):
        errors.append("manifest.insar 含 sltd 语义，拒绝入槽")

    for name, path in canonical.items():
        if name.startswith("patches/"):
            lower_name = name.lower()
            if (path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".tif", ".tiff")
                    and not lower_name.endswith("/meta.json")):
                errors.append(f"{name}: 高分切片只接受 PNG/JPEG/TIFF 或 meta.json")
            continue
        if name.endswith(".json") or name.endswith(".geojson"):
            data = _read_json(path, None)
            if data is None:
                errors.append(f"{name}: JSON 解析失败")
                continue
            nonfinite = _scan_nonfinite(data)
            if nonfinite:
                errors.extend(f"{name}: {item}" for item in nonfinite[:5])
                continue
            _validate_slot_payload(slot_id, name, data, norm_manifest, errors, warnings)
        elif name.endswith(".csv"):
            try:
                text = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as exc:
                errors.append(f"{name}: 读取失败 {exc}")
                continue
            if not text.strip():
                warnings.append(f"{name}: 只有表头或为空")
        elif name.endswith(".tif") or name.endswith(".tiff"):
            try:
                import rasterio

                with rasterio.open(path) as ds:
                    if ds.width <= 0 or ds.height <= 0:
                        errors.append(f"{name}: 栅格尺寸非法")
                    if not ds.crs:
                        warnings.append(f"{name}: 栅格未声明 CRS，需在 manifest 说明")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{name}: 不是可读取的 GeoTIFF（{exc}）")
        else:
            errors.append(f"{name}: 不支持的文件类型")

    return {
        "ok": not errors,
        "slot": slot_id,
        "errors": errors,
        "warnings": warnings,
        "manifest": norm_manifest,
        "files": {name: path.stat().st_size for name, path in canonical.items()},
    }


# --------------------------------------------------------------- versioning
def _version_name(source: str) -> str:
    tag = SOURCE_RE.sub("-", str(source or "upload")).strip("-")[:24] or "upload"
    return (f"{datetime.now().astimezone():%Y%m%d-%H%M%S}-{tag}-"
            f"{uuid.uuid4().hex[:4]}")


# ------------------------------------------------------------------ retention
_PRUNE_LOCK = threading.Lock()


def _version_dirs(slot_id: str) -> list[Path]:
    base = LAYER_BASE / slot_id
    if not base.is_dir():
        return []
    return [p for p in base.iterdir()
            if p.is_dir() and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", p.name)
            and (p / "manifest.json").is_file()]


def _pinned_versions(slot_id: str) -> set[str]:
    """收集被现存发布 `manifest.slot_snapshot` 引用的槽位版本号。

    发布包一旦保留，其 slot_snapshot 指向的旧槽位版本就是回滚依赖；
    这些版本不允许被数量/时间清理删除，否则 rollback 会断链。
    """
    pinned: set[str] = set()
    try:
        from app import yantai_release

        base = Path(yantai_release.RELEASE_BASE)
    except Exception:  # noqa: BLE001 - 发布模块不可用时按默认目录扫描
        base = config.DATA / "yantai_releases"
    if not base.is_dir():
        return pinned
    for manifest_path in base.glob("*/manifest.json"):
        data = _read_json(manifest_path, {})
        snapshot = (data or {}).get("slot_snapshot")
        if not isinstance(snapshot, dict):
            continue
        entry = snapshot.get(slot_id)
        version = entry.get("version") if isinstance(entry, dict) else None
        if version:
            pinned.add(str(version))
    return pinned


def prune_versions(slot_id: str, keep: int | None = None, *,
                   ttl_days: int | float | None = None) -> dict:
    """每个槽位保留最近 N 个非保护版本，其余目录自动删除。

    - active_version 永不删除；
    - 被现存 release `slot_snapshot` 引用的版本永不删除，且不挤占 keep 名额；
    - ttl_days 给定时，非保护旧版本即使仍在 keep 名额内也会删除；
    - 只删除槽位目录下的版本目录，registry/manifest 等不受影响；
    - 清理结果追加到 `data/yantai_layers/prune_audit.jsonl`，便于审计。
    """
    slot_spec(slot_id)
    limit = max(1, int(keep if keep is not None else KEEP_VERSIONS))
    with _PRUNE_LOCK:
        registry = read_registry()
        active = str((registry["slots"].get(slot_id) or {}).get("active_version") or "")
        pinned = _pinned_versions(slot_id)
        protected = set(pinned)
        if active:
            protected.add(active)
        dirs = _version_dirs(slot_id)
        dirs.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        base = LAYER_BASE / slot_id
        kept: list[Path] = [d for d in dirs if d.name in protected]
        now = datetime.now(timezone.utc)
        counted = len([d for d in kept if active and d.name == active])
        for directory in dirs:
            if directory in kept:
                continue
            if counted >= limit:
                continue  # 超出数量上限，删除（pinned 不占名额）
            if ttl_days is not None:
                try:
                    age_days = (now - datetime.fromtimestamp(
                        directory.stat().st_mtime, tz=timezone.utc)).total_seconds() / 86400
                except OSError:
                    age_days = 0.0
                if age_days > float(ttl_days):
                    continue  # 超过 TTL，删除
            kept.append(directory)
            counted += 1
        deleted: list[str] = []
        errors: list[str] = []
        preview = os.environ.get("YANTAI_RETENTION_MODE", "execute") \
            .strip().lower() == "preview"
        candidates = [d.name for d in dirs if d not in kept]
        for directory in dirs:
            if preview or directory in kept:
                continue
            try:
                # 双保险：只允许删除槽位目录的直接子目录。
                if directory.resolve().parent != base.resolve():
                    continue
                shutil.rmtree(directory)
                deleted.append(directory.name)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{directory.name}: {exc}")
        result = {"slot": slot_id, "kept": [p.name for p in kept],
                  "deleted": deleted, "candidates": candidates,
                  "preview": preview, "errors": errors, "keep": limit,
                  "pinned": sorted(name for name in pinned
                                   if (base / name).is_dir()),
                  "protected": sorted(protected)}
        if deleted or errors:
            try:
                PRUNE_AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
                with PRUNE_AUDIT_PATH.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "at": now_iso(), "kind": "layer_version",
                        **result,
                    }, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return result


def prune_all_versions(keep: int | None = None, *,
                       ttl_days: int | float | None = None) -> dict:
    """清理全部槽位；供启动/运维脚本调用。"""
    return {slot_id: prune_versions(slot_id, keep=keep, ttl_days=ttl_days)
            for slot_id in SLOT_IDS}


def write_version(slot_id: str, files: dict[str, Path], *, manifest: dict | None = None,
                  source: str | None = None, data_date: str | None = None,
                  version: str | None = None) -> dict:
    """通过 Pre-Gate 后写入不可变版本目录并原子切换 active_version。"""
    gate = pre_gate(slot_id, files, manifest=manifest, source=source, data_date=data_date)
    if not gate["ok"]:
        raise LayerError("；".join(gate["errors"][:8]))
    spec = slot_spec(slot_id)
    version = version or _version_name(gate["manifest"].get("source") or source or "upload")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", version):
        raise LayerError(f"非法版本号：{version!r}")
    directory = LAYER_BASE / slot_id / version
    with _LOCK:
        if directory.exists() and any(directory.iterdir()):
            raise LayerError(f"版本目录已存在且非空：{directory}")
        directory.mkdir(parents=True, exist_ok=True)
        for raw_name, path in files.items():
            name = canonical_name(raw_name)
            if name == "source_manifest.json" or name not in gate["files"]:
                continue
            dst = directory / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dst)
        manifest_doc = {
            **gate["manifest"],
            "version": version,
            "created_at": now_iso(),
            "gate_warnings": gate["warnings"],
        }
        _write_json_atomic(directory / "manifest.json", manifest_doc)
        checksums = _write_checksums(directory)
        entry = {
            "active_version": version,
            "activated_at": now_iso(),
            "source": manifest_doc["source"],
            "data_date": manifest_doc["data_date"],
            "files": sorted(checksums),
            "sha256": checksums,
            "manifest": manifest_doc,
        }
        registry = read_registry()
        slot_entry = registry["slots"].get(slot_id) or {}
        history = list(slot_entry.get("history") or [])
        history.append({
            "version": version, "action": "activate", "at": entry["activated_at"],
            "source": entry["source"], "data_date": entry["data_date"],
        })
        registry["slots"][slot_id] = {**entry, "history": history[-50:]}
        _write_registry(registry)
    pruned = prune_versions(slot_id)
    return {
        "ok": True,
        "slot": slot_id,
        "version": version,
        "directory": str(directory),
        "source": entry["source"],
        "data_date": entry["data_date"],
        "files": entry["files"],
        "sha256": entry["sha256"],
        "warnings": gate["warnings"],
        "pruned": pruned,
    }


def _write_checksums(directory: Path) -> dict[str, str]:
    files = sorted(
        path for path in directory.rglob("*")
        if path.is_file() and path.name != "checksums.sha256"
    )
    checks = {str(path.relative_to(directory)).replace("\\", "/"): _sha256(path)
              for path in files}
    lines = [f"{digest}  {name}" for name, digest in checks.items()]
    (directory / "checksums.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return checks


def verify_version(slot_id: str, version: str) -> tuple[bool, list[str]]:
    directory = version_dir(slot_id, version)
    path = directory / "checksums.sha256"
    if not path.is_file():
        return False, ["缺少 checksums.sha256"]
    errors = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            errors.append(f"校验行格式错误：{line[:80]}")
            continue
        digest, name = parts
        target = directory / name
        if not target.is_file():
            errors.append(f"缺少文件 {name}")
        elif _sha256(target) != digest:
            errors.append(f"哈希不匹配 {name}")
    return not errors, errors


def activate(slot_id: str, version: str) -> dict:
    """回滚/激活到指定历史版本；先校验 checksums。"""
    slot_spec(slot_id)
    directory = version_dir(slot_id, version)
    if not directory.is_dir():
        raise LayerError(f"版本不存在：{slot_id}/{version}")
    ok, errors = verify_version(slot_id, version)
    if not ok:
        raise LayerError("目标版本校验失败：" + "；".join(errors[:5]))
    manifest = _read_json(directory / "manifest.json", {})
    checks = {}
    for line in (directory / "checksums.sha256").read_text(encoding="utf-8").splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2:
            checks[parts[1]] = parts[0]
    with _LOCK:
        registry = read_registry()
        slot_entry = registry["slots"].get(slot_id) or {}
        history = list(slot_entry.get("history") or [])
        history.append({
            "version": version, "action": "activate", "at": now_iso(),
            "source": manifest.get("source"), "data_date": manifest.get("data_date"),
        })
        registry["slots"][slot_id] = {
            "active_version": version,
            "activated_at": now_iso(),
            "source": manifest.get("source"),
            "data_date": manifest.get("data_date"),
            "files": sorted(checks),
            "sha256": checks,
            "manifest": manifest,
            "history": history[-50:],
        }
        _write_registry(registry)
    pruned = prune_versions(slot_id)
    return {"ok": True, "slot": slot_id, "version": version,
            "manifest": manifest, "files": sorted(checks), "pruned": pruned}


def rollback(slot_id: str, version: str) -> dict:
    return activate(slot_id, version)


def deactivate_slot(slot_id: str, reason: str = "deactivated") -> dict:
    """停用槽位当前激活版本：移除 active_version 指针并写入 history。

    发布门禁失败且该槽位是本次首次建立时使用，避免残留未发布的激活态。
    """
    slot_spec(slot_id)
    with _LOCK:
        registry = read_registry()
        entry = dict(registry["slots"].get(slot_id) or {})
        previous = entry.get("active_version")
        if not previous:
            return {"ok": True, "slot": slot_id, "deactivated": None,
                    "reason": reason}
        history = list(entry.get("history") or [])
        history.append({
            "version": previous, "action": "deactivate", "at": now_iso(),
            "reason": reason,
        })
        entry.pop("active_version", None)
        entry.pop("activated_at", None)
        entry["history"] = history[-50:]
        registry["slots"][slot_id] = entry
        _write_registry(registry)
    return {"ok": True, "slot": slot_id, "deactivated": previous, "reason": reason}


def restore_snapshot(snapshot: dict) -> dict:
    """按发布 manifest 的 slot_snapshot 恢复槽位指针（先全量校验，再一次性写）。"""
    if not isinstance(snapshot, dict) or not snapshot:
        return {"restored": [], "skipped": "快照为空"}
    prepared: dict[str, dict] = {}
    for slot_id, entry in snapshot.items():
        if slot_id not in SLOTS:
            continue
        version = entry.get("version") if isinstance(entry, dict) else str(entry)
        if not version:
            continue
        directory = version_dir(slot_id, str(version))
        if not directory.is_dir():
            raise LayerError(f"快照版本不存在：{slot_id}/{version}")
        ok, errors = verify_version(slot_id, str(version))
        if not ok:
            raise LayerError(f"快照版本校验失败：{slot_id}/{version}："
                             + "；".join(errors[:3]))
        manifest = _read_json(directory / "manifest.json", {})
        checks = {}
        for line in (directory / "checksums.sha256").read_text(encoding="utf-8").splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2:
                checks[parts[1]] = parts[0]
        prepared[slot_id] = {
            "active_version": str(version),
            "activated_at": now_iso(),
            "source": manifest.get("source") or (entry or {}).get("source"),
            "data_date": manifest.get("data_date") or (entry or {}).get("data_date"),
            "files": sorted(checks),
            "sha256": checks,
            "manifest": manifest,
        }
    if not prepared:
        return {"restored": [], "skipped": "快照没有可恢复槽位"}
    with _LOCK:
        registry = read_registry()
        deactivated = []
        for slot_id, info in prepared.items():
            previous = registry["slots"].get(slot_id) or {}
            history = list(previous.get("history") or [])
            history.append({
                "version": info["active_version"], "action": "rollback_snapshot",
                "at": info["activated_at"], "source": info.get("source"),
                "data_date": info.get("data_date"),
            })
            registry["slots"][slot_id] = {**info, "history": history[-50:]}
        for slot_id in SLOT_IDS:
            entry = registry["slots"].get(slot_id) or {}
            if slot_id in prepared or not entry.get("active_version"):
                continue
            history = list(entry.get("history") or [])
            history.append({
                "version": entry.get("active_version"), "action": "deactivate_snapshot",
                "at": now_iso(),
            })
            entry = {**entry, "history": history[-50:]}
            entry.pop("active_version", None)
            entry.pop("activated_at", None)
            registry["slots"][slot_id] = entry
            deactivated.append(slot_id)
        _write_registry(registry)
    pruned = {slot_id: prune_versions(slot_id) for slot_id in prepared}
    return {"restored": sorted(prepared), "deactivated": sorted(deactivated),
            "pruned": pruned}


# ------------------------------------------------------------------ status
def _platform_plan_status(slot_id: str) -> str | None:
    """没有激活版本时，报告平台侧是否只有计划目录。"""
    mapping = {
        "L1_optical_change": (config.DATA / "yantai_gee", config.DATA / "yantai_cdse"),
        "L2_dynamic_lulc": (config.DATA / "yantai_gee",),
        "L3_alphaearth_emb": (config.DATA / "yantai_gee",),
        "L4_sar_insar": (config.DATA / "yantai_cdse",),
        "L5_terrain_dem": (config.DATA / "yantai_gee", config.DATA / "yantai_gscloud"),
        "L6_history_night": (config.DATA / "yantai_gee", config.DATA / "yantai_gscloud"),
        "L7_highres_verify": (config.DATA / "yantai_gscloud",),
        "L8_permits_boundary": (),
    }
    for base in mapping.get(slot_id, ()):
        if not base.is_dir():
            continue
        for directory in base.iterdir():
            if not directory.is_dir():
                continue
            manifest = _read_json(directory / "manifest.json", {})
            if manifest.get("status") == "accepted":
                return "accepted_platform_run"
            if "plan" in directory.name or "queue" in directory.name:
                return "planned_only"
    return None


def slot_status(slot_id: str) -> dict:
    spec = slot_spec(slot_id)
    entry = active_entry(slot_id)
    versions = []
    directory = LAYER_BASE / slot_id
    if directory.is_dir():
        versions = sorted((p.name for p in directory.iterdir() if p.is_dir()), reverse=True)
    if entry:
        status, label = "active", "已实数"
    elif versions:
        status, label = "staged", "已入槽未激活"
    elif _platform_plan_status(slot_id):
        status, label = "planned", "仅计划"
    else:
        status, label = "missing", "未接入"
    manifest = (entry or {}).get("manifest") or {}
    preview = bool(entry and (
        any(name.endswith(".geojson") for name in (entry.get("files") or []))
        or (slot_id in PREVIEW_FIELDS and active_entry("L1_optical_change"))))
    return {
        "slot_id": slot_id,
        "label": spec["label"],
        "source": spec["source"],
        "role": spec["role"],
        "resolution": RESOLUTION.get(slot_id),
        "status": status,
        "status_label": label,
        "active_version": (entry or {}).get("active_version"),
        "activated_at": (entry or {}).get("activated_at"),
        "data_date": (entry or {}).get("data_date"),
        "files": (entry or {}).get("files") or [],
        "versions": versions[:10],
        "has_preview": preview,
        "limitations": manifest.get("limitations") or [],
        "warnings": manifest.get("gate_warnings") or [],
    }


def layers_overview() -> dict:
    return {
        "layers": [slot_status(slot_id) for slot_id in SLOT_IDS],
        "snapshot": snapshot(),
        "registry_path": str(REGISTRY_PATH),
        "disclaimer": "槽位只改变数据输入；合规状态在许可资料未取得时保持暂不评估。",
    }


PREVIEW_FIELDS = {
    "L2_dynamic_lulc": ("dw_crops_p50", "dw_bare_p50", "dw_trees_p50"),
    "L3_alphaearth_emb": ("ae_cosine_dist", "ae_mine_similarity"),
    "L4_sar_insar": ("dvv_db", "dvh_db", "insar_coherence"),
    "L5_terrain_dem": ("slope_deg", "tpi"),
    "L6_history_night": ("hist_bare_years", "viirs"),
    "L7_highres_verify": ("highres", "sensor_gsd_m"),
}


def preview_geojson(slot_id: str, *, limit: int = 500) -> dict:
    entry = active_entry(slot_id)
    if not entry:
        raise LayerError(f"{slot_id} 没有激活版本")
    directory = Path(entry["directory"])
    candidates = [name for name in entry.get("files") or []
                  if name.endswith(".geojson")]
    if candidates:
        name = candidates[0]
        data = _read_json(directory / name, {})
        features = (data.get("features") or [])[:max(1, min(int(limit or 500), 2000))]
        return {
            "type": "FeatureCollection",
            "name": f"{slot_id}-{entry['active_version']}",
            "features": features,
            "slot": slot_id,
            "version": entry["active_version"],
            "source_file": name,
            "truncated": len(data.get("features") or []) > len(features),
            "preview_note": "直接读取该槽位 GeoJSON。",
        }
    fields = PREVIEW_FIELDS.get(slot_id)
    l1 = active_entry("L1_optical_change")
    if fields is None or not l1:
        raise LayerError(f"{slot_id} 当前版本没有可预览的矢量，且 L1 未激活")
    from mining_watch import layer_features

    layers = layer_features.active_layers(refresh=True)
    base = Path(l1["directory"])
    raw = []
    for name in ("candidates_land.geojson", "candidates_river.geojson"):
        raw.extend((_read_json(base / name, {}).get("features") or []))
    out = []
    for feature in raw:
        layer_features.enrich_feature(feature, layers=layers)
        props = feature.get("properties") or {}
        attribute = next((field for field in fields if props.get(field) is not None), None)
        if attribute is None:
            continue
        props["_preview_attribute"] = attribute
        out.append(feature)
        if len(out) >= max(1, min(int(limit or 500), 2000)):
            break
    return {
        "type": "FeatureCollection",
        "name": f"{slot_id}-overlay-{entry['active_version']}",
        "features": out,
        "slot": slot_id,
        "version": entry["active_version"],
        "source_file": "L1 candidates + slot attributes",
        "truncated": len(out) >= max(1, min(int(limit or 500), 2000)),
        "preview_note": ("预览为 L1 候选叠加该槽位属性，只用于查看覆盖与取值，"
                         "不代表新增图斑或执法结论。"),
    }


# -------------------------------------------------------------- run records
def write_run_record(record: dict) -> None:
    run_id = str(record.get("run_id") or "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", run_id):
        raise LayerError(f"非法运行号：{run_id!r}")
    _write_json_atomic(RUNS_BASE / f"{run_id}.json", record)


def list_run_records(limit: int = 20) -> list[dict]:
    if not RUNS_BASE.is_dir():
        return []
    items = []
    for path in sorted(RUNS_BASE.glob("*.json"), reverse=True)[:max(1, int(limit))]:
        data = _read_json(path, {})
        if data:
            items.append(data)
    return items


def collect_files(directory: str | Path) -> dict[str, Path]:
    """扫描本地目录，返回 原始相对路径→Path；调用方再用 canonical_name 归一。"""
    root = Path(directory)
    if not root.is_dir():
        raise LayerError(f"目录不存在：{root}")
    out: dict[str, Path] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.name != "checksums.sha256":
            out[str(path.relative_to(root)).replace("\\", "/")] = path
    return out