"""极简 .env 读取器：本地运行与 Docker 环境变量注入保持一致。

规则：
- 只读取仓库根目录 `.env`（或显式传入路径），不递归、不执行任何代码；
- 已存在的进程环境变量优先（Docker/systemd 注入不会被覆盖）；
- 支持 `KEY=VALUE`、`export KEY=VALUE`、引号包裹与行尾 `#` 注释；
- 不打印、不记录任何值，只返回本次新增的键名。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def load_dotenv(path: str | Path | None = None) -> set[str]:
    """把 `.env` 中尚未存在的变量写入 os.environ；返回新增键名集合。"""
    dotenv = Path(path) if path else Path(__file__).resolve().parent / ".env"
    try:
        text = dotenv.read_text(encoding="utf-8-sig")
    except OSError:
        return set()
    loaded: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not _KEY_RE.match(key) or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        if not value:
            # 空值视为“未配置”，不能覆盖代码里的默认值（如 instance 目录）。
            continue
        os.environ[key] = value
        loaded.add(key)
    return loaded


__all__ = ["load_dotenv"]