"""手工导入更正资料（C07 本地路径）。

用法：
    .venv\\Scripts\\python.exe scripts/import_material_revisions.py --source <目录> --dry-run --out <目录>
    .venv\\Scripts\\python.exe scripts/import_material_revisions.py --source <目录>

规则：
- 每次重新枚举来源目录，只按 change_id+内容摘要判重，不依赖上次读取位置；
- --dry-run 只写差异清单，不推进检查点、不改存储；
- 来源必须是本地目录；OBS 前缀导入待云端授权后另接。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import material_impact  # noqa: E402


def _source_allowed(raw: dict) -> bool:
    if material_impact.material_mode() != "real":
        return True
    allowed = material_impact.source_whitelist()
    return bool(allowed) and str(raw.get("source") or "") in allowed


def _classify(store: material_impact.ImpactStore, path: Path, index: dict | None) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8"))
    revision, problems = material_impact.validate_revision(raw)
    blocking = [item for item in problems
                if item["code"] in ("missing_field", "bad_time", "timezone_missing",
                                    "bad_direction", "available_before_effective",
                                    "content_digest_mismatch", "bad_mask", "unknown_reason")]
    if material_impact.material_mode() == "real" and not _source_allowed(raw):
        blocking = blocking + [{"code": "source_not_allowed", "field": "source"}]
    if blocking:
        return {"file": path.name, "action": "quarantine",
                "change_id": revision.get("change_id"), "problems": blocking}
    existing = store.state["revisions"].get(revision["change_id"])
    if existing:
        if existing.get("payload_digest") == revision.get("payload_digest"):
            return {"file": path.name, "action": "duplicate",
                    "change_id": revision["change_id"], "problems": []}
        return {"file": path.name, "action": "conflict",
                "change_id": revision["change_id"], "problems": []}
    return {"file": path.name, "action": "add",
            "change_id": revision["change_id"], "problems": []}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--out", default="")
    parser.add_argument("--store", default="")
    parser.add_argument("--index", default="")
    parser.add_argument("--mode", choices=("demo", "real"), default="")
    args = parser.parse_args()
    if args.mode:
        import os
        os.environ["POLICE_MATERIAL_MODE"] = args.mode

    source = Path(args.source)
    if not source.exists():
        print(json.dumps({"ok": False, "reason": "source_missing",
                          "source": str(source)}, ensure_ascii=False))
        return 2
    if material_impact.material_mode() == "real":
        if not args.index:
            print(json.dumps({"ok": False, "reason": "real_mode_requires_index",
                              "hint": "真实模式必须提供冻结引用索引 --index；不得用夹具或空索引冒充"},
                             ensure_ascii=False))
            return 2
        if not material_impact.source_whitelist():
            print(json.dumps({"ok": False, "reason": "source_whitelist_missing",
                              "hint": "设置 POLICE_MATERIAL_SOURCE_WHITELIST 后再导入"},
                             ensure_ascii=False))
            return 2
    store_path = Path(args.store) if args.store else (
        Path(ROOT / "data" / "material_impact" / "store.json"))
    store = material_impact.ImpactStore(store_path)
    index = None
    if args.index:
        index = material_impact.build_impact_index(
            json.loads(Path(args.index).read_text(encoding="utf-8")))

    rows = [_classify(store, path, index)
            for path in sorted(source.rglob("*.revision.json"))]
    summary = {"ok": True, "dry_run": bool(args.dry_run),
               "source": str(source), "store": str(store_path),
               "total": len(rows),
               "counts": {name: sum(1 for row in rows if row["action"] == name)
                          for name in ("add", "duplicate", "conflict", "quarantine")},
               "rows": rows}
    if args.dry_run:
        if args.out:
            out = Path(args.out)
            out.mkdir(parents=True, exist_ok=True)
            (out / "import_diff.json").write_text(
                json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({k: summary[k] for k in ("ok", "total", "counts")},
                         ensure_ascii=False))
        return 0

    receipts = []
    for path in sorted(source.rglob("*.revision.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        receipts.append(store.ingest(raw, index=index))
    store.save()
    summary["receipts"] = [{key: item[key] for key in ("change_id", "status")}
                           for item in receipts]
    print(json.dumps({k: summary[k] for k in ("ok", "total", "counts")},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
