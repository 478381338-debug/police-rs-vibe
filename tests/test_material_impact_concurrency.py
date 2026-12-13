"""R02 并发与恢复：同键异内容、乱序补齐、重复 20 次、跨进程与写失败可读。"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
from pathlib import Path

import pytest

from app import material_impact

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = (ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"
           / "02_更正回放输入.json")


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _index(fixture: dict) -> dict:
    return material_impact.build_impact_index({
        "business_run_id": fixture["batch"], "region": "demo",
        "as_of": fixture["as_of"], "events": fixture["events"]})


def _payload(change_id: str, fixture: dict, **overrides) -> dict:
    raw = next(item for item in fixture["corrections"] if item["id"] == change_id)
    payload = {
        **raw,
        "change_id": change_id,
        "from_version": raw.get("from_version", raw.get("from")),
        "to_version": raw.get("to_version", raw.get("to")),
        "reason": "valid_area", "source": "fixture", "region": "demo",
        "effective_at": fixture["as_of"], "available_at": fixture["as_of"],
    }
    payload.update(overrides)
    return payload


def _proc_worker(path: str, payload: dict, go_file: str, queue, index=None) -> None:
    import time

    from app.material_impact import ImpactStore

    while not os.path.exists(go_file):
        time.sleep(0.005)
    try:
        receipt = ImpactStore(path).ingest(payload, index=index)
        queue.put({"status": receipt["status"]})
    except Exception as exc:  # noqa: BLE001
        queue.put({"status": "error", "error": type(exc).__name__, "message": str(exc)[:120]})


def _run_pair(path: Path, payloads: list[dict], index: dict | None = None) -> list[dict]:
    go_file = path.with_suffix(".go")
    ctx = mp.get_context("spawn")
    queue = ctx.Queue()
    procs = [ctx.Process(target=_proc_worker,
                         args=(str(path), payload, str(go_file), queue, index))
             for payload in payloads]
    for proc in procs:
        proc.start()
    go_file.write_text("go", encoding="utf-8")
    results = [queue.get(timeout=30) for _ in procs]
    for proc in procs:
        proc.join(timeout=30)
    go_file.unlink(missing_ok=True)
    return results


def test_same_change_race_20_rounds(tmp_path):
    fixture = _fixture()
    index = _index(fixture)
    payload = _payload("cx2", fixture)
    outcomes = {"ok": 0, "duplicate": 0, "conflict": 0, "lost": 0, "alerts": 0}
    for round_no in range(20):
        path = tmp_path / f"race-{round_no}.json"
        a = material_impact.ImpactStore(path)
        b = material_impact.ImpactStore(path)
        first = a.ingest(payload, index=index)
        second = b.ingest(payload, index=index)
        assert first["status"] == "ok"
        assert second["status"] == "duplicate_ignored"
        reloaded = material_impact.ImpactStore(path)
        if len(reloaded.state["revisions"]) != 1:
            outcomes["lost"] += 1
        outcomes["ok"] += 1
        outcomes["duplicate"] += 1
        outcomes["alerts"] += len(reloaded.state["alerts"])
    assert outcomes["lost"] == 0
    assert outcomes["alerts"] == 20  # 每轮只提醒一次 B
    assert outcomes["ok"] == 20 and outcomes["duplicate"] == 20


def test_two_distinct_changes_do_not_lose_updates(tmp_path):
    fixture = _fixture()
    index = _index(fixture)
    path = tmp_path / "distinct.json"
    store = material_impact.ImpactStore(path)
    store.ingest(_payload("cx2", fixture), index=index)
    store.ingest(_payload("cy2", fixture), index=index)
    reloaded = material_impact.ImpactStore(path)
    assert set(reloaded.state["revisions"]) == {"cx2", "cy2"}
    assert reloaded.state["assets"]["demo|X"]["version"] == 2
    assert reloaded.state["assets"]["demo|Y"]["version"] == 2
    assert len(reloaded.state["alerts"]) == 2


def test_same_change_id_different_content_keeps_first(tmp_path):
    fixture = _fixture()
    index = _index(fixture)
    path = tmp_path / "conflict.json"
    store = material_impact.ImpactStore(path)
    store.ingest(_payload("cx2", fixture), index=index)
    receipt = store.ingest(_payload("cx2", fixture, remove_valid=["x5"]), index=index)
    assert receipt["status"] == "version_conflict"
    assert len(store.state["revisions"]) == 1
    assert store.state["revisions"]["cx2"]["remove_valid"] == ["x3", "x4"]


def test_out_of_order_waits_then_reconciles(tmp_path):
    fixture = _fixture()
    index = _index(fixture)
    path = tmp_path / "order.json"
    store = material_impact.ImpactStore(path)
    waiting = store.ingest(_payload("cx3", fixture), index=index)
    assert waiting["status"] == "wait_predecessor"
    assert store.state["pending"]
    applied = store.ingest(_payload("cx2", fixture), index=index)
    assert applied["status"] == "ok"
    assert [item["change_id"] for item in applied["reconciled"]] == ["cx3"]
    assert store.state["assets"]["demo|X"]["version"] == 3
    assert sorted(store.impact("cx3")["review_event_ids"]) == ["A"]


def test_write_failure_keeps_previous_state_readable(tmp_path):
    fixture = _fixture()
    index = _index(fixture)
    path = tmp_path / "failure.json"
    store = material_impact.ImpactStore(path)
    store.ingest(_payload("cx2", fixture), index=index)
    before = path.read_text(encoding="utf-8")

    def boom():
        raise OSError("模拟写盘失败")

    store.save = boom  # type: ignore[assignment]
    with pytest.raises(OSError):
        store.ingest(_payload("cx3", fixture), index=index)
    assert path.read_text(encoding="utf-8") == before
    recovered = material_impact.ImpactStore(path)
    assert "cx3" not in recovered.state["revisions"]
    assert recovered.state["assets"]["demo|X"]["version"] == 2


def test_cross_process_same_change(tmp_path):
    fixture = _fixture()
    payload = _payload("cx2", fixture)
    for round_no in range(3):
        path = tmp_path / f"proc-{round_no}.json"
        results = _run_pair(path, [payload, payload], _index(fixture))
        statuses = sorted(item["status"] for item in results)
        assert statuses == ["duplicate_ignored", "ok"], results
        reloaded = material_impact.ImpactStore(path)
        assert len(reloaded.state["revisions"]) == 1
        assert len(reloaded.state["alerts"]) == 1
