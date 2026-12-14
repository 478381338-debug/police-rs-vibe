"""烟台准实时版本包：不可变目录、门禁校验、原子发布与回滚。

目录：
  data/yantai_releases/LATEST.json
  data/yantai_releases/<run_id>/{manifest.json, observations_delta.json,
      candidates.geojson, events_snapshot.json, gate_report.json, checksums.sha256}

发布顺序（执行方案 §3.2）：
  写目录 → 门禁校验 → 写 checksums → 写 warning_runs/events → os.replace 更新 LATEST
门禁失败时只写 gate_report，不移动 LATEST，旧版本继续服务。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
import re
import shutil
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app import case_store, config, warning_store
from mining_watch import multisource

RELEASE_BASE = Path(os.environ.get("YANTAI_RELEASE_DIR")
                   or (config.DATA / "yantai_releases"))
LATEST_PATH = RELEASE_BASE / "LATEST.json"
PRUNE_AUDIT_PATH = RELEASE_BASE / "prune_audit.jsonl"
AUDIT_PATH = config.ROOT / "instance" / "yantai_release_audit.jsonl"
RUN_ID_RE = re.compile(r"^yt-nrt-\d{8}-\d{6}-[A-Za-z0-9_-]{1,24}$")
try:
    KEEP_RELEASES = max(1, min(100, int(os.environ.get("YANTAI_KEEP_RELEASES", "5"))))
except ValueError:
    KEEP_RELEASES = 5
_PRUNE_LOCK = threading.Lock()
FORBIDDEN_KEYS = {
    "illegal_probability", "violation_probability", "conviction_confidence",
    "sltd_displacement", "违法概率",
}
OBS_STATUS = {"valid", "degraded", "gap", "gap_no_corridor"}
PRIORITY_RANK = {"P1": 3, "P2": 2, "P3": 1, "Q": 0}
SLOTS_VERSION = 2
PRIMARY_SLOT = "yantai_full_land"
SLOT_FULL_LAND = PRIMARY_SLOT
SLOT_FULL_RIVER = "yantai_full_river"
SLOT_MINING_BELT = "special_mining_belt"
SLOT_VERIFIED_2025 = "special_verified_2025"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 事务协议 v2：把目标槽、旧指针、包摘要、注册表新旧摘要、是否同步库与库内标记
# 一并落盘，恢复判定不再依赖“存在活动引用即视为提交”。
TXN_PROTOCOL = 2
RECOVERY_BLOCKED = "RECOVERY_BLOCKED"
TERMINAL_TXN_STATUSES = {"COMMITTED", "ROLLED_BACK", "SUPERSEDED"}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
REQUIRED_PACKAGE_FILES = (
    "manifest.json", "events_snapshot.json", "candidates.geojson",
    "observations_delta.json", "gate_report.json",
)
_STATE_LOCK = threading.Lock()


class ReleaseBlocked(LookupError):
    """版本已隔离：读取必须拒绝，错误信息不暴露绝对路径或数据内容。"""

    def __init__(self, run_id: str, reason: str = ""):
        super().__init__(f"版本暂不可用（已隔离）：{run_id}")
        self.run_id = str(run_id)
        self.reason = reason or "完整性复核未通过"


# 数据库层与发布层共用同一个冲突类型，恢复与回写判定才不会分叉。
RecoveryConflict = warning_store.RecoveryConflict


def _health_path() -> Path:
    return RELEASE_BASE / "RECOVERY_STATE.json"


def _read_health_state() -> dict:
    raw = _read_json(_health_path(), {})
    if not isinstance(raw, dict):
        raw = {}
    blocked = raw.get("blocked")
    raw["blocked"] = blocked if isinstance(blocked, dict) else {}
    raw.setdefault("protocol", TXN_PROTOCOL)
    return raw


def blocked_run_ids() -> set[str]:
    return set(_read_health_state()["blocked"].keys())


def is_release_blocked(run_id: str | None) -> bool:
    return bool(run_id) and str(run_id) in blocked_run_ids()


def _read_json_safe_latest() -> dict:
    data, error = _read_latest_strict()
    return data if (data is not None and not error) else {}


def release_health() -> dict:
    """活动包健康状态：落盘共享，多进程一致；不返回绝对路径或数据内容。"""
    state = _read_health_state()
    blocked = {str(key): dict(value or {}) for key, value in state["blocked"].items()}
    active_blocked: dict[str, str] = {}
    for slot, entry in _slot_entries(_read_json_safe_latest()).items():
        run_id = str((entry or {}).get("active_run_id") or "")
        if run_id and run_id in blocked:
            active_blocked[run_id] = slot
    pending = {str(t.get("run_id")) for t in _pending_txns()
               if t.get("status") in {RECOVERY_BLOCKED, "ROLLBACK_FAILED"}}
    slots = sorted({str((value or {}).get("slot") or "") for value in blocked.values()} - {""})
    return {
        "ok": not active_blocked and not pending,
        "blocked_count": len(blocked),
        "blocked_run_ids": sorted(blocked),
        "active_blocked": active_blocked,
        "pending_blocked": sorted(pending),
        "blocked_slots": slots,
        "checked_at": state.get("updated_at"),
    }


def _mark_blocked(run_id: str, slot: str | None, reason: str, *,
                  source: str, actor: str = "system",
                  retries: int | None = None) -> dict:
    run_id = str(run_id or "")
    if not run_id:
        return {}
    with _STATE_LOCK:
        state = _read_health_state()
        blocked = state["blocked"]
        entry = dict(blocked.get(run_id) or {})
        entry.setdefault("first_reason", reason)
        entry.setdefault("detected_at", now_iso())
        entry.update({
            "slot": slot or entry.get("slot"),
            "status": RECOVERY_BLOCKED,
            "reason": reason,
            "last_check_at": now_iso(),
            "source": source,
            "actor": actor,
            "retries": int(retries if retries is not None
                           else (entry.get("retries") or 0)),
            "last_result": RECOVERY_BLOCKED,
        })
        blocked[run_id] = entry
        state["protocol"] = TXN_PROTOCOL
        state["updated_at"] = now_iso()
        _write_json(_health_path(), state)
        return entry


def clear_release_block(run_id: str, actor: str = "system",
                        reason: str = "显式复核解除") -> bool:
    """只有显式恢复入口能解除隔离；发布/清理不得自动清除。"""
    run_id = str(run_id or "")
    with _STATE_LOCK:
        state = _read_health_state()
        entry = state["blocked"].pop(run_id, None)
        if entry is None:
            return False
        history = list(state.get("released") or [])
        history.append({"run_id": run_id, "at": now_iso(), "actor": actor,
                        "reason": reason,
                        "first_reason": entry.get("first_reason")})
        state["released"] = history[-50:]
        state["updated_at"] = now_iso()
        _write_json(_health_path(), state)
        return True


def slot_for_trigger(trigger: str | None, aoi: str | None = None) -> str:
    """按触发源判定发布槽位：专项绝不覆盖全域槽位。"""
    value = str(trigger or "").strip().lower()
    if "verified" in value:
        return SLOT_VERIFIED_2025
    if "open-watch" in value or value in ("open", "openw"):
        return SLOT_MINING_BELT
    if "river" in value:
        return SLOT_FULL_RIVER
    return SLOT_FULL_LAND


def _slot_entries(data: dict) -> dict:
    slots = data.get("slots")
    return slots if isinstance(slots, dict) else {}


def _slot_active(data: dict, slot: str) -> str | None:
    entry = _slot_entries(data).get(slot) or {}
    return entry.get("active_run_id")


def _dir_slot(run_id: str, data: dict) -> str:
    """发布目录归属槽位：优先历史记录，其次 manifest.trigger。"""
    for item in reversed(data.get("history") or []):
        if str(item.get("run_id")) == run_id and item.get("slot"):
            return str(item["slot"])
    manifest = _read_json(RELEASE_BASE / run_id / "manifest.json", {})
    return slot_for_trigger(manifest.get("trigger"), manifest.get("aoi"))


def _migrate_slots(data: dict) -> dict:
    """把单指针 LATEST 就地补成槽位指针（纯内存，不落盘）。

    旧版本只有 `active_run_id`，专项运行会覆盖全域。迁移规则：
    依时间顺序重放 history，按 trigger 归入槽位，取每个槽位最新且目录仍存在的
    发布；顶层 `active_run_id` 恒等于全域槽位，保证主视图不被专项串扰。
    """
    if data.get("slots_version") == SLOTS_VERSION and isinstance(data.get("slots"), dict) \
            and data["slots"]:
        return data
    slots: dict[str, dict] = {}
    for item in data.get("history") or []:
        run_id = str(item.get("run_id") or "")
        if not run_id or item.get("pruned") is True:
            continue
        if item.get("action") not in ("publish", "rollback"):
            continue
        # 旧历史项常缺 trigger（回滚条目），按 manifest 归属，不能默认全域。
        slot = str(item.get("slot") or (slot_for_trigger(item.get("trigger"))
                                        if item.get("trigger")
                                        else _dir_slot(run_id, data)))
        slots[slot] = {
            "active_run_id": run_id,
            "updated_at": item.get("at"),
            "history": [{"run_id": run_id, "action": item.get("action"),
                         "at": item.get("at"),
                         "trigger": item.get("trigger"),
                         "event_count": item.get("event_count")}],
        }
    for slot, entry in slots.items():
        if (RELEASE_BASE / str(entry["active_run_id"])).is_dir():
            continue
        # 目录已清理的发布不能当活动指针，回退到同槽位仍存在的最新一次。
        fallback = None
        for item in data.get("history") or []:
            if item.get("pruned") is True:
                continue
            if str(item.get("slot") or slot_for_trigger(item.get("trigger"))) != slot:
                continue
            run_id = str(item.get("run_id") or "")
            if run_id and (RELEASE_BASE / run_id).is_dir():
                fallback = item
        if fallback is not None:
            entry["active_run_id"] = str(fallback["run_id"])
            entry["updated_at"] = fallback.get("at")
        else:
            entry["active_run_id"] = None
    data["slots"] = slots
    data["slots_version"] = SLOTS_VERSION
    primary = _slot_active(data, PRIMARY_SLOT)
    if primary:
        data["active_run_id"] = primary
    return data


def migrate_slots() -> dict:
    """落盘迁移 LATEST.json；无变化时不写。"""
    raw = _read_json(LATEST_PATH, {})
    if not isinstance(raw, dict):
        raw = {}
    before = (raw.get("slots_version"), raw.get("active_run_id"))
    data = _migrate_slots(dict(raw))
    if (data.get("slots_version"), data.get("active_run_id")) != before:
        _write_json(LATEST_PATH, data)
    return data


def _queue_sort_key(event: dict) -> tuple:
    """入队排序：先优先级，再连续细排分，最后旧证据分。"""
    try:
        continuous = float(event.get("rank_score_continuous") or 0.0)
    except (TypeError, ValueError):
        continuous = 0.0
    try:
        legacy = float(event.get("evidence_score") or 0.0)
    except (TypeError, ValueError):
        legacy = 0.0
    return (-PRIORITY_RANK.get(str(event.get("priority") or "Q"), 0),
            -continuous, -legacy)


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def latest() -> dict:
    data = _read_json(LATEST_PATH, {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("active_run_id", None)
    data.setdefault("updated_at", None)
    data.setdefault("history", [])
    return _migrate_slots(data)


def release_dir(run_id: str | None = None) -> Path | None:
    """按 run_id 取发布目录；None 时用当前活动批次。不存在或已隔离返回 None。"""
    run_id = run_id or latest().get("active_run_id")
    if not run_id:
        return None
    if is_release_blocked(str(run_id)):
        return None
    path = RELEASE_BASE / str(run_id)
    return path if path.is_dir() else None


def event_identity(event_id: str, run_id: str | None = None) -> dict:
    """从归档事件快照取 event_id 的站点身份；旧包无身份时返回空。"""
    directory = release_dir(run_id)
    if directory is None:
        return {}
    doc = _read_json(directory / "events_snapshot.json", {})
    for item in doc.get("items") or []:
        if str(item.get("id")) == str(event_id):
            return {key: item.get(key) for key in
                    ("site_track_id", "episode_id", "polygon_ver_id", "run_id")
                    if item.get(key)}
    return {}


def track_history(run_id: str | None = None) -> dict:
    """读取版本包内 track_history.json；旧包或缺文件返回不可用原因。"""
    directory = release_dir(run_id)
    if directory is None:
        return {"available": False, "reason": "指定批次不存在", "tracks": []}
    path = directory / "track_history.json"
    if not path.is_file():
        return {"available": False,
                "reason": "旧版本包未包含 track_history.json（无可比历史）",
                "tracks": []}
    doc = _read_json(path, {})
    doc["available"] = not bool(doc.get("error"))
    if doc.get("error"):
        doc["reason"] = f"历史附件不可用：{doc['error']}"
    return doc


def track_history_for(site_track_id: str | None,
                      run_id: str | None = None) -> dict | None:
    if not site_track_id:
        return None
    doc = track_history(run_id)
    for track in doc.get("tracks") or []:
        if str(track.get("site_track_id")) == str(site_track_id):
            return track
    return None


def _write_latest(target_run_id: str, *, action: str, detail: dict | None = None,
                  slot: str | None = None) -> dict:
    data = migrate_slots()
    slot = slot or slot_for_trigger((detail or {}).get("trigger"))
    data["updated_at"] = now_iso()
    history = list(data.get("history") or [])
    for item in history:
        if item.get("status") != "active":
            continue
        item_slot = item.get("slot")
        if not item_slot:
            item_slot = (slot_for_trigger(item.get("trigger"))
                         if item.get("trigger")
                         else _dir_slot(str(item.get("run_id") or ""), data))
        if str(item_slot) == slot:
            item["status"] = "superseded"
    history.append({
        "run_id": target_run_id,
        "action": action,
        "status": "active",
        "at": data["updated_at"],
        "slot": slot,
        **(detail or {}),
    })
    data["history"] = history[-200:]
    slots = _slot_entries(data)
    entry = dict(slots.get(slot) or {})
    slot_history = list(entry.get("history") or [])
    slot_history.append({"run_id": target_run_id, "action": action,
                         "at": data["updated_at"],
                         "trigger": (detail or {}).get("trigger"),
                         "event_count": (detail or {}).get("event_count")})
    slots[slot] = {"active_run_id": target_run_id, "updated_at": data["updated_at"],
                   "history": slot_history[-100:]}
    data["slots"] = slots
    data["slots_version"] = SLOTS_VERSION
    # 顶层指针恒等于全域槽位：专项发布不得改变主视图快照。
    data["active_run_id"] = _slot_active(data, PRIMARY_SLOT) or target_run_id
    _write_json(LATEST_PATH, data)
    return data


def prune_releases(keep: int | None = None, *,
                   ttl_days: int | float | None = None,
                   locked: bool = False) -> dict:
    """按槽位保留：每个 slot 各自保留最近 N 个发布版本。

    - 每个槽位的 `active_run_id` 永不删除；
    - `LATEST.history` 中带 `pinned: true` 的版本永不删除；
    - 某专项连续调试不会挤掉全域唯一有效快照；
    - 未决/阻断事务的目录、隔离现场永不删除；
    - 删除后把对应历史项标 `pruned: true`，audit 轨迹保留；
    - 删除会解除 slot_snapshot 引用，随后触发一次槽位旧版本回收。

    locked=True 表示调用方已持有跨进程锁（publish/rollback 内），不重复取锁。
    """
    if locked:
        return _prune_locked(keep=keep, ttl_days=ttl_days)
    with _publish_lock(role="prune"):
        return _prune_locked(keep=keep, ttl_days=ttl_days)


def _prune_locked(keep: int | None = None,
                  ttl_days: int | float | None = None) -> dict:
    limit = max(1, int(keep if keep is not None else KEEP_RELEASES))
    with _PRUNE_LOCK:
        latest_doc = migrate_slots()
        protected = {str(item.get("run_id")) for item in
                     (latest_doc.get("history") or []) if item.get("pinned")}
        slot_active = {slot: (entry or {}).get("active_run_id")
                       for slot, entry in _slot_entries(latest_doc).items()}
        active = latest_doc.get("active_run_id")
        for run_id in slot_active.values():
            if run_id:
                protected.add(str(run_id))
        if active:
            protected.add(str(active))
        # 未决事务与隔离现场：清理不得替它们决定去留。
        protected |= _pending_run_ids()
        protected |= blocked_run_ids() - {"__pointer__"}
        try:
            from app import yantai_sync

            if yantai_sync.ENABLED:
                protected |= yantai_sync.protected_run_ids()
        except Exception as exc:  # noqa: BLE001 - 账本不可用时退回原保护集
            print(f"[sync] 读取交付保护集失败：{exc}", flush=True)
        preview = os.environ.get("YANTAI_RETENTION_MODE", "execute") \
            .strip().lower() == "preview"
        dirs = [p for p in RELEASE_BASE.iterdir()
                if p.is_dir() and (p / "manifest.json").is_file()] \
            if RELEASE_BASE.is_dir() else []
        dirs.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        kept: list[Path] = [d for d in dirs if d.name in protected]
        slot_of = {d.name: _dir_slot(d.name, latest_doc) for d in dirs}
        now = datetime.now(timezone.utc)
        counted: dict[str, int] = {}
        for directory in kept:
            slot = slot_of.get(directory.name, PRIMARY_SLOT)
            counted[slot] = counted.get(slot, 0) + 1
        for directory in dirs:
            if directory in kept:
                continue
            slot = slot_of.get(directory.name, PRIMARY_SLOT)
            if counted.get(slot, 0) >= limit:
                continue
            if ttl_days is not None:
                try:
                    age_days = (now - datetime.fromtimestamp(
                        directory.stat().st_mtime, tz=timezone.utc)).total_seconds() / 86400
                except OSError:
                    age_days = 0.0
                if age_days > float(ttl_days) and counted.get(slot, 0) >= 1:
                    continue
            kept.append(directory)
            counted[slot] = counted.get(slot, 0) + 1
        deleted: list[str] = []
        errors: list[str] = []
        candidates = [d.name for d in dirs if d not in kept]
        for directory in dirs:
            if preview or directory in kept:
                continue
            try:
                if directory.resolve().parent != RELEASE_BASE.resolve():
                    continue
                shutil.rmtree(directory)
                deleted.append(directory.name)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{directory.name}: {exc}")
        # 无论本次是否删除，都要给“目录已不存在”的历史项补标 pruned：
        # 早期清理留下 3 条缺失目录，若不补标，前端会误当成可回滚版本。
        data = latest()
        history_changed = False
        for item in data.get("history") or []:
            run_id = str(item.get("run_id") or "")
            if item.get("pruned") is True or not run_id:
                continue
            if (RELEASE_BASE / run_id).is_dir():
                continue
            item["pruned"] = True
            item.setdefault("pruned_at", now_iso())
            history_changed = True
        if history_changed:
            _write_json(LATEST_PATH, data)
        released: dict | None = None
        if deleted and Path(RELEASE_BASE).resolve() == Path(
                config.DATA / "yantai_releases").resolve():
            try:
                from app import yantai_layers

                released = yantai_layers.prune_all_versions()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"槽位回收失败：{exc}")
        result = {"kept": [p.name for p in kept], "deleted": deleted,
                  "candidates": candidates, "preview": preview,
                  "errors": errors, "keep": limit, "active_run_id": active,
                  "slot_active": slot_active,
                  "slots_kept": counted,
                  "pinned": sorted(protected - {str(active)})}
        if released is not None:
            result["released_layer_versions"] = {
                slot: (info.get("deleted") or [])
                for slot, info in released.items()
                if info.get("deleted") or info.get("errors")
            }
        if deleted or errors:
            try:
                PRUNE_AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
                with PRUNE_AUDIT_PATH.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "at": now_iso(), "kind": "release", **result,
                    }, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return result


def _iter_keys(value: Any, path: str = ""):
    if isinstance(value, dict):
        for key, item in value.items():
            yield f"{path}.{key}" if path else str(key), key
            yield from _iter_keys(item, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _iter_keys(item, f"{path}[{index}]")


def _finite(value: Any) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number)


def date_only(value: Any) -> str | None:
    """取 ISO 日期部分；非法值返回 None（不做任何本地日期回退）。"""
    text = str(value or "").strip()
    if len(text) >= 10 and DATE_RE.match(text[:10]):
        return text[:10]
    return None


def _max_date(values: Any) -> str | None:
    dates = [d for d in (date_only(v) for v in values) if d]
    return max(dates) if dates else None


def observed_through_of(observations: list[dict]) -> str | None:
    """本批次最新有效观测成像日（不是运行当天）。"""
    return _max_date(
        item.get("date") or item.get("target_date") or item.get("observed_at")
        for item in (observations or []) if isinstance(item, dict))


def latest_evidence_of(events: list[dict]) -> str | None:
    """本批次入队事件中最新的确认/可见日期；0 线索返回 None。"""
    return _max_date(
        item.get("confirmed_date") or item.get("latest_obs_date")
        or item.get("observed_at") or item.get("first_alarm_date")
        for item in (events or []) if isinstance(item, dict))


def gate_check(manifest: dict, candidates: dict, events: dict,
               observations: dict) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    for key in ("run_id", "source_as_of", "scale_offset", "model_version", "limitations"):
        if not manifest.get(key):
            errors.append(f"manifest 缺少 {key}")
    if not isinstance(manifest.get("limitations"), list):
        errors.append("manifest.limitations 必须是列表")
    # B4：新包要求站点稳定身份；身份失败或事件缺 site_track_id 时门禁拒绝。
    # 旧包没有 require_site_track 字段，保持只读兼容，不回溯判错。
    if manifest.get("require_site_track"):
        if str(manifest.get("identity_status") or "") == "failed":
            errors.append("站点身份分配失败，禁止正式发布")
        for item in ((events or {}).get("items") or []):
            if not str(item.get("site_track_id") or "").strip():
                errors.append(f"{item.get('id') or '?'}: 缺少 site_track_id")

    # 真实公开影像链路（real_open_watch）必须可溯源到原始景与真实成像日。
    real_open = str(manifest.get("evidence_mode") or "") == "real_open_watch"
    date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    sha_re = re.compile(r"^[0-9a-fA-F]{64}$")

    def _check_provenance(props: dict, label: str) -> None:
        scene_ids = props.get("scene_ids")
        if not isinstance(scene_ids, list) or not scene_ids:
            errors.append(f"{label}: real_open_watch 缺少 scene_ids")
        date = str(props.get("first_alarm_date") or "")
        if not date_re.match(date):
            errors.append(f"{label}: first_alarm_date 非真实成像日 {date!r}")
        digest = str(props.get("geom_sha256") or "")
        if not sha_re.match(digest):
            errors.append(f"{label}: 缺少 geom_sha256")
        ratio = props.get("valid_ratio")
        if not _finite(ratio) or not 0 <= float(ratio) <= 1:
            errors.append(f"{label}: valid_ratio 缺失或越界 {ratio!r}")
        if not _finite(props.get("area_m2_utm32651")):
            errors.append(f"{label}: 缺少 area_m2_utm32651")

    features = (candidates or {}).get("features") or []
    if not isinstance(features, list):
        errors.append("candidates.features 必须是列表")
        features = []
    for index, feature in enumerate(features):
        props = feature.get("properties") or {}
        fid = props.get("id") or f"#{index}"
        geometry = feature.get("geometry")
        if not geometry or not geometry.get("coordinates"):
            errors.append(f"{fid}: 缺少几何")
            continue
        area = props.get("area_m2_utm32651", props.get("area_m2"))
        if area is not None and (not _finite(area) or float(area) <= 0):
            errors.append(f"{fid}: 面积非法 {area!r}")
        if props.get("area_m2_utm32651") is None and props.get("area_m2") is None:
            warnings.append(f"{fid}: 未登记投影面积")
        if real_open:
            _check_provenance(props, str(fid))

    items = (events or {}).get("items") or []
    if not isinstance(items, list):
        errors.append("events.items 必须是列表")
        items = []
    for event in items:
        eid = event.get("id") or "?"
        for field in ("observation_status", "activity_status",
                      "compliance_status", "disposition_status"):
            if not event.get(field):
                errors.append(f"{eid}: 缺少四态字段 {field}")
        if str(event.get("compliance_status") or "").startswith("违法"):
            errors.append(f"{eid}: compliance_status 直接给出违法结论")
        if "违法概率" in str(event.get("score_label") or ""):
            errors.append(f"{eid}: score_label 出现违法概率")
        if real_open:
            _check_provenance(event, str(eid))
            if str(event.get("compliance_status") or "") != "许可待核":
                errors.append(f"{eid}: real_open_watch 合规状态必须为“许可待核”")

    obs_items = (observations or {}).get("items") or []
    for item in obs_items:
        status = item.get("status")
        if status is not None and status not in OBS_STATUS:
            errors.append(f"观测状态非法：{status!r}")
        ratio = item.get("valid_ratio")
        if ratio is not None and (not _finite(ratio) or not 0 <= float(ratio) <= 1):
            errors.append(f"valid_ratio 超出 0–1：{ratio!r}")

    # 时间口径门禁：observed_through 是观测成像日，published_at 是发布时刻，
    # latest_evidence_date 是入队事件最新证据日；三者禁止倒挂，禁止回退当天。
    observed_through = date_only(manifest.get("observed_through"))
    published_at = date_only(manifest.get("published_at") or manifest.get("created_at"))
    latest_evidence = date_only(manifest.get("latest_evidence_date"))
    if manifest.get("observed_through") and not observed_through:
        errors.append(f"observed_through 非日期：{manifest.get('observed_through')!r}")
    elif observed_through is None:
        if real_open:
            errors.append("manifest 缺少 observed_through（真实观测批次必须记录成像日）")
        else:
            warnings.append("manifest 未登记 observed_through")
    if observed_through and published_at and observed_through > published_at:
        errors.append(f"observed_through {observed_through} 晚于 published_at {published_at}")
    if latest_evidence and observed_through and latest_evidence > observed_through:
        errors.append(f"latest_evidence_date {latest_evidence} 晚于 observed_through {observed_through}")
    if events and latest_evidence is None and real_open:
        errors.append("存在事件但缺少 latest_evidence_date")

    for path, key in _iter_keys(manifest):
        if str(key).lower() in FORBIDDEN_KEYS:
            errors.append(f"manifest 含违禁字段 {path}")
    for path, key in _iter_keys(candidates):
        if str(key).lower() in FORBIDDEN_KEYS:
            errors.append(f"candidates 含违禁字段 {path}")
    for path, key in _iter_keys(events):
        if str(key).lower() in FORBIDDEN_KEYS:
            errors.append(f"events 含违禁字段 {path}")

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "checked_at": now_iso(),
        "counts": {"candidates": len(features), "events": len(items),
                   "observations": len(obs_items)},
    }


def write_checksums(directory: Path) -> dict[str, str]:
    files = sorted(
        path for path in directory.rglob("*")
        if path.is_file() and path.name != "checksums.sha256"
    )
    checks = {str(path.relative_to(directory)).replace("\\", "/"): _sha256(path)
              for path in files}
    lines = [f"{digest}  {name}" for name, digest in checks.items()]
    (directory / "checksums.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return checks


def verify_checksums(directory: Path) -> tuple[bool, list[str]]:
    """版本包完整性：清单格式、路径越界、清单集合、必需文件与逐个摘要。

    拒绝空清单、空行清单、重复路径、非法摘要、解析到目录外的文件、清单外
    文件和缺失的必需文件。历史包按 manifest 声明的附加文件校验，新版矿带
    必须带小斑、轨迹历史与注册表快照。
    """
    directory = Path(directory)
    if not directory.is_dir():
        return False, ["版本目录不存在"]
    manifest_path = directory / "checksums.sha256"
    if not manifest_path.is_file():
        return False, ["缺少 checksums.sha256"]
    errors: list[str] = []
    package_manifest, manifest_error = _package_manifest(directory)
    if manifest_error:
        errors.append(manifest_error)
    try:
        raw_lines = manifest_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return False, [f"checksums 无法读取：{type(exc).__name__}"]
    entries: dict[str, str] = {}
    root = directory.resolve()
    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            errors.append(f"校验行格式错误：{line[:80]}")
            continue
        digest, name = parts[0].strip().lower(), parts[1].strip()
        if not SHA256_RE.fullmatch(digest):
            errors.append(f"摘要格式非法：{name[:80]}")
            continue
        name = name.replace("\\", "/")
        candidate = Path(name)
        if candidate.is_absolute() or ".." in candidate.parts or ":" in name:
            errors.append(f"校验路径越界：{name[:80]}")
            continue
        try:
            resolved = (directory / name).resolve()
        except OSError:
            errors.append(f"校验路径无法解析：{name[:80]}")
            continue
        if resolved != root and root not in resolved.parents:
            errors.append(f"校验路径解析到目录外：{name[:80]}")
            continue
        if name in entries:
            errors.append(f"重复校验路径：{name[:80]}")
            continue
        entries[name] = digest
    if not entries:
        errors.append("校验清单为空")
    actual = {path.relative_to(directory).as_posix()
              for path in directory.rglob("*")
              if path.is_file() and path.name != "checksums.sha256"}
    for name in sorted(set(entries) - actual):
        errors.append(f"缺少文件 {name[:80]}")
    for name in sorted(actual - set(entries)):
        errors.append(f"清单外文件 {name[:80]}")
    for name, digest in sorted(entries.items()):
        path = directory / name
        if not path.is_file():
            continue
        try:
            if _sha256(path) != digest:
                errors.append(f"哈希不匹配 {name[:80]}")
        except OSError:
            errors.append(f"文件不可读 {name[:80]}")
    for name in _required_package_files(package_manifest):
        if not (directory / name).is_file():
            errors.append(f"缺少必需文件 {name}")
        if entries and name not in entries:
            errors.append(f"必需文件未进校验清单 {name}")
    return not errors, errors


def _package_manifest(directory: Path) -> tuple[dict, str | None]:
    path = directory / "manifest.json"
    if not path.is_file():
        return {}, "缺少 manifest.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {}, f"manifest 无法解析：{type(exc).__name__}"
    if not isinstance(data, dict) or not data:
        return {}, "manifest 结构非法"
    return data, None


def _required_package_files(manifest: dict) -> list[str]:
    """按包类型与 schema 求必需文件；历史包不追溯新版附件。"""
    required = list(REQUIRED_PACKAGE_FILES)
    declarations = manifest.get("required_attachments") if isinstance(manifest, dict) else None
    for item in declarations or []:
        name = str(item).replace("\\", "/").strip()
        if name and name not in required:
            required.append(name)
    return required


def _safe_run_id(run_id: str) -> bool:
    return bool(RUN_ID_RE.fullmatch(str(run_id or "")))


def select_synced_events(events: list[dict]) -> list[dict]:
    """筛选并排序可同步进入工作台队列的事件（最多 100 条）。"""
    def _sync_eligible(event: dict) -> bool:
        if (event.get("corroboration") or {}).get("quality_gate"):
            return False
        tier = str(event.get("evidence_tier") or "D")
        priority = str(event.get("priority") or "Q")
        if tier in ("A", "B") or priority in ("P1", "P2"):
            return True
        # P3 河道段，或面积≥1 ha 的 P3 陆地候选入队；其余留在版本快照。
        if event.get("domain") == "river" and priority == "P3":
            return True
        try:
            area_ha = float(event.get("area_ha") or 0)
        except (TypeError, ValueError):
            area_ha = 0.0
        return priority == "P3" and area_ha >= 1.0

    eligible = [event for event in (events or []) if _sync_eligible(event)]
    eligible.sort(key=_queue_sort_key)
    return eligible[:100]


def ensure_release_synced(run_id: str | None) -> bool:
    """当发布目录存在有效预警快照但数据库缺失该 run_id 时自动回填 warning_store。"""
    if not run_id or not _safe_run_id(str(run_id)):
        return False
    run_id = str(run_id)
    if is_release_blocked(run_id):
        return False  # 隔离版本不得再写库
    directory = RELEASE_BASE / run_id
    if not directory.is_dir():
        return False
    manifest = _read_json(directory / "manifest.json", {})
    if manifest.get("status") != "published":
        return False
    ok, _errors = verify_checksums(directory)
    if not ok:
        # 回填是写路径：包损坏一律不写，交给启动审计隔离。
        return False
    synced_count = int((manifest.get("counts") or {}).get("synced_events") or 0)
    if synced_count <= 0:
        return False
    existing = warning_store.get_warning_run(run_id)
    if existing is not None and int(existing.get("candidate_count") or 0) > 0:
        return False
    events_doc = _read_json(directory / "events_snapshot.json", {})
    events = events_doc.get("items") or []
    synced = select_synced_events(events)
    if not synced:
        return False
    gate = _read_json(directory / "gate_report.json", {})
    warning_store.sync_events(
        synced,
        run_id=run_id,
        product=manifest.get("product") or "yantai_nrt_release",
        model_version=manifest.get("model_version") or "yantai-nrt-v1",
        source_as_of=manifest.get("source_as_of") or "",
        region="烟台准实时",
        input_manifest={
            "run_id": run_id,
            "trigger": manifest.get("trigger"),
            "scene_ids": manifest.get("scene_ids") or [],
            "synced_event_ids": [event.get("id") for event in synced],
            "gate": {"ok": bool(gate.get("ok", True)), "errors": gate.get("errors") or []},
            "hydrated_from_release": True,
        },
    )
    return True


def latest_warning_run_id(limit: int = 20, slot: str | None = None) -> str | None:
    """返回最近一个包含可入队预警事件的已发布版本 run_id。

    slot 给定时只在该槽位内查找（默认不限，兼容旧调用）。
    """
    if not RELEASE_BASE.is_dir():
        return None
    data = latest()
    for directory in sorted((p for p in RELEASE_BASE.iterdir() if p.is_dir()),
                            reverse=True)[:max(1, limit)]:
        if slot and _dir_slot(directory.name, data) != slot:
            continue
        manifest = _read_json(directory / "manifest.json", {})
        if manifest.get("status") != "published":
            continue
        if int((manifest.get("counts") or {}).get("synced_events") or 0) > 0:
            return directory.name
    return None


def _active_event_count() -> int:
    active = latest().get("active_run_id")
    if not active:
        return 0
    manifest = _read_json(RELEASE_BASE / str(active) / "manifest.json", {})
    return int((manifest.get("counts") or {}).get("events") or 0)


TXN_DIR_NAME = ".txn"
LOCK_NAME = ".publish.lock"


def _sha256_file(path: Path) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _txn_dir() -> Path:
    directory = RELEASE_BASE / TXN_DIR_NAME
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _pid_alive(pid: int) -> bool:
    """锁持有者存活探测：存活的长任务不能被当成过期锁抢走。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            code = ctypes.c_ulong()
            alive = bool(ctypes.windll.kernel32.GetExitCodeProcess(
                handle, ctypes.byref(code))) and code.value == 259
            ctypes.windll.kernel32.CloseHandle(handle)
            return alive
        except Exception:  # noqa: BLE001 - 探测失败按不存活处理
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def _persist_txn(txn: dict) -> None:
    """写事务日志；写失败必须停写并进入隔离，避免下一次启动漏检。"""
    try:
        _write_txn(txn)
    except Exception as exc:  # noqa: BLE001 - 日志不可写是最危险的状态
        try:
            _mark_blocked(str(txn.get("run_id") or ""), txn.get("slot"),
                          f"事务日志写入失败：{type(exc).__name__}",
                          source="txn_write")
        finally:
            raise


