"""B0–B7 最小反例：先复现旧缺陷，再锁定修复后的字段与数字。

覆盖：
  B1 as_of 截断与滚动矿面不引用未来景；
  B2 单景无效值、同日多瓦片固定顺序、同季基线共同有效数；
  B3 15–90 天确认窗口（0,10,95 以 10、95 配对）与恢复重置；
  B4 领域映射、F14/F15 许可缺口、四类疑点合并、身份回填、回访窗口；
  B7 中位数与一对一标注匹配口径。
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from rasterio.transform import from_origin

from app import review_planner
from mining_watch import open_s2_cache as osc
from mining_watch import site_tracks
from mining_watch.quarry_watch import Detector, Settings, _persistent_mask

SHAPE = (12, 12)


# ---------------------------------------------------------------- B3 表格
def _mask(value: bool, shape=(1, 1)):
    return np.full(shape, value, dtype=bool)


def _detail(dates_hits, cloud_dates=(), shape=(1, 1)):
    observations = [(date, _mask(hit, shape)) for date, hit in dates_hits]
    valids = [_mask(date not in cloud_dates, shape) for date, _ in dates_hits]
    from mining_watch.quarry_watch import _persistent_state

    return _persistent_state(observations, 15, 90, 2, valids)


def test_pair_span_uses_latest_eligible_hit():
    """命中 0、10、95：第 95 天用 10、95 配对确认（旧实现重置锚点后漏确认）。"""
    from datetime import date

    state = _detail([("2025-01-01", True), ("2025-01-11", True),
                     ("2025-04-06", True)])
    assert bool(state["confirmed"].any())
    assert date.fromordinal(int(state["first_confirm"][0, 0])) == date(2025, 4, 6)


@pytest.mark.parametrize("second_day,expected", [(14, False), (91, False),
                                                 (15, True), (90, True)])
def test_confirm_span_boundaries(second_day, expected):
    from datetime import date, timedelta

    start = date(2025, 5, 1)
    second = start + timedelta(days=second_day)
    state = _detail([(start.isoformat(), True), (second.isoformat(), True)])
    assert bool(state["confirmed"].any()) is expected


def test_two_valid_misses_close_episode_but_clouds_do_not():
    from datetime import date, timedelta

    start = date(2025, 5, 1)
    hit = [(start.isoformat(), True),
           ((start + timedelta(days=20)).isoformat(), True)]
    misses = hit[:1] + [
        ((start + timedelta(days=d)).isoformat(), False) for d in (5, 10)
    ] + hit[1:]
    assert not _detail(misses)["confirmed"].any()
    clouds = hit[:1] + [
        ((start + timedelta(days=d)).isoformat(), False) for d in (5, 10)
    ] + hit[1:]
    state_cloud = _detail(clouds, cloud_dates={
        (start + timedelta(days=d)).isoformat() for d in (5, 10)})
    assert state_cloud["confirmed"].any()


def test_first_confirm_last_active_and_closed_state():
    """0、20、50 后两次有效恢复：首次确认 20，最后活跃 50，当前已关闭。"""
    from datetime import date, timedelta

    start = date(2025, 5, 1)
    sequence = [(start.isoformat(), True),
                ((start + timedelta(days=20)).isoformat(), True),
                ((start + timedelta(days=50)).isoformat(), True),
                ((start + timedelta(days=60)).isoformat(), False),
                ((start + timedelta(days=70)).isoformat(), False)]
    state = _detail(sequence)
    assert date.fromordinal(int(state["first_confirm"][0, 0])) == \
        start + timedelta(days=20)
    assert date.fromordinal(int(state["last_active"][0, 0])) == \
        start + timedelta(days=50)
    assert not bool(state["active"].any())


# --------------------------------------------------------------- B2 掩膜
def _chip(values, scl, shape=(2, 2)):
    bands = {name: np.full(shape, value, dtype="float32")
             for name, value in zip(("blue", "green", "red", "nir",
                                     "swir16", "swir22"), values)}
    return {"bands": bands, "scl": np.asarray(scl, dtype="int16")}


def test_single_scene_invalid_pixels_are_nan():
    """SCL 无效但亮度假有限的像元必须在聚合前置 NaN（旧单景分支绕过）。"""
    scl = np.array([[4, 9], [3, 4]])
    chip = _chip((0.30, 0.30, 0.30, 0.35, 0.20, 0.15), scl)
    idx = osc.indices_of(chip)
    assert not idx["valid"][0, 1] and not idx["valid"][1, 0]
    for name in ("albedo", "ndvi", "bsi", "mndwi"):
        assert np.isnan(idx[name][0, 1]) and np.isnan(idx[name][1, 0])
        assert np.isfinite(idx[name][0, 0])
    merged = osc.merge_group([{**idx, "scene": {"scene_id": "S1", "date": "2025-01-01"},
                               "group": "2025-01-01"}])
    assert np.isnan(merged["albedo"][0, 1])


def test_multi_tile_order_and_water_conflict_recorded():
    shape = (2, 2)
    scl = np.full(shape, 4, dtype="int16")
    a = osc.indices_of(_chip((0.10, 0.12, 0.14, 0.20, 0.10, 0.08), scl))
    b = osc.indices_of(_chip((0.10, 0.12, 0.14, 0.20, 0.10, 0.08), scl))
    a.update({"scene": {"scene_id": "S2B", "date": "2025-01-01"}, "group": "d"})
    b.update({"scene": {"scene_id": "S2A", "date": "2025-01-01"}, "group": "d"})
    a["water"] = np.zeros(shape, dtype=bool)
    b["water"] = np.full(shape, True, dtype=bool)
    first = osc.merge_group([a, b])
    second = osc.merge_group([b, a])
    assert first["scene_ids"] == second["scene_ids"] == ["S2A", "S2B"]
    assert first["valid"].tolist() == second["valid"].tolist()
    assert first["water_conflict_pixels"] == 4
    assert first["tile_count"] == 2


def test_doy_baseline_requires_common_valid_and_falls_back():
    from datetime import date

    shape = (2, 2)
    valid = np.ones(shape, dtype=bool)
    obs = []
    for year in (2022, 2023, 2024):
        item = {
            "scene": {"date": f"{year}-06-01", "year": year},
            "valid": valid.copy(),
            "albedo": np.full(shape, 0.18, dtype="float32"),
            "ndvi": np.full(shape, 0.50, dtype="float32"),
            "bsi": np.full(shape, -0.10, dtype="float32"),
            "mndwi": np.full(shape, -0.30, dtype="float32"),
        }
        item["valid"][0, 1] = year == 2024  # 像素 (0,1) 仅一年有效
        obs.append(item)
    detector = Detector.__new__(Detector)
    detector.settings = Settings()
    detector.shape = shape
    base = {
        "albedo": np.full(shape, 0.20, dtype="float32"),
        "ndvi": np.full(shape, 0.45, dtype="float32"),
        "bsi": np.full(shape, -0.12, dtype="float32"),
        "mndwi": np.full(shape, -0.25, dtype="float32"),
        "valid_obs_count": np.full(shape, 3, dtype="int16"),
    }
    base["valid_obs_count"][0, 1] = 1
    ref = detector._doy_baseline(obs, "2025-06-01", base=base)
    assert ref["common_valid_count"][0, 0] == 3
    assert ref["common_valid_count"][0, 1] == 1
    assert ref["fallback_mask"][0, 1] and not ref["fallback_mask"][0, 0]
    assert ref["unjudgeable_mask"][0, 1]
    assert np.isnan(ref["albedo"][0, 1])
    assert ref["albedo"][0, 0] == pytest.approx(0.18)


# ------------------------------------------------------------- B1 时间截断
def _detector(monkeypatch, scenes, as_of=None, shape=SHAPE):
    monkeypatch.setattr(osc, "load_manifest", lambda _: {"scenes": scenes})
    monkeypatch.setattr(Detector, "_shape", lambda _: shape)
    monkeypatch.setattr(Detector, "_transform",
                        lambda _: from_origin(260000, 4113000, 20, 20))
    monkeypatch.setattr(Detector, "_terrain",
                        lambda _: (np.full(shape, 12.0), np.zeros(shape)))
    monkeypatch.setattr(Detector, "_worldcover",
                        lambda _: np.full(shape, 60))
    return Detector(cache_dir=Path("unused"), settings=Settings(),
                    as_of=as_of)


def _scene(date):
    return {"date": date, "year": date[:4], "scene_id": date,
            "chip": f"{date}.tif"}


def test_usable_scenes_truncates_future_and_flags_invalid(monkeypatch):
    scenes = [_scene("2025-05-01"), _scene("2026-05-01"),
              {"date": "bad", "scene_id": "BAD"}]
    detector = _detector(monkeypatch, scenes, as_of="2025-12-31")
    used, status = detector.usable_scenes()
    assert [s["date"] for s in used] == ["2025-05-01"]
    assert status["excluded_future"] == 1
    assert status["excluded_invalid_date"] == 1


def _obs(date, changes=None, clear=True):
    bare = np.zeros(SHAPE, dtype=bool)
    bare[2:6, 2:4] = True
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


def test_as_of_run_equals_physically_truncated_list(monkeypatch):
    """截止 2025-12-31：含未来 2026 强变化景的 as_of 运行必须与物理截断一致。"""
    historical = [_obs(f"{year}-06-01") for year in (2022, 2023, 2024)]
    historical += [_obs("2025-06-01", (slice(2, 6), slice(4, 8))),
                   _obs("2025-06-20", (slice(2, 6), slice(4, 8)))]
    future = [_obs("2026-06-24", (slice(8, 12), slice(0, 5))),
              _obs("2026-07-24", (slice(8, 12), slice(0, 5)))]
    detector = _detector(monkeypatch, [_scene("2025-06-20")],
                         as_of="2025-12-31")
    monkeypatch.setattr(osc, "daily_observations",
                        lambda *_: list(reversed(historical + future)))
    with_future = detector.detect()
    monkeypatch.setattr(osc, "daily_observations",
                        lambda *_: list(reversed(historical)))
    truncated = detector.detect()
    assert with_future["summary"]["observed_through"] == "2025-06-20"
    assert [c["date"] for c in with_future["candidates"]] == \
        [c["date"] for c in truncated["candidates"]]
    assert with_future["summary"]["candidates_raw"] == \
        truncated["summary"]["candidates_raw"]
    assert (with_future["mask_labels"] == truncated["mask_labels"]).all()
    assert with_future["summary"]["core_versions"] == \
        truncated["summary"]["core_versions"]


def test_rolling_core_does_not_use_future_year(monkeypatch):
    detector = _detector(monkeypatch, [_scene("2025-06-01")])
    observations = [_obs(f"{year}-06-01") for year in (2022, 2023, 2024)]
    observations += [_obs("2025-06-01", (slice(8, 10), slice(8, 10))),
                     _obs("2026-06-01", (slice(8, 10), slice(8, 10)))]
    base = detector.baseline(observations)
    past = detector.rolling_core_at(observations, base, "2025-08-01")
    later = detector.rolling_core_at(observations, base, "2026-08-01")
    assert not base["core"][8:10, 8:10].any()
    assert not past["core"][8:10, 8:10].any()
    assert later["core"][8:10, 8:10].any()
    assert 2026 in later["rolling_years"]


# --------------------------------------------------------------- B4 衔接
def _full_event():
    return {
        "id": "YT-MB-12030E41130N-202506",
        "run_id": "yt-nrt-test",
        "domain": "land",
        "source_type": "yantai_open_watch",
        "source": "Copernicus Sentinel-2 L2A",
        "priority": "P2",
        "observation_status": "degraded",
        "activity_status": "疑似采石面扩边（双期确认）",
        "compliance_status": "许可待核",
        "change_state": "归属未知",
        "bbox": [120.3, 37.1, 120.31, 37.11],
        "quality": {"valid_ratio": 0.6, "baseline_insufficient": True},
        "permit_count": 0,
        "missing": ["F14", "许可过期"],
    }


def test_gap_merge_accepts_four_legal_questions():
    """R3：四类带真实引用的合法疑点采纳 4/4 并应用说明字段。"""
    event = _full_event()
    event["images"] = {"scene_ids": ["S2A_1"], "status": "gap"}
    gaps = review_planner.derive_gaps(event)
    types = {gap["question_type"] for gap in gaps}
    assert types == {"observation_gap", "permit_status",
                     "baseline_confusion", "activity_nature"}
    payload = {"gaps": [
        {"gap_id": gap["gap_id"], "event_id": event["id"],
         "question_type": gap["question_type"],
         "test_question": "q-" + gap["question_type"],
         "material_refs": ["event:" + event["id"]]}
        for gap in gaps
    ]}
    merged, report = review_planner.merge_agent_gaps(gaps, payload, {event["id"]})
    assert report["accepted"] == 4 and report["ignored"] == 0
    assert report["legacy_unverified"] == 0
    assert all(gap.get("test_question", "").startswith("q-") for gap in merged)


def test_gap_merge_legacy_pair_and_rejections():
    event = _full_event()
    gaps = review_planner.derive_gaps(event)
    legacy = [{"event_id": event["id"],
               "question_type": gap["question_type"],
               "test_question": "legacy"} for gap in gaps]
    _merged, report = review_planner.merge_agent_gaps(gaps, legacy, {event["id"]})
    assert report["accepted"] == 4
    bad = [
        {"event_id": "OTHER", "question_type": "permit_status"},
        {"gap_id": "GAP-nope", "question_type": "permit_status"},
        {"event_id": event["id"], "question_type": "activity_nature"},
        {"event_id": event["id"], "question_type": "activity_nature"},
    ]
    _merged, report = review_planner.merge_agent_gaps(gaps, bad, {event["id"]})
    assert report["accepted"] == 1
    assert report["rejected"]["cross_batch"] == 1
    assert report["rejected"]["unknown_gap_id"] == 1
    assert report["rejected"]["duplicate"] == 1


def test_trim_event_is_idempotent_for_permit_count():
    event = _full_event()
    first = review_planner._trim_event(event)
    second = review_planner._trim_event(first)
    assert second["permit_count"] == first["permit_count"] == 0
    event["permit_count"] = 3
    assert review_planner._trim_event(
        review_planner._trim_event(event))["permit_count"] == 3


def test_plain_land_is_not_forced_to_mining():
    event = {**_full_event(), "id": "NRT-OTHER-1", "source_type": "county_upload",
             "source": "县局台账", "compliance_status": "有效"}
    event.pop("permit_count")
    types = {gap["question_type"] for gap in review_planner.derive_gaps(event)}
    assert "activity_nature" not in types


def test_revisit_window_is_historical_when_expired():
    from mining_watch.open_watch_job import _revisit_window

    window = _revisit_window("2026-09-22", plan_date="2026-12-12")
    assert window["kind"] == "historical_search" and window["expired"] is True
    assert window["start"] == "2026-09-29" and window["end"] == "2026-11-06"
    pending = _revisit_window(None, plan_date="2026-12-12")
    assert pending["kind"] == "pending_query" and pending["start"] is None


def test_targeted_review_identity_backfilled(monkeypatch, tmp_path):
    from mining_watch import open_watch_job

    monkeypatch.setenv("YANTAI_SITE_TRACKS", str(tmp_path / "registry.json"))
    feature = {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [[
            [120.30, 37.13], [120.302, 37.13], [120.302, 37.132],
            [120.30, 37.132], [120.30, 37.13]]]},
        "properties": {"event_id": "E1", "first_alarm_date": "2025-06-01",
                       "confirmed_date": "2025-06-20", "area_ha": 5.0,
                       "geom_sha256": "a" * 64, "rank_score_continuous": 80.0,
                       "bbox": [120.30, 37.13, 120.302, 37.132]},
    }
    base_dir = tmp_path / "mining_belt"
    base_dir.mkdir()
    (base_dir / "targeted_review.json").write_text(json.dumps({
        "observed_through": "2025-06-20",
        "top_ranked": [{"event_id": "E1", "site_track_id": None}],
        "small_patch_pool": [],
        "revisit_window": {"start": "2025-06-27", "end": "2025-08-04"},
    }), encoding="utf-8")
    package = open_watch_job.build_package(
        "mining_belt",
        {"events": [feature], "observations": {"items": []},
         "summary": {"model_version": "t", "observed_through": "2025-06-20"},
         "provenance": {}},
        "yt-nrt-20261212-000000-openw", base=tmp_path,
        plan_date="2026-12-12")
    review = package["extra_files"]["targeted_review.json"]
    assert review["top_ranked"][0]["site_track_id"].startswith("YT-TRK-")
    assert review["identity_backfill"] == 1
    assert review["revisit_window"]["kind"] == "historical_search"


# --------------------------------------------------------------- B5 小斑
def test_small_patch_enters_candidate_pool_not_events(monkeypatch, tmp_path):
    """0.64 ha（0.5–2 ha）通过其余判据 → 独立候选集；正式事件数不变。"""
    from mining_watch import open_watch_job

    shape = (24, 28)
    monkeypatch.setattr(Detector, "_shape", lambda _: shape)
    monkeypatch.setattr(Detector, "_terrain",
                        lambda _: (np.full(shape, 12.0), np.zeros(shape)))
    monkeypatch.setattr(Detector, "_worldcover", lambda _: np.full(shape, 60))
    monkeypatch.setattr(osc, "load_manifest", lambda _: {"scenes": [{}]})
    monkeypatch.setattr(Detector, "_transform",
                        lambda _: from_origin(260000, 4113000, 20, 20))

    def obs(date, change=False):
        bare = np.zeros(shape, dtype=bool)
        bare[4:12, 2:4] = True
        if change:
            bare[4:8, 4:8] = True
        return {
            "scene": {"date": date, "year": date[:4], "scene_id": date},
            "valid": np.ones(shape, dtype=bool),
            "water": np.zeros(shape, dtype=bool),
            "albedo": np.where(bare, 0.31, 0.18),
            "ndvi": np.where(bare, 0.05, 0.52),
            "bsi": np.where(bare, 0.35, -0.12),
            "mndwi": np.full(shape, -0.2),
        }

    observations = [obs(f"{year}-06-01") for year in (2022, 2023, 2024)]
    observations += [obs("2025-06-01", True), obs("2025-06-20", True)]
    monkeypatch.setattr(osc, "daily_observations", lambda *_: observations)
    detector = Detector(cache_dir=Path("unused"), settings=Settings())
    result = detector.detect()

    assert result["summary"]["events"] == 0
    assert len(result["small_candidates"]) == 1
    candidate = result["small_candidates"][0]
    assert candidate["candidate_id"].startswith("SC-")
    assert 0.5 <= candidate["area_px_ha"] < 2.0
    assert "rank_score_continuous" in candidate
    funnel = result["summary"]["funnel"]
    assert funnel["blocked"]["publish_area"] == 1
    assert funnel["events_pre_dedupe"] == funnel["events"] + funnel["spatial_merged"]
    assert funnel["published"] == funnel["events"]
    written = open_watch_job.write_small_candidates(
        result, "mining_belt", tmp_path, run_id="yt-nrt-test")
    doc = json.loads(Path(written["small_candidates"]).read_text(encoding="utf-8"))
    assert doc["features"][0]["properties"]["candidate_id"] == \
        candidate["candidate_id"]


# --------------------------------------------------------------- B6 溯源
def test_valid_ratio_prefers_producer_and_explains_missing():
    from scripts.yantai_merge_multisource import _valid_ratio_of

    ratio, source, _ = _valid_ratio_of({"valid_frac": 0.73})
    assert ratio == 0.73 and source == "valid_frac_producer"
    ratio, source, _ = _valid_ratio_of({
        "valid_dates_count": 12, "valid_frac_denominator": 20})
    assert ratio == 0.6 and source == "derived_valid_dates_over_target_scenes"
    ratio, source, reason = _valid_ratio_of({
        "valid_dates_count_status": "missing_band_legacy_export"})
    assert ratio is None and source == "missing_source"
    assert "旧版" in reason
    # 整景云量不能当区域有效比例。
    ratio, source, _ = _valid_ratio_of({"cloud_pct": 12})
    assert ratio is None and source == "missing_source"


def test_environment_gates_reads_open_meteo_json_cache():
    from mining_watch import environment_gates

    index = environment_gates.climate_index("laizhou")
    assert index, "laizhou open_meteo.json 应可读"
    gate = environment_gates.gates("laizhou", "2025-06-15")
    assert gate["available"] is True
    assert gate["river"]["rain_7d_mm"] is not None
    missing = environment_gates.gates("no-such-aoi", "2025-06-15")
    assert missing["available"] is False
    assert "no-such-aoi" in missing["reason"]


# --------------------------------------------------------------- T4 历史
def test_track_history_attachment_and_old_package(monkeypatch, tmp_path):
    from app import yantai_release
    from mining_watch import open_watch_job

    registry = tmp_path / "registry.json"
    monkeypatch.setenv("YANTAI_SITE_TRACKS", str(registry))
    feature = {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [[
            [120.30, 37.13], [120.302, 37.13], [120.302, 37.132],
            [120.30, 37.132], [120.30, 37.13]]]},
        "properties": {"event_id": "E1", "first_alarm_date": "2025-06-01",
                       "confirmed_date": "2025-06-20", "area_ha": 5.0,
                       "geom_sha256": "b" * 64},
    }
    seed = site_tracks.assign_tracks([feature], "run-0", path=registry)["E1"]
    later = json.loads(json.dumps(feature))
    later["geometry"]["coordinates"] = [[[120.30, 37.13], [120.303, 37.13],
                                         [120.303, 37.133], [120.30, 37.133],
                                         [120.30, 37.13]]]
    later["properties"].update({"event_id": "E2",
                                "first_alarm_date": "2025-09-01",
                                "confirmed_date": "2025-09-20"})
    package = open_watch_job.build_package(
        "mining_belt",
        {"events": [later], "observations": {"items": []},
         "summary": {"model_version": "t", "observed_through": "2025-09-20"},
         "provenance": {}},
        "yt-nrt-20261212-010000-openw", plan_date="2026-12-12")
    history = package["extra_files"]["track_history.json"]
    assert history["tracks"][0]["site_track_id"] == seed["site_track_id"]
    assert history["tracks"][0]["observations"][0]["event_id"] == "E2"
    assert history["tracks"][0]["episodes"]
    change = history["tracks"][0]["observations"][0]["period_change"]
    assert change["available"] is True
    assert change["new_ha"] > 0 and change["lost_ha"] == 0
    assert change["stable_ha"] > 0
    assert "previous_utm_polygon" not in package["events"][0]

    old = tmp_path / "yt-nrt-20261201-000000-old"
    old.mkdir()
    (old / "events_snapshot.json").write_text(
        json.dumps({"items": [{"id": "OLD"}]}), encoding="utf-8")
    monkeypatch.setattr(yantai_release, "RELEASE_BASE", tmp_path)
    result = yantai_release.track_history("yt-nrt-20261201-000000-old")
    assert result["available"] is False
    assert "旧版本" in result["reason"]


# --------------------------------------------------------------- B7 统计
def test_stats_median_uses_standard_definition():
    from scripts.yantai_algo_ab import _stats

    features = [{"properties": {"area_ha": 3.12}},
                {"properties": {"area_ha": 21.72}}]
    assert _stats(features)["area_ha_median"] == pytest.approx(12.42)


def test_label_check_one_to_one_and_unknown_kinds(tmp_path):
    import csv

    from scripts.yantai_algo_ab import _label_check

    labels = tmp_path / "labels.csv"
    with labels.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["point_id", "lon", "lat", "kind"])
        writer.writeheader()
        writer.writerow({"point_id": "P1", "lon": 120.3000, "lat": 37.1300,
                         "kind": "verified_positive"})
        writer.writerow({"point_id": "P2", "lon": 120.3002, "lat": 37.1300,
                         "kind": "verified_positive"})
        writer.writerow({"point_id": "N1", "lon": 121.0, "lat": 38.0,
                         "kind": "hard_negative"})
        writer.writerow({"point_id": "U1", "lon": 120.5, "lat": 37.5, "kind": ""})
        writer.writerow({"point_id": "X1", "lon": 120.6, "lat": 37.6, "kind": "weird"})
    geometry = {"type": "Polygon", "coordinates": [[
        [120.3000, 37.1300], [120.3005, 37.1300], [120.3005, 37.1305],
        [120.3000, 37.1305], [120.3000, 37.1300]]]}
    features = [{"geometry": geometry, "properties": {"area_ha": 1.0}}]
    result = _label_check(features, labels, 50)
    assert result["reference_rows"] == 5
    assert result["unlabeled_rows"] == 1
    assert result["unknown_kind_rows"] == 1
    assert result["unique_positive_points"] == 2
    assert result["event_match"]["matched_points"] == 1
    assert result["event_match"]["matched_events"] == 1


# ------------------------------------------------------- B6 河道水文参照
def test_river_hydrology_uses_discharge_and_keeps_water_level_missing():
    from mining_watch import hydrology

    index = hydrology.load_index("dagujiahe")
    assert index, "GloFAS 流量缓存应可读"
    hit = hydrology.river_hydrology("dagujiahe", "2026-12-03")
    assert hit["available"] is True
    assert hit["discharge_m3s"] is not None and hit["discharge_m3s"] > 0
    assert hit["water_level_available"] is False
    assert hit["water_level_m"] is None
    assert "水位站" in hit["water_level_reason"]
    missing = hydrology.river_hydrology("dagujiahe", "2019-01-01")
    assert missing["available"] is False and missing["discharge_m3s"] is None


def test_environment_gates_exposes_rain_and_discharge_for_river_aoi():
    from mining_watch import environment_gates

    gate = environment_gates.gates("dagujiahe", "2026-12-03")
    assert gate["available"] is True
    assert gate["river"]["rain_7d_mm"] is not None
    assert gate["river"]["discharge"]["discharge_m3s"] is not None
    assert gate["river"]["discharge"]["water_level_available"] is False
    weather = environment_gates.river_weather("wulonghe", "2026-12-03")
    assert weather["rain_7d_mm"] is not None
    assert weather["discharge_m3s"] is not None
    assert weather["water_level_m"] is None


# --------------------------------------------------- T4 试运行只读（2026-12-13）
def _t4_feature():
    return {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [[
            [120.30, 37.13], [120.302, 37.13], [120.302, 37.132],
            [120.30, 37.132], [120.30, 37.13]]]},
        "properties": {
            "event_id": "E1", "first_alarm_date": "2025-06-01",
            "confirmed_date": "2025-06-20", "area_ha": 5.0,
            "latest_active_date": "2025-07-25",
            "latest_obs_date": "2025-08-30",
            "geom_sha256": "c" * 64,
            "temporal": {"state": "inactive", "state_reason": "已回落",
                         "first_confirm_date": "2025-06-20",
                         "last_active_date": "2025-07-25"},
        },
    }


def _t4_inputs():
    from rasterio.transform import from_origin
    t = from_origin(260000, 4113000, 20, 20)
    empty_small = {"type": "FeatureCollection", "name": "small_candidates",
                   "schema": "yt-small-candidates-v2", "aoi": "mining_belt",
                   "run_id": None, "policy": {}, "features": []}
    return {"events": [_t4_feature()],
            "mask_index": {"version": "yt-mask-index-v1",
                           "transform": list(t)[:6], "width": 28, "height": 24,
                           "days": [], "events": {}},
            "small_candidates_doc": empty_small,
            "observations": {"items": [{"date": "2025-08-30",
                                        "scene_ids": ["S"], "valid_ratio": 0.8,
                                        "status": "valid"}]},
            "summary": {"model_version": "t", "observed_through": "2025-08-30",
                        "settings": {}},
            "provenance": {}}


def test_dry_run_does_not_create_or_modify_registry(monkeypatch, tmp_path):
    from mining_watch import open_watch_job, site_tracks

    registry = tmp_path / "registry.json"
    monkeypatch.setenv("YANTAI_SITE_TRACKS", str(registry))
    monkeypatch.setattr(open_watch_job, "load_inputs", lambda *_: _t4_inputs())
    monkeypatch.setattr(open_watch_job, "CACHE_BASE", tmp_path)

    # 原表不存在：试运行后仍不存在。
    result = open_watch_job.publish_from_files(
        "mining_belt", base=tmp_path, run_id="yt-nrt-20251201-000000-dry",
        dry_run=True)
    assert result["dry_run"] is True
    assert not registry.exists()

    # 原表存在：试运行后字节完全不变。
    site_tracks.assign_tracks([_t4_feature()], "run-seed", path=registry)
    before = registry.read_bytes()
    open_watch_job.publish_from_files(
        "mining_belt", base=tmp_path, run_id="yt-nrt-20251202-000000-dry",
        dry_run=True)
    assert registry.read_bytes() == before


def test_temporal_same_version_on_event_and_candidate(monkeypatch, tmp_path):
    from mining_watch import open_watch_job

    monkeypatch.setenv("YANTAI_SITE_TRACKS", str(tmp_path / "registry.json"))
    package = open_watch_job.build_package(
        "mining_belt", _t4_inputs(), "yt-nrt-20251203-000000-openw")
    expected = "inactive"
    assert package["events"][0]["temporal"]["state"] == expected
    assert package["candidates"][0]["properties"]["temporal"]["state"] == expected
    assert package["events"][0]["last_active_date"] == "2025-07-25"


def test_isolated_commit_updates_last_seen_to_active_date(monkeypatch, tmp_path):
    """正式（非试运行）提交走隔离注册表后，last_seen 取最后可靠活跃日。"""
    from mining_watch import open_watch_job, site_tracks

    registry = tmp_path / "registry.json"
    monkeypatch.setenv("YANTAI_SITE_TRACKS", str(tmp_path / "formal.json"))
    monkeypatch.setattr(open_watch_job, "load_inputs", lambda *_: _t4_inputs())
    monkeypatch.setattr(open_watch_job, "CACHE_BASE", tmp_path)
    open_watch_job.build_package(
        "mining_belt", _t4_inputs(), "yt-nrt-20251204-000000-openw",
        identity_path=registry)
    data = json.loads(registry.read_text(encoding="utf-8"))
    track = next(iter(data["tracks"].values()))
    assert track["last_seen"] == "2025-07-25"
    assert not (tmp_path / "formal.json").exists()


# ------------------------------------------------ T1 共同有效区（2026-12-13）
def _box(x0, y0, x1, y1):
    return {"type": "Polygon", "coordinates": [[
        [x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]}


def _to_utm(lonlat):
    from rasterio.warp import transform as warp_transform
    from shapely.geometry import shape
    from shapely.ops import transform as shp_transform

    return shape(shp_transform(
        lambda x, y, z=None: warp_transform("EPSG:4326", "EPSG:32651",
                                            list(x), list(y)),
        shape(lonlat))).__geo_interface__


def _to_lonlat(utm):
    from rasterio.warp import transform as warp_transform
    from shapely.geometry import shape
    from shapely.ops import transform as shp_transform

    return json.loads(json.dumps(shape(shp_transform(
        lambda x, y, z=None: warp_transform("EPSG:32651", "EPSG:4326",
                                            list(x), list(y)),
        shape(utm))).__geo_interface__))


def test_period_change_half_cloud_keeps_lost_zero():
    from mining_watch.open_watch_job import _period_change

    prev = _box(120.3000, 37.1300, 120.3020, 37.1318)
    utm = _to_utm(prev)
    x0 = min(p[0] for p in shape_from(utm)["coordinates"][0])
    y0 = min(p[1] for p in shape_from(utm)["coordinates"][0])
    x1 = max(p[0] for p in shape_from(utm)["coordinates"][0])
    y1 = max(p[1] for p in shape_from(utm)["coordinates"][0])
    left_half = _box(x0 - 50, y0 - 50, (x0 + x1) / 2, y1 + 50)
    result = _period_change(utm, prev,
                            previous_valid=_box(x0 - 50, y0 - 50, x1 + 50, y1 + 50),
                            current_valid=left_half)
    assert result["available"] is True
    assert result["valid_region_source"] == "both_period_masks"
    assert result["lost_ha"] == 0 and result["new_ha"] == 0
    assert result["current_in_valid_ha"] == pytest.approx(
        result["stable_ha"], abs=1e-3)


def shape_from(geom):
    return json.loads(json.dumps(geom))


def test_period_change_full_cloud_is_null_not_zero():
    from mining_watch.open_watch_job import _period_change

    prev = _box(120.3000, 37.1300, 120.3020, 37.1318)
    utm = _to_utm(prev)
    result = _period_change(utm, prev,
                            previous_valid=_box(0, 0, 1, 1),
                            current_valid={"type": "Polygon", "coordinates": []})
    assert result["available"] is False
    assert result["new_ha"] is None and result["lost_ha"] is None
    assert result["stable_ha"] is None


def test_period_change_one_pixel_offset_is_uncertain():
    from mining_watch.open_watch_job import _period_change

    prev = _box(120.3000, 37.1300, 120.3020, 37.1318)
    utm = _to_utm(prev)
    # 东移 20 m（约 0.00021°）
    cur = _box(120.30021, 37.1300, 120.30221, 37.1318)
    result = _period_change(utm, cur, pixel_m=20.0)
    assert result["available"] is True
    assert result["new_ha"] > 0 and result["lost_ha"] > 0
    assert result["new_outside_uncertainty_ha"] == pytest.approx(0.0, abs=1e-3)
    assert result["boundary_uncertain_ha"] > 0


def test_period_change_real_expansion_balances():
    from mining_watch.open_watch_job import _period_change

    prev = _box(120.3000, 37.1300, 120.3020, 37.1318)
    cur = _box(120.3000, 37.1300, 120.3030, 37.1318)  # 向东扩约 90 m
    utm = _to_utm(prev)
    result = _period_change(utm, cur, pixel_m=20.0)
    assert result["available"] is True
    assert result["new_ha"] > 0 and result["lost_ha"] == 0
    assert result["current_in_valid_ha"] == pytest.approx(
        result["stable_ha"] + result["new_ha"], abs=2e-3)
    assert result["previous_in_valid_ha"] == pytest.approx(
        result["stable_ha"] + result["lost_ha"], abs=2e-3)
    assert result["net_change_ha"] == pytest.approx(result["new_ha"], abs=1e-3)


def test_period_change_empty_current_day_is_null():
    from mining_watch.open_watch_job import _period_change

    result = _period_change(_to_utm(_box(120.3000, 37.1300,
                                         120.3020, 37.1318)), None)
    assert result["available"] is False
    assert result["new_ha"] is None and result["lost_ha"] is None


def test_handoff_joins_zero_for_three_linked_samples(tmp_path, monkeypatch):
    from mining_watch import open_watch_job

    monkeypatch.setenv("YANTAI_SITE_TRACKS", str(tmp_path / "registry.json"))
    events = []
    for idx in range(3):
        feature = _t4_feature()
        feature["properties"]["event_id"] = f"E{idx}"
        feature["properties"]["geom_sha256"] = str(idx) * 64
        feature["geometry"]["coordinates"] = [[
            [120.30 + idx * 0.001, 37.13], [120.302 + idx * 0.001, 37.13],
            [120.302 + idx * 0.001, 37.132], [120.30 + idx * 0.001, 37.132],
            [120.30 + idx * 0.001, 37.13]]]
        events.append(feature)
    base_dir = tmp_path / "mining_belt"
    base_dir.mkdir()
    (base_dir / "targeted_review.json").write_text(json.dumps({
        "observed_through": "2025-08-30",
        "top_ranked": [{"event_id": f"E{i}", "site_track_id": None} for i in range(3)],
        "small_patch_pool": [],
        "revisit_window": {"start": "2025-09-06", "end": "2025-10-14",
                           "kind": "historical_search"},
    }), encoding="utf-8")
    package = open_watch_job.build_package(
        "mining_belt",
        {"events": events,
         "observations": {"items": [{"date": "2025-08-30", "scene_ids": ["S"],
                                     "valid_ratio": 0.9, "status": "valid"}]},
         "summary": {"model_version": "t", "observed_through": "2025-08-30"},
         "provenance": {}},
        "yt-nrt-20261212-020000-openw", base=tmp_path, plan_date="2026-12-12")
    review = package["extra_files"]["targeted_review.json"]
    joins = package["extra_files"]["handoff_joins.json"]
    assert review["identity_backfill"] == 3
    assert joins["orphan_count"] == 0
    assert joins["duplicate_count"] == 0
    assert joins["expired_misuse_count"] == 0


# ------------------------------------ T1 真实双期掩膜（2026-12-13 阻断项）
def _t1_transform():
    from rasterio.transform import from_origin
    return from_origin(260000, 4113000, 20, 20)


def _t1_box(col0, row0, col1, row1):
    from shapely.geometry import box
    t = _t1_transform()
    x0, y1 = t * (col0, row0)
    x1, y0 = t * (col1, row1)
    return box(x0, y0, x1, y1)


def test_period_change_masks_half_cloud_and_full_cloud():
    from mining_watch.open_watch_job import _period_change_masks

    shape = (24, 28)
    Q = np.zeros(shape, dtype=bool)
    Q[4:14, 4:14] = True          # 100 px = 4 ha
    valid_full = np.ones(shape, dtype=bool)
    prev = _t1_box(4, 4, 14, 14).__geo_interface__
    half = np.zeros(shape, dtype=bool)
    half[:, :9] = True            # 左半边可见（Q 覆盖 4..13 列）
    result = _period_change_masks(prev, Q, valid_full, half,
                                  _t1_transform())
    assert result["valid_region_source"] == "both_period_masks"
    assert result["lost_ha"] == 0 and result["new_ha"] == 0
    assert result["stable_ha"] == pytest.approx(2.0, abs=1e-3)
    assert result["current_in_valid_ha"] == pytest.approx(
        result["stable_ha"] + result["new_ha"], abs=1e-3)
    blocked = _period_change_masks(prev, Q, valid_full,
                                   np.zeros(shape, dtype=bool), _t1_transform())
    assert blocked["available"] is False
    assert blocked["new_ha"] is None and blocked["lost_ha"] is None


def test_period_change_masks_empty_current_and_offset():
    from mining_watch.open_watch_job import _period_change_masks

    shape = (24, 28)
    valid = np.ones(shape, dtype=bool)
    P = np.zeros(shape, dtype=bool)
    P[4:14, 4:14] = True
    prev = _t1_box(4, 4, 14, 14).__geo_interface__
    lost = _period_change_masks(prev, np.zeros(shape, dtype=bool),
                                valid, valid, _t1_transform())
    assert lost["available"] is True
    assert lost["lost_ha"] == pytest.approx(4.0, abs=1e-3)
    assert lost["new_ha"] == 0
    shifted = np.zeros(shape, dtype=bool)
    shifted[4:14, 5:15] = True
    offset = _period_change_masks(prev, shifted, valid, valid, _t1_transform())
    assert offset["new_ha"] > 0 and offset["lost_ha"] > 0
    assert offset["new_outside_uncertainty_ha"] == pytest.approx(0.0, abs=1e-3)
    assert offset["boundary_uncertain_ha"] > 0


def _t1_feature(event_id, x0, y0, x1, y1, first, confirmed, latest):
    from rasterio.warp import transform as warp_transform
    from shapely.geometry import box
    from shapely.ops import transform as shp_transform

    geom = shp_transform(
        lambda x, y, z=None: warp_transform("EPSG:32651", "EPSG:4326",
                                            list(x), list(y)),
        box(x0, y0, x1, y1))
    return {"type": "Feature", "geometry": json.loads(json.dumps(geom.__geo_interface__)),
            "properties": {"event_id": event_id, "first_alarm_date": first,
                           "confirmed_date": confirmed,
                           "latest_valid_obs_date": latest,
                           "latest_active_date": latest,
                           "area_ha": 2.56, "geom_sha256": "d" * 64}}


def test_build_package_uses_both_period_masks(monkeypatch, tmp_path):
    from mining_watch import open_watch_job, site_tracks
    from mining_watch.quarry_watch import _pack_mask

    registry = tmp_path / "registry.json"
    monkeypatch.setenv("YANTAI_SITE_TRACKS", str(registry))
    t = _t1_transform()
    x0, y0 = t * (4, 12)
    x1, y1 = t * (12, 4)
    seed = _t1_feature("E0", x0, y0, x1, y1, "2025-05-20",
                       "2025-06-01", "2025-06-01")
    site_tracks.assign_tracks([seed], "run-0", path=registry)
    curr = _t1_feature("E1", x0, y0, *(t * (16, 4)), "2025-06-01",
                       "2025-06-20", "2025-06-20")
    curr["properties"].update({"area_ha": 4.0, "geom_sha256": "e" * 64})
    shape = (24, 28)
    Q = np.zeros(shape, dtype=bool)
    Q[4:12, 4:16] = True
    valid = np.ones(shape, dtype=bool)
    index = {
        "version": "yt-mask-index-v1", "crs": "EPSG:32651", "pixel_m": 20.0,
        "transform": list(t)[:6], "width": shape[1], "height": shape[0],
        "days": [
            {"date": "2025-06-01", "valid": _pack_mask(valid),
             "candidate": _pack_mask(Q)},
            {"date": "2025-06-20", "valid": _pack_mask(valid),
             "candidate": _pack_mask(Q)},
        ],
        "events": {"E1": {"confirmed_date": "2025-06-20",
                          "latest_valid_obs_date": "2025-06-20",
                          "mask": _pack_mask(Q)}},
    }
    (tmp_path / "mining_belt").mkdir()
    package = open_watch_job.build_package(
        "mining_belt",
        {"events": [curr], "observations": {"items": []},
         "summary": {"model_version": "t", "observed_through": "2025-06-20"},
         "provenance": {}, "mask_index": index},
        "yt-nrt-20251201-000000-openw", base=tmp_path)
    change = package["events"][0]["period_change"]
    assert change["available"] is True
    assert change["valid_region_source"] == "both_period_masks"
    assert change["new_ha"] > 0 and change["lost_ha"] == 0
    assert package["manifest_extra"]["period_change_sources"].get(
        "polygon_fallback") is None
    assert package["extra_files"]["site_observability.json"]["available"] is True


def test_corrupt_mask_index_blocks_build(tmp_path, monkeypatch):
    from mining_watch import open_watch_job, site_tracks

    monkeypatch.setenv("YANTAI_SITE_TRACKS", str(tmp_path / "registry.json"))
    t = _t1_transform()
    seed = _t1_feature("E0", *t * (4, 12), *t * (12, 4), "2025-05-20",
                       "2025-06-01", "2025-06-01")
    site_tracks.assign_tracks([seed], "run-0", path=tmp_path / "registry.json")
    curr = _t1_feature("E1", *t * (4, 12), *t * (16, 4), "2025-06-01",
                       "2025-06-20", "2025-06-20")
    (tmp_path / "mining_belt").mkdir()
    bad = {"version": "yt-mask-index-v1", "transform": list(t)[:6],
           "width": 28, "height": 24,
           "days": [{"date": "2025-06-01", "valid": "not-base64",
                     "candidate": "x"},
                    {"date": "2025-06-20", "valid": "not-base64",
                     "candidate": "x"}],
           "events": {"E1": {"mask": "not-base64",
                             "latest_valid_obs_date": "2025-06-20"}}}
    with pytest.raises(ValueError):
        open_watch_job.build_package(
            "mining_belt",
            {"events": [curr], "observations": {"items": []},
             "summary": {"model_version": "t", "observed_through": "2025-06-20"},
             "provenance": {}, "mask_index": bad},
            "yt-nrt-20251201-000000-openw", base=tmp_path)


# ------------------------------------ B5 统一资格集与附件（2026-12-13）
def test_targeted_review_uses_only_qualified_candidates(monkeypatch, tmp_path):
    from mining_watch import open_watch_job

    results = {
        "summary": {"observed_through": "2025-06-20"},
        "events": [],
        "excluded": [{"candidate_id": "CTX", "area_px_ha": 1.8,
                      "blocked_stage": "context"}],
        "small_candidates": [
            {"candidate_id": "X", "area_px_ha": 0.8,
             "blocked_stage": "publish_area",
             "first_alarm_date": "2025-06-01", "confirmed_date": "2025-06-20",
             "rank_score_continuous": 50.0,
             "geom_utm": json.loads(json.dumps(
                 _t1_box(4, 4, 8, 8).__geo_interface__))},
            {"candidate_id": "CONFLICT", "area_px_ha": 0.8,
             "blocked_stage": "context"},
        ],
    }
    # 把 shapely 几何还原为对象
    from shapely.geometry import shape
    results["small_candidates"][0]["geom_utm"] = shape(
        results["small_candidates"][0]["geom_utm"])
    doc = open_watch_job.targeted_review(results, "mining_belt")
    assert [row["candidate_id"] for row in doc["small_patch_pool"]] == ["X"]
    assert [row["candidate_id"] for row in doc["small_patch_pool_by_score"]] == ["X"]
    audit = doc["small_patch_audit"]
    assert audit["id_diff_zero"] is True
    assert audit["rejected_by_reason"].get("non_candidate_stage") == 1


def test_small_candidate_pool_orders_and_attachment(tmp_path, monkeypatch):
    from mining_watch import open_watch_job
    from shapely.geometry import shape

    monkeypatch.setenv("YANTAI_SITE_TRACKS", str(tmp_path / "registry.json"))
    candidates = []
    for idx, area in enumerate([0.6, 1.2, 0.9, 1.6, 0.7, 1.1]):
        geom = _t1_box(4 + idx, 4, 5 + idx, 5)
        candidates.append({
            "candidate_id": f"SC-{idx}", "area_px_ha": area,
            "blocked_stage": "publish_area",
            "first_alarm_date": "2025-06-01", "confirmed_date": "2025-06-20",
            "rank_score_continuous": 90 - idx * 10,
            "geom_utm": shape(geom.__geo_interface__),
            "valid_ratio_latest": 0.9,
        })
    results = {"summary": {"observed_through": "2025-06-20",
                           "settings": {"min_publish_area_ha": 2.0}},
               "events": [], "small_candidates": candidates, "excluded": []}
    written = open_watch_job.write_small_candidates(
        results, "mining_belt", tmp_path, run_id="yt-nrt-20251201-000000-openw")
    assert written["count"] == 6
    doc = json.loads(Path(written["small_candidates"]).read_text(encoding="utf-8"))
    area_top = sorted(doc["features"],
                      key=lambda f: (-f["properties"]["area_px_ha"],
                                     f["properties"]["candidate_id"]))[:5]
    score_top = sorted(doc["features"],
                       key=lambda f: (-f["properties"]["rank_score_continuous"],
                                      -f["properties"]["area_px_ha"],
                                      f["properties"]["candidate_id"]))[:5]
    assert area_top != score_top  # 两组前五允许不同
    package = open_watch_job.build_package(
        "mining_belt",
        {"events": [], "observations": {"items": []},
         "summary": {"model_version": "t", "observed_through": "2025-06-20"},
         "provenance": {}, "small_candidates_doc": doc},
        "yt-nrt-20251201-000000-openw", base=tmp_path)
    assert "small_candidates.geojson" in package["extra_files"]
    broken = json.loads(json.dumps(doc))
    broken["features"][0]["geometry"] = {"type": "Polygon", "coordinates": []}
    with pytest.raises(ValueError):
        open_watch_job.build_package(
            "mining_belt",
            {"events": [], "observations": {"items": []},
             "summary": {"model_version": "t", "observed_through": "2025-06-20"},
             "provenance": {}, "small_candidates_doc": broken},
            "yt-nrt-20251201-000000-openw", base=tmp_path)


# ------------------------ 07/09 新包强制输入校验（2026-12-13 复核 P0）
def _empty_small_doc(aoi="mining_belt"):
    return {"type": "FeatureCollection", "name": "small_candidates",
            "schema": "yt-small-candidates-v2", "aoi": aoi, "run_id": None,
            "policy": {}, "features": []}


def _minimal_mask_index():
    from rasterio.transform import from_origin
    t = from_origin(260000, 4113000, 20, 20)
    return {"version": "yt-mask-index-v1", "transform": list(t)[:6],
            "width": 28, "height": 24, "days": [], "events": {}}


def test_new_package_requires_mask_index_and_small_attachment(tmp_path, monkeypatch):
    from mining_watch import open_watch_job

    monkeypatch.setenv("YANTAI_SITE_TRACKS", str(tmp_path / "registry.json"))
    (tmp_path / "mining_belt").mkdir()
    base_inputs = {"events": [], "observations": {"items": []},
                   "summary": {"model_version": "t", "observed_through": "2025-06-20"},
                   "provenance": {}}
    with pytest.raises(ValueError, match="掩膜索引"):
        open_watch_job.build_package(
            "mining_belt", dict(base_inputs), "yt-nrt-20251201-000000-openw",
            base=tmp_path, require_inputs=True)
    with pytest.raises(ValueError, match="小斑候选附件"):
        open_watch_job.build_package(
            "mining_belt",
            {**base_inputs, "mask_index": _minimal_mask_index()},
            "yt-nrt-20251201-000001-openw", base=tmp_path, require_inputs=True)
    package = open_watch_job.build_package(
        "mining_belt",
        {**base_inputs, "mask_index": _minimal_mask_index(),
         "small_candidates_doc": _empty_small_doc()},
        "yt-nrt-20251201-000002-openw", base=tmp_path, require_inputs=True)
    assert "small_candidates.geojson" in package["extra_files"]


def test_publish_from_files_blocks_before_pointer_on_missing_inputs(tmp_path, monkeypatch):
    from mining_watch import open_watch_job
    from app import yantai_release

    monkeypatch.setenv("YANTAI_SITE_TRACKS", str(tmp_path / "registry.json"))
    monkeypatch.setattr(open_watch_job, "CACHE_BASE", tmp_path / "cache")
    monkeypatch.setattr(open_watch_job, "load_inputs", lambda *_: {
        "events": [], "observations": {"items": []},
        "summary": {"model_version": "t", "observed_through": "2025-06-20"},
        "provenance": {}})
    called = []
    monkeypatch.setattr(yantai_release, "publish",
                        lambda **kw: called.append(kw) or {"ok": True})
    latest_before = (tmp_path / "LATEST.json").read_bytes() if (
        tmp_path / "LATEST.json").exists() else None
    with pytest.raises(ValueError):
        open_watch_job.publish_from_files(
            "mining_belt", base=tmp_path, run_id="yt-nrt-20251202-000000-openw")
    assert called == []
    assert not (tmp_path / "registry.json").exists()
    latest_after = (tmp_path / "LATEST.json").read_bytes() if (
        tmp_path / "LATEST.json").exists() else None
    assert latest_after == latest_before
