"""C02 资料更正影响：可复算的依赖索引、修订校验、支撑比较与最小增量存储。

设计约束（对应实施方案 C02）：
- 只做确定性计算，不调用模型、不写业务库、不创建待办或签收；
- 业务版本（from_version/to_version）与 OBS 对象版本（object_version）分列，不互换；
- 历史缺映射记 unknown，不按同名或同位置硬连；
- 无有效掩膜时返回 insufficient_mask，不凭外包框判定“无影响”；
- 提醒按 (change_id, fact_id, event_id, plan_version) 幂等，重复投递不重复计数。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping

STATUS_OK = "ok"
STATUS_DUPLICATE = "duplicate_ignored"
STATUS_WAIT = "wait_predecessor"
STATUS_CONFLICT = "version_conflict"
STATUS_INSUFFICIENT = "insufficient_mask"
STATUS_RECONCILED = "reconciled"

SUPPORT_CHANGED = "support_changed"
SUPPORT_LOST = "support_lost"
SUPPORT_REUSABLE = "reusable"
SUPPORT_UNDETERMINED = "undetermined"
SUPPORT_RECOMPUTE = "recompute_candidate"
SUPPORT_UNRELATED = "unrelated"
SUPPORT_BLOCKED = "blocked"

# 逐事实决策的可能动作；后端只发枚举，界面不能自行扩展。
DECISION_ACTIONS = {
    SUPPORT_LOST: ["request_review", "hold"],
    SUPPORT_CHANGED: ["request_review", "hold"],
    SUPPORT_UNDETERMINED: ["request_material", "hold"],
    SUPPORT_RECOMPUTE: ["recompute_candidate", "hold"],
    SUPPORT_REUSABLE: ["reuse"],
    SUPPORT_UNRELATED: [],
    SUPPORT_BLOCKED: ["view_source", "reselect"],
}

REASON_TEXT = {
    "all_support_removed": "原依据引用的有效格已全部失效",
    "part_support_removed": "原依据部分支撑格失效",
    "valid_mask_unknown": "更正掩膜未知，不能判定是否相交",
    "mapping_incomplete": "引用索引不完整，无法确认依赖关系",
    "asset_not_referenced": "原建议未引用该影像",
    "no_intersection": "本次撤销格与原引用不相交",
    "prior_support_already_invalid": "引用格在本次更正前已失效",
    "added_valid_intersect": "新增有效格涉及原分析范围",
    "change_not_found": "更正记录不存在或无权读取",
    "change_not_available": "更正资料尚未到可用日期",
    "region_mismatch": "更正地区与所选范围不一致",
    "cross_batch": "更正索引批次与所选批次不一致",
    "version_chain_broken": "更正版本链未衔接",
    "scope_incomplete": "引用索引缺失，无法重建当时的依赖",
    "withdraw_whole_scene": "整景撤回",
}


REASON_CLASSES = ("quality_mask", "valid_area", "cloud_free", "registration",
                  "radiometry", "unknown")

_REQUIRED = ("source", "region", "asset", "from_version", "to_version",
             "change_id", "effective_at", "available_at", "reason")

MATERIAL_MODE_ENV = "POLICE_MATERIAL_MODE"
MATERIAL_SOURCE_WHITELIST_ENV = "POLICE_MATERIAL_SOURCE_WHITELIST"


def material_mode() -> str:
    """demo（隔离演练）或 real（真实业务数据源）。

    显式 POLICE_MATERIAL_MODE 优先；未设置时，POLICE_DEMO_MODE=0 的生产配置
    视为 real，避免生产默认读取夹具存储。
    """
    raw = (os.getenv(MATERIAL_MODE_ENV) or "").strip().lower()
    if raw:
        return "real" if raw in ("real", "production", "prod") else "demo"
    demo = (os.getenv("POLICE_DEMO_MODE") or "1").strip().lower()
    return "real" if demo in ("0", "false", "no", "off") else "demo"


def source_whitelist() -> set[str]:
    """真实模式允许的更正来源；未配置时为空集，表示拒绝自动接纳。"""
    raw = (os.getenv(MATERIAL_SOURCE_WHITELIST_ENV) or "").strip()
    return {item.strip() for item in raw.split(",") if item.strip()}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical_digest(payload: Mapping) -> str:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_time(value: str | None) -> tuple[datetime | None, str | None]:
    raw = str(value or "").strip()
    if not raw:
        return None, "missing_time"
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None, "bad_time"
    if parsed.tzinfo is None:
        return None, "timezone_missing"
    return parsed, None


def build_impact_index(snapshot: Mapping) -> dict:
    """只索引有可追溯依据的 资料(资产+版本) → 事实 → 事件/批次 → 卡/gap/计划。

    缺失 fact_id 的事件记为 unknown，不建立猜测性依赖。
    """
    batch = str(snapshot.get("business_run_id") or snapshot.get("batch") or "")
    as_of = snapshot.get("as_of")
    snapshot_region = str(snapshot.get("region") or "")
    index: dict[str, dict] = {}
    unknown: list[dict] = []
    mapped: dict[str, dict] = {}
    for event in snapshot.get("events") or []:
        event_id = str(event.get("event_id") or event.get("id") or "")
        fact_id = str(event.get("fact_id") or "")
        asset = str(event.get("asset") or "")
        cells = sorted({str(cell) for cell in (event.get("cells") or [])})
        version = int(event.get("version") or 1)
        if not (event_id and fact_id and asset and cells):
            unknown.append({"event_id": event_id or None, "reason": "mapping_incomplete"})
            continue
        region = str(event.get("region") or snapshot_region)
        key = f"{region}|{asset}@{version}"
        entry = index.setdefault(key, {"region": region, "asset": asset,
                                       "version": version,
                                       "business_run_id": batch, "as_of": as_of,
                                       "facts": []})
        entry["facts"].append({
            "fact_id": fact_id,
            "event_id": event_id,
            "cells": cells,
            "card_id": event.get("card_id"),
            "gap_id": event.get("gap_id"),
            "plan_id": event.get("plan_id"),
            "plan_version": event.get("plan_version") or 1,
            "window": event.get("window"),
            "valid_area_ref": event.get("valid_area_ref") or f"{asset}@{version}",
        })
        entry_for_event = mapped.setdefault(event_id, {"event_id": event_id,
                                                      "assets": [], "fact_ids": []})
        if asset not in entry_for_event["assets"]:
            entry_for_event["assets"].append(asset)
        entry_for_event["fact_ids"].append(fact_id)
    for entry in index.values():
        entry["facts"].sort(key=lambda item: (item["event_id"], item["fact_id"]))
        entry["digest"] = canonical_digest(entry["facts"])
    return {"business_run_id": batch, "as_of": as_of,
            "assets": index, "unknown": unknown,
            "mapped_events": [mapped[key] for key in sorted(mapped)]}


def validate_revision(raw: Mapping) -> tuple[dict | None, list[dict]]:
    """规范化修订并返回问题列表；有问题时不进入自动接纳。"""
    problems: list[dict] = []
    data = dict(raw or {})
    for field in _REQUIRED:
        if data.get(field) in (None, ""):
            problems.append({"code": "missing_field", "field": field})
    effective, err = _parse_time(data.get("effective_at"))
    if err:
        problems.append({"code": err, "field": "effective_at"})
    available, err2 = _parse_time(data.get("available_at"))
    if err2:
        problems.append({"code": err2, "field": "available_at"})
    try:
        from_version = int(data.get("from_version"))
        to_version = int(data.get("to_version"))
    except (TypeError, ValueError):
        from_version = to_version = -1
        problems.append({"code": "bad_version", "field": "from_version/to_version"})
    if from_version >= 0 and to_version >= 0 and to_version <= from_version:
        problems.append({"code": "bad_direction", "field": "to_version"})
    reason = str(data.get("reason") or "")
    if reason and reason not in REASON_CLASSES:
        problems.append({"code": "unknown_reason", "field": "reason"})
    if effective and available and available < effective:
        problems.append({"code": "available_before_effective", "field": "available_at"})
    remove_valid = data.get("remove_valid")
    withdraw = bool(data.get("withdraw"))
    if remove_valid is None and not withdraw:
        problems.append({"code": "insufficient_mask", "field": "remove_valid"})
    if remove_valid is not None and not isinstance(remove_valid, list):
        problems.append({"code": "bad_mask", "field": "remove_valid"})
    revision = {
        "change_id": str(data.get("change_id") or ""),
        "source": str(data.get("source") or ""),
        "region": str(data.get("region") or ""),
        "asset": str(data.get("asset") or ""),
        "from_version": from_version,
        "to_version": to_version,
        "effective_at": str(data.get("effective_at") or ""),
        "available_at": str(data.get("available_at") or ""),
        "reason": reason or "unknown",
        "withdraw": withdraw,
        "mask_known": remove_valid is not None or withdraw,
        "remove_valid": sorted({str(cell) for cell in (remove_valid or [])}),
        "add_valid": sorted({str(cell) for cell in (data.get("add_valid") or [])}),
        "mask_ref": data.get("mask_ref"),
        "object_key": data.get("object_key"),
        "object_version": data.get("object_version"),
        "content_sha256": data.get("content_sha256"),
    }
    revision["payload_digest"] = canonical_digest({
        key: value for key, value in revision.items() if key != "content_sha256"})
    if revision["content_sha256"] and revision["content_sha256"] != revision["payload_digest"]:
        problems.append({"code": "content_digest_mismatch", "field": "content_sha256"})
    return revision, problems


def _grid_prefixes(cells: Iterable[str]) -> set[str]:
    """像元键的格网前缀（如 g10:col,row 取 g10）；无前缀返回空集。"""
    prefixes = set()
    for cell in cells or []:
        text = str(cell)
        if ":" in text:
            prefixes.add(text.split(":", 1)[0])
    return prefixes


def compare_support(index: Mapping, revision: Mapping, *,
                    known_versions: Iterable[int] | None = None) -> dict:
    """对依赖该资产/版本的每个事实比较支撑像元与本次撤销有效区的交集。

    known_versions 为该资产的实际版本链；提供时只比较链上版本，避免把
    另一分支的同资产记录误算成本次更正的依据。空依据、跨格网、未知旧版本
    一律待核，不落到“可沿用”。
    """
    asset = revision.get("asset")
    from_version = int(revision.get("from_version") or 0)
    region = str(revision.get("region") or "")
    lineage = {int(item) for item in (known_versions or [])}
    lineage_unknown = bool(lineage) and from_version not in lineage
    entries = [entry for entry in (index.get("assets") or {}).values()
               if entry.get("asset") == asset
               and int(entry.get("version") or 0) <= from_version
               and (not lineage or int(entry.get("version") or 0) in lineage)
               and (not region or not entry.get("region") or entry.get("region") == region)]
    if not entries:
        return {"asset": asset, "from_version": from_version, "facts": [],
                "note": "index_missing"}
    removed = set(revision.get("remove_valid") or [])
    withdrawn = bool(revision.get("withdraw"))
    undetermined = (not withdrawn) and not revision.get("mask_known", revision.get("remove_valid") is not None)
    added = set(revision.get("add_valid") or [])
    value_changed = bool(revision.get("value_changed") or revision.get("content_fields"))
    removed_grids = _grid_prefixes(removed)
    facts = []
    seen: set[tuple[str, str, str]] = set()
    dependents: list[dict] = []
    for entry in sorted(entries, key=lambda item: int(item.get("version") or 0)):
        for fact in entry.get("facts") or []:
            # 同名事实在不同事件/资产下必须分开；只用 fact_id 会让它们互相覆盖。
            key = (str(fact.get("event_id")), str(fact.get("fact_id")),
                   str(entry.get("asset")))
            if key in seen:
                continue
            seen.add(key)
            dependents.append({**fact, "referenced_version": entry.get("version")})
    for fact in dependents:
        used = set(fact.get("cells") or [])
        hit = used & removed
        missing: list[str] = []
        used_grids = _grid_prefixes(used)
        grid_mismatch = bool(used_grids and removed_grids and not (used_grids & removed_grids))
        if lineage_unknown:
            status, missing = SUPPORT_UNDETERMINED, ["version_lineage"]
        elif not used:
            status, missing = SUPPORT_UNDETERMINED, ["used_cells"]
        elif grid_mismatch:
            status, missing = SUPPORT_UNDETERMINED, ["grid_mismatch"]
        elif undetermined:
            status, missing = SUPPORT_UNDETERMINED, ["valid_mask"]
        elif withdrawn or used <= removed:
            status = SUPPORT_LOST
        elif hit:
            status = SUPPORT_CHANGED
        elif used & added:
            status = SUPPORT_RECOMPUTE
        elif value_changed:
            status = SUPPORT_RECOMPUTE
        else:
            status = SUPPORT_REUSABLE
        facts.append({
            "fact_id": fact.get("fact_id"),
            "event_id": fact.get("event_id"),
            "card_id": fact.get("card_id"),
            "gap_id": fact.get("gap_id"),
            "plan_id": fact.get("plan_id"),
            "plan_version": fact.get("plan_version"),
            "referenced_version": fact.get("referenced_version"),
            "support_status": status,
            "used_cells": sorted(used),
            "used_count": len(used),
            "affected_cells": sorted(hit),
            "affected_count": len(hit),
            "remaining_count": len(used - removed),
            "added_cells": sorted(used & added),
            "requires_review": status in (SUPPORT_CHANGED, SUPPORT_LOST),
            "missing": missing,
        })
    return {"asset": asset, "from_version": from_version,
            "to_version": int(revision.get("to_version") or 0),
            "change_id": revision.get("change_id"),
            "lineage_versions": sorted(lineage) if lineage else None,
            "lineage_unknown": lineage_unknown,
            "facts": facts}


def _alert_key(change_id: str, fact: Mapping) -> str:
    return "|".join([str(change_id), str(fact.get("fact_id")),
                     str(fact.get("event_id")),
                     str(fact.get("plan_version") or 1)])


class _FileLock:
    """跨进程互斥：独占创建锁文件；持锁超过 stale 秒视为残留并接管。

    只保护“读取-修改-写回”临界区；单次原子替换不能证明过程互斥，
    因此 ingest 在锁内重新加载、应用并保存。
    """

    def __init__(self, target: Path, *, timeout: float = 10.0, stale: float = 30.0):
        self.path = target.with_suffix(target.suffix + ".lock")
        self.timeout = timeout
        self.stale = stale
        self.fd: int | None = None

    def __enter__(self):
        import time

        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self.fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, f"{os.getpid()}".encode())
                return self
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                except OSError:
                    age = 0
                if age > self.stale:
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"获取材料库写锁超时：{self.path}")
                time.sleep(0.005)

    def __exit__(self, *exc):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        try:
            self.path.unlink()
        except OSError:
            pass
        return False


class ImpactStore:
    """最小增量存储：JSON 快照 + 原子替换；事务内更新收件状态、待审记录与检查点。

    生产可换 PostgreSQL 表，但字段与判重语义保持一致。多实例并发写入时
    通过文件锁串行化，并在锁内重新加载，避免丢更新。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.state = self._load()
        self._mtime = self._current_mtime()

    def _current_mtime(self) -> float:
        try:
            return self.path.stat().st_mtime
        except OSError:
            return 0.0

    def refresh(self) -> None:
        """文件被其他实例更新后重新加载；只用于只读查询前的一致视图。"""
        mtime = self._current_mtime()
        if mtime and mtime != self._mtime:
            self.state = self._load()
            self._mtime = mtime

    # ---------- 持久化 ----------
    def _load(self) -> dict:
        if not self.path.exists():
            return self._empty()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 损坏时保留上个可信状态
            return self._empty()
        base = self._empty()
        base.update({key: data.get(key, base[key]) for key in base})
        return base

    @staticmethod
    def _empty() -> dict:
        return {"schema": "material-impact-store-v1", "revisions": {},
                "assets": {}, "alerts": {}, "pending": {}, "checkpoint": {"processed": []}}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix="impact-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.state, handle, ensure_ascii=False, indent=2)
            os.replace(temp, self.path)
            self._mtime = self._current_mtime()
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    # ---------- 资产状态 ----------
    @staticmethod
    def _asset_key(region: str, asset: str) -> str:
        """区域与资产组合键：同名资产在不同区域互不影响。"""
        return f"{region or ''}|{asset}"

    def _asset(self, region: str, asset: str) -> dict:
        return self.state["assets"].setdefault(
            self._asset_key(region, asset),
            {"version": 1, "valid_cells": None, "history": [],
             "content_by_version": {}})

    def _valid_cells(self, region: str, asset: str, version: int) -> set | None:
        record = self._asset(region, asset)
        if record.get("valid_cells") is not None and record.get("version") == version:
            return set(record["valid_cells"])
        known = record.get("content_by_version") or {}
        entry = known.get(str(version))
        if entry and entry.get("valid_cells") is not None:
            return set(entry["valid_cells"])
        return None

    # ---------- 收件 ----------
    def ingest(self, raw: Mapping, *, index: Mapping | None = None) -> dict:
        """接收一条修订；锁内重新加载-应用-保存，跨实例不丢更新。"""
        with _FileLock(self.path):
            self.state = self._load()
            self._mtime = self._current_mtime()
            return self._ingest_locked(raw, index=index)

    def _ingest_locked(self, raw: Mapping, *, index: Mapping | None = None) -> dict:
        """接收一条修订；返回 {change_id, status, facts, problems}。"""
        revision, problems = validate_revision(raw)
        if material_mode() == "real":
            allowed = source_whitelist()
            if not allowed:
                problems.append({"code": "source_whitelist_missing", "field": "source"})
            elif revision["source"] not in allowed:
                problems.append({"code": "source_not_allowed", "field": "source"})
        change_id = revision["change_id"]
        if change_id in self.state["revisions"]:
            stored = self.state["revisions"][change_id]
            if stored.get("payload_digest") == revision.get("payload_digest"):
                return {"change_id": change_id, "status": STATUS_DUPLICATE,
                        "facts": [], "problems": stored.get("problems") or []}
            # 同一 change_id 不同内容：隔离，保留上个可信状态。
            return {"change_id": change_id, "status": STATUS_CONFLICT,
                    "facts": [], "problems": [{"code": "change_id_conflict"}]}
        blocking = [item for item in problems
                    if item["code"] in ("missing_field", "bad_time", "timezone_missing",
                                        "bad_direction", "available_before_effective",
                                        "change_id_conflict", "content_digest_mismatch",
                                        "source_whitelist_missing", "source_not_allowed")]
        if blocking:
            self.state["revisions"][change_id] = {
                **revision, "status": "quarantined", "problems": problems,
                "ingested_at": _now()}
            self.state["pending"].pop(change_id, None)
            self.save()
            return {"change_id": change_id, "status": "quarantined",
                    "facts": [], "problems": problems}

        asset = revision["asset"]
        region = revision.get("region") or ""
        record = self._asset(region, asset)
        current = int(record.get("version") or 1)
        target_exists = str(revision["to_version"]) in (record.get("content_by_version") or {})
        if revision["to_version"] <= current or target_exists:
            existing = (record.get("content_by_version") or {}).get(
                str(revision["to_version"])) or {}
            if existing.get("payload_digest") == revision["payload_digest"]:
                self.state["revisions"][change_id] = {
                    **revision, "status": STATUS_DUPLICATE, "problems": problems,
                    "ingested_at": _now()}
                self.save()
                return {"change_id": change_id, "status": STATUS_DUPLICATE,
                        "facts": [], "problems": problems}
            self.state["revisions"][change_id] = {
                **revision, "status": STATUS_CONFLICT, "problems": problems,
                "ingested_at": _now()}
            self.state["pending"].pop(change_id, None)
            self.save()
            return {"change_id": change_id, "status": STATUS_CONFLICT,
                    "facts": [], "problems": problems}
        if revision["from_version"] != current or revision["to_version"] != current + 1:
            self.state["revisions"][change_id] = {
                **revision, "status": STATUS_WAIT, "problems": problems,
                "ingested_at": _now()}
            self.state["pending"][change_id] = {
                "waiting_for": current + 1,
                "from_version": revision["from_version"],
                "to_version": revision["to_version"]}
            self.save()
            return {"change_id": change_id, "status": STATUS_WAIT,
                    "facts": [], "problems": problems}

        result = self._apply(revision, index)
        later = self._drain(region, asset, index)
        return {**result, "reconciled": later}

    def _apply(self, revision: Mapping, index: Mapping | None) -> dict:
        asset = revision["asset"]
        region = revision.get("region") or ""
        record = self._asset(region, asset)
        version = int(revision["to_version"])
        previous = self._valid_cells(region, asset, int(revision["from_version"]))
        if revision.get("withdraw"):
            valid = set()
        elif previous is not None:
            valid = set(previous) - set(revision.get("remove_valid") or [])
            valid |= set(revision.get("add_valid") or [])
        else:
            valid = None
        record["version"] = version
        record["valid_cells"] = sorted(valid) if valid is not None else None
        record.setdefault("history", []).append({
            "version": version, "change_id": revision["change_id"],
            "content_digest": revision["payload_digest"], "at": _now()})
        record.setdefault("content_by_version", {})[str(version)] = {
            "payload_digest": revision["payload_digest"],
            "valid_cells": sorted(valid) if valid is not None else None,
            "change_id": revision["change_id"],
        }
        facts: list[dict] = []
        status = STATUS_OK
        snapshot = None
        if index:
            known_versions = {1}
            known_versions |= {int(key) for key in (record.get("content_by_version") or {})
                               if str(key).isdigit()}
            compared = compare_support(index, revision, known_versions=known_versions)
            snapshot = {
                "schema": "impact-snapshot-v1",
                "index_digest": canonical_digest(index.get("assets") or {}),
                "business_run_id": index.get("business_run_id"),
                "as_of": index.get("as_of"),
                "asset": asset,
                "from_version": int(revision["from_version"]),
                "to_version": version,
                "facts": compared.get("facts") or [],
                "lineage_versions": compared.get("lineage_versions"),
                "lineage_unknown": compared.get("lineage_unknown"),
                "mapped_events": list(index.get("mapped_events") or []),
                "unknown": list(index.get("unknown") or []),
                "captured_at": _now(),
            }
            for fact in compared.get("facts") or []:
                if fact["requires_review"]:
                    key = _alert_key(revision["change_id"], fact)
                    if key not in self.state["alerts"]:
                        self.state["alerts"][key] = {
                            **fact, "change_id": revision["change_id"],
                            "available_at": revision.get("available_at"),
                            "from_version": revision.get("from_version"),
                            "first_seen": _now(), "object_version": revision.get("object_version")}
                    facts.append(fact)
                elif fact["support_status"] == SUPPORT_UNDETERMINED:
                    status = STATUS_INSUFFICIENT
        if not revision.get("mask_known", revision.get("remove_valid") is not None):
            status = STATUS_INSUFFICIENT
        self.state["revisions"][revision["change_id"]] = {
            **revision, "status": status if status != STATUS_INSUFFICIENT else "accepted",
            "accepted": status != STATUS_INSUFFICIENT, "problems": [],
            "snapshot": snapshot,
            "ingested_at": _now()}
        self.state["pending"].pop(revision["change_id"], None)
        self.state["checkpoint"]["processed"].append(revision["change_id"])
        self.save()
        return {"change_id": revision["change_id"], "status": status, "facts": facts}

    def _drain(self, region: str, asset: str, index: Mapping | None) -> list[dict]:
        """父版本补齐后按版本顺序重放；只处理可衔接的队首。"""
        applied: list[dict] = []
        while True:
            record = self._asset(region, asset)
            current = int(record.get("version") or 1)
            candidates = [
                (int(item.get("to_version") or 0), change_id)
                for change_id, item in self.state["pending"].items()
                if (self.state["revisions"].get(change_id) or {}).get("asset") == asset
                and (self.state["revisions"].get(change_id) or {}).get("region", "") == region
                and int(item.get("from_version") or 0) == current
                and int(item.get("to_version") or 0) == current + 1
            ]
            if not candidates:
                break
            _, change_id = sorted(candidates)[0]
            revision = self.state["revisions"][change_id]
            applied.append(self._apply(revision, index))
        return applied

    # ---------- 查询 ----------
    def list_revisions(self, *, region: str | None = None, asset: str | None = None,
                       business_run_id: str | None = None,
                       as_of: str | None = None, limit: int = 50) -> dict:
        self.refresh()
        items = []
        for revision in self.state["revisions"].values():
            if region and revision.get("region") != region:
                continue
            if asset and revision.get("asset") != asset:
                continue
            if as_of and str(revision.get("available_at") or "") > as_of:
                continue
            items.append({
                "change_id": revision.get("change_id"),
                "asset": revision.get("asset"),
                "region": revision.get("region"),
                "from_version": revision.get("from_version"),
                "to_version": revision.get("to_version"),
                "effective_at": revision.get("effective_at"),
                "available_at": revision.get("available_at"),
                "reason": revision.get("reason"),
                "status": revision.get("status"),
                "withdraw": bool(revision.get("withdraw")),
                "pending_review": revision.get("status") in (STATUS_WAIT, STATUS_CONFLICT),
            })
        items.sort(key=lambda item: (str(item.get("available_at") or ""),
                                     str(item.get("change_id") or "")))
        return {"total": len(items), "items": items[:max(1, int(limit or 50))],
                "business_run_id": business_run_id}

    def valid_cells_at(self, region: str, asset: str, version: int) -> set | None:
        """某地区/资产在指定版本的有效格；未知时返回 None，不当作空集。"""
        self.refresh()
        return self._valid_cells(region, asset, int(version))

    def prior_pending(self, *, event_id: str, change_id: str,
                      before: str | None = None,
                      from_version: int | None = None) -> bool:
        """同一事件在更早的更正下仍有未处理的复核提醒。"""
        target = str(event_id)
        for key, alert in self.state["alerts"].items():
            if str(alert.get("event_id")) != target or \
                    str(alert.get("change_id")) == str(change_id):
                continue
            if before is not None:
                alert_at = str(alert.get("available_at") or "")
                if alert_at > before:
                    continue
                if alert_at == before and from_version is not None and \
                        int(alert.get("from_version") or 0) >= int(from_version):
                    continue
            return True
        return False

    def impact(self, change_id: str, *, visible_events: Iterable[str] | None = None) -> dict:
        self.refresh()
        revision = self.state["revisions"].get(change_id)
        if not revision:
            return {"change_id": change_id, "found": False, "items": []}
        visible = None if visible_events is None else {str(i) for i in visible_events}
        items = [dict(alert) for key, alert in self.state["alerts"].items()
                 if alert.get("change_id") == change_id]
        if visible is not None:
            items = [item for item in items if str(item.get("event_id")) in visible]
        items.sort(key=lambda item: (str(item.get("event_id")), str(item.get("fact_id"))))
        return {
            "change_id": change_id,
            "found": True,
            "asset": revision.get("asset"),
            "region": revision.get("region"),
            "from_version": revision.get("from_version"),
            "to_version": revision.get("to_version"),
            "status": revision.get("status"),
            "items": items,
            "review_event_ids": sorted({str(item.get("event_id")) for item in items}),
        }

    def snapshot(self) -> dict:
        self.refresh()
        return json.loads(json.dumps(self.state, ensure_ascii=False))


