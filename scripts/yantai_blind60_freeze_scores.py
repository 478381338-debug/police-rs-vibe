"""封存 blind60 的模型得分表（方案二 D4.4 / G-4）。

在人工开标前，对 60 条 ``blind_id`` 一次性生成 ``admin/blind_60_scores_frozen.csv``
（``blind_id,score``，60/60 覆盖）；标注锁定后由管理员复制为
``review/blind_60_scores.csv`` 参与评分。得分只写 admin 目录，不暴露给解译员。

打分口径：取当前生效发布中的陆地（mining）事件，点位落在事件多边形内（或边界
<= ``--radius-m``）时取该事件 ``rank_score_continuous``（缺省回退 evidence_score）；
无事件覆盖记 0.0，表示模型未报警，不是缺失。

用法：
  .venv\\Scripts\\python.exe scripts\\yantai_blind60_freeze_scores.py
  .venv\\Scripts\\python.exe scripts\\yantai_blind60_freeze_scores.py --release yt-nrt-...
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import yantai_release  # noqa: E402

BLIND = ROOT / "data" / "yantai_samples" / "blind60"
DEFAULT_TASKS = BLIND / "review" / "blind_60_tasks.csv"
DEFAULT_OUT = BLIND / "admin" / "blind_60_scores_frozen.csv"


def _read_csv(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _event_score(event: dict) -> float | None:
    for key in ("rank_score_continuous", "evidence_score", "rule_score"):
        value = event.get(key)
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _projected(geometry: dict):
    from pyproj import Transformer
    from shapely.geometry import shape
    from shapely.ops import transform as shp_transform

    to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True).transform
    return shp_transform(to_utm, shape(geometry))


def freeze_scores(tasks_path: Path, release_id: str | None,
                  radius_m: float) -> dict:
    tasks = _read_csv(tasks_path)
    if not tasks:
        raise SystemExit(f"任务表为空：{tasks_path}")
    run_id = release_id or (yantai_release.latest() or {}).get("active_run_id")
    if not run_id:
        raise SystemExit("没有生效发布版本，无法打分")
    release = yantai_release.get_release(run_id)
    events = [event for event in (release.get("events") or {}).get("items") or []
              if event.get("domain") == "mining" and event.get("geometry")]
    projected = []
    for event in events:
        score = _event_score(event)
        if score is None:
            continue
        try:
            projected.append((_projected(event["geometry"]), score, event.get("id")))
        except Exception:  # noqa: BLE001 - 单条几何损坏不拖垮整批
            continue
    if not projected:
        raise SystemExit(f"{run_id} 没有可打分的陆地事件")

    rows = []
    matched = 0
    from pyproj import Transformer
    from shapely.geometry import Point

    to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
    for task in tasks:
        lon, lat = float(task["lon"]), float(task["lat"])
        x, y = to_utm.transform(lon, lat)
        point = Point(x, y)
        best = 0.0
        best_event = None
        best_distance = None
        for geometry, score, event_id in projected:
            distance = 0.0 if geometry.contains(point) else geometry.distance(point)
            if distance > radius_m:
                continue
            if best_distance is None or distance < best_distance:
                best_distance = distance
                best = score
                best_event = event_id
        if best_event is not None:
            matched += 1
        rows.append({"blind_id": task["blind_id"], "score": round(best, 4)})
    rows.sort(key=lambda row: row["blind_id"])
    return {
        "run_id": run_id,
        "rows": rows,
        "matched": matched,
        "n_tasks": len(rows),
        "radius_m": radius_m,
        "n_events": len(projected),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="封存 blind60 模型得分表")
    parser.add_argument("--tasks", type=Path, default=DEFAULT_TASKS)
    parser.add_argument("--release", default=None)
    parser.add_argument("--radius-m", type=float, default=50.0)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    if not args.tasks.is_file():
        print(f"任务表不存在：{args.tasks}", file=sys.stderr)
        return 2
    result = freeze_scores(args.tasks, args.release, args.radius_m)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["blind_id", "score"])
        writer.writeheader()
        writer.writerows(result["rows"])
    meta = {
        "release_id": result["run_id"],
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "scoring_rule": (
            "当前生效发布中 domain=mining 的事件；点位在多边形内或边界 "
            f"<={args.radius_m:g} m 时取 rank_score_continuous"
            "（回退 evidence_score/rule_score），无覆盖记 0.0（未报警）。"),
        "n_tasks": result["n_tasks"],
        "n_scored": len(result["rows"]),
        "n_matched_events": result["matched"],
        "n_mining_events": result["n_events"],
        "radius_m": args.radius_m,
        "scores_path": (str(args.out.resolve().relative_to(ROOT))
                        if args.out.resolve().is_relative_to(ROOT)
                        else str(args.out)),
        "note": "仅管理员可见；标注锁定后再复制到 review/blind_60_scores.csv。",
    }
    meta_path = args.out.with_suffix(".meta.json")
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())