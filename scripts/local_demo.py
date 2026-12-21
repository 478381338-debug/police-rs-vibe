"""本地隔离演示启动器：临时实例 + 随机演示口令 + 本机回环。

用法：
    python scripts/local_demo.py --port 8000

启动后终端会打印本次临时 demo 口令；仅用于本机演示，不会写入源码包。
"""
from __future__ import annotations

import argparse
import os
import secrets
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    os.chdir(ROOT)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    instance = Path(tempfile.mkdtemp(prefix="police-demo-instance-"))
    passwords = {role: secrets.token_urlsafe(9) for role in ("admin", "commander", "officer", "reviewer")}
    os.environ.setdefault("POLICE_INSTANCE_DIR", str(instance))
    os.environ.setdefault("POLICE_DEMO_MODE", "1")
    os.environ.setdefault("POLICE_AGENT_LLM_ENABLED", "0")
    for role, pw in passwords.items():
        os.environ[f"POLICE_DEMO_PASSWORD_{role.upper()}"] = pw

    print("=" * 64)
    print("本地隔离演示已启动（仅本机回环；数据为合成/演示样例）")
    print(f"访问地址: http://{args.host}:{args.port}/")
    print(f"实例目录: {instance}")
    print("本次临时演示口令（退出即失效，请勿写入公开材料）：")
    for role, pw in passwords.items():
        print(f"  {role:9s} / {pw}")
    print("=" * 64, flush=True)

    import uvicorn

    uvicorn.run("app.main:app", host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