@contextmanager
def publish_lock(timeout_s: float = 60.0, stale_s: float = 120.0,
                 role: str = "publish"):
    """跨进程共享锁：发布、启动恢复、回滚与清理都用同一把锁。

    publish 已持锁时调用方必须用 locked=True 的内部入口，避免自锁。
    """
    RELEASE_BASE.mkdir(parents=True, exist_ok=True)
    lock = RELEASE_BASE / LOCK_NAME
    started = time.time()
    fd = None
    while fd is None:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, json.dumps({"pid": os.getpid(), "role": role}).encode())
        except FileExistsError:
            try:
                holder = json.loads(lock.read_text(encoding="utf-8") or "{}")
            except (OSError, ValueError):
                holder = {}
            age = time.time() - lock.stat().st_mtime if lock.exists() else stale_s + 1
            if age > stale_s and not _pid_alive(int(holder.get("pid") or 0)):
                try:
                    lock.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if time.time() - started > timeout_s:
                raise RuntimeError("发布锁等待超时")
            time.sleep(0.2)
    try:
        yield
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            lock.unlink(missing_ok=True)
        except OSError:
            pass


# 兼容旧调用名；语义与 publish_lock 相同。
_publish_lock = publish_lock


def _write_txn(txn: dict) -> None:
    txn["updated_at"] = now_iso()
    _write_json(_txn_dir() / (str(txn["txn_id"]) + ".json"), txn)


