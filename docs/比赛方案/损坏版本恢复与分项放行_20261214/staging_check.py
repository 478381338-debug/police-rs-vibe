"""B1：空白暂存目录叠加候选文件，验证服务启动与前端静态资源。

在项目根运行：
  .venv/Scripts/python.exe -B docs/比赛方案/损坏版本恢复与分项放行_20261214/staging_check.py

只复制 runtime_allowlist_v5.json 列出的文件到 .tmp/staging-<ID>/，使用临时
实例目录、临时 SQLite 与空发布目录；监听 127.0.0.1 随机端口，不接触生产。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _candidate_id() -> str:
    bases = sorted((ROOT / "outputs" / "比赛方案" / "优化验收").glob("recovery-*"),
                   key=lambda p: p.stat().st_mtime)
    return bases[-1].name.split("recovery-", 1)[1] if bases else "unfrozen"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _get(url: str, timeout: float = 5.0) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def main() -> int:
    candidate = _candidate_id()
    evidence = (ROOT / "outputs" / "比赛方案" / "优化验收"
                / f"recovery-{candidate}" / "B")
    evidence.mkdir(parents=True, exist_ok=True)
    allowlist = json.loads((evidence / "runtime_allowlist_v5.json")
                           .read_text(encoding="utf-8"))
    staging = ROOT / ".tmp" / f"staging-{candidate}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    missing = []
    for rel in allowlist["files"]:
        source = ROOT / rel
        target = staging / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_file():
            shutil.copy2(source, target)
        else:
            missing.append(rel)
    for name in ("data/zhangqiu", "data/external", "data/releases"):
        (staging / name).mkdir(parents=True, exist_ok=True)
    instance = staging / "instance"
    instance.mkdir(parents=True, exist_ok=True)

    port = _free_port()
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(staging),
        "PYTHONDONTWRITEBYTECODE": "1",
        "POLICE_INSTANCE_DIR": str(instance),
        "POLICE_DB_PATH": str(instance / "police.db"),
        "POLICE_EVIDENCE_DIR": str(instance / "evidence"),
        "YANTAI_RELEASE_DIR": str(staging / "data" / "releases"),
        "YANTAI_SITE_TRACKS": str(instance / "site_tracks.json"),
        "POLICE_DEMO_MODE": "1",
        "POLICE_WEB_USER": "",
        "POLICE_WEB_PASSWORD": "",
    })
    log_path = evidence / "staging_startup.log"
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
            cwd=str(staging), env=env, stdout=log, stderr=subprocess.STDOUT)
        checks: dict[str, dict] = {}
        try:
            base = f"http://127.0.0.1:{port}"
            deadline = time.time() + 90
            health = None
            while time.time() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    health = _get(f"{base}/api/health", timeout=3)
                    break
                except (urllib.error.URLError, ConnectionError, OSError):
                    time.sleep(0.5)
            checks["api_health"] = {
                "status": health[0] if health else None,
                "body": json.loads(health[1]) if health else None}
            for path in ("/api/health/ready", "/static/index.html",
                         "/static/yantai-workspace.js", "/static/app.js",
                         "/static/yantai-assist.js", "/vendor/leaflet/leaflet.js",
                         "/api/yantai/releases"):
                if health is None:
                    checks[path] = {"status": None, "bytes": 0}
                    continue
                status, body = _get(f"{base}{path}")
                checks[path] = {"status": status, "bytes": len(body)}
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
    payload = {"candidate_id": candidate, "port": port,
               "staged_files": len(allowlist["files"]) - len(missing),
               "missing": missing, "checks": checks,
               "log": str(log_path.relative_to(ROOT))}
    (evidence / "staging_startup.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    ok = (checks.get("api_health", {}).get("status") in (200, 503)
          and checks.get("/static/index.html", {}).get("status") == 200
          and checks.get("/static/yantai-workspace.js", {}).get("status") == 200
          and not missing)
    print(json.dumps({"ok": ok, **payload}, ensure_ascii=False, indent=1))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
