"""外业回传当场质检（方案 2）：清单快照、端侧预检作业与多图覆盖。

边界：
1. 预检只处理压缩副本，不改动、不替代原有证据原件上传链路；
2. 视觉模型只描述可见内容，不给出违法结论；模型不可用时明确降级为人工，不伪造语义结果；
3. 几何扇区只提供朝向先验，遮挡与真实可见内容仍以照片和人工核验为准；
4. 迟到结果必须与当前图片清单摘要一致才允许回填，外部照片引用一律丢弃。
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageFilter, ImageOps
import requests

from app import config, storage
from app.case_api import _mime_for
from app import case_store as store

INSTANCE = Path(os.getenv("POLICE_INSTANCE_DIR", str(config.ROOT / "instance")))
PREVIEW_DIR = INSTANCE / "evidence_precheck"


def _preview_stored_path(case_id: str, job_id: str, photo_id: str, suffix: str,
                         data: bytes, sha: str) -> str:
    """预检副本落存储：单机写本地目录，多机部署写 OBS 私有桶。"""
    if storage.BACKEND == "local":
        folder = PREVIEW_DIR / case_id / job_id
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{photo_id}{suffix}"
        path.write_bytes(data)
        return str(path)
    return storage.put_bytes(case_id, f"precheck_{job_id}_{photo_id}{suffix}", data)


def _photo_local_path(stored_path: str) -> Path:
    """stored_path 可能是本地路径或 obs:// URI；后者先落到本地缓存再读。"""
    if str(stored_path).startswith(("obs://", "s3://")):
        return storage.materialize(str(stored_path))
    return Path(stored_path)
ENGINE_VERSION = "precheck-20261209"
TEMPLATE_VERSION = "evid-v1"
MAX_PHOTOS = int(os.getenv("POLICE_PRECHECK_MAX_PHOTOS", "8"))
MAX_PREVIEW_BYTES = int(os.getenv("POLICE_PRECHECK_MAX_PREVIEW_KB", "320")) * 1024
PREVIEW_MAX_EDGE = int(os.getenv("POLICE_PRECHECK_MAX_EDGE", "1024"))
SECTOR_HALF_DEG = float(os.getenv("POLICE_PRECHECK_SECTOR_HALF_DEG", "32.5"))
SECTOR_MIN_M = float(os.getenv("POLICE_PRECHECK_SECTOR_MIN_M", "2"))
SECTOR_MAX_M = float(os.getenv("POLICE_PRECHECK_SECTOR_MAX_M", "500"))
MAX_ACCURACY_M = float(os.getenv("POLICE_PRECHECK_MAX_ACCURACY_M", "50"))
MAGNETIC_DECLINATION_DEG = os.getenv("POLICE_PRECHECK_MAGNETIC_DECLINATION_DEG", "").strip()
EARLY_LIMIT_MIN = 30
LATE_LIMIT_MIN = 5
DHASH_NEAR = 6
ANGLE_DISTINCT_DEG = 15.0

RESULT_VALUES = ("covered", "uncertain", "missing", "manual")
PHOTO_RESULTS = ("covered", "uncertain", "missing")

