"""R02 并发对照：同键、异键、乱序与跨进程，输出可复核计数。

用法：python scripts/run_material_concurrency.py --out <目录>
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import threading
import time
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import material_impact  # noqa: E402

PLAN = ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"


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


def _index(fixture: dict) -> dict:
    return material_impact.build_impact_index({
        "business_run_id": fixture["batch"], "region": "demo",
        "as_of": fixture["as_of"], "events": fixture["events"]})


def _proc_worker(path: str, payload: dict, go_file: str, queue, index) -> None:
    from app.material_impact import ImpactStore

    while not os.path.exists(go_file):
        time.sleep(0.005)
    try:
        queue.put({"status": ImpactStore(path).ingest(payload, index=index)["status"]})
    except Exception as exc:  # noqa: BLE001
        queue.put({"status": "error", "error": type(exc).__name__})


def _thread_group(tmp: Path, fixture: dict, index: dict, rounds: int) -> dict:
    counts = {"ok": 0, "duplicate": 0, "conflict": 0, "lost": 0, "alerts": 0}
    for round_no in range(rounds):
        path = tmp / f"thread-{round_no}.json"
        payload = _payload("cx2", fixture)
        barrier = threading.Barrier(2)
        results: list[str] = []

        def worker() -> None:
            store = material_impact.ImpactStore(path)
            barrier.wait()
            try:
                receipt = store.ingest(payload, index=index)
                results.append(receipt["status"])
            except Exception as exc:  # noqa: BLE001
                results.append(f"error:{type(exc).__name__}")

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        reloaded = material_impact.ImpactStore(path)
        if len(reloaded.state["revisions"]) != 1:
            counts["lost"] += 1
        counts["alerts"] += len(reloaded.state["alerts"])
        for status in results:
            if status == "ok":
                counts["ok"] += 1
            elif status == "duplicate_ignored":
                counts["duplicate"] += 1
            else:
                counts["conflict"] += 1
    return counts


def _distinct_group(tmp: Path, fixture: dict, index: dict, rounds: int) -> dict:
    counts = {"rounds": rounds, "both_applied": 0, "lost": 0}
    for round_no in range(rounds):
        path = tmp / f"distinct-{round_no}.json"
        barrier = threading.Barrier(2)
        payloads = [_payload("cx2", fixture), _payload("cy2", fixture)]

        def worker(payload: dict) -> None:
            store = material_impact.ImpactStore(path)
            barrier.wait()
            store.ingest(payload, index=index)

        threads = [threading.Thread(target=worker, args=(item,)) for item in payloads]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        reloaded = material_impact.ImpactStore(path)
        if set(reloaded.state["revisions"]) == {"cx2", "cy2"}:
            counts["both_applied"] += 1
        else:
            counts["lost"] += 1
    return counts


def _conflict_group(tmp: Path, fixture: dict, index: dict, rounds: int) -> dict:
    counts = {"rounds": rounds, "conflict": 0, "rows": []}
    for round_no in range(rounds):
        path = tmp / f"conflict-{round_no}.json"
        store = material_impact.ImpactStore(path)
        store.ingest(_payload("cx2", fixture), index=index)
        receipt = store.ingest(_payload("cx2", fixture, remove_valid=["x5"]), index=index)
        if receipt["status"] == "version_conflict":
            counts["conflict"] += 1
        counts["rows"].append(len(store.state["revisions"]))
    return counts


def _order_group(tmp: Path, fixture: dict, index: dict, rounds: int) -> dict:
    counts = {"rounds": rounds, "reconciled": 0, "lost": 0}
    for round_no in range(rounds):
        path = tmp / f"order-{round_no}.json"
        store = material_impact.ImpactStore(path)
        store.ingest(_payload("cx3", fixture), index=index)
        applied = store.ingest(_payload("cx2", fixture), index=index)
        reloaded = material_impact.ImpactStore(path)
        if (reloaded.state["assets"]["demo|X"]["version"] == 3
                and applied.get("reconciled")):
            counts["reconciled"] += 1
        else:
            counts["lost"] += 1
    return counts


def _process_group(tmp: Path, fixture: dict, index: dict, rounds: int) -> dict:
    counts = {"rounds": rounds, "ok": 0, "duplicate": 0, "lost": 0}
    ctx = mp.get_context("spawn")
    payload = _payload("cx2", fixture)
    for round_no in range(rounds):
        path = tmp / f"proc-{round_no}.json"
        go_file = tmp / f"proc-{round_no}.go"
        queue = ctx.Queue()
        procs = [ctx.Process(target=_proc_worker,
                             args=(str(path), payload, str(go_file), queue, index))
                 for _ in range(2)]
        for proc in procs:
            proc.start()
        go_file.write_text("go", encoding="utf-8")
        statuses = [queue.get(timeout=30)["status"] for _ in procs]
        for proc in procs:
            proc.join(timeout=30)
        go_file.unlink(missing_ok=True)
        reloaded = material_impact.ImpactStore(path)
        if len(reloaded.state["revisions"]) != 1:
            counts["lost"] += 1
        counts["ok"] += statuses.count("ok")
        counts["duplicate"] += statuses.count("duplicate_ignored")
    return counts


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / "concurrency_tmp"
    tmp.mkdir(exist_ok=True)
    fixture = json.loads((PLAN / "02_更正回放输入.json").read_text(encoding="utf-8"))
    index = _index(fixture)
    result = {
        "schema": "material-concurrency-v1",
        "coverage": {
            "threads": "20 轮同键 + 5 轮异键 + 5 轮冲突 + 3 轮乱序",
            "processes": "3 轮 spawn 双进程同键；未做多机验证",
        },
        "groups": {
            "same_change_threads": _thread_group(tmp, fixture, index, 20),
            "distinct_changes_threads": _distinct_group(tmp, fixture, index, 5),
            "same_id_conflict": _conflict_group(tmp, fixture, index, 5),
            "out_of_order": _order_group(tmp, fixture, index, 3),
            "same_change_processes": _process_group(tmp, fixture, index, 3),
        },
    }
    (out / "concurrency.json").write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    print(json.dumps(result["groups"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
