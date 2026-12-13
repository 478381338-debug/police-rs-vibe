"""C06 三组对照：单角色、固定双角色、仅冲突时复核。

用法：
    .venv\\Scripts\\python.exe scripts/run_role_compare.py --out <目录>

只用冻结的合成场景；未接入第二个已授权模型，不输出模型间优劣结论。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import dispute_review  # noqa: E402

SCENARIOS = ROOT / "data" / "dispute_review" / "scenarios.json"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(ROOT / "outputs" / "比赛方案" / "优化验收"
                                             / "cloud-20261213-192308" / "C06"))
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    scenarios = json.loads(SCENARIOS.read_text(encoding="utf-8"))["scenarios"]
    result = dispute_review.evaluate(scenarios)
    result["trigger_detail"] = {
        item["id"]: dispute_review.should_trigger(item) for item in scenarios}
    (out / "role_compare.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"metrics": result["metrics"],
                      "triggers": result["trigger_detail"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