DEFAULT_ITEMS: list[dict[str, Any]] = [
    {
        "item_id": "panorama",
        "title": "全景",
        "acceptance_text": "包含工单图斑整体及周边道路/建筑等参照物的清晰全景，能判断拍摄方位。",
        "required": True,
        "min_photos": 1,
        "cross_view": False,
        "alternatives": ["现场无开阔视野时，可提交文字说明并交由内业核对。"],
    },
    {
        "item_id": "boundary",
        "title": "目标边界",
        "acceptance_text": "能看清图斑至少两处边界与相邻地表的分界（边界桩、道路、围栏或地表突变）。",
        "required": True,
        "min_photos": 2,
        "cross_view": True,
        "alternatives": ["边界被植被或堆料完全遮挡时，可补拍另一侧或提交说明由内业核对。"],
    },
    {
        "item_id": "disturbance_detail",
        "title": "新增扰动细节",
        "acceptance_text": "近距离呈现新增扰动、取土或堆料的细节，并带可判断规模的参照物。",
        "required": True,
        "min_photos": 1,
        "cross_view": False,
        "alternatives": ["存在安全风险不能靠近时，可远距离变焦补拍并说明。"],
    },
]

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False
_GEOM_CACHE: dict[str, tuple[float, Any]] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _utc(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _ensure_schema() -> None:
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with _SCHEMA_LOCK:
        if _SCHEMA_READY:
            return
        PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
        with store.write_conn() as conn:
            conn.executescript(
                """
CREATE TABLE IF NOT EXISTS evidence_checklists (
    task_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    checklist_version TEXT NOT NULL,
    items TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evidence_precheck_jobs (
    job_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    checkin_id TEXT,
    photo_set_digest TEXT NOT NULL,
    engine_version TEXT NOT NULL,
    checklist_version TEXT NOT NULL,
    status TEXT NOT NULL,
    requested_by INTEGER,
    requested_by_name TEXT,
    result TEXT,
    error TEXT,
    agent_run_id TEXT,
    elapsed_ms INTEGER,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_precheck_case ON evidence_precheck_jobs(case_id, created_at);
CREATE INDEX IF NOT EXISTS idx_precheck_digest ON evidence_precheck_jobs(task_id, photo_set_digest);
CREATE TABLE IF NOT EXISTS evidence_precheck_photos (
    job_id TEXT NOT NULL,
    photo_id TEXT NOT NULL,
    filename TEXT,
    stored_path TEXT NOT NULL,
    preview_sha256 TEXT NOT NULL,
    orig_sha256 TEXT,
    width INTEGER,
    height INTEGER,
    dhash TEXT,
    meta TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY(job_id, photo_id)
);
CREATE TABLE IF NOT EXISTS evidence_precheck_notes (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    note TEXT NOT NULL,
    actor_name TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_precheck_notes_job ON evidence_precheck_notes(job_id, created_at);
CREATE TABLE IF NOT EXISTS evidence_precheck_overrides (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    result TEXT NOT NULL,
    reason TEXT NOT NULL,
    actor_id INTEGER,
    actor_name TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_precheck_overrides_job ON evidence_precheck_overrides(job_id, created_at);
"""
            )
        _SCHEMA_READY = True


def _task_row(task_id: str) -> dict:
    _ensure_schema()
    with store.read_conn() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise LookupError("任务不存在")
    return dict(row)


def _checklist_version(case_id: str, task_id: str) -> str:
    return f"{TEMPLATE_VERSION}-{hashlib.sha256(f'{case_id}:{task_id}'.encode()).hexdigest()[:10]}"


def checklist_for_task(case_id: str, task_id: str) -> dict:
    """工单读取已生效清单快照；同一任务后续读取不再变化。"""
    task = _task_row(task_id)
    if task["case_id"] != case_id:
        raise PermissionError("任务不属于该案件")
    _ensure_schema()
    with store.read_conn() as conn:
        row = conn.execute("SELECT * FROM evidence_checklists WHERE task_id=?", (task_id,)).fetchone()
    if not row:
        version = _checklist_version(case_id, task_id)
        with store.write_conn() as conn:
            conn.execute(
                "INSERT INTO evidence_checklists(task_id, case_id, checklist_version, items, created_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(task_id) DO NOTHING",
                (task_id, case_id, version, json.dumps(DEFAULT_ITEMS, ensure_ascii=False), _now()),
            )
            row = conn.execute("SELECT * FROM evidence_checklists WHERE task_id=?", (task_id,)).fetchone()
    items = json.loads(row["items"] or "[]")
    return {
        "task_id": task_id,
        "case_id": case_id,
        "checklist_version": row["checklist_version"],
        "items": items,
        "engine_version": ENGINE_VERSION,
        "sector": {
            "half_deg": SECTOR_HALF_DEG,
            "min_m": SECTOR_MIN_M,
            "max_m": SECTOR_MAX_M,
            "max_accuracy_m": MAX_ACCURACY_M,
            "version": _sector_version(),
        },
        "photo_rules": {
            "max_photos": MAX_PHOTOS,
            "max_edge": PREVIEW_MAX_EDGE,
            "max_preview_kb": MAX_PREVIEW_BYTES // 1024,
        },
    }


def _sector_version() -> str:
    return (
        f"sector-v1:half={SECTOR_HALF_DEG:g}:range={SECTOR_MIN_M:g}-{SECTOR_MAX_M:g}"
        f":acc={MAX_ACCURACY_M:g}"
    )


# ---------------- 目标几何 ----------------

def _load_geojson(path: Path) -> dict | None:
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    cached = _GEOM_CACHE.get(str(path))
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    _GEOM_CACHE[str(path)] = (mtime, data)
    return data


def _polygon_from_geometry(geom: Any) -> list[list[tuple[float, float]]] | None:
    """返回环列表；只接受 Polygon/MultiPolygon，其他几何不用于朝向判断。"""
    if not isinstance(geom, dict):
        return None
    kind = str(geom.get("type") or "")
    coords = geom.get("coordinates")
    rings: list[list[tuple[float, float]]] = []
    if kind == "Polygon" and isinstance(coords, list):
        for ring in coords:
            pts = [(float(p[0]), float(p[1])) for p in ring if isinstance(p, (list, tuple)) and len(p) >= 2]
            if len(pts) >= 3:
                rings.append(pts)
    elif kind == "MultiPolygon" and isinstance(coords, list):
        for poly in coords:
            if not isinstance(poly, list):
                continue
            for ring in poly:
                pts = [(float(p[0]), float(p[1])) for p in ring if isinstance(p, (list, tuple)) and len(p) >= 2]
                if len(pts) >= 3:
                    rings.append(pts)
    return rings or None


def _source_geometry(snapshot: dict) -> list[list[tuple[float, float]]] | None:
    props = snapshot.get("properties") or {}
    for key in ("geometry", "geojson", "footprint"):
        rings = _polygon_from_geometry(props.get(key))
        if rings:
            return rings
    source_type = str(snapshot.get("source_type") or "")
    source_id = str(snapshot.get("source_id") or "")
    if source_type in ("hotspot", "grid") and source_id:
        fname = "hotspots.geojson" if source_type == "hotspot" else "risk_grid.geojson"
        data = _load_geojson(config.DATA / fname)
        for feat in (data or {}).get("features") or []:
            fp = feat.get("properties") or {}
            fid = fp.get("id") if source_type == "hotspot" else fp.get("cell_id")
            if str(fid) == source_id:
                rings = _polygon_from_geometry(feat.get("geometry"))
                if rings:
                    return rings
    return None


def target_geometry(case: dict) -> dict:
    """优先真实图斑多边形，其次矩形/面积圆/案件点；返回来源标签供审计。"""
    try:
        snapshot = json.loads(case.get("data_snapshot") or "{}")
    except ValueError:
        snapshot = {}
    props = snapshot.get("properties") or {}
    rings = _source_geometry(snapshot)
    if rings:
        return {"rings": rings, "source": f"{snapshot.get('source_type') or 'snapshot'}:{snapshot.get('source_id') or 'polygon'}"}
    bbox = props.get("bbox")
    if isinstance(bbox, list) and len(bbox) >= 4:
        w, s, e, n = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
        if e > w and n > s:
            return {"rings": [[(w, s), (e, s), (e, n), (w, n), (w, s)]], "source": "snapshot:bbox"}
    lon, lat = case.get("lon"), case.get("lat")
    if lon is None or lat is None:
        return {"rings": None, "source": "unresolved", "center": None, "radius_m": None}
    area_ha = props.get("area_ha")
    radius = 120.0
    try:
        if area_ha and float(area_ha) > 0:
            radius = max(15.0, min(800.0, math.sqrt(float(area_ha) * 10000 / math.pi)))
    except (TypeError, ValueError):
        pass
    return {
        "rings": None,
        "center": (float(lon), float(lat)),
        "radius_m": radius,
        "source": "case:point-radius" if not area_ha else "case:area-radius",
    }


def _project(lon: float, lat: float, lon0: float, lat0: float) -> tuple[float, float]:
    r = 6378137.0
    rad = math.pi / 180
    x = (lon - lon0) * rad * r * math.cos(lat0 * rad)
    y = (lat - lat0) * rad * r
    return x, y


def _angle_diff(a: float, b: float) -> float:
    d = abs((a - b) % 360.0)
    return 360.0 - d if d > 180.0 else d


def _bearing(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    rad = math.pi / 180
    y = math.sin((lon2 - lon1) * rad) * math.cos(lat2 * rad)
    x = math.cos(lat1 * rad) * math.sin(lat2 * rad) - math.sin(lat1 * rad) * math.cos(lat2 * rad) * math.cos((lon2 - lon1) * rad)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _sector_polygon(radius: float, half_deg: float, heading: float,
                    steps: int = 32, origin: tuple[float, float] = (0.0, 0.0)) -> list[tuple[float, float]]:
    ox, oy = origin
    pts: list[tuple[float, float]] = [(ox, oy)]
    for i in range(steps + 1):
        ang = math.radians(heading - half_deg + (2 * half_deg) * i / steps)
        pts.append((ox + radius * math.sin(ang), oy + radius * math.cos(ang)))
    return pts


def _point_in_rings(x: float, y: float, rings: list[list[tuple[float, float]]]) -> bool:
    inside = False
    for ring in rings:
        n = len(ring)
        j = n - 1
        for i in range(n):
            xi, yi = ring[i]
            xj, yj = ring[j]
            if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi + 1e-12) + xi):
                inside = not inside
            j = i
    return inside


