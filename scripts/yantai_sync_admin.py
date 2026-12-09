"""同步账本运维命令（设备签发、通道初始化、状态、补登记与暂存清理）。

用法：
  python scripts/yantai_sync_admin.py status
  python scripts/yantai_sync_admin.py init-channel --channel yantai-core
  python scripts/yantai_sync_admin.py add-device --client-id yt-win-01 --days 90
  python scripts/yantai_sync_admin.py revoke --credential-id cred_xxx
  python scripts/yantai_sync_admin.py backfill
  python scripts/yantai_sync_admin.py reconcile
  python scripts/yantai_sync_admin.py prune-spool [--apply]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import yantai_release, yantai_sync  # noqa: E402


def _print(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=1, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="烟台同步账本运维")
    sub = parser.add_subparsers(dest="cmd", required=True)

    status = sub.add_parser("status")
    status.add_argument("--channel", default=yantai_sync.DEFAULT_CHANNEL)

    init = sub.add_parser("init-channel")
    init.add_argument("--channel", default=yantai_sync.DEFAULT_CHANNEL)
    init.add_argument("--geometry-mode", default=None, choices=["aoi", "precise"])

    add = sub.add_parser("add-device")
    add.add_argument("--client-id", required=True)
    add.add_argument("--channel", action="append", default=None)
    add.add_argument("--perm", action="append", default=None)
    add.add_argument("--days", type=int, default=90)
    add.add_argument("--note", default="")

    revoke = sub.add_parser("revoke")
    revoke.add_argument("--credential-id", required=True)

    backfill = sub.add_parser("backfill")
    backfill.add_argument("--channel", default=None)

    sub.add_parser("reconcile")

    prune = sub.add_parser("prune-spool")
    prune.add_argument("--apply", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "status":
        state = yantai_sync.channel_state(args.channel)
        _print({"channel": state, "latest": yantai_sync.latest(args.channel),
                "devices": yantai_sync.list_devices(),
                "retention": yantai_sync.retention_report()})
        return 0
    if args.cmd == "init-channel":
        _print(yantai_sync.ensure_channel(args.channel, args.geometry_mode))
        return 0
    if args.cmd == "add-device":
        _print(yantai_sync.issue_credential(
            args.client_id, args.channel, args.perm, args.days, args.note))
        return 0
    if args.cmd == "revoke":
        _print(yantai_sync.revoke_credential(args.credential_id))
        return 0
    if args.cmd == "backfill":
        active = yantai_release.latest().get("active_run_id")
        if not active:
            print("没有生效发布，无法补登记", file=sys.stderr)
            return 2
        channels = [args.channel] if args.channel \
            else yantai_sync.enabled_channels()
        _print({channel: yantai_sync._record_one(channel, str(active), "publish",
                                                 {"trigger": "sync-backfill"})
                for channel in channels})
        return 0
    if args.cmd == "reconcile":
        _print(yantai_sync.reconcile())
        return 0
    if args.cmd == "prune-spool":
        _print(yantai_sync.prune_spool(dry_run=not args.apply))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())