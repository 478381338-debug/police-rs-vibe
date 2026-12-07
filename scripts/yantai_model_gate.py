"""样本阶段门禁 CLI：读取 verified_labels.csv，输出 M0/M1/M2、M2 硬门禁与双基线。

用法：
  python scripts/yantai_model_gate.py
  python scripts/yantai_model_gate.py --features data/yantai_samples/features_m1.csv \
      --model centroid
  python scripts/yantai_model_gate.py --features ... --cv leave_one_group  # 旧口径对照
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import model_stage  # noqa: E402

DEFAULT_LABELS = ROOT / "data" / "yantai_samples" / "verified_labels.csv"
# 2026-12-06 生成时 42 条（14/28）旧 10 折实测值，仅作偏差披露；方案 1 隔离 5 条
# 河道负样本后 live 为 37 条，旧 10 折对照为 0.8434/0.7587（8/10 单类折）。
LEGACY_REFERENCE_42_PRE_QUARANTINE = {
    "centroid": {"pr_auc": 0.8204, "p_at_20": 0.55, "r_at_20": 0.7857, "folds": 10,
                 "single_class_folds": 8},
    "logistic": {"pr_auc": 0.7556, "p_at_20": 0.55, "r_at_20": 0.7857, "folds": 10,
                 "single_class_folds": 8},
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="遥感预警模型样本阶段门禁")
    parser.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    parser.add_argument("--features", type=Path, default=None,
                        help="可选 CSV：含 window_change/label、aoi、known_site 与数值特征列")
    parser.add_argument("--model", choices=["centroid", "logistic"],
                        default="centroid")
    parser.add_argument("--cv", choices=["stratified", "leave_one_group"],
                        default="stratified", help="stratified=分层空间折分（默认）；"
                                                  "leave_one_group=旧 10 折对照口径")
    args = parser.parse_args(argv)

    report = model_stage.stage_report(args.labels)
    if args.features is not None:
        counts = model_stage.read_verified_counts(args.labels)
        stage = counts.stage
        if stage == model_stage.M0:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            print("\nM0：拒绝训练监督模型；请先完成高分/现场复核入库。",
                  file=sys.stderr)
            return 2
        table = model_stage.load_feature_table(args.features)
        if table.x.size == 0:
            print(f"特征表为空或无数值列：{args.features}", file=sys.stderr)
            return 2
        result = model_stage.evaluate_m1(
            table.x, table.y, table.groups, model=args.model,
            known_site=table.known_site, cv=args.cv)
        result["features"] = table.feature_cols
        result["dropped_proxy_features"] = table.dropped_proxy
        result["excluded_metadata"] = table.excluded_metadata
        result["suspect_features"] = table.suspect_features
        result["known_site_definition"] = "stratum == known_site_ref"
        result["legacy_10fold_42samples_pre_quarantine"] = \
            LEGACY_REFERENCE_42_PRE_QUARANTINE[args.model]
        report["m1_evaluation"] = result
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())