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
import re
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app import case_store, config, warning_store
from mining_watch import multisource

RELEASE_BASE = config.DATA / "yantai_releases"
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
    return data


def _write_latest(target_run_id: str, *, action: str, detail: dict | None = None) -> dict:
    data = latest()
    for item in data.get("history") or []:
        if item.get("status") == "active":
            item["status"] = "superseded"
    data["active_run_id"] = target_run_id
    data["updated_at"] = now_iso()
    history = list(data.get("history") or [])
    history.append({
        "run_id": target_run_id,
        "action": action,
        "status": "active",
        "at": data["updated_at"],
        **(detail or {}),
    })
    data["history"] = history[-100:]
    _write_json(LATEST_PATH, data)
    return data


def prune_releases(keep: int | None = None, *,
                   ttl_days: int | float | None = None) -> dict:
    """保留最近 N 个发布版本（含 active）；可选按 TTL 清理旧版本。

    - `LATEST.active_run_id` 永不删除；
    - `LATEST.history` 中带 `pinned: true` 的版本永不删除；
    - 删除后把对应历史项标 `pruned: true`，audit 轨迹保留，前端可区分；
    - 删除会解除 slot_snapshot 引用，随后触发一次槽位旧版本回收。
    """
    limit = max(1, int(keep if keep is not None else KEEP_RELEASES))
    with _PRUNE_LOCK:
        latest_doc = latest()
        active = latest_doc.get("active_run_id")
        protected = {str(item.get("run_id")) for item in
                     (latest_doc.get("history") or []) if item.get("pinned")}
        if active:
            protected.add(str(active))
        dirs = [p for p in RELEASE_BASE.iterdir()
                if p.is_dir() and (p / "manifest.json").is_file()] \
            if RELEASE_BASE.is_dir() else []
        dirs.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        kept: list[Path] = [d for d in dirs if d.name in protected]
        now = datetime.now(timezone.utc)
        counted = len([d for d in kept if active and d.name == str(active)])
        for directory in dirs:
            if directory in kept:
                continue
            if counted >= limit:
                continue
            if ttl_days is not None:
                try:
                    age_days = (now - datetime.fromtimestamp(
                        directory.stat().st_mtime, tz=timezone.utc)).total_seconds() / 86400
                except OSError:
                    age_days = 0.0
                if age_days > float(ttl_days) and len(kept) >= 2:
                    continue
            kept.append(directory)
            counted += 1
        deleted: list[str] = []
        errors: list[str] = []
        for directory in dirs:
            if directory in kept:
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
                  "errors": errors, "keep": limit, "active_run_id": active,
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


def gate_check(manifest: dict, candidates: dict, events: dict,
               observations: dict) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    for key in ("run_id", "source_as_of", "scale_offset", "model_version", "limitations"):
        if not manifest.get(key):
            errors.append(f"manifest 缺少 {key}")
    if not isinstance(manifest.get("limitations"), list):
        errors.append("manifest.limitations 必须是列表")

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

    obs_items = (observations or {}).get("items") or []
    for item in obs_items:
        status = item.get("status")
        if status is not None and status not in OBS_STATUS:
            errors.append(f"观测状态非法：{status!r}")
        ratio = item.get("valid_ratio")
        if ratio is not None and (not _finite(ratio) or not 0 <= float(ratio) <= 1):
            errors.append(f"valid_ratio 超出 0–1：{ratio!r}")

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
    manifest_path = directory / "checksums.sha256"
    if not manifest_path.is_file():
        return False, ["缺少 checksums.sha256"]
    errors = []
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            errors.append(f"校验行格式错误：{line[:80]}")
            continue
        digest, name = parts
        path = directory / name
        if not path.is_file():
            errors.append(f"缺少文件 {name}")
            continue
        if _sha256(path) != digest:
            errors.append(f"哈希不匹配 {name}")
    return not errors, errors


def _safe_run_id(run_id: str) -> bool:
    return bool(RUN_ID_RE.fullmatch(str(run_id or "")))