def _pending_txns() -> list[dict]:
    out = []
    directory = RELEASE_BASE / TXN_DIR_NAME
    if not directory.is_dir():
        return out
    for path in sorted(directory.glob("*.json")):
        data = _read_json(path, {})
        if isinstance(data, dict) and data.get("txn_id"):
            data["_path"] = str(path)
            out.append(data)
    return out


PENDING_TXN_STATUSES = {"PREPARED", "DB_APPLIED", "ROLLBACK_FAILED",
                        RECOVERY_BLOCKED}


def _pending_run_ids() -> set[str]:
    return {str(t.get("run_id")) for t in _pending_txns()
            if t.get("status") in PENDING_TXN_STATUSES}


def _restore_registry(txn: dict) -> None:
    spec = txn.get("registry") or {}
    target = spec.get("target")
    if not target:
        return
    target_path = Path(target)
    backup = spec.get("backup")
    if spec.get("existed"):
        if backup and Path(backup).is_file():
            target_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = target_path.with_suffix(target_path.suffix + ".restore")
            shutil.copyfile(backup, tmp)
            os.replace(tmp, target_path)
        else:
            raise RecoveryConflict("注册表前态备份缺失，拒绝删除现场")
    else:
        target_path.unlink(missing_ok=True)


def _read_latest_strict() -> tuple[dict | None, str | None]:
    """读全局指针：读取错误不得当作空表，必须显式上报。"""
    if not LATEST_PATH.exists():
        return {}, None
    try:
        raw = json.loads(LATEST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"LATEST 无法解析：{type(exc).__name__}"
    if not isinstance(raw, dict):
        return None, "LATEST 结构非法"
    return _migrate_slots(dict(raw)), None


def _slot_run_ids() -> set[str]:
    """所有槽位当前活动版本；判断提交/清理必须看全部槽位，不能只看顶层。

    只做内存迁移，不落盘，避免恢复流程自身改变 LATEST 基线。读取失败按
    “未知”处理：调用方必须停下，不能把它当空引用。
    """
    data, error = _read_latest_strict()
    if error:
        raise RuntimeError(f"LATEST 不可读：{error}")
    ids: set[str] = set()
    for entry in (_slot_entries(data or {}) or {}).values():
        run_id = (entry or {}).get("active_run_id")
        if run_id:
            ids.add(str(run_id))
    top = (data or {}).get("active_run_id")
    if top:
        ids.add(str(top))
    return ids


def _db_counts(run_id: str) -> dict:
    from app import warning_store

    return warning_store.count_release_rows(run_id)


def _db_facts(txn: dict) -> dict:
    """数据库事实：本事务是否写入、能否确定归属、前态快照是否还在。

    sync_db=False 时数据库明确不适用，不因库不可达而阻断发布回退。
    """
    run_id = str(txn.get("run_id") or "")
    txn_id = str(txn.get("txn_id") or "")
    declared = "sync_db" in txn
    needed = txn.get("sync_db") is True
    facts = {"declared": declared, "needed": needed, "applied": None,
             "rows": 0, "run_row": False, "mark": None, "attributable": True,
             "error": None, "snapshot_missing": False, "not_applicable": False}
    snapshot_path = txn.get("db_snapshot")
    if txn.get("sync_db") is False:
        facts["not_applicable"] = True
        facts["attributable"] = True
        return facts
    try:
        from app import warning_store

        facts["mark"] = warning_store.get_release_sync_mark(txn_id)
        counts = warning_store.count_release_rows(run_id)
        facts["rows"] = int(counts.get("events") or 0)
        facts["run_row"] = bool(counts.get("run"))
    except Exception as exc:  # noqa: BLE001 - 库不可用时不能推断未写入
        facts["error"] = type(exc).__name__
        facts["attributable"] = False
        return facts
    if facts["mark"]:
        facts["applied"] = True
        facts["attributable"] = True
    else:
        # 无标记时只有“库里没有任何本批次行”能证明无需补偿；分不清就阻断。
        facts["applied"] = False if (not facts["rows"] and not facts["run_row"]) else None
        facts["attributable"] = not facts["rows"] and not facts["run_row"]
    if needed and snapshot_path and not Path(str(snapshot_path)).is_file():
        facts["snapshot_missing"] = True
    if needed and not snapshot_path and (facts["rows"] or facts["run_row"]):
        facts["snapshot_missing"] = True
    return facts


def _registry_facts(txn: dict) -> dict:
    spec = txn.get("registry") or {}
    facts = {"present": bool(spec)}
    if not spec:
        return facts
    target = Path(str(spec.get("target") or ""))
    backup = spec.get("backup")
    new_digest = spec.get("new_sha256")
    candidate = spec.get("candidate")
    if not new_digest and candidate and Path(str(candidate)).is_file():
        new_digest = _sha256_file(Path(str(candidate)))
    current = _sha256_file(target) if str(target) else None
    facts.update({
        "existed": bool(spec.get("existed")),
        "current_sha256": current,
        "old_sha256": spec.get("expected_sha256"),
        "new_sha256": new_digest,
        "applied": bool(new_digest) and current == new_digest,
        "backup_sha256": _sha256_file(Path(str(backup))) if backup else None,
    })
    # 一致 = 现场只能是“本事务新值”或“本事务旧值”，其余情况无法归属。
    if new_digest:
        facts["consistent"] = current == new_digest or (
            current == facts["old_sha256"] if facts["existed"] else current is None)
        facts["attributable"] = facts["consistent"]
    else:
        facts["consistent"] = False
        facts["attributable"] = bool(current) and current == facts["old_sha256"]
    facts["backup_ok"] = (not facts["existed"]) or bool(
        backup and Path(str(backup)).is_file())
    return facts


def inspect_transaction(txn: dict) -> dict:
    """采证：锁内读取全部槽位与全局指针，核对包、摘要、注册表与数据库。"""
    run_id = str(txn.get("run_id") or "")
    directory = RELEASE_BASE / run_id if run_id else None
    data, pointer_error = _read_latest_strict()
    slots = _slot_entries(data or {})
    active_by_slot = {str(key): str((value or {}).get("active_run_id") or "")
                      for key, value in slots.items()}
    top = str((data or {}).get("active_run_id") or "")
    references = {value for value in active_by_slot.values() if value}
    if top:
        references.add(top)
    manifest: dict = {}
    manifest_ok = False
    integrity_ok = False
    integrity_errors = ["版本目录不存在"]
    if directory is not None and directory.is_dir():
        integrity_ok, integrity_errors = verify_checksums(directory)
        manifest, manifest_error = _package_manifest(directory)
        if manifest_error:
            integrity_errors = list(integrity_errors) + [manifest_error]
        manifest_ok = bool(
            manifest
            and str(manifest.get("run_id") or "") == run_id
            and str(manifest.get("status") or "") == "published")
    slot = str(txn.get("target_slot") or txn.get("slot")
               or manifest.get("slot") or "")
    if manifest and txn.get("slot") and manifest.get("slot") \
            and str(manifest.get("slot")) != str(txn.get("slot")):
        manifest_ok = False
    target_active_id = active_by_slot.get(slot) if slot else None
    digests = {}
    for key, name in (("manifest_sha256", "manifest.json"),
                      ("checksums_sha256", "checksums.sha256")):
        expected = txn.get(key)
        actual = _sha256_file(directory / name) if directory is not None else None
        digests[key] = {"expected": expected, "actual": actual,
                        "recorded": bool(expected),
                        "ok": bool(expected) and actual == expected}
    return {
        "run_id": run_id,
        "txn_id": str(txn.get("txn_id") or ""),
        "protocol": txn.get("protocol"),
        "slot": slot,
        "pointer_error": pointer_error,
        "active_by_slot": active_by_slot,
        "top_active": top,
        "referenced": run_id in references,
        "target_active_id": target_active_id,
        "target_active": target_active_id == run_id and bool(run_id),
        "old_target_run_id": txn.get("old_target_run_id"),
        "dir_exists": bool(directory is not None and directory.is_dir()),
        "integrity_ok": integrity_ok,
        "integrity_errors": integrity_errors,
        "manifest_ok": manifest_ok,
        "manifest_status": str(manifest.get("status") or ""),
        "manifest_slot": str(manifest.get("slot") or ""),
        "digests": digests,
        "digest_ok": all(item["ok"] for item in digests.values()),
        "digests_recorded": any(item["recorded"] for item in digests.values()),
        "registry": _registry_facts(txn),
        "db": _db_facts(txn),
    }


def _evidence_digest(facts: dict) -> str:
    payload = {
        "pointer_error": facts.get("pointer_error"),
        "active_by_slot": facts.get("active_by_slot"),
        "top_active": facts.get("top_active"),
        "dir_exists": facts.get("dir_exists"),
        "integrity": list(facts.get("integrity_errors") or [])[:20],
        "manifest_ok": facts.get("manifest_ok"),
        "manifest_status": facts.get("manifest_status"),
        "digests": {key: (value or {}).get("actual")
                    for key, value in (facts.get("digests") or {}).items()},
        "registry": {key: facts.get("registry", {}).get(key)
                     for key in ("present", "applied", "current_sha256",
                                 "backup_ok")},
        "db": {key: facts.get("db", {}).get(key)
               for key in ("applied", "rows", "run_row", "attributable",
                           "snapshot_missing", "error")},
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True,
                                     ensure_ascii=False, default=str).encode()).hexdigest()


