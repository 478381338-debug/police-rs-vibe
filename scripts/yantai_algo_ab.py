"""新旧算法同集 A/B：事件集、几何、标注点召回/误报与时间口径对比。

用法：
  python scripts/yantai_algo_ab.py --old yt-nrt-20261209-102500-openw \
      --new yt-nrt-20261210-003000-openw --out docs/算法A-B对比-20261210.json

`--old/--new` 既可是 `data/yantai_releases/<run_id>`，也可是任意含
`events_snapshot.json`（或 `quarry_events_*.geojson`）的目录。
标注点默认使用 `data/yantai_samples/field_verification_30_20261209.csv`；
命中判据为点到事件面距离 <= --radius-m。
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from statistics import median

import pyproj
from shapely.geometry import Point, shape
from shapely.ops import transform as shp_transform

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PROJ = pyproj.Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)


def _load_events(path: Path) -> tuple[list[dict], dict]:
    path = Path(path)
    if not path.is_absolute():
        path = ROOT / path
    candidates = [path / "events_snapshot.json",
                  path / "candidates.geojson",
                  path / "quarry_events_mining_belt.geojson"]
    for item in candidates:
        if not item.is_file():
            continue
        doc = json.loads(item.read_text(encoding="utf-8"))
        if item.name == "events_snapshot.json":
            events = []
            for event in doc.get("items") or []:
                events.append({"properties": {**event, "id": event.get("id")},
                               "geometry": event.get("geometry")})
            return events, doc
        return doc.get("features") or [], doc
    # 目录里只有一个 quarry_events_*.geojson 时兜底
    for item in sorted(path.glob("quarry_events_*.geojson")):
        doc = json.loads(item.read_text(encoding="utf-8"))
        return doc.get("features") or [], doc
    raise FileNotFoundError(f"{path} 下没有事件文件")


def _utm_geom(feature: dict):
    geometry = feature.get("geometry")
    if not geometry:
        return None
    return shp_transform(PROJ.transform, shape(geometry))


def _manifest(path: Path) -> dict:
    path = Path(path)
    if not path.is_absolute():
        path = ROOT / path
    candidate = path / "manifest.json"
    if candidate.is_file():
        return json.loads(candidate.read_text(encoding="utf-8"))
    return {}


def _stats(features: list[dict]) -> dict:
    areas = [float((f.get("properties") or {}).get("area_ha") or
                   (f.get("properties") or {}).get("area_px_ha") or 0)
             for f in features]
    tiers: dict[str, int] = {}
    prios: dict[str, int] = {}
    for feature in features:
        props = feature.get("properties") or {}
        tiers[str(props.get("evidence_tier"))] = \
            tiers.get(str(props.get("evidence_tier")), 0) + 1
        prios[str(props.get("priority"))] = prios.get(str(props.get("priority")), 0) + 1
    return {
        "count": len(features),
        "area_ha_total": round(sum(areas), 3),
        # B7：标准中位数；旧实现取 sorted[n//2]，偶数样本会偏向较大值。
        "area_ha_median": round(float(median(areas)), 3) if areas else 0.0,
        "tiers": tiers,
        "priorities": prios,
        "metric_scope": "event_area_summary",
    }


def _bipartite_match(points: list[tuple[str, "Point"]], geoms: list,
                     radius_m: float) -> list[tuple[int, int, float]]:
    """最大基数点-事件一对一无重复匹配；并列固定按距离、ID 排序。

    返回 (point_index, event_index, distance) 列表。只有在 radius_m 内的
    点-面配对才是可行边；Kuhn 增广保证匹配数最大，边按距离升序尝试，
    使同等基数下优先近邻、结果与输入次序无关。
    """
    n, m = len(points), len(geoms)
    if not n or not m:
        return []
    dist = [[float("inf")] * m for _ in range(n)]
    for i, (_pid, point) in enumerate(points):
        for j, geom in enumerate(geoms):
            if geom is None or getattr(geom, "is_empty", True):
                continue
            dist[i][j] = float(geom.distance(point))
    order = [
        sorted(range(m), key=lambda j: (dist[i][j], j))
        for i in range(n)
    ]
    point_order = sorted(range(n), key=lambda i: (order[i] and dist[i][order[i][0]],
                                                  points[i][0]))
    match_event = [-1] * m

    def augment(i: int, seen: list[bool]) -> bool:
        for j in order[i]:
            if dist[i][j] > radius_m:
                break
            if seen[j]:
                continue
            seen[j] = True
            if match_event[j] == -1 or augment(match_event[j], seen):
                match_event[j] = i
                return True
        return False

    for i in point_order:
        augment(i, [False] * m)
    pairs = [(i, j, dist[i][j]) for j, i in enumerate(match_event) if i >= 0]
    pairs.sort(key=lambda item: (points[item[0]][0], item[1]))
    return pairs


def _label_check(features: list[dict], labels: Path, radius_m: float) -> dict:
    geoms = [g for g in (_utm_geom(f) for f in features) if g is not None]
    rows = list(csv.DictReader(labels.open(encoding="utf-8-sig")))
    result = {"positives": 0, "pos_hit": 0, "negatives": 0, "neg_hit": 0,
              "missed": [], "false_alarms": [],
              "reference_rows": len(rows), "invalid_rows": 0,
              "unlabeled_rows": 0, "unknown_kind_rows": 0,
              "unique_positive_points": 0, "supported_polygons": 0,
              "event_match": {"matched_points": 0, "matched_events": 0,
                              "pairs": []},
              "metric_scope": "reference_points_within_radius",
              "version": "label-check-v2",
              "radius_m": radius_m}
    positives: list[tuple[str, "Point"]] = []
    negatives: list[tuple[str, "Point"]] = []
    for row in rows:
        kind = str(row.get("kind") or "").strip()
        try:
            point = shp_transform(
                PROJ.transform,
                Point(float(row["lon"]), float(row["lat"])))
        except (KeyError, TypeError, ValueError):
            result["invalid_rows"] += 1
            continue
        if kind == "verified_positive":
            positives.append((str(row.get("point_id") or len(positives)), point))
        elif kind == "hard_negative":
            negatives.append((str(row.get("point_id") or len(negatives)), point))
        elif not kind:
            result["unlabeled_rows"] += 1
        else:
            result["unknown_kind_rows"] += 1
    unique: dict[str, tuple[str, "Point"]] = {}
    for pid, point in positives:
        unique.setdefault(f"{point.x:.3f}_{point.y:.3f}", (pid, point))
    result["positives"] = len(positives)
    result["unique_positive_points"] = len(unique)
    result["negatives"] = len(negatives)
    # 参考行命中：逐行最近面距离；未标注行不当作阴性。
    for pid, point in positives:
        dist = min((g.distance(point) for g in geoms), default=float("inf"))
        if dist <= radius_m:
            result["pos_hit"] += 1
        else:
            result["missed"].append({"point_id": pid, "dist_m": round(dist, 1)})
    for pid, point in negatives:
        dist = min((g.distance(point) for g in geoms), default=float("inf"))
        if dist <= radius_m:
            result["neg_hit"] += 1
            result["false_alarms"].append({"point_id": pid})
    # 被支持图斑：与任一去重正点距离 <= 半径的面数。
    unique_list = list(unique.values())
    result["supported_polygons"] = sum(
        1 for g in geoms
        if any(g.distance(point) <= radius_m for _, point in unique_list))
    # 一对一事件匹配：同一事件只记一次，避免一个面覆盖多个参考点重复计分。
    pairs = _bipartite_match(unique_list, geoms, radius_m)
    matched_events = {j for _i, j, _d in pairs}
    result["event_match"] = {
        "matched_points": len(pairs),
        "matched_events": len(matched_events),
        "pairs": [{"point_id": unique_list[i][0], "event_index": j,
                   "dist_m": round(d, 1)} for i, j, d in pairs],
    }
    result["recall"] = round(result["pos_hit"] / result["positives"], 4) \
        if result["positives"] else None
    result["false_alarm_rate"] = round(result["neg_hit"] / result["negatives"], 4) \
        if result["negatives"] else None
    return result


def _overlap(old: list[dict], new: list[dict]) -> list[dict]:
    rows = []
    old_geoms = [_utm_geom(f) for f in old]
    new_geoms = [_utm_geom(f) for f in new]
    for index, geom in enumerate(old_geoms):
        if geom is None or geom.is_empty:
            continue
        best = {"old_index": index, "iou": 0.0, "cover": 0.0, "new_index": None,
                "dist_m": None}
        for j, other in enumerate(new_geoms):
            if other is None or other.is_empty:
                continue
            inter = geom.intersection(other).area
            union = geom.union(other).area
            iou = inter / union if union else 0.0
            cover = inter / geom.area if geom.area else 0.0
            dist = geom.centroid.distance(other.centroid)
            key = (iou, cover, -dist)
            if best["new_index"] is None or key > (
                    best["iou"], best["cover"], -(best["dist_m"] or 0)):
                best = {"old_index": index,
                        "old_id": (old[index].get("properties") or {}).get("event_id")
                        or (old[index].get("properties") or {}).get("id"),
                        "new_index": j,
                        "new_id": (new[j].get("properties") or {}).get("event_id")
                        or (new[j].get("properties") or {}).get("id"),
                        "iou": round(iou, 3), "cover": round(cover, 3),
                        "dist_m": round(dist, 1)}
        rows.append(best)
    return rows


def run(old_path: Path, new_path: Path, labels: Path, radius_m: float) -> dict:
    old_events, _ = _load_events(old_path)
    new_events, _ = _load_events(new_path)
    old_manifest = _manifest(old_path)
    new_manifest = _manifest(new_path)
    ranks = [float((f.get("properties") or {}).get("rank_score_continuous") or -1)
             for f in new_events]
    return {
        "old": {"path": str(old_path), "manifest": {
            k: old_manifest.get(k) for k in (
                "run_id", "trigger", "slot", "source_as_of", "observed_through",
                "latest_evidence_date", "published_at", "model_version")},
            "stats": _stats(old_events),
            "labels": _label_check(old_events, labels, radius_m)},
        "new": {"path": str(new_path), "manifest": {
            k: new_manifest.get(k) for k in (
                "run_id", "trigger", "slot", "source_as_of", "observed_through",
                "latest_evidence_date", "published_at", "model_version")},
            "stats": _stats(new_events),
            "labels": _label_check(new_events, labels, radius_m),
            "rank_monotonic": all(a >= b for a, b in zip(ranks, ranks[1:])),
            "rank_scores": ranks},
        "overlap": _overlap(old_events, new_events),
        "radius_m": radius_m,
        "labels_file": str(labels),
        "metric_scope": {
            "level": "reference_point_within_radius",
            "note": ("标注点半径命中只衡量“附近是否有事件”，不等于全域精确率/召回率；"
                     "无完整真值时不能计算全域指标。"),
            "version": "ab-metrics-v2",
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="烟台新旧算法 A/B 对比")
    parser.add_argument("--old", required=True)
    parser.add_argument("--new", required=True)
    parser.add_argument("--labels", type=Path,
                        default=ROOT / "data" / "yantai_samples" /
                        "field_verification_30_20261209.csv")
    parser.add_argument("--radius-m", type=float, default=100.0)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    report = run(Path(args.old), Path(args.new), args.labels, args.radius_m)
    text = json.dumps(report, ensure_ascii=False, indent=1)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())