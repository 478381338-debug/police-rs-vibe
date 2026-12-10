"""L3 原型相似度：构建、打分与防泄漏。"""
from __future__ import annotations

import numpy as np
import pytest

from mining_watch import ae_prototypes as ap


def _vectors() -> dict[str, np.ndarray]:
    rng = np.random.default_rng(7)
    vecs: dict[str, np.ndarray] = {}
    for i in range(4):
        vecs[f"mine{i}"] = np.ones(64) * (1.0 + i * 0.01)
    for i in range(4):
        vecs[f"neg{i}"] = np.r_[np.zeros(32), np.ones(32)] * (1.0 + i * 0.01)
    for i in range(4):
        vecs[f"other{i}"] = rng.normal(size=64)
    return vecs


def test_margin_separates_mine_from_negative():
    vecs = _vectors()
    built = ap.build_prototypes(
        vecs, [f"mine{i}" for i in range(4)], [f"neg{i}" for i in range(4)])
    scores = ap.score_vectors(vecs, built["prototypes"])
    assert scores["mine0"]["ae_prototype_margin"] > 0
    assert scores["neg0"]["ae_prototype_margin"] < 0
    assert scores["mine0"]["ae_mine_similarity"] > scores["neg0"]["ae_mine_similarity"]


def test_forbidden_ids_block_build():
    with pytest.raises(ValueError, match="盲测/已知点位"):
        ap.build_prototypes(_vectors(), ["mine0", "mine1", "mine2"],
                            ["neg0", "neg1", "neg2"], forbidden_ids=["mine1"])


def test_holdout_region_blocks_build():
    vecs = _vectors()
    vecs.update({"GEE-L-qixia-a": np.ones(64), "GEE-L-qixia-b": np.ones(64) * 2,
                 "GEE-L-qixia-c": np.ones(64) * 3})
    with pytest.raises(ValueError, match="空间留出区"):
        ap.build_prototypes(vecs, ["GEE-L-qixia-a", "GEE-L-qixia-b",
                                   "GEE-L-qixia-c"],
                            ["neg0", "neg1", "neg2"])


def test_insufficient_samples_rejected():
    with pytest.raises(ValueError, match="原型样本不足"):
        ap.build_prototypes(_vectors(), ["mine0", "mine1"], ["neg0", "neg1", "neg2"])


def test_missing_vectors_rejected():
    with pytest.raises(ValueError, match="缺少嵌入向量"):
        ap.build_prototypes(_vectors(), ["mine0", "mine1", "nope"],
                            ["neg0", "neg1", "neg2"])


def test_extract_vector_accepts_band_fields_and_augment():
    item = {f"ae_{i:02d}": float(i) for i in range(64)}
    vec = ap.extract_vector(item)
    assert vec is not None and vec.shape == (64,)
    doc = ap.augment_embedding_scores(
        {"items": {"A": {"ae_cosine_dist": 0.1}}},
        {"A": {"ae_prototype_margin": 0.2}}, meta={"n_mine": 3})
    assert doc["items"]["A"]["ae_cosine_dist"] == 0.1
    assert doc["items"]["A"]["ae_prototype_margin"] == 0.2
    assert doc["prototype_meta"]["n_mine"] == 3