def _decision(status: str, *, event_id: str, reason_code: str,
              fact_id: str | None = None, used_count: int = 0,
              affected_count: int = 0, remaining_count: int = 0,
              card_id: str | None = None, gap_id: str | None = None,
              plan_id: str | None = None, prior_pending: bool = False,
              missing: list | None = None, extra: Mapping | None = None) -> dict:
    payload = {
        "event_id": event_id,
        "fact_ids": [fact_id] if fact_id else [],
        "assessment": status,
        "reason_code": reason_code,
        "reason": REASON_TEXT.get(reason_code, reason_code),
        "used_count": int(used_count or 0),
        "affected_count": int(affected_count or 0),
        "remaining_count": int(remaining_count or 0),
        "card_id": card_id,
        "gap_id": gap_id,
        "plan_id": plan_id,
        "prior_pending": bool(prior_pending),
        "missing": list(missing or []),
        "allowed_actions": list(DECISION_ACTIONS.get(status, [])),
    }
    if extra:
        payload.update({key: value for key, value in extra.items() if key not in payload})
    return payload


def _fact_decision(status: str, *, fact: Mapping, reason_code: str,
                   affected: int, remaining: int, prior_pending: bool,
                   missing: list | None = None) -> dict:
    return _decision(status, event_id=str(fact.get("event_id")),
                     fact_id=str(fact.get("fact_id")), reason_code=reason_code,
                     used_count=int(fact.get("used_count") or len(fact.get("used_cells") or [])),
                     affected_count=affected, remaining_count=remaining,
                     card_id=fact.get("card_id"), gap_id=fact.get("gap_id"),
                     plan_id=fact.get("plan_id"), prior_pending=prior_pending,
                     missing=missing, extra={"plan_version": fact.get("plan_version"),
                                             "used_cells": list(fact.get("used_cells") or [])})


