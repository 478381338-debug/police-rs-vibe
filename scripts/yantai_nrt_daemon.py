"""烟台准实时调度守护脚本。

用法：
  .venv_mw\\Scripts\\python.exe scripts/yantai_nrt_daemon.py --mode cdse --once
  .venv_mw\\Scripts\\python.exe scripts/yantai_nrt_daemon.py --mode gee --once
  .venv_mw\\Scripts\\python.exe scripts/yantai_nrt_daemon.py --mode gscloud-inbox --once
  .venv_mw\\Scripts\\python.exe scripts/yantai_nrt_daemon.py --daemon --interval-hours 6

禁止把耗时遥感处理放进 FastAPI 主进程；本脚本独立运行，Web 只读发布结果。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import cache, config, yantai_nrt  # noqa: E402

LOCK_PATH = config.ROOT / "instance" / ".yantai_nrt.lock"
LOCK_TTL_S = 1800


def _file_lock() -> Path | None:
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            age = time.time() - LOCK_PATH.stat().st_mtime
        except OSError:
            age = LOCK_TTL_S + 1
        if age > LOCK_TTL_S:
            try:
                LOCK_PATH.unlink()
            except OSError:
                return None
            return _file_lock()
        return None
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"pid": os.getpid(), "at": time.time()}))
    return LOCK_PATH


def _release_file_lock() -> None:
    try:
        LOCK_PATH.unlink()
    except OSError:
        pass


def run_mode(mode: str, days: int = 3) -> dict:
    cache_token = cache.acquire_lock("yantai:nrt", ttl=LOCK_TTL_S)
    if not cache_token:
        return {"ok": True, "status": "busy", "mode": mode,
                "detail": "缓存锁已被占用（另一个 worker/进程正在检查）"}
    file_lock = _file_lock()
    if not file_lock:
        cache.release_lock("yantai:nrt", cache_token)
        return {"ok": True, "status": "busy", "mode": mode,
                "detail": "本地文件锁已被占用（另一个 cron 进程正在检查）"}
    try:
        return yantai_nrt.run_once(mode, days=days)
    finally:
        _release_file_lock()
        cache.release_lock("yantai:nrt", cache_token)


def _refresh_basemap_if_published(modes: list[str], results: list[dict]) -> None:
    """CDSE 发布出新版本后，刷新自有 Sentinel-2 底图并推送到公网服务器。

    底图重建约 10 分钟；失败不影响 NRT 结果，只在新版本真正发布时触发。
    """
    for mode, result in zip(modes, results):
        if mode != "cdse" or not result.get("ok"):
            continue
        if result.get("status") not in ("published", "baseline"):
            continue
        script = ROOT / "scripts" / "yantai_basemap_refresh.py"
        log_path = ROOT / "logs" / "basemap_refresh.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                         f"trigger after run_id={result.get('run_id')}\n")
                fh.flush()
                subprocess.run([sys.executable, str(script)], stdout=fh, stderr=fh, timeout=1800)
        except Exception as exc:  # noqa: BLE001
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                         f"refresh error {type(exc).__name__}: {exc}\n")
        return


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="烟台准实时新景检查与版本发布")
    parser.add_argument("--mode", choices=["cdse", "gee", "gscloud-inbox", "all"],
                        default="cdse")
    parser.add_argument("--once", action="store_true", help="只跑一次（默认）")
    parser.add_argument("--daemon", action="store_true", help="常驻轮询")
    parser.add_argument("--interval-hours", type=float, default=6.0)
    parser.add_argument("--days", type=int, default=3, help="首次补扫窗口天数（默认3）")
    args = parser.parse_args(argv)

    modes = ["cdse", "gee", "gscloud-inbox"] if args.mode == "all" else [args.mode]
    if args.daemon:
        interval = max(0.1, float(args.interval_hours)) * 3600
        while True:
            results = []
            for mode in modes:
                result = run_mode(mode, args.days)
                results.append(result)
                print(json.dumps(result, ensure_ascii=False, default=str), flush=True)
            _refresh_basemap_if_published(modes, results)
            time.sleep(interval)
    results = [run_mode(mode, args.days) for mode in modes]
    for result in results:
        print(json.dumps(result, ensure_ascii=False, default=str), flush=True)
    _refresh_basemap_if_published(modes, results)
    return 0 if all(item.get("ok") for item in results) else 1


def main_with_args(argv: list[str]) -> int:
    return main(argv)


if __name__ == "__main__":
    raise SystemExit(main())