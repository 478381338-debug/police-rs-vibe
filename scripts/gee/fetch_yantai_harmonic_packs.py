"""等待 GEE 谐波导出任务完成，并从 Google Drive 下载 GeoTIFF。

前置：已执行 `earthengine authenticate`，并完成
`scripts/gee/export_yantai_harmonic_packs.py` 的任务提交。

用法：
  # 只查看状态
  .venv\\Scripts\\python.exe scripts/gee/fetch_yantai_harmonic_packs.py --status
  # 等待全部完成并下载到 data/yantai_harmonic/
  .venv\\Scripts\\python.exe scripts/gee/fetch_yantai_harmonic_packs.py --wait --download

下载后执行：
  .venv\\Scripts\\python.exe scripts/build_yantai_harmonic_baselines.py --verify-existing
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TASK_LOG = ROOT / "data" / "yantai_harmonic" / "export_tasks.json"
OUT_DIR = ROOT / "data" / "yantai_harmonic"
DRIVE_API = "https://www.googleapis.com/drive/v3/files"
TERMINAL = {"COMPLETED", "FAILED", "CANCELLED", "CANCELED"}


def _init_ee():
    from scripts.gee import gee_common

    return gee_common.ee_init()


def _load_tasks(path: Path | None = None) -> list[dict]:
    log = path or TASK_LOG
    if not log.is_file():
        raise SystemExit(f"找不到任务清单：{log}；先运行导出脚本")
    payload = json.loads(log.read_text(encoding="utf-8"))
    tasks = payload.get("tasks") or []
    if not tasks:
        raise SystemExit("任务清单为空")
    return tasks


def _states(task_ids: list[str], attempts: int = 5) -> dict[str, dict]:
    """GEE 轮询在内网偶发 ConnectionReset；短退避重试，不因一次断连退出。"""
    import ee
    import time

    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            rows = ee.data.getTaskStatus(task_ids)
            return {row.get("id"): row for row in rows}
        except Exception as exc:  # noqa: BLE001 - 网络抖动
            last_error = exc
            time.sleep(min(30, 5 * (attempt + 1)))
    raise ConnectionError(str(last_error))


def _access_token() -> str:
    """用 earthengine authenticate 保存的 refresh_token 换取 access_token。"""
    import ee.oauth as oauth

    path = Path(os.path.expanduser("~/.config/earthengine/credentials"))
    if not path.is_file():
        raise SystemExit("缺少 GEE 凭据；先运行 earthengine authenticate")
    creds = json.loads(path.read_text(encoding="utf-8"))
    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": creds["refresh_token"],
        "client_id": oauth.CLIENT_ID,
        "client_secret": oauth.CLIENT_SECRET,
    }).encode()
    with urllib.request.urlopen("https://oauth2.googleapis.com/token",
                                data=data, timeout=30) as response:
        return json.load(response)["access_token"]


def _drive_files(token: str) -> list[dict]:
    query = ("name contains 'harmonic_baseline_' and trashed = false "
             "and mimeType = 'image/tiff'")
    params = urllib.parse.urlencode({
        "q": query, "pageSize": 1000,
        "fields": "files(id,name,size,modifiedTime)",
    })
    request = urllib.request.Request(f"{DRIVE_API}?{params}",
                                     headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response).get("files") or []


def _download(token: str, file_id: str, name: str, out_dir: Path) -> Path:
    target = out_dir / name
    request = urllib.request.Request(
        f"{DRIVE_API}/{file_id}?alt=media",
        headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=300) as response:
        target.write_bytes(response.read())
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="等待并下载 GEE 谐波参数包")
    parser.add_argument("--status", action="store_true", help="只打印任务状态")
    parser.add_argument("--wait", action="store_true", help="轮询到全部结束")
    parser.add_argument("--poll", type=int, default=60, help="轮询间隔秒")
    parser.add_argument("--download", action="store_true", help="从 Drive 下载 GeoTIFF")
    parser.add_argument("--partial", action="store_true",
                        help="只下载已完成的任务，不等待全部完成")
    parser.add_argument("--log", type=Path, default=TASK_LOG,
                        help="任务清单 JSON（默认 data/yantai_harmonic/export_tasks.json）")
    parser.add_argument("--out", type=Path, default=OUT_DIR)
    args = parser.parse_args()

    ee = _init_ee()
    tasks = _load_tasks(args.log)
    ids = [task["task_id"] for task in tasks]
    while True:
        try:
            states = _states(ids)
        except Exception as exc:  # noqa: BLE001 - 长任务轮询不因断连退出
            print(f"[gee] 轮询失败，稍后重试：{exc}", flush=True)
            time.sleep(max(args.poll, 30))
            continue
        counts: dict[str, int] = {}
        for task in tasks:
            state = (states.get(task["task_id"]) or {}).get("state", "UNKNOWN")
            counts[state] = counts.get(state, 0) + 1
            task["state"] = state
        print("[gee] " + " / ".join(f"{k}={v}" for k, v in sorted(counts.items())),
              flush=True)
        if not args.wait or all(state in TERMINAL for state in counts):
            break
        time.sleep(max(args.poll, 10))

    failed = [task for task in tasks if task.get("state") == "FAILED"]
    for task in failed:
        error = (states.get(task["task_id"]) or {}).get("error_message")
        print(f"[gee] FAILED {task['description']}: {error}")

    if args.status or not args.download:
        return 0 if not failed else 1
    if failed:
        print("[gee] 存在失败任务，先修复再下载。", file=sys.stderr)
        return 1
    completed = {task["task_id"] for task in tasks
                 if task.get("state") == "COMPLETED"}
    if not args.partial and counts.get("COMPLETED", 0) != len(tasks):
        print("[gee] 仍有任务未完成，未下载。可用 --partial 只下载已完成任务。",
              file=sys.stderr)
        return 1

    token = _access_token()
    files = _drive_files(token)
    wanted = {task["description"] + ".tif" for task in tasks
              if (args.partial and task["task_id"] in completed)
              or not args.partial}
    # 同名历史导出可能同时存在于 Drive；取 modifiedTime 最新的一份。
    by_name: dict[str, dict] = {}
    for item in files:
        name = item["name"]
        if name not in wanted:
            continue
        current = by_name.get(name)
        if current is None or str(item.get("modifiedTime") or "") > str(
                current.get("modifiedTime") or ""):
            by_name[name] = item
    matched = list(by_name.values())
    print(f"[gee] Drive 命中 {len(matched)}/{len(tasks)} 个文件")
    args.out.mkdir(parents=True, exist_ok=True)
    for item in sorted(matched, key=lambda row: row["name"]):
        target = _download(token, item["id"], item["name"], args.out)
        print(f"[gee] downloaded {target.name} ({target.stat().st_size} bytes)")
    missing = sorted(wanted - {item["name"] for item in matched})
    if missing:
        print("[gee] 未找到：" + ", ".join(missing), file=sys.stderr)
        return 1
    print("[gee] 下载完成；下一步："
          "python scripts/build_yantai_harmonic_baselines.py --verify-existing")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())