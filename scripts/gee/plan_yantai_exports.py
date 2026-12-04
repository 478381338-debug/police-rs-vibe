"""生成烟台 GEE 导出计划（离线可运行，不需要 GEE 账号）。

用法：
  .venv\\Scripts\\python.exe scripts/gee/plan_yantai_exports.py \
      --run-id gee-20261201-plan

输出：
  data/yantai_gee/<run_id>/export_plan.json
  data/yantai_gee/<run_id>/manifest.json   （status=planned）
  data/yantai_gee/runs.json
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.gee import gee_common  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="生成烟台 GEE 导出计划")
    parser.add_argument("--run-id", default=f"gee-{date.today():%Y%m%d}-plan")
    parser.add_argument("--force", action="store_true", help="覆盖同 run_id 的计划文件")
    args = parser.parse_args()

    directory = gee_common.GEE_BASE / args.run_id
    if directory.exists() and not args.force:
        print(f"已存在 {directory}；换 --run-id 或加 --force 覆盖计划文件", file=sys.stderr)
        return 2
    path = gee_common.write_plan(args.run_id)
    plan = path / "export_plan.json"
    aois = gee_common.build_aois()
    print(f"写入 {path}")
    print(f"  陆地 AOI {len(aois['aois'])} 个，河道中心线 {len(aois['rivers'])} 条")
    print(f"  Collection: {', '.join(gee_common.COLLECTIONS.values())}")
    print("  下一步（需 GEE 凭据）：")
    print("    python scripts/gee/export_yantai_land.py --run-id <run_id> --drive-folder yantai-gee")
    print("    python scripts/gee/export_yantai_rivers.py --run-id <run_id> --drive-folder yantai-gee")
    print("    python scripts/gee/export_yantai_viirs.py --run-id <run_id> --candidates <ee_asset_id>")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())