def _decision(status: str, action: str | None, reasons: list[str]) -> dict:
    return {"status": status, "action": action, "reasons": list(reasons)}


def decide_recovery(facts: dict, txn: dict) -> dict:
    """无副作用判定：只根据采证事实决定持久状态与返回动作。"""
    if facts.get("pointer_error"):
        return _decision(RECOVERY_BLOCKED, "blocked",
                         [f"LATEST 不可读：{facts['pointer_error']}"])
    if facts.get("target_active"):
        # 目标槽当前指向本版本：确认包、摘要、库与注册表一致才补记提交。
        unmet = []
        if not facts.get("integrity_ok"):
            unmet.append("包校验失败：" + "；".join(
                (facts.get("integrity_errors") or [])[:3]))
        if not facts.get("manifest_ok"):
            unmet.append("manifest 与事务目标不一致")
        if not facts.get("digests_recorded"):
            unmet.append("事务未记录包摘要，无法证明未损坏")
        elif not facts.get("digest_ok"):
            unmet.append("包摘要与事务记录不一致")
        if facts.get("db", {}).get("error"):
            unmet.append("数据库不可读：" + str(facts["db"]["error"]))
        elif facts["db"].get("declared") and facts["db"].get("needed") \
                and not facts["db"].get("mark"):
            unmet.append("声明需同步库但库内无本事务标记")
        registry = facts.get("registry") or {}
        if registry.get("present") and not registry.get("consistent"):
            unmet.append("注册表现场无法归属本事务")
        if unmet:
            return _decision(RECOVERY_BLOCKED, "blocked", unmet)
        return _decision("COMMITTED", "mark_committed", [])
    if facts.get("referenced"):
        return _decision(RECOVERY_BLOCKED, "blocked",
                         [f"其他槽位或全局指针仍引用 {facts.get('run_id')}"])
    old_target = str(facts.get("old_target_run_id") or "")
    current = str(facts.get("target_active_id") or "")
    if current and current != old_target:
        return _decision(RECOVERY_BLOCKED, "blocked",
                         ["目标槽已切换到其他版本，前后关系无法确认"])
    db = facts.get("db") or {}
    if db.get("error"):
        return _decision(RECOVERY_BLOCKED, "blocked",
                         ["数据库不可读：" + str(db["error"])])
    if not db.get("attributable"):
        return _decision(RECOVERY_BLOCKED, "blocked",
                         ["数据库存在无法归属本事务的写入"])
    if db.get("snapshot_missing"):
        return _decision(RECOVERY_BLOCKED, "blocked", ["数据库前态快照丢失"])
    registry = facts.get("registry") or {}
    if registry.get("present") and not registry.get("attributable"):
        return _decision(RECOVERY_BLOCKED, "blocked",
                         ["注册表现场无法归属本事务"])
    if registry.get("present") and registry.get("applied") \
            and not registry.get("backup_ok"):
        return _decision(RECOVERY_BLOCKED, "blocked", ["注册表前态备份缺失"])
    return _decision("ROLLED_BACK", "rolled_back", [])


