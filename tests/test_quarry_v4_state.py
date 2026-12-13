"""方案 A0 回归：跨年不拼凑、恢复重置、扩边语境、漏斗与身份继承。

对应《烟台采矿活动识别算法优化与验收方案-优化版-20261209》：
  §2.1 三态滑动状态机（窗口上限 + 恢复重置 + 云遮挡不重置）；
  §2.2 取消斑块内 WorldCover 裸地占比硬筛，改边界邻接/最近距离；
  §2.4 全阶段漏斗可归因；
  §3.3 site_track_id 空间继承与期次切换。
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from rasterio.transform import from_origin

from mining_watch import site_tracks
from mining_watch.quarry_watch import Detector, Settings, _persistent_mask, osc

SHAPE = (24, 28)
CORE = (slice(4, 12), slice(2, 4))


def _obs(date, changes=None, *, clear=True, core=CORE, water=None):
    bare = np.zeros(SHAPE, dtype=bool)
    bare[core] = True
    if changes is not None:
        bare[changes] = True
    return {
        "scene": {"date": date, "year": date[:4], "scene_id": date},
        "valid": np.full(SHAPE, clear, dtype=bool),
        "water": np.zeros(SHAPE, dtype=bool) if water is None else water,
        "albedo": np.where(bare, 0.31, 0.18),
        "ndvi": np.where(bare, 0.05, 0.52),
        "bsi": np.where(bare, 0.35, -0.12),
        "mndwi": np.full(SHAPE, -0.2),
    }


def _detector(monkeypatch, worldcover=60, settings=None):
    monkeypatch.setattr(osc, "load_manifest", lambda _: {"scenes": [{}]})
    monkeypatch.setattr(Detector, "_shape", lambda _: SHAPE)
    monkeypatch.setattr(Detector, "_transform",
                        lambda _: from_origin(260000, 4113000, 20, 20))
    monkeypatch.setattr(Detector, "_terrain",
                        lambda _: (np.full(SHAPE, 12.0), np.zeros(SHAPE)))
    monkeypatch.setattr(Detector, "_worldcover",
                        lambda _: np.full(SHAPE, worldcover))
    return Detector(cache_dir=Path("unused"), settings=settings or Settings())


def _baseline():
    return [_obs(f"{year}-06-01") for year in (2022, 2023, 2024)]


# --------------------------------------------------------- 状态机单元行为
def test_cross_year_isolated_pairs_do_not_stitch():
    """2025-05 与 2026-08 各命中一次、其间只有云遮挡 → 不确认。"""
    shape = (1, 1)
    hit = np.ones(shape, dtype=bool)
    miss = np.zeros(shape, dtype=bool)
    observations = [("2025-05-20", hit), ("2026-08-03", hit)]
    valids = [np.ones(shape, dtype=bool),
              np.ones(shape, dtype=bool)]
    # 期间全是无效观测（云），不触发恢复重置，但窗口上限阻断跨年配对。
    observations = [("2025-05-20", hit),
                    ("2025-06-10", miss), ("2025-09-17", miss),
                    ("2026-08-03", hit)]
    valids = [np.ones(shape, dtype=bool), np.zeros(shape, dtype=bool),
              np.zeros(shape, dtype=bool), np.ones(shape, dtype=bool)]
    out = _persistent_mask(observations, 15, max_window_days=90,
                           recovery_limit=2, valid_masks=valids)
    assert not out.any()


def test_window_allows_two_hits_within_span():
    shape = (1, 1)
    hit = np.ones(shape, dtype=bool)
    valid = np.ones(shape, dtype=bool)
    out = _persistent_mask([("2025-05-20", hit), ("2025-06-04", hit)],
                           15, max_window_days=90, recovery_limit=2,
                           valid_masks=[valid, valid])
    assert out.any()


def test_recovery_reset_breaks_episode():
    """命中后连续两次有效观测恢复正常 → 关闭本期，孤立再命中不确认。"""
    shape = (1, 1)
    hit = np.ones(shape, dtype=bool)
    miss = np.zeros(shape, dtype=bool)
    valid = np.ones(shape, dtype=bool)
    out = _persistent_mask(
        [("2025-06-01", hit), ("2025-06-10", miss), ("2025-06-20", miss),
         ("2025-08-15", hit)],
        15, max_window_days=90, recovery_limit=2,
        valid_masks=[valid, valid, valid, valid])
    assert not out.any()


def test_cloud_gap_is_not_recovery():
    """命中后观测缺失（云）不触发重置，下一次命中仍可确认。"""
    shape = (1, 1)
    hit = np.ones(shape, dtype=bool)
    valid = np.ones(shape, dtype=bool)
    invalid = np.zeros(shape, dtype=bool)
    out = _persistent_mask(
        [("2025-06-01", hit), ("2025-06-10", hit), ("2025-06-20", hit)],
        15, max_window_days=90, recovery_limit=2,
        valid_masks=[valid, invalid, valid])
    assert out.any()


# ------------------------------------------------------------- 端到端场景
def test_expansion_into_shrub_is_kept_and_far_patch_is_dropped(monkeypatch):
    """WorldCover=30（灌草）但紧邻矿面的扩边保留；远离矿面的孤立亮斑剔除。"""
    detector = _detector(monkeypatch, worldcover=30)
    observations = _baseline()
    observations.extend([
        _obs("2025-06-01", (slice(4, 12), slice(4, 12))),
        _obs("2025-06-20", (slice(4, 12), slice(4, 12))),
        # 远离矿面的孤立亮斑（在缓冲带内但边界不邻接）
        _obs("2025-06-01", (slice(16, 21), slice(7, 13))),
        _obs("2025-06-20", (slice(16, 21), slice(7, 13))),
    ])
    monkeypatch.setattr(osc, "daily_observations", lambda *_: observations)

    result = detector.detect()

    assert len(result["events"]) == 1
    props = result["events"][0]["properties"]
    assert props["worldcover"] == 30
    assert props["edge_adjacency"] >= 0.15
    assert result["summary"]["funnel"]["blocked"].get("context") == 1


def test_funnel_accounts_every_component(monkeypatch):
    detector = _detector(monkeypatch)
    observations = _baseline()
    observations.extend([
        _obs("2025-06-01", (slice(4, 12), slice(4, 12))),
        _obs("2025-06-20", (slice(4, 12), slice(4, 12))),
    ])
    monkeypatch.setattr(osc, "daily_observations", lambda *_: observations)

    summary = detector.detect()["summary"]
    funnel = summary["funnel"]
    blocked_total = sum(funnel["blocked"].values())
    assert funnel["components"] == blocked_total + funnel["events"] + \
        funnel.get("skipped_no_record", 0)
    assert funnel["raw_candidate_pixels"] > 0
    assert summary["observed_through"] == "2025-06-20"


def test_rank_score_and_change_interval_present(monkeypatch):
    detector = _detector(monkeypatch)
    observations = _baseline()
    observations.extend([
        _obs("2025-06-01", (slice(4, 12), slice(4, 12))),
        _obs("2025-06-20", (slice(4, 12), slice(4, 12))),
    ])
    monkeypatch.setattr(osc, "daily_observations", lambda *_: observations)

    props = detector.detect()["events"][0]["properties"]

    assert 0.0 <= props["rank_score_continuous"] <= 100.0
    assert props["evidence_coverage"] < 1.0  # 无 L2/L3/L4 输入，如实标缺测
    assert props["first_visible_date"] == "2025-06-01"
    assert props["last_unseen_date"] in (None, "2024-06-01")
    assert props["change_interval"][1] == "2025-06-01"


# --------------------------------------------------------------- 身份继承
def _feature(event_id, lon, lat, first, confirmed, area, sha="a" * 64):
    return {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [[
            [lon, lat], [lon + 0.002, lat], [lon + 0.002, lat + 0.002],
            [lon, lat + 0.002], [lon, lat]]]},
        "properties": {"event_id": event_id, "first_alarm_date": first,
                       "confirmed_date": confirmed, "area_ha": area,
                       "geom_sha256": sha},
    }


def test_site_track_inherits_and_rolls_episode(tmp_path):
    registry = tmp_path / "registry.json"
    first = site_tracks.assign_tracks(
        [_feature("E1", 120.30, 37.13, "2025-06-01", "2025-06-20", 5.0)],
        "yt-nrt-20261209-120000-openw", path=registry)
    second = site_tracks.assign_tracks(
        [_feature("E2", 120.3002, 37.1302, "2025-09-10", "2025-09-30", 5.1)],
        "yt-nrt-20261210-120000-openw", path=registry)
    third = site_tracks.assign_tracks(
        [_feature("E3", 120.30, 37.13, "2026-11-01", "2026-11-20", 5.2)],
        "yt-nrt-20261211-120000-openw", path=registry)

    assert first["E1"]["site_track_id"] == second["E2"]["site_track_id"]
    assert first["E1"]["episode_id"] == second["E2"]["episode_id"]
    # 停采/复绿后隔年复采 → 同期次关闭、新开一期
    assert third["E3"]["site_track_id"] == first["E1"]["site_track_id"]
    assert third["E3"]["episode_id"] != first["E1"]["episode_id"]
    assert first["E1"]["polygon_ver_id"].startswith(
        "yt-nrt-20261209-120000-openw:")

# --------------------------------------------------------- 发布包字段贯通
def test_build_package_keeps_identity_and_interval_fields(monkeypatch, tmp_path):
    """检测层字段必须原样进入发布包，不能被手写字段清单吞掉。"""
    from mining_watch import open_watch_job

    monkeypatch.setenv("YANTAI_SITE_TRACKS", str(tmp_path / "registry.json"))
    feature = _feature("E1", 120.30, 37.13, "2025-06-01", "2025-06-20", 5.0)
    feature["properties"].update({
        "scene_ids": ["S2A_1", "S2A_2"],
        "area_m2_utm32651": 50000.0,
        "area_px_ha": 5.0,
        "valid_ratio_latest": 0.9,
        "first_visible_date": "2025-06-01",
        "last_unseen_date": "2024-06-01",
        "latest_active_date": "2025-06-20",
        "change_interval": ["2024-06-01", "2025-06-01"],
        "rank_score_continuous": 77.7,
        "evidence_coverage": 0.8,
        "edge_adjacency": 0.42,
        "core_min_dist_m": 0.0,
        "priority": "P2",
        "evidence_tier": "B",
        "activity_status": "疑似采石面扩边（双期确认）",
    })
    inputs = {
        "events": [feature],
        "observations": {"items": [{"date": "2025-06-20", "scene_ids": ["S2A_2"],
                                    "valid_ratio": 0.9, "status": "valid"}]},
        "summary": {"model_version": "test-v1", "observed_through": "2025-06-20",
                    "settings": {}, "baseline_last_date": "2024-06-01"},
        "provenance": {},
    }
    package = open_watch_job.build_package("mining_belt", inputs,
                                           "yt-nrt-20261210-000000-openw")
    event = package["events"][0]
    assert event["site_track_id"].startswith("YT-TRK-")
    assert event["first_visible_date"] == "2025-06-01"
    assert event["last_unseen_date"] == "2024-06-01"
    assert event["change_interval"] == ["2024-06-01", "2025-06-01"]
    assert event["rank_score_continuous"] == 77.7
    assert event["edge_adjacency"] == 0.42
    assert package["manifest_extra"]["observed_through"] == "2025-06-20"


# ------------------------------------------------- B3 完整命中窗口（2026-12-13）
def _mask_seq(offsets, base="2025-01-01"):
    """按合成日偏移构造全部命中的观测序列，返回首次确认偏移。"""
    from datetime import date, timedelta
    start = date.fromisoformat(base)
    obs = [((start + timedelta(days=int(o))).isoformat(),
            np.ones((1, 1), dtype=bool)) for o in offsets]
    valid = [np.ones((1, 1), dtype=bool) for _ in offsets]
    _, first = _persistent_mask(obs, 15, max_window_days=90,
                                recovery_limit=2, valid_masks=valid,
                                return_first_confirm=True)
    return (int(first[0, 0]) - start.toordinal()) if first[0, 0] else None


@pytest.mark.parametrize("offsets,expected", [
    ([0, 5, 10, 15], 15),
    ([0, 5, 10, 15, 20], 15),
    ([0, 10, 95], 95),
    ([0, 15], 15),
    ([0, 91], None),
])
def test_first_confirm_uses_full_hit_window(offsets, expected):
    """连续命中不能被自身覆盖；跨窗命中仍可配对；超出窗口不确认。"""
    assert _mask_seq(offsets) == expected


@pytest.mark.parametrize("second,expected", [
    (14, None), (15, 15), (90, 90), (91, None),
])
def test_confirm_span_and_window_boundaries(second, expected):
    assert _mask_seq([0, second]) == expected


def test_two_valid_misses_reset_but_clouds_do_not():
    """两次有效未中→重开待确认；两次云遮挡→仍可确认。"""
    shape = (1, 1)
    hit = np.ones(shape, dtype=bool)
    miss = np.zeros(shape, dtype=bool)
    valid = np.ones(shape, dtype=bool)
    cloud = np.zeros(shape, dtype=bool)
    obs = [("2025-06-01", hit), ("2025-06-06", miss), ("2025-06-11", miss),
           ("2025-06-21", hit)]
    out = _persistent_mask(obs, 15, max_window_days=90, recovery_limit=2,
                           valid_masks=[valid, valid, valid, valid])
    assert not out.any()
    obs2 = [("2025-06-01", hit), ("2025-06-06", miss), ("2025-06-11", miss),
            ("2025-06-21", hit)]
    out2 = _persistent_mask(obs2, 15, max_window_days=90, recovery_limit=2,
                            valid_masks=[valid, cloud, cloud, valid])
    assert out2.any()


def test_recovery_keeps_last_active_and_closes_episode():
    shape = (1, 1)
    hit = np.ones(shape, dtype=bool)
    miss = np.zeros(shape, dtype=bool)
    valid = np.ones(shape, dtype=bool)
    obs = [("2025-06-01", hit), ("2025-06-21", hit), ("2025-07-21", hit),
           ("2025-08-05", miss), ("2025-08-20", miss)]
    state = _state(obs, [valid] * len(obs))
    assert int(state["first_confirm"][0, 0]) == \
        fromiso("2025-06-21")
    assert int(state["last_active"][0, 0]) == fromiso("2025-07-21")
    assert not bool(state["active"][0, 0])


def fromiso(value):
    from datetime import date
    return date.fromisoformat(value).toordinal()


def _state(obs, valids=None):
    from mining_watch.quarry_watch import _persistent_state
    valids = valids or [np.ones((1, 1), dtype=bool) for _ in obs]
    return _persistent_state(obs, 15, max_window_days=90, recovery_limit=2,
                             valid_masks=valids)


def test_component_confirm_waits_for_area_not_pixel_date(monkeypatch):
    """前两期 12 像元未达 0.5 ha，扩到 64 像元且新像元满足支撑后才成斑。"""
    detector = _detector(monkeypatch)
    small = (slice(4, 8), slice(4, 7))    # 4×3=12 px = 0.48 ha
    full = (slice(4, 12), slice(4, 12))   # 8×8=64 px = 2.56 ha
    observations = _baseline()
    observations.extend([
        _obs("2025-06-01", small), _obs("2025-06-16", small),
        _obs("2025-07-01", full), _obs("2025-07-16", full),
    ])
    monkeypatch.setattr(osc, "daily_observations", lambda *_: observations)

    result = detector.detect()
    assert len(result["events"]) == 1
    props = result["events"][0]["properties"]
    assert props["first_visible_date"] == "2025-06-01"
    assert props["confirmed_date"] == "2025-07-16"
    evidence = result["meta"][props["event_id"]]["confirm_evidence"]
    assert [row["passed"] for row in evidence] == [False, False, False, True]


def test_disjoint_periods_cannot_stitch_confirmation(monkeypatch):
    """两期命中像元不重叠 → 各自不足面积门槛，不能拼成双期确认。"""
    detector = _detector(monkeypatch)
    east = (slice(4, 8), slice(4, 7))     # 12 px
    west = (slice(4, 8), slice(8, 11))    # 12 px，中间隔一列，互不连通
    observations = _baseline()
    observations.extend([
        _obs("2025-06-01", east), _obs("2025-06-16", east),
        _obs("2025-07-01", west), _obs("2025-07-16", west),
    ])
    monkeypatch.setattr(osc, "daily_observations", lambda *_: observations)

    result = detector.detect()
    assert result["events"] == []
    assert result["summary"]["funnel"]["blocked"].get("min_area") == 2


def test_duplicate_same_day_tile_does_not_confirm(monkeypatch):
    """同日重复瓦片只算一天，不能当两个独立日期。"""
    detector = _detector(monkeypatch)
    full = (slice(4, 12), slice(4, 12))
    observations = _baseline()
    observations.extend([
        _obs("2025-06-01", full), _obs("2025-06-01", full),
    ])
    monkeypatch.setattr(osc, "daily_observations", lambda *_: observations)

    result = detector.detect()
    assert result["events"] == []


# ------------------------------------------------- T3 状态机（2026-12-13）
def test_expanding_state_when_new_pixels_beyond_band(monkeypatch):
    detector = _detector(monkeypatch)
    first = (slice(4, 12), slice(4, 12))       # 64 px 首期
    grown = (slice(4, 14), slice(4, 14))       # 100 px 扩边
    observations = _baseline()
    observations.extend([
        _obs("2025-06-01", first), _obs("2025-06-16", first),
        _obs("2025-07-01", grown), _obs("2025-07-16", grown),
    ])
    monkeypatch.setattr(osc, "daily_observations", lambda *_: observations)
    props = detector.detect()["events"][0]["properties"]
    assert props["temporal"]["state"] == "expanding"
    assert "新增" in props["temporal"]["state_reason"]


def test_observation_gap_advances_only_attempt_date(monkeypatch):
    detector = _detector(monkeypatch)
    full = (slice(4, 12), slice(4, 12))
    observations = _baseline()
    observations.extend([
        _obs("2025-06-01", full), _obs("2025-06-16", full),
        _obs("2025-07-25", full, clear=False),  # 全云
    ])
    monkeypatch.setattr(osc, "daily_observations", lambda *_: observations)
    props = detector.detect()["events"][0]["properties"]
    assert props["temporal"]["state"] == "observation_gap"
    assert props["latest_active_date"] == "2025-06-16"
    assert props["latest_valid_obs_date"] == "2025-06-16"
    assert props["temporal"]["last_attempt_date"] == "2025-07-25"


def test_recovery_pending_does_not_close_episode(tmp_path):
    path = tmp_path / "registry.json"
    base = _feature("E1", 120.30, 37.13, "2025-06-01", "2025-06-20", 5.0)
    base["properties"].update({"latest_active_date": "2025-07-25",
                               "temporal": {"state": "recovery_pending"}})
    first = site_tracks.assign_tracks([base], "run-1", path=path)
    data = json.loads(path.read_text(encoding="utf-8"))
    track_id = first["E1"]["site_track_id"]
    assert not data["tracks"][track_id]["episodes"][-1].get("closed_at")
    again = _feature("E2", 120.3001, 37.1301, "2025-08-10", "2025-08-30", 5.1)
    again["properties"]["temporal"] = {"state": "active"}
    second = site_tracks.assign_tracks([again], "run-2", path=path)
    assert second["E2"]["episode_id"] == first["E1"]["episode_id"]


def test_inactive_then_confirmed_is_new_reactivated_episode(tmp_path):
    path = tmp_path / "registry.json"
    closed = _feature("E1", 120.30, 37.13, "2025-06-01", "2025-06-20", 5.0)
    closed["properties"]["temporal"] = {"state": "inactive"}
    first = site_tracks.assign_tracks([closed], "run-1", path=path)
    back = _feature("E2", 120.3001, 37.1301, "2025-09-10", "2025-09-30", 5.1)
    back["properties"]["temporal"] = {"state": "active"}
    second = site_tracks.assign_tracks([back], "run-2", path=path)
    assert second["E2"]["site_track_id"] == first["E1"]["site_track_id"]
    assert second["E2"]["episode_id"] != first["E1"]["episode_id"]
    assert back["properties"]["temporal"]["episode_state"] == "reactivated"


# ------------------------------------ T3 端到端：识别→构包→注册表（2026-12-13）
def _run_state_chain(monkeypatch, tmp_path, masks, dates=None):
    from mining_watch import open_watch_job
    detector = _detector(monkeypatch, worldcover=60)
    full = (slice(4, 12), slice(4, 12))
    observations = _baseline()
    dates = dates or ["2025-06-01", "2025-06-20", "2025-07-08", "2025-07-25"]
    for date, change in zip(dates, masks):
        observations.append(_obs(date, full if change else None))
    monkeypatch.setattr(osc, "daily_observations", lambda *_: observations)
    result = detector.detect()
    events = result["events"]
    assert events, result["summary"]
    registry = tmp_path / "formal-registry.json"
    monkeypatch.setenv("YANTAI_SITE_TRACKS", str(registry))
    (tmp_path / "mining_belt").mkdir(parents=True, exist_ok=True)
    package = open_watch_job.build_package(
        "mining_belt",
        {"events": events, "observations": {"items": []},
         "summary": {"model_version": "t", "observed_through": dates[-1]},
         "provenance": {}},
        "yt-nrt-20251201-000000-openw", base=tmp_path,
        plan_date="2026-12-13")
    # 身份只在候选表；注册表在临时路径上产生期次记录
    identity = json.loads(
        Path(package["identity"]["candidate_registry"]).read_text(encoding="utf-8"))
    track = next(iter(identity["tracks"].values()))
    return events[0]["properties"], track


def test_one_valid_miss_is_recovery_pending_end_to_end(monkeypatch, tmp_path):
    props, track = _run_state_chain(
        monkeypatch, tmp_path, [True, True, False],
        dates=["2025-06-01", "2025-06-20", "2025-07-08"])
    assert props["temporal"]["state"] == "recovery_pending"
    assert not track["episodes"][-1].get("closed_at")
    assert props["temporal"]["last_active_date"] == "2025-06-20"
    assert props["temporal"]["latest_valid_obs_date"] == "2025-07-08"


def test_two_valid_misses_close_episode_end_to_end(monkeypatch, tmp_path):
    props, track = _run_state_chain(
        monkeypatch, tmp_path, [True, True, False, False])
    assert props["temporal"]["state"] == "inactive"
    assert track["episodes"][-1].get("closed_at")
    assert props["temporal"]["last_active_date"] == "2025-06-20"