def publish(*, run_id: str, trigger: str, source_as_of: str,
            scenes: list[dict], observations: list[dict],
            candidates: list[dict], events: list[dict], manifest_extra: dict | None = None,
            extra_files: dict[str, Any] | None = None,
            sync_db: bool = True) -> dict:
    """创建不可变版本；门禁失败不移动 LATEST。

    extra_files 在门禁前写入版本目录（如 diff_vs_prev.json），一并计入
    checksums，保证发布包不可变且可复核。
    """
    if not _safe_run_id(run_id):
        raise ValueError(f"非法 run_id：{run_id!r}")
    directory = RELEASE_BASE / run_id
    if directory.exists() and any(directory.iterdir()):
        raise FileExistsError(f"版本目录已存在且非空：{directory}")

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

    eligible = [event for event in events if _sync_eligible(event)]
    eligible.sort(key=_queue_sort_key)
    synced = eligible[:100]

    manifest = {
        "run_id": run_id,
        "product": "yantai_nrt_release",
        "trigger": trigger,
        "source_as_of": source_as_of,
        "created_at": now_iso(),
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

    directory.mkdir(parents=True, exist_ok=True)
    _write_json(directory / "manifest.json", manifest)
    _write_json(directory / "observations_delta.json", observations_doc)
    _write_json(directory / "candidates.geojson", candidates_doc)
    _write_json(directory / "events_snapshot.json", events_doc)
    for name, value in (extra_files or {}).items():
        safe = str(name).replace("\\", "/")
        if not safe or ".." in safe.split("/") or safe.startswith("/"):
            raise ValueError(f"非法附加文件名：{name!r}")
        if safe in {"checksums.sha256", "manifest.json", "gate_report.json"}:
            raise ValueError(f"附加文件不得覆盖保留文件：{name!r}")
        _write_json(directory / safe, value)

    gate = gate_check(manifest, candidates_doc, events_doc, observations_doc)
    _write_json(directory / "gate_report.json", gate)
    if not gate["ok"]:
        manifest["status"] = "gate_failed"
        _write_json(directory / "manifest.json", manifest)
        return {"ok": False, "run_id": run_id, "directory": str(directory),
                "gate": gate, "errors": gate["errors"], "latency": "LATEST 未移动"}

    manifest["status"] = "published"
    _write_json(directory / "manifest.json", manifest)
    checks = write_checksums(directory)

    if sync_db:
        warning_store.sync_events(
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
        )
    latest_doc = _write_latest(run_id, action="publish", detail={
        "trigger": trigger,
        "source_as_of": source_as_of,
        "scene_count": len(scenes),
        "event_count": len(events),
    })
    pruned = prune_releases()
    return {
        "ok": True,
        "run_id": run_id,
        "directory": str(directory),
        "gate": gate,
        "checksums": checks,
        "synced_events": len(synced),
        "latest": latest_doc,
        "pruned": pruned,
    }


def list_releases(limit: int = 50) -> list[dict]:
    limit = max(1, min(int(limit or 50), 200))
    items = []
    if RELEASE_BASE.is_dir():
        for directory in sorted((p for p in RELEASE_BASE.iterdir() if p.is_dir()),
                                reverse=True):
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
    for item in items:
        item["active"] = item["run_id"] == active
    return items


def get_release(run_id: str) -> dict:
    if not _safe_run_id(run_id):
        raise ValueError("非法 run_id")
    directory = RELEASE_BASE / run_id
    if not directory.is_dir():
        raise LookupError(f"版本不存在：{run_id}")
    manifest = _read_json(directory / "manifest.json", {})
    if not manifest:
        raise LookupError(f"版本 manifest 缺失：{run_id}")
    ok, errors = verify_checksums(directory)
    return {
        "manifest": manifest,
        "checksums_ok": ok,
        "checksum_errors": errors,
        "observations": _read_json(directory / "observations_delta.json", {}),
        "candidates": _read_json(directory / "candidates.geojson", {}),
        "events": _read_json(directory / "events_snapshot.json", {}),
        "gate": _read_json(directory / "gate_report.json", {}),
        "active": latest().get("active_run_id") == run_id,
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
    directory = RELEASE_BASE / target_run_id
    if not directory.is_dir():
        raise LookupError(f"版本不存在：{target_run_id}")
    ok, errors = verify_checksums(directory)
    if not ok:
        raise ValueError("目标版本校验失败：" + "；".join(errors[:5]))
    manifest = _read_json(directory / "manifest.json", {})
    restored = None
    snapshot = manifest.get("slot_snapshot")
    if isinstance(snapshot, dict) and snapshot:
        from app import yantai_layers

        restored = yantai_layers.restore_snapshot(snapshot)
    data = _write_latest(target_run_id, action="rollback", detail={
        "by": (actor or {}).get("username") or "system",
        "restored_slots": (restored or {}).get("restored") or [],
        "deactivated_slots": (restored or {}).get("deactivated") or [],
    })
    _audit(actor, "rollback_yantai_release", target_run_id, {
        "checksums_ok": True,
        "restored_slots": (restored or {}).get("restored") or [],
        "deactivated_slots": (restored or {}).get("deactivated") or [],
        "previous_active": data.get("history", [{}])[-2].get("run_id")
        if len(data.get("history") or []) >= 2 else None,
    })
    data["pruned"] = prune_releases()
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
        entry["available"] = (RELEASE_BASE / str(item.get("run_id") or "")).is_dir()
        history.append(entry)
    return {
        "active_run_id": active,
        "updated_at": data.get("updated_at"),
        "active_manifest": manifest,
        "history": history,
        "releases": list_releases(20),
        "release_base": str(RELEASE_BASE),
        "disclaimer": "版本切换只改变展示与分析快照；不自动派单、不自动立案。",
    }