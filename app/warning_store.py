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
from datetime import datetime, timedelta, timezone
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
CREATE INDEX IF NOT EXISTS idx_warning_events_run_priority
    ON warning_events(run_id, priority);
CREATE INDEX IF NOT EXISTS idx_warning_events_status_priority
    ON warning_events(disposition_status, priority);

CREATE TABLE IF NOT EXISTS warning_reviews (
    id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL REFERENCES warning_events(event_id) ON DELETE CASCADE,
    case_id TEXT,
    decision TEXT NOT NULL,
    note TEXT,
    basis TEXT,
    reviewer_id INTEGER,
    reviewer_name TEXT,
    idempotency_key TEXT,
    snapshot_digest TEXT,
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
CREATE INDEX IF NOT EXISTS idx_agent_runs_session ON agent_runs(session_id, created_at);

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

CREATE TABLE IF NOT EXISTS review_plans (
    plan_id TEXT PRIMARY KEY,
    release_id TEXT,
    run_id TEXT,
    snapshot_digest TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    workflow_version TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'draft',
    budget_json TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    idempotency_key TEXT,
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_review_plans_run ON review_plans(run_id, created_at);

CREATE TABLE IF NOT EXISTS review_plan_versions (
    plan_id TEXT NOT NULL REFERENCES review_plans(plan_id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    status TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    created_by TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (plan_id, version)
);

CREATE TABLE IF NOT EXISTS material_review_acks (
    ack_id TEXT PRIMARY KEY,
    change_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    note TEXT,
    version INTEGER NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    actor_id TEXT,
    actor_name TEXT,
    expected_version INTEGER,
    request_digest TEXT,
    region TEXT,
    run_id TEXT,
    execution_id TEXT,
    snapshot_digest TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_material_acks_target
    ON material_review_acks(change_id, event_id, version);

CREATE TABLE IF NOT EXISTS review_receipts (
    receipt_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL REFERENCES review_plans(plan_id) ON DELETE CASCADE,
    action_id TEXT NOT NULL,
    evidence_version TEXT NOT NULL,
    source_class TEXT NOT NULL,
    captured_at TEXT,
    provider_date TEXT,
    outcomes_json TEXT NOT NULL,
    actual_resources_json TEXT NOT NULL,
    actor_id TEXT,
    actor_name TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(plan_id, action_id, evidence_version)
);

CREATE INDEX IF NOT EXISTS idx_review_receipts_plan ON review_receipts(plan_id, created_at);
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


def _bump_events_version() -> None:
    """递增事件版本号；所有 worker 的 overview/events 派生缓存立即失效。"""
    try:
        from app import cache

        cache.bump_version("yantai:events")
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


def _ensure_material_ack_schema(conn) -> None:
    """06：存量库增量迁移。加列、查重、建唯一约束；不完整或有重复时停止。"""
    if db.is_postgres():
        return
    info = conn.execute("PRAGMA table_info(material_review_acks)").fetchall()
    columns = {str(row[1]) for row in info}
    if not columns:
        return
    required = {"request_digest": "TEXT", "region": "TEXT", "run_id": "TEXT",
                "expected_version": "INTEGER", "execution_id": "TEXT",
                "snapshot_digest": "TEXT"}
    for name, kind in required.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE material_review_acks ADD COLUMN {name} {kind}")
    duplicates = conn.execute(
        "SELECT change_id, event_id, COALESCE(region,'') AS region, "
        "COALESCE(run_id,'') AS run_id, version, COUNT(*) AS n "
        "FROM material_review_acks "
        "GROUP BY change_id, event_id, COALESCE(region,''), "
        "COALESCE(run_id,''), version HAVING n > 1").fetchall()
    if duplicates:
        detail = [dict(zip(("change_id", "event_id", "region", "run_id",
                            "version", "n"), row)) for row in duplicates]
        raise RuntimeError("material_review_acks 存在同版本重复记录，需人工处理："
                           + json.dumps(detail, ensure_ascii=False))
    conn.execute("DROP INDEX IF EXISTS uq_material_acks_version")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_material_acks_version "
        "ON material_review_acks(change_id, event_id, COALESCE(region,''), "
        "COALESCE(run_id,''), version)")


def _ensure_warning_review_schema(conn) -> None:
    """单事件研判的幂等键与快照列；旧库增量补列。"""
    if db.is_postgres():
        return
    info = conn.execute("PRAGMA table_info(warning_reviews)").fetchall()
    columns = {str(row[1]) for row in info}
    if not columns:
        return
    for name, kind in (("idempotency_key", "TEXT"), ("snapshot_digest", "TEXT")):
        if name not in columns:
            conn.execute(f"ALTER TABLE warning_reviews ADD COLUMN {name} {kind}")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_warning_reviews_idem "
        "ON warning_reviews(event_id, idempotency_key) "
        "WHERE idempotency_key IS NOT NULL")


def init_db() -> None:
    """建表 + 幂等迁移；在 case_store.init_db() 之后调用。"""
    with case_store.write_conn(lock_key=db.PG_LOCK_KEY + 2) as conn:
        conn.executescript(db.postgres_schema(SCHEMA) if db.is_postgres() else SCHEMA)
        _ensure_case_columns(conn)
        _ensure_agent_columns(conn)
        _ensure_material_ack_schema(conn)
        _ensure_warning_review_schema(conn)
        _ensure_release_sync_schema(conn)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_cases_warning_event ON cases(warning_event_id)"
        )


def _ensure_release_sync_schema(conn) -> None:
    """发布事务与数据库写入的绑定标记：恢复时据此确认库内阶段。

    标记必须与事件行在同一个事务里提交，否则“库已写、日志未写”无法判定。
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS release_sync_marks ("
        "txn_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, slot TEXT, "
        "event_ids TEXT NOT NULL, written_at TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_release_sync_marks_run "
        "ON release_sync_marks(run_id)"
    )


def get_release_sync_mark(txn_id: str) -> dict | None:
    if not txn_id:
        return None
    with case_store.read_conn() as conn:
        row = conn.execute("SELECT * FROM release_sync_marks WHERE txn_id=?",
                           (str(txn_id),)).fetchone()
    if not row:
        return None
    item = dict(row)
    try:
        item["event_ids"] = json.loads(item.get("event_ids") or "[]")
    except ValueError:
        item["event_ids"] = []
    return item


def count_release_rows(run_id: str) -> dict:
    """本批次在库内的写入量：运行行 1 条 + 事件行若干。"""
    if not run_id:
        return {"run": 0, "events": 0}
    with case_store.read_conn() as conn:
        run = conn.execute("SELECT 1 FROM warning_runs WHERE run_id=? LIMIT 1",
                           (str(run_id),)).fetchone()
        events = conn.execute("SELECT COUNT(*) AS n FROM warning_events WHERE run_id=?",
                              (str(run_id),)).fetchone()
    count = 0
    if events is not None:
        count = int(dict(events).get("n") or 0) if isinstance(events, dict) \
            else int(events[0] or 0)
    return {"run": 1 if run else 0, "events": count}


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
    with case_store.write_conn() as conn:
        row = _upsert_warning_run_conn(
            conn, run_id=run_id, product=product, region=region,
            source_as_of=source_as_of, model_version=model_version,
            input_manifest=input_manifest, status=status,
            candidate_count=candidate_count, started_at=started_at,
            finished_at=finished_at, error_message=error_message,
            created=created)
    return dict(row)


def _upsert_warning_run_conn(
    conn,
    *,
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
    created: str | None = None,
):
    """运行行 upsert 的连接内版本：与事件行、事务标记同事务提交。"""
    created = created or now_iso()
    payload = json.dumps(input_manifest or {}, ensure_ascii=False)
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
    return conn.execute("SELECT * FROM warning_runs WHERE run_id=?", (run_id,)).fetchone()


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


def snapshot_warning_rows(event_ids: list[str], run_id: str) -> dict:
    """T4：发布前冻结受影响事件行与运行行，供失败回滚精确恢复。

    row_versions 记录快照时的 updated_at，补偿前用它核对行是否被后续改动。
    """
    ids = [str(item) for item in event_ids if item]
    with case_store.read_conn() as conn:
        events = {}
        for event_id in ids:
            row = conn.execute(
                "SELECT * FROM warning_events WHERE event_id=?", (event_id,)
            ).fetchone()
            if row:
                events[event_id] = dict(row)
        run = conn.execute(
            "SELECT * FROM warning_runs WHERE run_id=?", (run_id,)
        ).fetchone()
    return {"events": events, "run": dict(run) if run else None,
            "event_ids": ids, "run_id": run_id,
            "row_versions": {key: str(value.get("updated_at") or "")
                             for key, value in events.items()}}


def restore_warning_rows(snapshot: dict, *, expect: dict | None = None,
                         txn_id: str | None = None) -> None:
    """按快照恢复：已有事件还原原行，本次新增事件删除并清理运行行。

    expect 给出本事务写入时的 updated_at；实际行已被后续人工写入或新批次
    改动时抛 RecoveryConflict，绝不覆盖新回执。
    """
    if not isinstance(snapshot, dict):
        return
    ids = [str(item) for item in snapshot.get("event_ids") or [] if item]
    run_id = str(snapshot.get("run_id") or "")
    rows = snapshot.get("events") or {}
    expect = {str(key): str(value) for key, value in (expect or {}).items() if value}
    with case_store.write_conn() as conn:
        for event_id in ids:
            row = rows.get(event_id)
            current = conn.execute(
                "SELECT * FROM warning_events WHERE event_id=?", (event_id,)
            ).fetchone()
            if current is not None and expect.get(event_id):
                current_map = dict(current)
                if str(current_map.get("updated_at") or "") != expect[event_id]:
                    raise RecoveryConflict(
                        f"事件 {event_id} 已被后续写入修改，拒绝覆盖")
            if row:
                cols = list(row.keys())
                if current is not None and dict(current) == {key: row[key] for key in cols}:
                    continue
                # 逐行按主键回写：先删同 event_id 行再插原行，保留其余批次行。
                conn.execute("DELETE FROM warning_events WHERE event_id=?",
                             (event_id,))
                conn.execute(
                    "INSERT INTO warning_events(" + ",".join(cols) + ") VALUES("
                    + ",".join("?" for _ in cols) + ")",
                    [row[col] for col in cols],
                )
            else:
                conn.execute(
                    "DELETE FROM warning_events WHERE event_id=? AND run_id=?",
                    (event_id, run_id),
                )
        if snapshot.get("run") is None and run_id:
            conn.execute("DELETE FROM warning_runs WHERE run_id=?", (run_id,))
        if txn_id:
            conn.execute("DELETE FROM release_sync_marks WHERE txn_id=?",
                         (str(txn_id),))


class RecoveryConflict(RuntimeError):
    """恢复冲突：现场已变化，必须人工处理，不得覆盖。"""


def sync_events(
    events: list[dict],
    run_id: str = "yt-events-2026-11-15",
    model_version: str = "yantai-evidence-v1",
    source_as_of: str = "2026-11-15",
    product: str = "yantai_curated_events",
    region: str = "烟台 P07 试点",
    input_manifest: dict | None = None,
    *,
    txn_id: str | None = None,
    slot: str | None = None,
) -> dict:
    """把分析侧事件快照写入 warning_runs / warning_events。

    已有研判的事件保留人工结论（activity_status/disposition_status），
    分析字段（几何、质量、面积、分数）每次同步刷新。

    传 txn_id 时运行行、事件行与完成标记在同一个 SQLite 事务提交：
    恢复时可用标记确认“库已写、日志未写”，不会重复扣账。
    """
    created = now_iso()
    event_ids: list[str] = []
    written = 0
    with case_store.write_conn() as conn:
        _upsert_warning_run_conn(
            conn,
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
            created=created,
        )
        for event in events:
            event_id = event.get("id")
            if not event_id:
                continue
            event_ids.append(str(event_id))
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
        if txn_id:
            conn.execute(
                "INSERT INTO release_sync_marks(txn_id, run_id, slot, event_ids, "
                "written_at, created_at) VALUES(?,?,?,?,?,?)",
                (str(txn_id), run_id, slot, json.dumps(event_ids, ensure_ascii=False),
                 created, created),
            )
    _invalidate_agent_cache()
    _bump_events_version()
    return {"run_id": run_id, "events": written, "event_ids": event_ids,
            "written_at": created}


def supersede_stale_events(
    keep_run_id: str,
    *,
    source_types: tuple[str, ...] = ("yantai_nrt", "yantai_multisource"),
) -> dict:
    """把旧批次的未研判 P1–P3 事件标记为已归档，保留人工研判记录。

    新批次重跑后，旧 run 的待研判记录不再进入当前 P1–P3 队列；已有人工
    研判/建案的事件一律跳过，只改自动生成且未研判的记录。
    """
    if not keep_run_id:
        return {"scanned": 0, "superseded": 0, "skipped_reviewed": 0}
    placeholders = ",".join("?" for _ in source_types)
    scanned = superseded = skipped = 0
    created = now_iso()
    with case_store.write_conn() as conn:
        rows = conn.execute(
            "SELECT event_id, priority, disposition_status, snapshot_json "
            "FROM warning_events WHERE run_id<>? AND priority IN ('P1','P2','P3') "
            f"AND source_type IN ({placeholders})",
            (keep_run_id, *source_types),
        ).fetchall()
        for row in rows:
            event_id = row["event_id"]
            scanned += 1
            review = conn.execute(
                "SELECT 1 FROM warning_reviews WHERE event_id=? LIMIT 1",
                (event_id,)).fetchone()
            if review:
                skipped += 1
                continue
            try:
                snapshot = json.loads(row["snapshot_json"] or "{}")
            except ValueError:
                snapshot = {}
            snapshot.setdefault("superseded_priority", row["priority"])
            snapshot["superseded_by_run"] = keep_run_id
            snapshot["superseded_at"] = created
            conn.execute(
                "UPDATE warning_events SET priority='Q', "
                "disposition_status='已归档（新批次替代）', snapshot_json=?, "
                "updated_at=? WHERE event_id=?",
                (json.dumps(snapshot, ensure_ascii=False, default=str),
                 created, event_id),
            )
            superseded += 1
    if superseded:
        _invalidate_agent_cache()
        _bump_events_version()
    return {"scanned": scanned, "superseded": superseded,
            "skipped_reviewed": skipped, "run_id": keep_run_id}


def list_warning_events(include_geometry: bool = True) -> list[dict]:
    with case_store.read_conn() as conn:
        rows = conn.execute("SELECT * FROM warning_events ORDER BY event_id").fetchall()
    return [_event_from_row(row, include_geometry=include_geometry) for row in rows]


def _event_from_row(row: db.Row, include_geometry: bool = True) -> dict:
    try:
        data = json.loads(row["snapshot_json"] or "{}")
    except ValueError:
        data = {}
    data = dict(data)
    if not include_geometry:
        # 列表/计数路径不返回大体积多边形，只保留中心点与 bbox。
        data.pop("geometry", None)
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
    *,
    idempotency_key: str | None = None,
    snapshot_digest: str | None = None,
    expected_version: int | None = None,
) -> dict:
    if decision not in DECISIONS:
        raise ValueError("研判结论只能是：" + "、".join(DECISIONS))
    if actor.get("role") not in REVIEW_ROLES:
        raise PermissionError("当前角色无权研判；仅管理员、指挥员、审核员可写入")
    lifecycle = DECISION_LIFECYCLE[decision]
    created = now_iso()
    review_id = "WREV-" + uuid.uuid4().hex[:10].upper()
    current_version = 0
    with case_store.write_conn() as conn:
        row = conn.execute("SELECT * FROM warning_events WHERE event_id=?", (event_id,)).fetchone()
        if not row:
            raise LookupError(f"预警事件不存在：{event_id}")
        # 幂等：同一操作者同一键同内容返回原回执；同键异内容/异人拒绝。
        if idempotency_key:
            existing = conn.execute(
                "SELECT * FROM warning_reviews WHERE event_id=? AND idempotency_key=?",
                (event_id, idempotency_key)).fetchone()
            if existing:
                item = dict(existing)
                if str(item.get("reviewer_id")) != str(actor.get("id")):
                    raise PermissionError("幂等键属于其他操作者，拒绝读取")
                if (item.get("decision") != decision
                        or (item.get("note") or None) != ((note or "").strip() or None)
                        or (item.get("basis") or None) != ((basis or "").strip() or None)):
                    raise ValueError("幂等键已用于不同内容，拒绝覆盖")
                item["reviewer"] = item.get("reviewer_name")
                item["reviewed_at"] = item.get("created_at")
                item["lifecycle"] = DECISION_LIFECYCLE.get(item.get("decision"))
                item["created"] = False
                return item
        count_row = conn.execute(
            "SELECT COUNT(*) AS n FROM warning_reviews WHERE event_id=?",
            (event_id,)).fetchone()
        current_version = int((dict(count_row) if count_row else {}).get("n") or 0)
        if expected_version is not None and int(expected_version) != current_version:
            raise ValueError(
                f"版本冲突：当前已有 {current_version} 条研判，提交前置版本 {expected_version}")
        case_row = conn.execute(
            "SELECT id FROM cases WHERE warning_event_id=?", (event_id,)
        ).fetchone()
        conn.execute(
            "INSERT INTO warning_reviews(id, event_id, case_id, decision, note, basis, "
            "reviewer_id, reviewer_name, idempotency_key, snapshot_digest, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                review_id,
                event_id,
                case_row["id"] if case_row else None,
                decision,
                (note or "")[:2000],
                (basis or "")[:2000],
                actor.get("id"),
                actor.get("display_name") or actor.get("username") or "未知用户",
                idempotency_key,
                snapshot_digest,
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
    _bump_events_version()
    item = dict(row)
    item["reviewer"] = item.get("reviewer_name")
    item["reviewed_at"] = item.get("created_at")
    item["lifecycle"] = lifecycle
    item["version"] = current_version + 1
    item["created"] = True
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


def list_case_refs_by_warning_events(
    event_ids: list[str] | None = None,
) -> dict[str, dict]:
    """单条 SQL 批量返回事件→案件摘要，替代逐条 N+1 查询。

    返回 {warning_event_id: case_brief}；event_ids 为空时返回全部已关联案件。
    """
    sql = (
        "SELECT c.id, c.case_no, c.title, c.status, c.assignee_name, "
        "c.created_at, c.updated_at, c.warning_event_id, "
        "(SELECT COUNT(*) FROM tasks t WHERE t.case_id=c.id) AS task_count, "
        "(SELECT COUNT(*) FROM evidence e WHERE e.case_id=c.id) AS evidence_count, "
        "(SELECT COUNT(*) FROM reviews r WHERE r.case_id=c.id) AS review_count, "
        "v.verdict, v.verified_at "
        "FROM cases c LEFT JOIN verifications v ON v.case_id=c.id "
        "WHERE c.warning_event_id IS NOT NULL"
    )
    params: tuple = ()
    if event_ids is not None:
        if not event_ids:
            return {}
        marks = ",".join("?" for _ in event_ids)
        sql += f" AND c.warning_event_id IN ({marks})"
        params = tuple(event_ids)
    with case_store.read_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    result: dict[str, dict] = {}
    for row in rows:
        item = dict(row)
        result[item.pop("warning_event_id")] = item
    return result


def _attach_highres_evidence(case_id: str, event_id: str, actor: dict,
                             event: dict) -> int:
    """建案时把已入 L7 的高分切片挂入证据链（SHA-256 由 add_evidence 记录）。"""
    try:
        from app import storage, yantai_layers

        entry = yantai_layers.active_entry("L7_highres_verify")
        if not entry:
            return 0
        base = Path(entry["directory"]) / "patches" / event_id
        if not base.is_dir():
            return 0
        meta = json.loads((base / "meta.json").read_text(encoding="utf-8"))
        patches = meta.get("patches") or {}
        center = meta.get("center_lonlat") or event.get("center_lonlat") or []
        lon, lat = (center[0], center[1]) if len(center) == 2 else (None, None)
        files = (
            ("before_hr.png", "before", "高分复核·变化前"),
            ("after_hr.png", "after", "高分复核·变化后"),
            ("side_by_side.png", None, "高分复核·前后并排"),
            ("preannotated.png", None, "机器预标注·仅作复核参考"),
        )
        attached = 0
        for name, role, note in files:
            path = base / name
            if not path.is_file():
                continue
            content = path.read_bytes()
            digest = hashlib.sha256(content).hexdigest()
            tmp = storage.new_temp()
            tmp.write_bytes(content)
            stored = storage.put_temp(case_id, f"highres_{event_id}_{name}",
                                      tmp, digest)
            captured = ((patches.get(role) or {}).get("capture_date")
                        if role else None) or event.get("observed_at")
            case_store.add_evidence(
                actor, case_id, None, f"highres_{event_id}_{name}", stored,
                digest, len(content), "image/png", captured, lon, lat,
                f"{note}；传感器/分辨率/拍摄日期烙印见图角",
            )
            attached += 1
        return attached
    except Exception:  # noqa: BLE001 - 证据附件失败不回滚建案
        return 0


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
    _attach_highres_evidence(case_id, event_id, actor, event)
    _invalidate_agent_cache()
    _bump_events_version()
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


def list_agent_sessions(user: dict | None = None, limit: int = 20) -> list[dict]:
    """按 session_id 汇总最近对话会话，遵循案件可见性权限。"""
    limit = max(1, min(int(limit or 20), 50))
    fetch_limit = limit * 6
    with case_store.read_conn() as conn:
        rows = conn.execute(
            "SELECT id, platform, status, session_id, event_id, case_id, input_summary, "
            "output_summary, elapsed_ms, created_at FROM agent_runs "
            "ORDER BY created_at DESC LIMIT ?",
            (fetch_limit,),
        ).fetchall()
    sessions: dict[str, dict] = {}
    for row in rows:
        item = dict(row)
        if user is not None and item.get("case_id"):
            try:
                case_store.get_case(item["case_id"], user)
            except (LookupError, PermissionError):
                continue
        sid = str(item.get("session_id") or "").strip() or item["id"]
        entry = sessions.get(sid)
        if entry is None:
            entry = {
                "session_id": sid,
                "latest_run_id": item["id"],
                "title": (item.get("input_summary") or "未命名会话")[:60],
                "event_id": item.get("event_id"),
                "case_id": item.get("case_id"),
                "platform": item.get("platform"),
                "status": item.get("status"),
                "turn_count": 0,
                "updated_at": item.get("created_at"),
            }
            sessions[sid] = entry
        entry["turn_count"] += 1
        if not entry["event_id"] and item.get("event_id"):
            entry["event_id"] = item.get("event_id")
        if not entry["case_id"] and item.get("case_id"):
            entry["case_id"] = item.get("case_id")
        if item.get("input_summary"):
            entry["title"] = item["input_summary"][:60]
    ordered = sorted(sessions.values(), key=lambda x: str(x.get("updated_at") or ""), reverse=True)
    return ordered[:limit]


def user_scoped_session_id(session_id: str | None, user: dict | None = None) -> str:
    """将 session_id 按当前登录用户隔离，防止不同用户复用相同 session_id 发生跨用户上下文泄露。"""
    sid = (session_id or "").strip()
    if not sid:
        return ""
    if user and not sid.startswith("u:"):
        uid = user.get("id")
        uname = str(user.get("username") or "").strip()
        ukey = str(uid) if uid not in (None, "") else uname
        if ukey:
            return f"u:{ukey}:{sid}"
    return sid


def get_agent_session_history(session_id: str, user: dict | None = None, limit: int = 20) -> dict:
    """读取单会话的运行历史与工具轨迹（按时间正序，严格隔离不同用户）。"""
    sid = (session_id or "").strip()
    if not sid:
        return {"session_id": "", "count": 0, "turns": []}
    scoped_sid = user_scoped_session_id(sid, user)
    limit = max(1, min(int(limit or 20), 40))
    with case_store.read_conn() as conn:
        raw_runs = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM agent_runs WHERE session_id=? ORDER BY created_at ASC LIMIT ?",
                (scoped_sid, limit * 2),
            ).fetchall()
        ]
        turns: list[dict] = []
        for run in raw_runs:
            if user is not None and run.get("case_id"):
                try:
                    case_store.get_case(run["case_id"], user)
                except (LookupError, PermissionError):
                    continue
            calls = conn.execute(
                "SELECT sequence_no, tool_name, role, arguments_redacted, result_summary, "
                "ok, error_code, elapsed_ms, created_at FROM agent_tool_calls "
                "WHERE agent_run_id=? ORDER BY sequence_no",
                (run["id"],),
            ).fetchall()
            run["tool_calls"] = [dict(call) for call in calls]
            turns.append(run)
            if len(turns) >= limit:
                break
    return {"session_id": sid, "count": len(turns), "turns": turns}


def get_session_context(session_id: str | None, user: dict | None = None, limit: int = 6) -> dict:
    """提取最近若干轮的对象与摘要，供多轮指代消解使用。"""
    sid = (session_id or "").strip()
    if not sid:
        return {"session_id": None, "turn_count": 0, "last_event_id": None, "last_case_id": None, "recent": []}
    history = get_agent_session_history(sid, user=user, limit=limit)
    turns = history.get("turns") or []
    last_event_id = None
    last_case_id = None
    recent = []
    for turn in turns[-limit:]:
        if turn.get("event_id"):
            last_event_id = turn["event_id"]
        if turn.get("case_id"):
            last_case_id = turn["case_id"]
        recent.append({
            "run_id": turn.get("id"),
            "event_id": turn.get("event_id"),
            "case_id": turn.get("case_id"),
            "input": (turn.get("input_summary") or "")[:160],
            "output": (turn.get("output_summary") or "")[:200],
            "status": turn.get("status"),
            "created_at": turn.get("created_at"),
        })
    return {
        "session_id": sid,
        "turn_count": len(turns),
        "last_event_id": last_event_id,
        "last_case_id": last_case_id,
        "recent": recent,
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


def export_review_feedback(since: str | None = None, until: str | None = None,
                           limit: int = 500) -> list[dict]:
    """导出需纠正/无法判定反馈（脱敏）：不含复核人姓名、附件与个人信息。"""
    sql = ("SELECT f.id AS feedback_id, f.event_id, f.verdict, f.reason_code, f.note, "
           "f.reviewed_at, e.run_id AS source_run_id, r.assist_run_id, r.assessment "
           "FROM review_feedback f "
           "LEFT JOIN warning_events e ON e.event_id=f.event_id "
           "LEFT JOIN feedback_assist_refs r ON r.feedback_id=f.id "
           "WHERE (r.assessment='needs_correction' OR f.verdict='inconclusive')")
    args: list[Any] = []
    if since:
        sql += " AND f.reviewed_at>=?"
        args.append(since)
    if until:
        sql += " AND f.reviewed_at<=?"
        args.append(until)
    sql += " ORDER BY f.reviewed_at DESC LIMIT ?"
    args.append(max(1, min(int(limit or 500), 2000)))
    with case_store.read_conn() as conn:
        return [dict(row) for row in conn.execute(sql, args).fetchall()]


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


def _percentile(values: list[int], q: float) -> int | None:
    vals = sorted(int(v) for v in values if v is not None)
    if not vals:
        return None
    pos = (len(vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(vals) - 1)
    return int(round(vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)))


def runtime_stats(days: int = 7) -> dict:
    """近 N 天智能体运行实况：只读聚合，不返回提问正文、会话号或凭据。"""
    days = max(1, min(int(days or 7), 30))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    with case_store.read_conn() as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT platform, status, elapsed_ms FROM agent_runs WHERE created_at>=?",
            (since,),
        ).fetchall()]
        tool_row = conn.execute(
            "SELECT COUNT(*) AS n FROM agent_tool_calls c "
            "JOIN agent_runs r ON r.id=c.agent_run_id WHERE r.created_at>=?",
            (since,),
        ).fetchone()
        tool_count = int(dict(tool_row)["n"] or 0) if tool_row else 0
    by_platform: dict[str, dict] = {}
    for row in rows:
        key = str(row.get("platform") or "unknown")
        item = by_platform.setdefault(key, {"runs": 0, "blocked": 0, "degraded": 0, "failed": 0})
        item["runs"] += 1
        status = row.get("status")
        if status in ("blocked", "degraded", "failed"):
            item[status] += 1
    latencies = [row.get("elapsed_ms") for row in rows]
    return {
        "window_days": days,
        "since": since,
        "total_runs": len(rows),
        "cloud_runs": sum(1 for r in rows if str(r.get("platform") or "").startswith("agentarts")),
        "local_runs": sum(1 for r in rows if r.get("platform") == "platform-local-workflow"),
        "blocked": sum(1 for r in rows if r.get("status") == "blocked"),
        "degraded": sum(1 for r in rows if r.get("status") == "degraded"),
        "failed": sum(1 for r in rows if r.get("status") == "failed"),
        "tool_calls": tool_count,
        "latency_ms": {"p50": _percentile(latencies, 0.5), "p95": _percentile(latencies, 0.95)},
        "by_platform": by_platform,
        "note": "仅统计本平台落库的智能体运行；云端控制台轨迹需另行导出归档。",
    }



# ------------------------------------------------------------ review plans
class PlanVersionConflict(ValueError):
    """确认时计划版本已过期。"""


class PlanStateError(ValueError):
    """计划当前状态不允许该操作。"""


def _actor_label(user: dict | None) -> str:
    if not user:
        return "system"
    return str(user.get("display_name") or user.get("username") or user.get("id") or "unknown")


def record_material_ack(*, change_id: str, event_id: str, decision: str,
                        note: str | None, expected_version: int,
                        idempotency_key: str, actor: dict | None,
                        region: str | None = None,
                        run_id: str | None = None,
                        execution_id: str | None = None,
                        snapshot_digest: str | None = None) -> dict:
    """人工更正影响确认：乐观版本 + 幂等键 + 请求摘要 + 操作者绑定。

    同一键同内容返回原 ack（不增版本）；同键异内容冲突；不同操作者
    不得读取他人记录。版本作用域在提供 region/run_id 时纳入。
    """
    now = now_iso()
    actor_id = str((actor or {}).get("id") or "")
    normalized = {
        "change_id": str(change_id), "event_id": str(event_id),
        "decision": str(decision), "note": (note or "").strip() or None,
        # expected_version 是本次请求的前置条件，参与请求摘要：
        # 原样重试（同版本）幂等返回原回执；同键改版本视为不同内容并拒绝。
        "expected_version": int(expected_version),
        "region": str(region or ""), "run_id": str(run_id or ""),
        "execution_id": str(execution_id or ""),
        "snapshot_digest": str(snapshot_digest or ""),
    }
    digest = hashlib.sha256(json.dumps(normalized, sort_keys=True,
                                       ensure_ascii=False).encode()).hexdigest()
    with case_store.write_conn() as conn:
        existing = conn.execute(
            "SELECT * FROM material_review_acks WHERE idempotency_key=?",
            (idempotency_key,)).fetchone()
        if existing:
            row = dict(existing)
            if str(row.get("actor_id") or "") != actor_id:
                raise ValueError("幂等键属于其他操作者，拒绝读取")
            if row.get("request_digest") and row["request_digest"] != digest:
                raise ValueError("幂等键已用于不同内容，拒绝覆盖")
            return {"ack": row, "created": False}
        where = "change_id=? AND event_id=?"
        params: list = [change_id, event_id]
        if region:
            where += " AND (region IS NULL OR region=?)"
            params.append(str(region))
        if run_id:
            where += " AND (run_id IS NULL OR run_id=?)"
            params.append(str(run_id))
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS current FROM material_review_acks "
            "WHERE " + where, tuple(params)).fetchone()
        current = int((dict(row) if row else {}).get("current") or 0)
        # 同一操作者对同一对象提交相同结论（含空备注）时，不新增版本：
        # 页面刷新后再次点击与双击都属于重复提交，只保留一条有效回执。
        latest = conn.execute(
            "SELECT * FROM material_review_acks WHERE " + where +
            " ORDER BY version DESC LIMIT 1", tuple(params)).fetchone()
        if latest:
            last = dict(latest)
            if (str(last.get("actor_id") or "") == actor_id
                    and str(last.get("decision")) == str(decision)
                    and (last.get("note") or None) == normalized["note"]):
                return {"ack": last, "created": False}
        if int(expected_version) != current:
            raise ValueError(f"版本冲突：当前版本 {current}，提交版本 {expected_version}")
        ack = {
            "ack_id": uuid.uuid4().hex,
            "change_id": change_id,
            "event_id": event_id,
            "decision": decision,
            "note": normalized["note"],
            "version": current + 1,
            "idempotency_key": idempotency_key,
            "actor_id": actor_id,
            "actor_name": _actor_label(actor),
            "expected_version": int(expected_version),
            "request_digest": digest,
            "region": str(region or "") or None,
            "run_id": str(run_id or "") or None,
            "execution_id": str(execution_id or "") or None,
            "snapshot_digest": str(snapshot_digest or "") or None,
            "created_at": now,
        }
        columns = ", ".join(ack)
        marks = ", ".join("?" for _ in ack)
        try:
            conn.execute(
                f"INSERT INTO material_review_acks ({columns}) VALUES ({marks})",
                tuple(ack.values()))
        except Exception as exc:  # noqa: BLE001 - 并发同版本只允许一次
            if "UNIQUE" in str(exc).upper():
                raise ValueError("版本冲突：并发提交同一前置版本") from exc
            raise
    return {"ack": ack, "created": True}


def list_material_acks(change_id: str | None = None,
                       event_id: str | None = None) -> list[dict]:
    sql = "SELECT * FROM material_review_acks"
    clauses = []
    params: list = []
    if change_id:
        clauses.append("change_id=?")
        params.append(change_id)
    if event_id:
        clauses.append("event_id=?")
        params.append(event_id)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at"
    with case_store.read_conn() as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    return [dict(row) for row in rows]


def _plan_row(conn: db.Connection, plan_id: str) -> Any:
    return conn.execute(
        "SELECT * FROM review_plans WHERE plan_id=?", (plan_id,)
    ).fetchone()


def create_review_plan(plan: dict, snapshot: dict, actor: dict | None) -> dict:
    """写入草案与第 1 版；快照不可变，后续版本只改 plan_json。"""
    now = now_iso()
    plan = dict(plan)
    plan.setdefault("created_at", now)
    plan["created_by"] = _actor_label(actor)
    text = json.dumps(plan, ensure_ascii=False)
    snap = json.dumps(snapshot, ensure_ascii=False)
    with case_store.write_conn(lock_key=db.PG_LOCK_KEY + 5) as conn:
        conn.execute(
            "INSERT INTO review_plans (plan_id, release_id, run_id, snapshot_digest,"
            " snapshot_json, policy_version, workflow_version, version, status,"
            " budget_json, plan_json, idempotency_key, created_by, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                plan["plan_id"], plan.get("release_id"), plan.get("run_id"),
                plan["snapshot_digest"], snap, plan["policy_version"],
                plan["workflow_version"], int(plan.get("version") or 1),
                plan.get("status") or "draft",
                json.dumps(plan.get("budget") or {}, ensure_ascii=False),
                text, None, _actor_label(actor), now, now,
            ),
        )
        conn.execute(
            "INSERT INTO review_plan_versions (plan_id, version, status, plan_json,"
            " created_by, created_at) VALUES (?,?,?,?,?,?)",
            (plan["plan_id"], int(plan.get("version") or 1),
             plan.get("status") or "draft", text, _actor_label(actor), now),
        )
    return get_review_plan(plan["plan_id"], include_snapshot=True)


def get_review_plan(plan_id: str, version: int | None = None,
                    *, include_snapshot: bool = False) -> dict:
    with case_store.read_conn() as conn:
        row = _plan_row(conn, plan_id)
        if not row:
            raise LookupError("补查计划不存在")
        record = dict(row)
        plan = json.loads(record["plan_json"])
        if version is not None and int(version) != int(record["version"]):
            vrow = conn.execute(
                "SELECT * FROM review_plan_versions WHERE plan_id=? AND version=?",
                (plan_id, int(version)),
            ).fetchone()
            if not vrow:
                raise LookupError("该计划版本不存在")
            plan = json.loads(dict(vrow)["plan_json"])
        versions = [dict(r) for r in conn.execute(
            "SELECT version, status, created_by, created_at FROM review_plan_versions"
            " WHERE plan_id=? ORDER BY version", (plan_id,),
        ).fetchall()]
        receipts = [dict(r) for r in conn.execute(
            "SELECT * FROM review_receipts WHERE plan_id=? ORDER BY created_at",
            (plan_id,),
        ).fetchall()]
    plan = dict(plan)
    plan["versions"] = [
        {"version": int(item["version"]), "status": item["status"],
         "created_by": item.get("created_by"), "created_at": item["created_at"]}
        for item in versions
    ]
    plan["receipts"] = [
        {
            "receipt_id": item["receipt_id"],
            "action_id": item["action_id"],
            "evidence_version": item["evidence_version"],
            "source_class": item["source_class"],
            "captured_at": item.get("captured_at"),
            "provider_date": item.get("provider_date"),
            "outcomes_by_gap": json.loads(item["outcomes_json"] or "{}"),
            "actual_resources": json.loads(item["actual_resources_json"] or "{}"),
            "actor": item.get("actor_name"),
            "note": item.get("note"),
            "created_at": item["created_at"],
        }
        for item in receipts
    ]
    plan["current_version"] = int(record["version"])
    plan["current_status"] = record["status"]
    if include_snapshot:
        plan["snapshot"] = json.loads(record["snapshot_json"])
    return plan


def list_review_plans(run_id: str | None = None, limit: int = 20) -> list[dict]:
    limit = max(1, min(int(limit or 20), 100))
    sql = ("SELECT plan_id, run_id, release_id, snapshot_digest, policy_version,"
           " workflow_version, version, status, budget_json, created_by, created_at,"
           " updated_at FROM review_plans")
    params: tuple = ()
    if run_id:
        sql += " WHERE run_id=?"
        params = (run_id,)
    sql += " ORDER BY created_at DESC LIMIT ?"
    with case_store.read_conn() as conn:
        rows = [dict(r) for r in conn.execute(sql, params + (limit,)).fetchall()]
    for item in rows:
        item["budget"] = json.loads(item.pop("budget_json") or "{}")
    return rows


def confirm_review_plan(plan_id: str, version: int, idempotency_key: str,
                        actor: dict | None, note: str | None = None) -> tuple[dict, bool]:
    """按版本确认并预留预算；同一幂等键重复请求返回原结果。"""
    key = str(idempotency_key or "").strip()
    if not key:
        raise ValueError("确认必须带 idempotency_key")
    now = now_iso()
    with case_store.write_conn(lock_key=db.PG_LOCK_KEY + 5) as conn:
        row = _plan_row(conn, plan_id)
        if not row:
            raise LookupError("补查计划不存在")
        record = dict(row)
        plan = json.loads(record["plan_json"])
        confirmed = plan.get("confirmed") or {}
        if confirmed.get("idempotency_key") == key:
            return plan, False
        if int(version) != int(record["version"]):
            raise PlanVersionConflict("草案已换版，请重新读取最新版本后再确认")
        if record["status"] != "draft":
            raise PlanStateError("计划当前状态不允许确认")
        plan["status"] = "confirmed"
        plan["confirmed"] = {
            "by": _actor_label(actor),
            "at": now,
            "idempotency_key": key,
            "version": int(version),
            "note": (note or "")[:500],
            "ledger_reserved": plan.get("ledger", {}).get("reserved"),
        }
        text = json.dumps(plan, ensure_ascii=False)
        conn.execute(
            "UPDATE review_plans SET status='confirmed', plan_json=?,"
            " idempotency_key=?, updated_at=? WHERE plan_id=?",
            (text, key, now, plan_id),
        )
        conn.execute(
            "UPDATE review_plan_versions SET status='confirmed'"
            " WHERE plan_id=? AND version=?",
            (plan_id, int(version)),
        )
    return plan, True


def add_review_receipt(plan_id: str, receipt: dict,
                       new_plan: dict | None = None,
                       actor: dict | None = None) -> tuple[dict, dict | None, bool]:
    """幂等追加回执；有新版本时同事务写入版本行。"""
    now = now_iso()
    receipt_id = f"RC-{uuid.uuid4().hex[:16]}"
    with case_store.write_conn(lock_key=db.PG_LOCK_KEY + 5) as conn:
        row = _plan_row(conn, plan_id)
        if not row:
            raise LookupError("补查计划不存在")
        try:
            conn.execute(
                "INSERT INTO review_receipts (receipt_id, plan_id, action_id,"
                " evidence_version, source_class, captured_at, provider_date,"
                " outcomes_json, actual_resources_json, actor_id, actor_name, note,"
                " created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    receipt_id, plan_id, receipt["action_id"],
                    receipt["evidence_version"], receipt["source_class"],
                    receipt.get("captured_at"), receipt.get("provider_date"),
                    json.dumps(receipt.get("outcomes_by_gap") or {}, ensure_ascii=False),
                    json.dumps(receipt.get("actual_resources") or {}, ensure_ascii=False),
                    str((actor or {}).get("id") or ""), _actor_label(actor),
                    receipt.get("note"), now,
                ),
            )
        except db.IntegrityError:
            existing = conn.execute(
                "SELECT * FROM review_receipts WHERE plan_id=? AND action_id=?"
                " AND evidence_version=?",
                (plan_id, receipt["action_id"], receipt["evidence_version"]),
            ).fetchone()
            plan = json.loads(dict(row)["plan_json"])
            return plan, dict(existing) if existing else None, False
        if new_plan is not None:
            version = int(new_plan.get("version") or 0)
            current = int(dict(row)["version"])
            if version <= current:
                raise PlanVersionConflict("新版本号必须大于当前版本")
            text = json.dumps(new_plan, ensure_ascii=False)
            conn.execute(
                "UPDATE review_plans SET version=?, status=?, plan_json=?,"
                " budget_json=?, updated_at=? WHERE plan_id=?",
                (version, new_plan.get("status") or "draft", text,
                 json.dumps(new_plan.get("budget") or {}, ensure_ascii=False),
                 now, plan_id),
            )
            conn.execute(
                "INSERT INTO review_plan_versions (plan_id, version, status, plan_json,"
                " created_by, created_at) VALUES (?,?,?,?,?,?)",
                (plan_id, version, new_plan.get("status") or "draft", text,
                 _actor_label(actor), now),
            )
        head = json.loads(dict(_plan_row(conn, plan_id))["plan_json"])
        stored = conn.execute(
            "SELECT * FROM review_receipts WHERE receipt_id=?", (receipt_id,),
        ).fetchone()
    return head, dict(stored) if stored else None, True


def cancel_review_plan(plan_id: str, version: int, actor: dict | None,
                       note: str | None = None) -> dict:
    now = now_iso()
    with case_store.write_conn(lock_key=db.PG_LOCK_KEY + 5) as conn:
        row = _plan_row(conn, plan_id)
        if not row:
            raise LookupError("补查计划不存在")
        record = dict(row)
        if int(version) != int(record["version"]):
            raise PlanVersionConflict("草案已换版，请重新读取最新版本")
        if record["status"] in ("closed", "cancelled"):
            raise PlanStateError("计划已结束，不能取消")
        plan = json.loads(record["plan_json"])
        plan["status"] = "cancelled"
        plan["cancelled"] = {"by": _actor_label(actor), "at": now,
                             "note": (note or "")[:500]}
        text = json.dumps(plan, ensure_ascii=False)
        conn.execute(
            "UPDATE review_plans SET status='cancelled', plan_json=?, updated_at=?"
            " WHERE plan_id=?", (text, now, plan_id),
        )
        conn.execute(
            "UPDATE review_plan_versions SET status='cancelled'"
            " WHERE plan_id=? AND version=?", (plan_id, int(version)),
        )
    return plan
