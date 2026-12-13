"""生成隔离演示用的更正资料存储与合成事件（只含合成网格，不含真实数据）。

用法：
    .venv\\Scripts\\python.exe scripts/seed_material_demo.py
    .venv\\Scripts\\python.exe scripts/seed_material_demo.py --out .tmp/demo/store.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import material_impact  # noqa: E402

FIXTURE = (ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"
           / "02_更正回放输入.json")
DEFAULT_OUT = ROOT / "data" / "material_impact" / "store.json"


def main() -> int:
    parser = argparse.ArgumentParser(description="生成更正资料演示存储")
    parser.add_argument("--fixture", default=str(FIXTURE))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args()

    fixture = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
    result = material_impact.seed_demo_store(fixture, Path(args.out))
    print(json.dumps({
        "store": result["store"],
        "demo_events": result["demo_events"],
        "revisions": result["revisions"],
        "receipts": [{"change_id": item["change_id"], "status": item["status"]}
                     for item in result["receipts"]],
        "synthetic": True,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