def explain_revision(*, store: "ImpactStore", change_id: str,
                     region: str | None, business_run_id: str | None,
                     event_ids: Iterable[str], as_of: str | None = None,
                     index: Mapping | None = None) -> dict:
    """T01 共享只读：逐事实说明“本次更正是否改变了原依据”。

    - 只用更正受理时保存的引用快照；历史记录缺快照时输出未知，不反推“可沿用”。
    - 只有“引用清单完整且明确未依赖该资产”才给 unrelated；掩膜未知一律待补。
    - 返回 decisions（按事件聚合）与 coverage，旧 items 由调用方另行保留。
    """
    store.refresh()
    selected = [str(item) for item in (event_ids or []) if str(item).strip()]
    cutoff = str(as_of or _now())
    revision = store.state["revisions"].get(str(change_id))

    def blocked(reason: str) -> dict:
        decisions = [_decision(SUPPORT_BLOCKED, event_id=event, reason_code=reason,
                               missing=["change"] if reason != "change_not_available"
                               else ["available_material"])
                     for event in selected]
        return {
            "schema": "revision-explanation-v1",
            "change_id": change_id,
            "status": SUPPORT_BLOCKED,
            "reason_code": reason,
            "reason": REASON_TEXT.get(reason, reason),
            "region": region,
            "business_run_id": business_run_id,
            "as_of": cutoff,
            "decisions": decisions,
            "coverage": {"coverage_complete": False, "assessed_count": 0,
                         "unknown_count": len(selected), "total": len(decisions),
                         "paginated": False, "note": "未完成判断，不能宣称其余对象可沿用。"},
            "snapshot_digest": None,
            "read_only": True,
        }

    if not revision:
        return blocked("change_not_found")
    if region and revision.get("region") and str(revision["region"]) != str(region):
        return blocked("region_mismatch")
    if str(revision.get("available_at") or "") > cutoff:
        return blocked("change_not_available")
    if revision.get("status") in (STATUS_WAIT, STATUS_CONFLICT):
        return blocked("version_chain_broken")

    snapshot = revision.get("snapshot")
    if index and not snapshot:
        # 仅限“重建演示数据”时显式传入；正常路径不重建历史，避免事后补图。
        compared = compare_support(index, revision)
        snapshot = {
            "schema": "impact-snapshot-v1",
            "index_digest": canonical_digest(index.get("assets") or {}),
            "business_run_id": index.get("business_run_id"),
            "as_of": index.get("as_of"),
            "asset": revision.get("asset"),
            "from_version": int(revision.get("from_version") or 0),
            "to_version": int(revision.get("to_version") or 0),
            "facts": compared.get("facts") or [],
            "mapped_events": list(index.get("mapped_events") or []),
            "unknown": list(index.get("unknown") or []),
            "captured_at": None,
            "rebuilt_from_index": True,
        }
    if not snapshot:
        decisions = [_decision(SUPPORT_UNDETERMINED, event_id=event,
                               reason_code="scope_incomplete", missing=["citation_index"])
                     for event in selected]
        return {
            "schema": "revision-explanation-v1",
            "change_id": change_id,
            "status": SUPPORT_UNDETERMINED,
            "reason_code": "scope_incomplete",
            "reason": REASON_TEXT["scope_incomplete"],
            "region": region,
            "business_run_id": business_run_id,
            "as_of": cutoff,
            "decisions": decisions,
            "coverage": {"coverage_complete": False, "assessed_count": 0,
                         "unknown_count": len(selected), "total": len(decisions),
                         "paginated": False,
                         "note": "历史更正没有当时的引用快照；不得反推可沿用。"},
            "snapshot_digest": None,
            "read_only": True,
        }

    if business_run_id and snapshot.get("business_run_id") and \
            str(snapshot["business_run_id"]) != str(business_run_id):
        return blocked("cross_batch")

    asset = str(snapshot.get("asset") or revision.get("asset"))
    from_version = int(snapshot.get("from_version") or revision.get("from_version") or 0)
    removed = set(revision.get("remove_valid") or [])
    added = set(revision.get("add_valid") or [])
    withdrawn = bool(revision.get("withdraw"))
    mask_known = bool(revision.get("mask_known", revision.get("remove_valid") is not None))
    valid_from = store.valid_cells_at(str(revision.get("region") or ""), asset, from_version)

    mapped = {str(item.get("event_id")): item
              for item in snapshot.get("mapped_events") or [] if item.get("event_id")}
    unknown = {str(item.get("event_id")): item for item in snapshot.get("unknown") or []
               if item.get("event_id")}
    facts_by_event: dict[str, list[dict]] = {}
    for fact in snapshot.get("facts") or []:
        facts_by_event.setdefault(str(fact.get("event_id")), []).append(fact)

    rank = {SUPPORT_LOST: 5, SUPPORT_CHANGED: 4, SUPPORT_RECOMPUTE: 3,
            SUPPORT_UNDETERMINED: 2, SUPPORT_REUSABLE: 1, SUPPORT_UNRELATED: 0}

    decisions: list[dict] = []
    for event in selected:
        prior = store.prior_pending(event_id=event, change_id=change_id,
                                    before=str(revision.get("available_at") or ""),
                                    from_version=int(revision.get("from_version") or 0))
        facts = facts_by_event.get(event) or []
        if event in mapped and str(asset) not in [str(a) for a in mapped[event].get("assets") or []]:
            decisions.append(_decision(SUPPORT_UNRELATED, event_id=event,
                                       reason_code="asset_not_referenced",
                                       prior_pending=prior))
            continue
        if not facts:
            reason = "mapping_incomplete" if (event in unknown or event not in mapped) else "no_intersection"
            decisions.append(_decision(SUPPORT_UNDETERMINED, event_id=event,
                                       reason_code=reason, prior_pending=prior,
                                       missing=["citation_index"]))
            continue
        parts: list[dict] = []
        for fact in facts:
            used = set(fact.get("used_cells") or [])
            effective = used if valid_from is None else used & valid_from
            previously = sorted(used - effective)
            hit = effective & removed
            remaining = effective - removed
            if not used:
                parts.append(_fact_decision(SUPPORT_UNDETERMINED, fact=fact,
                                            reason_code="mapping_incomplete",
                                            affected=0, remaining=0,
                                            prior_pending=prior,
                                            missing=["citation_cells"]))
                continue
            if fact.get("support_status") == SUPPORT_UNDETERMINED and \
                    set(fact.get("missing") or []) & {"version_lineage", "grid_mismatch"}:
                parts.append(_fact_decision(SUPPORT_UNDETERMINED, fact=fact,
                                            reason_code="mapping_incomplete",
                                            affected=0, remaining=len(effective),
                                            prior_pending=prior,
                                            missing=list(fact.get("missing") or [])))
                continue
            if not mask_known:
                parts.append(_fact_decision(SUPPORT_UNDETERMINED, fact=fact,
                                            reason_code="valid_mask_unknown",
                                            affected=0, remaining=len(effective),
                                            prior_pending=prior, missing=["valid_mask"]))
            elif withdrawn:
                parts.append(_fact_decision(SUPPORT_LOST, fact=fact,
                                            reason_code="withdraw_whole_scene",
                                            affected=len(effective), remaining=0,
                                            prior_pending=prior))
            elif effective and not remaining:
                parts.append(_fact_decision(SUPPORT_LOST, fact=fact,
                                            reason_code="all_support_removed",
                                            affected=len(effective), remaining=0,
                                            prior_pending=prior))
            elif hit:
                parts.append(_fact_decision(SUPPORT_CHANGED, fact=fact,
                                            reason_code="part_support_removed",
                                            affected=len(hit), remaining=len(remaining),
                                            prior_pending=prior))
            elif effective & added:
                parts.append(_fact_decision(SUPPORT_RECOMPUTE, fact=fact,
                                            reason_code="added_valid_intersect",
                                            affected=len(effective & added),
                                            remaining=len(effective), prior_pending=prior))
            elif not effective:
                parts.append(_fact_decision(SUPPORT_REUSABLE, fact=fact,
                                            reason_code="prior_support_already_invalid",
                                            affected=0, remaining=0, prior_pending=prior))
            else:
                parts.append(_fact_decision(SUPPORT_REUSABLE, fact=fact,
                                            reason_code="no_intersection",
                                            affected=0, remaining=len(effective),
                                            prior_pending=prior))
            if previously:
                parts[-1]["previously_removed_cells"] = previously
        worst = max(parts, key=lambda item: rank.get(item["assessment"], 0))
        decisions.append({
            **worst,
            "fact_ids": [item["fact_ids"][0] for item in parts if item.get("fact_ids")],
            "used_count": sum(item["used_count"] for item in parts),
            "affected_count": sum(item["affected_count"] for item in parts),
            "remaining_count": sum(item["remaining_count"] for item in parts),
            "prior_pending": prior,
            "fact_decisions": parts,
        })

    unknown_selected = [event for event in selected
                        if decisions[[d["event_id"] for d in decisions].index(event)]["assessment"]
                        == SUPPORT_UNDETERMINED]
    coverage_complete = bool(snapshot) and not unknown_selected and mask_known and bool(selected)
    statuses = [item["assessment"] for item in decisions]
    overall = (SUPPORT_LOST if SUPPORT_LOST in statuses else
               SUPPORT_CHANGED if SUPPORT_CHANGED in statuses else
               SUPPORT_UNDETERMINED if SUPPORT_UNDETERMINED in statuses else
               SUPPORT_RECOMPUTE if SUPPORT_RECOMPUTE in statuses else
               SUPPORT_UNRELATED if statuses and all(s == SUPPORT_UNRELATED for s in statuses) else
               SUPPORT_REUSABLE if statuses else SUPPORT_UNDETERMINED)
    return {
        "schema": "revision-explanation-v1",
        "change_id": change_id,
        "status": overall,
        "reason_code": decisions[0]["reason_code"] if len(decisions) == 1 else None,
        "region": revision.get("region"),
        "business_run_id": snapshot.get("business_run_id"),
        "asset": asset,
        "from_version": from_version,
        "to_version": int(revision.get("to_version") or 0),
        "withdraw": withdrawn,
        "mask_known": mask_known,
        "removed_cells": sorted(removed),
        "added_cells": sorted(added),
        "as_of": cutoff,
        "decisions": decisions,
        "coverage": {
            "coverage_complete": coverage_complete,
            "assessed_count": sum(1 for item in decisions
                                  if item["assessment"] != SUPPORT_UNDETERMINED),
            "unknown_count": len(unknown_selected),
            "total": len(decisions),
            "paginated": False,
            "snapshot_captured_at": snapshot.get("captured_at"),
            "rebuilt_from_index": bool(snapshot.get("rebuilt_from_index")),
            "note": ("已按当时引用快照逐事实比较。" if coverage_complete else
                     "存在缺映射或掩膜未知，未评估项不得当作可沿用。"),
        },
        "snapshot_digest": snapshot.get("index_digest"),
        "read_only": True,
    }


