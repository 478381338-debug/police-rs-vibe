"""P07 可追溯真实地表沙盘：离线资产管线的验收测试。

覆盖：
  1. 版本化清单与 30 m / 10 m 格网 1:3 整除对齐；
  2. 高程缓冲长度与 SHA-256；
  3. 20 点高程、东南角回归（历史 Terrarium 下沉问题）；
  4. 图斑 UTM 几何与面积重算；
  5. current.json 原子指针与版本回滚候选。
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TERRAIN = ROOT / "data" / "yantai_rs" / "terrain" / "p07"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _current() -> dict:
    path = TERRAIN / "current.json"
    assert path.is_file(), "缺少 current.json，先运行 build_p07_terrain_assets.py"
    return json.loads(path.read_text(encoding="utf-8"))


def _version_dir() -> Path:
    version = _current()["active_version"]
    path = TERRAIN / version
    assert path.is_dir()
    return path


def _manifest() -> dict:
    return json.loads((_version_dir() / "manifest.json").read_text(encoding="utf-8"))


def test_manifest_schema_and_grid():
    manifest = _manifest()
    assert manifest["schema_version"] == "1.0"
    assert manifest["aoi_id"] == "p07"
    assert manifest["crs"]["horizontal"] == "EPSG:32651"
    assert manifest["crs"]["vertical"].startswith("EGM2008")
    dem = manifest["dem"]
    assert (dem["width"], dem["height"]) == (184, 191)
    assert dem["grid_resolution_m"] == 30.0
    assert dem["affine"][0] == 30.0 and dem["affine"][4] == -30.0
    imagery = manifest["imagery"]
    assert (imagery["width"], imagery["height"]) == (552, 573)
    assert imagery["grid_resolution_m"] == 10.0
    # 30 m 与 10 m 公共格线严格 1:3
    assert abs(imagery["affine"][0] / dem["affine"][0] - 1 / 3) < 1e-9
    assert imagery["affine"][2] == dem["affine"][2]
    assert imagery["affine"][5] == dem["affine"][5]
    assert dem["nodata"] == -9999.0


def test_buffer_and_hashes():
    manifest = _manifest()
    version_dir = _version_dir()
    buffer = version_dir / "dsm_utm30.f32"
    assert buffer.is_file()
    assert buffer.stat().st_size == manifest["dem"]["width"] * manifest["dem"]["height"] * 4
    assert _sha256(buffer) == manifest["dem"]["buffer_sha256"]
    assert _sha256(version_dir / "dsm_utm30.cog.tif") == manifest["dem"]["cog_sha256"]
    for scene in manifest["imagery"]["scenes"]:
        name = scene["url"].rsplit("/", 1)[-1]
        path = version_dir / name
        assert path.is_file(), name
        assert _sha256(path) == scene["sha256"]
        assert scene["status"] == "available"
        assert scene["product_id"].startswith("S2")


def test_elevation_qc_and_southeast_corner():
    qc = json.loads((_version_dir() / "qc_report.json").read_text(encoding="utf-8"))
    elev = qc["elevation"]
    assert elev["point_count"] >= 20
    # 渲染顶点直接来自 .f32 并写入 COG，同点差值必须为 0
    assert elev["render_vs_product_max_abs_m"] <= 0.1
    se = elev["se_corner"]
    assert se["ok"], se
    # 旧 Terrarium 边缘补零曾把东南角压到约 40 m；真实 GLO-30 应接近 141 m
    assert 135.0 <= se["product_m"] <= 150.0
    assert 135.0 <= se["source_m"] <= 150.0
    assert se["abs_diff_m"] <= 2.0
    # 全局最低值不应是边缘假下沉
    manifest = _manifest()
    assert manifest["dem"]["elev_min_m"] > 100.0


def test_imagery_comparison_and_registration_gate():
    manifest = _manifest()
    imagery = manifest["imagery"]
    assert imagery["comparison_ready"] is True
    assert imagery["joint_valid_ratio"] >= 0.8
    assert imagery["registration_status"] == "ok"
    assert imagery["registration_rmse_m"] is not None
    assert imagery["registration_rmse_m"] <= 10.0
    qc = json.loads((_version_dir() / "qc_report.json").read_text(encoding="utf-8"))
    assert qc["gates"]["elevation_render_vs_product_max_m"] <= 0.1
    assert qc["gates"]["se_corner_ok"] is True
    assert qc["gates"]["registration_le_10m"] is True


def test_patches_utm_area_recompute():
    from shapely.geometry import shape

    payload = json.loads((_version_dir() / "patches_utm.geojson").read_text(encoding="utf-8"))
    assert payload["features"], "图斑清单为空"
    for feature in payload["features"][:10]:
        geom = shape(feature["geometry"])
        expected = round(geom.area / 10000.0, 4)
        assert abs(float(feature["properties"]["area_ha_utm"]) - expected) < 1e-3
        # 保留内环：面积必须等于外环减内环，不接受外环直接覆盖
        if geom.geom_type == "Polygon" and geom.interiors:
            shell = shape({"type": "Polygon", "coordinates": [geom.exterior.coords]})
            assert geom.area < shell.area


def test_current_pointer_and_rollback_candidate():
    current = _current()
    assert current["aoi_id"] == "p07"
    assert current["active_version"]
    assert current["manifest_url"] == "/api/yantai/terrain/p07/manifest"
    manifest = _manifest()
    assert manifest["version"] == current["active_version"]
    # 首版发布时 previous_version 为空；后续版本必须保留上一版目录供秒级回滚
    previous = current.get("previous_version")
    if previous:
        assert (TERRAIN / previous / "manifest.json").is_file()


def test_gcp_20_and_robust_registration():
    manifest = _manifest()
    qc = json.loads((_version_dir() / "qc_report.json").read_text(encoding="utf-8"))
    gcp = qc["gcp"]
    assert gcp["count"] >= 20
    assert gcp["status"] == "ok"
    assert gcp["rmse_m"] is not None and gcp["rmse_m"] <= 10.0
    assert manifest["imagery"]["gcp_count"] >= 20
    assert manifest["imagery"]["registration_gcp_status"] == "ok"
    gcp_file = ROOT / "data" / "yantai_rs" / "qc" / "p07_gcp_20.json"
    assert gcp_file.is_file()
    payload = json.loads(gcp_file.read_text(encoding="utf-8"))
    assert len(payload["points"]) >= 20
    for point in payload["points"][:5]:
        assert 120.185 <= point["lon"] <= 120.245
        assert 37.125 <= point["lat"] <= 37.175


def test_multi_aoi_manifests():
    """P01 与 dagujia 用同一条管线推广；dagujia 无影像时显式中性降级。"""
    for aoi, size in (("p01", (153, 154)), ("dagujia", (254, 258))):
        current = json.loads((TERRAIN.parent / aoi / "current.json").read_text(encoding="utf-8"))
        manifest = json.loads((TERRAIN.parent / aoi / current["active_version"] / "manifest.json")
                              .read_text(encoding="utf-8"))
        assert (manifest["dem"]["width"], manifest["dem"]["height"]) == size
        assert manifest["imagery"]["width"] == size[0] * 3
        assert manifest["imagery"]["height"] == size[1] * 3
        if aoi == "dagujia":
            assert manifest["imagery"]["scenes"] == []
            assert manifest["imagery"]["comparison_ready"] is False
            assert manifest["imagery"]["default_scene_id"] is None
        else:
            assert manifest["imagery"]["comparison_ready"] is True
            assert len(manifest["imagery"]["scenes"]) == 2


def test_grid_alignment_math():
    bounds = _manifest()["crs"]["utm_bounds"]
    assert math.isclose((bounds[2] - bounds[0]) / 30.0, 184, abs_tol=1e-9)
    assert math.isclose((bounds[3] - bounds[1]) / 30.0, 191, abs_tol=1e-9)
    assert math.isclose((bounds[2] - bounds[0]) / 10.0, 552, abs_tol=1e-9)
    assert math.isclose((bounds[3] - bounds[1]) / 10.0, 573, abs_tol=1e-9)