"""R00 隔离快照构建：白名单复制、清单、输入冻结。

用法：
    .venv\\Scripts\\python.exe scripts/review_snapshot.py --run-id review-YYYYmmdd-HHMMSS-xxxxxx

只复制测试与演示所需源码/夹具；排除 .env、凭据、instance、输出、缓存与大数据。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DIRS = ["app", "cloud", "scripts", "tests", "web", "mcp_server", "mining_watch",
        "skills", "tools", "configs"]
DATA_DIRS = ["data/agent_knowledge", "data/material_impact", "data/knowledge_index",
             "data/knowledge_review", "data/dispute_review", "data/climate",
             "data/hydrology", "data/legal", "data/eval_fixtures"]
# 小型只读夹具：体积可控且离线测试/启动会读取；不含原始影像缓存。
DATA_GLOBS = ["data/yantai_rs/*.json", "data/yantai_rs/p07_2023b/patches.geojson",
              "data/yantai_rs/p07_2023b/summary.json",
              "data/yantai_2025/summary.json", "data/yantai_2025_v2/*.json",
              "data/yantai_2025_v2/*.geojson",
              "data/hengzhou_rs/*", "data/yantai_stage2/**/report.json"]
DOC_DIRS = ["docs/比赛方案/知识库", "docs/比赛方案/评测",
            "docs/比赛方案/华为云AgentArts业务增强实施方案_20261213",
            "docs/比赛方案/华为云AgentArts整改与验收_20261213",
            "docs/华为ICT提交包"]
ROOT_FILES = [".env.example", "Dockerfile", "pytest.ini", "dotenv_lite.py",
              "README.md", "AGENTS.md", "config_yantai.yaml", "config_yantai_evidence.yaml",
              "config_land_thresholds.json", "requirements.txt"]
DATA_FILES = ["data/land_thresholds.json", "data/source_task2_pred.geojson",
              "data/hotspots.geojson", "data/risk_grid.geojson"]

EXCLUDE_PARTS = {".git", ".venv", ".venv_mw", ".tmp", "outputs", "instance",
                 "__pycache__", ".pytest_cache", "_qoder_site_dist", "vibe_repo",
                 "vibe_repo_clean", "提交材料", "_迁移包", "_zcode_submission",
                 ".serena", ".zcode", ".workbuddy", "_tmp", "node_modules"}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_tree(src: Path, dst: Path, manifest: list[dict], base: Path) -> None:
    for item in src.rglob("*"):
        if item.is_dir():
            continue
        rel = item.relative_to(ROOT)
        if any(part in EXCLUDE_PARTS for part in rel.parts):
            continue
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target)
        manifest.append({"path": str(rel).replace("\\", "/"),
                         "bytes": item.stat().st_size,
                         "sha256": _sha256(target)})


def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True,
                              text=True, check=True).stdout
    except Exception:  # noqa: BLE001
        return ""


def write_manifest(snap: Path, target: Path, run_id: str) -> dict:
    files = []
    for item in snap.rglob("*"):
        if not item.is_file():
            continue
        rel = item.relative_to(snap)
        files.append({"path": str(rel).replace("\\", "/"),
                      "bytes": item.stat().st_size, "sha256": _sha256(item)})
    files.sort(key=lambda entry: entry["path"])
    payload = {
        "run_id": run_id,
        "head": _git("rev-parse", "HEAD").strip(),
        "python": sys.version.split()[0],
        "file_count": len(files),
        "total_bytes": sum(entry["bytes"] for entry in files),
        "files": files,
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"files": len(files), "bytes": payload["total_bytes"]}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", default="")
    parser.add_argument("--manifest-only", default="")
    parser.add_argument("--plan-dir",
                        default="docs/比赛方案/华为云AgentArts整改与验收_20261213")
    args = parser.parse_args()
    if args.manifest_only:
        snap_path = Path(args.manifest_only)
        target = ROOT / "outputs/比赛方案/优化验收" / (
            args.run_id or snap_path.parent.name) / "R00" / "manifest.json"
        print(json.dumps(write_manifest(snap_path, target, args.run_id
                                        or snap_path.parent.name), ensure_ascii=False))
        return 0
    run_id = args.run_id or ("review-" + datetime.now().strftime("%Y%m%d-%H%M%S")
                             + "-" + os.urandom(3).hex())
    out = ROOT / "outputs/比赛方案/优化验收" / run_id
    tmp = ROOT / ".tmp" / run_id
    snap = tmp / "src"
    if out.exists() and (out / "progress.json").exists():
        print(json.dumps({"ok": True, "reuse": True, "run_id": run_id,
                          "out": str(out)}, ensure_ascii=False))
        return 0
    out.mkdir(parents=True, exist_ok=True)
    snap.mkdir(parents=True, exist_ok=True)

    plan = ROOT / args.plan_dir
    template = json.loads((plan / "01_进度模板.json").read_text(encoding="utf-8"))
    template["run_id"] = run_id
    for task in template["tasks"]:
        (out / task["id"]).mkdir(parents=True, exist_ok=True)
    (out / "progress.json").write_text(
        json.dumps(template, ensure_ascii=False, indent=2), encoding="utf-8")

    r00 = out / "R00"
    (r00 / "head.txt").write_text(_git("rev-parse", "HEAD"), encoding="utf-8")
    (r00 / "status.txt").write_text(_git("status", "--short"), encoding="utf-8")
    inputs = {}
    for item in sorted((ROOT / "docs/比赛方案/华为云AgentArts业务增强实施方案_20261213").glob("*.json")):
        inputs[item.name] = {"sha256": _sha256(item), "bytes": item.stat().st_size}
    (r00 / "inputs.json").write_text(json.dumps(inputs, ensure_ascii=False, indent=2),
                                     encoding="utf-8")

    manifest: list[dict] = []
    for name in DIRS:
        src = ROOT / name
        if src.exists():
            _copy_tree(src, snap, manifest, snap)
    for name in DATA_DIRS + DOC_DIRS:
        src = ROOT / name
        if src.exists():
            _copy_tree(src, snap, manifest, snap)
    for pattern in DATA_GLOBS:
        for item in sorted(ROOT.glob(pattern)):
            if not item.is_file():
                continue
            rel = item.relative_to(ROOT)
            target = snap / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            manifest.append({"path": str(rel).replace("\\", "/"),
                             "bytes": item.stat().st_size,
                             "sha256": _sha256(target)})
    for name in ROOT_FILES + DATA_FILES:
        src = ROOT / name
        if not src.exists():
            continue
        target = snap / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        manifest.append({"path": name, "bytes": src.stat().st_size,
                         "sha256": _sha256(target)})
    # main.py 对两个静态目录做硬挂载；测试快照用空占位，避免复制大数据。
    for required in ("data/zhangqiu", "data/external"):
        (snap / required).mkdir(parents=True, exist_ok=True)
    manifest.sort(key=lambda item: item["path"])
    python_version = sys.version.split()[0]
    (r00 / "manifest.json").write_text(json.dumps({
        "run_id": run_id,
        "head": _git("rev-parse", "HEAD").strip(),
        "python": python_version,
        "file_count": len(manifest),
        "total_bytes": sum(item["bytes"] for item in manifest),
        "files": manifest,
        "inputs": inputs,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (tmp / "run_id.txt").write_text(run_id, encoding="utf-8")
    print(json.dumps({"ok": True, "run_id": run_id, "out": str(out),
                      "snapshot": str(snap), "files": len(manifest)},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
