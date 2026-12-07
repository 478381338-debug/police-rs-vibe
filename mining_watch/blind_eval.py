"""60 点位×时相双盲评测指标（方案 3 第 2 步）。

只做指标与协议校验，不读取/不生成模型分数之外的隐私字段：
- 排序指标：P@5 / P@20 / R@20 / AP；
- 业务指标：FP/100 km²（Top-20 口径与阈值口径）、人工复核中位耗时、
  相对纯人工基线的耗时变化率；
- 斑块重合：有参考多边形时计算 IoU，无参考时返回 None（禁止编造）；
- 时空留出：按 phase（未来时间窗）与 spatial_holdout 标记分组报告。
"""
from __future__ import annotations

import csv
import json
import math
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from mining_watch import model_stage

POSITIVE = {"positive", "confirmed", "mine", "1", "true", "change"}
NEGATIVE = {"negative", "false", "0", "control", "no_change"}


def _read_csv(path: str | Path) -> list[dict[str, str]]:
    p = Path(path)
    if not p.is_file():
        return []
    with p.open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _label(value: Any) -> int | None:
    text = str(value or "").strip().lower()
    if text in POSITIVE:
        return 1
    if text in NEGATIVE:
        return 0
    return None


def _float(value: Any) -> float | None:
    try:
        out = float(value)
        return out if math.isfinite(out) else None
    except (TypeError, ValueError):
        return None


def fp_per_100km2(n_false_positives: int, area_km2: float) -> float | None:
    if area_km2 <= 0:
        return None
    return n_false_positives / area_km2 * 100.0


def iou(poly_a: Any, poly_b: Any) -> float | None:
    """两个 WKT/几何对象的 IoU；任一为空或面积为 0 时返回 None。"""
    if poly_a is None or poly_b is None:
        return None
    try:
        from shapely import wkt
        ga = wkt.loads(poly_a) if isinstance(poly_a, str) else poly_a
        gb = wkt.loads(poly_b) if isinstance(poly_b, str) else poly_b
        if not ga.is_valid:
            ga = ga.buffer(0)
        if not gb.is_valid:
            gb = gb.buffer(0)
        union = ga.union(gb).area
        return float(ga.intersection(gb).area / union) if union > 0 else None
    except Exception:  # noqa: BLE001 - 几何脏数据不应中断整批评测
        return None


def surveyed_area_km2(tasks: Sequence[dict], chip_km: float = 1.0) -> float:
    """任务图幅并集面积；无法投影时退化为任务数×单幅面积。"""
    if not tasks:
        return 0.0
    try:
        from pyproj import Transformer
        from shapely.geometry import box
        from shapely.ops import unary_union
        tr = Transformer.from_crs(4326, 32651, always_xy=True)
        half = chip_km * 1000.0 / 2.0
        boxes = []
        for task in tasks:
            lon = _float(task.get("lon"))
            lat = _float(task.get("lat"))
            if lon is None or lat is None:
                continue
            x, y = tr.transform(lon, lat)
            boxes.append(box(x - half, y - half, x + half, y + half))
        if not boxes:
            return len(tasks) * chip_km * chip_km
        return float(unary_union(boxes).area / 1e6)
    except Exception:  # noqa: BLE001
        return len(tasks) * chip_km * chip_km


@dataclass
class GroupMetrics:
    n: int = 0
    n_labeled: int = 0
    n_positives: int = 0
    n_negatives: int = 0
    n_uncertain: int = 0
    n_reviewed: int = 0
    n_scored: int = 0
    n_missing_scores: int = 0
    score_coverage_pct: float | None = None
    p_at_5: float | None = None
    p_at_20: float | None = None
    r_at_20: float | None = None
    ap: float | None = None
    fp_top20: int = 0
    fp_per_100km2: float | None = None
    median_minutes: float | None = None
    median_iou: float | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def _score_rows(rows: list[dict], scores: dict[str, float], threshold: float | None
                ) -> tuple[list[int], list[float], int, list[str]]:
    y: list[int] = []
    s: list[float] = []
    fp_threshold = 0
    missing_ids: list[str] = []
    for row in rows:
        label = _label(row.get("label"))
        if label is None:
            continue
        blind_id = str(row.get("blind_id"))
        if blind_id not in scores:
            missing_ids.append(blind_id)
            continue
        score = scores[blind_id]
        y.append(label)
        s.append(score)
        if threshold is not None and label == 0 and score >= threshold:
            fp_threshold += 1
    return y, s, fp_threshold, missing_ids


