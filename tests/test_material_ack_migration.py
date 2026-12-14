"""06：存量库迁移、回执幂等/权限/并发与回退演练。"""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import pytest

from app import case_store, db, warning_store


def _legacy_db(path: Path) -> None:
    """构造旧库：完整业务 schema + 旧版 material_review_acks（无新列）。"""
    conn = sqlite3.connect(path)
    conn.executescript(case_store.SCHEMA)
    conn.executescript(warning_store.SCHEMA)
    conn.executescript("""
    DROP TABLE material_review_acks;
    CREATE TABLE material_review_acks (
        ack_id TEXT PRIMARY KEY, change_id TEXT NOT NULL, event_id TEXT NOT NULL,
        decision TEXT NOT NULL, note TEXT, version INTEGER NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE, actor_id TEXT, actor_name TEXT,
        created_at TEXT NOT NULL);
    INSERT INTO material_review_acks VALUES
        ('A-OLD','CH-1','E-1','reuse','历史',1,'legacy-key-1','7','旧用户',
         '2026-12-01T00:00:00+08:00');
    CREATE TABLE IF NOT EXISTS business (id INTEGER PRIMARY KEY, payload TEXT NOT NULL);
    DELETE FROM business;
    INSERT INTO business(payload) VALUES ('row-1');
    """)
    conn.commit()
    conn.close()


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "police.db")
    monkeypatch.setattr(case_store, "INSTANCE", tmp_path)
    monkeypatch.setattr(case_store, "EVIDENCE_DIR", tmp_path / "evidence")
    return tmp_path


def _init():
    case_store.init_db()
    warning_store.init_db()


def test_legacy_migration_adds_columns_without_touching_rows(isolated):
    _legacy_db(isolated / "police.db")
    _init()
    with sqlite3.connect(isolated / "police.db") as conn:
        cols = {row[1] for row in conn.execute(
            "PRAGMA table_info(material_review_acks)")}
        assert {"request_digest", "region", "run_id", "expected_version"} <= cols
        row = conn.execute(
            "SELECT ack_id, change_id, event_id, version, idempotency_key "
            "FROM material_review_acks").fetchall()
        assert row == [("A-OLD", "CH-1", "E-1", 1, "legacy-key-1")]
        assert conn.execute("SELECT payload FROM business").fetchone()[0] == "row-1"
    # 连续初始化两次不改变业务行
    _init()
    with sqlite3.connect(isolated / "police.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM material_review_acks").fetchone()[0] == 1


def test_duplicate_versions_stop_migration(isolated):
    _legacy_db(isolated / "police.db")
    with sqlite3.connect(isolated / "police.db") as conn:
        conn.execute("INSERT INTO material_review_acks VALUES "
                     "('A-DUP','CH-1','E-1','hold',NULL,1,'legacy-key-2',"
                     "'8','用户2','2026-12-02T00:00:00+08:00')")
        conn.commit()
    with pytest.raises(RuntimeError):
        _init()


def test_ack_idempotency_owner_and_conflict(isolated):
    _init()
    reviewer = {"id": 2, "username": "r1", "display_name": "复核员"}
    first = warning_store.record_material_ack(
        change_id="CH-1", event_id="E-1", decision="reuse", note="ok",
        expected_version=0, idempotency_key="idem-00000001", actor=reviewer)
    assert first["created"] is True
    # 原样重试（同键同内容含同一 expected_version）→ 返回原回执
    again = warning_store.record_material_ack(
        change_id="CH-1", event_id="E-1", decision="reuse", note="ok",
        expected_version=0, idempotency_key="idem-00000001", actor=reviewer)
    assert again["created"] is False
    assert again["ack"]["ack_id"] == first["ack"]["ack_id"]
    # 同键改前置版本 → 视为不同内容
    with pytest.raises(ValueError, match="不同内容"):
        warning_store.record_material_ack(
            change_id="CH-1", event_id="E-1", decision="reuse", note="ok",
            expected_version=1, idempotency_key="idem-00000001", actor=reviewer)
    with pytest.raises(ValueError, match="不同内容"):
        warning_store.record_material_ack(
            change_id="CH-1", event_id="E-1", decision="hold", note="ok",
            expected_version=0, idempotency_key="idem-00000001", actor=reviewer)
    other = {"id": 3, "username": "r2", "display_name": "另一人"}
    with pytest.raises(ValueError, match="其他操作者"):
        warning_store.record_material_ack(
            change_id="CH-1", event_id="E-1", decision="reuse", note="ok",
            expected_version=0, idempotency_key="idem-00000001", actor=other)


def test_ack_version_scope_and_concurrency(isolated):
    _init()
    reviewer = {"id": 2, "username": "r1", "display_name": "复核员"}
    # 同 change/event 不同批次分别记版本
    a = warning_store.record_material_ack(
        change_id="CH-1", event_id="E-1", decision="reuse", expected_version=0,
        note=None, idempotency_key="idem-batch-a", actor=reviewer,
        region="yantai", run_id="run-a")
    b = warning_store.record_material_ack(
        change_id="CH-1", event_id="E-1", decision="hold", expected_version=0,
        note=None, idempotency_key="idem-batch-b", actor=reviewer,
        region="yantai", run_id="run-b")
    assert a["ack"]["version"] == 1 and b["ack"]["version"] == 1
    # 并发同一前置版本、不同键：只成功一次
    results: list = []

    def worker(key):
        try:
            results.append(warning_store.record_material_ack(
                change_id="CH-2", event_id="E-2", decision="reuse",
                expected_version=0, note=None, idempotency_key=key,
                actor=reviewer))
        except ValueError as exc:
            results.append(exc)

    threads = [threading.Thread(target=worker, args=(f"idem-race-{i}",))
               for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    ok = [item for item in results if isinstance(item, dict)]
    failed = [item for item in results if isinstance(item, ValueError)]
    # 并发同前置版本：只允许一条新回执；另一条要么版本冲突，要么按
    # “同人同结论”幂等返回原回执（created=False），都不得新增行。
    created = [item for item in ok if item.get("created")]
    assert len(created) == 1, results
    assert len(failed) + len([item for item in ok if not item.get("created")]) == 1
    ack_ids = {item["ack"]["ack_id"] for item in ok}
    assert len(ack_ids) == 1
    assert len(warning_store.list_material_acks("CH-2", "E-2")) == 1
