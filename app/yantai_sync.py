"""烟台增量同步账本：不可变交付包、流水、设备授权与收件确认（方案 §5、§8.1）。

目录（默认 data/yantai_sync/）：
  spool/<channel>/<run_id>/<manifest_sha256>/   轻量 core 投影（不可变）
  baselines/<baseline_id>.json                  不可变基线描述
账本（默认 instance/yantai_sync.db）：SQLite WAL，单机单写者。

投影只导出白名单字段；默认几何降为 0.05° 网格单元，精确图斑仅进入
`YANTAI_SYNC_GEOMETRY_MODE=precise` 的独立通道。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from app import config, yantai_release

SYNC_BASE = Path(os.environ.get("YANTAI_SYNC_DIR")
                 or (config.DATA / "yantai_sync"))
SPOOL_BASE = SYNC_BASE / "spool"
BASELINE_BASE = SYNC_BASE / "baselines"
DB_PATH = Path(os.environ.get("YANTAI_SYNC_DB")
               or (config.ROOT / "instance" / "yantai_sync.db"))
DEFAULT_CHANNEL = os.environ.get("YANTAI_SYNC_CHANNEL", "yantai-core").strip() or "yantai-core"
DEFAULT_GEOMETRY = os.environ.get("YANTAI_SYNC_GEOMETRY_MODE", "aoi").strip().lower()
WINDOW_DAYS = int(os.environ.get("YANTAI_SYNC_WINDOW_DAYS", "30"))
KEEP_RUNS = max(1, int(os.environ.get("YANTAI_KEEP_RELEASES", "5")))
SPOOL_TTL_DAYS = int(os.environ.get("YANTAI_SYNC_SPOOL_TTL_DAYS", "7"))
ON_DEMAND_DAYS = int(os.environ.get("YANTAI_SYNC_ON_DEMAND_DAYS", "90"))
TICKET_TTL_S = int(os.environ.get("YANTAI_SYNC_TICKET_TTL_S", "600"))
SCHEMA_VERSION = "yantai-sync-v1"
GRID_DEG = 0.05
ENABLED = os.environ.get("YANTAI_SYNC_ENABLED", "0").strip().lower() \
    in {"1", "true", "yes", "on"}

CORE_ASSETS = ("manifest.json", "events_snapshot.json",
               "observations_delta.json", "candidates.geojson")
EVENT_FIELDS = frozenset({
    "id", "event_id", "domain", "source_type", "area_ha", "area_m2_utm32651",
    "area_px_ha", "area_rel_error", "priority", "evidence_tier",
    "observation_status", "activity_status", "compliance_status",
    "disposition_status", "baseline_last_date", "first_alarm_date",
    "confirmed_date", "latest_obs_date", "confirm_count", "confirm_scene_ids",
    "scene_ids", "valid_ratio", "quality", "slope_deg", "tpi_abs_m",
    "geom_sha256", "mask_sha256",
})
CANDIDATE_FIELDS = frozenset({
    "id", "event_id", "aoi", "area_m2_utm32651", "area_px_ha", "area_rel_error",
    "priority", "evidence_tier", "first_alarm_date", "confirmed_date",
    "scene_ids", "valid_ratio", "geom_sha256", "mask_sha256", "scene_type",
    "worldcover", "terrain_unknown", "delta_ndvi", "delta_bsi", "delta_albedo",
    "ndvi_baseline", "albedo_baseline", "centroid_lonlat",
})
OBS_FIELDS = frozenset({"date", "scene_ids", "status", "valid_ratio",
                        "quality", "quality_code", "reason_code", "aoi"})
MANIFEST_FIELDS = ("run_id", "product", "trigger", "created_at", "source_as_of",
                   "model_version", "scene_count", "scene_ids", "counts",
                   "limitations", "evidence_mode")
MEDIA = {".json": "application/json", ".geojson": "application/geo+json",
         ".tif": "image/tiff", ".tiff": "image/tiff", ".png": "image/png",
         ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".sha256": "text/plain",
         ".txt": "text/plain", ".csv": "text/csv", ".zip": "application/zip",
         ".parquet": "application/octet-stream"}

_LOCK = threading.Lock()


class SyncError(Exception):
    """账本或投影失败；调用方按错误类别决定是否阻塞业务发布。"""


class AuthError(Exception):
    def __init__(self, status: int, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.status = status
        self.code = code
        self.detail = detail


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1, default=str),
                   encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# ------------------------------------------------------------------ 账本
def _schema() -> str:
    return """
