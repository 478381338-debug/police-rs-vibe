"""等待 GEE 对象级增强导出完成，并从 Drive 下载 GeoJSON。

用法：
  .venv\\Scripts\\python.exe scripts/gee/fetch_yantai_object_layers.py \
      --task-id 2GLYN2LZPF7EWUUHE63TT35F \
      --out data/yantai_gee/inbox/object-20261204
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

TERMINAL = {"COMPLETED", "FAILED", "CANCELLED", "CANCELED"}
DRIVE_API = "https://www.googleapis.com/drive/v3/files"


def _access_token() -> str:
    import ee.oauth as oauth

    path = Path(os.path.expanduser("~/.config/earthengine/credentials"))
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


def _drive_files(token: str, name_contains: str) -> list[dict]:
    query = (f"name contains '{name_contains}' and trashed = false")
    params = urllib.parse.urlencode({
        "q": query, "pageSize": 100,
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
    with urllib.request.urlopen(request, timeout=600) as response:
        target.write_bytes(response.read())
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="等待并下载 GEE 对象级增强导出")
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--name-contains", default="candidates_land_enriched")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--poll", type=int, default=120)
    args = parser.parse_args()

    from scripts.gee import gee_common

    ee = gee_common.ee_init()
    while True:
        try:
            rows = ee.data.getTaskStatus([args.task_id])
        except Exception as exc:  # noqa: BLE001
            print(f"[object] 状态查询失败，稍后重试：{exc}", flush=True)
            time.sleep(max(args.poll, 60))
            continue
        row = rows[0] if rows else {}
        state = row.get("state", "UNKNOWN")
        print(f"[object] {state}", flush=True)
        if state in TERMINAL:
            break
        time.sleep(max(args.poll, 30))
    if state != "COMPLETED":
        print(f"[object] 任务未成功：{row.get('error_message')}", file=sys.stderr)
        return 1

    token = _access_token()
    files = _drive_files(token, args.name_contains)
    if not files:
        print("[object] Drive 未找到导出文件", file=sys.stderr)
        return 1
    args.out.mkdir(parents=True, exist_ok=True)
    for item in files:
        target = _download(token, item["id"], item["name"], args.out)
        print(f"[object] downloaded {target} ({target.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())