"""随真值样本规模演进的双轨建模门禁（方案 §6，方案 3 防泄漏加固）。

严格按 `verified_labels.csv` 样本量分阶段：
- M0（<20）：只允许物理机理与分模态规则，严禁训练监督分类器；
- M1（20–100，且正负各≥10）：收缩类原型 + 强 L2 正则逻辑回归，
  强制分层空间块 CV（整 AOI 留出且每折正负兼备），只用于排序与难负样本压制；
- M2（>=100 且现场核查>=30，另有独立片区正样本、盲测与时空留出硬门禁）：单调约束 GBDT + SHAP。

方案 3 的三层分治标签：
- `geomorph_history`（历史地貌矿迹）与 `compliance_status`（合规属性）不得作为模型目标；
- 监督目标只允许 `window_change`（监测窗内涉矿物理变化）；
- 已知点位/区域编号/候选排名等代理特征必须显式剔除，禁止入模。

任何阶段都不输出违法概率；分数必须标注“未校准排序分”。
"""
from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass, field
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

GEOMORPH_HISTORY_VALUES = ("present", "absent", "unknown")
WINDOW_CHANGE_VALUES = ("change", "no_change", "unknown")
COMPLIANCE_STATUS_VALUES = ("permitted", "boundary_crossing", "unlicensed", "unknown")

# 已知点位/区域编号/历史编号/候选排名等代理特征：直接或间接编码抽样来源，禁止入模。
PROXY_FEATURE_PATTERNS = (
    "known_site", "knownsite", "is_known", "aoi_id", "site_id",
    "hist_site", "historical_site", "stratum", "event_id", "sample_id",
    "rank_score", "evidence_score", "evidence_priority", "priority",
)
# 可疑但非硬禁止：面积可能间接编码“已知大矿点”，只在报告中提示并做消融。
SUSPECT_FEATURE_PATTERNS = ("area_ha", "area_m2")

KNOWN_SITE_STRATA = frozenset({"known_site_ref"})
M2_MIN_TOTAL = 100
M2_MIN_FIELD = 30
M2_MIN_INDEPENDENT_RATIO = 0.30
DEFAULT_EVIDENCE_FILE = "m2_gate_evidence.json"

_LABEL_TARGET = {"confirmed": 1, "positive": 1, "mine": 1, "1": 1, "true": 1,
                 "negative": 0, "false": 0, "0": 0, "control": 0}
_WINDOW_TARGET = {"change": 1, "yes": 1, "true": 1, "1": 1,
                  "no_change": 0, "no": 0, "false": 0, "0": 0}


class ModelStageError(RuntimeError):
    """当前样本量或特征集合不允许执行该建模动作。"""


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "y", "pass", "passed"}


@dataclass
class SampleCounts:
    total: int
    positives: int
    negatives: int
    field_verified: int
    independent_positives: int = 0
    known_site_positives: int = 0
    provenance_unknown_positives: int = 0
    window_change_unknown: int = 0
    blind_test_passed: bool = False
    holdout_reported: bool = False

    @property
    def independent_positive_ratio(self) -> float:
        return self.independent_positives / self.positives if self.positives else 0.0

    @property
    def stage(self) -> str:
        if self.total < 20 or self.positives < 10 or self.negatives < 10:
            return M0
        if m2_gate_status(self)["eligible"]:
            return M2
        return M1


def m2_gate_status(counts: SampleCounts) -> dict[str, Any]:
    """M2 晋级硬门禁：任一条件缺失都锁死在 M1。"""
    conditions = {
        "total_ge_100": counts.total >= M2_MIN_TOTAL,
        "field_verified_ge_30": counts.field_verified >= M2_MIN_FIELD,
        "positives_ge_10": counts.positives >= 10,
        "negatives_ge_10": counts.negatives >= 10,
        "independent_positive_ratio_ge_30pct":
            counts.independent_positive_ratio >= M2_MIN_INDEPENDENT_RATIO,
        "blind_test_passed": bool(counts.blind_test_passed),
        "independent_holdout_reported": bool(counts.holdout_reported),
    }
    blocking = [name for name, ok in conditions.items() if not ok]
    return {
        "eligible": not blocking,
        "conditions": conditions,
        "blocking_reasons": blocking,
        "independent_positive_ratio": round(counts.independent_positive_ratio, 4),
        "independent_positives": counts.independent_positives,
        "known_site_positives": counts.known_site_positives,
        "note": "缺任一条件（含 60 点位盲测与独立时空留出报告）自动锁在 M1。",
    }


