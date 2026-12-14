"""T09-B 本地接收器：把 FunctionGraph 的 normalized/ 对象转成可导入的更正文件。

不访问业务库：只校验摘要/版本/格式，写到隔离暂存区，再由授权导入脚本入库。
- 同对象版本同内容：去重；
- 同 change_id 异内容：隔离；
- 父版本未到：进入 wait/，不导入；
- 坏文件：进入 quarantine/。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def receive(*, normalized_dir: Path, out_dir: Path, store_path: Path | None,
            dry_run: bool = False) -> dict:
    from app import material_impact

    accepted_dir = out_dir / "accepted"
    wait_dir = out_dir / "wait"
    quarantine_dir = out_dir / "quarantine"
    for folder in (accepted_dir, wait_dir, quarantine_dir):
        folder.mkdir(parents=True, exist_ok=True)

    store = None
    current: dict[str, int] = {}
    digests: dict[str, str] = {}
    if store_path and store_path.exists():
        store = material_impact.ImpactStore(store_path)
        for key, asset in (store.state.get("assets") or {}).items():
            current[str(key)] = int(asset.get("version") or 1)
        for change_id, revision in (store.state.get("revisions") or {}).items():
            digests[str(change_id)] = str(revision.get("payload_digest") or "")

    records = []
    for path in sorted(normalized_dir.rglob("*.json")):
        item = {"source": path.name, "status": None, "reason": None,
                "change_id": None, "out": None}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            item.update(status="quarantined", reason="bad_json")
            records.append(item)
            if not dry_run:
                (quarantine_dir / path.name).write_bytes(path.read_bytes())
            continue
        revision, problems = material_impact.validate_revision(raw)
        blocking = [p["code"] for p in problems if p["code"] in
                    ("missing_field", "bad_time", "timezone_missing", "bad_direction",
                     "available_before_effective", "content_digest_mismatch")]
        item["change_id"] = revision.get("change_id")
        if blocking:
            item.update(status="quarantined", reason=blocking[0])
            records.append(item)
            if not dry_run:
                (quarantine_dir / path.name).write_text(
                    json.dumps({"source": path.name, "problems": problems},
                               ensure_ascii=False, indent=2), encoding="utf-8")
            continue
        change_id = str(revision.get("change_id"))
        digest = str(revision.get("payload_digest"))
        if digests.get(change_id) == digest:
            item.update(status="duplicate", reason="same_content")
            records.append(item)
            continue
        if change_id in digests:
            item.update(status="quarantined", reason="change_id_conflict")
            records.append(item)
            if not dry_run:
                (quarantine_dir / path.name).write_bytes(path.read_bytes())
            continue
        asset_key = f"{revision.get('region') or ''}|{revision.get('asset')}"
        target = int(revision.get("to_version") or 0)
        base = int(revision.get("from_version") or 0)
        expected = current.get(asset_key, 1)
        if base != expected or target != expected + 1:
            item.update(status="wait", reason=f"parent_version_{expected}")
            records.append(item)
            if not dry_run:
                (wait_dir / path.name).write_bytes(path.read_bytes())
            continue
        payload = {**raw, "content_sha256": digest}
        item.update(status="accepted", out=str(accepted_dir / f"{change_id}.revision.json"))
        records.append(item)
        if not dry_run:
            (accepted_dir / f"{change_id}.revision.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            current[asset_key] = target
            digests[change_id] = digest
    summary = {
        "schema": "normalized-receiver.v1",
        "normalized_dir": str(normalized_dir),
        "out_dir": str(out_dir),
        "dry_run": bool(dry_run),
        "counts": {status: sum(1 for item in records if item["status"] == status)
                   for status in ("accepted", "duplicate", "wait", "quarantined")},
        "records": records,
    }
    if not dry_run:
        (out_dir / "receipt.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--normalized-dir", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--store", default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    result = receive(normalized_dir=Path(args.normalized_dir),
                     out_dir=Path(args.out_dir),
                     store_path=Path(args.store) if args.store else None,
                     dry_run=args.dry_run)
    print(json.dumps({"counts": result["counts"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
