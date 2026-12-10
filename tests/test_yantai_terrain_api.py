"""P07 版本化地形 API 与三态降级测试。

覆盖：
  1. /api/yantai/terrain/{aoi}/manifest 与白名单资产；
  2. 路径穿越、未知资产、未知 AOI 的拒绝；
  3. 后端 A–B 剖面与本地栅格双线性采样一致（≤ 0.1 m）；
  4. /p07/sandbox 的 data_state、terrain_manifest_url、geometry_utm；
  5. /p07/real 原型声明与事件米制重算面积。
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest
import rasterio
from fastapi.testclient import TestClient
from rasterio.transform import Affine

ROOT = Path(__file__).resolve().parents[1]
TERRAIN = ROOT / "data" / "yantai_rs" / "terrain" / "p07"


@pytest.fixture(scope="module")
def client():
    from app.main import app

    return TestClient(app)


def _manifest() -> dict:
    current = json.loads((TERRAIN / "current.json").read_text(encoding="utf-8"))
    return json.loads((TERRAIN / current["active_version"] / "manifest.json").read_text(encoding="utf-8"))


def test_manifest_endpoint(client):
    resp = client.get("/api/yantai/terrain/p07/manifest")
    assert resp.status_code == 200
    payload = resp.json()
    manifest = _manifest()
    assert payload["version"] == manifest["version"]
    assert payload["dem"]["width"] == 184
    assert payload["manifest_url"] == "/api/yantai/terrain/p07/manifest"


def test_asset_endpoint_and_headers(client):
    manifest = _manifest()
    name = manifest["dem"]["buffer_url"].rsplit("/", 1)[-1]
    version = manifest["version"]
    resp = client.get(f"/api/yantai/terrain/p07/{version}/{name}")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/octet-stream")
    assert "immutable" in resp.headers.get("cache-control", "")
    assert len(resp.content) == 184 * 191 * 4
    webp = manifest["imagery"]["scenes"][0]["url"].rsplit("/", 1)[-1]
    resp = client.get(f"/api/yantai/terrain/p07/{version}/{webp}")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/webp"


def test_asset_path_traversal_and_unknown(client):
    version = _manifest()["version"]
    assert client.get("/api/yantai/terrain/p07/v20200101_01/dsm_utm30.f32").status_code == 404
    assert client.get("/api/yantai/terrain/p07/not-a-version/dsm_utm30.f32").status_code == 400
    assert client.get("/api/yantai/terrain/p07/%s/..%%2F..%%2Fetc%%2Fpasswd" % version).status_code == 404
    assert client.get("/api/yantai/terrain/p07/%s/unknown.bin" % version).status_code == 404
    assert client.get("/api/yantai/terrain/unknown/manifest").status_code == 404


def test_profile_matches_local_raster(client):
    manifest = _manifest()
    version = manifest["version"]
    dem = manifest["dem"]
    path = TERRAIN / version / dem["cog_url"].rsplit("/", 1)[-1]
    a = [250200.0, 4114200.0]
    b = [252900.0, 4116100.0]
    resp = client.post("/api/yantai/terrain/p07/profile",
                       json={"from_utm": a, "to_utm": b, "step_m": 15})
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True
    assert len(payload["points"]) > 10

    a0, _, a2, _, a4, a5 = dem["affine"]
    nodata = float(dem["nodata"])
    with rasterio.open(path) as src:
        arr = src.read(1).astype("float64")
    rows, cols = arr.shape

    def local_sample(east, north):
        fx = (east - a2) / a0 - 0.5
        fy = (north - a5) / a4 - 0.5
        ix = int(math.floor(fx))
        iy = int(math.floor(fy))
        if not (0 <= ix < cols - 1 and 0 <= iy < rows - 1):
            return None
        tx = fx - ix
        ty = fy - iy
        patch = arr[iy:iy + 2, ix:ix + 2]
        if np.any(patch == nodata):
            return None
        return float((patch[0, 0] * (1 - tx) + patch[0, 1] * tx) * (1 - ty) +
                     (patch[1, 0] * (1 - tx) + patch[1, 1] * tx) * ty)

    diffs = []
    for point in payload["points"]:
        expected = local_sample(point["utm_e"], point["utm_n"])
        if expected is None:
            assert point["valid"] is False
            continue
        assert point["valid"] is True
        diffs.append(abs(point["elev_m"] - expected))
    assert diffs and max(diffs) <= 0.1, f"前后端剖面最大偏差 {max(diffs) if diffs else 'n/a'}"


def test_sandbox_state_and_geometry(client):
    resp = client.get("/api/yantai/p07/sandbox")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["data_state"] in {"ok", "no_change", "missing_imagery", "missing_data"}
    assert payload["terrain_manifest_url"] == "/api/yantai/terrain/p07/manifest"
    assert payload["terrain"]["manifest_url"] == "/api/yantai/terrain/p07/manifest"
    assert payload["imagery_manifest"]["version"] == _manifest()["version"]
    assert payload["imagery_manifest"]["scenes"]
    changes = payload["changes"]
    assert changes
    first = changes[0]
    assert first["geometry_utm"]["type"] in {"Polygon", "MultiPolygon"}
    assert first["area_ha_utm"] > 0


def test_regions_carry_terrain_manifest(client):
    resp = client.get("/api/yantai/regions")
    assert resp.status_code == 200
    items = {item["id"]: item for item in resp.json()["items"]}
    assert "p07_2023b" in items
    assert items["p07_2023b"]["terrain_manifest_url"] == "/api/yantai/terrain/p07/manifest"
    assert items["p07_2023b"]["terrain_brief"]["version"] == _manifest()["version"]
    if "p01" in items:
        # P01 清单已生产时必须下发；未生产时显式中性降级
        assert (items["p01"]["terrain_manifest_url"] == "/api/yantai/terrain/p01/manifest"
                or items["p01"]["fallback_mode"] == "neutral_terrain")


def test_event_terrain_fields_utm_geometry_and_area():
    """直接测事件地形归属与米制重算，不依赖 warning_store 的 cases 表。"""
    from app.yantai_api import _event_terrain_fields

    polygon = {
        "type": "Polygon",
        "coordinates": [[
            [120.2330, 37.1370], [120.2350, 37.1370],
            [120.2350, 37.1390], [120.2330, 37.1390],
            [120.2330, 37.1370],
        ]],
    }
    fields = _event_terrain_fields({"center_lonlat": [120.234, 37.138],
                                    "geometry": polygon, "area_ha": 1.0})
    assert fields["aoi_id"] == "p07"
    assert fields["terrain_manifest_url"] == "/api/yantai/terrain/p07/manifest"
    assert fields["geometry_utm"]["type"] == "Polygon"
    assert fields["area_ha"] > 0
    assert fields["area_ha_original"] == 1.0
    # 区域外事件必须显式中性降级，而不是偷偷用 P07 地形
    outside = _event_terrain_fields({"center_lonlat": [121.20, 37.50],
                                     "geometry": polygon})
    assert outside["aoi_id"] is None
    assert outside["terrain_manifest_url"] is None
    assert outside["fallback_mode"] == "neutral_terrain"


def test_p07_real_prototype_fields(client):
    resp = client.get("/api/yantai/p07/real")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["is_prototype"] is True
    assert payload["building_height_source"] == "rule_estimated_from_footprint"
    assert "非实测高程" in payload["elevation_note"]

def test_manifest_corruption_falls_back_to_previous(tmp_path, monkeypatch):
    """active 清单损坏时必须回退 previous，且上一版也不可用时才 404。"""
    import json as _json

    import app.yantai_api as api
    from fastapi import HTTPException

    root = tmp_path / "p07"
    good = root / "v20260101_01"
    bad = root / "v20260102_01"
    good.mkdir(parents=True)
    bad.mkdir(parents=True)
    (good / "manifest.json").write_text(_json.dumps({
        "version": "v20260101_01",
        "dem": {"width": 184},
        "crs": {"horizontal": "EPSG:32651"},
        "imagery": {"scenes": []},
    }), encoding="utf-8")
    (bad / "manifest.json").write_text("{not-json", encoding="utf-8")
    (root / "current.json").write_text(_json.dumps({
        "active_version": "v20260102_01",
        "previous_version": "v20260101_01",
    }), encoding="utf-8")
    monkeypatch.setattr(api, "TERRAIN_ROOT", tmp_path)
    assert api._terrain_manifest_path("p07") == good / "manifest.json"

    (good / "manifest.json").write_text("{}", encoding="utf-8")
    with pytest.raises(HTTPException) as exc:
        api._terrain_manifest_path("p07")
    assert exc.value.status_code == 404
