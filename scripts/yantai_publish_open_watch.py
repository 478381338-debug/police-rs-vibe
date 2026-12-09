"""Phase 3 CLI：把 Phase 2 产物组装成发布包并入库。

`--dry-run` 只构建与门禁校验，不写版本目录、不动 LATEST/数据库。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_publish_open_watch.py --aoi mining_belt --dry-run
  ... --aoi mining_belt
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import open_watch_job  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--aoi", default="mining_belt")
    parser.add_argument("--base", default=str(open_watch_job.OUT_BASE))
    parser.add_argument("--run-id", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-empty", action="store_true")
    args = parser.parse_args()

    run_id = args.run_id or (
        f"yt-nrt-{datetime.now().strftime('%Y%m%d-%H%M%S')}-openw")
    try:
        result = open_watch_job.publish_from_files(
            args.aoi, Path(args.base), run_id=run_id,
            dry_run=args.dry_run, allow_empty=args.allow_empty)
    except FileNotFoundError as exc:
        raise SystemExit(str(exc)) from exc
    if args.dry_run:
        gate = result["gate"]
        print(json.dumps({
            "dry_run": True, "run_id": result["run_id"],
            "candidates": result["candidates"], "events": result["events"],
            "synced_events": result["synced_events"],
            "synced_ids": result["synced_ids"],
            "observations": result["observations"],
            "source_as_of": result["source_as_of"],
            "gate": {"ok": gate["ok"], "errors": gate["errors"],
                     "warnings": gate["warnings"], "counts": gate["counts"]},
        }, ensure_ascii=False, indent=1))
        if not gate["ok"]:
            raise SystemExit(2)
        return
    print(json.dumps({
        "ok": result.get("ok"), "run_id": result.get("run_id"),
        "directory": result.get("directory"),
        "synced_events": result.get("synced_events"),
        "gate": (result.get("gate") or {}).get("ok"),
        "errors": result.get("errors"),
        "checksums": len(result.get("checksums") or {}),
    }, ensure_ascii=False, indent=1))
    if not result.get("ok"):
        raise SystemExit(2)


if __name__ == "__main__":
    main()