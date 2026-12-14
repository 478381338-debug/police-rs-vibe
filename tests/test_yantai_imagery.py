"""同步影像精查：清单、双网格一致性与统计口径回归。"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import rasterio
from fastapi.testclient import TestClient
from rasterio.features import rasterize
from shapely.geometry import shape

from app.main import app

ROOT = Path(__file__).resolve().parent.parent
PAIRS = ROOT / "data" / "yantai_rs" / "pairs"


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


def _manifest(pair_id: str) -> dict:
    pointer = PAIRS / pair_id / "current.json"
    if not pointer.is_file():
        pytest.skip(f"{pair_id} 尚未构建")
    version = json.loads(pointer.read_text(encoding="utf-8"))["version_id"]
    return json.loads((PAIRS / pair_id / "versions" / version /
                       "manifest.json").read_text(encoding="utf-8"))


def test_pairs_list_contract(client):
    payload = client.get("/api/yantai/imagery/pairs").json()
    items = payload["items"]
    ids = {item["pair_id"] for item in items}
    assert {"p07_2023b", "p07_recent", "p01"} <= ids
    for item in items:
        assert item["status"] in {"ready_pair", "preview_only", "single_phase",
                                  "geometry_only", "low_coverage", "registration_failed"}
        assert item["phases"]
        if item["kind"] == "region_pair" and item["status"] == "ready_pair":
            assert item["quant_ready"] is True
            assert item["grids"]["g10"]["width"] % 2 == 0
            assert item["grids"]["g10"]["width"] == item["grids"]["g20"]["width"] * 2


def test_grid_alignment_and_aggregation():
    manifest = _manifest("p07_2023b")
    e0, n0, e1, n1 = manifest["extent_bounds_utm"]
    assert e0 % 20 == 0 and n0 % 20 == 0 and e1 % 20 == 0 and n1 % 20 == 0
    assert (e1 - e0) % 10 == 0 and (n1 - n0) % 10 == 0

    root = PAIRS / "p07_2023b" / "versions" / manifest["version_id"]
    with rasterio.open(root / "grid10m.tif") as s10, \
            rasterio.open(root / "grid20m.tif") as s20:
        names10 = list(s10.descriptions)
        names20 = list(s20.descriptions)
        b02 = s10.read(names10.index("base_b02") + 1)
        ref = s10.read(names10.index("base_b02") + 1)
        agg = s20.read(names20.index("base_b02") + 1)
        # 抽查 20 个随机 2×2 块：有效子像元≥3 时等于均值，否则 NaN。
        rng = np.random.default_rng(7)
        rows = rng.integers(0, b02.shape[0] // 2, size=20)
        cols = rng.integers(0, b02.shape[1] // 2, size=20)
        for row, col in zip(rows, cols):
            block = b02[row * 2:row * 2 + 2, col * 2:col * 2 + 2].astype("float64")
            valid = np.isfinite(block)
            count = int(valid.sum())
            expected = float(block[valid].mean()) if count >= 3 else np.nan
            actual = float(agg[row, col])
            if np.isnan(expected):
                assert np.isnan(actual)
            else:
                assert actual == pytest.approx(expected, abs=1e-6)
        assert ref.shape == b02.shape


def test_point_stats_matches_dataset_and_input_guard(client):
    manifest = _manifest("p07_2023b")
    root = PAIRS / "p07_2023b" / "versions" / manifest["version_id"]
    with rasterio.open(root / "grid10m.tif") as src:
        names = list(src.descriptions)
        ndvi_base = src.read(names.index("ndvi_base") + 1)
        d_ndvi = src.read(names.index("d_ndvi") + 1)
        mask = src.read(names.index("mask_base") + 1)
        transform = src.transform
    # 选一个共同有效且差值明确的像元
    candidates = np.argwhere(np.isfinite(d_ndvi) & (mask == 0))
    assert candidates.size
    row, col = candidates[len(candidates) // 3]
    x = transform.c + (col + 0.5) * 10
    y = transform.f - (row + 0.5) * 10
    response = client.post(
        "/api/yantai/imagery/p07_2023b/stats",
        json={"mode": "point", "crs": "EPSG:32651",
              "geometry": {"type": "Point", "coordinates": [x, y]}},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is True
    assert body["ndvi"]["base"] == pytest.approx(float(ndvi_base[row, col]), abs=1e-4)
    assert body["ndvi"]["delta"] == pytest.approx(float(d_ndvi[row, col]), abs=1e-4)

    outside = client.post(
        "/api/yantai/imagery/p07_2023b/stats",
        json={"mode": "point", "geometry": {"type": "Point", "coordinates": [0, 0]}},
    )
    assert outside.status_code == 400


def test_polygon_stats_independent_recompute(client):
    manifest = _manifest("p07_2023b")
    root = PAIRS / "p07_2023b" / "versions" / manifest["version_id"]
    with rasterio.open(root / "grid10m.tif") as src:
        names = list(src.descriptions)
        base = src.read(names.index("ndvi_base") + 1)
        now = src.read(names.index("ndvi_now") + 1)
        mb = src.read(names.index("mask_base") + 1)
        mn = src.read(names.index("mask_now") + 1)
        transform = src.transform
        height, width = src.height, src.width
    # 取中心 400×300 m 矩形
    cx = transform.c + width * 5
    cy = transform.f - height * 5
    geom = {"type": "Polygon", "coordinates": [[
        [cx - 200, cy - 150], [cx + 200, cy - 150],
        [cx + 200, cy + 150], [cx - 200, cy + 150], [cx - 200, cy - 150]]]}
    response = client.post(
        "/api/yantai/imagery/p07_2023b/stats",
        json={"mode": "polygon", "crs": "EPSG:32651", "geometry": geom},
    )
    assert response.status_code == 200
    body = response.json()

    inside = rasterize([(shape(geom), 1)], out_shape=(height, width),
                       transform=transform, fill=0, dtype="uint8").astype(bool)
    common = inside & (mb == 0) & (mn == 0) & np.isfinite(base) & np.isfinite(now)
    expected_common = int(common.sum())
    expected_median = float(np.median(now[common] - base[common]))
    assert body["ndvi"]["valid_common"] == expected_common
    assert body["ndvi"]["diff_median"] == pytest.approx(expected_median, abs=1e-5)


def test_version_layer_whitelist(client):
    manifest = _manifest("p07_2023b")
    version = manifest["version_id"]
    ok = client.get(f"/api/yantai/imagery/p07_2023b/v/{version}/before_rgb.png")
    assert ok.status_code == 200
    assert ok.headers["cache-control"] == "public, max-age=31536000, immutable"
    for bad in ("manifest.json", "../manifest.json", "grid10m.tif"):
        response = client.get(f"/api/yantai/imagery/p07_2023b/v/{version}/{bad}")
        assert response.status_code == 404
    traversal = client.get(f"/api/yantai/imagery/p07_2023b/v/{version}/..%2Fmanifest.json")
    assert traversal.status_code == 404


def test_event_pack_phase_stats(client):
    index_path = PAIRS / "events" / "MINING-BELT-ANN-01" / "index.json"
    if not index_path.is_file():
        pytest.skip("事件证据包尚未构建")
    index = json.loads(index_path.read_text(encoding="utf-8"))
    phases = index["phases"]
    assert len(phases) >= 2
    detail = client.get("/api/yantai/imagery/pairs/MINING-BELT-ANN-01")
    assert detail.status_code == 200
    assert detail.json()["kind"] == "event_pack"
    base, now = phases[0], phases[-1]
    x = (base["bounds_utm"][0] + base["bounds_utm"][2]) / 2
    y = (base["bounds_utm"][1] + base["bounds_utm"][3]) / 2
    response = client.post(
        "/api/yantai/imagery/MINING-BELT-ANN-01/stats",
        json={"mode": "point", "crs": "EPSG:32651",
              "base_phase": base["phase"], "now_phase": now["phase"],
              "geometry": {"type": "Point", "coordinates": [x, y]}},
    )
    assert response.status_code == 200
    body = response.json()
    assert [p["role"] for p in body["phases"]] == [base["phase"], now["phase"]]

    same = client.post(
        "/api/yantai/imagery/MINING-BELT-ANN-01/stats",
        json={"mode": "point", "crs": "EPSG:32651",
              "base_phase": base["phase"], "now_phase": base["phase"],
              "geometry": {"type": "Point", "coordinates": [x, y]}},
    )
    assert same.status_code == 400


def test_oversized_polygon_rejected(client):
    ring = [[120.0 + i * 0.01, 37.0] for i in range(600)]
    response = client.post(
        "/api/yantai/imagery/p07_2023b/stats",
        json={"mode": "polygon",
              "geometry": {"type": "Polygon", "coordinates": [ring]}},
    )
    assert response.status_code == 400

def test_preview_reference_points_match_api(client):
    """方案 20261214 预览里的两个点：实际 API 必须给出同一数值与同一空值语义。"""
    manifest = _manifest("p07_2023b")
    root = PAIRS / "p07_2023b" / "versions" / manifest["version_id"]
    with rasterio.open(root / "grid10m.tif") as src:
        transform = src.transform
    points = [(661, 286), (581, 265)]
    bodies = []
    for col, row in points:
        x = transform.c + (col + 0.5) * 10
        y = transform.f - (row + 0.5) * 10
        response = client.post(
            "/api/yantai/imagery/p07_2023b/stats",
            json={"mode": "point", "crs": "EPSG:32651",
                  "version_id": manifest["version_id"],
                  "geometry": {"type": "Point", "coordinates": [x, y]}},
        )
        assert response.status_code == 200, response.text
        bodies.append(response.json())
    first, second = bodies
    assert first["ndvi"]["delta"] == pytest.approx(0.091004, abs=1e-6)
    assert first["bsi"]["delta"] == pytest.approx(0.005003, abs=1e-6)
    assert first["mask"]["base_label"] == "有效陆地"
    assert first["mask"]["now_label"] == "有效陆地"
    assert second["mask"]["base_label"] == "有效陆地"
    assert second["mask"]["now_label"] == "云"
    assert second["valid"] is False
    assert second["ndvi"]["delta"] is None and second["bsi"]["delta"] is None