def _restore_registry_checked(txn: dict) -> None:
    spec = txn.get("registry") or {}
    _restore_registry(txn)
    target = Path(str(spec.get("target") or ""))
    if not str(target):
        return
    if spec.get("existed"):
        expected = spec.get("expected_sha256")
        current = _sha256_file(target)
        if expected and current != expected:
            raise RecoveryConflict("注册表恢复后摘要不一致")
    elif target.exists():
        raise RecoveryConflict("注册表应恢复为不存在但文件仍在")


def _compensate(txn: dict, facts: dict) -> None:
    """逐项补偿并复核：注册表 → 数据库 → 目录；任何冲突立即停手。"""
    run_id = str(txn.get("run_id") or "")
    if _slot_run_ids() and run_id in _slot_run_ids():
        raise RecoveryConflict("本版本仍被槽位引用，禁止补偿")
    registry = facts.get("registry") or {}
    if registry.get("present") and registry.get("applied"):
        if not registry.get("backup_ok"):
            raise RecoveryConflict("注册表前态备份缺失，拒绝删除现场")
        _restore_registry_checked(txn)
    db = facts.get("db") or {}
    snapshot_path = txn.get("db_snapshot")
    if snapshot_path and Path(str(snapshot_path)).is_file():
        from app import warning_store

        try:
            snapshot = json.loads(Path(str(snapshot_path)).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RecoveryConflict(f"数据库前态快照不可读：{type(exc).__name__}") from exc
        # 崩溃可能发生在 DB_APPLIED 落盘前：库内标记才是本次写入的权威证据。
        mark = db.get("mark") or {}
        written_at = (txn.get("db") or {}).get("written_at") or mark.get("written_at")
        event_ids = ((txn.get("db") or {}).get("event_ids")
                     or mark.get("event_ids") or [])
        expect = {str(event_id): str(written_at)
                  for event_id in event_ids if written_at}
        warning_store.restore_warning_rows(
            snapshot, expect=expect, txn_id=str(txn.get("txn_id") or ""))
    elif db.get("mark") or db.get("rows") or db.get("run_row"):
        raise RecoveryConflict("缺少数据库前态快照，无法安全补偿")
    after = (_db_counts(run_id)
             if not (facts.get("db") or {}).get("not_applicable") else {"events": 0, "run": 0})
    if after.get("events") or after.get("run"):
        raise RecoveryConflict("补偿后仍存在本批次数据库行")
    directory = RELEASE_BASE / run_id
    if run_id not in _slot_run_ids() and directory.is_dir():
        shutil.rmtree(directory)
    if directory.exists():
        raise RecoveryConflict("补偿后版本目录仍存在")


def apply_recovery(txn: dict, decision: dict, facts: dict) -> dict:
    """执行判定：补记 / 隔离 / 补偿，并写回真实持久状态。"""
    status = decision["status"]
    action = decision.get("action")
    record = {
        "checked_at": now_iso(),
        "result": status,
        "action": action,
        "reasons": list(decision.get("reasons") or []),
        "evidence_sha": _evidence_digest(facts),
        "protocol": txn.get("protocol") or TXN_PROTOCOL,
        "attempts": int((txn.get("recovery") or {}).get("attempts") or 0) + 1,
    }
    if status == "COMMITTED":
        txn["status"] = "COMMITTED"
        txn["recovery"] = record
        _persist_txn(txn)
        clear_release_block(str(txn.get("run_id") or ""), actor="recovery",
                            reason="复核后确认已提交")
        return {"ok": True, "status": "COMMITTED", "action": "mark_committed"}
    if status == RECOVERY_BLOCKED:
        txn["status"] = RECOVERY_BLOCKED
        txn["recovery"] = record
        _persist_txn(txn)
        _mark_blocked(str(txn.get("run_id") or ""), txn.get("slot"),
                      "；".join(record["reasons"]) or "恢复证据不足",
                      source="txn_recovery", retries=record["attempts"])
        return {"ok": False, "status": RECOVERY_BLOCKED, "action": "blocked"}
    # ROLLED_BACK 仅在逐项补偿并复核成功后落盘。
    previous_errors = list(txn.get("rollback_errors") or [])
    if previous_errors:
        txn.setdefault("rollback_error_history", []).extend(previous_errors)
    txn["rollback_errors"] = []
    try:
        _compensate(txn, facts)
    except RecoveryConflict as exc:
        txn["rollback_errors"] = [f"conflict:{exc}"]
        txn["status"] = RECOVERY_BLOCKED
        record.update({"result": RECOVERY_BLOCKED,
                       "reasons": record["reasons"] + [str(exc)]})
        txn["recovery"] = record
        _persist_txn(txn)
        _mark_blocked(str(txn.get("run_id") or ""), txn.get("slot"),
                      f"补偿冲突：{exc}", source="txn_recovery",
                      retries=record["attempts"])
        return {"ok": False, "status": RECOVERY_BLOCKED, "action": "blocked"}
    except Exception as exc:  # noqa: BLE001 - 可重试故障，保留现场
        txn["rollback_errors"] = [f"{type(exc).__name__}:{exc}"]
        txn["status"] = "ROLLBACK_FAILED"
        record.update({"result": "ROLLBACK_FAILED"})
        txn["recovery"] = record
        _persist_txn(txn)
        return {"ok": False, "status": "ROLLBACK_FAILED",
                "action": "rollback_failed"}
    txn["status"] = "ROLLED_BACK"
    txn["recovery"] = record
    _persist_txn(txn)
    return {"ok": True, "status": "ROLLED_BACK", "action": "rolled_back"}


def _rollback_txn(txn: dict) -> dict:
    """兼容入口：只做判定允许的补偿，不再“有引用就补记提交”。"""
    if txn.get("status") in TERMINAL_TXN_STATUSES:
        return txn
    facts = inspect_transaction(txn)
    decision = decide_recovery(facts, txn)
    apply_recovery(txn, decision, facts)
    return txn


def _recover_one(txn: dict, *, source: str = "txn_recovery") -> str | None:
    run_id = str(txn.get("run_id") or "")
    try:
        facts = inspect_transaction(txn)
        decision = decide_recovery(facts, txn)
    except Exception as exc:  # noqa: BLE001 - 判定失败不得兜底写成功
        txn["status"] = RECOVERY_BLOCKED
        txn["recovery"] = {"checked_at": now_iso(),
                           "result": RECOVERY_BLOCKED,
                           "reasons": [f"判定异常：{type(exc).__name__}"],
                           "attempts": int((txn.get("recovery") or {}).get("attempts") or 0) + 1}
        _persist_txn(txn)
        _mark_blocked(run_id, txn.get("slot"),
                      f"恢复判定异常：{type(exc).__name__}", source=source)
        return "blocked"
    if (txn.get("status") == RECOVERY_BLOCKED
            and decision["status"] == RECOVERY_BLOCKED
            and _evidence_digest(facts)
            == (txn.get("recovery") or {}).get("evidence_sha")):
        return None  # 证据未变：保持隔离，不重复写日志
    result = apply_recovery(txn, decision, facts)
    return result.get("action")


def _recover_locked() -> list[dict]:
    recovered = []
    for txn in _pending_txns():
        if txn.get("status") not in PENDING_TXN_STATUSES:
            continue
        if txn.get("kind") == "manual_recovery":
            # 人工恢复事务由 recover_release_slot 重入续跑；它的 run_id 是回退
            # 目标，不能当失败发布去补偿（否则会删掉要恢复的完整包）。
            continue
        action = _recover_one(txn)
        if action:
            recovered.append({"run_id": str(txn.get("run_id") or ""),
                              "action": action})
    return recovered


def recover_incomplete_transactions(*, locked: bool = False) -> list[dict]:
    """冷启动恢复：持锁采证 → 判定 → 补偿或隔离，按真实状态返回动作。

    publish/rollback 已持锁时必须传 locked=True，避免自锁。
    """
    if locked:
        return _recover_locked()
    with _publish_lock(role="recovery"):
        return _recover_locked()


def previous_complete_release(slot: str, before_run_id: str | None = None,
                              data: dict | None = None) -> str | None:
    """按可信发布记录找同槽上一完整包；不按目录时间挑最近目录。"""
    data = data if isinstance(data, dict) else latest()
    entry = _slot_entries(data).get(slot) or {}
    candidates = [str(item.get("run_id") or "")
                  for item in entry.get("history") or []]
    candidates += [str(item.get("run_id") or "")
                   for item in data.get("history") or []
                   if str(item.get("slot") or "") in ("", slot)]
    seen: set[str] = set()
    for run_id in reversed(candidates):
        if not run_id or run_id in seen or run_id == before_run_id:
            continue
        seen.add(run_id)
        if not _safe_run_id(run_id):
            continue
        directory = RELEASE_BASE / run_id
        manifest = _read_json(directory / "manifest.json", {})
        if (not directory.is_dir() or manifest.get("status") != "published"
                or str(manifest.get("slot") or "") != slot):
            continue
        ok, _errors = verify_checksums(directory)
        if ok:
            return run_id
    return None


def resolve_release_block(run_id: str, *, resolved_to: str,
                          actor: str = "system", reason: str = "") -> bool:
    """隔离记录保留，只标记已被显式替换；读取仍拒绝，避免损坏包再次服务。"""
    run_id = str(run_id or "")
    with _STATE_LOCK:
        state = _read_health_state()
        entry = state["blocked"].get(run_id)
        if entry is None:
            return False
        entry["resolved_at"] = now_iso()
        entry["resolved_by"] = actor
        entry["resolved_to"] = resolved_to
        entry["resolve_reason"] = reason or "已显式回退到上一完整版本"
        state["blocked"][run_id] = entry
        state["updated_at"] = now_iso()
        _write_json(_health_path(), state)
    return True


def _supersede_blocked_slot(slot: str, new_run_id: str, *,
                            actor: str = "system") -> list[str]:
    """新版本已生效：把同槽位被取代的隔离事务转为 SUPERSEDED。

    只解除“就绪阻塞”，不删除坏包目录、不清隔离记录；损坏版本继续拒绝读取，
    作为证据保留。其他槽位或其他活动版本的隔离事务不受影响。
    """
    released: list[str] = []
    active = _slot_run_ids()
    for txn in _pending_txns():
        if txn.get("status") != RECOVERY_BLOCKED:
            continue
        run_id = str(txn.get("run_id") or "")
        if not run_id or run_id in active:
            continue
        txn_slot = str(txn.get("target_slot") or txn.get("slot") or "")
        if txn_slot != str(slot or ""):
            continue
        record = dict(txn.get("recovery") or {})
        record.update({"result": "SUPERSEDED", "action": "superseded",
                       "superseded_by": new_run_id,
                       "resolved_at": now_iso()})
        txn["status"] = "SUPERSEDED"
        txn["recovery"] = record
        _write_txn(txn)
        resolve_release_block(run_id, resolved_to=new_run_id, actor=actor,
                              reason="新版本已生效，坏包保留为证据")
        released.append(run_id)
    return released


def recover_release_slot(slot: str, *, target_run_id: str | None = None,
                         actor: str | None = None,
                         reason: str = "") -> dict:
    """A4 显式恢复演练：把槽位切回同槽上一完整包，并复核指针与表。

    只改指针、注册表与隔离记录；不删除损坏现场，不改写损坏包原件。
    中断后重入会复用未完成恢复事务继续，而不是新开一份。
    """
    slot = str(slot or "")
    if not slot:
        raise ValueError("缺少槽位")
    with _publish_lock(role="manual_recovery"):
        recover_incomplete_transactions(locked=True)
        data, error = _read_latest_strict()
        if error:
            raise RuntimeError(f"LATEST 不可读：{error}")
        damaged = _slot_active(data or {}, slot)
        pending = [txn for txn in _pending_txns()
                   if txn.get("kind") == "manual_recovery"
                   and txn.get("slot") == slot
                   and txn.get("status") in {"PREPARED", "DB_APPLIED"}]
        if pending:
            txn = pending[0]
            target = str(txn.get("recovery_target") or "")
        else:
            target = str(target_run_id or previous_complete_release(
                slot, damaged, data) or "")
            if not target:
                raise LookupError("没有可用的同槽上一完整版本")
            txn = {
                "protocol": TXN_PROTOCOL,
                "txn_id": f"recovery-{slot}-{int(time.time() * 1000)}",
                "kind": "manual_recovery",
                "run_id": target,
                "slot": slot,
                "target_slot": slot,
                "recovery_target": target,
                "superseded_run_id": damaged,
                "status": "PREPARED",
                "created_at": now_iso(),
                "old_target_run_id": damaged,
                "old_pointer": data,
                "old_pointer_sha256": _sha256_file(LATEST_PATH),
                "actor": (actor or {}).get("username") or "system",
                "reason": reason or "人工确认损坏后回退到上一完整版本",
            }
            _write_txn(txn)
        directory = RELEASE_BASE / target
        if not directory.is_dir():
            raise LookupError(f"目标版本不存在：{target}")
        manifest = _read_json(directory / "manifest.json", {})
        if str(manifest.get("slot") or "") != slot:
            raise ValueError("目标版本不属于该槽位")
        ok, errors = verify_checksums(directory)
        if not ok:
            raise ValueError("目标版本校验失败：" + "；".join(errors[:5]))
        # 注册表：优先用目标包随包固化的快照，先备份现行表再原子替换。
        registry_snapshot = directory / "site_tracks_registry.json"
        registry_info = {"restored": False}
        if registry_snapshot.is_file():
            try:
                from mining_watch import site_tracks

                formal = site_tracks.registry_path()
                backup = _txn_dir() / f"{txn['txn_id']}.previous-registry.bak"
                if formal.is_file():
                    shutil.copyfile(formal, backup)
                formal.parent.mkdir(parents=True, exist_ok=True)
                tmp = formal.with_suffix(formal.suffix + ".recovery")
                shutil.copyfile(registry_snapshot, tmp)
                os.replace(tmp, formal)
                registry_info = {"restored": True,
                                 "sha256": _sha256_file(formal)}
            except Exception as exc:  # noqa: BLE001 - 表恢复失败必须暴露
                raise RuntimeError(f"恢复站点注册表失败：{exc}") from exc
        latest_doc = _write_latest(target, action="recovery", slot=slot, detail={
            "by": (actor or {}).get("username") or "system",
            "superseded_run_id": damaged,
            "reason": txn.get("reason"),
            "registry_restored": registry_info.get("restored"),
        })
        if _slot_active(latest(), slot) != target:
            raise RuntimeError("恢复后槽位指针不一致")
        # 同槽位被取代的隔离事务（含本次崩溃留下的发布事务）一并转为已取代。
        _supersede_blocked_slot(
            slot, target, actor=(actor or {}).get("username") or "system")
        txn["status"] = "COMMITTED"
        txn["recovery"] = {"checked_at": now_iso(), "result": "COMMITTED",
                           "action": "mark_committed",
                           "reasons": ["显式恢复：回退到上一完整版本"]}
        _persist_txn(txn)
        if damaged and damaged != target:
            resolve_release_block(damaged, resolved_to=target,
                                  actor=(actor or {}).get("username") or "system",
                                  reason=reason or "人工确认损坏后回退")
            for audit in _pending_txns():
                if (audit.get("kind") == "integrity_fault"
                        and audit.get("run_id") == damaged):
                    audit["status"] = "ROLLED_BACK"
                    audit["resolved_at"] = now_iso()
                    audit["resolved_to"] = target
                    _write_txn(audit)
        try:
            from app import cache

            cache.bump_version("yantai:events")
        except Exception:
            pass
        return {"ok": True, "slot": slot, "target_run_id": target,
                "superseded_run_id": damaged, "latest": latest_doc,
                "registry": registry_info,
                "health": release_health()}


def audit_active_releases() -> list[dict]:
    """只读审计每个活动槽：发现已记提交的坏包就隔离，不改写原日志。"""
    with _publish_lock(role="audit"):
        data, error = _read_latest_strict()
        findings: list[dict] = []
        if error:
            _mark_blocked("__pointer__", None, error, source="startup_audit")
            return [{"run_id": None, "reason": error}]
        for slot, entry in _slot_entries(data or {}).items():
            run_id = str((entry or {}).get("active_run_id") or "")
            if not run_id or not _safe_run_id(run_id):
                continue
            directory = RELEASE_BASE / run_id
            manifest = _read_json(directory / "manifest.json", {})
            manifest_ok = (bool(manifest)
                           and str(manifest.get("run_id") or "") == run_id
                           and str(manifest.get("status") or "") == "published")
            ok, errors = (verify_checksums(directory) if directory.is_dir()
                          else (False, ["版本目录不存在"]))
            if ok and manifest_ok:
                continue
            reasons = list(errors[:3])
            if not manifest_ok:
                reasons.append("manifest 状态或 run_id 不一致")
            record = {
                "txn_id": f"audit-{run_id}",
                "kind": "integrity_fault",
                "protocol": TXN_PROTOCOL,
                "run_id": run_id,
                "slot": slot,
                "target_slot": slot,
                "status": RECOVERY_BLOCKED,
                "created_at": now_iso(),
                "detected_by": "startup_audit",
                "reasons": reasons,
            }
            path = _txn_dir() / f"{record['txn_id']}.json"
            existing = _read_json(path, {})
            if isinstance(existing, dict) and existing:
                # 保留首次原因与时间，只更新最近检查。
                record["created_at"] = existing.get("created_at") or record["created_at"]
                record["first_reasons"] = existing.get("first_reasons") \
                    or existing.get("reasons") or reasons
                record["last_check_at"] = now_iso()
                record["checks"] = int(existing.get("checks") or 1) + 1
            else:
                record["first_reasons"] = list(reasons)
                record["last_check_at"] = now_iso()
                record["checks"] = 1
            _write_json(path, record)
            _mark_blocked(run_id, slot, "；".join(reasons),
                          source="startup_audit",
                          retries=record.get("checks"))
            findings.append({"run_id": run_id, "slot": slot,
                             "reasons": reasons})
        return findings


def _prepare_registry_commit(spec: dict, txn: dict) -> None:
    target = Path(spec["target"])
    existed = bool(target.exists())
    expected = spec.get("expected_sha256")
    current = _sha256_file(target)
    if existed != bool(spec.get("existed")):
        raise RuntimeError("注册表前态存在性已变化，拒绝发布")
    if existed and expected and current != expected:
        raise RuntimeError("注册表前态摘要已变化，拒绝发布")
    backup = None
    if existed:
        backup = str(_txn_dir() / (str(txn["txn_id"]) + ".registry.bak"))
        shutil.copyfile(target, backup)
    txn["registry"] = {"target": str(target),
                       "candidate": str(spec["candidate"]),
                       "existed": existed, "backup": backup,
                       "expected_sha256": expected,
                       "new_sha256": _sha256_file(Path(str(spec["candidate"])))}


def _apply_registry_commit(txn: dict) -> None:
    spec = txn.get("registry") or {}
    candidate = Path(spec.get("candidate") or "")
    target = Path(spec.get("target") or "")
    if not candidate.is_file():
        raise RuntimeError("候选注册表缺失，拒绝提交")
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(candidate, target)


def publish(*, run_id: str, trigger: str, source_as_of: str,
            scenes: list[dict], observations: list[dict],
            candidates: list[dict], events: list[dict], manifest_extra: dict | None = None,
            extra_files: dict[str, Any] | None = None,
            sync_db: bool = True,
            allow_empty_override: bool = False,
            override_reason: str = "",
            slot: str | None = None,
            registry_commit: dict | None = None) -> dict:
    """创建不可变版本；门禁失败不移动 LATEST。

    extra_files 在门禁前写入版本目录（如 diff_vs_prev.json），一并计入
    checksums，保证发布包不可变且可复核。

    空发布保护：本次 events == 0 且当前生效版本 events > 0 时拒绝切换
    LATEST（版本目录与门禁报告照常归档），除非显式 allow_empty_override
    并给出 override_reason。

    slot 决定指针落点：全域监测与专项运行分槽，专项不覆盖全域。
    """
    if not _safe_run_id(run_id):
        raise ValueError(f"非法 run_id：{run_id!r}")
    directory = RELEASE_BASE / run_id
    if directory.exists() and any(directory.iterdir()):
        raise FileExistsError(f"版本目录已存在且非空：{directory}")

    slot = slot or slot_for_trigger(trigger)
    synced = select_synced_events(events)
    observed_through = (date_only((manifest_extra or {}).get("observed_through"))
                        or observed_through_of(observations)
                        or date_only(source_as_of))
    latest_evidence = latest_evidence_of(events)
    if not date_only(source_as_of) or (
            observed_through and date_only(source_as_of)
            and date_only(source_as_of) < observed_through):
        source_as_of = observed_through or source_as_of

    manifest = {
        "run_id": run_id,
        "product": "yantai_nrt_release",
        "schema_version": 2,
        "trigger": trigger,
        "slot": slot,
        "source_as_of": source_as_of,
        "observed_through": observed_through,
        "latest_evidence_date": latest_evidence,
        "created_at": now_iso(),
        "published_at": now_iso(),
        "scale_offset": {
            "reflectance": "按数据源元数据（PB>=04.00 减 1000）；GEE harmonized 只乘 0.0001",
            "note": "不写死 DN*0.0001-0.1",
        },
        "model_version": "yantai-nrt-v1",
        "scene_count": len(scenes),
        "scene_ids": [s.get("id") for s in scenes][:200],
        "counts": {
            "candidates": len(candidates),
            "events": len(events),
            "synced_events": len(synced),
            "observations": len(observations),
        },
        "limitations": [
            "准实时版本只处理本次新景；不等于全市连续监测。",
            "候选是变化线索，不是违法概率；合规状态在许可资料未取得时保持暂不评估。",
            "河道观测只表达 valid/degraded/gap，不表达是否存在采砂。",
            "InSAR 单轨 LOS 不是垂直沉降；sltd 一律拒绝。",
        ],
        **(manifest_extra or {}),
    }
    candidates_doc = {"type": "FeatureCollection", "name": "yantai_nrt_candidates",
                      "features": candidates}
    events_doc = {"run_id": run_id, "as_of": source_as_of, "items": events}
    observations_doc = {"run_id": run_id, "as_of": source_as_of, "items": observations}

    # T4：先写隐藏暂存目录，全部文件与校验和就绪后再原子替换为版本目录；
    # 写入中断不会留下半成品版本，LATEST 只在校验通过后移动。
    staging = RELEASE_BASE / f".staging-{run_id}-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)

    def _commit(final: Path) -> None:
        last_error: OSError | None = None
        for attempt in range(3):
            try:
                if final.exists() and final.is_dir() and not any(final.iterdir()):
                    final.rmdir()
                os.replace(staging, final)
                return
            except OSError as exc:  # Windows 杀软/索引偶发占用目录
                last_error = exc
                time.sleep(0.1 * (attempt + 1))
        shutil.rmtree(staging, ignore_errors=True)
        raise FileExistsError(f"版本目录提交冲突：{final}") from last_error

    small_doc = (extra_files or {}).get("small_candidates.geojson")
    if small_doc is not None:
        if not isinstance(small_doc, dict) or small_doc.get("type") != "FeatureCollection":
            shutil.rmtree(staging, ignore_errors=True)
            raise ValueError("小斑附件不是 FeatureCollection")
        ids = set()
        for feature in small_doc.get("features") or []:
            props = (feature or {}).get("properties") or {}
            candidate_id = str(props.get("candidate_id") or "")
            geometry = (feature or {}).get("geometry") or {}
            if not candidate_id or candidate_id in ids or not geometry.get("coordinates"):
                shutil.rmtree(staging, ignore_errors=True)
                raise ValueError(f"小斑附件非法或重复：{candidate_id!r}")
            ids.add(candidate_id)
    work = staging
    # 回滚配套：把本版本使用的站点注册表随包固化，rollback 可精确恢复。
    if registry_commit:
        candidate_path = Path(str(registry_commit.get("candidate") or ""))
        if candidate_path.is_file():
            (work / "site_tracks_registry.json").write_bytes(
                candidate_path.read_bytes())
    _write_json(work / "manifest.json", manifest)
    _write_json(work / "observations_delta.json", observations_doc)
    _write_json(work / "candidates.geojson", candidates_doc)
    _write_json(work / "events_snapshot.json", events_doc)
    for name, value in (extra_files or {}).items():
        safe = str(name).replace("\\", "/")
        if not safe or ".." in safe.split("/") or safe.startswith("/"):
            raise ValueError(f"非法附加文件名：{name!r}")
        if safe in {"checksums.sha256", "manifest.json", "gate_report.json"}:
            raise ValueError(f"附加文件不得覆盖保留文件：{name!r}")
        _write_json(work / safe, value)

    gate = gate_check(manifest, candidates_doc, events_doc, observations_doc)
    _write_json(work / "gate_report.json", gate)
    if not gate["ok"]:
        manifest["status"] = "gate_failed"
        _write_json(work / "manifest.json", manifest)
        _commit(directory)
        return {"ok": False, "run_id": run_id, "directory": str(directory),
                "gate": gate, "errors": gate["errors"], "latency": "LATEST 未移动"}

    empty_guard = (not events) and (not allow_empty_override) and _active_event_count() > 0
    if empty_guard:
        manifest["status"] = "empty_guard_rejected"
        manifest["empty_guard"] = {
            "reason": "本次 events=0，生效版本仍有事件；需 allow_empty_override + 原因",
            "active_run_id": latest().get("active_run_id"),
            "active_events": _active_event_count(),
        }
        _write_json(work / "manifest.json", manifest)
        _commit(directory)
        return {"ok": False, "run_id": run_id, "directory": str(directory),
                "gate": gate, "errors": ["empty_guard: 空发布不切换 LATEST"],
                "latency": "LATEST 未移动（空发布保护）",
                "empty_guard": manifest["empty_guard"]}

    if allow_empty_override and not events and override_reason.strip():
        manifest["empty_override"] = {"reason": override_reason.strip(),
                                      "at": now_iso()}

    manifest["status"] = "published"
    _write_json(work / "manifest.json", manifest)
    checks = write_checksums(work)
    ok, errors = verify_checksums(work)
    if not ok:
        shutil.rmtree(staging, ignore_errors=True)
        raise RuntimeError(f"发布校验失败，未提交：{errors[:3]}")
    # T4：准备 → 目录提交 → 数据库 → 注册表 → 指针 → COMMITTED，
    # 任一步失败按同一判定逻辑补偿或隔离；未提交事务冷启动可恢复。
    with _publish_lock():
        recover_incomplete_transactions(locked=True)
        # 恢复可能迁移/更新 LATEST，基线必须在恢复之后再取。
        latest_doc_before, latest_error = _read_latest_strict()
        if latest_error:
            raise RuntimeError(f"LATEST 不可读，拒绝发布：{latest_error}")
        latest_sha_before = _sha256_file(LATEST_PATH)
        txn = {
            "protocol": TXN_PROTOCOL,
            "txn_id": f"{run_id}-{os.getpid()}-{int(time.time() * 1000)}",
            "run_id": run_id, "slot": slot, "target_slot": slot,
            "status": "PREPARED",
            "created_at": now_iso(),
            "release_dir": str(directory),
            "latest_sha256_before": latest_sha_before,
            "old_pointer": latest_doc_before,
            "old_pointer_sha256": latest_sha_before,
            "old_target_run_id": _slot_active(latest_doc_before or {}, slot),
            "manifest_sha256": _sha256_file(work / "manifest.json"),
            "checksums_sha256": _sha256_file(work / "checksums.sha256"),
            "sync_db": bool(sync_db),
            "event_ids": [event.get("id") for event in synced],
            "slot_run_ids": sorted(_slot_run_ids()),
        }
        if registry_commit:
            _prepare_registry_commit(registry_commit, txn)
        _write_txn(txn)
        committed = False
        try:
            if _sha256_file(LATEST_PATH) != latest_sha_before:
                raise RuntimeError("LATEST 在构包期间被其他发布改变，拒绝提交")
            _commit(directory)
            if sync_db:
                try:
                    from app import warning_store

                    snapshot = warning_store.snapshot_warning_rows(
                        [event.get("id") for event in synced], run_id)
                    snapshot_path = _txn_dir() / (
                        str(txn["txn_id"]) + ".db-snapshot.json")
                    _write_json(snapshot_path, snapshot)
                    txn["db_snapshot"] = str(snapshot_path)
                    # 写库前把可恢复前态落盘，断电后恢复不依赖 DB_APPLIED 是否写成。
                    _write_txn(txn)
                except Exception as exc:  # noqa: BLE001
                    raise RuntimeError(f"数据库前态快照失败：{exc}") from exc
                # 同步与事务完成标记在同一个 SQLite 事务里提交（见 warning_store）。
                synced_result = warning_store.sync_events(
                    synced,
                    run_id=run_id,
                    product="yantai_nrt_release",
                    model_version="yantai-nrt-v1",
                    source_as_of=source_as_of,
                    region="烟台准实时",
                    input_manifest={
                        "run_id": run_id,
                        "trigger": trigger,
                        "scene_ids": manifest["scene_ids"],
                        "synced_event_ids": [event.get("id") for event in synced],
                        "gate": {"ok": gate["ok"], "errors": gate["errors"]},
                    },
                    txn_id=str(txn["txn_id"]),
                    slot=slot,
                )
                written_at = str((synced_result or {}).get("written_at") or "")
                event_ids = [str(event.get("id")) for event in synced]
                txn["db"] = {"txn_id": str(txn["txn_id"]),
                             "written_at": written_at,
                             "event_ids": event_ids,
                             "rows": int((synced_result or {}).get("events") or 0)}
                txn["db_expect"] = {event_id: written_at
                                    for event_id in event_ids if written_at}
                txn["status"] = "DB_APPLIED"
                _write_txn(txn)
            else:
                txn["db"] = {"not_applicable": True, "event_ids": [],
                             "written_at": None, "rows": 0}
                _write_txn(txn)
            if registry_commit:
                _apply_registry_commit(txn)
            latest_doc = _write_latest(run_id, action="publish", slot=slot, detail={
                "trigger": trigger,
                "source_as_of": source_as_of,
                "observed_through": observed_through,
                "latest_evidence_date": latest_evidence,
                "scene_count": len(scenes),
                "event_count": len(events),
            })
            txn["status"] = "COMMITTED"
            _write_txn(txn)
            committed = True
            # 同槽位旧隔离版本被本次发布取代：解除就绪阻塞，但保留坏包证据。
            superseded_blocks = _supersede_blocked_slot(slot, run_id)
        except Exception:
            if not committed:
                # 异常也要走同一判定：不能兜底写成功，也不能凭引用直接判提交。
                try:
                    _recover_one(txn)
                except Exception as inner:  # noqa: BLE001 - 保留原始异常
                    print(f"[release] 失败事务恢复判定异常 {run_id}: {inner}",
                          flush=True)
            raise
    delivery = None
    try:
        from app import yantai_sync

        if yantai_sync.ENABLED:
            delivery = yantai_sync.record_action(run_id, "publish", {
                "trigger": trigger, "source_as_of": source_as_of})
    except Exception as exc:  # noqa: BLE001 - 交付登记失败不阻塞业务发布
        print(f"[sync] 发布交付登记失败 {run_id}: {exc}", flush=True)
    pruned = prune_releases()
    return {
        "ok": True,
        "run_id": run_id,
        "directory": str(directory),
        "gate": gate,
        "checksums": checks,
        "synced_events": len(synced),
        "latest": latest_doc,
        "delivery": delivery,
        "pruned": pruned,
        "superseded_blocks": superseded_blocks,
    }


def list_releases(limit: int = 50) -> list[dict]:
    limit = max(1, min(int(limit or 50), 200))
    items = []
    if RELEASE_BASE.is_dir():
        pending = _pending_run_ids()
        for directory in sorted((p for p in RELEASE_BASE.iterdir() if p.is_dir()),
                                reverse=True):
            if directory.name.startswith(".staging-") or directory.name in pending:
                continue
            manifest = _read_json(directory / "manifest.json", {})
            if not manifest:
                continue
            ok, errors = verify_checksums(directory)
            items.append({
                "run_id": directory.name,
                "status": manifest.get("status"),
                "trigger": manifest.get("trigger"),
                "source_as_of": manifest.get("source_as_of"),
                "created_at": manifest.get("created_at"),
                "scene_count": manifest.get("scene_count"),
                "checksums_ok": ok,
                "checksum_errors": errors[:5],
            })
            if len(items) >= limit:
                break
    active = latest().get("active_run_id")
    blocked = blocked_run_ids()
    for item in items:
        item["active"] = item["run_id"] == active
        item["slot"] = _dir_slot(item["run_id"], latest())
        item["blocked"] = item["run_id"] in blocked
        item["readable"] = item["checksums_ok"] and not item["blocked"]
    return items


def get_release(run_id: str) -> dict:
    if not _safe_run_id(run_id):
        raise ValueError("非法 run_id")
    if is_release_blocked(run_id):
        raise ReleaseBlocked(run_id)
    directory = RELEASE_BASE / run_id
    if not directory.is_dir():
        raise LookupError(f"版本不存在：{run_id}")
    manifest = _read_json(directory / "manifest.json", {})
    if not manifest:
        raise LookupError(f"版本 manifest 缺失：{run_id}")
    ok, errors = verify_checksums(directory)
    if not ok and run_id == _slot_active(latest(), str(manifest.get("slot") or "")):
        # 活动包校验失败：立即隔离，不把损坏数据当正常快照返回。
        _mark_blocked(run_id, manifest.get("slot"),
                      "读取时校验失败：" + "；".join(errors[:3]),
                      source="read_guard")
        raise ReleaseBlocked(run_id, "；".join(errors[:3]))
    data = latest()
    slot = str(manifest.get("slot") or _dir_slot(run_id, data))
    return {
        "manifest": manifest,
        "checksums_ok": ok,
        "checksum_errors": errors,
        "observations": _read_json(directory / "observations_delta.json", {}),
        "candidates": _read_json(directory / "candidates.geojson", {}),
        "events": _read_json(directory / "events_snapshot.json", {}),
        "gate": _read_json(directory / "gate_report.json", {}),
        "active": run_id == _slot_active(data, slot),
        "slot": slot,
    }


def _audit(actor: dict | None, action: str, run_id: str, detail: dict) -> None:
    AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with AUDIT_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "at": now_iso(),
            "action": action,
            "run_id": run_id,
            "actor": (actor or {}).get("username") or "system",
            "detail": detail,
        }, ensure_ascii=False) + "\n")
    try:
        with case_store.write_conn() as conn:
            case_store.audit(conn, actor, action, "yantai_release", run_id, detail)
    except Exception:
        pass