def independent_expectation(*, store: "ImpactStore", change_id: str,
                            event_ids: Iterable[str],
                            as_of: str | None = None) -> dict:
    """按冻结快照与有效格独立复算，不调用 explain_revision / 待验接口。

    供业务端在云端返回后逐事件、逐事实对算；输出只含原引用、版本、失效格、
    剩余格、assessment 与 allowed_actions，不生成空间轮廓。
    """
    store.refresh()
    revision = store.state["revisions"].get(str(change_id))
    selected = [str(item) for item in (event_ids or []) if str(item)]
    if not revision:
        return {"ok": False, "reason_code": "change_not_found", "decisions": []}
    if as_of and str(revision.get("available_at") or "") > str(as_of):
        return {"ok": False, "reason_code": "change_not_available", "decisions": []}
    snapshot = revision.get("snapshot") or {}
    if not snapshot:
        return {"ok": False, "reason_code": "scope_incomplete",
                "decisions": [{ "event_id": event, "assessment": SUPPORT_UNDETERMINED,
                                "missing": ["citation_index"]} for event in selected]}
    asset = str(snapshot.get("asset") or revision.get("asset") or "")
    from_version = int(snapshot.get("from_version") or revision.get("from_version") or 0)
    region = str(revision.get("region") or "")
    removed = set(revision.get("remove_valid") or [])
    added = set(revision.get("add_valid") or [])
    withdrawn = bool(revision.get("withdraw"))
    mask_known = bool(revision.get("mask_known",
                                  revision.get("remove_valid") is not None))
    valid_from = store.valid_cells_at(region, asset, from_version)
    facts_by_event: dict[str, list[dict]] = {}
    for fact in snapshot.get("facts") or []:
        facts_by_event.setdefault(str(fact.get("event_id")), []).append(fact)
    mapped = {str(item.get("event_id")): item
              for item in snapshot.get("mapped_events") or []}
    rank = {SUPPORT_LOST: 5, SUPPORT_CHANGED: 4, SUPPORT_RECOMPUTE: 3,
            SUPPORT_UNDETERMINED: 2, SUPPORT_REUSABLE: 1, SUPPORT_UNRELATED: 0}
    decisions: list[dict] = []
    for event in selected:
        facts = facts_by_event.get(event) or []
        if not facts:
            entry = mapped.get(event)
            if entry is not None and asset not in [str(a) for a in entry.get("assets") or []]:
                decisions.append({
                    "event_id": event, "assessment": SUPPORT_UNRELATED,
                    "fact_ids": [], "facts": [], "missing": [],
                    "used_count": 0, "affected_count": 0,
                    "affected_cell_count": 0, "remaining_count": 0,
                    "allowed_actions": [], "allowed_action": None,
                    "rule": "asset_not_referenced"})
            else:
                decisions.append({
                    "event_id": event, "assessment": SUPPORT_UNDETERMINED,
                    "fact_ids": [], "facts": [], "missing": ["citation_index"],
                    "used_count": 0, "affected_count": 0,
                    "affected_cell_count": 0, "remaining_count": 0,
                    "allowed_actions": list(DECISION_ACTIONS[SUPPORT_UNDETERMINED]),
                    "allowed_action": DECISION_ACTIONS[SUPPORT_UNDETERMINED][0]})
            continue
        rows: list[dict] = []
        for fact in facts:
            used = set(fact.get("used_cells") or fact.get("cells") or [])
            effective = used if valid_from is None else used & valid_from
            hit = effective & removed
            remaining = effective - removed
            missing: list[str] = []
            declared = str(fact.get("support_status") or "")
            if not used:
                status, missing = SUPPORT_UNDETERMINED, ["used_cells"]
            elif declared == SUPPORT_UNDETERMINED and set(fact.get("missing") or []) & {
                    "version_lineage", "grid_mismatch"}:
                status = SUPPORT_UNDETERMINED
                missing = list(fact.get("missing") or [])
            elif not mask_known:
                status, missing = SUPPORT_UNDETERMINED, ["valid_mask"]
            elif withdrawn or (effective and not remaining):
                status = SUPPORT_LOST
            elif hit:
                status = SUPPORT_CHANGED
            elif effective & added or declared == SUPPORT_RECOMPUTE:
                status = SUPPORT_RECOMPUTE
            elif not effective:
                status = SUPPORT_REUSABLE
            else:
                status = SUPPORT_REUSABLE
            rows.append({
                "fact_id": fact.get("fact_id"),
                "event_id": event,
                "referenced_version": fact.get("referenced_version") or from_version,
                "assessment": status,
                "used_cells": sorted(used),
                "used_count": len(used),
                "affected_cells": sorted(hit),
                "affected_count": len(hit),
                "affected_cell_count": len(hit),
                "remaining_count": len(remaining),
                "missing": missing,
                "allowed_actions": list(DECISION_ACTIONS.get(status, [])),
                "card_id": fact.get("card_id"), "gap_id": fact.get("gap_id"),
                "plan_id": fact.get("plan_id"),
            })
        worst = max(rows, key=lambda item: rank.get(item["assessment"], 0))
        decisions.append({
            "event_id": event,
            "assessment": worst["assessment"],
            "fact_ids": [item["fact_id"] for item in rows if item.get("fact_id")],
            "used_count": sum(item["used_count"] for item in rows),
            "affected_count": sum(item["affected_count"] for item in rows),
            "affected_cell_count": sum(item["affected_count"] for item in rows),
            "remaining_count": sum(item["remaining_count"] for item in rows),
            "missing": sorted({gap for item in rows for gap in item["missing"]}),
            "allowed_actions": worst["allowed_actions"],
            "allowed_action": (worst["allowed_actions"] or [None])[0],
            "card_id": worst.get("card_id"), "gap_id": worst.get("gap_id"),
            "plan_id": worst.get("plan_id"),
            "facts": rows,
        })
    return {
        "ok": True,
        "change_id": change_id,
        "asset": asset,
        "from_version": from_version,
        "to_version": int(revision.get("to_version") or 0),
        "snapshot_digest": snapshot.get("index_digest"),
        "decisions": decisions,
        "rule": "业务端按冻结快照与有效格独立复算；不读取云端 items 作为标准。",
    }


