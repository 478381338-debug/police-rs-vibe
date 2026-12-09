"""统一“数量上限 + TTL 天数 + 保护集”清理体系。

覆盖矩阵见 `docs/自动更新清理与多源闭环修复方案-20261204.md` §三：
发布包 / 槽位版本 / 层运行记录 / 平台运行目录 / 收件箱批次 / 河道运行 /
缓存 / 日志 / warning 库。所有动作写入
`data/yantai_releases/retention_audit.jsonl`，并可在 `/api/data-status` 读取摘要。

红线：
- 人工作出的研判、审核意见、案件与审计日志永不物理删除；
- `LATEST.active_run_id`、`active_version`、被现存发布引用的版本永不删除；
- 未处理/半成品收件箱批次、`*-plan`/`*-queue` 目录不删除；
- 缺失数据写 null，不补 0。
"""
from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from app import config, yantai_layers, yantai_release

RETENTION_BASE = config.DATA / "yantai_retention"
COLD_BASE = RETENTION_BASE / "cold_backup"
AUDIT_MAX_BYTES = 5 * 1024 * 1024
AUDIT_KEEP_FILES = 3
AUDIT_LIST_LIMIT = 30
AUDIT_ERROR_LIMIT = 10
LOG_DIR = config.ROOT / "logs"
CACHE_DIRS = (
    config.DATA / "tile_cache",
    config.ROOT / "instance" / "storage_cache",
    config.ROOT / ".tmp",
)
PLATFORM_BASES = {
    "gee": config.DATA / "yantai_gee",
    "cdse": config.DATA / "yantai_cdse",
    "gscloud": config.DATA / "yantai_gscloud",
    "multisource": config.DATA / "yantai_multisource",
}
INBOX_BASES = (
    config.DATA / "yantai_gee" / "inbox",
    config.DATA / "yantai_gscloud" / "inbox",
)
RIVER_BASE = config.DATA / "yantai_river"


def _env_int(name: str, default: int, low: int = 0, high: int = 1_000_000) -> int:
    try:
        return max(low, min(high, int(os.environ.get(name, str(default)))))
    except ValueError:
        return default


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _age_days(path: Path, now: datetime) -> float:
    try:
        return (now - datetime.fromtimestamp(path.stat().st_mtime,
                                             tz=timezone.utc)).total_seconds() / 86400
    except OSError:
        return 0.0


def _tree_size(path: Path) -> int:
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    try:
        for item in path.rglob("*"):
            if item.is_file():
                try:
                    total += item.stat().st_size
                except OSError:
                    continue
    except OSError:
        pass
    return total


def _delete(path: Path, *, dry_run: bool, section: dict) -> None:
    size = _tree_size(path)
    if dry_run:
        section["deleted"].append(str(path))
        section["freed_bytes"] += size
        return
    try:
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
        section["deleted"].append(str(path))
        section["freed_bytes"] += size
    except OSError as exc:
        section["errors"].append(f"{path}: {exc}")


def _section() -> dict:
    return {"deleted": [], "freed_bytes": 0, "skipped": [], "errors": []}


def _compact_audit(summary: dict) -> dict:
    """压缩审计记录：只留计数与前 30 条列表，单条记录 < 4 KB。

    `result` 明细（如 504 条缓存路径）只在返回值里保留，不落盘。
    """
    compact: dict[str, Any] = {
        key: value for key, value in summary.items() if key != "sections"
    }
    sections = {}
    for name, section in (summary.get("sections") or {}).items():
        sections[name] = {
            "deleted_count": len(section.get("deleted") or []),
            "skipped_count": len(section.get("skipped") or []),
            "freed_bytes": int(section.get("freed_bytes") or 0),
            "deleted": (section.get("deleted") or [])[:AUDIT_LIST_LIMIT],
            "skipped": (section.get("skipped") or [])[:AUDIT_LIST_LIMIT],
            "errors": (section.get("errors") or [])[:AUDIT_ERROR_LIMIT],
        }
    compact["sections"] = sections
    return compact


