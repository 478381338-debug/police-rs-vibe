"""三层事件身份：site_track_id → episode_id → polygon_ver_id。

背景（方案 §3.3）：旧实现用质心 100 m 网格拼 `event_id`，像元收口即全部换号，
人工研判与历史案件关联断裂。这里用空间继承维护稳定地点轨迹：

  - `site_track_id`：首次入库分配 `YT-TRK-000123`，之后按质心 ≤500 m 粗筛 +
    IoU ≥0.40 或 inter/min(A,B) ≥0.50 细匹配继承；1 拆 N / N 合 1 记
    `track_lineage` 并标 `needs_review`；
  - `episode_id`：同一地点“活跃—复绿关闭—再复采”时换新期次
    （距上次可见超过 `episode_gap_days` 天即新开一期）；
  - `polygon_ver_id`：绑定 `(run_id, geom_sha256)` 的几何快照号，供 A/B 回溯。

注册表是普通 JSON，不依赖数据库，便于随发布包一起部署。
"""
from __future__ import annotations

import json
import os
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

from rasterio.warp import transform as warp_transform
from shapely.geometry import Polygon, shape
from shapely.ops import transform as shp_transform

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATH = ROOT / "data" / "yantai_site_tracks" / "registry.json"
CENTROID_SLACK_M = 500.0
IOU_MIN = 0.40
COVER_MIN = 0.50
EPISODE_GAP_DAYS = 365


def registry_path() -> Path:
    override = os.environ.get("YANTAI_SITE_TRACKS")
    return Path(override) if override else DEFAULT_PATH


class RegistryCorruptError(RuntimeError):
    """注册表存在但无法解析：停止提交，避免从空表重发编号。"""


