"""把已核验陆地标注迁移到方案二 D1 滚动短窗候选（空间匹配，不改原表）。

匹配顺序：
  1) event_id 已是新批次 ID → matched_new；
  2) 有经纬度（labeling_queue_60.geojson）→ 点落面（多面取最小面积）；
     落空则取 300 m 内最近面 → nearest_within_300m；否则 unmatched；
  3) 仅有旧稳定 ID（方案一 A3.4 批次）→ 用旧几何与新候选做重叠：
     旧面被新面覆盖 >=50% 取覆盖最大者 → overlap_migrated；
     否则 unmatched。

默认只写报告与建议表，不覆盖 `verified_labels.csv`；`--apply` 时先备份。
"""
from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SAMPLES = ROOT / "data" / "yantai_samples"
QUEUE = SAMPLES / "labeling_queue_60.geojson"
LABELS = SAMPLES / "verified_labels.csv"
NEW_DIR = ROOT / "outputs" / "方案二_D1验收_20261207" / "candidates"
STABLE_DIR = ROOT / "outputs" / "方案一_陆地验证_20261206"
OUT = ROOT / "outputs" / "方案二_外部依赖执行_20261207"
NEAR_M = 300.0


def _load_features(directory: Path) -> list[dict]:
    out: list[dict] = []
    for path in sorted(directory.glob("candidates_land_*.geojson")):
        if any(tag in path.name for tag in ("before_degrade", "marked", "proposed")):
            continue
        out.extend(json.loads(path.read_text(encoding="utf-8-sig")).get("features") or [])
    return out


def _utm_transform():
    from pyproj import Transformer

    return Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="陆地标注 → D1 滚动批次空间迁移")
    parser.add_argument("--labels", type=Path, default=LABELS)
    parser.add_argument("--queue", type=Path, default=QUEUE)
    parser.add_argument("--new-dir", type=Path, default=NEW_DIR)
    parser.add_argument("--stable-dir", type=Path, default=STABLE_DIR)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    from shapely.geometry import Point, shape

    rows = list(csv.DictReader(args.labels.open(encoding="utf-8-sig")))
    queue = {f["properties"]["event_id"]: f
             for f in json.loads(args.queue.read_text(encoding="utf-8"))["features"]}
    new_features = _load_features(args.new_dir)
    new_items = []
    for feature in new_features:
        geom = shape(feature["geometry"])
        new_items.append({
            "id": feature["properties"]["id"],
            "props": feature["properties"],
            "geom": geom,
            "area": geom.area,
        })
    stable_items = []
    if args.stable_dir.is_dir():
        for feature in _load_features(args.stable_dir):
            stable_items.append({
                "id": feature["properties"].get("id"),
                "geom": shape(feature["geometry"]),
            })
    stable_by_id = {item["id"]: item for item in stable_items if item["id"]}
    to_utm = _utm_transform()
    results = []
    for row in rows:
        event_id = row.get("event_id") or ""
        entry = {
            "event_id": event_id,
            "label": row.get("label"),
            "stratum": row.get("stratum"),
            "capture_date": row.get("capture_date"),
            "match": None,
            "new_id": None,
            "status": "unmatched",
            "distance_m": None,
            "overlap_old": None,
        }
        if any(item["id"] == event_id for item in new_items):
            entry.update(match="already_new", new_id=event_id, status="matched_new")
            results.append(entry)
            continue
        item = queue.get(event_id)
        point = None
        if item is not None:
            lon = item["properties"].get("lon")
            lat = item["properties"].get("lat")
            if lon is not None and lat is not None:
                x, y = to_utm.transform(float(lon), float(lat))
                point = Point(x, y)
        if point is not None:
            hits = [n for n in new_items if n["geom"].covers(point)]
            if hits:
                best = min(hits, key=lambda n: n["area"])
                entry.update(match="point_in_polygon", new_id=best["id"],
                             status="point_in_polygon",
                             distance_m=round(best["geom"].distance(point), 2))
                results.append(entry)
                continue
            nearest = min(new_items, key=lambda n: n["geom"].distance(point),
                          default=None)
            if nearest is not None:
                distance = float(nearest["geom"].distance(point))
                entry["distance_m"] = round(distance, 2)
                if distance <= NEAR_M:
                    entry.update(match="nearest_within_300m",
                                 new_id=nearest["id"],
                                 status="nearest_within_300m")
                    results.append(entry)
                    continue
        old = stable_by_id.get(event_id)
        if old is not None and not old["geom"].is_empty:
            best = None
            for candidate in new_items:
                inter = old["geom"].intersection(candidate["geom"]).area
                if inter <= 0:
                    continue
                coverage = inter / old["geom"].area if old["geom"].area else 0
                iou = inter / (old["geom"].area + candidate["geom"].area - inter)
                if best is None or coverage > best[0]:
                    best = (coverage, iou, candidate["id"])
            if best is not None and best[0] >= 0.5:
                entry.update(match="overlap_migrated", new_id=best[2],
                             status="overlap_migrated",
                             overlap_old=round(best[0], 3))
                results.append(entry)
                continue
            if best is not None:
                entry.update(overlap_old=round(best[0], 3),
                             legacy_note=f"max_overlap {best[0]:.2f} < 0.50")
        # 已知点/对照点本来就是坐标参考，不要求落在候选面内；只有
        # land_gee_candidate 的标注才需要候选 ID 迁移。
        if entry["status"] == "unmatched" and str(row.get("stratum")) in (
                "known_site_ref", "a_control_neg_ref"):
            entry["status"] = "reference_point_no_candidate_needed"
        results.append(entry)

    summary = {
        "generated_at": date.today().isoformat(),
        "labels": str(args.labels),
        "queue": str(args.queue),
        "new_candidates_dir": str(args.new_dir),
        "new_candidates": len(new_items),
        "total_labels": len(rows),
        "status_counts": {},
        "by_stratum": {},
    }
    for entry in results:
        summary["status_counts"][entry["status"]] = (
            summary["status_counts"].get(entry["status"], 0) + 1)
        key = str(entry.get("stratum"))
        block = summary["by_stratum"].setdefault(key, {})
        block[entry["status"]] = block.get(entry["status"], 0) + 1
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "label_migration_rolling.json").write_text(
        json.dumps({**summary, "items": results}, ensure_ascii=False, indent=1),
        encoding="utf-8")

    fields = ["event_id", "label", "stratum", "capture_date", "new_id",
              "migration_status", "distance_m", "overlap_old", "match"]
    proposed = args.out / "verified_labels_rolling_proposed.csv"
    with proposed.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for entry in results:
            writer.writerow({
                "event_id": entry["event_id"], "label": entry["label"],
                "stratum": entry["stratum"],
                "capture_date": entry["capture_date"],
                "new_id": entry["new_id"], "migration_status": entry["status"],
                "distance_m": entry["distance_m"],
                "overlap_old": entry["overlap_old"], "match": entry["match"],
            })
    print(json.dumps(summary["status_counts"], ensure_ascii=False))
    if args.apply:
        backup = args.out / "backup_verified_labels.csv"
        shutil.copy2(args.labels, backup)
        print(f"已备份原表到 {backup}；--apply 只生成建议表，未覆盖原表")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())