def _group_metrics(rows: list[dict], scores: dict[str, float],
                   threshold: float | None, chip_km: float) -> GroupMetrics:
    out = GroupMetrics(n=len(rows))
    out.n_labeled = sum(1 for r in rows if _label(r.get("label")) is not None)
    out.n_positives = sum(1 for r in rows if _label(r.get("label")) == 1)
    out.n_negatives = sum(1 for r in rows if _label(r.get("label")) == 0)
    out.n_uncertain = out.n_labeled - out.n_positives - out.n_negatives
    out.n_reviewed = out.n_labeled + out.n_uncertain
    minutes = [_float(r.get("decision_time_min")) for r in rows]
    minutes = [m for m in minutes if m is not None]
    if minutes:
        out.median_minutes = float(statistics.median(minutes))
    ious = [_float(r.get("iou") or r.get("io_u")) for r in rows]
    ious = [v for v in ious if v is not None]
    if ious:
        out.median_iou = float(statistics.median(ious))
    y, s, fp_threshold, missing_ids = _score_rows(rows, scores, threshold)
    out.n_scored = len(y)
    out.n_missing_scores = len(missing_ids)
    out.score_coverage_pct = (round(len(y) / out.n_labeled * 100.0, 2)
                              if out.n_labeled else None)
    if missing_ids:
        out.notes.append(
            f"缺分 {len(missing_ids)} 条（示例：{', '.join(missing_ids[:5])}）")
    if out.n_positives == 0 or out.n_negatives == 0:
        out.notes.append("分组内正负不全，排序指标不可解释")
        return out
    if len(y) < 2:
        out.notes.append("缺少模型分数或已标注任务不足")
        return out
    import numpy as np
    y_arr = np.asarray(y, dtype=int)
    s_arr = np.asarray(s, dtype=float)
    m5 = model_stage.top_k_metrics(s_arr, y_arr, 5)
    m20 = model_stage.top_k_metrics(s_arr, y_arr, 20)
    out.p_at_5 = m5["precision"]
    out.p_at_20 = m20["precision"]
    out.r_at_20 = m20["recall"]
    out.ap = model_stage.average_precision(s_arr, y_arr)
    out.fp_top20 = int(min(20, len(y)) - m20["hits"])
    if threshold is not None:
        out.fp_top20 = fp_threshold
    out.fp_per_100km2 = fp_per_100km2(out.fp_top20, surveyed_area_km2(rows, chip_km))
    return out


