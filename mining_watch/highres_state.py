"""高分复核批次状态机（方案 §3.1）。

每个 `data/yantai_gscloud/<run_id>/review_state.json` 独立记录事件判读状态，
不污染 `warning_events.disposition_status`。状态：

queued → imagery_ingested → awaiting_review → review_draft → reviewed
→ committed_l7 → fused_published

只落盘人工判读与阶段标记；因子计算、门禁和发布仍由现有模块负责。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATE_FILE = "review_state.json"
SCHEMA_VERSION = 1
STATES = ("queued", "imagery_ingested", "awaiting_review", "review_draft",
          "reviewed", "committed_l7", "fused_published")
REVIEWABLE = ("awaiting_review", "review_draft", "reviewed")


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def state_path(run_dir: str | Path) -> Path:
    return Path(run_dir) / STATE_FILE


def empty(run_id: str | None = None) -> dict:
    return {"schema_version": SCHEMA_VERSION, "run_id": run_id,
            "updated_at": now_iso(), "items": {}}


def read(run_dir: str | Path) -> dict:
    path = state_path(run_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("schema_version", SCHEMA_VERSION)
    data.setdefault("run_id", Path(run_dir).name)
    items = data.get("items")
    data["items"] = items if isinstance(items, dict) else {}
    return data


def _write(run_dir: str | Path, payload: dict) -> Path:
    path = state_path(run_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(payload)
    payload["schema_version"] = SCHEMA_VERSION
    payload["updated_at"] = now_iso()
    tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return path


def upsert_item(run_dir: str | Path, event_id: str, patch: dict[str, Any],
                *, status: str | None = None) -> dict:
    """合并单个事件状态；`None` 字段不覆盖已有值。"""
    data = read(run_dir)
    current = dict(data["items"].get(event_id) or {})
    for key, value in (patch or {}).items():
        if value is not None:
            current[key] = value
    if status:
        if status not in STATES:
            raise ValueError(f"非法高分复核状态：{status}")
        current["status"] = status
    current.setdefault("status", "queued")
    current["updated_at"] = now_iso()
    data["items"][event_id] = current
    _write(run_dir, data)
    return current


def set_status(run_dir: str | Path, event_id: str, status: str) -> dict:
    return upsert_item(run_dir, event_id, {}, status=status)


def bulk_status(run_dir: str | Path, event_ids: list[str], status: str) -> int:
    if status not in STATES:
        raise ValueError(f"非法高分复核状态：{status}")
    data = read(run_dir)
    count = 0
    for event_id in event_ids:
        item = dict(data["items"].get(event_id) or {})
        item["status"] = status
        item["updated_at"] = now_iso()
        data["items"][event_id] = item
        count += 1
    _write(run_dir, data)
    return count


def mark_ingested(run_dir: str | Path, event_meta: dict[str, dict]) -> int:
    """阶段 A 收尾：为每个已生成切片的事件写基础条目（保留既有判读草稿）。"""
    data = read(run_dir)
    for event_id, meta in event_meta.items():
        item = dict(data["items"].get(event_id) or {})
        item.setdefault("status", "awaiting_review")
        item["domain"] = meta.get("domain") or item.get("domain") or "mining"
        item["center_lonlat"] = meta.get("center_lonlat") or item.get("center_lonlat")
        item["f07_allowed"] = bool(meta.get("f07_allowed"))
        item["sensor"] = (meta.get("patches") or {}).get("after", {}).get("sensor") \
            or item.get("sensor")
        item["sensor_gsd_m"] = (meta.get("patches") or {}).get("after", {}).get(
            "sensor_gsd_m") or item.get("sensor_gsd_m")
        item["capture_date"] = (meta.get("patches") or {}).get("after", {}).get(
            "capture_date") or item.get("capture_date")
        item["capture_date_before"] = (meta.get("patches") or {}).get(
            "before", {}).get("capture_date") or item.get("capture_date_before")
        item["registration"] = meta.get("registration") or item.get("registration")
        item["pre_annotations"] = meta.get("pre_annotations") or item.get(
            "pre_annotations")
        item["updated_at"] = now_iso()
        data["items"][event_id] = item
    _write(run_dir, data)
    return len(event_meta)


def summary(run_dir: str | Path) -> dict:
    data = read(run_dir)
    counts: dict[str, int] = {state: 0 for state in STATES}
    for item in data["items"].values():
        status = str((item or {}).get("status") or "queued")
        counts[status] = counts.get(status, 0) + 1
    return {"run_id": data.get("run_id"), "updated_at": data.get("updated_at"),
            "counts": counts, "total": len(data["items"]),
            "reviewed": counts.get("reviewed", 0),
            "awaiting_review": counts.get("awaiting_review", 0)}


__all__ = ["STATE_FILE", "STATES", "REVIEWABLE", "state_path", "read", "empty",
           "upsert_item", "set_status", "bulk_status", "mark_ingested", "summary"]