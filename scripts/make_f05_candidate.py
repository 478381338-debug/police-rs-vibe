"""F05 候选副本：按 review_snapshot 白名单从当前工作区复制，并写候选清单。"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUN_ID = (ROOT / ".tmp/run_id_current.txt").read_text().strip()
TMP = ROOT / ".tmp" / RUN_ID
CAND = TMP / "src_candidate"
OUT = ROOT / "outputs/比赛方案/优化验收" / RUN_ID / "F05"


def _load_snapshot():
    spec = importlib.util.spec_from_file_location(
        "review_snapshot", ROOT / "scripts/review_snapshot.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def main() -> int:
    snap = _load_snapshot()
    if CAND.exists():
        shutil.rmtree(CAND)
    CAND.mkdir(parents=True)
    manifest: list[dict] = []
    for name in snap.DIRS:
        src = ROOT / name
        if src.exists():
            snap._copy_tree(src, CAND, manifest, CAND)
    for name in snap.DATA_DIRS + snap.DOC_DIRS:
        src = ROOT / name
        if src.exists():
            snap._copy_tree(src, CAND, manifest, CAND)
    for pattern in snap.DATA_GLOBS:
        for item in sorted(ROOT.glob(pattern)):
            if not item.is_file():
                continue
            rel = item.relative_to(ROOT)
            target = CAND / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            manifest.append({"path": rel.as_posix(), "bytes": target.stat().st_size,
                             "sha256": hashlib.sha256(target.read_bytes()).hexdigest()})
    for name in snap.ROOT_FILES + snap.DATA_FILES:
        src = ROOT / name
        if not src.exists():
            continue
        target = CAND / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        manifest.append({"path": name, "bytes": target.stat().st_size,
                         "sha256": hashlib.sha256(target.read_bytes()).hexdigest()})
    for required in ("data/zhangqiu", "data/external"):
        (CAND / required).mkdir(parents=True, exist_ok=True)
    manifest.sort(key=lambda item: item["path"])
    payload = {
        "run_id": RUN_ID,
        "kind": "candidate",
        "source": "workspace whitelist",
        "file_count": len(manifest),
        "total_bytes": sum(item["bytes"] for item in manifest),
        "files": manifest,
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "candidate.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"candidate": str(CAND), "files": len(manifest),
                      "bytes": payload["total_bytes"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
