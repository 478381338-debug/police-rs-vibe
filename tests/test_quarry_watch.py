"""采石扩边检测必须在同一位置得到独立成像复核。"""
from pathlib import Path

import numpy as np
import pytest
from rasterio.transform import from_origin

from mining_watch.quarry_watch import Detector, osc


SHAPE = (24, 28)


def _observation(date, changes=None, *, clear=True):
    bare = np.zeros(SHAPE, dtype=bool)
    bare[4:12, 2:4] = True  # 历史采石面，为边缘扰动提供背景。
    if changes is not None:
        bare[changes] = True
    return {
        "scene": {"date": date, "year": date[:4], "scene_id": date},
        "valid": np.full(SHAPE, clear, dtype=bool),
        "water": np.zeros(SHAPE, dtype=bool),
        "albedo": np.where(bare, 0.31, 0.18),
        "ndvi": np.where(bare, 0.05, 0.52),
        "bsi": np.where(bare, 0.35, -0.12),
        "mndwi": np.full(SHAPE, -0.2),
    }


@pytest.fixture
def detector(monkeypatch):
    monkeypatch.setattr(osc, "load_manifest", lambda _: {"scenes": [{}]})
    monkeypatch.setattr(Detector, "_shape", lambda _: SHAPE)
    monkeypatch.setattr(Detector, "_transform", lambda _: from_origin(260000, 4113000, 20, 20))
    monkeypatch.setattr(Detector, "_terrain", lambda _: (np.full(SHAPE, 12.0),
                                                       np.zeros(SHAPE)))
    monkeypatch.setattr(Detector, "_worldcover", lambda _: np.full(SHAPE, 60))
    return Detector(cache_dir=Path("unused"))


@pytest.mark.parametrize("second_columns, second_date, expected_pixels", [
    (slice(12, 20), "2025-06-16", 0),   # 仅相邻，空间上无复现。
    (slice(5, 13), "2025-06-15", 0),    # 有重叠，但只间隔 14 天。
    (slice(5, 13), "2025-06-16", 56),   # 只发布两次均出现的 7×8 像元。
])
def test_detect_limits_extent_to_repeated_pixels(
        detector, monkeypatch, second_columns, second_date, expected_pixels):
    observations = [_observation(f"{year}-06-01") for year in (2022, 2023, 2024)]
    observations.extend([
        _observation("2025-06-01", (slice(4, 12), slice(4, 12))),
        _observation("2025-06-08", (slice(4, 12), slice(4, 12)), clear=False),
        _observation(second_date, (slice(4, 12), second_columns)),
    ])
    monkeypatch.setattr(osc, "daily_observations", lambda *_: observations)

    result = detector.detect()

    assert result["summary"]["persistent_candidate_pixels"] == expected_pixels
    assert result["candidates"][1]["valid_ratio"] == 0.0
    assert len(result["events"]) == int(expected_pixels > 0)
    if expected_pixels:
        props = result["events"][0]["properties"]
        assert props["area_m2_utm32651"] == expected_pixels * 400
        assert props["first_alarm_date"] == "2025-06-01"
        assert props["confirmed_date"] == second_date
        assert props["confirm_count"] == 2
