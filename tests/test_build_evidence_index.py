"""R12 索引：不索引自身、二次构建稳定、证据增删可检出、缺件可见。"""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "build_evidence_index", ROOT / "scripts" / "build_evidence_index.py")
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


def _run(tmp_path: Path) -> Path:
    run = tmp_path / "run-20261214"
    (run / "F01").mkdir(parents=True)
    (run / "F01/a.log").write_text("a", encoding="utf-8")
    progress = {
        "run_id": run.name,
        "tasks": [
            {"id": "F01", "required": ["F01/a.log"]},
            {"id": "R12", "required": ["R12/evidence_index.json"]},
        ],
    }
    (run / "progress.json").write_text(json.dumps(progress), encoding="utf-8")
    return run


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_index_excludes_self_and_is_stable(tmp_path):
    run = _run(tmp_path)
    MODULE.build(run)
    index = run / "R12/evidence_index.json"
    first = _digest(index)
    payload = json.loads(index.read_text(encoding="utf-8"))
    paths = [entry["path"] for entry in payload["files"]]
    assert "R12/evidence_index.json" not in paths
    assert payload["excluded"] == ["R12/evidence_index.json"]
    assert payload["required_status"]["R12"]["missing"] == []
    MODULE.build(run)
    assert _digest(index) == first


def test_added_file_changes_index(tmp_path):
    run = _run(tmp_path)
    MODULE.build(run)
    index = run / "R12/evidence_index.json"
    first = _digest(index)
    (run / "F01/b.log").write_text("b", encoding="utf-8")
    MODULE.build(run)
    assert _digest(index) != first
    payload = json.loads(index.read_text(encoding="utf-8"))
    assert any(entry["path"] == "F01/b.log" for entry in payload["files"])


def test_deleted_file_changes_index_and_missing_is_visible(tmp_path):
    run = _run(tmp_path)
    MODULE.build(run)
    index = run / "R12/evidence_index.json"
    first = _digest(index)
    (run / "F01/a.log").unlink()
    MODULE.build(run)
    assert _digest(index) != first
    payload = json.loads(index.read_text(encoding="utf-8"))
    assert payload["required_status"]["F01"]["missing"] == ["F01/a.log"]


def test_temp_files_are_not_indexed(tmp_path):
    run = _run(tmp_path)
    (run / "F01" / "scratch.tmp").write_text("x", encoding="utf-8")
    (run / ".tmp").mkdir()
    (run / ".tmp/inside.log").write_text("x", encoding="utf-8")
    MODULE.build(run)
    payload = json.loads((run / "R12/evidence_index.json").read_text(encoding="utf-8"))
    paths = {entry["path"] for entry in payload["files"]}
    assert "F01/scratch.tmp" not in paths
    assert ".tmp/inside.log" not in paths