def evaluate_blind(tasks_path: str | Path, key_path: str | Path,
                   scores_path: str | Path, *, threshold: float | None = None,
                   baseline_minutes: float | None = None,
                   reference_r20: float = 0.7857,
                   r20_tolerance_pp: float = 5.0,
                   min_labeled: int = 60, min_positives: int = 10,
                   chip_km: float = 1.0) -> dict[str, Any]:
    tasks = _read_csv(tasks_path)
    if tasks:
        declared = _float(tasks[0].get("chip_size_km"))
        if declared is not None and declared > 0:
            chip_km = declared
    key = {r.get("blind_id"): r for r in _read_csv(key_path)}
    score_rows = _read_csv(scores_path)
    scores = {str(r.get("blind_id")): float(r["score"]) for r in score_rows
              if _float(r.get("score")) is not None}
    warnings: list[str] = []
    if not tasks:
        return {"passed": False, "warnings": ["任务表为空"], "conditions": {}}
    forbidden = {"stratum", "known_site", "selection_score", "model_score", "rank"}
    leaked = sorted(forbidden & set(tasks[0].keys()))
    if leaked:
        warnings.append(f"任务表含盲测禁止字段：{', '.join(leaked)}")
    for row in tasks:
        key_row = key.get(row.get("blind_id"), {})
        row["_stratum"] = key_row.get("stratum", "unknown")
        row["_phase"] = key_row.get("phase_id", row.get("phase_id", "unknown"))
        row["_spatial_holdout"] = key_row.get("spatial_holdout", "no")
        if _float(row.get("iou") or row.get("io_u")) is None:
            computed = iou(row.get("polygon_wkt"), key_row.get("reference_polygon_wkt"))
            if computed is not None:
                row["iou"] = f"{computed:.6f}"
    overall = _group_metrics(tasks, scores, threshold, chip_km)
    by_stratum = {name: _group_metrics([r for r in tasks if r["_stratum"] == name],
                                       scores, threshold, chip_km).as_dict()
                  for name in sorted({r["_stratum"] for r in tasks})}
    by_phase = {name: _group_metrics([r for r in tasks if r["_phase"] == name],
                                     scores, threshold, chip_km).as_dict()
                for name in sorted({r["_phase"] for r in tasks})}
    holdout = _group_metrics([r for r in tasks if str(r["_spatial_holdout"]).lower()
                              in {"1", "true", "yes"}], scores, threshold, chip_km)
    temporal = _group_metrics([r for r in tasks if "temporal" in r["_phase"]],
                              scores, threshold, chip_km)
    conditions = {
        "labeling_complete": overall.n_reviewed >= min_labeled,
        "all_labeled_scored": (overall.n_labeled > 0
                               and overall.n_missing_scores == 0),
        "enough_positives": overall.n_positives >= min_positives,
        "metrics_available": overall.ap is not None and overall.r_at_20 is not None,
        "no_protocol_leak": not leaked,
        "r20_within_5pp": (overall.r_at_20 is not None and
                           overall.r_at_20 * 100.0 >= reference_r20 * 100.0 - r20_tolerance_pp),
        "review_time_baseline_provided": (baseline_minutes is not None
                                          and baseline_minutes > 0),
        "review_time_reduction_ge_20pct": (
            baseline_minutes is not None and baseline_minutes > 0
            and overall.median_minutes is not None
            and (baseline_minutes - overall.median_minutes) / baseline_minutes * 100.0 >= 20.0),
        "spatial_holdout_reported": holdout.n_labeled > 0,
        "temporal_holdout_reported": temporal.n_labeled > 0,
    }
    passed = all(conditions.values())
    if baseline_minutes and overall.median_minutes:
        reduction = (baseline_minutes - overall.median_minutes) / baseline_minutes * 100.0
    else:
        reduction = None
    if baseline_minutes is None:
        warnings.append("未提供纯人工阅图中位耗时基线，无法验证 >=20% 提效目标")
    elif overall.median_minutes is None:
        warnings.append("任务表缺少 decision_time_min，无法计算复核耗时")
    elif reduction is not None and reduction < 20.0:
        warnings.append(f"人工复核耗时仅降低 {reduction:.1f}%，未达 >=20% 业务目标")
    if not conditions["no_protocol_leak"]:
        warnings.append("协议不合规：任务表泄露盲测禁止字段，结果作废")
    if overall.n_missing_scores:
        missing_examples = [str(row.get("blind_id"))
                            for row in tasks
                            if _label(row.get("label")) is not None
                            and str(row.get("blind_id")) not in scores][:5]
        warnings.append(
            f"评分覆盖不完整：{overall.n_missing_scores}/{overall.n_labeled} 条已标任务缺分"
            f"（示例：{', '.join(missing_examples)}），不得判定 passed")
    return {
        "passed": passed,
        "conditions": conditions,
        "warnings": warnings,
        "overall": overall.as_dict(),
        "by_stratum": by_stratum,
        "by_phase": by_phase,
        "spatial_holdout": holdout.as_dict(),
        "temporal_holdout": temporal.as_dict(),
        "baseline_minutes": baseline_minutes,
        "median_minutes": overall.median_minutes,
        "median_reduction_pct": reduction,
        "reference_r20": reference_r20,
        "scores_used": len(scores),
        "n_tasks": len(tasks),
    }


def write_evidence(report: dict[str, Any], path: str | Path) -> dict[str, Any]:
    """把盲测/留出结论写入 M2 证据文件；不改动样本门禁计数。"""
    p = Path(path)
    prior: dict[str, Any] = {}
    if p.is_file():
        try:
            prior = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            prior = {}
    prior.update({
        "blind_test_passed": bool(report.get("passed")),
        "blind_test_report": str(report.get("report_path") or ""),
        "blind_test_conditions": report.get("conditions"),
        "independent_holdout_reported": bool(
            report.get("spatial_holdout", {}).get("n_labeled", 0) > 0
            and report.get("temporal_holdout", {}).get("n_labeled", 0) > 0),
        "holdout_report": (str(report.get("report_path") or "")
                           if report.get("spatial_holdout", {}).get("n_labeled", 0) > 0
                           and report.get("temporal_holdout", {}).get("n_labeled", 0) > 0
                           else None),
        "updated_at": "2026-12-06",
    })
    p.write_text(json.dumps(prior, ensure_ascii=False, indent=2), encoding="utf-8")
    return prior


__all__ = ["evaluate_blind", "write_evidence", "fp_per_100km2", "iou",
           "surveyed_area_km2"]