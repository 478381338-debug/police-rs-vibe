"""T03 回归测试：_terrain_brief 必须分别校验地形、单期影像、投影有效性与缓冲完整性，不得仅凭目录存在返回可用。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest


def _write_min_manifest(ver_dir: Path, version: str = "v20260101_01", buf_bytes: int = 16) -> dict:
    ver_dir.mkdir(parents=True, exist_ok=True)
    (ver_dir / "dsm_utm30.f32").write_bytes(b"\x00" * buf_bytes)
    (ver_dir / "dsm_utm30.cog.tif").write_bytes(b"COG")
    (ver_dir / "rgb_20231102.webp").write_bytes(b"WEBP1")
    (ver_dir / "rgb_20261111.webp").write_bytes(b"WEBP2")
    (ver_dir / "patches_utm.geojson").write_text('{"type":"FeatureCollection","features":[]}', encoding="utf-8")
    (ver_dir / "qc_report.json").write_text("{}", encoding="utf-8")
    mf = {
        "schema_version": "1.0",
        "aoi_id": "p07",
        "version": version,
        "crs": {
            "horizontal": "EPSG:32651",
            "utm_bounds": [249900.0, 4112280.0, 255420.0, 4118010.0],
        },
        "dem": {
            "width": 2,
            "height": 2,
            "grid_resolution_m": 30.0,
            "buffer_url": f"/api/yantai/terrain/p07/{version}/dsm_utm30.f32",
            "cog_url": f"/api/yantai/terrain/p07/{version}/dsm_utm30.cog.tif",
        },
        "imagery": {
            "comparison_ready": True,
            "default_scene_id": "2026-11-11",
            "scenes": [
                {"id": "2023-11-02", "role": "baseline", "status": "available", "url": f"/api/yantai/terrain/p07/{version}/rgb_20231102.webp"},
                {"id": "2026-11-11", "role": "current", "status": "available", "url": f"/api/yantai/terrain/p07/{version}/rgb_20261111.webp"},
            ],
        },
    }
    (ver_dir / "manifest.json").write_text(json.dumps(mf), encoding="utf-8")
    return mf


def test_terrain_brief_reports_split_availability(tmp_path: Path, monkeypatch):
    import app.yantai_api as api

    p07 = tmp_path / "p07"
    ver = "v20260101_01"
    _write_min_manifest(p07 / ver, ver, buf_bytes=16)
    (p07 / "current.json").write_text(json.dumps({"aoi_id": "p07", "active_version": ver}), encoding="utf-8")
    monkeypatch.setattr(api, "TERRAIN_ROOT", tmp_path)

    brief = api._terrain_brief("p07")
    assert brief is not None
    assert brief["terrain_available"] is True
    assert brief["imagery_available"] is True
    assert brief["projection_valid"] is True
    assert brief["comparison_ready"] is True
    assert brief["missing_assets"] == []


def test_terrain_brief_detects_missing_scene_and_truncated_buffer(tmp_path: Path, monkeypatch):
    import app.yantai_api as api

    p07 = tmp_path / "p07"
    ver = "v20260101_01"
    _write_min_manifest(p07 / ver, ver, buf_bytes=8)  # truncated: expected 2*2*4=16
    (p07 / ver / "rgb_20261111.webp").unlink()
    (p07 / "current.json").write_text(json.dumps({"aoi_id": "p07", "active_version": ver}), encoding="utf-8")
    monkeypatch.setattr(api, "TERRAIN_ROOT", tmp_path)

    brief = api._terrain_brief("p07")
    assert brief is not None
    assert brief["terrain_available"] is False, "截断的 .f32 缓冲不得标为 terrain_available"
    assert brief["imagery_available"] is False, "缺失单期影像不得标为 imagery_available"
    assert brief["comparison_ready"] is False, "缺缓冲或缺影像不得标为 comparison_ready"
    scenes = {s["id"]: s for s in brief["scenes"]}
    assert scenes["2023-11-02"]["status"] == "available"
    assert scenes["2026-11-11"]["status"] == "missing"
    assert brief["missing_assets"], "必须列出缺失原因"


def test_terrain_brief_detects_invalid_utm_bounds(tmp_path: Path, monkeypatch):
    import app.yantai_api as api

    p07 = tmp_path / "p07"
    ver = "v20260101_01"
    mf = _write_min_manifest(p07 / ver, ver, buf_bytes=16)
    mf["crs"]["utm_bounds"] = [255420.0, 4118010.0, 249900.0, 4112280.0]  # inverted
    (p07 / ver / "manifest.json").write_text(json.dumps(mf), encoding="utf-8")
    (p07 / "current.json").write_text(json.dumps({"aoi_id": "p07", "active_version": ver}), encoding="utf-8")
    monkeypatch.setattr(api, "TERRAIN_ROOT", tmp_path)

    brief = api._terrain_brief("p07")
    assert brief is not None
    assert brief["projection_valid"] is False
    assert brief["comparison_ready"] is False


def test_p07_distribution_manifest_valid():
    root = Path(__file__).resolve().parents[1]
    mf_path = root / "data" / "eval_fixtures" / "p07_terrain_manifest.json"
    assert mf_path.is_file(), "缺少 p07_terrain_manifest.json"
    data = json.loads(mf_path.read_text(encoding="utf-8"))
    assert data["active_version"]
    assert data["file_count"] >= 21
    for item in data["files"]:
        fp = root / item["path"]
        assert fp.is_file(), f"缺少地形分发资产: {item['path']}"
        assert fp.stat().st_size == item["bytes"]
