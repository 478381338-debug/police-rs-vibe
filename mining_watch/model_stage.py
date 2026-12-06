"""随真值样本规模演进的双轨建模门禁（方案 §6）。

严格按 `verified_labels.csv` 样本量分阶段：
- M0（<20）：只允许物理机理与分模态规则，严禁训练监督分类器；
- M1（20–100，且正负各≥10）：收缩类原型 + 强 L2 正则逻辑回归，
  强制 Spatial Block CV（按 AOI 留一），只用于排序与难负样本压制；
- M2（>=100 且现场核查≥30）：单调约束 GBDT + SHAP。

任何阶段都不输出违法概率；分数必须标注“未校准排序分”。
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

import numpy as np

M0 = "M0"
M1 = "M1"
M2 = "M2"

STAGE_LABELS = {
    M0: "物理机理与分模态规则期",
    M1: "小样本原型与正则化线性校准期",
    M2: "物理约束 GBDT + 可解释双轨期",
}


class ModelStageError(RuntimeError):
    """当前样本量不允许执行该建模动作。"""


@dataclass
class SampleCounts:
    total: int
    positives: int
    negatives: int
    field_verified: int

    @property
    def stage(self) -> str:
        if self.total < 20 or self.positives < 10 or self.negatives < 10:
            return M0
        if self.total < 100 or self.field_verified < 30:
            return M1
        return M2


def read_verified_counts(path: str | Path) -> SampleCounts:
    """读取 verified_labels.csv；缺文件/空表返回全 0（M0）。"""
    p = Path(path)
    if not p.is_file():
        return SampleCounts(0, 0, 0, 0)
    total = positives = negatives = field = 0
    try:
        with p.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                label = str(row.get("label") or "").strip().lower()
                if not label:
                    continue
                total += 1
                if label in {"confirmed", "positive", "mine", "1", "true"}:
                    positives += 1
                elif label in {"negative", "false", "0", "control"}:
                    negatives += 1
                source = str(
                    row.get("truth_source")
                    or row.get("source")
                    or row.get("verify_type")
                    or ""
                ).lower()
                if "field" in source or "现场" in source or "无人机" in source:
                    field += 1
    except (OSError, csv.Error):
        return SampleCounts(0, 0, 0, 0)
    return SampleCounts(total, positives, negatives, field)


def assert_training_allowed(stage: str, model: str = "supervised") -> None:
    """M0 严禁训练监督学习分类器；M1 只允许轻量原型/线性模型。"""
    if stage == M0:
        raise ModelStageError(
            "verified_count < 20 或正负样本任一类 < 10：M0 只允许物理规则，严禁训练监督学习分类器")
    if stage == M1 and model not in {"centroid", "logistic", "prototype"}:
        raise ModelStageError(f"M1 不允许 {model}；只允许收缩原型/正则逻辑回归")


def load_feature_rows(path: str | Path, *, label_key: str = "label",
                      group_key: str = "aoi") -> tuple[np.ndarray, np.ndarray,
                                                         list[str], list[str]]:
    """读取特征表：数值列自动识别，非数值列忽略；返回 X/y/groups/列名。"""
    p = Path(path)
    if not p.is_file():
        return np.zeros((0, 0)), np.zeros(0), [], []
    with p.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        return np.zeros((0, 0)), np.zeros(0), [], []
    feature_cols = []
    for key in rows[0]:
        if key in {label_key, group_key, "id", "event_id", "source"}:
            continue
        values = [row.get(key) for row in rows]
        if all(_is_float(v) for v in values if v not in (None, "")):
            feature_cols.append(key)
    x = np.array([[_float(row.get(c)) for c in feature_cols] for row in rows],
                 dtype="float64")
    y = np.array([_label(row.get(label_key)) for row in rows], dtype="int8")
    groups = [str(row.get(group_key) or "unknown") for row in rows]
    return x, y, groups, feature_cols


def _is_float(value: Any) -> bool:
    try:
        float(value)
        return True
    except (TypeError, ValueError):
        return False


def _float(value: Any) -> float:
    try:
        out = float(value)
        return out if math.isfinite(out) else np.nan
    except (TypeError, ValueError):
        return np.nan


def _label(value: Any) -> int:
    text = str(value or "").strip().lower()
    return 1 if text in {"confirmed", "positive", "mine", "1", "true"} else 0


def spatial_block_cv(groups: Sequence[str], y: np.ndarray,
                     *, min_train_groups: int = 2) -> list[tuple[np.ndarray, np.ndarray]]:
    """按 AOI 留一的空间块交叉验证，防相邻图斑空间自相关泄漏。"""
    unique = sorted(set(groups))
    folds: list[tuple[np.ndarray, np.ndarray]] = []
    for g in unique:
        test_idx = np.array([i for i, v in enumerate(groups) if v == g])
        train_idx = np.array([i for i, v in enumerate(groups) if v != g])
        if len(set(groups[i] for i in train_idx)) < min_train_groups:
            continue
        if len(np.unique(y[test_idx])) == 0:
            continue
        folds.append((train_idx, test_idx))
    return folds


def _standardize(x_train: np.ndarray, x_test: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    mu = np.nanmean(x_train, axis=0)
    sd = np.nanstd(x_train, axis=0)
    sd = np.where(sd > 1e-9, sd, 1.0)
    return ((x_train - mu) / sd, (x_test - mu) / sd)


def fit_shrinkage_centroid(x: np.ndarray, y: np.ndarray,
                           *, shrinkage: float = 0.3) -> dict[str, np.ndarray]:
    """收缩类原型：类均值向全局均值收缩，适合小样本高维嵌入。"""
    global_mean = np.nanmean(x, axis=0)
    centroids = {}
    for cls in (0, 1):
        sel = y == cls
        if not sel.any():
            centroids[cls] = global_mean.copy()
            continue
        mean = np.nanmean(x[sel], axis=0)
        centroids[cls] = (1.0 - shrinkage) * mean + shrinkage * global_mean
    return centroids


def predict_centroid(model: dict[str, np.ndarray], x: np.ndarray) -> np.ndarray:
    c1 = np.nan_to_num(model[1], nan=0.0)
    c0 = np.nan_to_num(model[0], nan=0.0)
    # 余弦相似度差：>0 更接近采矿原型；缺失模态按标准化均值 0 处理。
    def cos(a, c):
        a_clean = np.nan_to_num(a, nan=0.0)
        na = np.linalg.norm(a_clean, axis=1)
        nc = np.linalg.norm(c)
        with np.errstate(invalid="ignore", divide="ignore"):
            return (a_clean @ c) / np.maximum(na * nc, 1e-9)

    return cos(x, c1) - cos(x, c0)


def fit_logistic(x: np.ndarray, y: np.ndarray, *, l2: float = 1.0,
                 lr: float = 0.1, epochs: int = 400) -> dict[str, np.ndarray]:
    """强 L2 正则逻辑回归（梯度下降，避免 sklearn 依赖）。"""
    mu = np.nanmean(x, axis=0)
    sd = np.nanstd(x, axis=0)
    sd = np.where(sd > 1e-9, sd, 1.0)
    z = np.nan_to_num((x - mu) / sd, nan=0.0)
    z = np.column_stack([np.ones(len(z)), z])
    w = np.zeros(z.shape[1])
    for _ in range(epochs):
        p = 1.0 / (1.0 + np.exp(-np.clip(z @ w, -30, 30)))
        grad = z.T @ (p - y) / max(len(y), 1) + l2 * np.r_[0.0, w[1:]] / max(len(y), 1)
        w -= lr * grad
    return {"mu": mu, "sd": sd, "w": w}


def predict_logistic(model: dict[str, np.ndarray], x: np.ndarray) -> np.ndarray:
    z = np.nan_to_num((x - model["mu"]) / model["sd"], nan=0.0)
    z = np.column_stack([np.ones(len(z)), z])
    return 1.0 / (1.0 + np.exp(-np.clip(z @ model["w"], -30, 30)))


def average_precision(scores: np.ndarray, y: np.ndarray) -> float | None:
    """PR-AUC（平均精度），只用排序，不依赖阈值。"""
    y = np.asarray(y, dtype=int)
    if y.sum() == 0 or y.sum() == len(y):
        return None
    order = np.argsort(-np.asarray(scores))
    y = y[order]
    tp = np.cumsum(y)
    precision = tp / np.arange(1, len(y) + 1)
    return float(np.sum(precision * y) / y.sum())


def top_k_hit_rate(scores: np.ndarray, y: np.ndarray, k: int = 20) -> float | None:
    y = np.asarray(y, dtype=int)
    if y.sum() == 0:
        return None
    k = min(k, len(y))
    order = np.argsort(-np.asarray(scores))[:k]
    return float(y[order].sum() / min(k, y.sum()))


def evaluate_m1(x: np.ndarray, y: np.ndarray, groups: Sequence[str],
                *, model: str = "centroid") -> dict[str, Any]:
    """M1 空间块 CV 评估；返回 PR-AUC / Top-20 命中率（未校准）。"""
    assert_training_allowed(M1, model)
    folds = spatial_block_cv(groups, y)
    if not folds:
        return {"stage": M1, "folds": 0, "note": "AOI 组数不足，无法做 Spatial Block CV"}
    scores = np.full(len(y), np.nan)
    for train_idx, test_idx in folds:
        xtr, xte = _standardize(x[train_idx], x[test_idx])
        if model == "logistic":
            blob = fit_logistic(xtr, y[train_idx])
            scores[test_idx] = predict_logistic(blob, xte)
        else:
            centroids = fit_shrinkage_centroid(xtr, y[train_idx])
            scores[test_idx] = predict_centroid(centroids, xte)
    mask = np.isfinite(scores)
    return {
        "stage": M1,
        "model": model,
        "folds": len(folds),
        "pr_auc": average_precision(scores[mask], y[mask]),
        "top20_hit_rate": top_k_hit_rate(scores[mask], y[mask], 20),
        "n_scored": int(mask.sum()),
        "note": "未校准排序分；仅用于排序与难负样本压制，不替代物理证据链",
    }


def stage_report(path: str | Path) -> dict[str, Any]:
    """输出当前样本阶段与允许的建模动作，供脚本/API 展示。"""
    counts = read_verified_counts(path)
    stage = counts.stage
    allowed = {
        M0: ["physical_rules", "rule_fusion", "continuous_rank"],
        M1: ["shrinkage_centroid", "regularized_logistic", "spatial_block_cv"],
        M2: ["monotonic_gbdt", "shap", "spatial_block_cv", "temporal_holdout"],
    }[stage]
    return {
        "stage": stage,
        "label": STAGE_LABELS[stage],
        "counts": counts.__dict__,
        "allowed_models": allowed,
        "red_line": {
            M0: "严禁训练监督学习分类器；不报全市准确率/F1",
            M1: "只用于排序与难负样本压制；不输出违法概率",
            M2: "与七族物理规则双轨并跑；显著背离时优先人工复核",
        }[stage],
    }


__all__ = ["M0", "M1", "M2", "STAGE_LABELS", "ModelStageError", "SampleCounts",
           "read_verified_counts", "assert_training_allowed", "load_feature_rows",
           "spatial_block_cv", "fit_shrinkage_centroid", "predict_centroid",
           "fit_logistic", "predict_logistic", "average_precision",
           "top_k_hit_rate", "evaluate_m1", "stage_report"]