def rollback(target_run_id: str, actor: dict | None = None) -> dict:
    if not _safe_run_id(target_run_id):
        raise ValueError("非法 run_id")
    with _publish_lock(role="rollback"):
        return _rollback_locked(target_run_id, actor)


def _rollback_locked(target_run_id: str, actor: dict | None = None) -> dict:
    # 先恢复未完成事务，避免把半提交版本当成可回滚目标。
    recover_incomplete_transactions(locked=True)
    if is_release_blocked(target_run_id):
        raise ValueError("目标版本已隔离，需先完成完整性复核与显式恢复")
    directory = RELEASE_BASE / target_run_id
    if not directory.is_dir():
        raise LookupError(f"版本不存在：{target_run_id}")
    snapshot_path = directory / "events_snapshot.json"
    if not snapshot_path.is_file():
        raise LookupError(f"目标版本缺少 events_snapshot.json：{target_run_id}")
    ok, errors = verify_checksums(directory)
    if not ok:
        raise ValueError("目标版本校验失败：" + "；".join(errors[:5]))
    manifest = _read_json(directory / "manifest.json", {})
    slot = str(manifest.get("slot") or _dir_slot(target_run_id, latest()))
    registry_restored = False
    registry_snapshot = directory / "site_tracks_registry.json"
    if registry_snapshot.is_file():
        try:
            from mining_watch import site_tracks

            target = site_tracks.registry_path()
            target.parent.mkdir(parents=True, exist_ok=True)
            backup = _txn_dir() / f"rollback-{target_run_id}.registry.bak"
            if target.is_file():
                shutil.copyfile(target, backup)
            tmp = target.with_suffix(target.suffix + ".rollback")
            shutil.copyfile(registry_snapshot, tmp)
            os.replace(tmp, target)
            registry_restored = True
        except Exception as exc:  # noqa: BLE001 - 回滚注册表失败必须显式暴露
            raise RuntimeError(f"回滚站点注册表失败：{exc}") from exc
    restored = None
    snapshot = manifest.get("slot_snapshot")
    if isinstance(snapshot, dict) and snapshot:
        from app import yantai_layers

        restored = yantai_layers.restore_snapshot(snapshot)
    data = _write_latest(target_run_id, action="rollback", slot=slot, detail={
        "trigger": manifest.get("trigger"),
        "by": (actor or {}).get("username") or "system",
        "restored_slots": (restored or {}).get("restored") or [],
        "deactivated_slots": (restored or {}).get("deactivated") or [],
        "registry_restored": registry_restored,
    })
    data["registry_restored"] = registry_restored
    try:
        from app import yantai_sync

        if yantai_sync.ENABLED:
            data["delivery"] = yantai_sync.record_action(
                target_run_id, "rollback",
                {"by": (actor or {}).get("username") or "system"})
    except Exception as exc:  # noqa: BLE001
        print(f"[sync] 回滚交付登记失败 {target_run_id}: {exc}", flush=True)
    _audit(actor, "rollback_yantai_release", target_run_id, {
        "checksums_ok": True,
        "restored_slots": (restored or {}).get("restored") or [],
        "deactivated_slots": (restored or {}).get("deactivated") or [],
        "previous_active": data.get("history", [{}])[-2].get("run_id")
        if len(data.get("history") or []) >= 2 else None,
    })
    data["pruned"] = prune_releases(locked=True)
    try:
        from app import cache

        cache.bump_version("yantai:events")
    except Exception:
        pass
    return data


