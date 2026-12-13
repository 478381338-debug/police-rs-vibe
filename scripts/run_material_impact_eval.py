"""R02 更正影响两阶段评测：先冻结 actual，再独立评分。

用法：
    python scripts/run_material_impact_eval.py --stage compute --out <目录>
    python scripts/run_material_impact_eval.py --stage grade --out <目录>

compute 只加载 02；grade 才加载 03（判分表），两个阶段必须分开进程执行。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import material_impact  # noqa: E402

PLAN = ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", choices=["compute", "grade"], required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    if args.stage == "compute":
        fixture = json.loads((PLAN / "02_更正回放输入.json").read_text(encoding="utf-8"))
        actual = material_impact.replay_sequences(fixture)
        text = json.dumps(actual, ensure_ascii=False, indent=2)
        payload = text.encode("utf-8")
        (out / "impact_actual.json").write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        (out / "impact_actual.sha256").write_text(digest + "\n", encoding="utf-8")
        print(json.dumps({"stage": "compute", "sequences": len(actual["results"]),
                          "sha256": digest}, ensure_ascii=False))
        return 0

    actual_path = out / "impact_actual.json"
    if not actual_path.exists():
        raise SystemExit("缺少 impact_actual.json，先运行 compute")
    frozen = (out / "impact_actual.sha256").read_text(encoding="utf-8").strip()
    current = hashlib.sha256(actual_path.read_bytes()).hexdigest()
    if frozen != current:
        raise SystemExit("impact_actual.json 与冻结摘要不一致，拒绝评分")
    actual = json.loads(actual_path.read_text(encoding="utf-8"))
    oracle = json.loads((PLAN / "03_仅供评分_禁止入模.json").read_text(encoding="utf-8"))
    diffs = material_impact.assert_replay(actual, oracle)
    (out / "impact_diff.json").write_text(json.dumps({
        "schema": "impact-diff-v1",
        "oracle_match": not diffs,
        "diffs": diffs,
        "actual_sha256": current,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"stage": "grade", "oracle_match": not diffs,
                      "diffs": len(diffs)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
