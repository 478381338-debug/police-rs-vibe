"""三平台（GEE / CDSE / 地理空间数据云）共享数据契约。

本模块只做“契约与校验”，不负责联网取数。所有平台产物必须遵守：
- 每次运行独立目录 `data/yantai_<platform>/<run_id>/`，不覆盖历史运行；
- `manifest.json` 至少包含 run_id / as_of / crs / scale_offset / limitations；
- 面积按 EPSG:32651 投影坐标计算，展示几何保持 EPSG:4326；
- 缺失值写 null，禁止补 0；InSAR 只接受带 mm 单位、相干性与轨道元的数据，
  `*.sltd.*`（斜距对流层延迟）一律拒绝。

平台注册表 `data/yantai_<platform>/runs.json`：
    {"runs": [{"run_id": ..., "status": "accepted|planned|failed", "as_of": ...}]}
只把 `status="accepted"` 且 manifest 校验通过的最新运行暴露给 API。
"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import numpy as np

RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
PLATFORMS = ("gee", "cdse", "gscloud")
PLATFORM_LABELS = {
    "gee": "Google Earth Engine",
    "cdse": "Copernicus Data Space Ecosystem",
    "gscloud": "地理空间数据云",
}
REQUIRED_MANIFEST_KEYS = ("run_id", "as_of", "crs", "scale_offset", "limitations")
VALID_RUN_STATUS = {"accepted", "planned", "failed", "awaiting_review"}
ANALYSIS_CRS = "EPSG:32651"
DISPLAY_CRS = "EPSG:4326"

# 陆地/河道双通道：河道必须保留 SCL=6 水体像元。
VALID_SCL_LAND = (4, 5, 7)
VALID_SCL_RIVER = (4, 5, 6, 7)

# BOA_ADD_OFFSET 自 Processing Baseline 04.00 起为 -1000（DN 需减 1000）。
PB_OFFSET_BASELINE = "04.00"
BOA_ADD_OFFSET_NEW = -1000.0
REFLECTANCE_SCALE = 0.0001


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def today_iso() -> str:
    return datetime.now(timezone.utc).astimezone().date().isoformat()


def read_json(path: str | Path, default: Any) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: str | Path, value: Any) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    tmp.replace(p)
    return p


def run_id_ok(run_id: str) -> bool:
    return bool(RUN_ID_RE.fullmatch(str(run_id or "")))


# ---------------------------------------------------------------- 运行注册表
def registry_path(base: str | Path) -> Path:
    return Path(base) / "runs.json"


def list_runs(base: str | Path) -> list[dict]:
    raw = read_json(registry_path(base), {})
    items = raw.get("runs") if isinstance(raw, dict) else raw
    return [dict(x) for x in (items or []) if isinstance(x, dict)]


def register_run(base: str | Path, record: dict) -> dict:
    """登记一次运行；同 run_id 覆盖登记信息，不触碰运行目录内容。"""
    run_id = str(record.get("run_id") or "")
    if not run_id_ok(run_id):
        raise ValueError(f"非法 run_id：{run_id!r}")
    status = str(record.get("status") or "accepted")
    if status not in VALID_RUN_STATUS:
        raise ValueError(f"status 只能是 {sorted(VALID_RUN_STATUS)}")
    runs = {r.get("run_id"): r for r in list_runs(base) if r.get("run_id")}
    runs[run_id] = {**record, "run_id": run_id, "status": status,
                    "registered_at": record.get("registered_at") or now_iso()}
    ordered = sorted(runs.values(), key=lambda r: (str(r.get("as_of") or ""), r["run_id"]))
    write_json(registry_path(base), {"runs": ordered})
    return runs[run_id]


def _manifest_ok(directory: Path) -> bool:
    manifest = read_json(directory / "manifest.json", {})
    return not validate_manifest(manifest)


def latest_run(base: str | Path, *, status: str = "accepted") -> Path | None:
    """返回最新可用运行目录；注册表缺失时回退扫描目录（只认 accepted manifest）。"""
    base = Path(base)
    candidates: list[tuple[str, str, Path]] = []
    for record in list_runs(base):
        if record.get("status") != status:
            continue
        directory = base / str(record.get("run_id"))
        if directory.is_dir() and _manifest_ok(directory):
            candidates.append((str(record.get("as_of") or ""), directory.name, directory))
    if not candidates and base.is_dir():
        for directory in base.iterdir():
            if not directory.is_dir() or not _manifest_ok(directory):
                continue
            manifest = read_json(directory / "manifest.json", {})
            if str(manifest.get("status") or "accepted") != status:
                continue
            candidates.append((str(manifest.get("as_of") or ""), directory.name, directory))
    if not candidates:
        return None
    return max(candidates)[2]


def manifest_of(directory: str | Path) -> dict:
    return read_json(Path(directory) / "manifest.json", {})


# ------------------------------------------------------------ 数据契约校验
def validate_manifest(manifest: dict, platform: str | None = None) -> list[str]:
    """返回错误列表；空列表表示通过。"""
    errors: list[str] = []
    if not isinstance(manifest, dict):
        return ["manifest 不是 JSON 对象"]
    for key in REQUIRED_MANIFEST_KEYS:
        if key not in manifest:
            errors.append(f"缺少 manifest.{key}")
    run_id = manifest.get("run_id")
    if run_id and not run_id_ok(run_id):
        errors.append(f"manifest.run_id 非法：{run_id!r}")
    if platform and manifest.get("platform") and manifest.get("platform") != platform:
        errors.append(f"manifest.platform={manifest.get('platform')!r} 与目录平台 {platform!r} 不一致")
    crs = manifest.get("crs")
    if isinstance(crs, str) and "32651" not in crs:
        # 允许显式声明展示/分析双坐标系
        if not isinstance(crs, dict) or "32651" not in json.dumps(crs, ensure_ascii=False):
            errors.append("manifest.crs 未声明 EPSG:32651 分析坐标系")
    scale = manifest.get("scale_offset")
    if scale is not None and not isinstance(scale, (dict, str)):
        errors.append("manifest.scale_offset 必须是对象或字符串")
    limitations = manifest.get("limitations")
    if not isinstance(limitations, list) or not limitations:
        errors.append("manifest.limitations 必须是非空列表")
    return errors


def validate_candidates(features: Iterable[dict], *, platform: str = "gee") -> list[str]:
    """校验候选 GeoJSON 要素：几何、面积、NaN。"""
    errors: list[str] = []
    for index, feature in enumerate(features):
        props = feature.get("properties") or {}
        fid = props.get("id") or props.get("event_id") or f"#{index}"
        geom = feature.get("geometry")
        if not geom or not geom.get("coordinates"):
            errors.append(f"{fid}: 缺少几何")
            continue
        if _has_nonfinite(geom.get("coordinates")):
            errors.append(f"{fid}: 几何含 NaN/Inf")
        area = props.get("area_m2_utm32651")
        if area is None:
            errors.append(f"{fid}: 缺少 area_m2_utm32651")
        elif not isinstance(area, (int, float)) or not math.isfinite(float(area)) or float(area) <= 0:
            errors.append(f"{fid}: area_m2_utm32651 非法：{area!r}")
    return errors


def _has_nonfinite(value: Any) -> bool:
    if isinstance(value, (int, float)):
        return not math.isfinite(float(value))
    if isinstance(value, (list, tuple)):
        return any(_has_nonfinite(v) for v in value)
    if isinstance(value, dict):
        return any(_has_nonfinite(v) for v in value.values())
    return False


def transform_geometry(geometry: dict, src: str, dst: str) -> dict:
    """几何重投影，优先 pyproj；Web 环境没有 pyproj 时退回 rasterio/GDAL。"""
    from shapely.geometry import mapping, shape
    from shapely.ops import transform as shp_transform

    try:
        from pyproj import Transformer

        transformer = Transformer.from_crs(src, dst, always_xy=True)
        return mapping(shp_transform(transformer.transform, shape(geometry)))
    except ImportError:
        from rasterio.warp import transform as rio_transform

        def _fn(x, y, z=None):
            tx, ty = rio_transform(src, dst, x, y)
            return tx, ty

        return mapping(shp_transform(_fn, shape(geometry)))


def area_m2_utm32651(geometry: dict) -> float | None:
    """按 EPSG:32651 计算面积（平方米）。失败返回 None，不猜。"""
    if not geometry:
        return None
    try:
        from shapely.geometry import shape

        geom = shape(geometry)
        if geom.is_empty or not geom.is_valid:
            return None
        projected = shape(transform_geometry(geometry, DISPLAY_CRS, ANALYSIS_CRS))
        return round(float(projected.area), 2)
    except Exception:
        return None


def center_lonlat(geometry: dict) -> list[float] | None:
    try:
        from shapely.geometry import shape

        geom = shape(geometry)
        if geom.is_empty:
            return None
        c = geom.representative_point()
        return [round(float(c.x), 6), round(float(c.y), 6)]
    except Exception:
        return None


# ---------------------------------------------------------------- 反射率口径
def processing_baseline_value(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    match = re.search(r"(\d{1,2})[._](\d{1,2})", text)
    if match:
        return float(f"{match.group(1)}.{match.group(2)}")
    try:
        return float(text)
    except ValueError:
        return None


def boa_add_offset(processing_baseline: Any = None,
                   explicit_offset: Any = None) -> dict:
    """返回反射率换算口径。

    - harmonized（GEE S2_SR_HARMONIZED）：DN * 0.0001，offset=0；
    - 非对齐基线（CDSE/MPC/Earth Search）：PB>=04.00 → offset=-1000，
      即 (DN - 1000) / 10000；PB<04.00 → offset=0。
    解析不到 PB 且无显式 offset 时返回 verified=False，调用方不得写死公式。
    """
    if explicit_offset is not None:
        try:
            offset = float(explicit_offset)
        except (TypeError, ValueError):
            offset = None
        if offset is not None:
            return {
                "mode": "boa_offset" if offset else "harmonized",
                "offset": offset,
                "scale": REFLECTANCE_SCALE,
                "formula": f"(DN {'-' if offset < 0 else '+'} {abs(offset):g}) * 0.0001",
                "verified": True,
                "source": "explicit_boa_add_offset",
            }
    pb = processing_baseline_value(processing_baseline)
    if pb is None:
        return {
            "mode": "unknown",
            "offset": None,
            "scale": REFLECTANCE_SCALE,
            "formula": None,
            "verified": False,
            "source": "processing_baseline_missing",
        }
    offset = BOA_ADD_OFFSET_NEW if pb >= 4.0 else 0.0
    return {
        "mode": "boa_offset" if offset else "harmonized",
        "offset": offset,
        "scale": REFLECTANCE_SCALE,
        "formula": (f"(DN - {abs(offset):g}) * 0.0001" if offset
                    else "DN * 0.0001"),
        "verified": True,
        "source": "processing_baseline",
        "processing_baseline": str(processing_baseline),
    }


def harmonized_scale() -> dict:
    return {
        "mode": "harmonized",
        "offset": 0.0,
        "scale": REFLECTANCE_SCALE,
        "formula": "DN * 0.0001",
        "verified": True,
        "source": "gee_sr_harmonized",
    }


def scale_only_scale(source: str = "boa_offset_already_applied") -> dict:
    """供方已在像素里扣过 BOA_ADD_OFFSET，只能乘尺度，绝不能再减 1000。

    Earth Search 的 COG 带 `earthsearch:boa_offset_applied: true`；再减一次会
    把蓝/红波段压出 40%–60% 负值，是 BSI/NDVI 除零爆炸的第一根因。
    """
    return {
        "mode": "scale_only",
        "offset": 0.0,
        "scale": REFLECTANCE_SCALE,
        "formula": "DN * 0.0001（供方已应用 BOA_ADD_OFFSET）",
        "verified": True,
        "source": source,
    }


def sanitize_reflectance(arr: np.ndarray, neg_floor: float = -0.02) -> np.ndarray:
    """反射率物理口径保护：明显负值记 NaN，其余截断到 [0, 1]。

    与 GEE `S2_SR_HARMONIZED`（uint16，负值自然截 0）对齐；-0.02 以内的
    负值是噪声，截 0；更负说明 offset/scale 口径错，保留 NaN 让门禁暴露。
    """
    out = np.asarray(arr, dtype="float32")
    out = np.where(out < float(neg_floor), np.nan, out)
    return np.clip(out, 0.0, 1.0).astype("float32")


def apply_boa_scale(arr: np.ndarray, props: dict,
                    *, looks_dn_threshold: float = 1.5) -> np.ndarray:
    """按 item 属性把 DN 换算为反射率并做物理保护。

    mode=scale_only 只乘 0.0001；mode=boa_offset/harmonized 按 offset 换算。
    """
    out = np.asarray(arr, dtype="float32")
    finite = out[np.isfinite(out)]
    if not finite.size:
        return out
    if float(np.percentile(finite, 99)) <= looks_dn_threshold:
        return sanitize_reflectance(out)
    mode = props.get("_scale_mode")
    offset = props.get("_boa_add_offset")
    scale = float(props.get("_reflectance_scale") or REFLECTANCE_SCALE)
    if mode in ("boa_offset", "harmonized", "scale_only") and offset is not None:
        out = (out + float(offset)) * scale
    else:
        out = out / 10000.0
    return sanitize_reflectance(out)


def attach_scale(item: dict, scale: dict) -> dict:
    """把反射率口径挂到 STAC item 上，供 rasterio 读取端使用。"""
    props = item.setdefault("properties", {})
    if scale.get("offset") is not None:
        props["_boa_add_offset"] = float(scale["offset"])
        props["_reflectance_scale"] = float(scale.get("scale") or REFLECTANCE_SCALE)
        props["_scale_mode"] = scale.get("mode") or "unknown"
        props["_scale_source"] = scale.get("source")
    return item


# ---------------------------------------------------------------- InSAR 契约
INSAR_FORBIDDEN_RE = re.compile(r"sltd", re.IGNORECASE)
INSAR_REQUIRED_META = (
    "orbit_direction",
    "relative_orbit",
    "reference_date",
    "unit",
)


def validate_insar_manifest(manifest: dict) -> list[str]:
    errors = validate_manifest(manifest, platform="cdse")
    if not isinstance(manifest, dict):
        return errors
    insar = manifest.get("insar") or {}
    if not insar:
        errors.append("manifest.insar 缺失")
        return errors
    for key in INSAR_REQUIRED_META:
        if insar.get(key) in (None, ""):
            errors.append(f"manifest.insar.{key} 缺失")
    unit = str(insar.get("unit") or "").lower()
    if unit not in ("mm", "mm/yr", "mm/year", "mm/yr."):
        errors.append(f"InSAR 单位必须是 mm 或 mm/yr，收到 {insar.get('unit')!r}")
    for key in ("orbit_direction", "relative_orbit"):
        if INSAR_FORBIDDEN_RE.search(str(insar.get(key) or "")):
            errors.append(f"InSAR 元数据含 sltd 语义：{key}")
    return errors


def reject_sltd(path: str | Path) -> None:
    if INSAR_FORBIDDEN_RE.search(Path(path).name):
        raise ValueError(f"拒绝 sltd 产物：{path}（斜距对流层延迟不是地表位移）")


def coherence_ok(value: Any, threshold: float = 0.35) -> bool:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v) and v >= threshold


def strength_from_velocity(vel_mm_yr: Any, coherence: Any,
                           *, coherence_min: float = 0.35,
                           single_period_mm: Any = None,
                           valid_pixel_count: int | None = None,
                           span_days: float | None = None) -> tuple[float | None, str]:
    """把 LOS 速率映射为 F10 强度；失相干或未达异常门槛写 None（不是 0）。

    短基线/低空间支撑（<=2 个有效相干像元或跨度 <180 天）不得给满分：
    速率只能表述为“观测窗内 LOS 视线向短基线增量等效速率”。
    """
    low_support = ((valid_pixel_count is not None and int(valid_pixel_count) <= 2)
                   or (span_days is not None and float(span_days) < 180.0))
    if not coherence_ok(coherence, coherence_min):
        return None, "传感器级失相干（coherence < 0.35），F10 记 null"
    try:
        vel = float(vel_mm_yr)
    except (TypeError, ValueError):
        vel = None
    if vel is not None and math.isfinite(vel):
        mag = abs(vel)
        if low_support:
            return 0.33, (
                f"low_spatial_support：有效相干像元 {valid_pixel_count}、"
                f"跨度 {span_days} 天；|LOS| {mag:.1f} mm/yr 仅作"
                "短基线 LOS 视线向位移速率辅助信号，非年垂直沉降")
        if mag >= 30.0:
            return 1.0, f"|LOS| {mag:.1f} mm/yr ≥ 30，局部沉降/抬升明显"
        if mag >= 15.0:
            return 0.67, f"|LOS| {mag:.1f} mm/yr ≥ 15，达局部异常门槛"
        if mag >= 5.0:
            return 0.33, f"|LOS| {mag:.1f} mm/yr，弱信号，仅作旁证"
        return None, f"|LOS| {mag:.1f} mm/yr 未达异常门槛，F10 记 null"
    try:
        single = abs(float(single_period_mm))
    except (TypeError, ValueError):
        single = None
    if single is not None and math.isfinite(single):
        if low_support:
            return 0.33, "low_spatial_support：单期位移仅作辅助参考，不给满分"
        if single >= 20.0:
            return 0.67, f"单期 LOS 突变 {single:.1f} mm ≥ 20"
        return None, f"单期 LOS 突变 {single:.1f} mm 未达门槛，F10 记 null"
    return None, "无有效速率/单期位移，F10 记 null（不补 0）"


# ------------------------------------------------------------- 河流观测契约
SCENE_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})T\d{6}")


def date_from_scene_id(scene_id: Any) -> str | None:
    """从 Sentinel-2 `system:index`（YYYYMMDDTHHMMSS_...）取真实成像日期。

    GEE 导出的 `date` 属性出现过 `2026-12-337` 这类“日字段写成年内第几天”
    的坏值；`scene_id` 前 8 位是权威成像时间，用它回写日期不是猜测。
    """
    match = SCENE_DATE_RE.match(str(scene_id or "").strip())
    if not match:
        return None
    try:
        from datetime import date as _date

        return _date(int(match.group(1)), int(match.group(2)),
                     int(match.group(3))).isoformat()
    except ValueError:
        return None


def normalize_river_observation(payload: dict) -> dict:
    """把 GEE 导出的河道观测统一为：
    {"segments":[{"id","name","observations":[{date,scene_id,valid_ratio,status,cloud_pct}],
                  "max_gap_days","valid_days","degraded_days","gap_days"}]}

    `date` 优先取 `scene_id` 前 8 位的真实成像日期；坏值原样保留在
    `date_raw` 供审计，不静默丢弃。
    """
    if not isinstance(payload, dict):
        return {"segments": []}
    segments = payload.get("segments")
    if segments is None and isinstance(payload.get("rivers"), list):
        segments = payload["rivers"]
    out = []
    for seg in segments or []:
        observations = []
        for obs in seg.get("observations") or []:
            ratio = obs.get("valid_ratio")
            status = obs.get("status")
            if status not in ("valid", "degraded", "gap", "gap_no_corridor"):
                status = _obs_status(ratio)
            raw_date = str(obs.get("date") or obs.get("acquired_at") or "").strip() or None
            date_short = raw_date[:10] if raw_date else None
            scene_date = date_from_scene_id(obs.get("scene_id"))
            item = {
                "date": scene_date or date_short,
                "scene_id": obs.get("scene_id"),
                "valid_ratio": None if ratio is None else round(float(ratio), 4),
                "status": status,
                "cloud_pct": obs.get("cloud_pct"),
                "river_pixels": obs.get("river_pixels"),
            }
            if scene_date and raw_date and scene_date != date_short:
                item["date_raw"] = raw_date
                item["date_source"] = "scene_id"
            observations.append(item)
        observations.sort(key=lambda x: x.get("date") or "")
        dates = [o["date"] for o in observations if o.get("date")]
        out.append({
            "id": seg.get("id") or seg.get("name"),
            "name": seg.get("name") or seg.get("id"),
            "observations": observations,
            "valid_days": sum(1 for o in observations if o["status"] == "valid"),
            "degraded_days": sum(1 for o in observations if o["status"] == "degraded"),
            "gap_days": sum(1 for o in observations
                            if o["status"] in ("gap", "gap_no_corridor")),
            "max_gap_days": seg.get("max_gap_days", _max_gap_days(dates)),
            "first_observation": dates[0] if dates else None,
            "last_observation": dates[-1] if dates else None,
        })
    return {"segments": out, "generated_at": payload.get("generated_at")}


def _obs_status(ratio: Any) -> str:
    try:
        r = float(ratio)
    except (TypeError, ValueError):
        return "gap"
    if r >= 0.80:
        return "valid"
    if r >= 0.30:
        return "degraded"
    return "gap"


def _max_gap_days(dates: list[str]) -> int | None:
    from datetime import date as _date

    parsed = []
    for d in dates:
        try:
            parsed.append(_date.fromisoformat(d))
        except ValueError:
            continue
    if len(parsed) < 2:
        return None
    parsed.sort()
    return max((b - a).days for a, b in zip(parsed, parsed[1:]))