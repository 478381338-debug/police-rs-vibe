"""F10 代码候选清单：列出相对 HEAD 的改动/新增文件并计算 SHA-256。

只读 Git 与工作区，不提交、不部署。用法：
    python scripts/f10_code_candidate.py --out <json>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True,
                          text=True, check=False).stdout


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    head = _git("rev-parse", "HEAD").strip()
    status = _git("status", "--porcelain")
    files = []
    deleted = []
    for line in status.splitlines():
        if len(line) < 4:
            continue
        code = line[:2].strip()
        raw = line[3:].strip().strip('"')
        path = ROOT / raw
        if not path.is_file():
            deleted.append({"status": code, "path": raw.replace("\\", "/")})
            continue
        files.append({"status": code, "path": raw.replace("\\", "/"),
                      "bytes": path.stat().st_size, "sha256": _sha(path)})
    files.sort(key=lambda item: item["path"])
    payload = {
        "head": head,
        "file_count": len(files),
        "total_bytes": sum(item["bytes"] for item in files),
        "files": files,
        "deleted_or_missing": deleted,
        "git_diff_check": _git("diff", "--check").strip() or "clean",
        "note": "相对 HEAD 的工作区改动清单；服务器基线未复核，不推定与生产一致。",
    }
    Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    print(json.dumps({"head": head, "files": len(files),
                      "deleted": len(deleted),
                      "diff_check": payload["git_diff_check"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