def _segments_cross(a: tuple[float, float], b: tuple[float, float],
                    c: tuple[float, float], d: tuple[float, float]) -> bool:
    def orient(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    o1, o2 = orient(a, b, c), orient(a, b, d)
    o3, o4 = orient(c, d, a), orient(c, d, b)
    return (o1 * o2 <= 0) and (o3 * o4 <= 0)


def _sector_hit(rings: list[list[tuple[float, float]]], heading: float, accuracy_m: float,
                global_rings: bool = False) -> bool:
    """米制平面上判断扇形是否与目标相交；位置按 GPS 误差圆采样，避免只放大半径。"""
    offsets = [(0.0, 0.0)]
    if accuracy_m > 0:
        for deg in range(0, 360, 45):
            rad = math.radians(deg)
            offsets.append((accuracy_m * math.sin(rad), accuracy_m * math.cos(rad)))
    for ox, oy in offsets:
        if _point_in_rings(ox, oy, rings):
            return True
        shifted = [[(x - ox, y - oy) for x, y in ring] for ring in rings]
        sector = _sector_polygon(SECTOR_MAX_M + accuracy_m, SECTOR_HALF_DEG, heading)
        for ring in shifted:
            for i in range(len(ring)):
                p = ring[i]
                q = ring[(i + 1) % len(ring)]
                if _point_in_rings(p[0], p[1], [sector]):
                    return True
                for j in range(len(sector) - 1):
                    if _segments_cross(p, q, sector[j], sector[j + 1]):
                        return True
    return False


def geometry_flag(photo: dict, target: dict) -> dict:
    lon, lat = photo.get("lon"), photo.get("lat")
    accuracy = photo.get("gps_accuracy_m")
    heading = photo.get("heading_deg")
    ref = str(photo.get("heading_ref") or "unknown").lower()
    base = {"sector_version": _sector_version(), "sector_hit": None, "reason": ""}
    if lon is None or lat is None:
        base["reason"] = "missing_gps"
        base["label"] = "方向待核：缺少拍摄位置"
        return base
    if accuracy is None:
        accuracy = 0.0
    try:
        accuracy = float(accuracy)
    except (TypeError, ValueError):
        accuracy = 0.0
    if accuracy > MAX_ACCURACY_M:
        base["reason"] = "coarse_gps"
        base["label"] = f"方向待核：GPS 精度 ±{accuracy:.0f} m 超过 {MAX_ACCURACY_M:.0f} m"
        return base
    if heading is None or ref in ("unknown", "none", ""):
        base["reason"] = "missing_heading"
        base["label"] = "方向待核：缺少朝向"
        return base
    try:
        heading_used = float(heading) % 360.0
    except (TypeError, ValueError):
        base["reason"] = "bad_heading"
        base["label"] = "方向待核：朝向无效"
        return base
    if ref == "magnetic":
        try:
            declination = float(MAGNETIC_DECLINATION_DEG) if MAGNETIC_DECLINATION_DEG else None
        except ValueError:
            declination = None
        if declination is None:
            base["reason"] = "magnetic_unconverted"
            base["label"] = "方向待核：设备给出磁北，未配置有效磁偏角"
            return base
        heading_used = (heading_used + declination) % 360.0
    elif ref not in ("true_north", "true"):
        base["reason"] = "heading_ref_unsupported"
        base["label"] = f"方向待核：朝向参考 {ref} 不能可靠换算真北"
        return base
    rings = target.get("rings")
    center = target.get("center")
    if rings:
        rings_local = [[_project(p[0], p[1], lon, lat) for p in ring] for ring in rings]
        inside = _point_in_rings(0.0, 0.0, rings_local)
        hit = inside or _sector_hit(rings_local, heading_used, accuracy, global_rings=False)
        distances = [math.hypot(x, y) for ring in rings_local for x, y in ring]
        distance = 0.0 if inside else (min(distances) if distances else None)
        base["inside_target"] = bool(inside)
    elif center:
        x, y = _project(center[0], center[1], lon, lat)
        distance = math.hypot(x, y)
        bearing = (math.degrees(math.atan2(x, y)) + 360.0) % 360.0
        hit = (distance <= SECTOR_MAX_M + accuracy + float(target.get("radius_m") or 0)
               and _angle_diff(bearing, heading_used) <= SECTOR_HALF_DEG)
    else:
        base["reason"] = "target_unresolved"
        base["label"] = "方向待核：工单图斑几何不可用"
        return base
    base["sector_hit"] = bool(hit)
    base["heading_used_deg"] = round(heading_used, 1)
    base["heading_ref"] = ref
    base["gps_accuracy_m"] = round(accuracy, 1)
    if distance is not None:
        base["distance_m"] = round(distance, 1)
    if not hit:
        base["reason"] = "sector_miss"
        base["label"] = "朝向扇区未覆盖图斑，可能未对准目标"
    elif base.get("inside_target"):
        base["reason"] = "sector_hit"
        base["label"] = "拍摄点位于图斑范围内；遮挡与可见内容仍由照片核验"
    else:
        base["reason"] = "sector_hit"
        base["label"] = "朝向扇区覆盖图斑；遮挡与可见内容仍由照片核验"
    return base


# ---------------- 图像质量与指纹 ----------------

def _dhash(image: Image.Image) -> str:
    small = image.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    px = np.asarray(small, dtype=np.int16)
    bits = (px[:, 1:] > px[:, :-1]).flatten()
    value = 0
    for bit in bits:
        value = (value << 1) | int(bool(bit))
    return f"{value:016x}"


def _hamming(a: str, b: str) -> int:
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except ValueError:
        return 64


def _sharpness(image: Image.Image) -> float:
    gray = image.convert("L").resize((min(512, image.width), min(512, image.height)), Image.Resampling.BILINEAR)
    edges = gray.filter(ImageFilter.FIND_EDGES)
    arr = np.asarray(edges, dtype=np.float32)
    return round(float(arr.var()), 2)


def _load_preview(raw: bytes) -> tuple[Image.Image, dict]:
    if not raw:
        raise ValueError("空图片")
    if len(raw) > MAX_PREVIEW_BYTES:
        raise ValueError(f"预检图超过 {MAX_PREVIEW_BYTES // 1024} KB")
    from io import BytesIO

    image = Image.open(BytesIO(raw))
    if image.width * image.height > 40_000_000:
        raise ValueError("预检图像素过大")
    image.load()
    if image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    image = ImageOps.exif_transpose(image)
    if max(image.size) > PREVIEW_MAX_EDGE:
        raise ValueError(f"预检图长边超过 {PREVIEW_MAX_EDGE} px，应在端侧先压缩")
    return image, {"width": image.width, "height": image.height}


def _server_quality(image: Image.Image) -> dict:
    sharp = _sharpness(image)
    return {
        "width": image.width,
        "height": image.height,
        "sharpness": sharp,
        "sharpness_ok": sharp >= 4.0,
        "dhash": _dhash(image),
    }


# ---------------- 视觉模型 ----------------

def vision_enabled() -> bool:
    return (
        os.getenv("POLICE_EVIDENCE_VISION_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
        and bool(os.getenv("POLICE_EVIDENCE_VISION_URL", "").strip())
        and bool(os.getenv("POLICE_EVIDENCE_VISION_KEY", "").strip())
        and bool(os.getenv("POLICE_EVIDENCE_VISION_MODEL", "").strip())
    )


def _vision_endpoint() -> str:
    url = os.getenv("POLICE_EVIDENCE_VISION_URL", "").strip().rstrip("/")
    if url.endswith("/chat/completions"):
        return url
    if re.search(r"/v\d+$", url):
        return url + "/chat/completions"
    return url + "/v1/chat/completions"


def _vision_prompt(items: list[dict]) -> str:
    return (
        "你是外业照片质检器。只描述照片中可见的内容与拍摄视角，不判断违法、不推断人员身份。"
        "针对每个 photo_id，逐项判断它是否单独满足清单要求。\n"
        "清单：\n" + json.dumps(items, ensure_ascii=False) +
        "\n只输出 JSON，不要 Markdown："
        '{"photos":[{"photo_id":"...","visible_features":["..."],'
        '"items":{"<item_id>":{"result":"covered|uncertain|missing","features":["..."]}}}]}'
    )


def _parse_vision_json(text: str) -> dict:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("视觉模型未返回 JSON")
    return json.loads(text[start:end + 1])


def _call_vision(items: list[dict], photos: list[dict]) -> dict:
    content: list[dict] = [{"type": "text", "text": _vision_prompt(items)}]
    for photo in photos:
        raw = _photo_local_path(photo["stored_path"]).read_bytes()
        mime = photo.get("mime") or "image/jpeg"
        b64 = base64.b64encode(raw).decode("ascii")
        content.append({"type": "text", "text": f"photo_id={photo['photo_id']} filename={photo.get('filename') or ''}"})
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
    timeout = float(os.getenv("POLICE_EVIDENCE_VISION_TIMEOUT", "25"))
    payload = {
        "model": os.getenv("POLICE_EVIDENCE_VISION_MODEL", "").strip(),
        "temperature": 0.0,
        "max_tokens": 1400,
        "messages": [
            {"role": "system", "content": "只输出 JSON，不输出解释；不得给出违法或犯罪结论。"},
            {"role": "user", "content": content},
        ],
    }
    res = requests.post(
        _vision_endpoint(),
        headers={
            "Authorization": "Bearer " + os.getenv("POLICE_EVIDENCE_VISION_KEY", "").strip(),
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=timeout,
    )
    res.raise_for_status()
    body = res.json()
    run_id = str(body.get("id") or body.get("request_id") or "")[:120]
    text = (((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
    return {"data": _parse_vision_json(text), "run_id": run_id}


# ---------------- 作业 ----------------

def _sanitize_meta(item: dict, index: int) -> dict:
    def num(key: str) -> float | None:
        value = item.get(key)
        if value is None or value == "":
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    photo_id = str(item.get("photo_id") or f"P{index + 1}")
    photo_id = re.sub(r"[^A-Za-z0-9_-]", "", photo_id)[:40] or f"P{index + 1}"
    return {
        "photo_id": photo_id,
        "filename": str(item.get("filename") or "")[:160],
        "orig_sha256": str(item.get("orig_sha256") or "")[:64].lower(),
        "preview_sha256": str(item.get("preview_sha256") or "")[:64].lower(),
        "lon": num("lon"),
        "lat": num("lat"),
        "gps_accuracy_m": num("gps_accuracy_m"),
        "heading_deg": num("heading_deg"),
        "heading_ref": str(item.get("heading_ref") or "unknown")[:24],
        "exif_time": str(item.get("exif_time") or "")[:40] or None,
        "device_time": str(item.get("device_time") or "")[:40] or None,
        "capture_note": str(item.get("capture_note") or "")[:200],
    }


def photo_set_digest(pairs: list[tuple[str, str]]) -> str:
    text = ";".join(f"{pid}:{sha}" for pid, sha in sorted(pairs))
    return hashlib.sha256(text.encode()).hexdigest()


def create_job(
    case_id: str,
    task_id: str,
    checkin_id: str | None,
    metas: list[dict],
    files: list[Any],
    actor: dict,
) -> dict:
    """保存预检副本并创建异步作业；同一工单/图片集合/版本复用已有作业。"""
    _ensure_schema()
    checklist = checklist_for_task(case_id, task_id)
    if not metas or len(metas) != len(files):
        raise ValueError("照片元数据与预检图数量不一致")
    if len(metas) > MAX_PHOTOS:
        raise ValueError(f"一次最多预检 {MAX_PHOTOS} 张")
    if checkin_id:
        if not store.get_checkin(checkin_id, case_id):
            raise ValueError("签到记录不存在或不属于该案件")
    cleaned = [_sanitize_meta(m, i) for i, m in enumerate(metas)]
    ids = [m["photo_id"] for m in cleaned]
    if len(set(ids)) != len(ids):
        raise ValueError("photo_id 不能重复")
    raw_files: list[tuple[dict, bytes, str, str]] = []
    for meta, upload in zip(cleaned, files):
        mime = _mime_for(meta["filename"] or getattr(upload, "filename", "") or "preview.jpg",
                         getattr(upload, "content_type", None))
        if mime not in ("image/jpeg", "image/png", "image/webp"):
            raise ValueError(f"预检图只接受 JPEG/PNG/WebP：{meta['filename'] or meta['photo_id']}")
        try:
            data = upload.file.read(MAX_PREVIEW_BYTES + 1)
        finally:
            try:
                upload.file.close()
            except Exception:
                pass
        if not data:
            raise ValueError(f"预检图为空：{meta['photo_id']}")
        image, info = _load_preview(data)
        sha = hashlib.sha256(data).hexdigest()
        if meta["preview_sha256"] and meta["preview_sha256"] != sha:
            raise ValueError(f"预检图摘要不一致，可能传输损坏：{meta['photo_id']}")
        raw_files.append((meta, data, sha, mime))

    digest = photo_set_digest([(m["photo_id"], sha) for m, _, sha, _ in raw_files])
    with store.read_conn() as conn:
        existing = conn.execute(
            "SELECT * FROM evidence_precheck_jobs WHERE task_id=? AND photo_set_digest=? "
            "AND engine_version=? AND checklist_version=? AND status IN ('queued','running','done') "
            "ORDER BY created_at DESC LIMIT 1",
            (task_id, digest, ENGINE_VERSION, checklist["checklist_version"]),
        ).fetchone()
    if existing:
        return {"job": _job_payload(dict(existing)), "reused": True}

    job_id = f"PCK-{uuid.uuid4().hex[:10].upper()}"
    stored: list[dict] = []
    with store.write_conn() as conn:
        for meta, data, sha, mime in raw_files:
            image, _ = _load_preview(data)
            quality = _server_quality(image)
            suffix = ".png" if mime == "image/png" else ".webp" if mime == "image/webp" else ".jpg"
            stored_path = _preview_stored_path(
                case_id, job_id, meta["photo_id"], suffix, data, sha)
            photo = dict(meta)
            photo.update(quality)
            photo.update({"stored_path": stored_path, "preview_sha256": sha, "mime": mime})
            stored.append(photo)
            conn.execute(
                "INSERT INTO evidence_precheck_photos(job_id, photo_id, filename, stored_path, preview_sha256, "
                "orig_sha256, width, height, dhash, meta, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, meta["photo_id"], meta["filename"], stored_path, sha, meta["orig_sha256"],
                 quality["width"], quality["height"], quality["dhash"],
                 json.dumps(photo, ensure_ascii=False), _now()),
            )
        conn.execute(
            "INSERT INTO evidence_precheck_jobs(job_id, case_id, task_id, checkin_id, photo_set_digest, "
            "engine_version, checklist_version, status, requested_by, requested_by_name, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, case_id, task_id, checkin_id, digest, ENGINE_VERSION, checklist["checklist_version"],
             "queued", actor.get("id"), actor.get("display_name"), _now(), _now()),
        )
    return {"job": get_job(job_id), "reused": False}


def _job_row(job_id: str) -> dict:
    _ensure_schema()
    with store.read_conn() as conn:
        row = conn.execute("SELECT * FROM evidence_precheck_jobs WHERE job_id=?", (job_id,)).fetchone()
    if not row:
        raise LookupError("预检作业不存在")
    return dict(row)


def _photos(job_id: str) -> list[dict]:
    with store.read_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM evidence_precheck_photos WHERE job_id=? ORDER BY created_at", (job_id,)
        ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        try:
            meta = json.loads(item.pop("meta") or "{}")
        except ValueError:
            meta = {}
        meta.update({k: v for k, v in item.items() if k not in ("stored_path",)})
        meta["stored_path"] = item["stored_path"]
        meta.setdefault("mime", "image/jpeg")
        out.append(meta)
    return out


def _latest_overrides(job_id: str) -> dict[str, dict]:
    with store.read_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM evidence_precheck_overrides WHERE job_id=? ORDER BY created_at", (job_id,)
        ).fetchall()
    latest: dict[str, dict] = {}
    for row in rows:
        latest[row["item_id"]] = dict(row)
    return latest


def _notes(job_id: str) -> list[dict]:
    with store.read_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM evidence_precheck_notes WHERE job_id=? ORDER BY created_at", (job_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def _job_payload(row: dict) -> dict:
    result = None
    if row.get("result"):
        try:
            result = json.loads(row["result"])
        except ValueError:
            result = None
    payload = {
        "job_id": row["job_id"],
        "case_id": row["case_id"],
        "task_id": row["task_id"],
        "checkin_id": row.get("checkin_id"),
        "photo_set_digest": row["photo_set_digest"],
        "version": row["engine_version"],
        "checklist_version": row["checklist_version"],
        "status": row["status"],
        "created_at": row["created_at"],
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
        "elapsed_ms": row.get("elapsed_ms"),
        "agent_run_id": row.get("agent_run_id"),
        "error": row.get("error"),
        "result": result,
    }
    if result:
        payload["result"] = _apply_manual(row["job_id"], result)
    return payload


def _apply_manual(job_id: str, result: dict) -> dict:
    result = json.loads(json.dumps(result, ensure_ascii=False))
    overrides = _latest_overrides(job_id)
    notes = _notes(job_id)
    item_notes: dict[str, list[dict]] = {}
    for note in notes:
        item_notes.setdefault(note["item_id"], []).append(
            {"note": note["note"], "actor_name": note.get("actor_name"), "created_at": note["created_at"]}
        )
    for item in result.get("items") or []:
        override = overrides.get(item["item_id"])
        if override:
            item["model_result"] = item.get("result")
            item["result"] = override["result"]
            item["source"] = "manual_override"
            item["override_reason"] = override["reason"]
            item["overridden_by"] = override.get("actor_name")
            item["overridden_at"] = override.get("created_at")
        if item.get("model_result") is None:
            item["model_result"] = item.get("result")
        if item_notes.get(item["item_id"]):
            item["field_notes"] = item_notes[item["item_id"]]
    summary = {"covered": 0, "uncertain": 0, "missing": 0, "manual": 0}
    for item in result.get("items") or []:
        if item.get("result") in summary:
            summary[item["result"]] += 1
    result["summary"] = summary
    result["manual_required"] = any(
        item.get("required") and item.get("result") in ("uncertain", "missing", "manual")
        for item in (result.get("items") or [])
    )
    return result


def get_job(job_id: str) -> dict:
    return _job_payload(_job_row(job_id))


def get_job_for_case(job_id: str, case_id: str) -> dict:
    payload = get_job(job_id)
    if payload["case_id"] != case_id:
        raise PermissionError("预检作业不属于该案件")
    return payload


def add_note(job_id: str, case_id: str, item_id: str, note: str, actor_name: str) -> dict:
    job = get_job_for_case(job_id, case_id)
    items = {item["item_id"] for item in (job.get("result") or {}).get("items") or []}
    if item_id not in items:
        raise ValueError("清单项不存在")
    note = (note or "").strip()
    if not note:
        raise ValueError("说明不能为空")
    _ensure_schema()
    with store.write_conn() as conn:
        conn.execute(
            "INSERT INTO evidence_precheck_notes(id, job_id, item_id, note, actor_name, created_at) VALUES(?,?,?,?,?,?)",
            (f"PN-{uuid.uuid4().hex[:10].upper()}", job_id, item_id, note[:500], actor_name[:60], _now()),
        )
    return get_job(job_id)


def override_item(job_id: str, case_id: str, item_id: str, result: str, reason: str, actor: dict) -> dict:
    job = get_job_for_case(job_id, case_id)
    items = {item["item_id"] for item in (job.get("result") or {}).get("items") or []}
    if item_id not in items:
        raise ValueError("清单项不存在")
    if result not in RESULT_VALUES:
        raise ValueError("结果只能是 covered/uncertain/missing/manual")
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("人工更正必须填写理由")
    _ensure_schema()
    with store.write_conn() as conn:
        conn.execute(
            "INSERT INTO evidence_precheck_overrides(id, job_id, item_id, result, reason, actor_id, actor_name, created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (f"PO-{uuid.uuid4().hex[:10].upper()}", job_id, item_id, result, reason[:500],
             actor.get("id"), actor.get("display_name"), _now()),
        )
        store.audit(conn, actor, "evidence_precheck_override", "case", case_id,
                    {"job_id": job_id, "item_id": item_id, "result": result})
    return get_job(job_id)


def list_jobs(case_id: str, limit: int = 20) -> list[dict]:
    _ensure_schema()
    with store.read_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM evidence_precheck_jobs WHERE case_id=? ORDER BY created_at DESC LIMIT ?",
            (case_id, max(1, min(100, limit))),
        ).fetchall()
    return [_job_payload(dict(r)) for r in rows]


def photo_file(job_id: str, case_id: str, photo_id: str) -> Path:
    get_job_for_case(job_id, case_id)
    with store.read_conn() as conn:
        row = conn.execute(
            "SELECT stored_path FROM evidence_precheck_photos WHERE job_id=? AND photo_id=?",
            (job_id, photo_id),
        ).fetchone()
    if not row:
        raise LookupError("预检图不存在")
    path = _photo_local_path(row["stored_path"])
    if not path.is_file():
        raise LookupError("预检图已清理")
    return path


# ---------------- 异步执行 ----------------

def run_job(job_id: str) -> None:
    _ensure_schema()
    started = datetime.now(timezone.utc)
    with store.write_conn() as conn:
        cur = conn.execute(
            "UPDATE evidence_precheck_jobs SET status='running', started_at=?, updated_at=? "
            "WHERE job_id=? AND status='queued'",
            (_now(), _now(), job_id),
        )
        acquired = bool(getattr(cur, "rowcount", 0))
    if not acquired:
        return
    row = _job_row(job_id)
    try:
        photos = _photos(job_id)
        with store.read_conn() as conn:
            case_row = conn.execute("SELECT * FROM cases WHERE id=?", (row["case_id"],)).fetchone()
        if not case_row:
            raise LookupError("案件不存在")
        target = target_geometry(dict(case_row))
        items = json.loads((row.get("checklist_version") and _checklist_items(row["checklist_version"], row["task_id"])) or "[]")
        checkin_time = None
        if row.get("checkin_id"):
            checkin = store.get_checkin(row["checkin_id"], row["case_id"])
            if checkin:
                checkin_time = checkin.get("captured_at") or checkin.get("created_at")
        for photo in photos:
            photo["geometry"] = geometry_flag(photo, target)
            photo["time_check"] = _time_check(photo, checkin_time)
            photo["sharpness_ok"] = bool(photo.get("sharpness_ok"))
        _mark_duplicates(photos, job_id, row["case_id"])

        degraded = not vision_enabled()
        vision_info = {"enabled": vision_enabled(), "ok": False, "model": os.getenv("POLICE_EVIDENCE_VISION_MODEL", "").strip()}
        findings: dict[str, dict] = {}
        run_id = ""
        if not degraded:
            try:
                vision = _call_vision(items, photos)
                findings = _normalize_vision(vision["data"], photos, items)
                vision_info["ok"] = True
                run_id = vision.get("run_id") or ""
            except Exception as exc:
                degraded = True
                vision_info["error"] = str(exc)[:300]
        items_out = _coverage(items, photos, findings, degraded)
        elapsed_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
        result = {
            "job_id": job_id,
            "task_id": row["task_id"],
            "checklist_version": row["checklist_version"],
            "photo_set_digest": row["photo_set_digest"],
            "version": ENGINE_VERSION,
            "degraded": degraded,
            "vision": vision_info,
            "target": {"source": target.get("source"), "sector_version": _sector_version()},
            "photos": [_public_photo(p) for p in photos],
            "items": items_out,
            "time_flags": [flag for p in photos for flag in p.get("time_check", {}).get("flags", [])],
            "reuse_flags": [flag for p in photos for flag in p.get("reuse_flags", [])],
            "environment": {"sector_version": _sector_version(), "engine_version": ENGINE_VERSION},
            "finished_at": _now(),
        }
        with store.write_conn() as conn:
            cur = conn.execute(
                "UPDATE evidence_precheck_jobs SET status='done', result=?, "
                "agent_run_id=?, elapsed_ms=?, finished_at=?, updated_at=? "
                "WHERE job_id=? AND status='running' AND photo_set_digest=?",
                (json.dumps(result, ensure_ascii=False), run_id or None, elapsed_ms, _now(), _now(),
                 job_id, row["photo_set_digest"]),
            )
            if not getattr(cur, "rowcount", 0):
                raise LookupError("图片清单已变化，迟到结果丢弃")
    except Exception as exc:
        with store.write_conn() as conn:
            conn.execute(
                "UPDATE evidence_precheck_jobs SET status='failed', error=?, finished_at=?, updated_at=? "
                "WHERE job_id=? AND status='running'",
                (str(exc)[:500], _now(), _now(), job_id),
            )


def _checklist_items(version: str, task_id: str) -> str:
    with store.read_conn() as conn:
        row = conn.execute("SELECT items FROM evidence_checklists WHERE task_id=?", (task_id,)).fetchone()
    return row["items"] if row else json.dumps(DEFAULT_ITEMS, ensure_ascii=False)


def _time_check(photo: dict, checkin_time: str | None) -> dict:
    flags: list[str] = []
    received = _utc(photo.get("created_at")) or datetime.now(timezone.utc)
    exif = _utc(photo.get("exif_time"))
    device = _utc(photo.get("device_time"))
    checkin = _utc(checkin_time)
    if not exif:
        flags.append("缺少 Exif 拍摄时间，按设备时间与签到时间核对")
    if exif and checkin:
        if exif < checkin - timedelta(minutes=EARLY_LIMIT_MIN):
            flags.append(f"Exif 拍摄时间早于本次签到 {EARLY_LIMIT_MIN} 分钟以上，需人工核对")
        elif exif > received + timedelta(minutes=LATE_LIMIT_MIN):
            flags.append(f"Exif 拍摄时间晚于服务器接收 {LATE_LIMIT_MIN} 分钟以上，需核对设备时钟")
    if device:
        if device > received + timedelta(minutes=10):
            flags.append("设备时间明显晚于服务器接收时间，需核对时钟")
        elif device < received - timedelta(hours=24):
            flags.append("设备时间早于接收时间 24 小时以上，需核对时钟")
    return {"exif_time": photo.get("exif_time"), "device_time": photo.get("device_time"),
            "checkin_time": checkin_time, "flags": flags}


def _mark_duplicates(photos: list[dict], job_id: str, case_id: str) -> None:
    evidence_hashes: set[str] = set()
    job_hashes: dict[str, str] = {}
    with store.read_conn() as conn:
        for photo in photos:
            if not photo.get("orig_sha256"):
                continue
            ev = conn.execute(
                "SELECT case_id, id FROM evidence WHERE sha256=? AND case_id!=? LIMIT 1",
                (photo["orig_sha256"], case_id),
            ).fetchone()
            if ev:
                evidence_hashes.add(photo["orig_sha256"])
            others = conn.execute(
                "SELECT job_id FROM evidence_precheck_photos WHERE orig_sha256=? AND job_id!=? LIMIT 1",
                (photo["orig_sha256"], job_id),
            ).fetchone()
            if others:
                job_hashes[photo["orig_sha256"]] = others["job_id"]
    for i, photo in enumerate(photos):
        flags: list[str] = []
        for j in range(i):
            other = photos[j]
            if photo.get("preview_sha256") == other.get("preview_sha256"):
                flags.append(f"与 {other['photo_id']} 为同一预检图")
                break
            if photo.get("dhash") and other.get("dhash") and _hamming(photo["dhash"], other["dhash"]) <= DHASH_NEAR:
                flags.append(f"与 {other['photo_id']} 视角/画面近似重复")
                break
        if photo.get("orig_sha256") in evidence_hashes:
            flags.append("原件摘要与本平台既有证据相同，可能为复用文件，需核对")
        if photo.get("orig_sha256") in job_hashes:
            flags.append("同一原件曾用于其他任务预检，需核对是否旧图复用")
        photo["reuse_flags"] = flags


def _normalize_vision(data: dict, photos: list[dict], items: list[dict]) -> dict[str, dict]:
    allowed_photos = {p["photo_id"] for p in photos}
    allowed_items = {i["item_id"] for i in items}
    findings: dict[str, dict] = {}
    for photo in data.get("photos") or []:
        if not isinstance(photo, dict):
            continue
        pid = str(photo.get("photo_id") or "")
        if pid not in allowed_photos:
            continue
        per_item = photo.get("items") or {}
        if not isinstance(per_item, dict):
            continue
        rows: dict[str, dict] = {}
        for item_id, verdict in per_item.items():
            if item_id not in allowed_items or not isinstance(verdict, dict):
                continue
            result = str(verdict.get("result") or "").lower()
            if result not in PHOTO_RESULTS:
                continue
            features = [str(x)[:80] for x in (verdict.get("features") or []) if str(x).strip()][:4]
            if result == "covered" and not features:
                result = "uncertain"
            rows[item_id] = {"result": result, "features": features}
        findings[pid] = rows
    if not findings:
        raise ValueError("视觉结果没有引用当前图集内照片")
    return findings


def _coverage(items: list[dict], photos: list[dict], findings: dict[str, dict], degraded: bool) -> list[dict]:
    out: list[dict] = []
    for item in items:
        item_id = item["item_id"]
        refs_by_photo: list[tuple[dict, dict]] = []
        for photo in photos:
            verdict = (findings.get(photo["photo_id"]) or {}).get(item_id)
            if verdict:
                refs_by_photo.append((photo, verdict))
        covered = [p for p, v in refs_by_photo if v["result"] == "covered"]
        uncertain = [p for p, v in refs_by_photo if v["result"] == "uncertain"]
        features = []
        for _, verdict in refs_by_photo:
            if verdict["result"] == "covered":
                features.extend(verdict["features"])
        min_photos = int(item.get("min_photos") or 1)
        hint = ""
        source = "semantic"
        if degraded:
            result = "manual"
            source = "manual"
            hit = [p for p in photos if (p.get("geometry") or {}).get("sector_hit")]
            hint = "视觉语义服务未启用或不可用：请人工核验该项"
            if hit:
                hint += f"；{len(hit)} 张照片朝向扇区覆盖图斑，仅作方向先验"
            covered = []
        elif covered:
            result = "covered"
            chosen = covered
            if min_photos > 1:
                chosen = _distinct_views(covered)
                if len(chosen) < min_photos:
                    result = "uncertain"
                    hint = f"已有照片视角重复，{item.get('title')}需要 {min_photos} 个不同方位，请换侧补拍"
            if result == "covered":
                covered = chosen
            elif not hint:
                hint = f"{item.get('title')}证据不足"
        elif uncertain:
            result = "uncertain"
            hint = f"{item.get('title')}可见性不确定，请补拍或由内业核对"
        else:
            result = "missing"
            hint = _recapture_hint(item, photos)
        refs = [p["photo_id"] for p in (covered if result == "covered" else (covered or uncertain))]
        if result == "missing":
            refs = []
        out.append({
            "item_id": item_id,
            "title": item.get("title"),
            "required": bool(item.get("required")),
            "acceptance_text": item.get("acceptance_text"),
            "result": result,
            "photo_refs": refs,
            "visible_features": features[:8],
            "recapture_hint": hint,
            "source": source,
            "min_photos": min_photos,
        })
    return out


def _distinct_views(photos: list[dict]) -> list[dict]:
    chosen: list[dict] = []
    for photo in photos:
        duplicate = False
        for other in chosen:
            if photo.get("dhash") and other.get("dhash") and _hamming(photo["dhash"], other["dhash"]) <= DHASH_NEAR:
                duplicate = True
                break
            b1 = (photo.get("geometry") or {}).get("heading_used_deg")
            b2 = (other.get("geometry") or {}).get("heading_used_deg")
            if b1 is not None and b2 is not None and _angle_diff(float(b1), float(b2)) < ANGLE_DISTINCT_DEG:
                duplicate = True
                break
        if not duplicate:
            chosen.append(photo)
    return chosen


def _recapture_hint(item: dict, photos: list[dict]) -> str:
    title = item.get("title") or item.get("item_id")
    if item.get("cross_view"):
        return f"缺少{title}：请从图斑另一侧补拍，与现有照片方位相差 30° 以上"
    if item.get("item_id") == "panorama":
        return "缺少全景：请退到安全观察点，将图斑整体与道路/建筑参照物同时拍入"
    return f"缺少{title}：请靠近安全位置补拍细节，并保留规模参照物"


def _public_photo(photo: dict) -> dict:
    return {
        "photo_id": photo["photo_id"],
        "filename": photo.get("filename"),
        "preview_sha256": photo.get("preview_sha256"),
        "orig_sha256": photo.get("orig_sha256") or None,
        "width": photo.get("width"),
        "height": photo.get("height"),
        "sharpness": photo.get("sharpness"),
        "sharpness_ok": photo.get("sharpness_ok"),
        "dhash": photo.get("dhash"),
        "gps": {"lon": photo.get("lon"), "lat": photo.get("lat"), "accuracy_m": photo.get("gps_accuracy_m")},
        "heading": {"deg": photo.get("heading_deg"), "ref": photo.get("heading_ref")},
        "geometry": photo.get("geometry"),
        "time_check": photo.get("time_check"),
        "reuse_flags": photo.get("reuse_flags") or [],
    }