def status() -> dict:
    data = latest()
    active = data.get("active_run_id")
    manifest = {}
    if active:
        manifest = _read_json(RELEASE_BASE / active / "manifest.json", {})
    history = []
    for item in data.get("history") or []:
        entry = dict(item)
        entry.setdefault("slot", slot_for_trigger(entry.get("trigger")))
        entry["available"] = (RELEASE_BASE / str(item.get("run_id") or "")).is_dir()
        history.append(entry)
    active_synced = int((manifest.get("counts") or {}).get("synced_events") or 0)
    active_warning = active if (active and active_synced > 0) \
        else latest_warning_run_id(slot=PRIMARY_SLOT)
    blocked = blocked_run_ids()
    slots = {}
    for slot, entry in _slot_entries(data).items():
        run_id = (entry or {}).get("active_run_id")
        slot_manifest = _read_json(RELEASE_BASE / str(run_id) / "manifest.json", {}) \
            if run_id else {}
        slots[slot] = {
            "active_run_id": run_id,
            "updated_at": (entry or {}).get("updated_at"),
            "available": bool(run_id) and (RELEASE_BASE / str(run_id)).is_dir()
            and str(run_id) not in blocked,
            "blocked": str(run_id) in blocked if run_id else False,
            "event_count": int(((slot_manifest.get("counts") or {}).get("events") or 0)),
            "observed_through": slot_manifest.get("observed_through"),
            "latest_evidence_date": slot_manifest.get("latest_evidence_date"),
        }
    return {
        "active_run_id": active,
        "active_warning_run_id": active_warning,
        "updated_at": data.get("updated_at"),
        "active_manifest": manifest,
        "slots": slots,
        "primary_slot": PRIMARY_SLOT,
        "history": history,
        "releases": list_releases(20),
        "health": release_health(),
        "release_base": str(RELEASE_BASE),
        "disclaimer": "版本切换只改变展示与分析快照；不自动派单、不自动立案。",
    }