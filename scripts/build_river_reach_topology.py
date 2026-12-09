"""把静态河段中心线切成可会商的河段拓扑草案。

方案 4 要求「经人工核定的河网流向、支流汇入口和闸口」。本脚本只做
可复核的机器初稿：按固定步长切段、按流向排列、按 400 m 吸附候选，
并把待人工确认的项目全部写成 pending，绝不冒充已核定。

用法：
    python scripts/build_river_reach_topology.py \
        --river R-大沽夹河 --step-km 4 \
        --run data/yantai_river/nrt_latest \
        --out data/yantai_river/topology/dagujiahe_osm_draft_20261209.json
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
STATIC_RIVERS = ROOT / "data" / "yantai_rs" / "rivers_static.json"
DEFAULT_OUT = ROOT / "data" / "yantai_river" / "topology" / "dagujiahe_osm_draft_20261209.json"
EARTH_R = 6371000.0


def _meters_between(a: tuple[float, float], b: tuple[float, float]) -> float:
    """球面距离（米）；输入为 (lat, lon)。"""
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    h = (math.sin(dlat / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2)
    return 2 * EARTH_R * math.asin(min(1.0, math.sqrt(h)))


def _local_xy(point: tuple[float, float], origin: tuple[float, float]) -> tuple[float, float]:
    """以 origin 为原点的等距投影（米）；point/origin 为 (lat, lon)。"""
    lat0 = math.radians(origin[0])
    kx = 111320.0 * math.cos(lat0)
    ky = 110540.0
    return ((point[1] - origin[1]) * kx, (point[0] - origin[0]) * ky)


def point_to_polyline_m(point: tuple[float, float],
                        line: list[tuple[float, float]]) -> float:
    """点到折线的最短距离（米）；point/line 均为 (lat, lon)。"""
    if not line:
        return float("inf")
    px, py = 0.0, 0.0
    best = float("inf")
    for index in range(len(line) - 1):
        ax, ay = _local_xy(line[index], point)
        bx, by = _local_xy(line[index + 1], point)
        dx, dy = bx - ax, by - ay
        denom = dx * dx + dy * dy
        if denom <= 1e-9:
            best = min(best, math.hypot(ax - px, ay - py))
            continue
        t = max(0.0, min(1.0, -(ax * dx + ay * dy) / denom))
        qx, qy = ax + t * dx, ay + t * dy
        best = min(best, math.hypot(qx - px, qy - py))
    return best


def _split_line(coords: list[tuple[float, float]],
                step_km: float) -> list[list[tuple[float, float]]]:
    """按累计里程切段；相邻段共享切点，保留原折线弯曲。"""
    if len(coords) < 2:
        raise ValueError("中心线至少需要 2 个点")
    target = max(0.2, float(step_km)) * 1000.0
    cuts: list[list[tuple[float, float]]] = []
    current = [coords[0]]
    walked = 0.0
    for index in range(len(coords) - 1):
        start, end = coords[index], coords[index + 1]
        segment = _meters_between(start, end)
        if segment <= 1e-6:
            current.append(end)
            continue
        remaining = target - walked
        while segment >= remaining > 1e-6:
            ratio = remaining / segment
            cut = (start[0] + (end[0] - start[0]) * ratio,
                   start[1] + (end[1] - start[1]) * ratio)
            current.append(cut)
            cuts.append(current)
            current = [cut]
            start = cut
            segment = _meters_between(start, end)
            walked = 0.0
            remaining = target
        current.append(end)
        walked += segment
    if len(current) >= 2:
        cuts.append(current)
    return cuts


def _reach_code(item: dict, river_id: str) -> str:
    aois = [str(x) for x in (item.get("aois") or []) if str(x).strip()]
    if aois:
        return aois[0].upper()
    mapped = {"R-大沽夹河": "DAGUJIAHE", "R-五龙河": "WULONGHE", "R-界河": "JIEHE"}
    if str(item.get("id")) in mapped:
        return mapped[str(item.get("id"))]
    code = "".join(ch for ch in river_id.upper() if ch.isascii() and ch.isalnum())
    return code or "RIVER"


def _reach_id(code: str, order: int) -> str:
    return f"{code}-R{order:02d}"


def _load_static(river_id: str) -> dict:
    payload = json.loads(STATIC_RIVERS.read_text(encoding="utf-8"))
    for item in payload.get("items") or []:
        if str(item.get("id")) == river_id or str(item.get("name")) == river_id:
            coords = [(float(p[0]), float(p[1])) for p in (item.get("coords") or [])
                      if len(p) >= 2]
            if len(coords) < 2:
                raise ValueError(f"河段 {river_id} 没有有效中心线")
            return {**item, "coords": coords}
    raise SystemExit(f"rivers_static.json 中没有找到 {river_id}")


def _load_candidates(run_dir: Path, targets: list[str]) -> list[dict]:
    # 合并文件 priory：存在时不再读分通道文件，避免同一图斑重复计数。
    for name in ("candidates_river.geojson", "candidates_water_anomaly.geojson"):
        path = run_dir / name
        if not path.is_file():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        return [f for f in (payload.get("features") or [])
                if (f.get("properties") or {}).get("target") in targets]
    return []


def build(river_id: str, step_km: float, run_dir: Path | None,
          snap_m: float, network_version: str) -> dict:
    item = _load_static(river_id)
    coords_latlon = item["coords"]
    pieces = _split_line(coords_latlon, step_km)
    if len(pieces) > 1:
        tail = sum(_meters_between(pieces[-1][i], pieces[-1][i + 1])
                   for i in range(len(pieces[-1]) - 1))
        if tail < max(200.0, float(step_km) * 1000.0 * 0.2):
            pieces[-2].extend(pieces[-1][1:])
            pieces.pop()
    code = _reach_code(item, river_id)
    reaches: list[dict] = []
    for index, piece in enumerate(pieces, start=1):
        reach_id = _reach_id(code, index)
        length_km = sum(_meters_between(piece[i], piece[i + 1])
                        for i in range(len(piece) - 1)) / 1000.0
        reaches.append({
            "reach_id": reach_id,
            "name": f"{item.get('name') or river_id} R{index:02d}",
            "order": index,
            "river_id": item.get("id"),
            "river_name": item.get("name"),
            "network_version": network_version,
            "flow_state": "downstream",
            "adjacent_ids": [],
            "upstream_ids": [],
            "downstream_ids": [],
            "barrier_ids": [],
            "barrier_status": "unknown",
            "confidence": "osm_centerline",
            "near_confluence": False,
            "confluence_note": "支流汇入口未核定",
            "geometry": {
                "type": "LineString",
                "coordinates": [[round(lon, 6), round(lat, 6)] for lat, lon in piece],
            },
            "length_km": round(length_km, 3),
        })
    for index, reach in enumerate(reaches):
        if index:
            prev_id = reaches[index - 1]["reach_id"]
            reach["upstream_ids"] = [prev_id]
            reach["adjacent_ids"].append(prev_id)
        if index + 1 < len(reaches):
            next_id = reaches[index + 1]["reach_id"]
            reach["downstream_ids"] = [next_id]
            reach["adjacent_ids"].append(next_id)

    assignments: dict[str, dict] = {}
    unassigned: list[str] = []
    if run_dir:
        candidates = _load_candidates(run_dir, ["water_anomaly"])
        for feature in candidates:
            props = feature.get("properties") or {}
            center = props.get("center_lonlat")
            if not (isinstance(center, (list, tuple)) and len(center) == 2):
                unassigned.append(str(props.get("id")))
                continue
            point = (float(center[1]), float(center[0]))  # lat, lon
            best: tuple[float, dict] | None = None
            for reach in reaches:
                line = [(float(lat), float(lon))
                        for lon, lat in reach["geometry"]["coordinates"]]
                distance = point_to_polyline_m(point, line)
                if best is None or distance < best[0]:
                    best = (distance, reach)
            if best is None or best[0] > snap_m:
                unassigned.append(str(props.get("id")))
                continue
            assignments[str(props.get("id"))] = {
                "reach_id": best[1]["reach_id"],
                "snap_m": round(best[0], 1),
                "observed_at": props.get("observed_at"),
                "subtype": props.get("subtype"),
                "valid_ratio": (props.get("observation") or {}).get("valid_ratio")
                               if isinstance(props.get("observation"), dict)
                               else props.get("valid_frac"),
            }

    payload = {
        "network_version": network_version,
        "river_id": item.get("id"),
        "river_name": item.get("name"),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "file": str(STATIC_RIVERS.relative_to(ROOT)),
            "note": item.get("note"),
            "osm_way_ids": item.get("osm_way_ids") or [],
            "snap_m": snap_m,
            "step_km": step_km,
        },
        "verification": {
            "status": "draft",
            "required_by": "方案4 第1–2日：GIS 成员人工核定流向、闸口、支流与分段",
            "verified_by": None,
            "verified_at": None,
            "checklist": {
                "flow_direction": "pending",
                "barriers_and_gates": "pending",
                "tributaries": "pending",
                "reach_split": "pending",
                "candidate_assignment": "pending",
            },
            "note": ("机器初稿仅供人工核定；未核定时后端只出单河段会商单，"
                     "不跨段合并。"),
        },
        "flow": {
            "state": "downstream",
            "source": "osm way order（索引 0 为上游，末点为下游）",
            "verified": False,
        },
        "barrier_status": "unknown",
        "reaches": reaches,
        "candidate_assignments": assignments,
        "unassigned_candidates": unassigned,
        "stats": {
            "reach_count": len(reaches),
            "assigned": len(assignments),
            "unassigned": len(unassigned),
        },
    }
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="生成河段拓扑草案")
    parser.add_argument("--river", default="R-大沽夹河")
    parser.add_argument("--step-km", type=float, default=4.0)
    parser.add_argument("--snap-m", type=float, default=400.0)
    parser.add_argument("--run", type=Path,
                        default=ROOT / "data" / "yantai_river" / "nrt_latest")
    parser.add_argument("--network-version", default="dagujiahe-osm-draft-20261209")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    run_dir = args.run if args.run and args.run.is_dir() else None
    payload = build(args.river, args.step_km, run_dir, args.snap_m,
                    args.network_version)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                        encoding="utf-8")
    stats = payload["stats"]
    print(f"{args.out} reaches={stats['reach_count']} "
          f"assigned={stats['assigned']} unassigned={stats['unassigned']}")


if __name__ == "__main__":
    main()