def compare_expectation(expected: Mapping, actual: list) -> dict:
    """逐事件、事实、版本、失效格数与建议动作对算。"""
    want = {str(item.get("event_id")): item for item in expected.get("decisions") or []}
    got = {str(item.get("event_id")): item for item in (actual or [])}
    mismatches: list[str] = []
    for event_id, row in want.items():
        other = got.get(event_id)
        if other is None:
            mismatches.append("missing_event:" + event_id)
            continue
        if str(row.get("assessment")) != str(other.get("assessment")):
            mismatches.append("assessment:" + event_id)
        if int(row.get("affected_count") or 0) != int(other.get("affected_count") or 0):
            mismatches.append("affected:" + event_id)
        if int(row.get("used_count") or 0) != int(other.get("used_count") or 0):
            mismatches.append("used:" + event_id)
        want_facts = {str(item.get("fact_id")): item for item in row.get("facts") or []}
        got_facts = {}
        for item in (other.get("fact_decisions") or other.get("facts") or []):
            ids = [str(one) for one in (item.get("fact_ids") or []) if one]
            key = ids[0] if ids else str(item.get("fact_id") or "")
            if key:
                got_facts[key] = item
        if want_facts and got_facts:
            for fact_id, fact in want_facts.items():
                peer = got_facts.get(fact_id)
                if peer is None:
                    mismatches.append("missing_fact:" + event_id + "/" + fact_id)
                    continue
                if str(fact.get("assessment")) != str(peer.get("assessment")):
                    mismatches.append("fact_assessment:" + event_id + "/" + fact_id)
                if int(fact.get("affected_count") or 0) != int(
                        peer.get("affected_count") or 0):
                    mismatches.append("fact_affected:" + event_id + "/" + fact_id)
                if int(fact.get("used_count") or 0) != int(peer.get("used_count") or 0):
                    mismatches.append("fact_used:" + event_id + "/" + fact_id)
            for fact_id in set(got_facts) - set(want_facts):
                mismatches.append("extra_fact:" + event_id + "/" + fact_id)
    for event_id in set(got) - set(want):
        mismatches.append("extra_event:" + event_id)
    return {"ok": not mismatches, "mismatches": mismatches,
            "expected_events": len(want), "actual_events": len(got),
            "rule": "事件、事实、版本、失效格数与建议动作必须逐项一致。"}


