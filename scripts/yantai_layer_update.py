"""烟台多源图层槽位统一命令行。

用法：
  python scripts/yantai_layer_update.py --list
  python scripts/yantai_layer_update.py --refresh --source cdse --slots L1_optical_change,L4_sar_insar
  python scripts/yantai_layer_update.py --refresh --source gee
  python scripts/yantai_layer_update.py --slot L7_highres_verify --from-dir data/yantai_gscloud/inbox/gf20261203
  python scripts/yantai_layer_update.py --slot auto --from-dir data/yantai_gee/inbox/bundle
  python scripts/yantai_layer_update.py --export-gscloud out/procurement_aoi.zip
  python scripts/yantai_layer_update.py --rollback L1_optical_change --version 20261203-160000-gee
  python scripts/yantai_layer_update.py --diff yt-nrt-20261203-170000-layers-ab12 yt-nrt-20261202-185937-cdse

所有写操作先过 Pre-Gate；失败时退出码非 0，旧版本不移动。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import yantai_layer_pipeline as pipeline  # noqa: E402
from app import yantai_layers  # noqa: E402
from app import yantai_release  # noqa: E402


def _print(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=1, default=str))


def _wait(job: dict, timeout: int = 900) -> dict:
    job_id = job.get("job_id")
    deadline = time.time() + timeout
    while time.time() < deadline:
        item = pipeline.job(job_id)
        if not item:
            return {"ok": False, "error": f"任务不存在：{job_id}"}
        if item.get("status") != "running":
            return item
        time.sleep(1.0)
    return {"ok": False, "error": f"任务超时：{job_id}"}


def _slots(value: str | None) -> list[str] | None:
    if not value:
        return None
    return [part.strip() for part in value.split(",") if part.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="烟台多源图层槽位热替换")
    parser.add_argument("--list", action="store_true", help="查看 L1–L8 状态")
    parser.add_argument("--refresh", action="store_true", help="在线/收件箱更新")
    parser.add_argument("--source", default="cdse", choices=["cdse", "gee", "gscloud"])
    parser.add_argument("--slots", default=None, help="逗号分隔槽位；缺省为全部")
    parser.add_argument("--slot", default=None, help="单槽位或 auto（联合包）")
    parser.add_argument("--from-dir", default=None, help="本地目录或 zip")
    parser.add_argument("--date-from", default=None)
    parser.add_argument("--date-to", default=None)
    parser.add_argument("--data-date", default=None, help="数据日期 YYYY-MM-DD")
    parser.add_argument("--manifest", default=None, help="manifest JSON 文件或 JSON 字符串")
    parser.add_argument("--no-reanalyze", action="store_true", help="只入槽不重算")
    parser.add_argument("--export-gscloud", default=None, help="输出高分检索包 zip 路径")
    parser.add_argument("--rollback", default=None, choices=list(yantai_layers.SLOT_IDS))
    parser.add_argument("--version", default=None)
    parser.add_argument("--diff", nargs=2, metavar=("RUN_ID", "PREV_RUN_ID"))
    args = parser.parse_args(argv)

    if args.list:
        _print(yantai_layers.layers_overview())
        return 0
    if args.export_gscloud:
        payload, filename = pipeline.build_procurement_package(20)
        target = Path(args.export_gscloud)
        if not target.is_absolute():
            target = ROOT / target
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        _print({"ok": True, "path": str(target), "filename": filename,
                "bytes": len(payload)})
        return 0
    if args.rollback:
        if not args.version:
            parser.error("--rollback 需要 --version")
        _print(yantai_layers.rollback(args.rollback, args.version))
        return 0
    if args.diff:
        _print(pipeline.compare_releases(args.diff[0], args.diff[1]))
        return 0
    if args.refresh:
        job = pipeline.start_refresh(
            _slots(args.slots), args.source, date_from=args.date_from,
            date_to=args.date_to)
        result = _wait(job)
        _print(result)
        return 0 if result.get("status") == "succeeded" else 1
    if args.from_dir:
        manifest = None
        if args.manifest:
            text = args.manifest
            path = Path(args.manifest)
            if path.is_file():
                text = path.read_text(encoding="utf-8")
            manifest = json.loads(text)
        job = pipeline.start_replace_dir(
            args.slot or "auto", Path(args.from_dir), source=args.source,
            manifest=manifest, data_date=args.data_date,
            reanalyze=not args.no_reanalyze)
        result = _wait(job)
        _print(result)
        return 0 if result.get("status") == "succeeded" else 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())