"""候选冻结：按路径 + SHA-256 生成候选 ID 与本方案所需的隔离源码副本。

在项目根运行：
  .venv/Scripts/python.exe -B docs/比赛方案/损坏版本恢复与分项放行_20261214/freeze_candidate.py

只读源码与必需资产。排除生产实例、数据库、密钥、影像缓存、发布注册表、
数据版本、LATEST、测试产物。输出：
  outputs/比赛方案/优化验收/recovery-<ID>/candidate_freeze.json
  .tmp/recovery-<ID>/src/  （隔离副本，不含 data/instance/outputs/.tmp）
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

INCLUDE_ROOTS = [
    "app", "web", "mining_watch", "scripts", "tests", "crawler",
    "mcp_server", "configs", "deploy", "cloud", "skills",
    "docs/比赛方案/损坏版本恢复与分项放行_20261214",
    "docs/比赛方案/华为云AgentArts业务增强实施方案_20261213",
    "docs/比赛方案/评测",
    "docs/比赛方案/知识库",
    "docs/比赛方案/skills",
]
# 测试必需的小型只读数据与派生资产（不是影像缓存，也不含密钥）。
INCLUDE_ASSET_DIRS = [
    "data/climate", "data/yantai_climate", "data/hydrology",
    "data/eval_fixtures", "data/dispute_review", "data/knowledge_review",
    "data/legal", "data/agent_knowledge", "data/knowledge_index",
    "data/yantai_rs/terrain", "data/yantai_rs/p07_runs", "data/yantai_rs/qc",
    "data/hengzhou_rs",
]
INCLUDE_ASSET_FILES = [
    "data/hotspots.geojson", "data/incidents.geojson", "data/catalog.json",
    "dotenv_lite.py", "pytest.ini", "run.py",
]
# 只读旧包副本：供隔离实例启动与兼容性演练，不含 .txn/隔离记录。
INCLUDE_RELEASE_COPY = True
INCLUDE_FILES = [
    "AGENTS.md", "README.md", "Dockerfile", "docker-compose.yml",
    "docker-compose.prod.yml", "requirements.txt",
    "config_yantai.yaml", "config_yantai_evidence.yaml",
    "config_land_thresholds.json",
]
INCLUDE_GLOBS = ["requirements*.txt"]
EXCLUDE_DIR_NAMES = {
    "__pycache__", ".git", ".venv", ".venv_mw", "node_modules", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "data", "instance", "instance_gate_test",
    "outputs", ".tmp", "logs", "out", "out_smoke", "dist", "_迁移包",
    "evidence", "_qoder_site_dist", "_zcode_submission", "vibe_repo",
    "vibe_repo_clean", "提交材料", "汇报材料_公安局_20261118", "ppt", "refs",
    "arcgis", "matlab", "fixed_domain", "installer",
}
EXCLUDE_SUFFIXES = {
    ".db", ".sqlite", ".sqlite3", ".key", ".pem", ".p12", ".pfx", ".log",
    ".pyc", ".pyo", ".zip", ".7z", ".rar", ".mp4", ".mov",
}
EXCLUDE_NAMES = {".env", "LATEST.json", "registry.json", "checksums.sha256"}


def _skip(path: Path) -> bool:
    parts = set(path.parts)
    if parts & EXCLUDE_DIR_NAMES:
        return True
    if path.name in EXCLUDE_NAMES:
        return True
    if path.suffix.lower() in EXCLUDE_SUFFIXES:
        return True
    return False


def _walk(root: Path) -> list[Path]:
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        rel = current.relative_to(ROOT)
        dirnames[:] = sorted(
            name for name in dirnames
            if not _skip(rel / name) and name not in EXCLUDE_DIR_NAMES)
        for name in sorted(filenames):
            path = current / name
            if path.is_file() and not _skip(path.relative_to(ROOT)):
                out.append(path)
    return out


def _walk_assets(base: Path) -> list[Path]:
    """资产目录：文本与小体积派生资产；不收影像原始缓存与符号链接。"""
    allowed = {".json", ".csv", ".txt", ".geojson", ".tif", ".png", ".webp",
               ".f32", ".npz", ".md"}
    out: list[Path] = []
    for path in base.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        if path.suffix.lower() not in allowed:
            continue
        try:
            if path.stat().st_size > 40 * 1024 * 1024:
                continue
        except OSError:
            continue
        out.append(path)
    return out


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def main() -> int:
    if not (ROOT / "app" / "yantai_release.py").is_file():
        raise SystemExit("请在项目根运行")

    files: list[Path] = []
    for rel in INCLUDE_ROOTS:
        base = ROOT / rel
        if base.is_dir():
            files.extend(_walk(base))
        elif base.is_file():
            files.append(base)
    for rel in INCLUDE_FILES:
        path = ROOT / rel
        if path.is_file():
            files.append(path)
    for pattern in INCLUDE_GLOBS:
        files.extend(path for path in ROOT.glob(pattern) if path.is_file())
    for rel in INCLUDE_ASSET_DIRS:
        base = ROOT / rel
        if base.is_dir():
            files.extend(_walk_assets(base))
    for rel in INCLUDE_ASSET_FILES:
        path = ROOT / rel
        if path.is_file():
            files.append(path)
    files = sorted({path.resolve() for path in files})

    entries = []
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        entries.append({"path": rel, "sha256": _sha256(path),
                        "size": path.stat().st_size})
    # 候选 ID 覆盖源码与依赖声明；方案文档、数据资产另记摘要。
    # 资产目录会被测试重建（terrain/qc 等），纳入 ID 会让同一份代码反复换身份。
    digest_entries = [item for item in entries
                      if not item["path"].startswith(("docs/", "data/"))]
    lines = "\n".join(f"{item['sha256']}  {item['path']}" for item in digest_entries)
    candidate_id = hashlib.sha256(lines.encode("utf-8")).hexdigest()[:16]
    asset_entries = [item for item in entries if item["path"].startswith("data/")]
    asset_id = hashlib.sha256("\n".join(
        f"{item['sha256']}  {item['path']}" for item in asset_entries
    ).encode("utf-8")).hexdigest()[:16]

    evidence = ROOT / "outputs" / "比赛方案" / "优化验收" / f"recovery-{candidate_id}"
    evidence.mkdir(parents=True, exist_ok=True)
    for stage in "ABCDEF":
        (evidence / stage).mkdir(exist_ok=True)
    freeze = {
        "candidate_id": candidate_id,
        "asset_id": asset_id,
        "asset_files": len(asset_entries),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "root": str(ROOT),
        "head": _git("rev-parse", "HEAD"),
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "git_status_count": len([line for line in _git("status", "--porcelain").splitlines() if line]),
        "python": sys.version.split()[0],
        "file_count": len(entries),
        "total_bytes": sum(item["size"] for item in entries),
        "entries": entries,
    }
    (evidence / "candidate_freeze.json").write_text(
        json.dumps(freeze, ensure_ascii=False, indent=1), encoding="utf-8")

    dest = ROOT / ".tmp" / f"recovery-{candidate_id}" / "src"
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    for item in entries:
        source = ROOT / item["path"]
        target = dest / item["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    missing = [item["path"] for item in entries if not (dest / item["path"]).is_file()]
    if missing:
        raise SystemExit(f"隔离副本缺文件：{missing[:3]}")
    # 静态挂载点必须是目录：只建空骨架，不放真实数据/缓存/影像。
    for name in ("data/zhangqiu", "data/external", "data/thumbs",
                 "data/basemap_tiles", "instance"):
        (dest / name).mkdir(parents=True, exist_ok=True)
    # 只读旧包副本：用于隔离实例启动与旧包兼容演练；不含事务日志与隔离记录。
    if INCLUDE_RELEASE_COPY:
        source = ROOT / "data" / "yantai_releases"
        target = dest / "data" / "yantai_releases"
        target.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            skip = {".txn",
                    "prune_audit.jsonl", "retention_audit.jsonl",
                    "retention_audit.jsonl.1", "RECOVERY_STATE.json"}
            for path in source.iterdir():
                if path.name in skip or path.name.startswith(".staging-"):
                    continue
                if path.is_dir():
                    shutil.copytree(path, target / path.name)
                elif path.is_file() and path.name == "LATEST.json":
                    shutil.copy2(path, target / path.name)

    summary = {"candidate_id": candidate_id,
               "evidence_dir": str(evidence.relative_to(ROOT)),
               "copy_root": str(dest.relative_to(ROOT)),
               "files": len(entries),
               "missing": missing}
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
