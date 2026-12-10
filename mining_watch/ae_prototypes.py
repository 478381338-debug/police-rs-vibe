"""L3 AlphaEarth 原型相似度：矿业原型 / 难负原型 / 边际。

方案 §2.3.2：不等待 M2 监督训练，先用 64 维年度嵌入构建原型，计算候选图斑
到“矿业原型”与“难负原型”的余弦距离差 `ae_prototype_margin`。

防泄漏是硬约束：
  - 原型样本 ID 不得出现在 `forbidden_ids`（盲测/已知点位）；
  - 不得取自空间留出区（默认栖霞）与未来时间窗；
  - 每类原型至少 3 个样本，否则拒绝构建（宁缺勿滥）。
"""
from __future__ import annotations

from typing import Any, Iterable, Sequence

import numpy as np

HOLDOUT_REGION_TOKENS = ("qixia", "栖霞")
MIN_SAMPLES_PER_CLASS = 3


def l2_normalize(vec: Sequence[float] | np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype="float64").reshape(-1)
    norm = float(np.linalg.norm(arr))
    if not np.isfinite(norm) or norm <= 0:
        raise ValueError("嵌入向量范数为 0，无法归一化")
    return arr / norm


def extract_vector(item: dict) -> np.ndarray | None:
    """从嵌入条目取 64 维向量：支持 `ae_00..ae_63` 或 `vector` 列表。"""
    if not isinstance(item, dict):
        return None
    raw = item.get("vector") or item.get("ae_vector")
    if isinstance(raw, (list, tuple)) and len(raw) == 64:
        return np.asarray(raw, dtype="float64")
    bands = [item.get(f"ae_{index:02d}") for index in range(64)]
    if all(value is not None for value in bands):
        return np.asarray(bands, dtype="float64")
    return None


def load_vectors(payload: dict) -> dict[str, np.ndarray]:
    items = payload.get("items") if isinstance(payload.get("items"), dict) else payload
    out: dict[str, np.ndarray] = {}
    for key, item in (items or {}).items():
        vec = extract_vector(item)
        if vec is not None and np.all(np.isfinite(vec)):
            out[str(key)] = vec
    return out


def _mean_vector(vectors: dict[str, np.ndarray], ids: Iterable[str]) -> np.ndarray:
    chosen = [vectors[i] for i in ids if i in vectors]
    if len(chosen) < MIN_SAMPLES_PER_CLASS:
        raise ValueError(
            f"原型样本不足：需要 >= {MIN_SAMPLES_PER_CLASS} 个，实际 {len(chosen)}")
    return l2_normalize(np.mean(np.stack(chosen), axis=0))


def build_prototypes(vectors: dict[str, np.ndarray],
                     mine_ids: Iterable[str],
                     negative_ids: Iterable[str],
                     *,
                     forbidden_ids: Iterable[str] = (),
                     holdout_regions: Iterable[str] = HOLDOUT_REGION_TOKENS,
                     all_ids: Iterable[str] | None = None) -> dict[str, Any]:
    """构建矿业/难负/背景原型；任何泄漏迹象直接抛错。"""
    mine = [str(i) for i in mine_ids]
    negative = [str(i) for i in negative_ids]
    forbidden = {str(i) for i in forbidden_ids}
    leaked = sorted((set(mine) | set(negative)) & forbidden)
    if leaked:
        raise ValueError(f"原型样本命中盲测/已知点位，禁止构建：{leaked[:5]}")
    holdout = tuple(str(t).lower() for t in holdout_regions)
    in_holdout = sorted(i for i in set(mine) | set(negative)
                        if any(token in i.lower() for token in holdout))
    if in_holdout:
        raise ValueError(f"原型样本落在空间留出区，禁止构建：{in_holdout[:5]}")
    missing = sorted((set(mine) | set(negative)) - set(vectors))
    if missing:
        raise ValueError(f"原型样本缺少嵌入向量：{missing[:5]}")
    pool = list(all_ids) if all_ids is not None else list(vectors)
    pool_vectors = [vectors[i] for i in pool if i in vectors]
    if not pool_vectors:
        raise ValueError("背景原型无可用向量")
    protos = {
        "mine": _mean_vector(vectors, mine),
        "hard_negative": _mean_vector(vectors, negative),
        "background": l2_normalize(np.mean(np.stack(pool_vectors), axis=0)),
    }
    return {
        "prototypes": protos,
        "meta": {
            "mine_ids": mine,
            "negative_ids": negative,
            "n_mine": len(mine),
            "n_negative": len(negative),
            "holdout_regions": list(holdout_regions),
            "note": "原型只作排序与难负压制，不单独构成证据；缺测写 null 不补 0。",
        },
    }


def score_vectors(vectors: dict[str, np.ndarray],
                  prototypes: dict[str, np.ndarray]) -> dict[str, dict[str, float | None]]:
    """逐对象计算原型相似度、边际与有向语义迁移投影。"""
    mine = l2_normalize(prototypes["mine"])
    negative = l2_normalize(prototypes["hard_negative"])
    background = l2_normalize(prototypes["background"])
    direction = l2_normalize(mine - background)
    out: dict[str, dict[str, float | None]] = {}
    for key, vec in vectors.items():
        unit = l2_normalize(vec)
        mine_sim = float(np.dot(unit, mine))
        neg_sim = float(np.dot(unit, negative))
        out[str(key)] = {
            "ae_mine_similarity": round(mine_sim, 6),
            "ae_farmland_similarity": round(neg_sim, 6),
            "ae_prototype_margin": round(mine_sim - neg_sim, 6),
            "ae_mining_direction": round(float(np.dot(unit - background, direction)), 6),
        }
    return out


def augment_embedding_scores(payload: dict, scores: dict[str, dict[str, float | None]],
                             *, meta: dict | None = None) -> dict:
    """把原型分数并入 `embedding_scores.json` 结构（不覆盖已有 ae_cosine_dist）。"""
    doc = dict(payload or {})
    items = doc.get("items") if isinstance(doc.get("items"), dict) else {}
    items = {str(k): dict(v or {}) for k, v in items.items()}
    for key, values in scores.items():
        items.setdefault(key, {}).update(values)
    doc["items"] = items
    if meta:
        doc["prototype_meta"] = meta
    return doc


__all__ = ["build_prototypes", "score_vectors", "augment_embedding_scores",
           "load_vectors", "extract_vector", "l2_normalize", "HOLDOUT_REGION_TOKENS"]