def replay_sequences(fixture: Mapping, *, store_path: str | Path | None = None) -> dict:
    """按 02 夹具逐序列重放；每个序列从空状态开始，资产初始 v1。"""
    events = fixture.get("events") or []
    index = build_impact_index({
        "business_run_id": fixture.get("batch"),
        "region": fixture.get("region") or "demo-region",
        "as_of": fixture.get("as_of"),
        "events": events,
    })
    corrections = {item["id"]: item for item in fixture.get("corrections") or []}
    results = []
    for sequence in fixture.get("sequences") or []:
        temp = Path(store_path) if store_path else None
        if temp and temp.exists():
            temp.unlink()
        store = ImpactStore(temp or (Path(tempfile.mkdtemp(prefix="impact-")) / "store.json"))
        visible = list(sequence.get("visible_events") or [])
        new_events: list[str] = []
        statuses: list[str] = []
        applied_pending = False
        for change_id in sequence.get("changes") or []:
            raw = corrections.get(change_id)
            if raw is None:
                statuses.append("unknown_change")
                continue
            # 夹具字段名是 id/from/to；这里显式映射，不猜同义名。
            payload = {
                **raw,
                "change_id": raw.get("change_id") or raw.get("id"),
                "from_version": raw.get("from_version", raw.get("from")),
                "to_version": raw.get("to_version", raw.get("to")),
                "reason": raw.get("reason") or "valid_area",
                "source": raw.get("source") or fixture.get("source") or "fixture",
                "region": raw.get("region") or fixture.get("region") or "demo-region",
                "effective_at": raw.get("effective_at") or fixture.get("as_of"),
                "available_at": raw.get("available_at") or fixture.get("as_of"),
            }
            receipt = store.ingest(payload, index=index)
            statuses.append(receipt["status"])
            applied_pending = applied_pending or bool(receipt.get("reconciled"))
            pending_facts = list(receipt.get("facts") or [])
            for later in receipt.get("reconciled") or []:
                pending_facts.extend(later.get("facts") or [])
            for fact in pending_facts:
                event_id = str(fact.get("event_id"))
                if event_id in visible and event_id not in new_events:
                    new_events.append(event_id)
        # 序列结束后仍挂起的修订决定状态
        pending = [cid for cid in store.state["pending"]
                   if cid in (sequence.get("changes") or [])]
        if any(STATUS_INSUFFICIENT == status for status in statuses):
            status = STATUS_INSUFFICIENT
        elif any(status == STATUS_CONFLICT for status in statuses):
            status = STATUS_CONFLICT
        elif any(status == "quarantined" for status in statuses):
            status = "quarantined"
        elif any(status == STATUS_DUPLICATE for status in statuses):
            status = STATUS_DUPLICATE
        elif applied_pending:
            status = STATUS_RECONCILED
        elif pending:
            status = STATUS_WAIT
        else:
            status = STATUS_OK
        results.append({
            "id": sequence.get("id"),
            "status": status,
            "visible_unique_review": sorted(new_events),
            "visible_new_count": len(new_events),
            "change_statuses": statuses,
            "pending": pending,
        })
        if temp:
            store.save()
    return {"schema": "impact-replay-v1", "results": results,
            "index_unknown": index.get("unknown")}


