"""P02B 修复前/后测试：双源低重叠覆盖塌缩 & 多源强冲突显式门控。"""
from __future__ import annotations

import numpy as np

from mining_watch.river_balance import compute_water_balance


def _base_arrays():
    H, W = 40, 40
    corridor = np.zeros((H, W), dtype=bool)
    corridor[5:35, 10:30] = True  # 600 px
    vv_pre = np.full((H, W), -10.0, dtype=np.float32)
    vv_pre[12:28, 15:25] = -20.5
    vv_post = vv_pre.copy()
    vv_post[7:11, 25:29] = -21.0
    mndwi_pre = np.full((H, W), -0.25, dtype=np.float32)
    mndwi_pre[12:28, 15:25] = 0.25
    mndwi_post = mndwi_pre.copy()
    mndwi_post[7:11, 25:29] = 0.28
    return corridor, vv_pre, vv_post, mndwi_pre, mndwi_post


def test_p02b_disjoint_high_coverage_does_not_collapse_to_gap():
    """光学覆盖 50%、SAR 覆盖 50%，但交集仅约 6.7% 时，不应把 valid 塌缩为交集并误判 gap。"""
    corridor, vv_pre, vv_post, mndwi_pre, mndwi_post = _base_arrays()
    # SAR only valid on top rows [5:21], optical only valid on bottom rows [19:35]
    vv_pre_part = vv_pre.copy()
    vv_post_part = vv_post.copy()
    vv_pre_part[21:, :] = np.nan
    vv_post_part[21:, :] = np.nan
    opt_valid = np.zeros((40, 40), dtype=bool)
    opt_valid[19:35, 10:30] = True

    res = compute_water_balance(
        corridor,
        vv_pre=vv_pre_part, vv_post=vv_post_part,
        mndwi_pre=mndwi_pre, mndwi_post=mndwi_post,
        opt_valid_pre=opt_valid, opt_valid_post=opt_valid,
    )
    st = res.stats
    assert st["valid_ratio"] >= 0.45, f"覆盖塌缩为交集: {st}"
    assert st["observation_status"] != "gap", st
    assert st["source_mode"] in ("optical_only", "sar_only"), st


def test_p02b_multi_source_conflict_exposes_explicit_fields():
    """SAR 判水体 vs 光学强非水体冲突时，stats 必须显式标记冲突，不能静默 valid。"""
    corridor, vv_pre, vv_post, mndwi_pre, mndwi_post = _base_arrays()
    mndwi_conflict = mndwi_pre.copy()
    mndwi_conflict[7:11, 25:29] = -0.35  # 16 px conflict with SAR -21 dB
    valid_all = np.ones((40, 40), dtype=bool)

    res = compute_water_balance(
        corridor,
        vv_pre=vv_pre, vv_post=vv_post,
        mndwi_pre=mndwi_pre, mndwi_post=mndwi_conflict,
        opt_valid_pre=valid_all, opt_valid_post=valid_all,
    )
    st = res.stats
    assert st.get("has_source_conflict") is True, f"缺少显式冲突标志: {st}"
    assert (st.get("conflict_px") or 0) >= 10, st
    assert st.get("review_stop_recommended") is True, st
    assert st["isolated_pit_water_ha"] == 0.0, st


def test_p02b_consistent_dual_source_no_false_conflict():
    """双源一致时不应误报冲突。"""
    corridor, vv_pre, vv_post, mndwi_pre, mndwi_post = _base_arrays()
    valid_all = np.ones((40, 40), dtype=bool)
    res = compute_water_balance(
        corridor,
        vv_pre=vv_pre, vv_post=vv_post,
        mndwi_pre=mndwi_pre, mndwi_post=mndwi_post,
        opt_valid_pre=valid_all, opt_valid_post=valid_all,
    )
    st = res.stats
    assert st.get("has_source_conflict") is False, st
    assert st.get("conflict_px") == 0, st
    assert st["observation_status"] == "valid", st
    assert st["isolated_pit_water_ha"] > 0.0, st
