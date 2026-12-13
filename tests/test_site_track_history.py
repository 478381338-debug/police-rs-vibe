"""T2/T3/T5：站点轨迹两阶段匹配、期次语义与幂等/损坏保护。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mining_watch import site_tracks


def _feature(event_id, x, y, size, first, confirmed, area=None, sha="a" * 64,
             temporal_state=None):
    """x/y/size 以约 11 m 为单位，保证质心落在 500 m 粗筛范围内。"""
    lon = 120.30 + x * 1e-4
    lat = 37.13 + y * 1e-4
    d = size * 1e-4
    props = {
        "event_id": event_id,
        "first_alarm_date": first,
        "confirmed_date": confirmed,
        "area_ha": area if area is not None else (size * 11.0) ** 2 / 10000.0,
        "geom_sha256": sha,
    }
    if temporal_state:
        props["temporal"] = {"state": temporal_state}
    return {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [[
            [lon, lat], [lon + d, lat], [lon + d, lat + d],
            [lon, lat + d], [lon, lat]]]},
        "properties": props,
    }


def _registry(tmp_path: Path) -> Path:
    return tmp_path / "registry.json"


def test_split_keeps_primary_and_marks_child(tmp_path):
    path = _registry(tmp_path)
    first = site_tracks.assign_tracks(
        [_feature("E1", 0, 0, 20, "2025-06-01", "2025-06-20")],
        "run-1", path=path)
    track_id = first["E1"]["site_track_id"]
    # 同一个旧图斑被拆成东西两半，各占原面 50%（cover=1.0）。
    batch = [_feature("E2", 0, 0, 10, "2025-09-10", "2025-09-30"),
             _feature("E3", 14, 0, 10, "2025-09-10", "2025-09-30")]
    ident = site_tracks.assign_tracks(batch, "run-2", path=path)
    assert ident["E2"]["site_track_id"] == track_id
    assert ident["E3"]["site_track_id"] != track_id
    assert ident["E3"].get("parent_track_ids") == [track_id]
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["tracks"][track_id]["needs_review"] is True
    assert data["tracks"][ident["E3"]["site_track_id"]]["parent_track_ids"] == [track_id]


def test_merge_candidate_keeps_parent_tracks(tmp_path):
    path = _registry(tmp_path)
    first = site_tracks.assign_tracks(
        [_feature("W1", 0, 0, 16, "2025-06-01", "2025-06-20"),
         _feature("E1", 16, 0, 16, "2025-06-01", "2025-06-20")],
        "run-1", path=path)
    parents = {first["W1"]["site_track_id"], first["E1"]["site_track_id"]}
    assert len(parents) == 2
    # 新图斑横跨两条旧轨迹 → 合并候选，人工确认前不迁移旧案件。
    merged = site_tracks.assign_tracks(
        [_feature("M1", 0, 0, 32, "2025-09-10", "2025-09-30")],
        "run-2", path=path)["M1"]
    assert merged["site_track_id"] not in parents
    assert set(merged["parent_track_ids"]) == parents
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["tracks"][merged["site_track_id"]]["needs_review"] is True


def test_tied_candidates_are_ambiguous_and_order_independent(tmp_path):
    def seeded(name):
        path = _registry(tmp_path / name)
        first = site_tracks.assign_tracks(
            [_feature("A1", 0, 0, 20, "2025-06-01", "2025-06-20"),
             _feature("B1", 20, 0, 20, "2025-06-01", "2025-06-20")],
            "run-1", path=path)
        return path, first

    def run(order):
        path, first = seeded("o" if order else "r")
        batch = [_feature("N1", 8, 0, 24, "2025-09-10", "2025-09-30")]
        ident = site_tracks.assign_tracks(batch, "run-2", path=path)["N1"]
        return ident, first

    one, first = run(True)
    two, first2 = run(False)
    assert one["site_track_id"] not in first.values()
    assert set(one["parent_track_ids"]) == {v["site_track_id"]
                                            for v in first.values()}
    assert one["parent_track_ids"] == two["parent_track_ids"]


def test_repeat_package_is_idempotent(tmp_path):
    path = _registry(tmp_path)
    event = _feature("E1", 0, 0, 20, "2025-06-01", "2025-06-20")
    first = site_tracks.assign_tracks([event], "run-1", path=path)["E1"]
    before = json.loads(path.read_text(encoding="utf-8"))
    second = site_tracks.assign_tracks(
        [_feature("E1", 0, 0, 20, "2025-06-01", "2025-06-20")],
        "run-1", path=path)["E1"]
    after = json.loads(path.read_text(encoding="utf-8"))
    assert first == second
    assert before["next_seq"] == after["next_seq"]
    track = after["tracks"][first["site_track_id"]]
    assert len(track["episodes"]) == 1


def test_corrupt_registry_stops_instead_of_reissuing(tmp_path):
    path = _registry(tmp_path)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(site_tracks.RegistryCorruptError):
        site_tracks.assign_tracks(
            [_feature("E1", 0, 0, 20, "2025-06-01", "2025-06-20")],
            "run-1", path=path)
    assert path.read_text(encoding="utf-8") == "{not json"


def test_confirmed_return_and_gap_based_episodes(tmp_path):
    path = _registry(tmp_path)
    first = site_tracks.assign_tracks(
        [_feature("E1", 0, 0, 20, "2025-06-01", "2025-06-20",
                  temporal_state="inactive")],
        "run-1", path=path)["E1"]
    # 同期次关闭后 100 天内再确认 → confirmed_return
    second = site_tracks.assign_tracks(
        [_feature("E2", 0, 0, 20, "2025-09-10", "2025-09-30")],
        "run-2", path=path)["E2"]
    assert second["site_track_id"] == first["site_track_id"]
    assert second["episode_id"] != first["episode_id"]
    data = json.loads(path.read_text(encoding="utf-8"))
    episode = next(e for e in data["tracks"][first["site_track_id"]]["episodes"]
                   if e["episode_id"] == second["episode_id"])
    assert episode["reason"] == "confirmed_return"


def test_non_adjacent_years_are_gap_based(tmp_path):
    path = _registry(tmp_path)
    first = site_tracks.assign_tracks(
        [_feature("E1", 0, 0, 20, "2024-06-01", "2024-06-20")],
        "run-1", path=path)["E1"]
    second = site_tracks.assign_tracks(
        [_feature("E2", 0, 0, 20, "2026-08-01", "2026-08-20")],
        "run-2", path=path)["E2"]
    assert second["site_track_id"] == first["site_track_id"]
    assert second["episode_id"] != first["episode_id"]
    data = json.loads(path.read_text(encoding="utf-8"))
    episode = next(e for e in data["tracks"][first["site_track_id"]]["episodes"]
                   if e["episode_id"] == second["episode_id"])
    assert episode["reason"] == "gap_based"


def test_same_site_event_id_change_does_not_split(tmp_path):
    path = _registry(tmp_path)
    first = site_tracks.assign_tracks(
        [_feature("E1", 0, 0, 20, "2025-06-01", "2025-06-20")],
        "run-1", path=path)["E1"]
    # 轮廓移动半个像元、事件号变化：几何高度重合，不得触发拆分。
    second = site_tracks.assign_tracks(
        [_feature("E2", 0, 0, 19, "2025-06-25", "2025-07-10")],
        "run-2", path=path)["E2"]
    assert second["site_track_id"] == first["site_track_id"]
    assert second["episode_id"] == first["episode_id"]
    data = json.loads(path.read_text(encoding="utf-8"))
    assert not data["tracks"][first["site_track_id"]].get("needs_review")


def test_last_seen_uses_last_reliable_active_not_observation(tmp_path):
    """首次确认 6/20、末次活跃 7/25、末次观测 8/30 → last_seen 必须是 7/25。"""
    path = _registry(tmp_path)
    feature = _feature("E1", 0, 0, 20, "2025-06-01", "2025-06-20")
    feature["properties"].update({
        "latest_active_date": "2025-07-25",
        "latest_obs_date": "2025-08-30",
    })
    site_tracks.assign_tracks([feature], "run-1", path=path)
    data = json.loads(path.read_text(encoding="utf-8"))
    track = next(iter(data["tracks"].values()))
    assert track["last_seen"] == "2025-07-25"
    assert track["episodes"][-1]["last_seen"] == "2025-07-25"


def test_out_of_order_old_package_does_not_rewind_polygon(tmp_path):
    path = _registry(tmp_path)
    site_tracks.assign_tracks(
        [_feature("E2", 0, 0, 24, "2025-09-10", "2025-09-30")],
        "run-2", path=path)
    data = json.loads(path.read_text(encoding="utf-8"))
    track_id = next(iter(data["tracks"]))
    new_geom = data["tracks"][track_id]["utm_polygon"]
    # 迟到的旧批次日期更早、几何更小，只能补历史，不能覆盖当前轮廓。
    site_tracks.assign_tracks(
        [_feature("E1", 0, 0, 12, "2025-05-10", "2025-06-01")],
        "run-1", path=path)
    data2 = json.loads(path.read_text(encoding="utf-8"))
    track = data2["tracks"][track_id]
    assert track["utm_polygon"] == new_geom
    assert track["last_seen"] == "2025-09-30"


def test_same_identity_different_sha_marks_conflict(tmp_path):
    path = _registry(tmp_path)
    site_tracks.assign_tracks(
        [_feature("E1", 0, 0, 20, "2025-06-01", "2025-06-20", sha="1" * 64)],
        "run-1", path=path)
    ident = site_tracks.assign_tracks(
        [_feature("E1", 0, 0, 20, "2025-06-01", "2025-06-20", sha="2" * 64)],
        "run-1", path=path)
    assert ident["E1"]["version_conflict"] is True
    assert ident["E1"]["conflicts_with_sha256"] == "1" * 64
    data = json.loads(path.read_text(encoding="utf-8"))
    assert any(row.get("kind") == "version_conflict" for row in data["lineage"])


def test_shuffled_batch_order_yields_same_identity(tmp_path):
    batch = [
        _feature("E1", 0, 0, 20, "2025-06-01", "2025-06-20", sha="1" * 64),
        _feature("E2", 40, 0, 20, "2025-06-01", "2025-06-20", sha="2" * 64),
        _feature("E3", 0, 40, 20, "2025-06-01", "2025-06-20", sha="3" * 64),
    ]
    a = site_tracks.assign_tracks(list(batch), "run-x",
                                  path=_registry(tmp_path / "a"))
    b = site_tracks.assign_tracks(list(reversed(batch)), "run-x",
                                  path=_registry(tmp_path / "b"))
    assert {k: v["site_track_id"] for k, v in a.items()} == \
        {k: v["site_track_id"] for k, v in b.items()}