def _load(path: Path) -> dict:
    if not path.exists():
        return {"version": 1, "next_seq": 1, "tracks": {}}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RegistryCorruptError(f"注册表不可读：{path}") from exc
    if not raw.strip():
        raise RegistryCorruptError(f"注册表为空文件：{path}")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise RegistryCorruptError(f"注册表 JSON 损坏：{path}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("tracks", {}), dict):
        raise RegistryCorruptError(f"注册表结构非法：{path}")
    data.setdefault("version", 1)
    data.setdefault("next_seq", 1)
    data.setdefault("tracks", {})
    return data


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    # Windows 杀软/索引器偶发占用：原子替换重试几次，避免身份继承被误判失败。
    last_error: OSError | None = None
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except OSError as exc:
            last_error = exc
            time.sleep(0.05 * (attempt + 1))
    raise last_error if last_error is not None else OSError("注册表替换失败")


def _utm(geom):
    return shp_transform(
        lambda x, y, z=None: warp_transform("EPSG:4326", "EPSG:32651",
                                            list(x), list(y)), geom)


def _latlon(geom):
    return shp_transform(
        lambda x, y, z=None: warp_transform("EPSG:32651", "EPSG:4326",
                                            list(x), list(y)), geom)


def _poly(props: dict) -> Polygon | None:
    stored = props.get("_utm_geom") or props.get("utm_polygon")
    if stored:
        try:
            return shape(stored)
        except Exception:  # noqa: BLE001 - 损坏几何按无匹配处理
            return None
    geometry = props.get("geometry")
    if not geometry:
        return None
    try:
        return _utm(shape(geometry))
    except Exception:  # noqa: BLE001
        return None


def _iou(a: Polygon, b: Polygon) -> tuple[float, float]:
    if not a.intersects(b):
        return 0.0, 0.0
    inter = a.intersection(b).area
    union = a.union(b).area
    small = min(a.area, b.area)
    return (inter / union if union else 0.0, inter / small if small else 0.0)


def _next_track_id(data: dict) -> str:
    seq = int(data.get("next_seq") or 1)
    existing = {str(k) for k in (data.get("tracks") or {})}
    while True:
        candidate = f"YT-TRK-{seq:06d}"
        seq += 1
        if candidate not in existing:
            data["next_seq"] = seq
            return candidate


def _episode_for(track: dict, first_seen: str,
                 last_seen: str | None = None) -> tuple[str, bool, str | None]:
    """期次判定：`gap_based` 与 `confirmed_return` 分开标注。

    - 上一期已明确关闭且间隔 ≤365 天出现新确认 → `confirmed_return`；
    - 间隔 >365 天 → `gap_based`（只是技术期次更替，不推断期间停采）；
    - 未关闭且间隔 ≤365 天 → 延续同一期次。
    """
    episodes = list(track.get("episodes") or [])
    last = episodes[-1] if episodes else None
    if last:
        try:
            gap = (date.fromisoformat(first_seen) -
                   date.fromisoformat(str(last.get("last_seen")))).days
        except ValueError:
            gap = EPISODE_GAP_DAYS + 1
        closed = bool(last.get("closed_at"))
        if gap <= EPISODE_GAP_DAYS:
            if not closed:
                return str(last["episode_id"]), False, None
            seq = len(episodes) + 1
            return (f"{track['track_id']}-EP{seq:02d}", True, "confirmed_return")
        if gap > EPISODE_GAP_DAYS:
            if closed:
                return (f"{track['track_id']}-EP{len(episodes) + 1:02d}",
                        True, "confirmed_return")
            return (f"{track['track_id']}-EP{len(episodes) + 1:02d}",
                    True, "gap_based")
    seq = len(episodes) + 1
    return f"{track['track_id']}-EP{seq:02d}", True, None


def _temporal_state(props: dict) -> str | None:
    temporal = props.get("temporal") or {}
    return str(temporal.get("state") or props.get("temporal_state") or "") or None


def assign_tracks(events: list[dict], run_id: str, *,
                  path: Path | None = None,
                  today: str | None = None) -> dict[str, dict]:
    """为事件补三层身份；返回 event_id → 身份字段。

    events 需带 `id`/`event_id`、4326 `geometry`、`confirmed_date`（或
    `first_alarm_date`）与可选 `geom_sha256`。原地写入 properties。

    T2（2026-12-12）：改为两阶段匹配。先冻结上一期全部轨迹并算完整候选
    关系，再统一落地；一对一明确继承，一拆多只让唯一主分支继承、其余建
    子轨迹写 parent_track_ids，多合一生成本待审合并关系，多对多整体
    needs_review。空场/损坏注册表不再当作首次创建。同一幂等键
    （run_id + event_id + 几何摘要）重复处理不新增期次或血缘。
    """
    path = Path(path) if path else registry_path()
    data = _load(path)
    tracks: dict[str, dict] = data["tracks"]
    today = today or datetime.now().date().isoformat()
    # 排序打乱不应改变身份分配：面积降序，同面积按事件号稳定打破平局。
    order = sorted(events, key=lambda e: (
        -float((e.get("properties") or {}).get("area_ha") or 0.0),
        str((e.get("properties") or {}).get("event_id")
            or (e.get("properties") or {}).get("id") or "")))
    out: dict[str, dict] = {}
    lineage: list[dict] = []

    def _identity(track_id: str, episode_id: str, sha: str, event_id: str) -> dict:
        return {
            "site_track_id": track_id,
            "episode_id": episode_id,
            "polygon_ver_id": (f"{run_id}:{sha[:12]}" if sha
                               else f"{run_id}:{event_id}"),
        }

    # 幂等：同一包重复处理直接返回已登记身份，不重复开期。
    lookup: dict[str, dict] = {}
    for track_id, track in tracks.items():
        for key, ident in (track.get("ingest_index") or {}).items():
            lookup[key] = {"track_id": track_id, **ident}
    # 同 run+event 不同几何摘要：显式记新版本与冲突，不能静默覆盖。
    registered_sha: dict[str, str] = {}
    for key in lookup:
        prefix, _, sha_part = key.rpartition(":")
        registered_sha.setdefault(prefix, sha_part)

    prepared: list[dict] = []
    for event in order:
        props = event.setdefault("properties", {})
        event_id = str(props.get("event_id") or props.get("id") or "")
        if not event_id:
            continue
        poly = _poly({"geometry": event.get("geometry"),
                      "utm_polygon": props.get("utm_polygon")})
        sha = str(props.get("geom_sha256") or "")
        key = f"{run_id}:{event_id}:{sha or 'nogeom'}"
        if key in lookup:
            ident = {k: v for k, v in lookup[key].items() if k != "track_id"}
            props.update(ident)
            out[event_id] = ident
            continue
        prefix = f"{run_id}:{event_id}"
        prior_sha = registered_sha.get(prefix)
        conflict = None
        if prior_sha is not None and prior_sha != (sha or "nogeom"):
            conflict = {"kind": "same_identity_diff_geometry",
                        "registered_sha256": prior_sha,
                        "incoming_sha256": sha or "nogeom"}
            lineage.append({"kind": "version_conflict", "event_id": event_id,
                            "run_id": run_id,
                            "registered_sha256": conflict["registered_sha256"],
                            "incoming_sha256": conflict["incoming_sha256"],
                            "note": "同批次同事件几何变化，按新版本登记待人工确认"})
        prepared.append({"event": event, "props": props, "event_id": event_id,
                         "poly": poly, "sha": sha, "key": key,
                         "conflict": conflict})
    if not prepared:
        data["updated_at"] = datetime.now().astimezone().isoformat(
            timespec="seconds")
        _save(path, data)
        return out

    # 冻结上一期轨迹后统一算候选边，避免边匹配边改写注册表。
    frozen = {track_id: track for track_id, track in tracks.items()
              if track.get("utm_polygon") and not track.get("superseded_by")}
    edges: list[dict] = []
    for index, item in enumerate(prepared):
        item["candidates"] = []
        poly, centroid = item["poly"], item["poly"].centroid if item["poly"] else None
        if poly is None:
            item["geometry_issue"] = "no_geometry"
            continue
        for track_id, track in frozen.items():
            try:
                ref = shape(track["utm_polygon"])
            except Exception:  # noqa: BLE001
                continue
            dist = centroid.distance(ref.centroid)
            if dist > CENTROID_SLACK_M:
                continue
            iou, cover = _iou(poly, ref)
            if iou < IOU_MIN and cover < COVER_MIN:
                continue
            edges.append({"event": index, "track": track_id, "iou": iou,
                          "cover": cover, "dist": dist,
                          "score": round(max(iou, cover), 6)})
            item["candidates"].append(track_id)
    by_track: dict[str, list[dict]] = {}
    for edge in edges:
        by_track.setdefault(edge["track"], []).append(edge)
    # 一个事件命中多条轨迹时先不判 1:1，留给事件级合并/多对多处理。
    multi_events = {index for index, item in enumerate(prepared)
                    if len(item.get("candidates") or []) > 1}
    primary: dict[int, str] = {}
    consumed_tracks: set[str] = set()
    ambiguous_tracks: set[str] = set()
    for track_id, linked in by_track.items():
        if len(linked) == 1:
            index = linked[0]["event"]
            if index in multi_events:
                continue
            if index in primary:
                ambiguous_tracks.add(track_id)
            else:
                primary[index] = track_id
                consumed_tracks.add(track_id)
            continue
        ranked = sorted(linked, key=lambda e: (-e["score"], e["dist"],
                                               prepared[e["event"]]["event_id"]))
        if len({e["score"] for e in ranked}) > 1 and \
                ranked[0]["score"] - ranked[1]["score"] > 1e-9:
            primary[ranked[0]["event"]] = track_id
            consumed_tracks.add(track_id)
            split_ids = [prepared[e["event"]]["event_id"] for e in ranked]
            lineage.append({"track_id": track_id,
                            "kind": "split_candidate",
                            "event_ids": split_ids,
                            "note": "唯一主分支继承，其余建子轨迹待人工确认"})
            frozen[track_id]["needs_review"] = True
            for edge in ranked[1:]:
                prepared[edge["event"]].setdefault(
                    "split_from", []).append(track_id)
        else:
            ambiguous_tracks.add(track_id)
            event_ids = [prepared[e["event"]]["event_id"] for e in linked]
            lineage.append({"track_id": track_id,
                            "kind": "ambiguous_candidate",
                            "event_ids": event_ids,
                            "note": "同分或多事件争用同一轨迹，待人工确认"})
            frozen[track_id]["needs_review"] = True
            for edge in linked:
                prepared[edge["event"]].setdefault(
                    "ambiguous_tracks", []).append(track_id)

    # 同一事件命中多条轨迹：多合一/多对多都先建新轨迹并保留父轨迹。
    # 父轨迹标记 superseded_by，后续匹配只认合并后的新轨迹，避免同一
    # 站点每次扩边都重新换号（T2：换号不算拆分）。
    for index, item in enumerate(prepared):
        candidates = item.get("candidates") or []
        if len(candidates) > 1 and index not in primary:
            item["merge_from"] = list(candidates)
            for track_id in candidates:
                tracks[track_id]["needs_review"] = True
                for edge in by_track.get(track_id, []):
                    if edge["event"] == index:
                        edge["conflict"] = True
            lineage.append({"kind": "merge_candidate",
                            "track_ids": list(candidates),
                            "event_ids": [item["event_id"]],
                            "note": "单事件命中多条轨迹，保留全部父轨迹待人工确认"})

    for index, item in enumerate(prepared):
        props, event_id = item["props"], item["event_id"]
        first_seen = str(props.get("first_alarm_date") or props.get("confirmed_date")
                         or props.get("observed_at") or today)[:10]
        # T2：last_seen 取最后可靠活跃日；缺活跃字段才回落确认日，
        # 观测日最后兜底，云/缺测日不能当活跃。
        last_seen = str(props.get("last_active_date")
                        or props.get("latest_active_date")
                        or props.get("confirmed_date")
                        or props.get("latest_obs_date")
                        or props.get("latest_valid_obs_date")
                        or first_seen)[:10]
        new_track = False
        parent_ids: list[str] = []
        relation = None
        track_id = primary.get(index)
        if track_id is None:
            track_id = _next_track_id(data)
            track = {"track_id": track_id, "episodes": [], "runs": [],
                     "lineage": [], "status": "active",
                     "first_seen": first_seen}
            tracks[track_id] = track
            new_track = True
            if item.get("merge_from"):
                parent_ids = list(item["merge_from"])
                relation = "merge_candidate"
            elif item.get("split_from"):
                parent_ids = list(item["split_from"])
                relation = "split_candidate"
            elif item.get("candidates"):
                parent_ids = list(item["candidates"])
                relation = "ambiguous_candidate"
        else:
            track = tracks[track_id]
        episode_id, new_episode, episode_reason = _episode_for(
            track, first_seen, last_seen)
        state = _temporal_state(props)
        # T3：期次语义写进 temporal，不覆盖观测层 state。
        temporal = props.setdefault("temporal", {})
        if not isinstance(temporal, dict):
            temporal = {}
            props["temporal"] = temporal
        if episode_reason == "confirmed_return":
            temporal["episode_state"] = "reactivated"
            temporal["episode_gap_reason"] = "confirmed_return"
        elif episode_reason == "gap_based":
            temporal["episode_state"] = "reactivated"
            temporal["episode_gap_reason"] = "gap_based"
            temporal.setdefault("episode_note",
                                "跨期无足够有效观测，仅标记技术期次，不推断停采")
        episodes = track.setdefault("episodes", [])
        if new_episode:
            episodes.append({"episode_id": episode_id,
                             "first_seen": first_seen, "last_seen": last_seen,
                             "relation": relation,
                             "reason": episode_reason,
                             "parent_track_ids": parent_ids or None})
        else:
            episodes[-1]["last_seen"] = max(str(episodes[-1].get("last_seen")),
                                            last_seen)
        prev_seen = track.get("last_seen")
        state = _temporal_state(props)
        # T3：recovery_pending 仍属本期，只有连续有效回落（inactive）才关闭；
        # 否则一次回落后再活跃会被误判为新期次。
        if state == "inactive":
            episodes[-1]["closed_at"] = max(
                str(episodes[-1].get("closed_at") or ""), last_seen)
        track["last_seen"] = max(str(track.get("last_seen") or ""), last_seen)
        track["status"] = "active"
        previous_polygon = (track.get("utm_polygon")
                        if run_id not in (track.get("runs") or []) else None)
        poly = item["poly"]
        # T2：乱序旧包只能补历史，不能把当前轮廓/地点摘要退回旧几何。
        advance = last_seen >= str(track.get("last_seen") or "")
        if poly is not None and advance:
            track["utm_polygon"] = poly.__geo_interface__
            lonlat = _latlon(poly)
            track["centroid"] = [round(float(lonlat.centroid.x), 6),
                                 round(float(lonlat.centroid.y), 6)]
            track["area_ha"] = round(float(poly.area) / 10000.0, 4)
        if parent_ids:
            track["parent_track_ids"] = sorted(set(
                list(track.get("parent_track_ids") or []) + parent_ids))
            track["needs_review"] = True
            if relation == "merge_candidate":
                for parent_id in parent_ids:
                    if parent_id in tracks:
                        tracks[parent_id]["superseded_by"] = track_id

        runs = track.setdefault("runs", [])
        if run_id and run_id not in runs:
            runs.append(run_id)
            track["runs"] = runs[-50:]
        if not new_track:
            seen_events = track.setdefault("episode_events", {}).setdefault(
                episode_id, [])
            if event_id not in seen_events:
                seen_events.append(event_id)
            # 同一旧轨迹在不同日期仅事件号变化：几何高度重合视为延续，
            # 不触发拆分；只有同期的多个空间独立图斑才记血缘待审。
            last_geom = track.setdefault("episode_last_geom", {}).get(episode_id)
            continuation = False
            if poly is not None and last_geom:
                try:
                    prev = shape(last_geom)
                    iou, cover = _iou(poly, prev)
                    continuation = iou >= 0.50 or cover >= 0.70
                except Exception:  # noqa: BLE001
                    continuation = False
            if len(seen_events) > 1 and not continuation \
                    and not item.get("same_site_continuation"):
                lineage.append({"track_id": track_id, "episode_id": episode_id,
                                "kind": "split_candidate",
                                "event_ids": list(seen_events)})
                track["needs_review"] = True
        if poly is not None and advance:
            track.setdefault("episode_last_geom", {})[episode_id] = \
                poly.wkb.hex()
        ident = _identity(track_id, episode_id, item["sha"], event_id)
        if item.get("conflict"):
            ident["version_conflict"] = True
            ident["conflicts_with_sha256"] = item["conflict"]["registered_sha256"]
        if not new_track and previous_polygon:
            # T1：保留上一期冻结轮廓，供版本包计算净新增/消退/稳定区。
            ident["previous_utm_polygon"] = previous_polygon
            # T1：记上一期可靠观测日，供构包按日取有效掩膜，禁止拿最新掩膜冒充。
            ident["previous_observed_at"] = (str(prev_seen)[:10]
                                             if prev_seen else None)
            prior_runs = [str(r) for r in (track.get("runs") or [])
                          if str(r) != str(run_id)]
            if prior_runs:
                ident["previous_run_id"] = prior_runs[-1]
            previous_episodes = list(track.get("episodes") or [])
            for episode in reversed(previous_episodes):
                if episode.get("episode_id") != episode_id:
                    ident["previous_episode_id"] = episode.get("episode_id")
                    break
        if relation:
            ident["track_relation"] = relation
        if parent_ids:
            ident["parent_track_ids"] = sorted(set(parent_ids))
        props.update(ident)
        track.setdefault("ingest_index", {})[item["key"]] = dict(ident)
        track["ingest_index"] = dict(list(track["ingest_index"].items())[-200:])
        out[event_id] = ident
    if lineage:
        data.setdefault("lineage", [])
        data["lineage"] = (data["lineage"] + lineage)[-500:]
    data["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    _save(path, data)
    return out


def track_history(track_ids: Iterable[str] | None = None,
                  path: Path | None = None) -> dict[str, dict]:
    """只读返回轨迹历史（含期次与血缘），供版本包与时间线使用。"""
    data = _load(Path(path) if path else registry_path())
    tracks = data.get("tracks") or {}
    wanted = None if track_ids is None else {str(t) for t in track_ids}
    return {str(track_id): track for track_id, track in tracks.items()
            if wanted is None or str(track_id) in wanted}


def track_summary() -> dict:
    try:
        data = _load(registry_path())
    except RegistryCorruptError as exc:
        return {"registry": str(registry_path()), "status": "corrupt",
                "error": str(exc), "tracks": 0, "active": 0,
                "needs_review": 0, "episodes": 0, "updated_at": None}
    tracks = data.get("tracks") or {}
    return {
        "registry": str(registry_path()),
        "status": "ok",
        "tracks": len(tracks),
        "active": sum(1 for t in tracks.values() if t.get("status") == "active"),
        "needs_review": sum(1 for t in tracks.values() if t.get("needs_review")),
        "episodes": sum(len(t.get("episodes") or []) for t in tracks.values()),
        "updated_at": data.get("updated_at"),
    }


__all__ = ["assign_tracks", "track_summary", "registry_path", "DEFAULT_PATH",
           "RegistryCorruptError"]