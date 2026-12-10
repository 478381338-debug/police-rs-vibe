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


def wilson_lower(hits: int, n: int, z: float = 1.96) -> float | None:
    """二项比例的 Wilson 95% 置信下界；小样本下比点估计稳健。"""
    if n <= 0:
        return None
    p = max(0.0, min(1.0, hits / n))
    denom = 1.0 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (centre - margin) / denom)


def recall_gate(n_positives: int, n_hits: int, *,
                n_unobservable: int = 0,
                missed_ge_min_area: int = 0,
                min_area_ha: float = 0.5) -> dict[str, Any]:
    """独立正样本召回的分级放行（方案 §4.2）。

    - n >= 20：点估计 >= 85% 且 Wilson 95% 下界 >= 65%；
    - 10 <= n < 20：可观测漏检（>= min_area_ha）件数 <= 2；
    - n < 10：仅影子运行与分母记账，不宣称达标。
    不可观测样本（观测盲区）单列，不计入漏检分母。
    """
    denominator = max(0, int(n_positives) - int(n_unobservable))
    hits = max(0, int(n_hits))
    point = hits / denominator if denominator else None
    lower = wilson_lower(hits, denominator) if denominator else None
    if denominator >= 20:
        tier = "n_ge_20"
        ok = bool(point is not None and point >= 0.85
                  and lower is not None and lower >= 0.65)
        rule = "点估计 >=85% 且 Wilson 下界 >=65%"
    elif denominator >= 10:
        tier = "10_le_n_lt_20"
        ok = int(missed_ge_min_area) <= 2
        rule = f"可观测漏检（>={min_area_ha} ha）<= 2 件"
    else:
        tier = "n_lt_10_shadow"
        ok = False
        rule = "样本不足 10：仅影子运行，不宣称达标"
    return {
        "ok": ok,
        "tier": tier,
        "rule": rule,
        "n_positives": int(n_positives),
        "n_unobservable": int(n_unobservable),
        "denominator": denominator,
        "n_hits": hits,
        "point_recall": round(point, 4) if point is not None else None,
        "wilson_lower_95": round(lower, 4) if lower is not None else None,
        "missed_ge_min_area": int(missed_ge_min_area),
        "min_area_ha": float(min_area_ha),
    }


def evaluate_ab(new: dict, old: dict, *,
                r20_drop_max_pp: float = 5.0,
                fp_density_drop_min_pct: float = 25.0) -> dict[str, Any]:
    """同测试集新旧版本配对比较（方案 §4.2 排序质量与基线对比）。

    `new` / `old` 为 `GroupMetrics.as_dict()` 或含 `overall` 的报告。
    主门禁：P@20 不降、R@20 降幅 <= 5pp、可观测难负误报密度降 >= 25%。
    缺测（None）时该条记 `pending`，不凭空判过或判死。
    """
    def _metrics(src: dict) -> dict:
        return (src.get("overall") or src or {})

    a = _metrics(new)
    b = _metrics(old)
    p_new, p_old = a.get("p_at_20"), b.get("p_at_20")
    r_new, r_old = a.get("r_at_20"), b.get("r_at_20")
    fp_new, fp_old = a.get("fp_per_100km2"), b.get("fp_per_100km2")
    conditions: dict[str, bool] = {}
    pending: list[str] = []
    if p_new is not None and p_old is not None:
        conditions["p20_not_lower"] = float(p_new) >= float(p_old) - 1e-9
    else:
        pending.append("P@20 缺测")
    if r_new is not None and r_old is not None:
        conditions["r20_drop_within_5pp"] = (
            (float(r_old) - float(r_new)) * 100.0 <= r20_drop_max_pp)
    else:
        pending.append("R@20 缺测")
    if fp_new is not None and fp_old is not None:
        if float(fp_old) <= 0:
            conditions["fp_density_drop_ge_25pct"] = float(fp_new) <= 0
        else:
            drop = (float(fp_old) - float(fp_new)) / float(fp_old) * 100.0
            conditions["fp_density_drop_ge_25pct"] = \
                drop >= fp_density_drop_min_pct
    else:
        pending.append("误报密度缺测")
    return {
        "passed": all(conditions.values()) if conditions and not pending else False,
        "conditions": conditions,
        "pending": pending,
        "new": {"p_at_20": p_new, "r_at_20": r_new, "fp_per_100km2": fp_new},
        "old": {"p_at_20": p_old, "r_at_20": r_old, "fp_per_100km2": fp_old},
        "rules": {"r20_drop_max_pp": r20_drop_max_pp,
                  "fp_density_drop_min_pct": fp_density_drop_min_pct},
    }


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
                   reference_r20: float | None = None,
                   r20_tolerance_pp: float = 5.0,
                   min_labeled: int = 60, min_positives: int = 10,
                   chip_km: float = 1.0,
                   ab: dict | None = None,
                   recall: dict | None = None) -> dict[str, Any]:
    """盲测指标与放行判定。

    `reference_r20` 默认 None：不再拿旧已知矿点参考线跨数据集硬卡盲测，
    历史参考值只在报告里附表打印。`ab`（`evaluate_ab` 结果）与
    `recall`（`recall_gate` 结果）可选，用于同集配对与分级召回门禁。
    """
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
        "spatial_holdout_reported": holdout.n_labeled > 0,
        "temporal_holdout_reported": temporal.n_labeled > 0,
    }
    pending: list[str] = []
    if reference_r20 is not None:
        conditions["r20_within_5pp"] = (
            overall.r_at_20 is not None
            and overall.r_at_20 * 100.0 >= reference_r20 * 100.0 - r20_tolerance_pp)
    else:
        pending.append("历史 R@20 参考线仅附表，不作跨数据集硬门槛")
    if baseline_minutes is not None and baseline_minutes > 0:
        conditions["review_time_baseline_provided"] = True
        conditions["review_time_reduction_ge_20pct"] = (
            overall.median_minutes is not None
            and (baseline_minutes - overall.median_minutes)
            / baseline_minutes * 100.0 >= 20.0)
    else:
        pending.append("纯人工阅图耗时基线未采集：提效门禁挂起，不阻断试点放行")
    if recall is not None:
        conditions["recall_gate"] = bool(recall.get("ok"))
    if ab is not None:
        conditions["ab_not_worse"] = bool(ab.get("passed"))
    passed = all(conditions.values())
    if baseline_minutes and overall.median_minutes:
        reduction = (baseline_minutes - overall.median_minutes) / baseline_minutes * 100.0
    else:
        reduction = None
    if baseline_minutes is None:
        warnings.append("未提供纯人工阅图中位耗时基线：提效门禁挂起（pending），不阻断试点放行")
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
        "reference_r20_note": ("历史已知矿点 R@20 仅附表参考，不作跨数据集硬门槛"
                               if reference_r20 is not None else None),
        "ab": ab,
        "recall": recall,
        "pending": pending,
        "scores_used": len(scores),
        "n_tasks": len(tasks),
    }


def attach_ab(report: dict[str, Any], ab: dict[str, Any] | None) -> dict[str, Any]:
    """把同集 A/B 结论并入现有报告并重算 passed（脚本分两步算时用）。"""
    if ab is None:
        return report
    report["ab"] = ab
    conditions = dict(report.get("conditions") or {})
    conditions["ab_not_worse"] = bool(ab.get("passed"))
    report["conditions"] = conditions
    report["passed"] = all(conditions.values())
    return report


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


__all__ = ["evaluate_blind", "evaluate_ab", "recall_gate", "wilson_lower",
           "attach_ab", "write_evidence", "fp_per_100km2", "iou", "surveyed_area_km2"]