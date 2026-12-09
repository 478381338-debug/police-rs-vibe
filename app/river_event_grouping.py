"""跨河段持续水色异常联合会商：GIS 门、规则会商单与 AgentArts 解释合同。

方案 4 的四条边界在这里落地：

1. 拓扑未人工核定时只出单河段会商单，不跨段合并；
2. 同景共现与持续疑点分开，时间门不足时保留“待资料”，不补造第二期；
3. B 组用固定字典生成可复核解释，C 组调用 AgentArts 但只接受固定
   河段/候选/引用，超时或引用不合法时显式回退到 B 组模板；
4. 人工 accept/edit/split/wait 追加版本与审计，历史结论不覆盖。

所有输出都是“会商草案”，不是水质真值、违法结论或自动派单。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app import case_store, config, db

RIVER_BASE = Path(config.DATA) / "yantai_river"
TOPOLOGY_DIR = RIVER_BASE / "topology"
RULE_VERSION = "river-joint-v1"
TARGETS = ("water_anomaly",)
DECISIONS = ("accept", "edit", "split", "wait")
REVIEW_ROLES = ("admin", "commander", "reviewer")
RELATION_STATES = (
    "co_occurrence_same_scene",
    "persistence_suspected",
    "single_reach",
    "topology_unverified",
    "waiting_observation",
    "blocked_by_topology",
    "manual_override",
)
STATUSES = ("Suggested", "Waiting", "Confirmed", "Separate", "InReview", "Revised", "Closed")
HYPO_STATUSES = ("supported", "contradicted", "insufficient")

HYPOTHESIS_DEFS: dict[str, dict[str, str]] = {
    "rain_runoff": {
        "label": "降雨径流 / 泥沙羽流",
        "owner": "水情气象",
        "note": "强降雨后径流带可跨多段，但必须用授权雨情记录核对。",
    },
    "engineering_works": {
        "label": "工程连片扰动",
        "owner": "河湖管理 / 施工许可",
        "note": "清淤、护岸、疏浚可造成连续浑浊，需施工许可与工程记录。",
    },
    "algae_bloom": {
        "label": "藻类共现",
        "owner": "水质监测",
        "note": "C1 藻华子类在多段共现时，需要藻密度或叶绿素采样确认。",
    },
    "image_artifact": {
        "label": "影像伪差 / 云影",
        "owner": "遥感复核",
        "note": "弱观测、云影和太阳耀斑会制造假浑浊或假藻华。",
    },
    "baseline_water_color": {
        "label": "背景水色季节性变化",
        "owner": "遥感复核",
        "note": "单景无法区分异常与季节背景，需要同季历史基线。",
    },
    "tributary_or_point_source": {
        "label": "支流或点源输入",
        "owner": "河道巡查",
        "note": "支流汇入口、暗管或点源可在单段形成独立异常。",
    },
    "gate_operation": {
        "label": "闸口工况 / 回水",
        "owner": "闸站管理",
        "note": "闸口启闭、回水和倒流会改变河段水色与流速。",
    },
}
MISSING_ITEMS: dict[str, str] = {
    "rain_gauge_record": "授权雨量站同期记录",
    "construction_permit": "施工许可 / 工程记录",
    "water_quality_sample": "水质采样或藻密度",
    "alternate_scene": "无云替代影像或复核影像",
    "seasonal_baseline": "同季历史基线",
    "tributary_topology": "支流 / 汇入口核定拓扑",
    "gate_log": "闸口启闭记录",
    "field_patrol": "现场巡查记录",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS river_joint_events (
    event_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL,
    topology_version TEXT,
    rule_version TEXT NOT NULL,
    relation_state TEXT,
    status TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    draft_json TEXT NOT NULL,
    agent_run_id TEXT,
    execution_source TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_river_joint_events_run
    ON river_joint_events(run_id, created_at);

CREATE TABLE IF NOT EXISTS river_joint_event_versions (
    id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL REFERENCES river_joint_events(event_id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    draft_json TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_river_joint_event_versions_unique
    ON river_joint_event_versions(event_id, version);

CREATE TABLE IF NOT EXISTS river_joint_reviews (
    id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL REFERENCES river_joint_events(event_id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    decision TEXT NOT NULL,
    edit_items_json TEXT,
    reason TEXT,
    reviewer_id INTEGER,
    reviewer_name TEXT,
    elapsed_seconds REAL,
    idempotency_key TEXT,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_river_joint_reviews_idem
    ON river_joint_reviews(event_id, idempotency_key);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db() -> None:
    """建表；在案件主库之后调用，幂等。"""
    with case_store.write_conn(lock_key=db.PG_LOCK_KEY + 3) as conn:
        script = db.postgres_schema(SCHEMA) if db.is_postgres() else SCHEMA
        conn.executescript(script)


# --------------------------------------------------------------------- 拓扑
def topology_mode() -> str:
    raw = (os.getenv("POLICE_RIVER_TOPOLOGY_MODE") or "strict").strip().lower()
    return raw if raw in ("strict", "provisional") else "strict"


def _topology_rank(payload: dict) -> tuple[int, str]:
    verified = str((payload.get("verification") or {}).get("status") or "").lower()
    created = str(payload.get("verified_at") or payload.get("created_at") or "")
    return (0 if verified in ("verified", "manual", "approved") else 1, created)


def load_topology(river_ids: Iterable[str] | None = None,
                  network_version: str | None = None) -> dict | None:
    """读取最合适的拓扑版本；verified 优先于 draft，新版本优先于旧版本。"""
    if not TOPOLOGY_DIR.is_dir():
        return None
    wanted = {str(x) for x in (river_ids or []) if x}
    ranked: list[tuple[tuple[int, str], Path, dict]] = []
    for path in sorted(TOPOLOGY_DIR.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if network_version and str(payload.get("network_version")) != network_version:
            continue
        if wanted and str(payload.get("river_id")) not in wanted:
            continue
        if not payload.get("reaches"):
            continue
        ranked.append((_topology_rank(payload), path, payload))
    if not ranked:
        return None
    best_rank = min(item[0][0] for item in ranked)
    pool = [item for item in ranked if item[0][0] == best_rank]
    pool.sort(key=lambda item: (item[0][1], item[1].name))
    _, path, payload = pool[-1]
    return normalise_topology(payload, path)


def normalise_topology(payload: dict, path: Path | None = None) -> dict:
    reaches: dict[str, dict] = {}
    for raw in payload.get("reaches") or []:
        reach_id = str(raw.get("reach_id") or "")
        if not reach_id:
            continue
        reaches[reach_id] = {
            **raw,
            "reach_id": reach_id,
            "adjacent_ids": [str(x) for x in (raw.get("adjacent_ids") or [])],
            "barrier_ids": [str(x) for x in (raw.get("barrier_ids") or [])],
            "order": int(raw.get("order") or 0),
            "flow_state": str(raw.get("flow_state") or "unknown"),
            "near_confluence": bool(raw.get("near_confluence")),
        }
    verification = payload.get("verification") or {}
    return {
        "network_version": str(payload.get("network_version") or (path.stem if path else "")),
        "river_id": payload.get("river_id"),
        "river_name": payload.get("river_name"),
        "verified": str(verification.get("status") or "").lower() in
                    ("verified", "manual", "approved"),
        "verification": verification,
        "barrier_status": str(payload.get("barrier_status") or "unknown"),
        "tributary_status": str(payload.get("tributary_status") or "unknown"),
        "flow": payload.get("flow") or {},
        "reaches": reaches,
        "source_path": str(path) if path else None,
        "candidate_assignments": payload.get("candidate_assignments") or {},
        "snap_m": float((payload.get("source") or {}).get("snap_m") or 400.0),
    }


def topology_summary(topology: dict | None) -> dict:
    if not topology:
        return {"network_version": None, "verified": False, "reach_count": 0,
                "note": "未找到河段拓扑；按单河段展示。"}
    return {
        "network_version": topology["network_version"],
        "river_id": topology.get("river_id"),
        "river_name": topology.get("river_name"),
        "verified": bool(topology["verified"]),
        "verification": topology.get("verification") or {},
        "barrier_status": topology.get("barrier_status"),
        "tributary_status": topology.get("tributary_status"),
        "reach_count": len(topology["reaches"]),
        "mode": topology_mode(),
        "note": ("拓扑已人工核定。" if topology["verified"] else
                 "拓扑为机器草案，尚未人工核定；严格模式只出单河段会商单。"),
    }


def topology_reaches_payload(topology: dict | None,
                             reach_ids: Iterable[str] | None = None) -> list[dict]:
    if not topology:
        return []
    wanted = {str(x) for x in (reach_ids or [])}
    out = []
    for reach in topology["reaches"].values():
        if wanted and reach["reach_id"] not in wanted:
            continue
        out.append({
            "reach_id": reach["reach_id"],
            "name": reach.get("name"),
            "order": reach.get("order"),
            "flow_state": reach.get("flow_state"),
            "adjacent_ids": reach.get("adjacent_ids") or [],
            "barrier_ids": reach.get("barrier_ids") or [],
            "barrier_status": reach.get("barrier_status") or topology.get("barrier_status"),
            "near_confluence": bool(reach.get("near_confluence")),
            "geometry": reach.get("geometry"),
            "length_km": reach.get("length_km"),
        })
    return sorted(out, key=lambda item: item.get("order") or 0)


def verify_topology_file(network_version: str, actor: dict, *,
                         confirm_flow: bool, confirm_split: bool,
                         confirm_assignment: bool, barriers: str,
                         tributaries: str, note: str = "") -> dict:
    """人工核定入口：把 draft 提升为 verified；必须显式确认三项。"""
    if not (confirm_flow and confirm_split and confirm_assignment):
        raise ValueError("必须同时确认流向、分段和候选归属")
    if actor.get("role") not in REVIEW_ROLES:
        raise PermissionError("仅管理员、指挥员、审核员可核定拓扑")
    if barriers not in ("none", "present", "unknown"):
        raise ValueError("barriers 只能是 none/present/unknown")
    if tributaries not in ("none", "present", "unknown"):
        raise ValueError("tributaries 只能是 none/present/unknown")
    source = None
    for path in sorted(TOPOLOGY_DIR.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if str(payload.get("network_version")) != network_version:
            continue
        if (payload.get("verification") or {}).get("status") == "verified":
            continue
        source = (path, payload)
        break
    if source is None:
        raise LookupError(f"未找到待核定的拓扑草案：{network_version}")
    path, payload = source
    out = json.loads(json.dumps(payload, ensure_ascii=False))
    verification = out.setdefault("verification", {})
    verification.update({
        "status": "verified",
        "verified_by": actor.get("display_name") or actor.get("username") or "未知用户",
        "verified_at": now_iso(),
        "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "checklist": {
            "flow_direction": "checked",
            "barriers_and_gates": f"checked:{barriers}",
            "tributaries": f"checked:{tributaries}",
            "reach_split": "checked",
            "candidate_assignment": "checked",
        },
        "note": (note or "").strip()[:500] or "已按方案4核对流向、闸口、支流、分段与候选归属。",
    })
    out.setdefault("flow", {})["verified"] = True
    out["barrier_status"] = barriers
    out["tributary_status"] = tributaries
    out["verified_at"] = verification["verified_at"]
    out["verified_by"] = verification["verified_by"]
    target = path.with_name(path.stem + "_verified.json")
    target.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    with case_store.write_conn() as conn:
        case_store.audit(conn, actor, "verify_river_topology", "river_topology",
                         network_version, {"file": str(target), "barriers": barriers,
                                           "tributaries": tributaries})
    return normalise_topology(out, target)


# --------------------------------------------------------------------- 观测
def _latest_run(run_id: str | None = None) -> Path:
    from app import river_api

    if run_id:
        directory = RIVER_BASE / run_id
        if not directory.is_dir():
            for record in river_api.multisource.list_runs(RIVER_BASE):
                if str(record.get("run_id")) == run_id:
                    directory = Path(str(record.get("directory") or ""))
                    break
        if not directory.is_dir():
            raise LookupError(f"河道运行不存在：{run_id}")
        return directory
    directory = river_api._latest_run()
    if directory is None:
        raise LookupError("尚无已验收的河道运行")
    return directory


def _read_features(directory: Path, targets: Iterable[str]) -> list[dict]:
    wanted = set(targets)
    combined = directory / "candidates_river.geojson"
    if combined.is_file():
        payload = json.loads(combined.read_text(encoding="utf-8"))
        return [f for f in (payload.get("features") or [])
                if (f.get("properties") or {}).get("target") in wanted]
    out: list[dict] = []
    for target in wanted:
        path = directory / f"candidates_{target}.geojson"
        if not path.is_file():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        out.extend(payload.get("features") or [])
    return out


def _nearest_reach(point: tuple[float, float], topology: dict) -> tuple[str | None, float]:
    best: tuple[float, str] | None = None
    for reach_id, reach in topology["reaches"].items():
        coords = (reach.get("geometry") or {}).get("coordinates") or []
        line = [(float(lat), float(lon)) for lon, lat in coords]
        distance = _point_to_polyline_m(point, line)
        if best is None or distance < best[0]:
            best = (distance, reach_id)
    if best is None:
        return None, float("inf")
    return best[1], best[0]


def _point_to_polyline_m(point: tuple[float, float],
                         line: list[tuple[float, float]]) -> float:
    if not line:
        return float("inf")
    best = float("inf")
    for index in range(len(line) - 1):
        ax, ay = _local_xy(line[index], point)
        bx, by = _local_xy(line[index + 1], point)
        dx, dy = bx - ax, by - ay
        denom = dx * dx + dy * dy
        if denom <= 1e-9:
            best = min(best, (ax * ax + ay * ay) ** 0.5)
            continue
        t = max(0.0, min(1.0, -(ax * dx + ay * dy) / denom))
        qx, qy = ax + t * dx, ay + t * dy
        best = min(best, (qx * qx + qy * qy) ** 0.5)
    return best


def _local_xy(point: tuple[float, float],
              origin: tuple[float, float]) -> tuple[float, float]:
    import math

    lat0 = math.radians(origin[0])
    return ((point[1] - origin[1]) * 111320.0 * math.cos(lat0),
            (point[0] - origin[0]) * 110540.0)


def _observation(feature: dict, topology: dict | None) -> dict | None:
    props = feature.get("properties") or {}
    candidate_id = str(props.get("id") or "")
    if not candidate_id:
        return None
    observation = props.get("observation") if isinstance(props.get("observation"), dict) else {}
    valid_ratio = observation.get("valid_ratio")
    if valid_ratio is None:
        valid_ratio = props.get("valid_frac")
    try:
        valid_ratio = float(valid_ratio) if valid_ratio is not None else None
    except (TypeError, ValueError):
        valid_ratio = None
    scene_ids = props.get("scene_ids") or []
    scene_id = scene_ids[0] if isinstance(scene_ids, list) and scene_ids else props.get("scene_id")
    growth = props.get("natural_disturbance") or {}
    rain = growth.get("rain_7d_mm")
    try:
        rain = float(rain) if rain is not None else None
    except (TypeError, ValueError):
        rain = None
    center = props.get("center_lonlat")
    reach_id = None
    snap_m = None
    if topology and isinstance(center, (list, tuple)) and len(center) == 2:
        assigned = (topology.get("candidate_assignments") or {}).get(candidate_id) or {}
        reach_id = assigned.get("reach_id")
        if reach_id not in topology["reaches"]:
            reach_id = None
        if reach_id is None:
            reach_id, distance = _nearest_reach((float(center[1]), float(center[0])),
                                                topology)
            snap_m = round(distance, 1) if distance != float("inf") else None
            if distance > float(topology.get("snap_m") or 400.0):
                reach_id = None
        else:
            snap_m = assigned.get("snap_m")
    return {
        "candidate_id": candidate_id,
        "reach_id": reach_id,
        "sensor": "Sentinel-2",
        "captured_at": props.get("observed_at"),
        "scene_id": scene_id,
        "valid_ratio": valid_ratio,
        "phenotype_tag": props.get("subtype"),
        "target": props.get("target"),
        "tier": props.get("tier"),
        "area_ha": props.get("area_ha"),
        "rank_score": props.get("rank_score"),
        "rain_7d_mm": rain,
        "center_lonlat": center if isinstance(center, list) else None,
        "snap_m": snap_m,
        "weak": bool(valid_ratio is not None and valid_ratio < 0.6),
        "observation_status": observation.get("observation_status"),
        "geometry": feature.get("geometry"),
    }


def _load_observations(directory: Path, targets: Iterable[str],
                       topology: dict | None) -> list[dict]:
    out = []
    for feature in _read_features(directory, targets):
        observation = _observation(feature, topology)
        if observation:
            out.append(observation)
    return out


# --------------------------------------------------------------------- 分组
class _UnionFind:
    def __init__(self, items: Iterable[str]):
        self.parent = {item: item for item in items}

    def find(self, item: str) -> str:
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def union(self, left: str, right: str) -> None:
        a, b = self.find(left), self.find(right)
        if a != b:
            self.parent[b] = a


def _edge_status(topology: dict, left: str, right: str) -> dict:
    """返回 {allowed, reason, missing}。支流、闸口和未知流向一律不合并。"""
    reaches = topology["reaches"]
    a, b = reaches.get(left), reaches.get(right)
    if not a or not b:
        return {"allowed": False, "reason": "reach_missing",
                "missing": ["tributary_topology"]}
    if a.get("barrier_ids") or b.get("barrier_ids"):
        return {"allowed": False, "reason": "gate_or_barrier_unverified",
                "missing": ["gate_log"]}
    barrier = str(topology.get("barrier_status") or "unknown")
    if barrier == "present":
        return {"allowed": False, "reason": "gate_or_barrier_present",
                "missing": ["gate_log"]}
    if barrier == "unknown" and not (topology_mode() == "provisional"
                                     and not topology["verified"]):
        # 严格模式（含已核定但闸口未知）：不跨段合并；演示模式仅提示待核。
        return {"allowed": False, "reason": "gate_status_unknown",
                "missing": ["gate_log"]}
    for reach in (a, b):
        if str(reach.get("flow_state")) in ("tributary", "unknown", "reversed"):
            return {"allowed": False, "reason": f"flow_state_{reach.get('flow_state')}",
                    "missing": ["tributary_topology"]}
        if reach.get("near_confluence"):
            return {"allowed": False, "reason": "near_confluence",
                    "missing": ["tributary_topology"]}
    return {"allowed": True, "reason": "ok", "missing": []}


def _reach_chain(topology: dict | None, reach_ids: Iterable[str]) -> list[dict]:
    if not topology:
        return []
    ordered = sorted({str(x) for x in reach_ids if x},
                     key=lambda rid: topology["reaches"].get(rid, {}).get("order") or 0)
    return [{
        "reach_id": rid,
        "name": topology["reaches"][rid].get("name"),
        "order": topology["reaches"][rid].get("order"),
        "flow_state": topology["reaches"][rid].get("flow_state"),
        "adjacent_ids": topology["reaches"][rid].get("adjacent_ids") or [],
    } for rid in ordered if rid in topology["reaches"]]


def _cluster_members(members: list[dict]) -> dict[str, list[dict]]:
    clusters: dict[str, list[dict]] = {}
    for observation in members:
        key = observation.get("reach_id") or f"UNASSIGNED:{observation['candidate_id']}"
        clusters.setdefault(key, []).append(observation)
    return clusters


def _same_scene_groups(observations: list[dict], topology: dict | None,
                       strict: bool) -> tuple[list[dict], list[dict], list[str]]:
    by_scene: dict[str, list[dict]] = {}
    for observation in observations:
        key = str(observation.get("scene_id") or observation.get("captured_at") or "unknown")
        by_scene.setdefault(key, []).append(observation)
    groups: list[dict] = []
    blocked_pairs: list[dict] = []
    notes: list[str] = []
    for scene_id, items in by_scene.items():
        clusters = _cluster_members(items)
        if not topology:
            for key, members in clusters.items():
                groups.append({"members": members, "relation_state": "single_reach",
                               "blocked_pairs": [],
                               "notes": ["未找到河段拓扑，只做单河段会商。"]})
            continue
        if strict and not topology["verified"]:
            for key, members in clusters.items():
                groups.append({"members": members,
                               "relation_state": "topology_unverified",
                               "blocked_pairs": [],
                               "notes": ["河段拓扑未人工核定，只出单河段会商单。"]})
            continue
        reach_ids = [rid for rid in clusters if rid in topology["reaches"]]
        uf = _UnionFind(reach_ids)
        relevant_blocked: list[dict] = []
        for rid in reach_ids:
            for adjacent in topology["reaches"][rid].get("adjacent_ids") or []:
                if adjacent not in clusters or adjacent not in topology["reaches"]:
                    continue
                if rid > adjacent:
                    continue  # 无向边只处理一次
                status = _edge_status(topology, rid, adjacent)
                if status["allowed"]:
                    uf.union(rid, adjacent)
                else:
                    relevant_blocked.append({"left": rid, "right": adjacent,
                                             "reason": status["reason"],
                                             "missing": status["missing"]})
        blocked_pairs.extend(relevant_blocked)
        components: dict[str, list[str]] = {}
        for rid in reach_ids:
            components.setdefault(uf.find(rid), []).append(rid)
        for reach_ids_in_group in components.values():
            members = [obs for rid in reach_ids_in_group for obs in clusters[rid]]
            group_blocked = [pair for pair in relevant_blocked
                             if pair["left"] in reach_ids_in_group
                             or pair["right"] in reach_ids_in_group]
            groups.append({"members": members,
                           "relation_state": ("co_occurrence_same_scene"
                                              if len(reach_ids_in_group) > 1
                                              else "single_reach"),
                           "blocked_pairs": group_blocked,
                           "notes": []})
        for key, members in clusters.items():
            if key not in topology["reaches"]:
                groups.append({"members": members,
                               "relation_state": "waiting_observation",
                               "blocked_pairs": [],
                               "notes": ["候选未能归入已核定河段，保留单段待核。"]})
    return groups, blocked_pairs, notes


def _multi_window_groups(observations: list[dict], topology: dict | None,
                         min_gap: int, max_gap: int, strict: bool
                         ) -> list[dict]:
    """多期持续疑点：同一河段至少两个窗口，且中间无可靠反证。

    首期只有 2026-12-03 一个独立窗口时，这里不会伪装成持续证据，
    而是明确返回 waiting_observation。
    """
    by_reach: dict[str, dict[str, list[dict]]] = {}
    for observation in observations:
        rid = observation.get("reach_id") or f"UNASSIGNED:{observation['candidate_id']}"
        day = str(observation.get("captured_at") or "")
        by_reach.setdefault(rid, {}).setdefault(day, []).append(observation)
    ready: dict[str, list[str]] = {}
    for rid, dates in by_reach.items():
        ordered = sorted(d for d in dates if d)
        if len(ordered) >= 2:
            gaps = [(date.fromisoformat(b) - date.fromisoformat(a)).days
                    for a, b in zip(ordered, ordered[1:])]
            if any(min_gap <= gap <= max_gap for gap in gaps):
                ready[rid] = ordered
    groups: list[dict] = []
    if not ready:
        for rid, dates in by_reach.items():
            members = [obs for items in dates.values() for obs in items]
            groups.append({"members": members,
                           "relation_state": "waiting_observation",
                           "blocked_pairs": [],
                           "notes": ["没有第二个独立观测窗口，暂停多期效果验收；"
                                     "保留下一期补查项。"]})
        return groups
    if strict and topology and not topology["verified"]:
        return [{"members": [obs for items in dates.values() for obs in items],
                 "relation_state": "topology_unverified",
                 "blocked_pairs": [],
                 "notes": ["河段拓扑未人工核定，只出单河段会商单。"]}
                for rid, dates in by_reach.items()]
    for rid, ordered in ready.items():
        members = [obs for day in ordered for obs in by_reach[rid][day]]
        relation = "persistence_suspected" if len(ordered) >= 2 else "single_reach"
        groups.append({"members": members, "relation_state": relation,
                       "blocked_pairs": [],
                       "notes": [f"多期窗口：{'、'.join(ordered)}；"
                                 "中间缺测段与反证仍须人工核。"]})
    return groups


# --------------------------------------------------------------------- 解释
def _refs_for(observations: list[dict], reach_ids: Iterable[str],
              topology: dict | None) -> set[str]:
    refs = {f"candidate:{obs['candidate_id']}" for obs in observations}
    refs.update(f"reach:{rid}" for rid in reach_ids if rid)
    if topology:
        refs.add(f"topology:{topology['network_version']}")
    scenes = {str(obs.get("scene_id")) for obs in observations if obs.get("scene_id")}
    refs.update(f"scene:{scene}" for scene in scenes)
    return refs


def _build_hypotheses(observations: list[dict], reach_chain: list[dict],
                      topology: dict | None, relation_state: str) -> tuple[list[dict], ...]:
    phenotypes = {str(obs.get("phenotype_tag")) for obs in observations}
    candidate_refs = [f"candidate:{obs['candidate_id']}" for obs in observations]
    reach_refs = [f"reach:{reach['reach_id']}" for reach in reach_chain]
    n_reaches = len(reach_chain)
    same_scene = relation_state == "co_occurrence_same_scene"
    persistent = relation_state == "persistence_suspected"
    weak = [obs for obs in observations if obs.get("weak")]
    rains = [obs["rain_7d_mm"] for obs in observations
             if obs.get("rain_7d_mm") is not None]
    max_rain = max(rains) if rains else None
    turbid = bool(phenotypes & {"C2_turbidity", "C3_black_odorous"})
    algae = "C1_algae" in phenotypes
    confluence = any(reach.get("near_confluence") for reach in reach_chain)
    barrier_unknown = bool(topology and (
        str(topology.get("barrier_status")) in ("present", "unknown")
        or any(reach.get("barrier_ids") for reach in reach_chain)))
    items: list[dict] = []

    def add(key: str, status: str, support: list[str], against: list[str],
            missing: list[str], note: str = "") -> None:
        definition = HYPOTHESIS_DEFS[key]
        items.append({
            "key": key,
            "label": definition["label"],
            "owner": definition["owner"],
            "status": status,
            "support_refs": sorted(set(support)),
            "against_refs": sorted(set(against)),
            "missing_refs": sorted(set(f"missing:{m}" for m in missing)),
            "note": note or definition["note"],
        })

    if turbid and same_scene and n_reaches >= 2 and max_rain is not None and max_rain >= 30:
        add("rain_runoff", "supported", candidate_refs, [], ["rain_gauge_record"],
            f"前 7 天最大累计降水 {max_rain:.1f} mm，可解释多段同景浑浊；"
            "仍需授权雨量记录核对落区与时段。")
    elif max_rain is not None and max_rain < 30:
        add("rain_runoff", "contradicted", [], candidate_refs, ["rain_gauge_record"],
            f"前 7 天最大累计降水 {max_rain:.1f} mm，未达 30 mm 扰动窗口。")
    else:
        add("rain_runoff", "insufficient", [], [], ["rain_gauge_record"],
            "缺少可用雨情记录，不能把多段共现归因于降雨径流。")

    if turbid:
        add("engineering_works", "insufficient", [], [], ["construction_permit"],
            "工程连片扰动与降雨径流均能解释浑浊，需施工许可与工程记录区分。")
    elif algae:
        add("engineering_works", "contradicted", [], candidate_refs, [],
            "藻华子类不是施工扰动的典型光谱形态；如现场有清淤记录再改判。")
    else:
        add("engineering_works", "insufficient", [], [], ["construction_permit"])

    if algae:
        algae_refs = [f"candidate:{obs['candidate_id']}" for obs in observations
                      if obs.get("phenotype_tag") == "C1_algae"]
        if len(algae_refs) >= 2 and not weak:
            add("algae_bloom", "supported", algae_refs, [], ["water_quality_sample"],
                "多个 C1 藻华候选同景共现；仍需藻密度或叶绿素采样确认。")
        else:
            add("algae_bloom", "insufficient", algae_refs, [], ["water_quality_sample"])
    else:
        add("algae_bloom", "contradicted", [], candidate_refs, [],
            "本组候选没有 C1 藻华子类。")

    if weak:
        add("image_artifact", "supported",
            [f"candidate:{obs['candidate_id']}" for obs in weak], [],
            ["alternate_scene"], "存在有效像元比例偏低的弱观测，先排除云影。")
    elif observations and all((obs.get("valid_ratio") or 0) >= 0.9 for obs in observations):
        add("image_artifact", "contradicted", [], candidate_refs, [],
            "本组有效像元比例均不低于 0.9，影像伪差解释力弱。")
    else:
        add("image_artifact", "insufficient", [], [], ["alternate_scene"])

    if persistent:
        add("baseline_water_color", "supported", reach_refs, [], ["seasonal_baseline"],
            "跨期同河段重复出现，需同季基线区分背景水色与异常。")
    else:
        add("baseline_water_color", "insufficient", [], [], ["seasonal_baseline"],
            "只有单景或单窗口，不能排除季节性背景水色。")

    if confluence:
        add("tributary_or_point_source", "supported", reach_refs, [],
            ["tributary_topology", "field_patrol"],
            "河段邻近支流汇入口，需分列支流独立疑点。")
    elif n_reaches <= 1:
        add("tributary_or_point_source", "insufficient", reach_refs, [],
            ["tributary_topology", "field_patrol"],
            "单段异常不能排除支流或点源，需巡查与汇入口资料。")
    else:
        add("tributary_or_point_source", "insufficient", [], [], ["tributary_topology"])

    if barrier_unknown:
        add("gate_operation", "insufficient", [], [], ["gate_log"],
            "闸口/障碍工况未核定，不能排除回水或倒流。")
    else:
        add("gate_operation", "contradicted", [], reach_refs, ["gate_log"],
            "拓扑已核定无已知闸口障碍；如现场发现临时闸坝再改判。")

    rank = {"supported": 0, "insufficient": 1, "contradicted": 2}
    items.sort(key=lambda item: rank.get(item["status"], 3))
    for index, item in enumerate(items, start=1):
        item["priority"] = index
    for_refs = sorted({ref for item in items for ref in item["support_refs"]})
    against_refs = sorted({ref for item in items for ref in item["against_refs"]})
    missing_refs = sorted({ref for item in items for ref in item["missing_refs"]})
    return items, for_refs, against_refs, missing_refs


def _parse_agent_payload(text: str) -> dict | None:
    if not text:
        return None
    cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(cleaned[start:end + 1])
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _validate_agent_hypotheses(payload: dict | None, allowed_refs: set[str],
                               required_keys: set[str]) -> tuple[list[dict], str]:
    """返回 (通过校验的解释, 失败原因)。引用必须落在锁定集合内。"""
    if not payload:
        return [], "invalid_json"
    raw_items = payload.get("hypotheses")
    if not isinstance(raw_items, list):
        return [], "missing_hypotheses"
    accepted: list[dict] = []
    seen: set[str] = set()
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        key = str(raw.get("key") or "")
        if key not in HYPOTHESIS_DEFS or key in seen:
            continue
        status = str(raw.get("status") or "")
        if status not in HYPO_STATUSES:
            continue
        support = [str(x) for x in (raw.get("support_refs") or [])
                   if str(x) in allowed_refs]
        against = [str(x) for x in (raw.get("against_refs") or [])
                   if str(x) in allowed_refs]
        missing = []
        for value in raw.get("missing_refs") or []:
            text = str(value)
            if text.startswith("missing:") and text.split(":", 1)[1] in MISSING_ITEMS:
                missing.append(text)
        if status in ("supported", "contradicted") and not (support or against):
            continue
        definition = HYPOTHESIS_DEFS[key]
        accepted.append({
            "key": key,
            "label": definition["label"],
            "owner": definition["owner"],
            "status": status,
            "support_refs": sorted(set(support)),
            "against_refs": sorted(set(against)),
            "missing_refs": sorted(set(missing)),
            "note": str(raw.get("note") or definition["note"])[:300],
            "source": "agentarts",
        })
        seen.add(key)
    if not accepted:
        return [], "no_valid_hypotheses"
    if required_keys - seen:
        return accepted, "missing_keys:" + ",".join(sorted(required_keys - seen))
    return accepted, ""


def _agentart_hypotheses(draft: dict, base_items: list[dict], allowed_refs: set[str],
                         user: dict) -> tuple[list[dict] | None, dict]:
    """调用 AgentArts；任何超时、协议或引用错误都显式回退。"""
    try:
        from app import agent_runtime
    except Exception as exc:  # noqa: BLE001
        return None, {"reason": f"import_error:{type(exc).__name__}"}
    if not agent_runtime.remote_configured():
        return None, {"reason": "not_configured"}
    # 不要求模型覆盖全部固定解释：缺的键保留 B 组模板，覆盖到的才采用。
    required: set[str] = set()
    facts = {
        "event_id": draft["event_id"],
        "scene_id": draft.get("scene_id"),
        "captured_at": draft.get("captured_at"),
        "relation_state": draft.get("relation_state"),
        "topology_version": draft.get("topology_version"),
        "topology_verified": draft.get("topology_verified"),
        "reach_chain": draft.get("reach_chain"),
        "members": draft.get("member_observations"),
        "allowed_keys": list(HYPOTHESIS_DEFS),
        "required_keys": sorted(required),
        "allowed_refs": sorted(allowed_refs),
        "missing_items": MISSING_ITEMS,
    }
    message = (
        "你是河道水色异常联合会商助手。只使用下方锁定事实，为每个会商组补充备选"
        "解释的排查顺序。不得新增河段、候选或引用，不得把候选当成水质真值，"
        "不得下违法结论。只输出 JSON，格式："
        '{"hypotheses":[{"key":"...","status":"supported|contradicted|insufficient",'
        '"support_refs":[],"against_refs":[],"missing_refs":[],"note":"..."}]}。'
        "key 只能取 allowed_keys；refs 只能取 allowed_refs；missing_refs 只能取"
        " missing_items 的键并写成 missing:<key>。\n锁定事实："
        + json.dumps(facts, ensure_ascii=False, separators=(",", ":"))
    )
    timeout_s = max(3.0, float(os.getenv("POLICE_RIVER_AGENT_TIMEOUT_S", "30")))
    started = datetime.now(timezone.utc)
    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(agent_runtime.call_runtime, message, user, None,
                         draft["event_id"], None)
    try:
        result = future.result(timeout=timeout_s)
    except FutureTimeout:
        pool.shutdown(wait=False, cancel_futures=True)
        return None, {"reason": "timeout", "timeout_s": timeout_s}
    except Exception as exc:  # noqa: BLE001
        pool.shutdown(wait=False, cancel_futures=True)
        return None, {"reason": f"{type(exc).__name__}:{str(exc)[:160]}"}
    pool.shutdown(wait=False)
    latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    payload = _parse_agent_payload(result.answer)
    accepted, error = _validate_agent_hypotheses(payload, allowed_refs, required)
    meta = {
        "agent_run_id": result.run_id,
        "latency_ms": latency_ms or result.latency_ms,
        "tool_count": len(result.tool_trace or []),
        "contract": result.contract,
        "error": error or None,
    }
    if error and not accepted:
        return None, meta
    return accepted, meta


# --------------------------------------------------------------------- 草案
def _fingerprint(run_id: str, topology: dict | None, relation_state: str,
                 members: list[dict], mode: str) -> str:
    source = {
        "rule": RULE_VERSION,
        "run": run_id,
        "topology": topology["network_version"] if topology else None,
        "relation": relation_state,
        "mode": mode,
        "candidates": sorted(obs["candidate_id"] for obs in members),
    }
    text = json.dumps(source, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _event_id(fingerprint: str, captured_at: str | None) -> str:
    day = re.sub(r"[^0-9]", "", str(captured_at or ""))[:8] or "00000000"
    return f"RJE-{day}-{fingerprint[:8].upper()}"


def _make_draft(run_id: str, group: dict, topology: dict | None, mode: str,
                strict: bool, window: dict) -> dict:
    members: list[dict] = group["members"]
    reach_ids = sorted({obs["reach_id"] for obs in members if obs.get("reach_id")})
    chain = _reach_chain(topology, reach_ids)
    relation_state = group["relation_state"]
    fingerprint = _fingerprint(run_id, topology, relation_state, members, mode)
    captured = sorted({str(obs.get("captured_at")) for obs in members
                       if obs.get("captured_at")})
    scene_ids = sorted({str(obs.get("scene_id")) for obs in members
                        if obs.get("scene_id")})
    notes = list(group.get("notes") or [])
    if strict and topology and not topology["verified"] and relation_state != "topology_unverified":
        relation_state = "topology_unverified"
    if relation_state == "topology_unverified" and not any(
            "单河段" in str(note) for note in notes):
        notes.append("河段拓扑未人工核定，按方案只展示单河段，不跨段合并。")
    if topology and topology["verified"] and str(topology.get("barrier_status")) != "none":
        notes.append("闸口/障碍工况未全部核定，跨段关系保留待核项。")
    items, for_refs, against_refs, missing_refs = _build_hypotheses(
        members, chain, topology, relation_state)
    status = "Suggested"
    if relation_state in ("topology_unverified", "waiting_observation"):
        status = "Waiting"
    if missing_refs and relation_state in ("blocked_by_topology",):
        status = "Waiting"
    draft = {
        "event_id": _event_id(fingerprint, captured[0] if captured else None),
        "event_group_id": None,
        "run_id": run_id,
        "rule_version": RULE_VERSION,
        "topology_version": topology["network_version"] if topology else None,
        "topology_verified": bool(topology["verified"]) if topology else False,
        "topology_mode": topology_mode(),
        "relation_state": relation_state,
        "status": status,
        "version": 1,
        "scene_id": scene_ids[0] if scene_ids else None,
        "scene_ids": scene_ids,
        "captured_at": captured[0] if captured else None,
        "window": window,
        "members": [obs["candidate_id"] for obs in members],
        "member_observations": members,
        "reach_ids": reach_ids,
        "reach_chain": chain,
        "hypotheses": items,
        "for_refs": for_refs,
        "against_refs": against_refs,
        "missing_refs": missing_refs,
        "blocked_pairs": group.get("blocked_pairs") or [],
        "agent_run_id": None,
        "execution_source": "rule_template",
        "agent_latency_ms": None,
        "agent_error": None,
        "notes": notes,
        "fingerprint": fingerprint,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    draft["event_group_id"] = draft["event_id"]
    return draft


def _enrich_with_agent(draft: dict, topology: dict | None, user: dict,
                       use_agentarts: bool) -> dict:
    if not use_agentarts or len(draft.get("reach_ids") or []) < 2:
        return draft
    allowed = _refs_for(draft["member_observations"], draft["reach_ids"], topology)
    base_items = draft["hypotheses"]
    accepted, meta = _agentart_hypotheses(draft, base_items, allowed, user)
    draft["agent_run_id"] = meta.get("agent_run_id")
    draft["agent_latency_ms"] = meta.get("latency_ms")
    if accepted:
        by_key = {item["key"]: item for item in base_items}
        for item in accepted:
            by_key[item["key"]] = {**by_key[item["key"]], **item,
                                   "source": "agentarts"}
        merged = sorted(by_key.values(), key=lambda item: item.get("priority", 99))
        for index, item in enumerate(merged, start=1):
            item["priority"] = index
        draft["hypotheses"] = merged
        draft["for_refs"] = sorted({ref for item in merged
                                    for ref in item["support_refs"]})
        draft["against_refs"] = sorted({ref for item in merged
                                        for ref in item["against_refs"]})
        draft["missing_refs"] = sorted({ref for item in merged
                                        for ref in item["missing_refs"]})
        draft["execution_source"] = "agentarts_runtime"
        if meta.get("error"):
            draft["notes"].append("AgentArts 解释缺项：" + str(meta["error"]))
    else:
        draft["execution_source"] = "rule_fallback"
        draft["agent_error"] = meta.get("error") or meta.get("reason")
        draft["notes"].append("AgentArts 不可用或未通过引用校验，已回退规则会商单。")
    return draft


# --------------------------------------------------------------------- 存储
def _row_event(row: db.Row) -> dict:
    try:
        draft = json.loads(row["draft_json"] or "{}")
    except ValueError:
        draft = {}
    draft["status"] = row["status"]
    draft["relation_state"] = row["relation_state"] or draft.get("relation_state")
    draft["version"] = int(row["version"] or 1)
    draft["execution_source"] = row["execution_source"] or draft.get("execution_source")
    draft["agent_run_id"] = row["agent_run_id"] or draft.get("agent_run_id")
    return draft


def _persist(draft: dict) -> dict:
    with case_store.write_conn() as conn:
        row = conn.execute(
            "SELECT * FROM river_joint_events WHERE event_id=?",
            (draft["event_id"],)).fetchone()
        if row:
            return _row_event(row)
        try:
            conn.execute(
                "INSERT INTO river_joint_events(event_id, fingerprint, run_id, "
                "topology_version, rule_version, relation_state, status, version, "
                "draft_json, agent_run_id, execution_source, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (draft["event_id"], draft["fingerprint"], draft["run_id"],
                 draft.get("topology_version"), draft["rule_version"],
                 draft.get("relation_state"), draft["status"], int(draft["version"]),
                 json.dumps(draft, ensure_ascii=False), draft.get("agent_run_id"),
                 draft.get("execution_source"), draft["created_at"], draft["updated_at"]),
            )
            conn.execute(
                "INSERT INTO river_joint_event_versions(id, event_id, version, "
                "draft_json, reason, created_at) VALUES(?,?,?,?,?,?)",
                ("RJV-" + uuid.uuid4().hex[:10].upper(), draft["event_id"],
                 int(draft["version"]), json.dumps(draft, ensure_ascii=False),
                 "generated", draft["created_at"]),
            )
        except db.IntegrityError:
            row = conn.execute(
                "SELECT * FROM river_joint_events WHERE fingerprint=?",
                (draft["fingerprint"],)).fetchone()
            if row:
                return _row_event(row)
            raise
    return draft


def _reviews(event_id: str) -> list[dict]:
    with case_store.read_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM river_joint_reviews WHERE event_id=? "
            "ORDER BY created_at, id", (event_id,)).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        try:
            item["edit_items"] = json.loads(item.pop("edit_items_json") or "{}")
        except ValueError:
            item["edit_items"] = {}
        item["group_id"] = item.get("event_id")
        out.append(item)
    return out


def _versions(event_id: str) -> list[dict]:
    with case_store.read_conn() as conn:
        rows = conn.execute(
            "SELECT version, reason, created_at FROM river_joint_event_versions "
            "WHERE event_id=? ORDER BY version", (event_id,)).fetchall()
    return [dict(row) for row in rows]


def get_event(event_id: str) -> dict:
    with case_store.read_conn() as conn:
        row = conn.execute(
            "SELECT * FROM river_joint_events WHERE event_id=?",
            (event_id,)).fetchone()
    if not row:
        raise LookupError(f"会商单不存在：{event_id}")
    draft = _row_event(row)
    topology = load_topology(network_version=draft.get("topology_version")) \
        if draft.get("topology_version") else None
    return {
        "status": "ok",
        "event": draft,
        "reviews": _reviews(event_id),
        "versions": _versions(event_id),
        "topology": topology_summary(topology),
        "topology_reaches": topology_reaches_payload(topology, draft.get("reach_ids")),
        "note": ("会商单是基于锁定候选与拓扑的草案；候选子类不是水质真值，"
                 "结论须人工确认。"),
    }


def list_events(limit: int = 50, run_id: str | None = None) -> dict:
    limit = max(1, min(int(limit or 50), 200))
    sql = "SELECT * FROM river_joint_events"
    args: list[Any] = []
    if run_id:
        sql += " WHERE run_id=?"
        args.append(run_id)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    with case_store.read_conn() as conn:
        rows = conn.execute(sql, args).fetchall()
    items = []
    for row in rows:
        draft = _row_event(row)
        items.append({key: draft.get(key) for key in (
            "event_id", "run_id", "scene_id", "captured_at", "relation_state",
            "status", "version", "members", "reach_ids", "topology_version",
            "execution_source", "created_at", "updated_at")} | {
            "member_count": len(draft.get("members") or []),
            "missing_count": len(draft.get("missing_refs") or []),
        })
    return {"status": "ok", "count": len(items), "items": items}


# --------------------------------------------------------------------- 生成
def build_joint_events(run_id: str | None = None,
                       targets: Iterable[str] = TARGETS,
                       mode: str = "same_scene",
                       min_gap_days: int = 5,
                       max_gap_days: int = 21,
                       candidate_ids: Iterable[str] | None = None,
                       network_version: str | None = None,
                       use_agentarts: bool = True,
                       actor: dict | None = None) -> dict:
    if mode not in ("same_scene", "multi_window"):
        raise ValueError("mode 只能是 same_scene 或 multi_window")
    targets = tuple(str(t) for t in targets) or TARGETS
    unknown = [t for t in targets if t not in ("water_anomaly", "sand", "encroach")]
    if unknown:
        raise ValueError("targets 只能包含 water_anomaly/sand/encroach")
    directory = _latest_run(run_id)
    topology = load_topology(network_version=network_version)
    observations = _load_observations(directory, targets, topology)
    wanted = {str(x) for x in (candidate_ids or [])}
    if wanted:
        observations = [obs for obs in observations if obs["candidate_id"] in wanted]
    if not observations:
        return {
            "status": "no_data",
            "run_id": directory.name,
            "topology": topology_summary(topology),
            "groups": [],
            "note": "该运行没有符合条件的候选；不补造会商单。",
        }
    strict = topology_mode() == "strict"
    if mode == "same_scene":
        groups, blocked, _ = _same_scene_groups(observations, topology, strict)
        window = {"mode": mode, "same_scene": True}
    else:
        groups = _multi_window_groups(observations, topology,
                                      max(1, int(min_gap_days)),
                                      max(7, int(max_gap_days)), strict)
        blocked = []
        window = {"mode": mode, "min_gap_days": max(1, int(min_gap_days)),
                  "max_gap_days": max(7, int(max_gap_days))}
    drafts = []
    for group in groups:
        draft = _make_draft(directory.name, group, topology, mode, strict, window)
        draft = _enrich_with_agent(draft, topology, actor or {}, use_agentarts)
        drafts.append(_persist(draft))
    source_counts: dict[str, int] = {}
    for draft in drafts:
        source = str(draft.get("execution_source"))
        source_counts[source] = source_counts.get(source, 0) + 1
    notes = []
    if topology and not topology["verified"]:
        if strict:
            notes.append("河段拓扑为草案，尚未人工核定；严格模式只出单河段会商单。")
        else:
            notes.append("河段拓扑为草案；演示模式仅生成临时跨段建议，"
                         "会商单保持待核，不能当作已核定关系。")
    if blocked:
        notes.append(f"{len(blocked)} 条相邻关系被拓扑门阻断（闸口/支流/未知流向）。")
    if mode == "multi_window" and all(
            draft["relation_state"] == "waiting_observation" for draft in drafts):
        notes.append("没有第二个独立观测窗口，暂停多期效果验收。")
    agent_attempted = use_agentarts and any(
        len(draft.get("reach_ids") or []) > 1 for draft in drafts)
    if agent_attempted and not any(
            draft["execution_source"] == "agentarts_runtime" for draft in drafts):
        notes.append("本次未取得可通过引用校验的 AgentArts 解释；已回退规则会商单。")
    return {
        "status": "ok",
        "run_id": directory.name,
        "topology": topology_summary(topology),
        "window": window,
        "groups": drafts,
        "counts": {
            "groups": len(drafts),
            "members": sum(len(draft["members"]) for draft in drafts),
            "multi_reach": sum(1 for draft in drafts if len(draft["reach_ids"]) > 1),
            "waiting": sum(1 for draft in drafts if draft["status"] == "Waiting"),
            "execution_sources": source_counts,
        },
        "blocked_pairs": blocked,
        "notes": notes,
        "note": ("会商单草案只用于人工会商；成员通过 GIS 拓扑与时间门，"
                 "候选子类不是水质真值。"),
    }


# --------------------------------------------------------------------- 人工
def _snapshot_version(conn: db.Connection, event_id: str, version: int,
                      draft: dict, reason: str) -> None:
    exists = conn.execute(
        "SELECT 1 FROM river_joint_event_versions WHERE event_id=? AND version=?",
        (event_id, version)).fetchone()
    if exists:
        return
    conn.execute(
        "INSERT INTO river_joint_event_versions(id, event_id, version, draft_json, "
        "reason, created_at) VALUES(?,?,?,?,?,?)",
        ("RJV-" + uuid.uuid4().hex[:10].upper(), event_id, int(version),
         json.dumps(draft, ensure_ascii=False), reason, now_iso()))


def _apply_edit(draft: dict, edit_items: dict, actor: dict) -> dict:
    add = [str(x) for x in (edit_items.get("members_add") or [])]
    remove = [str(x) for x in (edit_items.get("members_remove") or [])]
    current = {obs["candidate_id"]: obs for obs in draft["member_observations"]}
    if not add and not remove:
        raise ValueError("edit 至少需要 members_add 或 members_remove")
    for cid in remove:
        if cid not in current:
            raise ValueError(f"待移除成员不在本组：{cid}")
        del current[cid]
    if add:
        directory = _latest_run(draft["run_id"])
        topology = load_topology(network_version=draft.get("topology_version"))
        observations = {obs["candidate_id"]: obs
                        for obs in _load_observations(directory, TARGETS, topology)}
        for cid in add:
            if cid in current:
                continue
            observation = observations.get(cid)
            if observation is None:
                raise ValueError(f"待加入候选不在本运行：{cid}")
            current[cid] = observation
    if not current:
        raise ValueError("编辑后成员为空；如需拆组请用 split")
    members = list(current.values())
    reach_ids = sorted({obs["reach_id"] for obs in members if obs.get("reach_id")})
    topology = load_topology(network_version=draft.get("topology_version"))
    chain = _reach_chain(topology, reach_ids)
    draft["members"] = [obs["candidate_id"] for obs in members]
    draft["member_observations"] = members
    draft["reach_ids"] = reach_ids
    draft["reach_chain"] = chain
    relation = draft["relation_state"]
    if len(reach_ids) <= 1:
        relation = "single_reach"
    elif relation not in ("persistence_suspected",):
        # 人工加成员可能跨出原拓扑连通块；保留人工覆盖标记，避免冒充 GIS 关系。
        relation = "manual_override"
    draft["relation_state"] = relation
    items, for_refs, against_refs, missing_refs = _build_hypotheses(
        members, chain, topology, relation)
    draft["hypotheses"] = items
    draft["for_refs"] = for_refs
    draft["against_refs"] = against_refs
    draft["missing_refs"] = missing_refs
    draft["execution_source"] = "manual_edit"
    draft["notes"].append(
        f"{actor.get('display_name') or actor.get('username') or '人工'} 调整成员："
        f"加 {len(add)}、减 {len(remove)}")
    return draft


def record_review(actor: dict, event_id: str, decision: str,
                  edit_items: dict | None = None, reason: str | None = None,
                  elapsed_seconds: float | None = None,
                  idempotency_key: str | None = None) -> dict:
    if decision not in DECISIONS:
        raise ValueError("decision 只能是 accept/edit/split/wait")
    if actor.get("role") not in REVIEW_ROLES:
        raise PermissionError("仅管理员、指挥员、审核员可确认会商单")
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("研判必须填写理由")
    key = (idempotency_key or "").strip()[:120] or None
    with case_store.write_conn() as conn:
        row = conn.execute(
            "SELECT * FROM river_joint_events WHERE event_id=?",
            (event_id,)).fetchone()
        if not row:
            raise LookupError(f"会商单不存在：{event_id}")
        if key:
            existing = conn.execute(
                "SELECT * FROM river_joint_reviews WHERE event_id=? AND idempotency_key=?",
                (event_id, key)).fetchone()
            if existing:
                item = dict(existing)
                item["edit_items"] = json.loads(item.get("edit_items_json") or "{}")
                item["idempotent"] = True
                return {"status": "ok", "review": item,
                        "event": _row_event(row),
                        "note": "幂等键命中，返回既有研判记录。"}
        draft = _row_event(row)
        if (decision == "accept" and len(draft.get("reach_ids") or []) > 1
                and not draft.get("topology_verified")):
            raise ValueError("拓扑未人工核定，不能确认跨段会商；先核定拓扑或拆组")
        old_version = int(draft.get("version") or 1)
        edit_items = edit_items or {}
        snapshot_reason = decision
        if decision == "accept":
            draft["status"] = "Confirmed"
        elif decision == "wait":
            draft["status"] = "Waiting"
        elif decision == "edit":
            _snapshot_version(conn, event_id, old_version, draft, snapshot_reason)
            draft = _apply_edit(draft, edit_items, actor)
            draft["version"] = old_version + 1
            draft["status"] = "Revised"
        elif decision == "split":
            groups = edit_items.get("split_groups")
            if not isinstance(groups, list) or len(groups) < 2:
                raise ValueError("split 需要至少两个 split_groups 子组")
            flat = [str(cid) for group in groups for cid in (group or [])]
            if sorted(flat) != sorted(draft["members"]) or len(set(flat)) != len(flat):
                raise ValueError("split_groups 必须是不重不漏的成员划分")
            _snapshot_version(conn, event_id, old_version, draft, snapshot_reason)
            draft["split_groups"] = [[str(cid) for cid in group] for group in groups]
            draft["version"] = old_version + 1
            draft["status"] = "Separate"
        draft["updated_at"] = now_iso()
        draft["last_review"] = {
            "decision": decision, "reason": reason,
            "reviewer": actor.get("display_name") or actor.get("username"),
            "reviewed_at": draft["updated_at"],
        }
        review_id = "RJR-" + uuid.uuid4().hex[:10].upper()
        conn.execute(
            "INSERT INTO river_joint_reviews(id, event_id, version, decision, "
            "edit_items_json, reason, reviewer_id, reviewer_name, elapsed_seconds, "
            "idempotency_key, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (review_id, event_id, int(draft["version"]), decision,
             json.dumps(edit_items, ensure_ascii=False), reason[:2000] or None,
             actor.get("id"), actor.get("display_name") or actor.get("username"),
             float(elapsed_seconds) if elapsed_seconds is not None else None,
             key, draft["updated_at"]),
        )
        conn.execute(
            "UPDATE river_joint_events SET relation_state=?, status=?, version=?, "
            "draft_json=?, updated_at=? WHERE event_id=?",
            (draft.get("relation_state"), draft["status"], int(draft["version"]),
             json.dumps(draft, ensure_ascii=False), draft["updated_at"], event_id),
        )
        if decision in ("edit", "split"):
            _snapshot_version(conn, event_id, int(draft["version"]), draft,
                              f"{decision}:current")
        case_store.audit(conn, actor, "review_river_joint_event", "river_joint_event",
                         event_id, {"review_id": review_id, "decision": decision,
                                    "version": draft["version"]})
        review_row = conn.execute(
            "SELECT * FROM river_joint_reviews WHERE id=?", (review_id,)).fetchone()
    review = dict(review_row)
    review["edit_items"] = edit_items
    review["group_id"] = event_id
    return {"status": "ok", "review": review, "event": get_event(event_id)["event"],
            "note": "人工结论已追加版本；历史记录保留。"}