"""轮换 /__gate 访问口令：只在服务器 env 文件中落盘，不写入仓库。

用法（在服务器上，或通过 ssh 执行）：
    sudo /opt/police/venv/bin/python /opt/police/scripts/rotate_gate_password.py \
        --env-file /etc/police-web.env
    # 需要人工抄录时加 --show（只应在自己的终端使用）：
    sudo ... --show

默认不打印明文，只打印 SHA-256 前缀用于核对；明文可稍后由管理员
`sudo grep POLICE_WEB_PASSWORD /etc/police-web.env` 读取。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import secrets
import string
import sys
from pathlib import Path

def _repo_root() -> Path | None:
    """只在确实位于仓库内时启用仓库写保护；拷到 /tmp 执行时不应误判。"""
    for parent in Path(__file__).resolve().parents:
        if (parent / "app" / "agent_api.py").exists() and (parent / "web" / "agent.js").exists():
            return parent
    return None


REPO_ROOT = _repo_root()
SYMBOLS = "!@#%^&*+-_=?"
DEFAULT_USER = "police"


def generate_password(length: int = 24) -> str:
    if length < 16:
        raise SystemExit("口令长度至少 16 位")
    alphabet = string.ascii_letters + string.digits + SYMBOLS
    while True:
        candidate = "".join(secrets.choice(alphabet) for _ in range(length))
        if (any(ch.islower() for ch in candidate)
                and any(ch.isupper() for ch in candidate)
                and any(ch.isdigit() for ch in candidate)
                and any(ch in SYMBOLS for ch in candidate)):
            return candidate


def main() -> int:
    parser = argparse.ArgumentParser(description="轮换公网 /__gate 访问口令")
    parser.add_argument("--env-file", required=True, help="服务器 env 文件，如 /etc/police-web.env")
    parser.add_argument("--user", default="", help="同时设置 POLICE_WEB_USER（默认保留原值/新增 police）")
    parser.add_argument("--length", type=int, default=24)
    parser.add_argument("--show", action="store_true", help="在终端打印明文（仅限本人终端）")
    args = parser.parse_args()

    env_file = Path(args.env_file).resolve()
    if REPO_ROOT and (env_file == REPO_ROOT or REPO_ROOT in env_file.parents):
        raise SystemExit("拒绝把口令写入仓库目录；请指向 /etc/police-web.env 等仓库外路径")
    if not env_file.exists():
        raise SystemExit(f"env 文件不存在：{env_file}")

    password = generate_password(args.length)
    lines = env_file.read_text(encoding="utf-8").splitlines()
    found_password = False
    found_user = False
    output: list[str] = []
    for line in lines:
        if line.startswith("POLICE_WEB_PASSWORD="):
            output.append(f"POLICE_WEB_PASSWORD={password}")
            found_password = True
        elif args.user and line.startswith("POLICE_WEB_USER="):
            output.append(f"POLICE_WEB_USER={args.user}")
            found_user = True
        else:
            output.append(line)
    if not found_password:
        output.append(f"POLICE_WEB_PASSWORD={password}")
    if args.user and not found_user:
        output.append(f"POLICE_WEB_USER={args.user}")
    if not any(line.startswith("POLICE_WEB_USER=") for line in output):
        output.append(f"POLICE_WEB_USER={DEFAULT_USER}")

    tmp = env_file.with_suffix(env_file.suffix + ".tmp")
    tmp.write_text("\n".join(output) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, env_file)
    os.chmod(env_file, 0o600)

    fingerprint = hashlib.sha256(password.encode("utf-8")).hexdigest()[:12]
    print(f"rotated=1 env_file={env_file} mode=600 sha256_prefix={fingerprint}")
    print("提示：重启 police-web 后旧 Cookie 失效；明文只在服务器 env 文件中，仓库内不保留。")
    if args.show:
        print(f"POLICE_WEB_PASSWORD={password}")
    return 0


if __name__ == "__main__":
    sys.exit(main())