def _rotate_audit(path: Path) -> None:
    """达到 5 MB 时轮转为 .1/.2/.3，最多保留 3 份。"""
    try:
        if path.stat().st_size < AUDIT_MAX_BYTES:
            return
    except OSError:
        return
    try:
        oldest = path.with_name(path.name + f".{AUDIT_KEEP_FILES}")
        if oldest.is_file():
            oldest.unlink()
        for index in range(AUDIT_KEEP_FILES - 1, 0, -1):
            source = path.with_name(path.name + f".{index}")
            if source.is_file():
                source.replace(path.with_name(path.name + f".{index + 1}"))
        path.replace(path.with_name(path.name + ".1"))
    except OSError:
        pass


def _audit(summary: dict) -> None:
    path = yantai_release.RELEASE_BASE / "retention_audit.jsonl"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _rotate_audit(path)
        payload = _compact_audit(summary)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


def last_summary() -> dict:
    path = yantai_release.RELEASE_BASE / "retention_audit.jsonl"
    if not path.is_file():
        return {"status": "never_run"}
    try:
        lines = path.read_text(encoding="utf-8").strip().splitlines()
        if not lines:
            return {"status": "never_run"}
        data = json.loads(lines[-1])
        if not isinstance(data, dict):
            return {"status": "unreadable"}
        # 只回传摘要计数，避免把数百条删除路径塞进 /api/data-status。
        compact = {key: data.get(key) for key in
                   ("status", "at", "dry_run", "deleted_count", "freed_bytes",
                    "errors")}
        compact["status"] = compact.get("status") or "ok"
        sections = {}
        for name, section in (data.get("sections") or {}).items():
            sections[name] = {
                "deleted_count": int(section.get(
                    "deleted_count", len(section.get("deleted") or []))),
                "skipped_count": int(section.get(
                    "skipped_count", len(section.get("skipped") or []))),
                "freed_bytes": int(section.get("freed_bytes") or 0),
                "errors": (section.get("errors") or [])[:3],
            }
        compact["sections"] = sections
        return compact
    except (OSError, ValueError):
        return {"status": "unreadable"}


# --------------------------------------------------------------- 发布与槽位
def _prune_releases(section: dict, now: datetime, dry_run: bool) -> dict:
    keep = _env_int("YANTAI_KEEP_RELEASES", 5, 1, 100)
    ttl = _env_int("YANTAI_RELEASE_TTL_DAYS", 30, 1, 3650)
    base = Path(yantai_release.RELEASE_BASE)
    if not base.is_dir():
        return {"keep": keep, "ttl_days": ttl, "deleted": [], "freed_bytes": 0}
    if not dry_run:
        # 先采样大小再删除：删除后目录已不存在，_tree_size 只会返回 0。
        sizes = {p.name: _tree_size(p) for p in base.iterdir() if p.is_dir()}
        result = yantai_release.prune_releases(keep=keep, ttl_days=ttl)
        deleted = result.get("deleted") or []
        section["deleted"] = [str(base / name) for name in deleted]
        for name in deleted:
            section["freed_bytes"] += sizes.get(name, 0)
        section["errors"].extend(result.get("errors") or [])
        return {"keep": keep, "ttl_days": ttl,
                "deleted": result.get("deleted") or [],
                "kept": result.get("kept") or []}
    latest = yantai_release.latest()
    active = latest.get("active_run_id")
    protected = {str(item.get("run_id")) for item in (latest.get("history") or [])
                 if item.get("pinned")}
    if active:
        protected.add(str(active))
    dirs = [p for p in base.iterdir()
            if p.is_dir() and (p / "manifest.json").is_file()]
    dirs.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    kept: list[Path] = [d for d in dirs if d.name in protected]
    nonprotected = 0
    planned: list[Path] = []
    for directory in dirs:
        if directory in kept:
            continue
        nonprotected += 1
        if nonprotected > keep:
            planned.append(directory)
        elif _age_days(directory, now) > ttl and len(kept) >= 2:
            planned.append(directory)
        else:
            kept.append(directory)
    for directory in planned:
        _delete(directory, dry_run=True, section=section)
    return {"keep": keep, "ttl_days": ttl,
            "deleted": [p.name for p in planned],
            "kept": [p.name for p in kept]}


