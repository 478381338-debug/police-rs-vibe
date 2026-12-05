"""Phase 4 选景：在 2025 年内为评测 AOI 选晴空、同轨、高有效率日期。

只读 SCL 计算 valid_ratio（陆地 4/5/7），不拉全部波段。输出：
  - 每 AOI 逐月候选（日期、云量、valid_ratio、瓦片、相对轨道）；
  - 跨 AOI 共同可用日期，按季节挑 Dev（冬/春/夏/秋各 1）与 Holdout（2 个不同季节）；
  - 低于 min-valid 的日期单列 rejected。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_select_eval_dates.py \
      --year 2025 --out data/yantai_stage2/date_plan.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_AOIS = ("zhaoyuan", "laizhou", "longkou", "penglai", "qixia",
                "A_control", "mining_belt",
                "penglai_core")
SEASONS = {
    "winter": (12, 1, 2),
    "spring": (3, 4, 5),
    "summer": (6, 7, 8),
    "autumn": (9, 10, 11),
}


def _season(month: int) -> str:
    for name, months in SEASONS.items():
        if month in months:
            return name
    return "unknown"


def _month_ranges(year: int) -> list[tuple[int, str, str]]:
    out = []
    for month in range(1, 13):
        start = date(year, month, 1)
        if month == 12:
            end = date(year + 1, 1, 1)
        else:
            end = date(year, month + 1, 1)
        last = date.fromordinal(end.toordinal() - 1)
        out.append((month, start.isoformat(), last.isoformat()))
    return out


def _item_bbox(item: dict) -> list[float] | None:
    # 优先真实成像多边形；STAC 顶层 bbox 常是名义瓦片范围。
    geometry = item.get("geometry") or {}
    coords = geometry.get("coordinates")
    if coords:
        xs, ys = [], []
        stack = [coords]
        while stack:
            value = stack.pop()
            if isinstance(value, (list, tuple)) and len(value) == 2 \
                    and all(isinstance(v, (int, float)) for v in value):
                xs.append(float(value[0]))
                ys.append(float(value[1]))
            elif isinstance(value, (list, tuple)):
                stack.extend(value)
        if xs:
            return [min(xs), min(ys), max(xs), max(ys)]
    bbox = item.get("bbox")
    if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
        return [float(v) for v in bbox[:4]]
    return None


def _overlap_fraction(item: dict, aoi_bbox: list[float]) -> float:
    """景 bbox 覆盖 AOI bbox 的面积比例；用于剔除轨道边缘的零星空景。"""
    bbox = _item_bbox(item)
    if bbox is None:
        return 0.0
    west, south, east, north = aoi_bbox
    left, bottom = max(west, bbox[0]), max(south, bbox[1])
    right, top = min(east, bbox[2]), min(north, bbox[3])
    if left >= right or bottom >= top:
        return 0.0
    aoi_area = max((east - west) * (north - south), 1e-12)
    return (right - left) * (top - bottom) / aoi_area


def _best_per_day(items: list[dict], aoi_bbox: list[float]) -> list[dict]:
    best: dict[str, dict] = {}
    for item in items:
        props = item.get("properties") or {}
        day = str(props.get("datetime") or "")[:10]
        if not day:
            continue
        overlap = _overlap_fraction(item, aoi_bbox)
        cloud = float(props.get("eo:cloud_cover") or 100.0)
        item["_aoi_overlap"] = overlap
        current = best.get(day)
        if current is None:
            best[day] = item
            continue
        # 先看覆盖 AOI 的面积，再看云量；避免选到只压住一条边的 0% 云景。
        if (overlap, -cloud) > (current["_aoi_overlap"],
                                -float((current.get("properties") or {}).get(
                                    "eo:cloud_cover") or 100.0)):
            best[day] = item
    return [best[day] for day in sorted(best)]


def _valid_ratio(item: dict, bbox: list[float], resolution: int = 20) -> dict:
    """返回陆地有效率与全图有效率；沿海 AOI 用陆地分母才公平。"""
    from mining_watch import fetch, indices, landcover

    stack = fetch.read_stack([item], bbox, resolution=resolution,
                             workers=1, bands=("scl",))
    scl = stack["bands"]["scl"][0]
    valid = indices.valid_mask(scl, channel="land")
    return landcover.valid_ratio_land(valid, bbox, stack["transform"])


def _per_aoi_plan(by_aoi: dict[str, list[dict]], min_valid: float) -> dict:
    """每个 AOI 独立选 Dev 4 季 + Holdout 2 季：不必强求所有 AOI 同日。"""
    plan: dict[str, dict] = {}
    for aoi, rows in by_aoi.items():
        pool = [row for row in rows if row["valid_ratio"] >= min_valid]
        dev = []
        for season in SEASONS:
            candidates = [row for row in pool if row["season"] == season]
            if candidates:
                dev.append(max(candidates, key=lambda row: row["valid_ratio"]))
        dev_dates = {row["date"] for row in dev}
        holdout = []
        used = set()
        remaining = sorted((row for row in pool if row["date"] not in dev_dates),
                           key=lambda row: row["valid_ratio"], reverse=True)
        for row in remaining:
            if row["season"] in used:
                continue
            holdout.append(row)
            used.add(row["season"])
            if len(holdout) >= 2:
                break
        plan[aoi] = {
            "dev": dev,
            "dev_dates": [row["date"] for row in dev],
            "holdout": holdout,
            "holdout_dates": [row["date"] for row in holdout],
            "eligible_dates": len(pool),
        }
    return plan


def main() -> int:
    parser = argparse.ArgumentParser(description="2025 评测日期筛选")
    parser.add_argument("--year", type=int, default=2025)
    parser.add_argument("--aois", default=",".join(DEFAULT_AOIS))
    parser.add_argument("--max-cloud", type=float, default=40.0)
    parser.add_argument("--candidates-per-month", type=int, default=2)
    parser.add_argument("--min-aoi-overlap", type=float, default=0.6,
                        help="景 bbox 覆盖 AOI 的最小比例；剔除轨道边缘空景")
    parser.add_argument("--min-valid", type=float, default=0.80)
    parser.add_argument("--min-aoi-fraction", type=float, default=0.8,
                        help="共同日期要求至少该比例 AOI 达到 min-valid")
    parser.add_argument("--out", type=Path,
                        default=ROOT / "data" / "yantai_stage2" / "date_plan.json")
    args = parser.parse_args()

    os.environ["POLICE_YANTAI_INCLUDE_CONTROL"] = "1"
    from mining_watch import fetch
    from mining_watch.settings import load_config

    cfg = load_config()
    wanted = [part.strip() for part in args.aois.split(",") if part.strip()]
    aois = [cfg.aois[key] for key in wanted if key in cfg.aois]
    if not aois:
        raise SystemExit("没有可用 AOI")

    fetch.configure_transport(verbose=True)
    by_aoi: dict[str, list[dict]] = {}
    for aoi in aois:
        records: list[dict] = []
        for month, start, end in _month_ranges(args.year):
            try:
                items = fetch.search_items(
                    cfg.stac_endpoint, cfg.collection, list(aoi.bbox),
                    f"{start}/{end}", max_cloud=args.max_cloud, limit=100)
            except Exception as exc:  # noqa: BLE001
                print(f"[{aoi.key}] {month:02d} 检索失败：{exc}", flush=True)
                continue
            daily = _best_per_day(items, list(aoi.bbox))
            daily = [it for it in daily
                     if float(it.get("_aoi_overlap") or 0.0) >= args.min_aoi_overlap]
            daily.sort(key=lambda it: float(
                (it.get("properties") or {}).get("eo:cloud_cover") or 100.0))
            for item in daily[:max(args.candidates_per_month, 1)]:
                props = item.get("properties") or {}
                day = str(props.get("datetime") or "")[:10]
                try:
                    stats = _valid_ratio(item, list(aoi.bbox), cfg.resolution)
                except Exception as exc:  # noqa: BLE001
                    print(f"[{aoi.key}] {day} SCL 读取失败：{exc}", flush=True)
                    continue
                records.append({
                    "date": day,
                    "month": month,
                    "season": _season(month),
                    "cloud": round(float(props.get("eo:cloud_cover") or 0.0), 2),
                    "aoi_overlap": round(float(item.get("_aoi_overlap") or 0.0), 4),
                    "valid_ratio": round(float(stats["valid_ratio"]), 4),
                    "valid_ratio_all": round(float(stats["valid_ratio_all"]), 4),
                    "land_fraction": (None if stats.get("land_fraction") is None
                                      else round(float(stats["land_fraction"]), 4)),
                    "tile": fetch.tile_of(item),
                    "relative_orbit": fetch.relative_orbit_of(item),
                    "scene_id": item.get("id"),
                })
                print(f"[{aoi.key}] {day} cloud={records[-1]['cloud']:.1f} "
                      f"valid_land={stats['valid_ratio']:.3f} "
                      f"valid_all={stats['valid_ratio_all']:.3f} "
                      f"tile={records[-1]['tile']} "
                      f"orbit={records[-1]['relative_orbit']}", flush=True)
        by_aoi[aoi.key] = records

    # 跨 AOI 汇总：同一天达到 min-valid 的 AOI 比例
    per_date: dict[str, dict] = defaultdict(
        lambda: {"valid": {}, "cloud": {}, "tiles": set(), "orbits": set()})
    for aoi_key, records in by_aoi.items():
        for record in records:
            entry = per_date[record["date"]]
            entry["valid"][aoi_key] = record["valid_ratio"]
            entry["cloud"][aoi_key] = record["cloud"]
            entry["tiles"].add(record["tile"])
            entry["orbits"].add(str(record["relative_orbit"]))
    eligible = []
    rejected = []
    for day, entry in sorted(per_date.items()):
        good = sum(1 for value in entry["valid"].values() if value >= args.min_valid)
        # 分母用全部 AOI 数：只覆盖 1 个 AOI 的日期不能算“共同可用日”。
        fraction = good / max(len(aois), 1)
        row = {
            "date": day,
            "season": _season(int(day[5:7])),
            "aoi_covered": len(entry["valid"]),
            "aoi_valid": good,
            "aoi_fraction": round(fraction, 3),
            "mean_valid": round(sum(entry["valid"].values())
                                / max(len(entry["valid"]), 1), 4),
            "mean_cloud": round(sum(entry["cloud"].values())
                                / max(len(entry["cloud"]), 1), 2),
            "tiles": sorted(entry["tiles"]),
            "relative_orbits": sorted(entry["orbits"]),
        }
        if fraction >= args.min_aoi_fraction:
            eligible.append(row)
        else:
            rejected.append(row)

    # 每个季节取 valid 最高的一天做 Dev，再从剩余季 节取 2 天做 Holdout。
    dev = []
    for season in SEASONS:
        pool = [row for row in eligible if row["season"] == season]
        if pool:
            dev.append(max(pool, key=lambda row: (row["aoi_fraction"],
                                                  row["mean_valid"])))
    dev_dates = {row["date"] for row in dev}
    remaining = [row for row in eligible if row["date"] not in dev_dates]
    used_seasons = set()
    holdout = []
    for row in sorted(remaining, key=lambda r: (r["aoi_fraction"],
                                                r["mean_valid"]), reverse=True):
        if row["season"] in used_seasons:
            continue
        holdout.append(row)
        used_seasons.add(row["season"])
        if len(holdout) >= 2:
            break

    report = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "year": args.year,
        "min_valid": args.min_valid,
        "min_aoi_fraction": args.min_aoi_fraction,
        "dev": dev,
        "dev_dates": [row["date"] for row in dev],
        "holdout": holdout,
        "holdout_dates": [row["date"] for row in holdout],
        "eligible_dates": len(eligible),
        "rejected_dates": len(rejected),
        "rejected": rejected[-50:],
        "by_aoi": by_aoi,
        "by_aoi_plan": _per_aoi_plan(by_aoi, args.min_valid),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print(json.dumps({
        "dev_dates": report["dev_dates"],
        "holdout_dates": report["holdout_dates"],
        "eligible": len(eligible),
        "rejected": len(rejected),
        "out": str(args.out),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())