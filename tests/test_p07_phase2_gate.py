"""P07 二期资料门禁检查器的合成数据测试。"""
from __future__ import annotations

import json

import numpy as np
import rasterio
from rasterio.transform import from_origin
from rasterio.warp import transform_bounds

from scripts.p07_phase2_gate_check import gate2, gate3


def _write_dtm(path, values, res=1.0, origin=(240000.0, 4148000.0)):
    profile = {
        "driver": "GTiff", "height": values.shape[0], "width": values.shape[1],
        "count": 1, "dtype": "float32", "crs": "EPSG:32651",
        "transform": from_origin(origin[0], origin[1], res, res),
        "nodata": -9999.0,
    }
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(values.astype("float32"), 1)


def test_gate2_passes_on_same_grid(tmp_path):
    base = np.full((24, 24), 100.0, dtype="float64")
    rng = np.random.default_rng(7)
    before = base + rng.normal(0, 0.03, base.shape)
    after = before + rng.normal(0, 0.03, base.shape)
    a = tmp_path / "before.tif"
    b = tmp_path / "after.tif"
    _write_dtm(a, before)
    _write_dtm(b, after)
    with rasterio.open(a) as src:
        bbox = transform_bounds(src.crs, "EPSG:4326", *src.bounds)
    result = gate2(a, b, list(bbox))
    assert result["ok"] is True
    ids = {item["id"]: item for item in result["checks"]}
    assert ids["crs"]["status"] == "pass"
    assert ids["grid"]["status"] == "pass"
    assert ids["overlap"]["status"] == "pass"
    assert "minLoD" in ids["min_lod"]["detail"]


def test_gate2_blocks_mixed_grid(tmp_path):
    a = tmp_path / "a.tif"
    b = tmp_path / "b.tif"
    _write_dtm(a, np.full((20, 20), 100.0), res=1.0)
    _write_dtm(b, np.full((20, 20), 100.0), res=2.0, origin=(240010.0, 4148000.0))
    with rasterio.open(a) as src:
        bbox = transform_bounds(src.crs, "EPSG:4326", *src.bounds)
    result = gate2(a, b, list(bbox))
    assert result["ok"] is False
    assert {item["id"] for item in result["blockers"]} >= {"resolution", "grid"}


def test_gate3_accepts_complete_boreholes(tmp_path):
    geology = tmp_path / "geology.geojson"
    geology.write_text(json.dumps({"type": "FeatureCollection", "features": []}), encoding="utf-8")
    boreholes = tmp_path / "boreholes.csv"
    boreholes.write_text(
        "hole_id,lon,lat,elevation_m,depth_m,lithology\n"
        "ZK01,120.20,37.15,150.0,30.0,花岗岩\n"
        "ZK02,120.21,37.16,152.0,25.0,强风化\n"
        "ZK03,120.22,37.17,149.0,28.0,第四系\n",
        encoding="utf-8",
    )
    result = gate3(geology, boreholes, None)
    assert result["ok"] is True
    ids = {item["id"]: item for item in result["checks"]}
    assert ids["boreholes.count"]["status"] == "pass"
    assert ids["boreholes.columns"]["status"] == "pass"
    assert ids["profile"]["status"] == "warn"