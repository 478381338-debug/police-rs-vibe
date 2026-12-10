"""L3 原型分数构建 CLI：把 ae_mine_similarity / ae_prototype_margin 写回嵌入表。

前提：手上有一份含 64 维向量的导出（`ae_00..ae_63` 或 `vector`），
由 `scripts/gee/sample_l2_l3_objects.py --keep-vectors` 或
`scripts/gee/export_yantai_object_layers.py` 产生。

用法：
  python scripts/build_ae_prototypes.py \
      --vectors data/yantai_layers/L3_alphaearth_emb/vectors.json \
      --mine-ids mine_a,mine_b,mine_c \
      --negative-ids neg_a,neg_b,neg_c \
      --embedding data/yantai_layers/L3_alphaearth_emb/<ver>/embedding_scores.json \
      --out .tmp/embedding_scores_augmented.json \
      --forbid-id GEE-L-qixia-xxx
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import ae_prototypes  # noqa: E402


def _split(value: str) -> list[str]:
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 AlphaEarth 原型分数")
    parser.add_argument("--vectors", type=Path, required=True,
                        help="含 64 维向量的 JSON（items 或 id→字段）")
    parser.add_argument("--mine-ids", default="", help="矿业原型对象 ID，逗号分隔")
    parser.add_argument("--negative-ids", default="", help="难负原型对象 ID，逗号分隔")
    parser.add_argument("--forbid-id", action="append", default=[],
                        help="禁止参与原型的 ID（盲测/已知点位），可重复")
    parser.add_argument("--holdout-region", action="append", default=[],
                        help="空间留出区 token（默认 qixia/栖霞）")
    parser.add_argument("--embedding", type=Path, default=None,
                        help="待增补的 embedding_scores.json")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    payload = json.loads(args.vectors.read_text(encoding="utf-8"))
    vectors = ae_prototypes.load_vectors(payload)
    if not vectors:
        print("向量表为空或不含 64 维字段（ae_00..ae_63 / vector）", file=sys.stderr)
        return 2
    try:
        built = ae_prototypes.build_prototypes(
            vectors, _split(args.mine_ids), _split(args.negative_ids),
            forbidden_ids=[i for item in args.forbid_id for i in _split(item)],
            holdout_regions=(args.holdout_region or
                             list(ae_prototypes.HOLDOUT_REGION_TOKENS)))
    except ValueError as exc:
        print(f"原型构建失败：{exc}", file=sys.stderr)
        return 2
    scores = ae_prototypes.score_vectors(vectors, built["prototypes"])
    base = {"items": {}}
    if args.embedding and args.embedding.is_file():
        base = json.loads(args.embedding.read_text(encoding="utf-8"))
    doc = ae_prototypes.augment_embedding_scores(base, scores,
                                                 meta=built["meta"])
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(doc, ensure_ascii=False, indent=1),
                        encoding="utf-8")
    margins = [v["ae_prototype_margin"] for v in scores.values()]
    print(json.dumps({
        "objects": len(scores),
        "n_mine": built["meta"]["n_mine"],
        "n_negative": built["meta"]["n_negative"],
        "margin_min": min(margins) if margins else None,
        "margin_max": max(margins) if margins else None,
        "out": str(args.out),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())