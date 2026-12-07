"""预警事件、研判、Agent 运行与反馈的数据层。

设计原则：
1. 预警事件是“候选”，不是案件；事件与案件通过 `cases.warning_event_id` 单向关联。
2. 分析快照冻结入库，页面和 Agent 只读快照；人工研判追加记录，不覆盖历史。
3. Agent 运行与工具调用落库，用于证明工具编排真实发生和 C1/C2/C3 对照。
4. 反馈必须由人工复核产生，原因码受控；未经复核的记录不得进入反证库或评测集。
"""
from __future__ import annotations

import csv
import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app import case_store, db

INSTANCE = case_store.INSTANCE
LEGACY_REVIEW_PATH = INSTANCE / "yantai_reviews.json"

DECISIONS = ("需补许可", "需高分复核", "需现场核查", "非采掘变化")
DECISION_LIFECYCLE = {
    "需补许可": "待补资料",
    "需高分复核": "待补资料",
    "需现场核查": "待核查",
    "非采掘变化": "已排除",
}
REVIEW_ROLES = ("admin", "commander", "reviewer")
REASON_CODES = [
    "农田清表",
    "温室作业",
    "道路施工",
    "水利施工",
    "自然灾害",
    "云影或观测质量不足",
    "合法采掘",
    "疑似违法待核",
    "无法判定",
    "其他",
]
VERDICTS = ("confirmed", "excluded", "inconclusive")
PRIORITY_LABELS = {"P1": "高优先", "P2": "中优先", "P3": "低优先", "Q": "待核实"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS warning_runs (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL UNIQUE,
    product TEXT NOT NULL,
    region TEXT,
    source_as_of TEXT,
    model_version TEXT,
    input_manifest TEXT,
    status TEXT NOT NULL DEFAULT 'succeeded',
    candidate_count INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    finished_at TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS warning_events (
    id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL REFERENCES warning_runs(run_id),
    source_type TEXT NOT NULL DEFAULT 'yantai_curated',
    source_key TEXT NOT NULL,
    title TEXT NOT NULL,
    domain TEXT,
    geometry_json TEXT,
    center_lon REAL,
    center_lat REAL,
    area_ha REAL,
    observation_status TEXT NOT NULL DEFAULT 'unknown',
    activity_status TEXT NOT NULL DEFAULT '无法判断',
    compliance_status TEXT NOT NULL DEFAULT '暂不评估',
    disposition_status TEXT NOT NULL DEFAULT '待研判',
    priority TEXT,
    evidence_score REAL,
    is_calibrated INTEGER NOT NULL DEFAULT 0,
    snapshot_json TEXT NOT NULL,
    first_seen_at TEXT,
    last_seen_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_warning_events_run ON warning_events(run_id);
CREATE INDEX IF NOT EXISTS idx_warning_events_status ON warning_events(disposition_status);

CREATE TABLE IF NOT EXISTS warning_reviews (
    id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL REFERENCES warning_events(event_id) ON DELETE CASCADE,
    case_id TEXT,
    decision TEXT NOT NULL,
    note TEXT,
    basis TEXT,
    reviewer_id INTEGER,
    reviewer_name TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_warning_reviews_event ON warning_reviews(event_id, created_at);

CREATE TABLE IF NOT EXISTS agent_runs (
    id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    application_name TEXT,
    application_version TEXT,
    workflow_name TEXT,
    workflow_version TEXT,
    model_name TEXT,
    session_id TEXT,
    event_id TEXT,
    case_id TEXT,
    input_summary TEXT,
    output_summary TEXT,
    status TEXT NOT NULL,
    elapsed_ms INTEGER,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_runs_event ON agent_runs(event_id, created_at);
CREATE INDEX IF NOT EXISTS idx_agent_runs_case ON agent_runs(case_id, created_at);

CREATE TABLE IF NOT EXISTS agent_tool_calls (
    id TEXT PRIMARY KEY,
    agent_run_id TEXT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
    sequence_no INTEGER NOT NULL,
    tool_name TEXT NOT NULL,
    role TEXT,
    arguments_redacted TEXT,
    result_summary TEXT,
    ok INTEGER NOT NULL DEFAULT 1,
    error_code TEXT,
    elapsed_ms INTEGER,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_tool_calls_run ON agent_tool_calls(agent_run_id, sequence_no);

CREATE TABLE IF NOT EXISTS review_feedback (
    id TEXT PRIMARY KEY,
    event_id TEXT REFERENCES warning_events(event_id),
    case_id TEXT REFERENCES cases(id),
    verdict TEXT NOT NULL CHECK(verdict IN ('confirmed','excluded','inconclusive')),
    reason_code TEXT NOT NULL,
    note TEXT,
    evidence_ids TEXT,
    evidence_hashes TEXT,
    reviewer_id INTEGER,
    reviewer_name TEXT,
    reviewed_at TEXT,
    kb_candidate INTEGER NOT NULL DEFAULT 0,
    curated_by TEXT,
    curated_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_review_feedback_event ON review_feedback(event_id, created_at);
CREATE INDEX IF NOT EXISTS idx_review_feedback_case ON review_feedback(case_id, created_at);

CREATE TABLE IF NOT EXISTS event_assists (
    run_id TEXT PRIMARY KEY REFERENCES agent_runs(id),
    event_id TEXT NOT NULL REFERENCES warning_events(event_id),
    brief_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_event_assists_event ON event_assists(event_id, created_at);
CREATE TABLE IF NOT EXISTS feedback_assist_refs (
    feedback_id TEXT PRIMARY KEY REFERENCES review_feedback(id),
    assist_run_id TEXT NOT NULL REFERENCES event_assists(run_id),
    assessment TEXT NOT NULL CHECK(assessment IN ('helpful','needs_correction'))
);

CREATE TABLE IF NOT EXISTS agent_episodic_memory (
    id TEXT PRIMARY KEY,
    source_feedback_id TEXT NOT NULL UNIQUE REFERENCES review_feedback(id),
    region TEXT NOT NULL,
    domain TEXT,
    event_id TEXT,
    case_id TEXT,
    title TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK(verdict IN ('confirmed','excluded','inconclusive')),
    reason_code TEXT NOT NULL,
    features_json TEXT NOT NULL,
    exclusion_rule TEXT,
    evidence_hashes_json TEXT,
    version TEXT NOT NULL,
    curated_by TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_episodic_memory_active
    ON agent_episodic_memory(active, region, verdict);
"""
# 注意：cases.warning_event_id 的唯一索引在 _ensure_case_columns 之后创建，
# 不能放进上面的 SCHEMA，否则旧库还没有该列时会先失败。


def _invalidate_agent_cache() -> None:
    """事件/研判写库后清掉 Agent 工具缓存，避免 30 秒陈旧事件。"""
    try:
        from app import cache

        for key in ("agent:yantai:events:yantai", "agent:yantai:events:hengzhou",
                    "agent:yantai:events:all", "agent:yantai:overview",
                    "agent:yantai:assessment"):
            cache.delete(key)
    except Exception:
        pass


def now_iso() -> str:
    return case_store.now_iso()


def _ensure_case_columns(conn: db.Connection) -> None:
    """为旧库补 cases 关联列；幂等，失败由 init_db 回滚。"""
    if db.is_postgres():
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name='cases'"
        ).fetchall()
        cols = {row["column_name"] for row in rows}
    else:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(cases)").fetchall()}
    if "warning_event_id" not in cols:
        conn.execute("ALTER TABLE cases ADD COLUMN warning_event_id TEXT")
    if "case_origin" not in cols:
        conn.execute("ALTER TABLE cases ADD COLUMN case_origin TEXT NOT NULL DEFAULT 'manual'")
    if "creation_snapshot" not in cols:
        conn.execute("ALTER TABLE cases ADD COLUMN creation_snapshot TEXT")


def _ensure_agent_columns(conn: db.Connection) -> None:
    """为旧库补 agent_tool_calls.role；幂等。"""
    if db.is_postgres():
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name='agent_tool_calls'"
        ).fetchall()
        cols = {row["column_name"] for row in rows}
    else:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(agent_tool_calls)").fetchall()}
    if "role" not in cols:
        conn.execute("ALTER TABLE agent_tool_calls ADD COLUMN role TEXT")


def init_db() -> None:
    """建表 + 幂等迁移；在 case_store.init_db() 之后调用。"""
    with case_store.write_conn(lock_key=db.PG_LOCK_KEY + 2) as conn:
        conn.executescript(db.postgres_schema(SCHEMA) if db.is_postgres() else SCHEMA)
        _ensure_case_columns(conn)
        _ensure_agent_columns(conn)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_cases_warning_event ON cases(warning_event_id)"
        )


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _digest(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _observation_status(event: dict) -> str:
    if not event.get("geometry") and not event.get("center_lonlat"):
        return "gap"
    quality = event.get("quality") or {}
    if not quality:
        return "gap"
    ratio = quality.get("valid_ratio")
    if isinstance(ratio, (int, float)) and ratio < 0.9:
        return "degraded"
    return "valid"


def _center(event: dict) -> tuple[float | None, float | None]:
    center = event.get("center_lonlat")
    if isinstance(center, (list, tuple)) and len(center) == 2:
        return center[0], center[1]
    return None, None


def upsert_warning_run(
    run_id: str,
    product: str,
    region: str | None = None,
    source_as_of: str | None = None,
    model_version: str | None = None,
    input_manifest: dict | None = None,
    status: str = "succeeded",
    candidate_count: int = 0,
    started_at: str | None = None,
    finished_at: str | None = None,
    error_message: str | None = None,
) -> dict:
    created = now_iso()
    payload = json.dumps(input_manifest or {}, ensure_ascii=False)
    with case_store.write_conn() as conn:
        row = conn.execute("SELECT id FROM warning_runs WHERE run_id=?", (run_id,)).fetchone()
        if row:
            conn.execute(
                "UPDATE warning_runs SET product=?, region=?, source_as_of=?, model_version=?, "
                "input_manifest=?, status=?, candidate_count=?, finished_at=?, error_message=? "
                "WHERE run_id=?",
                (
                    product,
                    region,
                    source_as_of,
                    model_version,
                    payload,
                    status,
                    int(candidate_count),
                    finished_at or created,
                    error_message,
                    run_id,
                ),
            )
        else:
            conn.execute(
                "INSERT INTO warning_runs(id, run_id, product, region, source_as_of, model_version, "
                "input_manifest, status, candidate_count, started_at, finished_at, error_message, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "WRUN-" + uuid.uuid4().hex[:12].upper(),
                    run_id,
                    product,
                    region,
                    source_as_of,
                    model_version,
                    payload,
                    status,
                    int(candidate_count),
                    started_at or created,
                    finished_at or created,
                    error_message,
                    created,
                ),
            )
        row = conn.execute("SELECT * FROM warning_runs WHERE run_id=?", (run_id,)).fetchone()
    return dict(row)


def get_warning_run(run_id: str) -> dict | None:
    with case_store.read_conn() as conn:
        row = conn.execute("SELECT * FROM warning_runs WHERE run_id=?", (run_id,)).fetchone()
    return _run_row(row) if row else None


def list_warning_runs(limit: int = 50) -> list[dict]:
    limit = max(1, min(int(limit or 50), 200))
    with case_store.read_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM warning_runs ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [_run_row(row) for row in rows]


def _run_row(row: db.Row) -> dict:
    item = dict(row)
    raw = item.get("input_manifest")
    try:
        item["input_manifest"] = json.loads(raw) if raw else {}
    except ValueError:
        item["input_manifest"] = {}
    return item


def load_verified_labels(path: str | Path | None = None) -> dict:
    """读取高分复核样本表；只统计带 capture_date 与 reviewer 的行。

    明确区分真值来源：`高分目视复核（非现场核查）` 与 `现场核查`。
    """
    target = Path(path) if path else Path(case_store.INSTANCE).parent / "data" / "yantai_samples" / "verified_labels.csv"
    if not target.exists():
        return {"status": "missing", "path": str(target), "total": 0,
                "items": [], "by_label": {}, "by_truth_source": {},
                "note": "样本表不存在；不把 0 条样本写成 0 误报。"}
    items = []
    with target.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            capture = (row.get("capture_date") or "").strip()
            reviewer = (row.get("reviewer") or "").strip()
            label = (row.get("label") or "").strip()
            if not (capture and reviewer and label):
                continue
            items.append({
                "event_id": (row.get("event_id") or "").strip() or None,
                "sensor": (row.get("sensor") or "").strip() or None,
                "sensor_gsd_m": (row.get("sensor_gsd_m") or "").strip() or None,
                "capture_date": capture,
                "label": label,
                "reason_code": (row.get("reason_code") or "").strip() or None,
                "reviewer": reviewer,
                "truth_source": (row.get("truth_source") or "").strip()
                                or "高分目视复核（非现场核查）",
            })
    by_label: dict[str, int] = {}
    by_source: dict[str, int] = {}
    for item in items:
        by_label[item["label"]] = by_label.get(item["label"], 0) + 1
        by_source[item["truth_source"]] = by_source.get(item["truth_source"], 0) + 1
    return {
        "status": "ok",
        "path": str(target),
        "total": len(items),
        "items": items,
        "by_label": by_label,
        "by_truth_source": by_source,
        "note": "仅统计带 capture_date 与 reviewer 的已核验样本；高分目视复核不等于现场核查。",
    }


def _review_rows(conn: db.Connection, event_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM warning_reviews WHERE event_id=? ORDER BY created_at, id", (event_id,)
    ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["reviewer"] = item.get("reviewer_name")
        item["reviewed_at"] = item.get("created_at")
        item["lifecycle"] = DECISION_LIFECYCLE.get(item.get("decision"), item.get("decision"))
        items.append(item)
    return items


def sync_events(
    events: list[dict],
    run_id: str = "yt-events-2026-11-15",
    model_version: str = "yantai-evidence-v1",
    source_as_of: str = "2026-11-15",
    product: str = "yantai_curated_events",
    region: str = "烟台 P07 试点",
    input_manifest: dict | None = None,
) -> dict:
    """把分析侧事件快照写入 warning_runs / warning_events。

    已有研判的事件保留人工结论（activity_status/disposition_status），
    分析字段（几何、质量、面积、分数）每次同步刷新。
    """
    upsert_warning_run(
        run_id=run_id,
        product=product,
        region=region,
        source_as_of=source_as_of,
        model_version=model_version,
        input_manifest=input_manifest or {
            "events": [e.get("id") for e in events],
            "source": "app/yantai_api.py::_base_events",
        },
        status="succeeded",
        candidate_count=len(events),
    )
    written = 0
    created = now_iso()
    with case_store.write_conn() as conn:
        for event in events:
            event_id = event.get("id")
            if not event_id:
                continue
            lon, lat = _center(event)
            snapshot = dict(event)
            snapshot.pop("review", None)
            snapshot.pop("review_history", None)
            existing = conn.execute(
                "SELECT * FROM warning_events WHERE event_id=?", (event_id,)
            ).fetchone()
            has_review = False
            if existing:
                has_review = bool(
                    conn.execute(
                        "SELECT 1 FROM warning_reviews WHERE event_id=? LIMIT 1", (event_id,)
                    ).fetchone()
                )
            if existing and has_review:
                try:
                    old_area = float(existing["area_ha"] or 0)
                    new_area = float(event.get("area_ha") or 0)
                except (TypeError, ValueError):
                    old_area = new_area = 0.0
                farmland = bool((event.get("corroboration") or {}).get("farmland_observation"))
                if (str(existing["disposition_status"]) == "已排除"
                        and old_area > 0 and new_area >= old_area * 1.5 and not farmland):
                    # 不自动改写人工状态，只在新快照里提示指挥员/审核员复看。
                    snapshot["reopened_alert"] = True
                    snapshot["reopened_run_id"] = run_id
                    snapshot["reopened_note"] = (
                        f"新版本扰动面积 {new_area:.2f} ha ≥ 原事件 {old_area:.2f} ha 的 1.5 倍，"
                        "且非 N01/N02 农田波动；需人工复看，状态保持人工结论。"
                    )
            is_hz = str(event_id).upper().startswith("HZ-")
            fields = {
                "run_id": run_id,
                "source_type": event.get("source_type")
                or ("hengzhou_benchmark" if is_hz else "yantai_curated"),
                "source_key": event.get("source") or ("横州郁江基准事件" if is_hz else "烟台试点事件台账"),
                "title": event.get("title") or event_id,
                "domain": event.get("domain"),
                "geometry_json": json.dumps(event.get("geometry"), ensure_ascii=False)
                if event.get("geometry")
                else None,
                "center_lon": lon,
                "center_lat": lat,
                "area_ha": event.get("area_ha"),
                "observation_status": _observation_status(event),
                "activity_status": event.get("activity_status") or "无法判断",
                "compliance_status": event.get("compliance_status") or "暂不评估",
                "disposition_status": event.get("lifecycle") or event.get("disposition_status") or "待研判",
                "priority": event.get("priority"),
                "evidence_score": event.get("rule_score"),
                "is_calibrated": 0,
                "snapshot_json": json.dumps(snapshot, ensure_ascii=False, default=str),
                "last_seen_at": created,
                "updated_at": created,
            }
            if existing:
                if has_review:
                    # 人工已研判：状态字段以人工结论为准，只刷新分析事实。
                    fields.pop("activity_status")
                    fields.pop("disposition_status")
                assignments = ", ".join(f"{key}=?" for key in fields)
                conn.execute(
                    f"UPDATE warning_events SET {assignments} WHERE event_id=?",
                    list(fields.values()) + [event_id],
                )
            else:
                conn.execute(
                    "INSERT INTO warning_events(id, event_id, run_id, source_type, source_key, title, "
                    "domain, geometry_json, center_lon, center_lat, area_ha, observation_status, "
                    "activity_status, compliance_status, disposition_status, priority, evidence_score, "
                    "is_calibrated, snapshot_json, first_seen_at, last_seen_at, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        "WEV-" + uuid.uuid4().hex[:12].upper(),
                        event_id,
                        fields["run_id"],
                        fields["source_type"],
                        fields["source_key"],
                        fields["title"],
                        fields["domain"],
                        fields["geometry_json"],
                        fields["center_lon"],
                        fields["center_lat"],
                        fields["area_ha"],
                        fields["observation_status"],
                        fields["activity_status"],
                        fields["compliance_status"],
                        fields["disposition_status"],
                        fields["priority"],
                        fields["evidence_score"],
                        fields["is_calibrated"],
                        fields["snapshot_json"],
                        created,
                        created,
                        created,
                        created,
                    ),
                )
            written += 1
    _invalidate_agent_cache()
    return {"run_id": run_id, "events": written}


def list_warning_events() -> list[dict]:
    with case_store.read_conn() as conn:
        rows = conn.execute("SELECT * FROM warning_events ORDER BY event_id").fetchall()
    return [_event_from_row(row) for row in rows]


def _event_from_row(row: db.Row) -> dict:
    try:
        data = json.loads(row["snapshot_json"] or "{}")
    except ValueError:
        data = {}
    data = dict(data)
    data["id"] = row["event_id"]
    data["observation_status"] = row["observation_status"]
    data["activity_status"] = row["activity_status"]
    data["compliance_status"] = row["compliance_status"]
    data["disposition_status"] = row["disposition_status"]
    data["lifecycle"] = row["disposition_status"]
    data["priority"] = row["priority"]
    data["area_ha"] = row["area_ha"]
    data["rule_score"] = row["evidence_score"]
    data["score_calibrated"] = bool(row["is_calibrated"])
    data["run_id"] = row["run_id"]
    data["first_seen_at"] = row["first_seen_at"]
    data["last_seen_at"] = row["last_seen_at"]
    return data


def get_warning_event(event_id: str) -> dict:
    with case_store.read_conn() as conn:
        row = conn.execute("SELECT * FROM warning_events WHERE event_id=?", (event_id,)).fetchone()
    if not row:
        raise LookupError(f"预警事件不存在：{event_id}")
    event = _event_from_row(row)
    event["review_history"] = list_warning_reviews(event_id)
    event["review"] = event["review_history"][-1] if event["review_history"] else None
    return event


def list_warning_reviews(event_id: str) -> list[dict]:
    with case_store.read_conn() as conn:
        return _review_rows(conn, event_id)


def record_warning_review(
    actor: dict,
    event_id: str,
    decision: str,
    note: str | None = None,
    basis: str | None = None,
) -> dict:
    if decision not in DECISIONS:
        raise ValueError("研判结论只能是：" + "、".join(DECISIONS))
    if actor.get("role") not in REVIEW_ROLES:
        raise PermissionError("当前角色无权研判；仅管理员、指挥员、审核员可写入")
    lifecycle = DECISION_LIFECYCLE[decision]
    created = now_iso()
    review_id = "WREV-" + uuid.uuid4().hex[:10].upper()
    with case_store.write_conn() as conn:
        row = conn.execute("SELECT * FROM warning_events WHERE event_id=?", (event_id,)).fetchone()
        if not row:
            raise LookupError(f"预警事件不存在：{event_id}")
        case_row = conn.execute(
            "SELECT id FROM cases WHERE warning_event_id=?", (event_id,)
        ).fetchone()
        conn.execute(
            "INSERT INTO warning_reviews(id, event_id, case_id, decision, note, basis, "
            "reviewer_id, reviewer_name, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                review_id,
                event_id,
                case_row["id"] if case_row else None,
                decision,
                (note or "")[:2000],
                (basis or "")[:2000],
                actor.get("id"),
                actor.get("display_name") or actor.get("username") or "未知用户",
                created,
            ),
        )
        conn.execute(
            "UPDATE warning_events SET disposition_status=?, updated_at=? WHERE event_id=?",
            (lifecycle, created, event_id),
        )
        case_store.audit(
            conn,
            actor,
            "review_warning_event",
            "warning_event",
            event_id,
            {"review_id": review_id, "decision": decision, "lifecycle": lifecycle},
        )
        row = conn.execute("SELECT * FROM warning_reviews WHERE id=?", (review_id,)).fetchone()
    _invalidate_agent_cache()
    item = dict(row)
    item["reviewer"] = item.get("reviewer_name")
    item["reviewed_at"] = item.get("created_at")
    item["lifecycle"] = lifecycle
    return item


def migrate_legacy_reviews() -> int:
    """把旧的 instance/yantai_reviews.json 迁入 warning_reviews，原文件改名保留。"""
    if not LEGACY_REVIEW_PATH.is_file():
        return 0
    raw = _read_json(LEGACY_REVIEW_PATH, {})
    if not isinstance(raw, dict):
        return 0
    migrated = 0
    with case_store.write_conn() as conn:
        for event_id, payload in raw.items():
            exists = conn.execute(
                "SELECT 1 FROM warning_reviews WHERE event_id=? LIMIT 1", (event_id,)
            ).fetchone()
            if exists:
                continue
            if isinstance(payload, dict) and isinstance(payload.get("history"), list):
                history = payload["history"]
            elif isinstance(payload, dict):
                history = [payload]
            else:
                continue
            for entry in history:
                if not isinstance(entry, dict):
                    continue
                decision = entry.get("decision")
                if decision not in DECISIONS:
                    continue
                created = entry.get("reviewed_at") or now_iso()
                conn.execute(
                    "INSERT INTO warning_reviews(id, event_id, case_id, decision, note, basis, "
                    "reviewer_id, reviewer_name, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        "WREV-" + uuid.uuid4().hex[:10].upper(),
                        event_id,
                        None,
                        decision,
                        (entry.get("note") or "")[:2000],
                        (entry.get("basis") or "")[:2000],
                        None,
                        entry.get("reviewer") or "历史研判记录",
                        created,
                    ),
                )
                migrated += 1
    if migrated:
        try:
            LEGACY_REVIEW_PATH.rename(LEGACY_REVIEW_PATH.with_suffix(".json.migrated"))
        except OSError:
            pass
    return migrated


def _case_brief(conn: db.Connection, case_id: str) -> dict | None:
    row = conn.execute(
        "SELECT c.id, c.case_no, c.title, c.status, c.assignee_name, c.created_at, c.updated_at, "
        "(SELECT COUNT(*) FROM tasks t WHERE t.case_id=c.id) AS task_count, "
        "(SELECT COUNT(*) FROM evidence e WHERE e.case_id=c.id) AS evidence_count, "
        "(SELECT COUNT(*) FROM reviews r WHERE r.case_id=c.id) AS review_count "
        "FROM cases c WHERE c.id=?",
        (case_id,),
    ).fetchone()
    if not row:
        return None
    item = dict(row)
    verification = conn.execute(
        "SELECT verdict, verified_at FROM verifications WHERE case_id=?", (case_id,)
    ).fetchone()
    item["verdict"] = verification["verdict"] if verification else None
    item["verified_at"] = verification["verified_at"] if verification else None
    return item


def get_case_by_warning_event(event_id: str) -> dict | None:
    with case_store.read_conn() as conn:
        row = conn.execute(
            "SELECT id FROM cases WHERE warning_event_id=?", (event_id,)
        ).fetchone()
        if not row:
            return None
        return _case_brief(conn, row["id"])


def create_case_from_warning_event(
    actor: dict,
    event_id: str,
    assignee_id: int | None = None,
    due_at: str | None = None,
    title: str | None = None,
    summary: str | None = None,
    draft: bool = False,
) -> dict:
    """从预警事件建案：校验、查重、冻结快照、写关联和审计。"""
    event = get_warning_event(event_id)
    assignee = None
    if assignee_id:
        assignee = case_store.user_by_id(int(assignee_id))
        if not assignee:
            raise ValueError("承办人不存在或已停用")
    if actor["role"] == "officer":
        if draft:
            raise PermissionError("创建案件草稿仅限指挥员/管理员；民警可直接按现有规则建案")
        if assignee_id and int(assignee_id) != actor["id"]:
            raise PermissionError("民警只能把案件指派给自己")
        assignee = actor
    elif actor["role"] not in ("admin", "commander"):
        raise PermissionError("只有指挥员/管理员可以建案")

    existing = get_case_by_warning_event(event_id)
    if existing:
        raise ValueError(f"该预警事件已关联案件 {existing['case_no']}，不能重复建案")

    center = event.get("center_lonlat") or [None, None]
    frozen_at = now_iso()
    is_hz = str(event_id).upper().startswith("HZ-")
    creation_snapshot = {
        "event_id": event_id,
        "run_id": event.get("run_id"),
        "model_version": "hengzhou-benchmark-v1" if is_hz else "yantai-evidence-v1",
        "frozen_at": frozen_at,
        "disposition_status": event.get("disposition_status"),
        "activity_status": event.get("activity_status"),
        "snapshot_digest": _digest(event),
        "draft": bool(draft),
    }
    case_id = f"CASE-{uuid.uuid4().hex[:10].upper()}"
    with case_store.write_conn() as conn:
        case_no = case_store._next_case_no(conn)
        final_title = (title or f"{event.get('title') or event_id} 核查").strip()[:120]
        final_summary = (summary or event.get("activity_note") or "").strip()[:2000]
        try:
            conn.execute(
                """INSERT INTO cases(
                    id, case_no, source_type, source_id, hotspot_id, hotspot_name, title, summary,
                    priority_score, priority_level, priority_label, current_danger, current_danger_level,
                    current_danger_label, lon, lat, status, assignee_id, assignee_name, created_by,
                    created_at, updated_at, due_at, source, data_snapshot,
                    warning_event_id, case_origin, creation_snapshot
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    case_id,
                    case_no,
                    "warning_event",
                    event_id,
                    event_id,
                    event.get("title") or event_id,
                    final_title,
                    final_summary,
                    event.get("rule_score"),
                    event.get("priority"),
                    PRIORITY_LABELS.get(event.get("priority"), "待核实"),
                    None,
                    None,
                    None,
                    center[0] if len(center) == 2 else None,
                    center[1] if len(center) == 2 else None,
                    "待派单",
                    assignee["id"] if assignee else None,
                    assignee["display_name"] if assignee else None,
                    actor["id"],
                    frozen_at,
                    frozen_at,
                    due_at,
                    f"{'横州' if is_hz else '烟台'}预警事件 {event_id} / {event.get('run_id')}",
                    json.dumps(event, ensure_ascii=False, default=str),
                    event_id,
                    "warning_event",
                    json.dumps(creation_snapshot, ensure_ascii=False),
                ),
            )
        except Exception as exc:  # 唯一索引兜底并发重复建案
            text = str(exc).lower()
            if "unique" not in text and "duplicate" not in text:
                raise
            raise ValueError("该预警事件已关联案件，不能重复建案") from exc
        case_store.audit(
            conn,
            actor,
            "create_case_draft" if draft else "create_case_from_warning_event",
            "case",
            case_id,
            {
                "case_no": case_no,
                "warning_event_id": event_id,
                "run_id": event.get("run_id"),
                "draft": bool(draft),
                "snapshot_digest": creation_snapshot["snapshot_digest"],
            },
        )
    return case_store.get_case(case_id, actor)


def record_agent_run(
    platform: str,
    status: str,
    application_name: str | None = None,
    application_version: str | None = None,
    workflow_name: str | None = None,
    workflow_version: str | None = None,
    model_name: str | None = None,
    session_id: str | None = None,
    event_id: str | None = None,
    case_id: str | None = None,
    input_summary: str | None = None,
    output_summary: str | None = None,
    elapsed_ms: int | None = None,
) -> str:
    run_id = "ARUN-" + uuid.uuid4().hex[:12].upper()
    with case_store.write_conn() as conn:
        conn.execute(
            "INSERT INTO agent_runs(id, platform, application_name, application_version, workflow_name, "
            "workflow_version, model_name, session_id, event_id, case_id, input_summary, output_summary, "
            "status, elapsed_ms, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run_id,
                platform,
                application_name,
                application_version,
                workflow_name,
                workflow_version,
                model_name,
                session_id,
                event_id,
                case_id,
                (input_summary or "")[:500] or None,
                (output_summary or "")[:1000] or None,
                status,
                elapsed_ms,
                now_iso(),
            ),
        )
    return run_id


def record_agent_tool_call(
    agent_run_id: str,
    sequence_no: int,
    tool_name: str,
    arguments: Any = None,
    result_summary: str | None = None,
    ok: bool = True,
    error_code: str | None = None,
    elapsed_ms: int | None = None,
    role: str | None = None,
) -> str:
    call_id = "ACALL-" + uuid.uuid4().hex[:12].upper()
    with case_store.write_conn() as conn:
        conn.execute(
            "INSERT INTO agent_tool_calls(id, agent_run_id, sequence_no, tool_name, role, "
            "arguments_redacted, result_summary, ok, error_code, elapsed_ms, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                call_id,
                agent_run_id,
                int(sequence_no),
                tool_name,
                role,
                json.dumps(arguments or {}, ensure_ascii=False, default=str)[:2000],
                (result_summary or "")[:500] or None,
                1 if ok else 0,
                error_code,
                elapsed_ms,
                now_iso(),
            ),
        )
    return call_id


def get_agent_run_trace(run_id: str | None = None, event_id: str | None = None,
                        case_id: str | None = None, limit: int = 5,
                        user: dict | None = None) -> dict:
    limit = max(1, min(int(limit or 5), 20))
    where: list[str] = []
    args: list[Any] = []
    if run_id:
        where.append("r.id=?")
        args.append(run_id)
    if event_id:
        where.append("r.event_id=?")
        args.append(event_id)
    if case_id:
        where.append("r.case_id=?")
        args.append(case_id)
    sql = "SELECT r.* FROM agent_runs r"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY r.created_at DESC LIMIT ?"
    fetch_limit = limit * 3 if user and user.get("role") == "officer" else limit
    args.append(fetch_limit)
    with case_store.read_conn() as conn:
        raw_runs = [dict(row) for row in conn.execute(sql, args).fetchall()]
        runs: list[dict] = []
        for run in raw_runs:
            if user is not None and run.get("case_id"):
                try:
                    case_store.get_case(run["case_id"], user)
                except (LookupError, PermissionError):
                    continue
            calls = conn.execute(
                "SELECT sequence_no, tool_name, role, arguments_redacted, result_summary, ok, error_code, "
                "elapsed_ms, created_at FROM agent_tool_calls WHERE agent_run_id=? "
                "ORDER BY sequence_no",
                (run["id"],),
            ).fetchall()
            run["tool_calls"] = [dict(call) for call in calls]
            runs.append(run)
            if len(runs) >= limit:
                break
    return {
        "count": len(runs),
        "runs": runs,
        "note": "只记录平台本地 Agent 运行；AgentArts 平台侧轨迹需在控制台导出后另行归档。",
    }


def save_event_assist(brief: dict) -> None:
    with case_store.write_conn() as conn:
        conn.execute(
            "INSERT INTO event_assists(run_id,event_id,brief_json,created_at) VALUES(?,?,?,?)",
            (brief["agent_run_id"], brief["event_id"], json.dumps(brief, ensure_ascii=False),
             datetime.now(timezone.utc).isoformat(timespec="microseconds")),
        )


def get_event_assist(event_id: str, run_id: str | None = None) -> dict | None:
    sql = "SELECT brief_json FROM event_assists WHERE event_id=?"
    params = [event_id]
    if run_id is not None:
        sql += " AND run_id=?"
        params.append(run_id)
    with case_store.read_conn() as conn:
        row = conn.execute(sql + " ORDER BY created_at DESC, run_id DESC LIMIT 1", params).fetchone()
    return json.loads(row["brief_json"]) if row else None


def record_review_feedback(
    actor: dict,
    verdict: str,
    reason_code: str,
    event_id: str | None = None,
    case_id: str | None = None,
    note: str | None = None,
    evidence_ids: list[str] | None = None,
    evidence_hashes: list[str] | None = None,
    kb_candidate: bool = False,
    assist_run_id: str | None = None,
    assessment: str | None = None,
) -> dict:
    if verdict not in VERDICTS:
        raise ValueError("复核结论只能是 confirmed/excluded/inconclusive")
    if reason_code not in REASON_CODES:
        raise ValueError("原因码不在受控列表：" + "、".join(REASON_CODES))
    if actor.get("role") not in ("admin", "reviewer"):
        raise PermissionError("只有审核员/管理员可以提交复核反馈")
    if not event_id and not case_id:
        raise ValueError("必须提供 event_id 或 case_id")
    created = now_iso()
    feedback_id = "FB-" + uuid.uuid4().hex[:12].upper()
    with case_store.write_conn() as conn:
        if assist_run_id is not None or assessment is not None:
            ref = conn.execute("SELECT a.brief_json, e.run_id FROM event_assists a "
                               "JOIN warning_events e ON e.event_id=a.event_id "
                               "WHERE a.run_id=? AND a.event_id=?",
                               (assist_run_id, event_id)).fetchone()
            brief = json.loads(ref["brief_json"]) if ref else {}
            if (not ref or brief.get("source_run_id") != ref["run_id"]
                    or assessment not in ("helpful", "needs_correction")
                    or brief.get("gate") not in ("gap_stop", "retain", "exclude", "need_more")):
                raise ValueError("只能评价本事件已核对来源的判读记录")
            if assessment == "needs_correction" and not (note or "").strip():
                raise ValueError("请说明哪项建议需要纠正")
        if case_id:
            case = conn.execute("SELECT id, warning_event_id FROM cases WHERE id=?", (case_id,)).fetchone()
            if not case:
                raise LookupError("案件不存在")
            if assist_run_id and case["warning_event_id"] != event_id:
                raise ValueError("反馈案件与判读事件不匹配")
            event_id = event_id or case["warning_event_id"]
        if event_id:
            event = conn.execute("SELECT event_id FROM warning_events WHERE event_id=?", (event_id,)).fetchone()
            if not event:
                raise LookupError("预警事件不存在")
        conn.execute(
            "INSERT INTO review_feedback(id, event_id, case_id, verdict, reason_code, note, "
            "evidence_ids, evidence_hashes, reviewer_id, reviewer_name, reviewed_at, kb_candidate, "
            "curated_by, curated_at, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                feedback_id,
                event_id,
                case_id,
                verdict,
                reason_code,
                (note or "")[:2000] or None,
                json.dumps(evidence_ids or [], ensure_ascii=False),
                json.dumps(evidence_hashes or [], ensure_ascii=False),
                actor.get("id"),
                actor.get("display_name") or actor.get("username"),
                created,
                1 if kb_candidate else 0,
                None,
                None,
                created,
            ),
        )
        if assist_run_id:
            conn.execute("INSERT INTO feedback_assist_refs(feedback_id,assist_run_id,assessment) "
                         "VALUES(?,?,?)", (feedback_id, assist_run_id, assessment))
        case_store.audit(
            conn,
            actor,
            "record_review_feedback",
            "warning_event" if event_id else "case",
            event_id or case_id,
            {"feedback_id": feedback_id, "verdict": verdict, "reason_code": reason_code},
        )
        row = conn.execute("SELECT * FROM review_feedback WHERE id=?", (feedback_id,)).fetchone()
    return {**dict(row), "assist_run_id": assist_run_id, "assessment": assessment}


def list_review_feedback(event_id: str | None = None, case_id: str | None = None,
                         limit: int = 50) -> list[dict]:
    where: list[str] = []
    args: list[Any] = []
    if event_id:
        where.append("event_id=?")
        args.append(event_id)
    if case_id:
        where.append("case_id=?")
        args.append(case_id)
    sql = ("SELECT f.*, r.assist_run_id, r.assessment FROM review_feedback f "
           "LEFT JOIN feedback_assist_refs r ON r.feedback_id=f.id")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(max(1, min(int(limit or 50), 200)))
    with case_store.read_conn() as conn:
        rows = [dict(row) for row in conn.execute(sql, args).fetchall()]
    for row in rows:
        for key in ("evidence_ids", "evidence_hashes"):
            try:
                row[key] = json.loads(row.get(key) or "[]")
            except ValueError:
                row[key] = []
    return rows


def feedback_stats() -> dict:
    with case_store.read_conn() as conn:
        rows = conn.execute(
            "SELECT verdict, COUNT(*) AS n FROM review_feedback GROUP BY verdict"
        ).fetchall()
        by_reason = conn.execute(
            "SELECT reason_code, COUNT(*) AS n FROM review_feedback GROUP BY reason_code "
            "ORDER BY n DESC LIMIT 10"
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) AS n FROM review_feedback").fetchone()["n"]
        pending_curation = conn.execute(
            "SELECT COUNT(*) AS n FROM review_feedback WHERE kb_candidate=0"
        ).fetchone()["n"]
    return {
        "total": int(total),
        "by_verdict": {row["verdict"]: int(row["n"]) for row in rows},
        "by_reason": {row["reason_code"]: int(row["n"]) for row in by_reason},
        "pending_curation": int(pending_curation),
        "note": "所有反馈均来自人工复核；进入反证库或评测集前仍需人工策展。",
    }


def event_timeline(event_id: str, user: dict | None = None) -> dict:
    event = get_warning_event(event_id)
    with case_store.read_conn() as conn:
        event_row = conn.execute(
            "SELECT created_at, first_seen_at, run_id FROM warning_events WHERE event_id=?",
            (event_id,),
        ).fetchone()
        run = conn.execute(
            "SELECT run_id, product, region, source_as_of, model_version, status, candidate_count "
            "FROM warning_runs WHERE run_id=?",
            (event_row["run_id"],),
        ).fetchone()
        case_row = conn.execute(
            "SELECT * FROM cases WHERE warning_event_id=?", (event_id,)
        ).fetchone()
        items: list[dict] = [
            {
                "at": event_row["created_at"],
                "kind": "event_registered",
                "title": "预警事件入库",
                "detail": f"运行 {event_row['run_id']} · 观测状态 {event.get('observation_status')}",
            }
        ]
        if run and run["source_as_of"]:
            items.append(
                {
                    "at": event_row["first_seen_at"] or event_row["created_at"],
                    "kind": "analysis_run",
                    "title": "遥感分析运行",
                    "detail": f"{run['product']} · {run['source_as_of']} · {run['model_version']}",
                }
            )
        for review in _review_rows(conn, event_id):
            items.append(
                {
                    "at": review["created_at"],
                    "kind": "warning_review",
                    "title": f"人工研判：{review['decision']}",
                    "detail": review.get("note") or review.get("basis") or "",
                    "actor": review.get("reviewer_name"),
                }
            )
        case = None
        if case_row:
            case = dict(case_row)
            try:
                allowed = bool(user) and case_store.can_view(user, case)
            except Exception:
                allowed = False
            if not allowed:
                case = {"id": case_row["id"], "case_no": case_row["case_no"], "status": case_row["status"]}
            else:
                items.append(
                    {
                        "at": case_row["created_at"],
                        "kind": "case_created",
                        "title": f"创建案件 {case_row['case_no']}",
                        "detail": f"来源 {event_id} · 快照冻结于建案时刻",
                        "actor": None,
                    }
                )
                for task in conn.execute(
                    "SELECT title, status, created_at, assignee_name FROM tasks WHERE case_id=? "
                    "ORDER BY created_at",
                    (case_row["id"],),
                ).fetchall():
                    items.append(
                        {
                            "at": task["created_at"],
                            "kind": "task",
                            "title": f"任务：{task['title']}",
                            "detail": f"{task['status']} · {task['assignee_name'] or '未指派'}",
                        }
                    )
                for ev in conn.execute(
                    "SELECT filename, sha256, created_at FROM evidence WHERE case_id=? ORDER BY created_at",
                    (case_row["id"],),
                ).fetchall():
                    items.append(
                        {
                            "at": ev["created_at"],
                            "kind": "evidence",
                            "title": f"证据上传：{ev['filename']}",
                            "detail": f"SHA-256 {(ev['sha256'] or '')[:16]}…",
                        }
                    )
                verification = conn.execute(
                    "SELECT verdict, verified_at, verified_by_name, note FROM verifications WHERE case_id=?",
                    (case_row["id"],),
                ).fetchone()
                if verification:
                    items.append(
                        {
                            "at": verification["verified_at"],
                            "kind": "verification",
                            "title": f"复核结论：{verification['verdict']}",
                            "detail": verification["note"] or "",
                            "actor": verification["verified_by_name"],
                        }
                    )
        for run_row in conn.execute(
            "SELECT id, platform, workflow_name, status, elapsed_ms, created_at FROM agent_runs "
            "WHERE event_id=? ORDER BY created_at",
            (event_id,),
        ).fetchall():
            items.append(
                {
                    "at": run_row["created_at"],
                    "kind": "agent_run",
                    "title": f"Agent 运行：{run_row['workflow_name'] or run_row['platform']}",
                    "detail": f"{run_row['status']} · {run_row['elapsed_ms'] or 0} ms · {run_row['id']}",
                }
            )
        for fb in conn.execute(
            "SELECT f.verdict, f.reason_code, f.reviewed_at, f.created_at, r.assist_run_id, r.assessment "
            "FROM review_feedback f LEFT JOIN feedback_assist_refs r ON r.feedback_id=f.id "
            "WHERE f.event_id=? ORDER BY f.created_at",
            (event_id,),
        ).fetchall():
            items.append(
                {
                    "at": fb["reviewed_at"] or fb["created_at"],
                    "kind": "feedback",
                    "title": f"复核反馈：{fb['verdict']}",
                    "detail": f"原因码 {fb['reason_code']}" + (
                        f" · {'建议有帮助' if fb['assessment'] == 'helpful' else '建议需纠正'}"
                        f" · {fb['assist_run_id']}" if user and fb["assist_run_id"] else ""),
                }
            )
        if user:
            for mem in conn.execute(
                "SELECT id, source_feedback_id, version, active, created_at, curated_by "
                "FROM agent_episodic_memory WHERE event_id=?", (event_id,),
            ).fetchall():
                items.append({
                    "at": mem["created_at"], "kind": "memory_curated", "title": "人工反馈已策展",
                    "detail": f"{mem['source_feedback_id']} → {mem['id']} · {mem['version']} · "
                              + ("当前可检索" if mem["active"] else "当前已停用"),
                    "actor": mem["curated_by"],
                })
    items.sort(key=lambda item: item.get("at") or "")
    return {
        "event_id": event_id,
        "run_id": event_row["run_id"],
        "case": case,
        "items": items,
        "counts": {
            "reviews": sum(1 for item in items if item["kind"] == "warning_review"),
            "agent_runs": sum(1 for item in items if item["kind"] == "agent_run"),
            "evidence": sum(1 for item in items if item["kind"] == "evidence"),
        },
        "note": "时间线只汇总平台已登记的事实；未发生的环节不会补造记录。",
    }


def warning_stats() -> dict:
    with case_store.read_conn() as conn:
        events = conn.execute("SELECT COUNT(*) AS n FROM warning_events").fetchone()["n"]
        linked = conn.execute(
            "SELECT COUNT(*) AS n FROM cases WHERE warning_event_id IS NOT NULL"
        ).fetchone()["n"]
        by_disposition = conn.execute(
            "SELECT disposition_status, COUNT(*) AS n FROM warning_events GROUP BY disposition_status"
        ).fetchall()
        runs = conn.execute("SELECT COUNT(*) AS n FROM warning_runs").fetchone()["n"]
    return {
        "events": int(events),
        "linked_cases": int(linked),
        "runs": int(runs),
        "by_disposition": {row["disposition_status"]: int(row["n"]) for row in by_disposition},
        "feedback": feedback_stats(),
    }


# ---------------------------------------------------------------- 持续学习记忆

CURATION_ROLES = ("admin", "reviewer")
CURATABLE_VERDICTS = ("confirmed", "excluded")
REGION_BY_PREFIX = {"YT": "yantai", "HZ": "hengzhou"}


def _event_region(event_id: str | None) -> str:
    prefix = str(event_id or "")[:2].upper()
    return REGION_BY_PREFIX.get(prefix, "yantai")


def _memory_row(row: db.Row | dict) -> dict:
    item = dict(row)
    for key in ("features_json", "evidence_hashes_json"):
        try:
            item[key.replace("_json", "")] = json.loads(item.get(key) or "{}")
        except ValueError:
            item[key.replace("_json", "")] = {}
        item.pop(key, None)
    item["active"] = bool(item.get("active", 1))
    return item


def curate_feedback_to_memory(
    feedback_id: str,
    curator_user: dict,
    title: str | None = None,
    exclusion_rule: str | None = None,
    features: dict | None = None,
    version: str | None = None,
) -> dict:
    """把人工复核反馈晋升为可检索的记忆条目（受控、可回滚、有审计）。"""
    if curator_user.get("role") not in CURATION_ROLES:
        raise PermissionError("只有审核员/管理员可以策展知识记忆")
    with case_store.write_conn() as conn:
        fb = conn.execute("SELECT * FROM review_feedback WHERE id=?", (feedback_id,)).fetchone()
        if not fb:
            raise LookupError("复核反馈不存在")
        if fb["verdict"] not in CURATABLE_VERDICTS:
            raise ValueError("只有 confirmed/excluded 反馈可以晋升；inconclusive 留在反馈表")
        exists = conn.execute(
            "SELECT id, active FROM agent_episodic_memory WHERE source_feedback_id=?", (feedback_id,)
        ).fetchone()
        if exists:
            if exists["active"]:
                raise ValueError(f"该反馈已策展为 {exists['id']}")
            conn.execute("DELETE FROM agent_episodic_memory WHERE id=?", (exists["id"],))
        event_id = fb["event_id"]
        if not event_id and fb["case_id"]:
            case = conn.execute(
                "SELECT warning_event_id FROM cases WHERE id=?", (fb["case_id"],)
            ).fetchone()
            event_id = case["warning_event_id"] if case else None
        event = None
        if event_id:
            event = conn.execute(
                "SELECT * FROM warning_events WHERE event_id=?", (event_id,)
            ).fetchone()
        region = _event_region(event_id)
        domain = event["domain"] if event else None
        if features is None:
            features = {
                "event_id": event_id,
                "case_id": fb["case_id"],
                "domain": domain,
                "area_ha": event["area_ha"] if event else None,
                "observation_status": event["observation_status"] if event else None,
                "reason_code": fb["reason_code"],
                "verdict": fb["verdict"],
                "note": fb["note"],
            }
        final_title = (
            title or (event["title"] if event else None) or fb["note"]
            or f"{region} {fb['reason_code']} 记忆"
        ).strip()[:160]
        memory_id = "MEM-" + uuid.uuid4().hex[:12].upper()
        curated_at = now_iso()
        final_version = (version or f"mem-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M')}").strip()
        conn.execute(
            "INSERT INTO agent_episodic_memory(id, source_feedback_id, region, domain, event_id, "
            "case_id, title, verdict, reason_code, features_json, exclusion_rule, "
            "evidence_hashes_json, version, curated_by, active, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                memory_id,
                feedback_id,
                region,
                domain,
                event_id,
                fb["case_id"],
                final_title,
                fb["verdict"],
                fb["reason_code"],
                json.dumps(features, ensure_ascii=False, default=str),
                (exclusion_rule or "")[:500] or None,
                fb["evidence_hashes"] or "[]",
                final_version,
                str(curator_user.get("username") or curator_user.get("id") or "unknown"),
                1,
                curated_at,
            ),
        )
        conn.execute(
            "UPDATE review_feedback SET kb_candidate=1, curated_by=?, curated_at=? WHERE id=?",
            (str(curator_user.get("username") or curator_user.get("id") or "unknown"), curated_at, feedback_id),
        )
        case_store.audit(
            conn,
            curator_user,
            "curate_feedback_to_memory",
            "agent_episodic_memory",
            memory_id,
            {"feedback_id": feedback_id, "version": final_version, "verdict": fb["verdict"]},
        )
        row = conn.execute("SELECT * FROM agent_episodic_memory WHERE id=?", (memory_id,)).fetchone()
    return _memory_row(row)


def list_episodic_memories(region: str | None = None, active_only: bool = True,
                           limit: int = 50) -> list[dict]:
    where: list[str] = []
    args: list[Any] = []
    if active_only:
        where.append("active=1")
    if region:
        where.append("region=?")
        args.append(region)
    sql = "SELECT * FROM agent_episodic_memory"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(max(1, min(int(limit or 50), 200)))
    with case_store.read_conn() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [_memory_row(row) for row in rows]


def deactivate_memory_version(version: str) -> int:
    """回滚：整版记忆下线，保留审计痕迹并允许反馈重新策展；返回影响条数。"""
    with case_store.write_conn() as conn:
        rows = conn.execute(
            "SELECT source_feedback_id FROM agent_episodic_memory WHERE version=? AND active=1",
            (version,),
        ).fetchall()
        cur = conn.execute(
            "UPDATE agent_episodic_memory SET active=0 WHERE version=? AND active=1", (version,)
        )
        for row in rows:
            conn.execute(
                "UPDATE review_feedback SET curated_by=NULL, curated_at=NULL WHERE id=?",
                (row["source_feedback_id"],),
            )
        return int(cur.rowcount or 0)


def learning_metrics() -> dict:
    with case_store.read_conn() as conn:
        total = conn.execute("SELECT COUNT(*) AS n FROM agent_episodic_memory").fetchone()["n"]
        active = conn.execute(
            "SELECT COUNT(*) AS n FROM agent_episodic_memory WHERE active=1"
        ).fetchone()["n"]
        by_region = conn.execute(
            "SELECT region, COUNT(*) AS n FROM agent_episodic_memory WHERE active=1 GROUP BY region"
        ).fetchall()
        by_verdict = conn.execute(
            "SELECT verdict, COUNT(*) AS n FROM agent_episodic_memory WHERE active=1 GROUP BY verdict"
        ).fetchall()
        versions = conn.execute(
            "SELECT version, COUNT(*) AS n, MAX(created_at) AS last_at FROM agent_episodic_memory "
            "WHERE active=1 GROUP BY version ORDER BY last_at DESC LIMIT 10"
        ).fetchall()
        pending = conn.execute(
            "SELECT COUNT(*) AS n FROM review_feedback WHERE verdict IN ('confirmed','excluded') "
            "AND curated_at IS NULL"
        ).fetchone()["n"]
        last = conn.execute(
            "SELECT MAX(curated_at) AS ts FROM review_feedback WHERE curated_at IS NOT NULL"
        ).fetchone()["ts"]
        feedback_total = conn.execute("SELECT COUNT(*) AS n FROM review_feedback").fetchone()["n"]
    return {
        "memory_total": int(total),
        "memory_active": int(active),
        "by_region": {row["region"]: int(row["n"]) for row in by_region},
        "by_verdict": {row["verdict"]: int(row["n"]) for row in by_verdict},
        "versions": [
            {"version": row["version"], "count": int(row["n"]), "last_at": row["last_at"]}
            for row in versions
        ],
        "pending_curation": int(pending),
        "feedback_total": int(feedback_total),
        "last_curated_at": last,
        "activation_rule": "仅 confirmed/excluded 的人工复核反馈可晋升；整版可回滚；不训练模型权重。",
    }
