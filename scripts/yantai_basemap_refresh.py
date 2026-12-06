"""NRT 发布后刷新自有 Sentinel-2 底图，并推送到公网服务器。

调用方式（由 scripts/yantai_nrt_daemon.py 在 CDSE 发布成功后自动调用）：
  .venv_mw\\Scripts\\python.exe scripts\\yantai_basemap_refresh.py
  ... --no-push        只本地构建
  ... --keep 3         本地/远端各保留最近 N 份

退出码：0 构建成功（推送失败不算失败，会在日志里说明）；非 0 构建失败。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TILES = ROOT / "data" / "basemap_tiles"
LOG = ROOT / "logs" / "basemap_refresh.log"
LOCK = ROOT / "instance" / ".basemap_refresh.lock"
LOCK_TTL_S = 3600
REMOTE_DIR = "/opt/police/data/basemap_tiles"
DEFAULT_HOST = "police-prod"


def log(line: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {line}\n")


def acquire_lock() -> bool:
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            age = time.time() - LOCK.stat().st_mtime
        except OSError:
            age = LOCK_TTL_S + 1
        if age <= LOCK_TTL_S:
            return False
        try:
            LOCK.unlink()
        except OSError:
            return False
        return acquire_lock()
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))
    return True


def release_lock() -> None:
    try:
        LOCK.unlink()
    except OSError:
        pass


def prune_local(keep: int) -> None:
    dirs = sorted(d for d in TILES.iterdir() if d.is_dir()) if TILES.exists() else []
    for d in dirs[:-keep] if keep > 0 else []:
        shutil.rmtree(d, ignore_errors=True)
        log(f"prune local {d.name}")


def push(host: str, out_dir: Path, keep: int) -> bool:
    """把新底图目录整包推到服务器，并清理远端旧目录。"""
    tmp = Path(tempfile.mkstemp(suffix=".tar")[1])
    try:
        with tarfile.open(tmp, "w") as tf:
            tf.add(out_dir, arcname=out_dir.name)
        with tmp.open("rb") as fh:
            r = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host,
                 f"mkdir -p {REMOTE_DIR} && tar -C {REMOTE_DIR} -xf -"],
                stdin=fh, capture_output=True, timeout=900,
            )
        if r.returncode != 0:
            log(f"push FAILED rc={r.returncode} {r.stderr.decode('utf-8', 'ignore')[:200]}")
            return False
        log(f"push ok {out_dir.name} -> {host}:{REMOTE_DIR}")
        if keep > 0:
            subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host,
                 f"cd {REMOTE_DIR} && ls -1 | sort | head -n -{keep} | xargs -r rm -rf"],
                capture_output=True, timeout=120,
            )
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"push ERROR {type(exc).__name__}: {exc}")
        return False
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--keep", type=int, default=3)
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--zoom", default="10-14")
    args = ap.parse_args()

    tag = time.strftime("%Y%m%d-%H%M")
    out_dir = TILES / tag
    if not acquire_lock():
        log("skip: another refresh is running")
        return 0
    try:
        cmd = [sys.executable, str(ROOT / "scripts" / "basemap_build.py"),
               "--all", "--zoom", args.zoom, "--days", str(args.days), "--out", str(out_dir)]
        log(f"build start -> {out_dir.name}")
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            log(f"build FAILED rc={r.returncode} {r.stderr[-400:]}")
            return 1
        pngs = len(list(out_dir.rglob("*.png")))
        size_mb = sum(p.stat().st_size for p in out_dir.rglob("*.png")) / 1048576
        log(f"build ok tiles={pngs} size={size_mb:.0f}MB")

        prune_local(args.keep)
        if not args.no_push:
            push(args.host, out_dir, args.keep)
        return 0
    finally:
        release_lock()


if __name__ == "__main__":
    raise SystemExit(main())