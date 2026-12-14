"""R12 证据索引：逐文件相对路径、字节数、SHA-256、任务与命令。

用法：python scripts/build_evidence_index.py --run-dir outputs/比赛方案/优化验收/<run_id>

约定：
- 扫描时排除索引自身与本轮临时输出，索引不得承诺自身哈希；
- 相对路径固定使用 POSIX 分隔符，排序后写入，重复构建摘要稳定；
- 先在运行目录外写临时文件，再同卷原子替换，避免半截索引；
- 不跟随指向运行目录外的符号链接。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INDEX_REL = "R12/evidence_index.json"
EXCLUDE_PARTS = {".tmp", "__pycache__", ".pytest_cache"}


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _skip(rel: str) -> bool:
    if rel == INDEX_REL:
        return True
    parts = rel.split("/")
    return any(part in EXCLUDE_PARTS for part in parts) or rel.endswith(".tmp")


def _iter_files(run: Path):
    base = run.resolve()
    for item in sorted(run.rglob("*")):
        if item.is_symlink():
            try:
                if not item.resolve().is_relative_to(base):
                    continue
            except OSError:
                continue
        if not item.is_file():
            continue
        yield item


def build(run: Path) -> dict:
    run = run.resolve()
    progress = json.loads((run / "progress.json").read_text(encoding="utf-8"))
    task_files = {task["id"]: list(task.get("required") or [])
                  for task in progress.get("tasks") or []}
    files = []
    for item in _iter_files(run):
        rel = item.relative_to(run).as_posix()
        if _skip(rel):
            continue
        files.append({"path": rel, "bytes": item.stat().st_size, "sha256": _sha(item)})
    files.sort(key=lambda entry: entry["path"])
    present = {entry["path"] for entry in files}
    required_status = {}
    for task in progress.get("tasks") or []:
        required = list(task.get("required") or [])
        missing = [path for path in required
                   if path not in present and path != INDEX_REL]
        required_status[task["id"]] = {"required": required, "missing": missing}
    payload = {
        "schema": "evidence-index-v2",
        "run_id": progress.get("run_id") or run.name,
        "file_count": len(files),
        "total_bytes": sum(entry["bytes"] for entry in files),
        "files": files,
        "required_status": required_status,
        "task_files": task_files,
        "excluded": [INDEX_REL],
    }
    target = run / INDEX_REL
    target.parent.mkdir(parents=True, exist_ok=True)
    # 临时文件优先放本轮 .tmp；不可写时退回目标同级临时文件，仍保证原子替换。
    temp_dir = ROOT / ".tmp"
    try:
        temp_dir.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix="evidence-index-", suffix=".json",
                                        dir=temp_dir)
    except OSError:
        fd, temp_name = tempfile.mkstemp(prefix=".evidence-index-", suffix=".json",
                                        dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2))
        try:
            os.replace(temp_name, target)
        except OSError:
            # Windows 跨盘符不能原子改名：改在同目录建临时文件再替换。
            fd2, local_name = tempfile.mkstemp(prefix=".evidence-index-",
                                               suffix=".json", dir=target.parent)
            with os.fdopen(fd2, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False, indent=2))
            os.replace(local_name, target)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return payload


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    args = parser.parse_args()
    run = Path(args.run_dir)
    if not run.is_absolute():
        run = ROOT / run
    payload = build(run)
    print(json.dumps({"files": payload["file_count"],
                      "bytes": payload["total_bytes"],
                      "missing_by_task": {key: value["missing"]
                                          for key, value in payload["required_status"].items()
                                          if value["missing"]}},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
