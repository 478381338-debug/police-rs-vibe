"""D1：陆地有效比例字段规则（2026-12-14）。

区分“实测 0”与“无数据”，验证分母只算目标范围内可参与分析的像元，
零分母/缺波段/形状不一致各自有显式原因；整景云量不得代替区域有效比例。
"""
from __future__ import annotations

import numpy as np
import pytest

from scripts.yantai_merge_multisource import _valid_ratio_of
from mining_watch.landcover import valid_ratio_land


def _bbox():
    return [120.0, 37.0, 120.01, 37.01]


def test_all_valid_returns_one(tmp_path):
    valid = np.ones((4, 5), dtype=bool)
    result = valid_ratio_land(valid, _bbox(), None, root=tmp_path / "no-landcover")
    assert result["valid_ratio"] == 1.0
    assert result["denominator"] == "all_no_worldcover"


def test_half_valid_returns_half(tmp_path):
    valid = np.zeros((4, 4), dtype=bool)
    valid[:, :2] = True
    result = valid_ratio_land(valid, _bbox(), None, root=tmp_path / "no-landcover")
    assert result["valid_ratio"] == 0.5


def test_full_occlusion_is_measured_zero_not_missing(tmp_path):
    valid = np.zeros((4, 4), dtype=bool)
    result = valid_ratio_land(valid, _bbox(), None, root=tmp_path / "no-landcover")
    assert result["valid_ratio"] == 0.0
    # 实测 0 必须保留为数值，不能改成 None/缺失。
    assert result["valid_ratio"] is not None


def test_land_denominator_excludes_water():
    valid = np.ones((2, 2), dtype=bool)
    lc = np.array([[70, 70], [80, 80]])  # 80=永久水体
    result = valid_ratio_land(valid, _bbox(), None, lc=lc)
    assert result["denominator"] == "land"
    assert result["valid_ratio_land"] == 1.0
    assert result["land_fraction"] == 0.5
    assert result["valid_ratio_all"] == 1.0


def test_zero_land_denominator_is_missing_not_zero():
    valid = np.ones((2, 2), dtype=bool)
    lc = np.full((2, 2), 80)
    result = valid_ratio_land(valid, _bbox(), None, lc=lc)
    assert result["denominator"] == "all_no_land"
    assert result["valid_ratio_land"] is None


def test_shape_mismatch_rejected():
    with pytest.raises(ValueError):
        valid_ratio_land(np.ones((2, 2), dtype=bool), _bbox(), None,
                         lc=np.ones((3, 3)))


def test_invalid_mask_must_be_2d():
    with pytest.raises(ValueError):
        valid_ratio_land(np.ones((2, 2, 2), dtype=bool), _bbox(), None)


def test_producer_ratio_zero_is_real_value():
    ratio, source, _ = _valid_ratio_of({"valid_frac": 0.0})
    assert ratio == 0.0 and source == "valid_frac_producer"


def test_derived_ratio_zero_is_real_value():
    ratio, source, _ = _valid_ratio_of({"valid_dates_count": 0,
                                        "valid_frac_denominator": 20})
    assert ratio == 0.0 and source == "derived_valid_dates_over_target_scenes"


def test_legacy_export_missing_band_is_missing_with_reason():
    ratio, source, reason = _valid_ratio_of(
        {"valid_dates_count_status": "missing_band_legacy_export"})
    assert ratio is None and source == "missing_source"
    assert "旧版" in reason


def test_cloud_cover_never_substitutes_valid_ratio():
    ratio, source, reason = _valid_ratio_of({"cloud_pct": 12})
    assert ratio is None and source == "missing_source"
    assert reason and "云量" not in reason  # 不把云量当有效比例


def test_zero_denominator_is_missing():
    ratio, source, _ = _valid_ratio_of({"valid_dates_count": 5,
                                        "valid_frac_denominator": 0})
    assert ratio is None and source == "missing_source"


def test_ratio_out_of_range_not_clamped_silently():
    # 生产者异常值原样返回，由调用方按来源判定，不做静默截断。
    ratio, source, _ = _valid_ratio_of({"valid_frac": 1.2})
    assert ratio == 1.2 and source == "valid_frac_producer"