def seed_demo_store(fixture: Mapping, path: str | Path) -> dict:
    """用 02 夹具生成演示存储。

    主线只装可顺序衔接的 cx2→cx3（X）与 cy2（Y）；revokeX、cx_unknown、cx_idle、
    cx2copy 各自从干净 v1 另起一个场景库，避免与主线版本链冲突（T00 种子隔离）。
    """
    events = fixture.get("events") or []
    region = "demo"
    index = build_impact_index({
        "business_run_id": fixture.get("batch"),
        "region": region,
        "as_of": fixture.get("as_of"),
        "events": events,
    })
    corrections = {item["id"]: item for item in fixture.get("corrections") or []}

    def payload_of(change_id: str) -> dict | None:
        raw = corrections.get(change_id)
        if not raw:
            return None
        return {
            **raw,
            "change_id": raw.get("change_id") or raw.get("id"),
            "from_version": raw.get("from_version", raw.get("from")),
            "to_version": raw.get("to_version", raw.get("to")),
            "reason": raw.get("reason") or "valid_area",
            "source": raw.get("source") or fixture.get("source") or "fixture",
            "region": raw.get("region") or region,
            "effective_at": raw.get("effective_at") or fixture.get("as_of"),
            "available_at": raw.get("available_at") or fixture.get("as_of"),
        }

    store = ImpactStore(path)
    receipts = []
    for change_id in ("cx2", "cx3", "cy2"):
        payload = payload_of(change_id)
        if payload:
            receipts.append(store.ingest(payload, index=index))
    store.save()

    scenario_dir = Path(path).parent / "scenarios"
    scenario_dir.mkdir(parents=True, exist_ok=True)
    scenarios: dict[str, str] = {}
    for change_id in ("revokeX", "cx_unknown", "cx_idle", "cx2copy"):
        payload = payload_of(change_id)
        if not payload:
            continue
        scenario_path = scenario_dir / f"{change_id}.json"
        if scenario_path.exists():
            scenario_path.unlink()
        scenario = ImpactStore(scenario_path)
        scenario.ingest(payload, index=index)
        scenario.save()
        scenarios[change_id] = str(scenario_path)

    demo_events = [{**event,
                    "id": event.get("id") or event.get("event_id"),
                    "region": region,
                    "run_id": event.get("run_id") or fixture.get("batch")}
                   for event in events]
    demo_path = Path(path).parent / "demo_events.json"
    demo_path.write_text(json.dumps({
        "schema": "demo-events-v1", "region": region,
        "business_run_id": fixture.get("batch"),
        "as_of": fixture.get("as_of"), "events": demo_events,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"store": str(path), "demo_events": str(demo_path),
            "receipts": receipts, "index_unknown": index.get("unknown"),
            "scenarios": scenarios,
            "revisions": sorted(store.state["revisions"])}


def assert_replay(actual: Mapping, oracle: Mapping) -> list[dict]:
    """逐序列比较；返回差异列表（空表示一致）。"""
    expected = {item["id"]: item for item in oracle.get("impact") or []}
    diffs = []
    for item in actual.get("results") or []:
        want = expected.get(item.get("id")) or {}
        got_review = sorted(item.get("visible_unique_review") or [])
        want_review = sorted(want.get("visible_unique_review") or [])
        if item.get("status") != want.get("status"):
            diffs.append({"id": item.get("id"), "field": "status",
                          "actual": item.get("status"), "expected": want.get("status")})
        if got_review != want_review:
            diffs.append({"id": item.get("id"), "field": "visible_unique_review",
                          "actual": got_review, "expected": want_review})
        if int(item.get("visible_new_count") or 0) != int(want.get("visible_new_count") or 0):
            diffs.append({"id": item.get("id"), "field": "visible_new_count",
                          "actual": item.get("visible_new_count"),
                          "expected": want.get("visible_new_count")})
    return diffs
