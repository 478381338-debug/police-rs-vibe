"""全项目过期数据清理脚本（数量上限 + TTL + 保护集）。

用法：
  .venv\\Scripts\\python.exe scripts\\yantai_prune.py --dry-run
  .venv\\Scripts\\python.exe scripts\\yantai_prune.py --apply
  .venv\\Scripts\\python.exe scripts\\yantai_prune.py --apply --no-db

默认只预演；`--apply` 才真正删除。摘要写入
data/yantai_releases/retention_audit.jsonl，并可在 GET /api/data-status 查看。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import yantai_retention  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="烟台全项目过期数据清理")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true",
                       help="只预演，不删除（默认）")
    group.add_argument("--apply", action="store_true", help="执行删除")
    parser.add_argument("--no-db", action="store_true",
                        help="跳过 warning 库冷备清理")
    parser.add_argument("--summary", action="store_true",
                        help="只打印最近一次清理摘要")
    args = parser.parse_args(argv)

    if args.summary:
        print(json.dumps(yantai_retention.last_summary(),
                         ensure_ascii=False, indent=1, default=str))
        return 0
    summary = yantai_retention.run_all(
        dry_run=not args.apply, include_db=not args.no_db)
    print(json.dumps(summary, ensure_ascii=False, indent=1, default=str))
    return 0 if not summary.get("errors") else 1


if __name__ == "__main__":
    raise SystemExit(main())