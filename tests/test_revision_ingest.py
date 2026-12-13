"""C07 本地事件投递：函数处理、幂等、乱序、来源异常与手工导入。

不接触真实 OBS/FunctionGraph；用内存对象存储模拟同一事件契约。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import material_impact  # noqa: E402
from cloud.fg_revision import handler  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PLAN = ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"
BUCKET = "demo-material-incoming"


class Store:
    def __init__(self):
        self.objects: dict[tuple[str, str, str], bytes] = {}
        self.puts: list[str] = []

    def put(self, key: str, body: bytes, version: str = "v1") -> None:
        self.objects[(BUCKET, key, version)] = body

    def get(self, bucket: str, key: str, version: str):
        return self.objects.get((bucket, key, version))

    def put_object(self, bucket: str, key: str, body: bytes) -> None:
        self.puts.append(key)
        self.objects[(bucket, key, "out")] = body


def _event(key: str, version: str = "v1", size: int = 200, bucket: str = BUCKET) -> dict:
    return {"Records": [{"eventName": "ObjectCreated:Put",
                         "obs": {"bucket": {"name": bucket},
                                 "object": {"key": key, "versionId": version,
                                            "size": size}}}]}


def _payload(change_id: str = "cx2", **overrides) -> dict:
    payload = {
        "change_id": change_id, "source": "fixture", "region": "demo",
        "asset": "X", "from_version": 1, "to_version": 2,
        "effective_at": "2026-12-12T00:00:00+08:00",
        "available_at": "2026-12-12T00:30:00+08:00",
        "reason": "valid_area", "remove_valid": ["x3", "x4"],
    }
    payload.update(overrides)
    return payload


def _process(event: dict, store: Store, buckets=(BUCKET,)) -> dict:
    return handler.process_event(event, allowed_buckets=set(buckets),
                                 get_object=store.get,
                                 put_object=store.put_object)


def test_valid_event_accepted_and_key_is_content_based():
    store = Store()
    body = json.dumps(_payload(), ensure_ascii=False).encode()
    store.put("incoming/demo/X/cx2.revision.json", body, "v1")
    first = _process(_event("incoming/demo/X/cx2.revision.json", "v1", len(body)), store)
    store.put("incoming/demo/X/cx2.revision.json", body, "v2")
    second = _process(_event("incoming/demo/X/cx2.revision.json", "v2", len(body)), store)
    assert first["status"] == "accepted"
    assert first["normalized_key"] == second["normalized_key"]
    assert first["normalized_key"].startswith("normalized/")


def test_different_content_gets_different_key():
    store = Store()
    one = json.dumps(_payload(), ensure_ascii=False).encode()
    two = json.dumps(_payload(remove_valid=["x5"]), ensure_ascii=False).encode()
    store.put("incoming/demo/X/cx2.revision.json", one, "v1")
    store.put("incoming/demo/X/cx2copy.revision.json", two, "v1")
    a = _process(_event("incoming/demo/X/cx2.revision.json"), store)
    b = _process(_event("incoming/demo/X/cx2copy.revision.json"), store)
    assert a["normalized_key"] != b["normalized_key"]


def test_output_never_lands_in_incoming_prefix():
    store = Store()
    body = json.dumps(_payload(), ensure_ascii=False).encode()
    store.put("incoming/demo/X/cx2.revision.json", body, "v1")
    _process(_event("incoming/demo/X/cx2.revision.json"), store)
    assert all(not key.startswith("incoming/") for key in store.puts)


def test_missing_object_version_quarantined():
    store = Store()
    body = json.dumps(_payload(), ensure_ascii=False).encode()
    store.put("incoming/demo/X/cx2.revision.json", body, "v1")
    result = _process(_event("incoming/demo/X/cx2.revision.json", ""), store)
    assert result["status"] == "ignored"
    assert result["reason"] == "missing_object_version"


def test_bad_bucket_and_prefix_ignored():
    store = Store()
    body = json.dumps(_payload(), ensure_ascii=False).encode()
    store.put("incoming/demo/X/cx2.revision.json", body, "v1")
    assert _process(_event("incoming/demo/X/cx2.revision.json", bucket="other"),
                    store)["reason"] == "bucket_not_allowed"
    assert _process(_event("normalized/demo/X/cx2.json"), store)["reason"] == "out_of_scope_key"


def test_bad_json_and_schema_quarantined():
    store = Store()
    store.put("incoming/demo/X/bad.revision.json", b"{not json", "v1")
    assert _process(_event("incoming/demo/X/bad.revision.json"), store)["reason"] == "bad_json"

    body = json.dumps(_payload(available_at=""), ensure_ascii=False).encode()
    store.put("incoming/demo/X/nodate.revision.json", body, "v2")
    result = _process(_event("incoming/demo/X/nodate.revision.json", "v2", len(body)), store)
    assert result["status"] == "quarantined"
    assert any(key.startswith("quarantine/") for key in store.puts)


def test_read_failure_records_only_error_type():
    store = Store()

    def denied(bucket, key, version):
        raise PermissionError("denied")

    result = handler.process_event(_event("incoming/demo/X/cx2.revision.json"),
                                   allowed_buckets={BUCKET},
                                   get_object=denied, put_object=store.put_object)
    assert result["status"] == "quarantined"
    assert result["reason"] == "read_failed"
    assert result["error_type"] == "PermissionError"
    assert "denied" not in json.dumps(result)


def test_oversized_object_ignored():
    store = Store()
    result = _process(_event("incoming/demo/X/big.revision.json", "v1",
                             size=handler.MAX_BYTES + 1), store)
    assert result["reason"] == "object_too_large"


def _write_source(directory: Path, items: list[dict]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for index, item in enumerate(items):
        (directory / f"{index}-{item['change_id']}.revision.json").write_text(
            json.dumps(item, ensure_ascii=False), encoding="utf-8")


def _run_import(source: Path, store: Path, out: Path, *, dry: bool) -> dict:
    args = [sys.executable, str(ROOT / "scripts" / "import_material_revisions.py"),
            "--source", str(source), "--store", str(store), "--out", str(out)]
    if dry:
        args.append("--dry-run")
    completed = subprocess.run(args, capture_output=True, text=True, encoding="utf-8")
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_import_dry_run_does_not_write(tmp_path):
    source = tmp_path / "src"
    _write_source(source, [_payload()])
    store = tmp_path / "store.json"
    diff = _run_import(source, store, tmp_path / "out", dry=True)
    assert diff["counts"]["add"] == 1
    assert not store.exists()
    assert (tmp_path / "out" / "import_diff.json").exists()


def test_import_idempotent_and_replays_out_of_order(tmp_path):
    source = tmp_path / "src"
    store = tmp_path / "store.json"
    _write_source(source, [_payload("cx3", from_version=2, to_version=3,
                                    remove_valid=["x1", "x2"])])
    first = _run_import(source, store, tmp_path / "out", dry=False)
    assert first["counts"]["add"] == 1
    again = _run_import(source, store, tmp_path / "out", dry=False)
    assert again["counts"]["duplicate"] == 1

    _write_source(source, [_payload("cx2", remove_valid=["x3", "x4"])])
    replay = _run_import(source, store, tmp_path / "out", dry=False)
    assert replay["counts"]["add"] == 1
    state = json.loads(store.read_text(encoding="utf-8"))
    assert state["revisions"]["cx2"]["status"] == "ok"
    assert not state["pending"]
    asset = state["assets"]["demo|X"]
    assert asset["version"] == 3
    assert [item["change_id"] for item in asset["history"]] == ["cx2", "cx3"]


def test_import_late_file_is_found_by_reenumeration(tmp_path):
    source = tmp_path / "src"
    store = tmp_path / "store.json"
    _write_source(source, [_payload("cx2")])
    _run_import(source, store, tmp_path / "out", dry=False)
    late = tmp_path / "src-late"
    _write_source(late, [_payload("cy2", asset="Y", remove_valid=["y1"])])
    for item in late.iterdir():
        (source / item.name).write_text(item.read_text(encoding="utf-8"), encoding="utf-8")
    result = _run_import(source, store, tmp_path / "out", dry=False)
    assert result["counts"]["add"] == 1
    state = json.loads(store.read_text(encoding="utf-8"))
    assert "cy2" in state["revisions"]


def test_import_conflict_same_change_different_content(tmp_path):
    source = tmp_path / "src"
    store = tmp_path / "store.json"
    _write_source(source, [_payload("cx2")])
    _run_import(source, store, tmp_path / "out", dry=False)
    _write_source(source, [_payload("cx2", remove_valid=["x5"])])
    result = _run_import(source, store, tmp_path / "out", dry=False)
    assert result["counts"]["conflict"] == 1