def _read_evidence(path: Path | None, labels_path: Path) -> dict[str, Any]:
    candidate = path or labels_path.parent / DEFAULT_EVIDENCE_FILE
    if not candidate.is_file():
        return {}
    try:
        data = json.loads(candidate.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_verified_counts(path: str | Path, *, evidence_path: str | Path | None = None
                         ) -> SampleCounts:
    """读取 verified_labels.csv；缺文件/空表返回全 0（M0）。

    正负计数优先使用 `window_change`（唯一允许的监督目标）；旧表无该列时回退 `label`。
    `compliance_status` 永不参与计数。M2 盲测/留出证据读取同目录 JSON。
    """
    p = Path(path)
    if not p.is_file():
        return SampleCounts(0, 0, 0, 0)
    total = positives = negatives = field = 0
    independent = known_pos = unknown_prov = window_unknown = 0
    try:
        with p.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            has_window = "window_change" in (reader.fieldnames or [])
            has_stratum = "stratum" in (reader.fieldnames or [])
            for row in reader:
                target = _row_target(row, has_window)
                if target is None and not str(row.get("label") or "").strip():
                    continue
                total += 1
                if target is None:
                    window_unknown += 1
                elif target == 1:
                    positives += 1
                else:
                    negatives += 1
                if target is not None:
                    source = str(
                        row.get("truth_source")
                        or row.get("source")
                        or row.get("verify_type")
                        or ""
                    ).lower()
                    # “非现场核查/高分目视复核”不得误计为 field_verified
                    if "非现场" in source or "not_field" in source:
                        pass
                    elif any(token in source for token in
                             ("field", "field_survey", "field_verified", "现场核查",
                              "无人机", "drone")):
                        field += 1
                if target == 1:
                    stratum = str(row.get("stratum") or "").strip() if has_stratum else ""
                    if stratum in KNOWN_SITE_STRATA:
                        known_pos += 1
                    elif stratum:
                        independent += 1
                    else:
                        unknown_prov += 1
    except (OSError, csv.Error):
        return SampleCounts(0, 0, 0, 0)
    evidence = _read_evidence(Path(evidence_path) if evidence_path else None, p)
    return SampleCounts(
        total=total, positives=positives, negatives=negatives, field_verified=field,
        independent_positives=independent, known_site_positives=known_pos,
        provenance_unknown_positives=unknown_prov, window_change_unknown=window_unknown,
        blind_test_passed=_truthy(evidence.get("blind_test_passed")),
        holdout_reported=_truthy(evidence.get("independent_holdout_reported")),
    )


def assert_training_allowed(stage: str, model: str = "supervised") -> None:
    """M0 严禁训练监督学习分类器；M1 只允许轻量原型/线性模型。"""
    if stage == M0:
        raise ModelStageError(
            "verified_count < 20 或正负样本任一类 < 10：M0 只允许物理规则，严禁训练监督学习分类器")
    if stage == M1 and model not in {"centroid", "logistic", "prototype"}:
        raise ModelStageError(f"M1 不允许 {model}；只允许收缩原型/正则逻辑回归")


def is_proxy_feature(name: str) -> bool:
    lowered = str(name or "").strip().lower()
    return any(pattern in lowered for pattern in PROXY_FEATURE_PATTERNS)


def assert_no_proxy_features(feature_cols: Iterable[str]) -> None:
    """已知点/区域编号/历史编号/候选排名代理特征禁止入模。"""
    bad = sorted({str(c) for c in feature_cols if is_proxy_feature(c)})
    if bad:
        raise ModelStageError(f"代理特征禁止入模：{', '.join(bad)}")


def suspect_features(feature_cols: Iterable[str]) -> list[str]:
    out = []
    for col in feature_cols:
        lowered = str(col).lower()
        if any(p in lowered for p in SUSPECT_FEATURE_PATTERNS):
            out.append(str(col))
    return out


def parse_three_layer_labels(row: dict[str, Any]) -> dict[str, Any]:
    """解析三层标签；非法/缺省值统一归 unknown，并返回错误说明。"""
    def _norm(value: Any, allowed: Sequence[str], field_name: str,
              errors: list[str]) -> str:
        text = str(value or "").strip().lower()
        if text in allowed:
            return text
        if text:
            errors.append(f"{field_name}={text!r} 非法")
        return "unknown"

    errors: list[str] = []
    parsed = {
        "geomorph_history": _norm(row.get("geomorph_history"), GEOMORPH_HISTORY_VALUES,
                                  "geomorph_history", errors),
        "window_change": _norm(row.get("window_change"), WINDOW_CHANGE_VALUES,
                               "window_change", errors),
        "compliance_status": _norm(row.get("compliance_status"),
                                   COMPLIANCE_STATUS_VALUES, "compliance_status", errors),
    }
    parsed["errors"] = errors
    return parsed


def training_target(row: dict[str, Any]) -> int | None:
    """唯一允许的监督目标：window_change -> 1/0；unknown 不参与训练。"""
    return _WINDOW_TARGET.get(parse_three_layer_labels(row)["window_change"])


def _row_target(row: dict[str, Any], has_window: bool) -> int | None:
    if has_window:
        return training_target(row)
    return _LABEL_TARGET.get(str(row.get("label") or "").strip().lower())


@dataclass
class FeatureTable:
    """特征表与元数据分离：代理列剔除后入模，known_site 只用于基线拆账。"""
    x: np.ndarray
    y: np.ndarray
    groups: list[str]
    feature_cols: list[str]
    ids: list[str] = field(default_factory=list)
    known_site: np.ndarray | None = None
    raw_rows: list[dict] = field(default_factory=list)
    dropped_proxy: list[str] = field(default_factory=list)
    dropped_non_numeric: list[str] = field(default_factory=list)
    excluded_metadata: list[str] = field(default_factory=list)
    suspect_features: list[str] = field(default_factory=list)
    target_key: str = "window_change"
    notes: list[str] = field(default_factory=list)
    unknown_excluded: int = 0


def load_feature_table(path: str | Path, *, label_key: str = "label",
                       group_key: str = "aoi", target_key: str | None = None,
                       id_key: str = "event_id", known_site_key: str = "known_site",
                       drop_proxy: bool = True) -> FeatureTable:
    """读取特征表并把代理特征、标签元数据与数值特征分离。

    - 目标列默认 `window_change`（存在时），否则回退 `label`；
    - `known_site`（或 `stratum`）只作为拆账元数据，永不入模；
    - 代理特征默认剔除；`drop_proxy=False` 时直接抛错。
    """
    p = Path(path)
    if not p.is_file():
        return FeatureTable(np.zeros((0, 0)), np.zeros(0), [], [])
    with p.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        rows = list(reader)
        fieldnames = list(reader.fieldnames or [])
    if not rows:
        return FeatureTable(np.zeros((0, 0)), np.zeros(0), [], [])

    if target_key is None:
        target_key = "window_change" if "window_change" in fieldnames else label_key
    metadata_keys = {target_key, "geomorph_history", "compliance_status",
                     "stratum", "window_change", "label", known_site_key}
    feature_cols: list[str] = []
    dropped_non_numeric: list[str] = []
    dropped_proxy: list[str] = []
    excluded_metadata = [
        key for key in fieldnames
        if key in metadata_keys or key in {label_key, group_key, id_key, "id",
                                           "event_id", "source"}
    ]
    for key in fieldnames:
        if key in {label_key, group_key, id_key, "id", "event_id", "source"}:
            continue
        if key in metadata_keys:
            continue
        values = [row.get(key) for row in rows]
        if not all(_is_float(v) for v in values if v not in (None, "")):
            dropped_non_numeric.append(key)
            continue
        if is_proxy_feature(key):
            if drop_proxy:
                dropped_proxy.append(key)
                continue
            raise ModelStageError(f"代理特征禁止入模：{key}")
        feature_cols.append(key)

    valid = [i for i, row in enumerate(rows) if _row_target(row, target_key == "window_change"
                                                             or "window_change" in fieldnames) is not None]
    notes: list[str] = []
    if len(valid) < len(rows):
        notes.append(f"排除 {len(rows) - len(valid)} 条 window_change=unknown 样本，不参与训练/评估")
    kept = [rows[i] for i in valid]
    x = np.array([[_float(row.get(c)) for c in feature_cols] for row in kept], dtype="float64")
    if target_key == "window_change" or "window_change" in fieldnames:
        y = np.array([training_target(row) for row in kept], dtype="int8")
    else:
        y = np.array([_label(row.get(label_key)) for row in kept], dtype="int8")
    groups = [str(row.get(group_key) or "unknown") for row in kept]
    ids = [str(row.get(id_key) or "") for row in kept]
    known_site = None
    if known_site_key in fieldnames:
        known_site = np.array([_truthy(row.get(known_site_key)) for row in kept], dtype=bool)
    elif "stratum" in fieldnames:
        known_site = np.array([str(row.get("stratum") or "").strip() in KNOWN_SITE_STRATA
                               for row in kept], dtype=bool)
    return FeatureTable(
        x=x, y=y, groups=groups, feature_cols=feature_cols, ids=ids,
        known_site=known_site, raw_rows=kept, dropped_proxy=dropped_proxy,
        dropped_non_numeric=dropped_non_numeric,
        excluded_metadata=excluded_metadata,
        suspect_features=suspect_features(feature_cols), target_key=target_key,
        notes=notes, unknown_excluded=len(rows) - len(valid),
    )


def load_feature_rows(path: str | Path, *, label_key: str = "label",
                      group_key: str = "aoi") -> tuple[np.ndarray, np.ndarray,
                                                         list[str], list[str]]:
    """兼容旧接口：返回 X/y/groups/列名；代理特征自动剔除。"""
    table = load_feature_table(path, label_key=label_key, group_key=group_key)
    return table.x, table.y, table.groups, table.feature_cols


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


def _label(value: Any) -> int | None:
    text = str(value or "").strip().lower()
    if not text:
        return None
    return _LABEL_TARGET.get(text, 0)


def spatial_block_cv(groups: Sequence[str], y: np.ndarray,
                     *, min_train_groups: int = 2) -> list[tuple[np.ndarray, np.ndarray]]:
    """按 AOI 留一的空间块交叉验证（旧口径，保留用于对照）。

    该函数不保证每个测试折正负兼备；新评估请用 `stratified_spatial_group_cv`。
    """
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


def stratified_spatial_group_cv(groups: Sequence[str], y: np.ndarray,
                                *, n_splits: int = 5
                                ) -> list[tuple[np.ndarray, np.ndarray]]:
    """分层空间分块折分：整组留出，且每折尽量正负兼备。

    以“含正样本的组”为分层单元，先把正样本组轮转到各折，再把纯负组按总量
    补到最轻的折；因此不会出现旧口径里 8/10 单类折的虚高拼池。
    """
    y = np.asarray(y, dtype=int)
    groups = [str(g) for g in groups]
    unique = sorted(set(groups))
    if len(unique) < 2:
        return []
    pos_by_group = {g: int(y[[i for i, v in enumerate(groups) if v == g]].sum())
                    for g in unique}
    total_by_group = {g: sum(1 for v in groups if v == g) for g in unique}
    pos_groups = [g for g in unique if pos_by_group[g] > 0]
    neg_groups = [g for g in unique if pos_by_group[g] == 0]
    if not pos_groups or not neg_groups:
        return []
    k = min(n_splits, len(pos_groups))
    if k < 2:
        return []
    fold_groups: list[list[str]] = [[] for _ in range(k)]
    fold_pos = [0] * k
    fold_total = [0] * k
    for g in sorted(pos_groups, key=lambda x: (-pos_by_group[x], -total_by_group[x])):
        target = min(range(k), key=lambda i: (fold_pos[i], fold_total[i], i))
        fold_groups[target].append(g)
        fold_pos[target] += pos_by_group[g]
        fold_total[target] += total_by_group[g]
    for g in sorted(neg_groups, key=lambda x: (-total_by_group[x], x)):
        target = min(range(k), key=lambda i: (fold_total[i], fold_pos[i], i))
        fold_groups[target].append(g)
        fold_total[target] += total_by_group[g]
    folds: list[tuple[np.ndarray, np.ndarray]] = []
    for held in fold_groups:
        held_set = set(held)
        test_idx = np.array([i for i, g in enumerate(groups) if g in held_set])
        train_idx = np.array([i for i, g in enumerate(groups) if g not in held_set])
        if len(test_idx) == 0 or len(train_idx) == 0:
            continue
        folds.append((train_idx, test_idx))
    return folds


def fold_diagnostics(groups: Sequence[str], y: np.ndarray,
                     folds: Sequence[tuple[np.ndarray, np.ndarray]]) -> dict[str, Any]:
    """逐折正负构成与单类折计数；单类折必须显式告警而非静默拼池。"""
    y = np.asarray(y, dtype=int)
    details = []
    for i, (train_idx, test_idx) in enumerate(folds):
        details.append({
            "fold": i,
            "test_groups": sorted({str(groups[j]) for j in test_idx}),
            "n_test": int(len(test_idx)),
            "n_train": int(len(train_idx)),
            "test_positives": int(y[test_idx].sum()),
            "test_negatives": int(len(test_idx) - y[test_idx].sum()),
            "train_positives": int(y[train_idx].sum()),
            "train_negatives": int(len(train_idx) - y[train_idx].sum()),
        })
    single = [d["fold"] for d in details if d["test_positives"] == 0 or d["test_negatives"] == 0]
    return {"n_folds": len(details), "single_class_folds": single,
            "single_class_fold_count": len(single), "folds": details}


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
    """PR-AUC（平均精度），只用排序，不依赖阈值。

    并列分数按一个阈值整体结算（与 sklearn `average_precision_score` 一致），
    避免样例顺序决定 AP 的假象——已知点指示变量的 AP 因此稳定为 0.9333。
    """
    y = np.asarray(y, dtype=int)
    s = np.asarray(scores, dtype=float)
    if y.sum() == 0 or y.sum() == len(y):
        return None
    order = np.argsort(-s, kind="mergesort")
    s_sorted = s[order]
    y_sorted = y[order]
    tp = np.cumsum(y_sorted)
    fp = np.cumsum(1 - y_sorted)
    # 每个并列分数组的最后一个位置
    cut = np.r_[np.where(np.diff(s_sorted) != 0)[0], len(s_sorted) - 1]
    precision = tp[cut] / np.maximum(tp[cut] + fp[cut], 1)
    recall = tp[cut] / y.sum()
    return float(np.sum(np.diff(np.r_[0.0, recall]) * precision))


def top_k_metrics(scores: np.ndarray, y: np.ndarray, k: int) -> dict[str, Any]:
    y = np.asarray(y, dtype=int)
    n_pos = int(y.sum())
    k_eff = min(k, len(y))
    if n_pos == 0 or k_eff == 0:
        return {"k": k, "hits": 0, "precision": None, "recall": None}
    order = np.argsort(-np.asarray(scores))[:k_eff]
    hits = int(y[order].sum())
    return {"k": k, "hits": hits, "precision": hits / k_eff,
            "recall": hits / min(k_eff, n_pos)}


def top_k_hit_rate(scores: np.ndarray, y: np.ndarray, k: int = 20) -> float | None:
    """兼容旧接口：Top-k 召回率。"""
    return top_k_metrics(scores, y, k)["recall"]


def _cv_scores(x: np.ndarray, y: np.ndarray,
               folds: Sequence[tuple[np.ndarray, np.ndarray]],
               model: str) -> np.ndarray:
    scores = np.full(len(y), np.nan)
    for train_idx, test_idx in folds:
        xtr, xte = _standardize(x[train_idx], x[test_idx])
        if model == "logistic":
            blob = fit_logistic(xtr, y[train_idx])
            scores[test_idx] = predict_logistic(blob, xte)
        else:
            centroids = fit_shrinkage_centroid(xtr, y[train_idx])
            scores[test_idx] = predict_centroid(centroids, xte)
    return scores


def _evaluate_subset(x: np.ndarray, y: np.ndarray, groups: Sequence[str], mask: np.ndarray,
                     *, model: str, n_splits: int, cv: str) -> dict[str, Any]:
    sub_y = y[mask]
    if mask.sum() == 0 or sub_y.sum() == 0 or (sub_y == 0).sum() == 0:
        return {"ap": None, "n": int(mask.sum()), "n_positives": int(sub_y.sum()),
                "note": "子集不含正负两类，无法评估"}
    sub_groups = [g for g, keep in zip(groups, mask) if keep]
    sub_x = x[mask]
    folds = (stratified_spatial_group_cv(sub_groups, sub_y, n_splits=n_splits)
             if cv == "stratified" else spatial_block_cv(sub_groups, sub_y))
    if not folds:
        return {"ap": None, "n": int(mask.sum()), "n_positives": int(sub_y.sum()),
                "note": "子集空间组不足以形成正负兼备折"}
    scores = _cv_scores(sub_x, sub_y, folds, model)
    return {"ap": average_precision(scores, sub_y), "n": int(mask.sum()),
            "n_positives": int(sub_y.sum()), "folds": len(folds)}


def evaluate_m1(x: np.ndarray, y: np.ndarray, groups: Sequence[str],
                *, model: str = "centroid", known_site: Sequence[bool] | np.ndarray | None = None,
                n_splits: int = 5, cv: str = "stratified") -> dict[str, Any]:
    """M1 评估：分层空间块 CV + 全样本/已知点外双基线（未校准排序分）。

    - `all_samples_retrospective_ap`：含已知历史点的探索指标，禁止当作泛化能力；
    - `out_of_known_sites_ap`：剔除已知老矿点后的真新增泛化指标；无独立正样本时为 None；
    - `known_site_indicator_ap`：仅用“是否落在已知点”排序的泄漏基线（应被显著低于）。
    """
    assert_training_allowed(M1, model)
    y = np.asarray(y, dtype=int)
    cv = "stratified" if cv not in {"stratified", "leave_one_group"} else cv
    folds = (stratified_spatial_group_cv(groups, y, n_splits=n_splits)
             if cv == "stratified" else spatial_block_cv(groups, y))
    if not folds:
        return {"stage": M1, "folds": 0, "note": "空间组不足，无法形成正负兼备的空间折"}
    diag = fold_diagnostics(groups, y, folds)
    scores = _cv_scores(x, y, folds, model)
    mask = np.isfinite(scores)
    warnings: list[str] = []
    if diag["single_class_fold_count"]:
        warnings.append(f"{diag['single_class_fold_count']}/{diag['n_folds']} 折为单类折，"
                        "其 PR-AUC 不可解释；请改用分层空间折分或扩大正负覆盖")
    all_ap = average_precision(scores[mask], y[mask])
    metrics = {k: top_k_metrics(scores[mask], y[mask], k) for k in (5, 20)}
    result: dict[str, Any] = {
        "stage": M1,
        "model": model,
        "cv": cv,
        "folds": len(folds),
        "fold_diagnostics": diag,
        "all_samples_retrospective_ap": all_ap,
        "pr_auc": all_ap,  # 兼容旧字段
        "p_at_5": metrics[5]["precision"],
        "p_at_20": metrics[20]["precision"],
        "r_at_20": metrics[20]["recall"],
        "top20_hit_rate": metrics[20]["recall"],  # 兼容旧字段（旧定义为召回）
        "top20_hits": metrics[20]["hits"],
        "n_scored": int(mask.sum()),
        "target": "window_change",
        "warnings": warnings,
        "note": "未校准排序分；仅用于排序与难负样本压制，不替代物理证据链",
    }
    if known_site is not None:
        known = np.asarray(known_site, dtype=bool)
        if len(known) != len(y):
            raise ModelStageError("known_site 长度与样本不一致")
        result["known_site_indicator_ap"] = average_precision(
            known.astype(float), y)
        result["known_site_positives"] = int((known & (y == 1)).sum())
        result["out_of_known_sites"] = _evaluate_subset(
            x, y, groups, ~known, model=model, n_splits=n_splits, cv=cv)
        result["out_of_known_sites_ap"] = result["out_of_known_sites"]["ap"]
        if result["out_of_known_sites_ap"] is None:
            warnings.append("已知点之外无正负兼备样本：真新增泛化 AP 不可计算，"
                            "当前 AP 只能作为已知点回顾性探索指标")
    return result


def stage_report(path: str | Path, *, evidence_path: str | Path | None = None
                 ) -> dict[str, Any]:
    """输出当前样本阶段、允许动作、M2 硬门禁与偏差告警，供脚本/API 展示。"""
    counts = read_verified_counts(path, evidence_path=evidence_path)
    stage = counts.stage
    gate = m2_gate_status(counts)
    allowed = {
        M0: ["physical_rules", "rule_fusion", "continuous_rank"],
        M1: ["shrinkage_centroid", "regularized_logistic", "stratified_spatial_group_cv"],
        M2: ["monotonic_gbdt", "shap", "stratified_spatial_group_cv", "temporal_holdout"],
    }[stage]
    warnings: list[str] = []
    if counts.positives and counts.independent_positives == 0:
        warnings.append(
            f"{counts.positives}/{counts.positives} 正样本落在已知历史点位；"
            "out_of_known_sites AP 不可计算，现有 AP 只能作为回顾性探索指标")
    if counts.field_verified == 0:
        warnings.append("field_verified=0：无现场/无人机核验，M2 强制锁定")
    if counts.window_change_unknown:
        warnings.append(f"{counts.window_change_unknown} 条样本 window_change=unknown，不参与监督")
    if counts.total and not counts.blind_test_passed:
        warnings.append("60 点位×时相盲测未通过：M2 强制锁定")
    if not counts.holdout_reported:
        warnings.append("独立时空留出报告缺失：M2 强制锁定")
    schema_detected = _detected_label_schema(Path(path))
    return {
        "stage": stage,
        "label": STAGE_LABELS[stage],
        "counts": counts.__dict__ | {"independent_positive_ratio":
                                     round(counts.independent_positive_ratio, 4)},
        "m2_gate": gate,
        "label_schema": schema_detected,
        "allowed_models": allowed,
        "warnings": warnings,
        "red_line": {
            M0: "严禁训练监督学习分类器；不报全市准确率/F1",
            M1: "只用于排序与难负样本压制；不输出违法概率；不得把已知点回顾性 AP 当泛化能力",
            M2: "与七族物理规则双轨并跑；显著背离时优先人工复核",
        }[stage],
    }


def _detected_label_schema(path: Path) -> dict[str, bool]:
    if not path.is_file():
        return {"three_layer": False, "window_change": False, "stratum": False}
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            names = set(csv.DictReader(fh).fieldnames or [])
    except (OSError, csv.Error):
        return {"three_layer": False, "window_change": False, "stratum": False}
    three = {"geomorph_history", "window_change", "compliance_status"} <= names
    return {"three_layer": three, "window_change": "window_change" in names,
            "stratum": "stratum" in names}


__all__ = ["M0", "M1", "M2", "STAGE_LABELS", "ModelStageError", "SampleCounts",
           "GEOMORPH_HISTORY_VALUES", "WINDOW_CHANGE_VALUES", "COMPLIANCE_STATUS_VALUES",
           "PROXY_FEATURE_PATTERNS", "KNOWN_SITE_STRATA",
           "read_verified_counts", "m2_gate_status", "assert_training_allowed",
           "is_proxy_feature", "assert_no_proxy_features", "suspect_features",
           "parse_three_layer_labels", "training_target", "FeatureTable",
           "load_feature_table", "load_feature_rows", "spatial_block_cv",
           "stratified_spatial_group_cv", "fold_diagnostics",
           "fit_shrinkage_centroid", "predict_centroid", "fit_logistic",
           "predict_logistic", "average_precision", "top_k_metrics",
           "top_k_hit_rate", "evaluate_m1", "stage_report"]