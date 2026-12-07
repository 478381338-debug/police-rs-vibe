"""A3.4：把已标注陆地样本迁移到空间稳定 ID，漂移超 300 m 的不自动继承。

输入：outputs/方案一_陆地验证_20261206/id_migration_map.json
处理：verified_labels.csv / features_m1.csv / labeling_queue_60.csv
输出：备份 + 迁移报告；默认不覆盖，需 --apply。
"""
from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "data" / "yantai_samples"
DEFAULT_MAP = ROOT / "outputs" / "方案一_陆地验证_20261206" / "id_migration_map.json"
BACKUP = ROOT / ".tmp" / "backup_20261206" / "id_migration"
REPORT = ROOT / "outputs" / "方案一_陆地验证_20261206" / "label_id_migration_report.json"
FILES = ("verified_labels.csv", "features_m1.csv", "labeling_queue_60.csv")


def _read(path: Path) -> tuple[list[dict], list[str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        return list(reader), list(reader.fieldnames or [])


def _write(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--migration-map", type=Path, default=DEFAULT_MAP)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    data = json.loads(args.migration_map.read_text(encoding="utf-8"))
    mapped = {item["legacy_id"]: item for item in data.get("mappings") or []}
    shifted = {item["legacy_id"]: item for item in data.get("shifted_legacy") or []}

    BACKUP.mkdir(parents=True, exist_ok=True)
    report = {
        "generated_at": date.today().isoformat(),
        "migration_map": str(args.migration_map),
        "apply": bool(args.apply),
        "files": {},
    }
    for name in FILES:
        path = SAMPLES / name
        if not path.is_file():
            report["files"][name] = {"status": "missing"}
            continue
        rows, fields = _read(path)
        for extra in ("legacy_id", "id_migration_status", "id_migration_note"):
            if extra not in fields:
                fields.append(extra)
        changed = 0
        kept_shifted = 0
        for row in rows:
            event_id = str(row.get("event_id") or "")
            if not event_id.startswith("GEE-L-"):
                continue
            if event_id in mapped:
                item = mapped[event_id]
                if change := (row.get("event_id") != item["new_id"]):
                    row["legacy_id"] = event_id
                    row["event_id"] = item["new_id"]
                    row["id_migration_status"] = "mapped"
                    row["id_migration_note"] = f"centroid_distance_m={item['distance_m']}"
                    changed += int(change)
            elif event_id in shifted:
                item = shifted[event_id]
                row["legacy_id"] = event_id
                row["id_migration_status"] = "shifted_unmatched"
                row["id_migration_note"] = (
                    f"nearest_new_id={item.get('nearest_new_id')};"
                    f"distance_m={item.get('distance_m')};未自动继承新几何/因子")
                kept_shifted += 1
        report["files"][name] = {
            "rows": len(rows), "id_updated": changed,
            "kept_shifted": kept_shifted,
        }
        if args.apply:
            shutil.copy2(path, BACKUP / name)
            _write(path, rows, fields)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                      encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())