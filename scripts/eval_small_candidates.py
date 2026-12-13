"""小斑候选排序的影子评估（不发布、不改正式门槛）。

用冻结的 0.5 ha 影子批次比较“面积前五”和“综合分前五”：
- 固定分母：13 个去重参考正点、16 个难负点；
- 半径 0/50/100 m；
- 对参考点做 bootstrap（按点重采样），报告两种排序的差值分布；
- 预注册规则：只有综合分排序在相同 K 下正点命中不减少、且负点不增加，
  并且 bootstrap 支持率 >= 0.90 时，才建议切换默认排序；否则保留面积排序。

用法：
  python scripts/eval_small_candidates.py --out outputs/.../small_shadow.json
  # 显式批次/候选（不再重跑检测器）：
  python scripts/eval_small_candidates.py --candidates path/small_candidates.geojson       --out outputs/.../small_candidates_eval.json
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import sys
from pathlib import Path

import numpy as np
from pyproj import Transformer
from shapely.geometry import Point, shape
from shapely.ops import transform as shp_transform

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch.quarry_watch import Detector, Settings  # noqa: E402

PROJ = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
CACHE = ROOT / "data" / "yantai_open_cache" / "mining_belt"
SAMPLES = ROOT / "data" / "yantai_samples" / "field_verification_30_20261209.csv"
RADII = (0, 50, 100)


def _points() -> tuple[list[dict], list[dict]]:
    rows = list(csv.DictReader(SAMPLES.open(encoding="utf-8-sig")))
    positives: dict[tuple[float, float], dict] = {}
    negatives: list[dict] = []
    for row in rows:
        try:
            point = shp_transform(PROJ.transform,
                                  Point(float(row["lon"]), float(row["lat"])))
        except (KeyError, TypeError, ValueError):
            continue
        item = {"point_id": row.get("point_id"), "point": point,
                "kind": row.get("kind")}
        if row.get("kind") == "verified_positive":
            positives[(round(point.x, 1), round(point.y, 1))] = item
        elif row.get("kind") == "hard_negative":
            negatives.append(item)
    return list(positives.values()), negatives


def _hit(geoms, point, radius: float) -> bool:
    return any(geom.distance(point) <= radius for geom in geoms)


def _metrics(ordered: list[dict], positives: list[dict],
             negatives: list[dict], k: int, radius: float) -> dict:
    top = ordered[:k]
    geoms = [item["geom"] for item in top]
    pos_hits = [p for p in positives if _hit(geoms, p["point"], radius)]
    neg_hits = [n for n in negatives if _hit(geoms, n["point"], radius)]
    return {
        "k": k,
        "radius_m": radius,
        "positive_hits": len(pos_hits),
        "positive_rate": round(len(pos_hits) / len(positives), 4),
        "negative_hits": len(neg_hits),
        "negative_rate": round(len(neg_hits) / len(negatives), 4),
        "positive_ids": [p["point_id"] for p in pos_hits],
        "negative_ids": [n["point_id"] for n in neg_hits],
    }


def _bootstrap(area_order: list[dict], score_order: list[dict],
               positives: list[dict], negatives: list[dict],
               k: int, radius: float, rounds: int = 3000,
               seed: int = 20261213) -> dict:
    rng = random.Random(seed)
    area_geoms = [item["geom"] for item in area_order[:k]]
    score_geoms = [item["geom"] for item in score_order[:k]]
    area_pos = np.array([_hit(area_geoms, p["point"], radius) for p in positives])
    score_pos = np.array([_hit(score_geoms, p["point"], radius) for p in positives])
    area_neg = np.array([_hit(area_geoms, n["point"], radius) for n in negatives])
    score_neg = np.array([_hit(score_geoms, n["point"], radius) for n in negatives])
    better = same = worse = 0
    diffs = []
    n_pos, n_neg = len(positives), len(negatives)
    for _ in range(rounds):
        pi = [rng.randrange(n_pos) for _ in range(n_pos)]
        ni = [rng.randrange(n_neg) for _ in range(n_neg)]
        a_pos = float(area_pos[pi].mean())
        s_pos = float(score_pos[pi].mean())
        a_neg = float(area_neg[ni].mean())
        s_neg = float(score_neg[ni].mean())
        diffs.append(s_pos - a_pos)
        if s_pos > a_pos + 1e-9 and s_neg <= a_neg + 1e-9:
            better += 1
        elif abs(s_pos - a_pos) <= 1e-9 and abs(s_neg - a_neg) <= 1e-9:
            same += 1
        else:
            worse += 1
    return {
        "rounds": rounds,
        "score_better_rate": round(better / rounds, 4),
        "same_rate": round(same / rounds, 4),
        "score_worse_rate": round(worse / rounds, 4),
        "median_positive_rate_diff": round(float(np.median(diffs)), 4),
        "ci95_positive_rate_diff": [round(float(np.percentile(diffs, 2.5)), 4),
                                    round(float(np.percentile(diffs, 97.5)), 4)],
    }


def _load_candidates(path: Path) -> list[dict]:
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    return [{"type": "Feature", "geometry": feature["geometry"],
             "properties": dict(feature.get("properties") or {})}
            for feature in doc.get("features") or []]


def evaluate(candidates_path: Path | None = None) -> dict:
    if candidates_path is not None:
        small = _load_candidates(candidates_path)
        for item in small:
            item["properties"].setdefault(
                "event_id", item["properties"].get("candidate_id"))
        pool_source = f"explicit_candidates:{Path(candidates_path).name}"
    else:
        detector = Detector(CACHE, settings=Settings(min_publish_area_ha=0.5))
        result = detector.detect()
        small = [item for item in result["events"]
                 if float(item["properties"].get("area_px_ha") or 0) < 2.0]
        pool_source = "legacy_default_detect"
    for item in small:
        item["geom"] = shp_transform(PROJ.transform, shape(item["geometry"]))
    positives, negatives = _points()
    def _key(item, primary, secondary):
        props = item["properties"]
        return (-float(props.get(primary) or 0),
                -float(props.get(secondary) or 0),
                str(props.get("candidate_id") or props.get("event_id") or ""))

    area_order = sorted(small, key=lambda i: _key(i, "area_px_ha",
                                                  "rank_score_continuous"))
    score_order = sorted(small, key=lambda i: _key(i, "rank_score_continuous",
                                                   "area_px_ha"))
    table = {}
    for k in (1, 3, 5, 10):
        if k > len(small):
            continue
        for radius in RADII:
            key = f"k{k}_r{radius}"
            table[key] = {
                "area": _metrics(area_order, positives, negatives, k, radius),
                "score": _metrics(score_order, positives, negatives, k, radius),
            }
    boot = {f"k{k}_r{radius}": _bootstrap(
                area_order, score_order, positives, negatives, k, radius)
            for k in (1, 3, 5, 10) if k <= len(small) for radius in (0, 100)}
    decision = "keep_area_order"
    for k in (1, 3, 5):
        area = table[f"k{k}_r100"]["area"]
        score = table[f"k{k}_r100"]["score"]
        if not (score["positive_hits"] >= area["positive_hits"]
                and score["negative_hits"] <= area["negative_hits"]):
            decision = "keep_area_order"
            break
        if boot[f"k{k}_r100"]["score_better_rate"] < 0.90:
            decision = "keep_area_order"
            break
        decision = "switch_to_score_order_candidate"
    return {
        "generated_at": "2026-12-13",
        "candidate_count": len(small),
        "candidate_pool_source": pool_source,
        "positive_points": len(positives),
        "negative_points": len(negatives),
        "radii_m": list(RADII),
        "table": table,
        "bootstrap": boot,
        "decision": decision,
        "decision_rule": ("同 K 下正点不减少、负点不增加，且 bootstrap "
                          "score_better_rate>=0.90 才建议切换；default 仍为面积排序"),
        "evidence_scope": ("冻结样本参考点回放，不是独立人工盲审；"
                           "结论只用于排序影子对照，不改变正式发布门槛"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="小斑候选排序影子评估")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--candidates", type=Path, default=None,
                        help="显式候选 GeoJSON（small_candidates.geojson）")
    args = parser.parse_args(argv)
    report = evaluate(args.candidates)
    text = json.dumps(report, ensure_ascii=False, indent=1)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(json.dumps({"candidate_count": report["candidate_count"],
                      "decision": report["decision"],
                      "bootstrap": report["bootstrap"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
