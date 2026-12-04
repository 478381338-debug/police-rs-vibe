"""样本阶段门禁 CLI：读取 verified_labels.csv，输出 M0/M1/M2 与允许动作。

用法：
  python scripts/yantai_model_gate.py
  python scripts/yantai_model_gate.py --features data/yantai_samples/features.csv \
      --model centroid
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="遥感预警模型样本阶段门禁")
    parser.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    parser.add_argument("--features", type=Path, default=None,
                        help="可选 CSV：含 label/aoi 列与数值特征列")
    parser.add_argument("--model", choices=["centroid", "logistic"],
                        default="centroid")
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
        x, y, groups, cols = model_stage.load_feature_rows(args.features)
        if x.size == 0:
            print(f"特征表为空或无数值列：{args.features}", file=sys.stderr)
            return 2
        result = model_stage.evaluate_m1(x, y, groups, model=args.model)
        result["features"] = cols
        report["m1_evaluation"] = result
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())