def _prune_layers(section: dict, now: datetime, dry_run: bool) -> dict:
    keep = _env_int("YANTAI_KEEP_VERSIONS", yantai_layers.KEEP_VERSIONS, 1, 100)
    ttl = _env_int("YANTAI_VERSION_TTL_DAYS", 45, 1, 3650)
    out: dict[str, Any] = {"keep": keep, "ttl_days": ttl, "slots": {}}
    if not dry_run:
        # 同样先在清理前采样各槽位版本目录大小，避免删除后统计恒为 0。
        sizes: dict[tuple[str, str], int] = {}
        for slot_id in yantai_layers.SLOT_IDS:
            base = Path(yantai_layers.LAYER_BASE) / slot_id
            if not base.is_dir():
                continue
            for path in base.iterdir():
                if path.is_dir():
                    sizes[(slot_id, path.name)] = _tree_size(path)
        result = yantai_layers.prune_all_versions(keep=keep, ttl_days=ttl)
        for slot, info in result.items():
            deleted = info.get("deleted") or []
            base = Path(yantai_layers.LAYER_BASE) / slot
            for name in deleted:
                section["deleted"].append(str(base / name))
                section["freed_bytes"] += sizes.get((slot, name), 0)
            section["errors"].extend(info.get("errors") or [])
            out["slots"][slot] = {"deleted": deleted,
                                  "pinned": info.get("pinned") or []}
        return out
    for slot_id in yantai_layers.SLOT_IDS:
        base = Path(yantai_layers.LAYER_BASE) / slot_id
        if not base.is_dir():
            continue
        registry = yantai_layers.read_registry()
        active = str((registry["slots"].get(slot_id) or {}).get("active_version") or "")
        pinned = yantai_layers._pinned_versions(slot_id)
        protected = set(pinned) | ({active} if active else set())
        dirs = sorted(yantai_layers._version_dirs(slot_id),
                      key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        nonprotected = 0
        planned = []
        for directory in dirs:
            if directory.name in protected:
                continue
            nonprotected += 1
            if nonprotected > keep or _age_days(directory, now) > ttl:
                planned.append(directory)
        for directory in planned:
            _delete(directory, dry_run=True, section=section)
        out["slots"][slot_id] = {"deleted": [p.name for p in planned],
                                 "pinned": sorted(pinned)}
    return out


def _prune_layer_runs(section: dict, now: datetime, dry_run: bool) -> dict:
    keep = _env_int("YANTAI_KEEP_LAYER_RUNS", 50, 1, 10000)
    ttl = _env_int("YANTAI_LAYER_RUN_TTL_DAYS", 60, 1, 3650)
    base = Path(yantai_layers.RUNS_BASE)
    if not base.is_dir():
        return {"keep": keep, "ttl_days": ttl, "deleted": []}
    release_ids = {p.name for p in Path(yantai_release.RELEASE_BASE).iterdir()
                   if p.is_dir()} if Path(yantai_release.RELEASE_BASE).is_dir() else set()
    files = sorted(base.glob("*.json"),
                   key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    deleted = []
    for index, path in enumerate(files):
        if path.stem in release_ids:
            section["skipped"].append(f"层运行记录被发布引用：{path.name}")
            continue
        if index < keep and _age_days(path, now) <= ttl:
            continue
        deleted.append(path.name)
        _delete(path, dry_run=dry_run, section=section)
    return {"keep": keep, "ttl_days": ttl, "deleted": deleted}


# --------------------------------------------------------------- 平台与批次
def _platform_status(directory: Path) -> str:
    data = _read_json(directory / "manifest.json")
    return str(data.get("status") or "accepted")


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _deregister_runs(base: Path, removed: set[str]) -> None:
    if not removed:
        return
    registry = base / "runs.json"
    try:
        data = _read_json(registry)
        runs = [record for record in (data.get("runs") or [])
                if str(record.get("run_id")) not in removed]
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(json.dumps({"runs": runs}, ensure_ascii=False, indent=1),
                            encoding="utf-8")
    except OSError:
        pass


def _gscloud_has_pending(directory: Path) -> bool:
    """待判读/草稿/已复核未提交的批次不能删，否则人工复核链路断链。"""
    try:
        from mining_watch import highres_state

        state = highres_state.read(directory)
    except Exception:  # noqa: BLE001
        return False
    items = state.get("items") or {}
    if not items:
        return False
    return any(str(item.get("status")) not in ("committed_l7", "fused_published")
               for item in items.values())


def _prune_gscloud_heavy(section: dict, now: datetime, dry_run: bool) -> dict:
    """批次已提交且超过 14 天：只删 ortho/fused 大文件，保留 patches/manifest/因子。"""
    ttl = _env_int("YANTAI_GSCLOUD_HEAVY_TTL_DAYS", 14, 1, 3650)
    base = Path(PLATFORM_BASES.get("gscloud") or config.DATA / "yantai_gscloud")
    out: dict[str, Any] = {"ttl_days": ttl, "deleted": [], "kept": []}
    if not base.is_dir():
        return out
    for directory in sorted(base.iterdir()):
        if not directory.is_dir() or not (directory / "manifest.json").is_file():
            continue
        if _gscloud_has_pending(directory):
            section["skipped"].append(f"保护待复核批次：{directory}")
            out["kept"].append(directory.name)
            continue
        if _age_days(directory, now) <= ttl:
            continue
        for name in ("ortho", "fused"):
            target = directory / name
            if not target.is_dir():
                continue
            size = _tree_size(target)
            _delete(target, dry_run=dry_run, section=section)
            out["deleted"].append({"run_id": directory.name, "path": name,
                                   "bytes": size})
    return out


def _prune_platform_runs(section: dict, now: datetime, dry_run: bool) -> dict:
    keep = _env_int("YANTAI_KEEP_PLATFORM_RUNS", 5, 1, 100)
    ttl = _env_int("YANTAI_PLATFORM_TTL_DAYS", 30, 1, 3650)
    failed_ttl = _env_int("YANTAI_FAILED_RUN_TTL_DAYS", 1, 1, 30)
    out: dict[str, Any] = {"keep": keep, "ttl_days": ttl,
                           "failed_ttl_days": failed_ttl, "platforms": {}}
    for platform, base in PLATFORM_BASES.items():
        base = Path(base)
        if not base.is_dir():
            continue
        dirs = [p for p in base.iterdir()
                if p.is_dir() and (p / "manifest.json").is_file()]
        dirs.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        accepted = [d for d in dirs if _platform_status(d) == "accepted"]
        latest_accepted = accepted[0].name if accepted else None
        planned: list[Path] = []
        accepted_count = 1 if latest_accepted else 0
        for directory in dirs:
            name = directory.name
            if "plan" in name or "queue" in name:
                section["skipped"].append(f"保护计划目录：{directory}")
                continue
            if platform == "gscloud" and _gscloud_has_pending(directory):
                section["skipped"].append(f"保护待复核高分批次：{directory}")
                continue
            status = _platform_status(directory)
            if status == "failed":
                if _age_days(directory, now) > failed_ttl:
                    planned.append(directory)
                continue
            if name == latest_accepted:
                continue
            accepted_count += 1
            if accepted_count > keep or _age_days(directory, now) > ttl:
                planned.append(directory)
        removed = set()
        for directory in planned:
            removed.add(directory.name)
            _delete(directory, dry_run=dry_run, section=section)
        if removed and not dry_run:
            _deregister_runs(base, removed)
        out["platforms"][platform] = {
            "deleted": [p.name for p in planned],
            "latest_accepted": latest_accepted,
        }
    return out


def _prune_inbox_batches(section: dict, now: datetime, dry_run: bool) -> dict:
    keep = _env_int("YANTAI_KEEP_INBOX_BATCHES", 3, 1, 100)
    ttl = _env_int("YANTAI_INBOX_TTL_DAYS", 14, 1, 3650)
    out: dict[str, Any] = {"keep": keep, "ttl_days": ttl, "inboxes": {}}
    for inbox in INBOX_BASES:
        inbox = Path(inbox)
        if not inbox.is_dir():
            continue
        batches = sorted([p for p in inbox.iterdir() if p.is_dir()],
                         key=lambda p: p.name, reverse=True)
        processed = []
        for batch in batches:
            marker = _read_json(batch / ".nrt_processed.json")
            status = marker.get("status")
            if status in ("waiting_incomplete", "failed") or not marker:
                section["skipped"].append(f"保护未处理批次：{batch}")
                continue
            processed.append(batch)
        deleted = []
        for index, batch in enumerate(processed):
            layer_marker = batch / ".layer_processed.json"
            if index < keep:
                continue
            if not layer_marker.is_file():
                section["skipped"].append(f"批次未完成图层处理：{batch}")
                continue
            if _age_days(batch, now) <= ttl:
                continue
            deleted.append(batch.name)
            _delete(batch, dry_run=dry_run, section=section)
        out["inboxes"][str(inbox)] = {
            "deleted": deleted,
            "protected": [b.name for b in batches if b not in processed],
        }
    return out


def _prune_river_runs(section: dict, now: datetime, dry_run: bool) -> dict:
    keep = _env_int("YANTAI_KEEP_RIVER_RUNS", 5, 1, 100)
    ttl = _env_int("YANTAI_RIVER_TTL_DAYS", 30, 1, 3650)
    base = Path(RIVER_BASE)
    out = {"keep": keep, "ttl_days": ttl, "deleted": []}
    if not base.is_dir():
        return out
    dirs = [p for p in base.iterdir()
            if p.is_dir() and (p / "manifest.json").is_file()]
    dirs.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    accepted = [d for d in dirs if _platform_status(d) == "accepted"]
    latest = accepted[0].name if accepted else None
    planned = []
    count = 0
    for directory in dirs:
        if directory.name in ("nrt_latest", latest):
            continue
        count += 1
        if count > keep or _age_days(directory, now) > ttl:
            planned.append(directory)
    for directory in planned:
        _delete(directory, dry_run=dry_run, section=section)
    if planned and not dry_run:
        _deregister_runs(base, {p.name for p in planned})
    out["deleted"] = [p.name for p in planned]
    out["latest_accepted"] = latest
    return out


# ------------------------------------------------------------------- 缓存
def _prune_caches(section: dict, now: datetime, dry_run: bool) -> dict:
    ttl = _env_int("YANTAI_CACHE_TTL_DAYS", 14, 1, 365)
    max_gb = float(os.environ.get("YANTAI_CACHE_MAX_GB", "2") or 2)
    max_bytes = max(0, int(max_gb * 1024 ** 3))
    out = {"ttl_days": ttl, "max_gb": max_gb, "deleted": []}
    entries: list[tuple[float, Path]] = []
    total = 0
    for base in CACHE_DIRS:
        base = Path(base)
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            age = (now - datetime.fromtimestamp(stat.st_mtime,
                                                tz=timezone.utc)).total_seconds() / 86400
            protected = base.name == ".tmp" and age < 1.0
            if protected:
                total += stat.st_size
                continue
            if age > ttl:
                out["deleted"].append(str(path))
                _delete(path, dry_run=dry_run, section=section)
                continue
            entries.append((stat.st_atime, path))
            total += stat.st_size
    if total > max_bytes and max_bytes > 0:
        for _atime, path in sorted(entries):
            if total <= max_bytes:
                break
            size = _tree_size(path)
            out["deleted"].append(str(path))
            _delete(path, dry_run=dry_run, section=section)
            total -= size
    return out


def _rotate_log(path: Path, *, dry_run: bool) -> bool:
    max_bytes = _env_int("YANTAI_LOG_MAX_BYTES", 10 * 1024 * 1024, 1024, 1_073_741_824)
    try:
        if path.stat().st_size <= max_bytes:
            return False
    except OSError:
        return False
    if dry_run:
        return True
    try:
        for index in range(4, 0, -1):
            source = path.with_name(path.name + f".{index}")
            if source.is_file():
                source.replace(path.with_name(path.name + f".{index + 1}"))
        path.replace(path.with_name(path.name + ".1"))
        return True
    except OSError:
        return False


def _prune_logs(section: dict, now: datetime, dry_run: bool) -> dict:
    keep = _env_int("YANTAI_KEEP_LOG_FILES", 5, 1, 50)
    ttl = _env_int("YANTAI_LOG_TTL_DAYS", 30, 1, 3650)
    out = {"keep": keep, "ttl_days": ttl, "rotated": [], "deleted": []}
    log_dir = Path(LOG_DIR)
    if not log_dir.is_dir():
        return out
    for path in sorted(log_dir.glob("yantai_nrt_*.log")):
        if _rotate_log(path, dry_run=dry_run):
            out["rotated"].append(path.name)
    for path in sorted(log_dir.glob("yantai_nrt_*.log.*")):
        try:
            index = int(str(path).rsplit(".", 1)[-1])
        except ValueError:
            continue
        if index > keep or _age_days(path, now) > ttl:
            out["deleted"].append(path.name)
            _delete(path, dry_run=dry_run, section=section)
    return out


# --------------------------------------------------------------------- DB
def _prune_warning_db(section: dict, now: datetime, dry_run: bool) -> dict:
    """90 天以上、无人工研判/建案的纯自动 P3 事件先冷备再清理。"""
    out = {"candidates": 0, "deleted": 0, "backup": None, "vacuumed": False}
    try:
        from app import case_store, db, warning_store  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        section["errors"].append(f"数据库模块不可用：{exc}")
        return out
    cutoff = now - timedelta(days=90)
    rows: list[dict] = []
    try:
        with case_store.read_conn() as conn:
            candidates = conn.execute(
                "SELECT event_id, run_id, priority, disposition_status, "
                "updated_at, created_at, snapshot_json FROM warning_events "
                "WHERE priority='P3'").fetchall()
            for row in candidates:
                if str(row["disposition_status"]) != "待复核":
                    continue
                stamp = str(row["updated_at"] or row["created_at"] or "")
                try:
                    when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if when > cutoff:
                    continue
                review = conn.execute(
                    "SELECT 1 FROM warning_reviews WHERE event_id=? LIMIT 1",
                    (row["event_id"],)).fetchone()
                if review:
                    continue
                case = None
                try:
                    case = conn.execute(
                        "SELECT 1 FROM cases WHERE warning_event_id=? LIMIT 1",
                        (row["event_id"],)).fetchone()
                except Exception:  # noqa: BLE001 - 关联列缺失时不能证明“无建案”
                    section["errors"].append(
                        "cases.warning_event_id 列缺失，无法证明无建案；跳过数据库清理")
                    return out
                if case:
                    continue
                rows.append(dict(row))
    except Exception as exc:  # noqa: BLE001
        section["errors"].append(f"数据库清理查询失败：{exc}")
        return out
    out["candidates"] = len(rows)
    if not rows:
        return out
    COLD_BASE.mkdir(parents=True, exist_ok=True)
    backup = COLD_BASE / f"warning_events_{now:%Y%m%dT%H%M%SZ}.json"
    payload = {"generated_at": now.isoformat(timespec="seconds"),
               "cutoff": cutoff.isoformat(timespec="seconds"),
               "events": rows}
    if dry_run:
        out["backup"] = f"(dry-run) {backup}"
        return out
    try:
        backup.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                          encoding="utf-8")
        out["backup"] = str(backup)
    except OSError as exc:
        section["errors"].append(f"冷备写入失败：{exc}")
        return out
    try:
        with case_store.write_conn() as conn:
            conditions = [row["event_id"] for row in rows]
            for start in range(0, len(conditions), 200):
                chunk = conditions[start:start + 200]
                conn.execute(
                    "DELETE FROM warning_events WHERE event_id IN (%s)"
                    % ",".join("?" for _ in chunk), chunk)
            run_ids = {row["run_id"] for row in rows}
            for run_id in run_ids:
                remains = conn.execute(
                    "SELECT 1 FROM warning_events WHERE run_id=? LIMIT 1",
                    (run_id,)).fetchone()
                if not remains:
                    conn.execute("DELETE FROM warning_runs WHERE run_id=?", (run_id,))
        out["deleted"] = len(rows)
        if not db.is_postgres():
            try:
                with case_store.write_conn() as conn:
                    conn.execute("VACUUM")
                out["vacuumed"] = True
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001
        section["errors"].append(f"数据库清理失败：{exc}")
    return out


# ------------------------------------------------------------------- 总入口
def _prune_sync_spool(section: dict, now: datetime, dry_run: bool) -> dict:
    """交付暂存按 ACK 与引用回收；预览模式只列候选。"""
    try:
        from app import yantai_sync
    except Exception as exc:  # noqa: BLE001
        section["errors"].append(f"同步账本不可用：{exc}")
        return {}
    report = yantai_sync.prune_spool(dry_run=True, now=now)
    changed = False
    if not dry_run:
        executed = yantai_sync.prune_spool(dry_run=False, now=now)
        changed = bool(executed.get("deleted"))
        report = executed
    for path in report.get("deleted") or []:
        if changed:
            section["deleted"].append(path)
    return report


def run_all(*, dry_run: bool = True, include_db: bool = True,
            now: datetime | None = None) -> dict:
    moment = now or _now()
    mode = os.environ.get("YANTAI_RETENTION_MODE", "execute") \
        .strip().lower()
    preview = mode == "preview"
    if preview and not dry_run:
        dry_run = True
    sections: dict[str, dict] = {}

    def _run(name: str, func: Callable[[dict], dict]) -> None:
        section = _section()
        try:
            sections[name] = {"result": func(section), **section}
        except Exception as exc:  # noqa: BLE001
            section["errors"].append(str(exc))
            sections[name] = {"result": {}, **section}

    _run("releases", lambda s: _prune_releases(s, moment, dry_run))
    _run("layers", lambda s: _prune_layers(s, moment, dry_run))
    _run("layer_runs", lambda s: _prune_layer_runs(s, moment, dry_run))
    _run("platform_runs", lambda s: _prune_platform_runs(s, moment, dry_run))
    _run("gscloud_heavy", lambda s: _prune_gscloud_heavy(s, moment, dry_run))
    _run("inbox_batches", lambda s: _prune_inbox_batches(s, moment, dry_run))
    _run("river_runs", lambda s: _prune_river_runs(s, moment, dry_run))
    _run("caches", lambda s: _prune_caches(s, moment, dry_run))
    _run("logs", lambda s: _prune_logs(s, moment, dry_run))
    _run("sync_spool", lambda s: _prune_sync_spool(s, moment, dry_run))
    if include_db and os.environ.get(
            "YANTAI_RETENTION_DISABLE_WARNING_DB", "0") not in {"1", "true"}:
        _run("warning_db", lambda s: _prune_warning_db(s, moment, dry_run))

    deleted = sum(len(section.get("deleted") or []) for section in sections.values())
    freed = sum(int(section.get("freed_bytes") or 0) for section in sections.values())
    errors = [f"{name}: {err}" for name, section in sections.items()
              for err in (section.get("errors") or [])]
    summary = {
        "status": "ok",
        "at": moment.isoformat(timespec="seconds"),
        "dry_run": bool(dry_run),
        "preview_mode": preview,
        "deleted_count": deleted,
        "freed_bytes": freed,
        "errors": errors,
        "sections": sections,
    }
    if not dry_run:
        _audit(summary)
    return summary


__all__ = ["run_all", "last_summary", "RETENTION_BASE", "COLD_BASE"]