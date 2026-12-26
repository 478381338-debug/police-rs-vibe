"""P02B / 03 河道静态中心线打包清单与运行时缺口保护测试。"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import yantai_nrt  # noqa: E402
from scripts import build_chuanzhi_v140_candidate as builder  # noqa: E402


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_extra_runtime_manifest_includes_rivers_static_and_matches_totals() -> None:
    manifest_path = ROOT / "data" / "eval_fixtures" / "extra_runtime_manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = data["files"]
    assert data["file_count"] == len(files)
    assert data["total_bytes"] == sum(item["bytes"] for item in files)

    river_entries = [item for item in files if item["path"] == "data/yantai_rs/rivers_static.json"]
    assert len(river_entries) == 1, "extra_runtime_manifest.json 必须显式包含 data/yantai_rs/rivers_static.json"
    entry = river_entries[0]
    fp = ROOT / entry["path"]
    assert fp.is_file()
    assert fp.stat().st_size == entry["bytes"]
    assert _sha256(fp) == entry["sha256"]


def _make_minimal_build_root(tmp_path: Path, *, include_river: bool = True, corrupt_river: bool = False) -> tuple[Path, Path, Path, Path]:
    fake_root = tmp_path / "repo"
    fake_root.mkdir()
    (fake_root / "README.md").write_text("# test\n", encoding="utf-8")
    (fake_root / "data" / "eval_fixtures").mkdir(parents=True)
    (fake_root / "data" / "yantai_rs").mkdir(parents=True)

    eval_file = fake_root / "data" / "eval_fixtures" / "sample_eval.json"
    eval_file.write_text('{"ok": true}', encoding="utf-8")
    eval_manifest = fake_root / "data" / "eval_fixtures" / "minimal_eval_manifest.json"
    eval_manifest.write_text(json.dumps({"files": [{"path": "data/eval_fixtures/sample_eval.json"}]}), encoding="utf-8")

    terrain_file = fake_root / "data" / "yantai_rs" / "dummy_terrain.json"
    terrain_bytes = b'{"terrain": 1}'
    terrain_file.write_bytes(terrain_bytes)
    terrain_manifest = fake_root / "data" / "eval_fixtures" / "p07_terrain_manifest.json"
    terrain_manifest.write_text(json.dumps({
        "files": [{"path": "data/yantai_rs/dummy_terrain.json", "bytes": len(terrain_bytes), "sha256": _sha256(terrain_file)}]
    }), encoding="utf-8")

    real_river = ROOT / "data" / "yantai_rs" / "rivers_static.json"
    expected_bytes = real_river.stat().st_size
    expected_sha = _sha256(real_river)
    if include_river:
        dst = fake_root / "data" / "yantai_rs" / "rivers_static.json"
        shutil.copy2(real_river, dst)
        if corrupt_river:
            dst.write_bytes(dst.read_bytes()[:-1] + b"X")

    extra_manifest = fake_root / "data" / "eval_fixtures" / "extra_runtime_manifest.json"
    extra_manifest.write_text(json.dumps({
        "schema": "extra_runtime_manifest_v1",
        "file_count": 1,
        "total_bytes": expected_bytes,
        "files": [{"path": "data/yantai_rs/rivers_static.json", "bytes": expected_bytes, "sha256": expected_sha}],
    }), encoding="utf-8")
    return fake_root, eval_manifest, terrain_manifest, extra_manifest


def test_build_blocks_when_rivers_static_missing(tmp_path: Path) -> None:
    fake_root, eval_m, terrain_m, extra_m = _make_minimal_build_root(tmp_path, include_river=False)
    out_zip = tmp_path / "out_missing.zip"
    with pytest.raises(FileNotFoundError, match="扩展运行清单资产校验失败"):
        builder.build_candidate_source_zip(
            root=fake_root, out_zip=out_zip, zip_root_name="test-pkg",
            eval_manifest_path=eval_m, terrain_manifest_path=terrain_m, extra_manifest_path=extra_m,
        )
    assert not out_zip.exists()


def test_build_blocks_when_rivers_static_sha_mismatch(tmp_path: Path) -> None:
    fake_root, eval_m, terrain_m, extra_m = _make_minimal_build_root(tmp_path, include_river=True, corrupt_river=True)
    out_zip = tmp_path / "out_corrupt.zip"
    with pytest.raises(FileNotFoundError, match="扩展运行清单资产校验失败"):
        builder.build_candidate_source_zip(
            root=fake_root, out_zip=out_zip, zip_root_name="test-pkg",
            eval_manifest_path=eval_m, terrain_manifest_path=terrain_m, extra_manifest_path=extra_m,
        )
    assert not out_zip.exists()


def test_runtime_missing_river_file_still_returns_explicit_gap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """运行时静态河线与旧河线均不存在时，仍必须显式返回 gap_no_corridor，不得退回 aoi_bbox。"""
    from tests.test_plan1_river_quality import _aoi, _grid_for

    empty_data = tmp_path / "empty_data"
    (empty_data / "yantai_rs").mkdir(parents=True)
    monkeypatch.setattr(yantai_nrt.config, "DATA", empty_data)
    transform, shape = _grid_for(_aoi().bbox)
    mask, source, line = yantai_nrt._corridor_for_aoi(_aoi(), shape, transform, "EPSG:32651")
    assert source == "gap_no_corridor"
    assert source != "aoi_bbox"
    assert int(mask.sum()) == 0
    assert line is None