CREATE TABLE IF NOT EXISTS channels(
  channel TEXT PRIMARY KEY, stream_epoch TEXT NOT NULL,
  geometry_mode TEXT NOT NULL DEFAULT 'aoi', enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS actions(
  channel TEXT NOT NULL, stream_epoch TEXT NOT NULL, seq INTEGER NOT NULL,
  action TEXT NOT NULL, run_id TEXT NOT NULL, manifest_sha256 TEXT NOT NULL,
  payload TEXT NOT NULL, committed_at TEXT NOT NULL,
  PRIMARY KEY(channel, stream_epoch, seq));
CREATE TABLE IF NOT EXISTS manifests(
  channel TEXT NOT NULL, run_id TEXT NOT NULL, manifest_sha256 TEXT NOT NULL,
  doc TEXT NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY(channel, manifest_sha256));
CREATE TABLE IF NOT EXISTS assets(
  channel TEXT NOT NULL, sha256 TEXT NOT NULL, logical_path TEXT NOT NULL,
  run_id TEXT NOT NULL, asset_class TEXT NOT NULL, bytes INTEGER NOT NULL,
  media_type TEXT NOT NULL, real_path TEXT NOT NULL,
  availability TEXT NOT NULL, available_until TEXT, created_at TEXT NOT NULL,
  PRIMARY KEY(channel, sha256, logical_path));
CREATE INDEX IF NOT EXISTS idx_assets_sha ON assets(channel, sha256);
CREATE TABLE IF NOT EXISTS devices(
  credential_id TEXT PRIMARY KEY, client_id TEXT NOT NULL UNIQUE,
  secret_sha256 TEXT NOT NULL, channels TEXT NOT NULL, perms TEXT NOT NULL,
  note TEXT, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
  revoked_at TEXT, last_seen_at TEXT, last_seen_ip TEXT);
CREATE TABLE IF NOT EXISTS receipts(
  channel TEXT NOT NULL, stream_epoch TEXT NOT NULL, client_id TEXT NOT NULL,
  seq INTEGER NOT NULL, run_id TEXT NOT NULL, manifest_sha256 TEXT NOT NULL,
  asset_class TEXT NOT NULL, committed_at TEXT, received_at TEXT NOT NULL,
  PRIMARY KEY(channel, stream_epoch, client_id, seq));
CREATE TABLE IF NOT EXISTS baselines(
  baseline_id TEXT PRIMARY KEY, channel TEXT NOT NULL,
  stream_epoch TEXT NOT NULL, at_seq INTEGER NOT NULL, run_id TEXT NOT NULL,
  manifest_sha256 TEXT NOT NULL, digest TEXT NOT NULL, doc TEXT NOT NULL,
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS baseline_receipts(
  baseline_id TEXT NOT NULL, client_id TEXT NOT NULL, digest TEXT NOT NULL,
  at_seq INTEGER NOT NULL, received_at TEXT NOT NULL,
  PRIMARY KEY(baseline_id, client_id));
CREATE TABLE IF NOT EXISTS tickets(
  ticket_hash TEXT PRIMARY KEY, channel TEXT NOT NULL, sha256 TEXT NOT NULL,
  expires_at TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS delivery_intents(
  id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL,
  run_id TEXT NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL,
  created_at TEXT NOT NULL, detail TEXT);
"""


_INIT_DONE: set[str] = set()


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextmanager
def _db(write: bool = False) -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        if write:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        else:
            yield conn
    except Exception:
        if write:
            conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with _db(write=True) as conn:
        conn.executescript(_schema())


def ensure_channel(channel: str = DEFAULT_CHANNEL,
                   geometry_mode: str | None = None) -> dict:
    init_db()
    mode = (geometry_mode or DEFAULT_GEOMETRY).lower()
    if mode not in ("aoi", "precise"):
        raise ValueError(f"非法 geometry_mode：{mode!r}")
    with _db(write=True) as conn:
        row = conn.execute("SELECT * FROM channels WHERE channel=?",
                           (channel,)).fetchone()
        if row is None:
            epoch = "ep-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") \
                + "-" + secrets.token_hex(3)
            conn.execute("INSERT INTO channels(channel, stream_epoch, geometry_mode,"
                         " enabled, created_at) VALUES(?,?,?,1,?)",
                         (channel, epoch, mode, now_iso()))
            row = conn.execute("SELECT * FROM channels WHERE channel=?",
                               (channel,)).fetchone()
    return dict(row)


def channel_state(channel: str = DEFAULT_CHANNEL) -> dict:
    ensure_channel(channel)
    with _db() as conn:
        chan = conn.execute("SELECT * FROM channels WHERE channel=?",
                            (channel,)).fetchone()
        last = conn.execute("SELECT COALESCE(MAX(seq),0) AS seq FROM actions"
                            " WHERE channel=? AND stream_epoch=?",
                            (channel, chan["stream_epoch"])).fetchone()
        return {**dict(chan), "last_seq": int(last["seq"])}


def _action_row(channel: str, epoch: str, seq: int) -> dict | None:
    with _db() as conn:
        row = conn.execute("SELECT * FROM actions WHERE channel=? AND"
                           " stream_epoch=? AND seq=?",
                           (channel, epoch, seq)).fetchone()
    return dict(row) if row else None


def last_action(channel: str) -> dict | None:
    state = channel_state(channel)
    return _action_row(channel, state["stream_epoch"], state["last_seq"]) \
        if state["last_seq"] else None


def _next_seq(conn: sqlite3.Connection, channel: str, epoch: str) -> int:
    row = conn.execute("SELECT COALESCE(MAX(seq),0) AS seq FROM actions"
                       " WHERE channel=? AND stream_epoch=?",
                       (channel, epoch)).fetchone()
    return int(row["seq"]) + 1


# ------------------------------------------------------------ 字段投影
def _center(geometry: dict | None) -> tuple[float, float] | None:
    if not isinstance(geometry, dict):
        return None
    coords = geometry.get("coordinates")
    lons: list[float] = []
    lats: list[float] = []

    def walk(node: Any) -> None:
        if isinstance(node, (list, tuple)) and len(node) >= 2 \
                and all(isinstance(x, (int, float)) for x in node[:2]):
            lons.append(float(node[0]))
            lats.append(float(node[1]))
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item)

    walk(coords)
    if not lons:
        return None
    return (sum(lons) / len(lons), sum(lats) / len(lats))


def _grid_cell(geometry: dict | None) -> dict | None:
    center = _center(geometry)
    if not center:
        return None
    lon, lat = center
    west = (int(lon // GRID_DEG)) * GRID_DEG
    south = (int(lat // GRID_DEG)) * GRID_DEG
    east, north = west + GRID_DEG, south + GRID_DEG
    return {
        "grid_cell": f"{west:.2f},{south:.2f}",
        "centroid_lonlat": [round(lon, 5), round(lat, 5)],
        "geometry": {"type": "Polygon", "coordinates": [[
            [west, south], [east, south], [east, north],
            [west, north], [west, south]]]},
    }


def _project_geometry(props: dict, geometry: dict | None,
                      mode: str) -> tuple[dict | None, dict]:
    extra = {}
    if mode == "precise":
        return geometry, extra
    cell = _grid_cell(geometry) or _grid_cell(
        {"type": "Point", "coordinates": props.get("centroid_lonlat")}
        if props.get("centroid_lonlat") else None)
    if cell:
        extra["grid_cell"] = cell["grid_cell"]
        extra["centroid_lonlat"] = cell["centroid_lonlat"]
        return cell["geometry"], extra
    return None, extra


def _filter_props(props: dict, allowed: frozenset[str], mode: str) -> dict:
    out = {key: value for key, value in props.items() if key in allowed}
    if "quality" in out and isinstance(out["quality"], dict):
        out["quality"] = {k: v for k, v in out["quality"].items()
                          if k in ("valid_ratio", "quality_code", "reason_code")}
    if mode != "precise":
        out.pop("centroid_lonlat", None)
    return out


def _project_from_dir(run_id: str, mode: str) -> dict:
    directory = Path(yantai_release.RELEASE_BASE) / run_id
    manifest = _read_json(directory / "manifest.json", {})
    if not manifest:
        raise SyncError(f"发布 manifest 缺失：{run_id}")
    if str(manifest.get("status")) != "published":
        raise SyncError(f"发布状态不是 published：{run_id} "
                        f"({manifest.get('status')})")
    events_doc = _read_json(directory / "events_snapshot.json", {})
    obs_doc = _read_json(directory / "observations_delta.json", {})
    cand_doc = _read_json(directory / "candidates.geojson", {})
    gate = _read_json(directory / "gate_report.json", {})

    events, observations, features = [], [], []
    for item in events_doc.get("items") or []:
        props = _filter_props(dict(item), EVENT_FIELDS, mode)
        geometry, extra = _project_geometry(item, item.get("geometry"), mode)
        props.update(extra)
        if mode == "precise":
            props["geometry"] = geometry
        events.append(props)
    for feature in cand_doc.get("features") or []:
        props = _filter_props(dict(feature.get("properties") or {}),
                              CANDIDATE_FIELDS, mode)
        geometry, extra = _project_geometry(props, feature.get("geometry"), mode)
        props.update(extra)
        features.append({"type": "Feature",
                         "geometry": geometry if mode == "aoi" else geometry,
                         "properties": props})
    for item in obs_doc.get("items") or []:
        observations.append({k: v for k, v in dict(item).items()
                             if k in OBS_FIELDS})

    projected_manifest = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "channel_geometry_mode": mode,
        "aoi_code": str(manifest.get("aoi") or manifest.get("aoi_code")
                        or manifest.get("region") or "yantai"),
        "published_at": manifest.get("created_at"),
        "data_time": manifest.get("source_as_of"),
        "gate": {"ok": bool(gate.get("ok", True)),
                 "counts": gate.get("counts") or {},
                 "checked_at": gate.get("checked_at")},
        "counts": {"events": len(events), "candidates": len(features),
                   "observations": len(observations),
                   "synced_events": (manifest.get("counts") or {}).get("synced_events")},
    }
    for field in MANIFEST_FIELDS:
        if field in manifest:
            projected_manifest[field] = manifest[field]
    if isinstance(projected_manifest.get("scene_ids"), list):
        projected_manifest["scene_ids"] = projected_manifest["scene_ids"][:200]
    if isinstance(projected_manifest.get("limitations"), list):
        projected_manifest["limitations"] = [
            str(text)[:500] for text in projected_manifest["limitations"]][:20]

    files = {
        "manifest.json": projected_manifest,
        "events_snapshot.json": {"run_id": run_id,
                                 "as_of": manifest.get("source_as_of"),
                                 "items": events},
        "observations_delta.json": {"run_id": run_id,
                                    "as_of": manifest.get("source_as_of"),
                                    "items": observations},
        "candidates.geojson": {"type": "FeatureCollection",
                               "name": "yantai_sync_candidates",
                               "features": features},
    }
    return {"files": files, "manifest": manifest, "directory": directory,
            "gate": gate}


def _register_assets(conn: sqlite3.Connection, channel: str, run_id: str,
                     entries: Iterable[dict]) -> None:
    stamp = now_iso()
    for entry in entries:
        conn.execute(
            "INSERT OR REPLACE INTO assets(channel, sha256, logical_path, run_id,"
            " asset_class, bytes, media_type, real_path, availability,"
            " available_until, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (channel, entry["sha256"], entry["logical_path"], run_id,
             entry["asset_class"], int(entry["bytes"]), entry["media_type"],
             str(entry["real_path"]), entry.get("availability", "online"),
             entry.get("available_until"), stamp))


def _build_release_package(channel: str, run_id: str) -> dict:
    state = channel_state(channel)
    mode = str(state["geometry_mode"])
    projected = _project_from_dir(run_id, mode)
    lane = SPOOL_BASE / channel / run_id
    # 同一 (run_id, 投影) 复用已有目录，保证多次重试得到同一摘要。
    wanted: dict[str, bytes] = {}
    for name in CORE_ASSETS:
        payload = projected["files"][name]
        if name != "manifest.json":
            wanted[name] = (json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                       indent=1) + "\n").encode("utf-8")
    core_assets = []
    for name, payload in wanted.items():
        sha = hashlib.sha256(payload).hexdigest()
        core_assets.append({"logical_path": name, "sha256": sha,
                            "bytes": len(payload), "asset_class": "core",
                            "media_type": MEDIA.get(Path(name).suffix,
                                                    "application/octet-stream"),
                            "payload": payload})
    manifest_doc = dict(projected["files"]["manifest.json"])
    def _public(entry: dict) -> dict:
        return {k: v for k, v in entry.items()
                if k not in ("payload", "real_path")}

    manifest_doc["assets"] = [_public(asset) for asset in core_assets]
    # on_demand：原发布包与槽位依赖，按引用登记，不复制字节；清单不写服务器路径。
    originals = []
    # 可用期从发布时刻起算：重试同一 (run_id, 投影) 必须得到同一摘要，
    # 用 now() 会让每次重试的 available_until 漂移。
    anchor = (_parse_iso(projected["manifest"].get("published_at"))
              or _parse_iso(projected["manifest"].get("created_at"))
              or datetime.now(timezone.utc))
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=timezone.utc)
    until = (anchor + timedelta(days=ON_DEMAND_DAYS)) \
        .isoformat(timespec="seconds")
    for path in sorted(projected["directory"].iterdir()):
        if not path.is_file():
            continue
        originals.append({
            "logical_path": f"raw/{path.name}", "sha256": _sha256_file(path),
            "bytes": path.stat().st_size,
            "asset_class": "on_demand",
            "media_type": MEDIA.get(path.suffix, "application/octet-stream"),
            "real_path": path, "availability": "online",
            "available_until": until})
    snapshot = projected["manifest"].get("slot_snapshot") or {}
    if isinstance(snapshot, dict):
        for slot, info in snapshot.items():
            version = str((info or {}).get("version") or "")
            if not version:
                continue
            base = Path(config.DATA) / "yantai_layers" / slot / version
            if not base.is_dir():
                continue
            for path in sorted(base.iterdir()):
                if not path.is_file():
                    continue
                originals.append({
                    "logical_path": f"layers/{slot}/{version}/{path.name}",
                    "sha256": _sha256_file(path),
                    "bytes": path.stat().st_size,
                    "asset_class": "on_demand",
                    "media_type": MEDIA.get(path.suffix,
                                            "application/octet-stream"),
                    "real_path": path, "availability": "online",
                    "available_until": until})
    manifest_doc["assets"].extend(_public(asset) for asset in originals)
    manifest_doc["manifest_sha256"] = _digest(
        {k: v for k, v in manifest_doc.items() if k != "manifest_sha256"})
    manifest_sha = manifest_doc["manifest_sha256"]
    directory = lane / manifest_sha
    for asset in core_assets:
        target = directory / asset["logical_path"]
        if target.is_file() and _sha256_file(target) == asset["sha256"]:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_bytes(asset["payload"])
        os.replace(tmp, target)
    _write_json(directory / "manifest.json", manifest_doc)
    checks = [f"{asset['sha256']}  {asset['logical_path']}"
              for asset in core_assets]
    (directory / "checksums.sha256").write_text("\n".join(checks) + "\n",
                                                encoding="utf-8")
    core_assets = [{"logical_path": asset["logical_path"],
                    "sha256": asset["sha256"], "bytes": asset["bytes"],
                    "asset_class": "core",
                    "media_type": asset["media_type"],
                    "real_path": directory / asset["logical_path"],
                    "availability": "online",
                    "available_until": None} for asset in core_assets]
    return {"manifest": manifest_doc, "manifest_sha256": manifest_sha,
            "core_assets": core_assets, "on_demand": originals,
            "directory": directory, "geometry_mode": mode,
            "source_as_of": projected["manifest"].get("source_as_of")}


def record_action(run_id: str, action: str = "publish",
                  detail: dict | None = None) -> dict | None:
    """把发布/回滚登记为同步动作。其他异常不阻塞业务发布，但会打印告警。"""
    if not ENABLED:
        return None
    channels = enabled_channels()
    results = []
    for channel in channels:
        results.append(_record_one(channel, run_id, action, detail or {}))
    return results[-1] if results else None


def enabled_channels() -> list[str]:
    init_db()
    with _db() as conn:
        rows = conn.execute("SELECT channel FROM channels WHERE enabled=1"
                            " ORDER BY channel").fetchall()
    return [row["channel"] for row in rows] or [ensure_channel()["channel"]]


def _record_one(channel: str, run_id: str, action: str, detail: dict) -> dict:
    state = channel_state(channel)
    epoch = state["stream_epoch"]
    package = _build_release_package(channel, run_id)
    manifest_sha = package["manifest_sha256"]
    with _db(write=True) as conn:
        intent = conn.execute(
            "INSERT INTO delivery_intents(channel, run_id, action, status,"
            " created_at, detail) VALUES(?,?,?,?,?,?)",
            (channel, run_id, action, "pending", now_iso(),
             json.dumps(detail, ensure_ascii=False))) 
        intent_id = intent.lastrowid
        prior = conn.execute(
            "SELECT * FROM actions WHERE channel=? AND stream_epoch=?"
            " AND run_id=? AND manifest_sha256=? AND action=?"
            " ORDER BY seq DESC LIMIT 1",
            (channel, epoch, run_id, manifest_sha, action)).fetchone()
        if prior is not None:
            conn.execute("UPDATE delivery_intents SET status='duplicate'"
                         " WHERE id=?", (intent_id,))
            return {"channel": channel, "seq": int(prior["seq"]),
                    "duplicate": True, "manifest_sha256": manifest_sha}
        seq = _next_seq(conn, channel, epoch)
        payload = {
            "action": action,
            "run_id": run_id,
            "manifest_sha256": manifest_sha,
            "source_as_of": package["source_as_of"],
            "geometry_mode": package["geometry_mode"],
            "counts": package["manifest"].get("counts") or {},
            "detail": detail,
        }
        conn.execute(
            "INSERT INTO actions(channel, stream_epoch, seq, action, run_id,"
            " manifest_sha256, payload, committed_at) VALUES(?,?,?,?,?,?,?,?)",
            (channel, epoch, seq, action, run_id, manifest_sha,
             json.dumps(payload, ensure_ascii=False, sort_keys=True), now_iso()))
        conn.execute(
            "INSERT OR REPLACE INTO manifests(channel, run_id, manifest_sha256,"
            " doc, created_at) VALUES(?,?,?,?,?)",
            (channel, run_id, manifest_sha,
             json.dumps(package["manifest"], ensure_ascii=False, sort_keys=True),
             now_iso()))
        _register_assets(conn, channel, run_id, package["core_assets"])
        _register_assets(conn, channel, run_id, package["on_demand"])
        conn.execute("UPDATE delivery_intents SET status='committed' WHERE id=?",
                     (intent_id,))
    return {"channel": channel, "seq": seq, "duplicate": False,
            "manifest_sha256": manifest_sha,
            "manifest": package["manifest"]}


def reconcile() -> dict:
    """启动时补齐 pending 意图：重放仍未提交的发布/回滚登记。"""
    init_db()
    with _db() as conn:
        rows = conn.execute("SELECT * FROM delivery_intents WHERE status='pending'"
                            " ORDER BY id").fetchall()
    done = []
    for row in rows:
        try:
            detail = json.loads(row["detail"] or "{}")
        except ValueError:
            detail = {}
        try:
            result = _record_one(row["channel"], row["run_id"], row["action"], detail)
            with _db(write=True) as conn:
                conn.execute("UPDATE delivery_intents SET status='reconciled'"
                             " WHERE id=?", (row["id"],))
            done.append({"id": row["id"], "result": result})
        except Exception as exc:  # noqa: BLE001 - 单个意图失败不影响其他
            with _db(write=True) as conn:
                conn.execute("UPDATE delivery_intents SET status='failed',"
                             " detail=? WHERE id=?",
                             (f"{row['detail']} | {type(exc).__name__}: {exc}",
                              row["id"]))
            done.append({"id": row["id"], "error": f"{type(exc).__name__}: {exc}"})
    return {"pending": len(rows), "done": done}


# ------------------------------------------------------------------ 读接口
def _min_after_seq(channel: str, epoch: str) -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)
    with _db() as conn:
        row = conn.execute(
            "SELECT MIN(seq) AS seq, MAX(seq) AS last FROM actions WHERE channel=?"
            " AND stream_epoch=? AND committed_at>=?",
            (channel, epoch, cutoff.isoformat(timespec="seconds"))).fetchone()
        last_row = conn.execute(
            "SELECT COALESCE(MAX(seq),0) AS seq FROM actions"
            " WHERE channel=? AND stream_epoch=?",
            (channel, epoch)).fetchone()
    last = int(last_row["seq"]) if last_row else 0
    if row is None or row["seq"] is None:
        # 窗口内没有任何动作：只允许从当前末尾继续，否则必须拉基线。
        return last
    return max(0, int(row["seq"]) - 1)


def latest(channel: str = DEFAULT_CHANNEL) -> dict:
    state = channel_state(channel)
    epoch, last = state["stream_epoch"], state["last_seq"]
    row = _action_row(channel, epoch, last) if last else None
    payload = json.loads(row["payload"]) if row else {}
    return {
        "channel": channel,
        "stream_epoch": epoch,
        "seq": last,
        "run_id": payload.get("run_id"),
        "manifest_sha256": payload.get("manifest_sha256"),
        "action": payload.get("action"),
        "published_at": row["committed_at"] if row else None,
        "source_as_of": payload.get("source_as_of"),
        "min_after_seq": _min_after_seq(channel, epoch),
        "geometry_mode": state["geometry_mode"],
    }


def changes(channel: str, epoch: str, after: int, through: int | None,
            limit: int = 50) -> dict:
    state = channel_state(channel)
    if epoch != state["stream_epoch"]:
        raise AuthError(410, "epoch_changed", "流 epoch 已更换，请拉取基线")
    last = state["last_seq"]
    minimum = _min_after_seq(channel, epoch)
    if after < minimum:
        raise AuthError(410, "cursor_expired",
                        f"游标低于窗口下界 {minimum}，请拉取基线")
    upper = last if through is None else min(int(through), last)
    limit = max(1, min(int(limit or 50), 200))
    with _db() as conn:
        rows = conn.execute(
            "SELECT seq, action, run_id, manifest_sha256, payload, committed_at"
            " FROM actions WHERE channel=? AND stream_epoch=? AND seq>?"
            " AND seq<=? ORDER BY seq LIMIT ?",
            (channel, epoch, int(after), upper, limit)).fetchall()
    items = []
    for row in rows:
        payload = json.loads(row["payload"])
        items.append({
            "seq": int(row["seq"]),
            "action": row["action"],
            "run_id": row["run_id"],
            "manifest_sha256": row["manifest_sha256"],
            "committed_at": row["committed_at"],
            "source_as_of": payload.get("source_as_of"),
            "counts": payload.get("counts") or {},
        })
    next_after = items[-1]["seq"] if items else int(after)
    return {"channel": channel, "stream_epoch": epoch, "through_seq": upper,
            "next_after": next_after,
            "has_more": bool(items) and next_after < upper, "items": items,
            "min_after_seq": minimum}


def manifest(channel: str, run_id: str, manifest_sha256: str) -> dict:
    with _db() as conn:
        row = conn.execute("SELECT doc FROM manifests WHERE channel=? AND"
                           " run_id=? AND manifest_sha256=?",
                           (channel, run_id, manifest_sha256)).fetchone()
    if row is None:
        raise AuthError(404, "not_found", "清单不存在")
    return json.loads(row["doc"])


def asset(channel: str, sha256: str, asset_class: str | None = None) -> dict:
    sql = ("SELECT * FROM assets WHERE channel=? AND sha256=?"
           + (" AND asset_class=?" if asset_class else "")
           + " ORDER BY CASE asset_class WHEN 'core' THEN 0 ELSE 1 END LIMIT 1")
    params: tuple = (channel, sha256) + ((asset_class,) if asset_class else ())
    with _db() as conn:
        row = conn.execute(sql, params).fetchone()
    if row is None:
        raise AuthError(404, "not_found", "对象不存在或未授权")
    entry = dict(row)
    path = Path(entry["real_path"])
    if not path.is_file():
        raise AuthError(410, "asset_retired",
                        "对象已退役，请按清单重新申请可用输入")
    roots = [SPOOL_BASE.resolve(), Path(yantai_release.RELEASE_BASE).resolve(),
             (Path(config.DATA) / "yantai_layers").resolve()]
    resolved = path.resolve()
    if not any(resolved.is_relative_to(root) for root in roots):
        raise AuthError(403, "forbidden", "对象路径不在授权目录")
    entry["path"] = resolved
    return entry


# ------------------------------------------------------------ 设备与收件
def _hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def issue_credential(client_id: str, channels: list[str] | None = None,
                     perms: list[str] | None = None, days: int = 90,
                     note: str = "") -> dict:
    init_db()
    channels = channels or [DEFAULT_CHANNEL]
    perms = perms or ["read_core", "read_assets", "write_receipts"]
    credential_id = "cred_" + secrets.token_hex(8)
    secret = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + timedelta(days=int(days))) \
        .isoformat(timespec="seconds")
    with _db(write=True) as conn:
        conn.execute(
            "INSERT INTO devices(credential_id, client_id, secret_sha256,"
            " channels, perms, note, created_at, expires_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (credential_id, client_id, _hash_secret(secret),
             json.dumps(channels), json.dumps(perms), note, now_iso(), expires))
    return {"credential_id": credential_id, "client_id": client_id,
            "token": f"{credential_id}.{secret}", "expires_at": expires,
            "channels": channels, "perms": perms}


def list_devices() -> list[dict]:
    init_db()
    with _db() as conn:
        rows = conn.execute("SELECT credential_id, client_id, channels, perms,"
                            " note, created_at, expires_at, revoked_at,"
                            " last_seen_at FROM devices ORDER BY created_at").fetchall()
    return [dict(row) for row in rows]


def revoke_credential(credential_id: str) -> dict:
    init_db()
    with _db(write=True) as conn:
        cur = conn.execute("UPDATE devices SET revoked_at=? WHERE credential_id=?"
                           " AND revoked_at IS NULL",
                           (now_iso(), credential_id))
    return {"credential_id": credential_id, "revoked": cur.rowcount > 0}


def verify_token(token: str, ip: str = "") -> dict:
    token = (token or "").strip()
    if "." not in token:
        raise AuthError(401, "unauthorized", "令牌格式错误")
    credential_id, secret = token.split(".", 1)
    init_db()
    with _db() as conn:
        row = conn.execute("SELECT * FROM devices WHERE credential_id=?",
                           (credential_id,)).fetchone()
    if row is None or not hmac.compare_digest(row["secret_sha256"],
                                              _hash_secret(secret)):
        raise AuthError(401, "unauthorized", "令牌无效")
    if row["revoked_at"]:
        raise AuthError(401, "revoked", "设备已停用")
    expires = _parse_iso(row["expires_at"])
    if expires and expires < datetime.now(timezone.utc):
        raise AuthError(401, "expired", "令牌已过期")
    with _db(write=True) as conn:
        conn.execute("UPDATE devices SET last_seen_at=?, last_seen_ip=?"
                     " WHERE credential_id=?", (now_iso(), ip or "",
                                                credential_id))
    return {"credential_id": credential_id, "client_id": row["client_id"],
            "channels": json.loads(row["channels"] or "[]"),
            "perms": set(json.loads(row["perms"] or "[]"))}


def require(device: dict, perm: str, channel: str) -> None:
    if perm not in device["perms"]:
        raise AuthError(403, "forbidden", f"缺少权限 {perm}")
    if channel not in device["channels"]:
        raise AuthError(404, "not_found", "通道不存在或未授权")


def put_receipt(device: dict, channel: str, seq: int, body: dict) -> dict:
    require(device, "write_receipts", channel)
    if str(body.get("asset_class") or "core") != "core":
        raise AuthError(400, "bad_request", "收件确认仅接受 core")
    state = channel_state(channel)
    epoch = str(body.get("stream_epoch") or "")
    if epoch != state["stream_epoch"]:
        raise AuthError(410, "epoch_changed", "流 epoch 不匹配")
    row = _action_row(channel, epoch, int(seq))
    if row is None:
        raise AuthError(404, "not_found", "动作不存在")
    if str(body.get("run_id") or "") != row["run_id"] \
            or str(body.get("manifest_sha256") or "") != row["manifest_sha256"]:
        raise AuthError(409, "conflict", "发布标识与账本不一致")
    stamp = now_iso()
    with _db(write=True) as conn:
        prior = conn.execute(
            "SELECT * FROM receipts WHERE channel=? AND stream_epoch=?"
            " AND client_id=? AND seq=?",
            (channel, epoch, device["client_id"], int(seq))).fetchone()
        if prior is not None:
            if prior["manifest_sha256"] != row["manifest_sha256"]:
                raise AuthError(409, "conflict", "同序号收件摘要不一致")
            return {"duplicate": True, "seq": int(seq)}
        conn.execute(
            "INSERT INTO receipts(channel, stream_epoch, client_id, seq,"
            " run_id, manifest_sha256, asset_class, committed_at, received_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (channel, epoch, device["client_id"], int(seq), row["run_id"],
             row["manifest_sha256"], "core",
             str(body.get("committed_at") or ""), stamp))
    return {"duplicate": False, "seq": int(seq), "received_at": stamp}


def build_baseline(channel: str) -> dict:
    state = channel_state(channel)
    epoch, last = state["stream_epoch"], state["last_seq"]
    row = _action_row(channel, epoch, last) if last else None
    if row is None:
        raise AuthError(404, "not_found", "通道尚无发布")
    doc = manifest(channel, row["run_id"], row["manifest_sha256"])
    doc["baseline"] = True
    doc["at_seq"] = last
    doc["stream_epoch"] = epoch
    doc["digest"] = _digest(doc)
    baseline_id = f"bl-{last}-{doc['digest'][:12]}"
    doc["baseline_id"] = baseline_id
    path = BASELINE_BASE / f"{baseline_id}.json"
    if not path.is_file():
        _write_json(path, doc)
    with _db(write=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO baselines(baseline_id, channel, stream_epoch,"
            " at_seq, run_id, manifest_sha256, digest, doc, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (baseline_id, channel, epoch, last, row["run_id"],
             row["manifest_sha256"], doc["digest"],
             json.dumps(doc, ensure_ascii=False, sort_keys=True), now_iso()))
    return doc


def latest_baseline(channel: str) -> dict:
    return build_baseline(channel)


def get_baseline(baseline_id: str, channel: str) -> dict:
    with _db() as conn:
        row = conn.execute("SELECT doc FROM baselines WHERE baseline_id=?"
                           " AND channel=?", (baseline_id, channel)).fetchone()
    if row is None:
        path = BASELINE_BASE / f"{baseline_id}.json"
        doc = _read_json(path, None)
        if not isinstance(doc, dict):
            raise AuthError(404, "not_found", "基线不存在")
        return doc
    return json.loads(row["doc"])


def put_baseline_receipt(device: dict, channel: str, baseline_id: str,
                         body: dict) -> dict:
    require(device, "write_receipts", channel)
    doc = get_baseline(baseline_id, channel)
    if str(body.get("digest") or "") != doc.get("digest"):
        raise AuthError(409, "conflict", "基线摘要不一致")
    with _db(write=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO baseline_receipts(baseline_id, client_id,"
            " digest, at_seq, received_at) VALUES(?,?,?,?,?)",
            (baseline_id, device["client_id"], doc["digest"],
             int(doc.get("at_seq") or 0), now_iso()))
    return {"baseline_id": baseline_id, "at_seq": int(doc.get("at_seq") or 0)}


def issue_ticket(channel: str, sha256: str) -> dict:
    entry = asset(channel, sha256)
    ticket = secrets.token_urlsafe(24)
    expires = (datetime.now(timezone.utc) + timedelta(seconds=TICKET_TTL_S)) \
        .isoformat(timespec="seconds")
    with _db(write=True) as conn:
        conn.execute("DELETE FROM tickets WHERE expires_at<?", (now_iso(),))
        conn.execute("INSERT INTO tickets(ticket_hash, channel, sha256,"
                     " expires_at, created_at) VALUES(?,?,?,?,?)",
                     (_hash_secret(ticket), channel, sha256, expires, now_iso()))
    return {"ticket": ticket, "expires_at": expires,
            "bytes": int(entry["bytes"]), "sha256": sha256,
            "origin_etag": entry["sha256"]}


def consume_ticket(ticket: str, channel: str, sha256: str) -> None:
    with _db() as conn:
        row = conn.execute("SELECT * FROM tickets WHERE ticket_hash=?",
                           (_hash_secret(ticket),)).fetchone()
    if row is None:
        raise AuthError(401, "unauthorized", "票据无效")
    if row["channel"] != channel or row["sha256"] != sha256:
        raise AuthError(403, "forbidden", "票据与对象不匹配")
    if (_parse_iso(row["expires_at"]) or datetime.now(timezone.utc)) \
            < datetime.now(timezone.utc):
        raise AuthError(410, "ticket_expired", "票据已过期")


# --------------------------------------------------------------- 清理
def protected_run_ids() -> set[str]:
    """当前交付引用：最近发布、未确认暂存、窗口内动作引用的 run_id。"""
    init_db()
    protected: set[str] = set()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)) \
        .isoformat(timespec="seconds")
    with _db() as conn:
        rows = conn.execute("SELECT DISTINCT run_id FROM actions WHERE"
                            " committed_at>=?", (cutoff,)).fetchall()
        protected.update(str(row["run_id"]) for row in rows)
        latest_rows = conn.execute(
            "SELECT a.run_id FROM actions a JOIN (SELECT channel,"
            " MAX(seq) AS seq FROM actions GROUP BY channel) m"
            " ON a.channel=m.channel AND a.seq=m.seq").fetchall()
        protected.update(str(row["run_id"]) for row in latest_rows)
    return protected


def retention_report(now: datetime | None = None) -> dict:
    """交付暂存保留原因与候选（供统一清理预览使用）。"""
    moment = now or datetime.now(timezone.utc)
    protected = protected_run_ids()
    rows = []
    if SPOOL_BASE.is_dir():
        for channel_dir in sorted(p for p in SPOOL_BASE.iterdir() if p.is_dir()):
            for run_dir in sorted(p for p in channel_dir.iterdir() if p.is_dir()):
                for version_dir in sorted(p for p in run_dir.iterdir()
                                          if p.is_dir()):
                    age = (moment - datetime.fromtimestamp(
                        version_dir.stat().st_mtime, tz=timezone.utc)).days
                    rows.append({
                        "path": str(version_dir), "run_id": run_dir.name,
                        "channel": channel_dir.name, "age_days": age,
                        "protected": run_dir.name in protected,
                        "reason": "交付引用中" if run_dir.name in protected
                        else ("未满 7 天" if age < SPOOL_TTL_DAYS else "可回收候选"),
                    })
    return {"protected_runs": sorted(protected), "items": rows,
            "candidates": [row["path"] for row in rows
                           if not row["protected"]
                           and row["age_days"] >= SPOOL_TTL_DAYS]}


def prune_spool(*, dry_run: bool = True, now: datetime | None = None) -> dict:
    report = retention_report(now)
    deleted = []
    if not dry_run:
        for path in report["candidates"]:
            try:
                import shutil

                shutil.rmtree(path)
                deleted.append(path)
            except OSError:
                pass
    return {**report, "dry_run": dry_run, "deleted": deleted}