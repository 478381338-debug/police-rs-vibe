"""把烟台 M1 标签迁移为三层分治 schema（方案 3 第 1 步）。

新增并回填三个正交字段：
- geomorph_history：历史地貌是否存在过采坑/堆场等静默矿迹（present/absent/unknown）
- window_change：监测窗内是否发生涉矿物理开挖/堆填/水体侵占变化（change/no_change/unknown）
- compliance_status：有证/越界/无证/未知（unknown；遥感不得作为监督标签）

同时把 `stratum` 写回 verified_labels.csv，并在 features_m1.csv 追加
`stratum/known_site/window_change/geomorph_history/compliance_status` 元数据列
（known_site 等列会被 model_stage 显式排除，禁止入模）。

现有 42 条的 window_change 由“变化候选队列 + 两期 Wayback 目视复核”推导：
positive -> change，negative -> no_change；未标注 -> unknown。脚本可重复执行（幂等）。
"""
from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "data" / "yantai_samples"
LABELS = SAMPLES / "verified_labels.csv"
QUEUE = SAMPLES / "labeling_queue_60.csv"
FEATURES = SAMPLES / "features_m1.csv"
REPORT = SAMPLES / "label_migration_20261206.json"

GEOMORPH_FIELD = "geomorph_history"
WINDOW_FIELD = "window_change"
COMPLIANCE_FIELD = "compliance_status"
META_FIELDS = [GEOMORPH_FIELD, WINDOW_FIELD, COMPLIANCE_FIELD]
FEATURE_META = ["stratum", "known_site", *META_FIELDS]
KNOWN_SITE_STRATA = {"known_site_ref"}


def _read(path: Path) -> tuple[list[str], list[dict]]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        return list(reader.fieldnames or []), list(reader)


def _write(path: Path, fieldnames: list[str], rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def derive_three_layer(label: str) -> dict[str, str]:
    text = str(label or "").strip().lower()
    if text in {"positive", "confirmed", "mine", "1", "true"}:
        return {GEOMORPH_FIELD: "present", WINDOW_FIELD: "change",
                COMPLIANCE_FIELD: "unknown"}
    if text in {"negative", "false", "0", "control"}:
        return {GEOMORPH_FIELD: "absent", WINDOW_FIELD: "no_change",
                COMPLIANCE_FIELD: "unknown"}
    return {GEOMORPH_FIELD: "unknown", WINDOW_FIELD: "unknown",
            COMPLIANCE_FIELD: "unknown"}


def migrate(labels_path: Path = LABELS, queue_path: Path = QUEUE,
            features_path: Path = FEATURES, report_path: Path = REPORT) -> dict:
    queue_fields, queue_rows = _read(queue_path)
    queue_by_id = {row["event_id"]: row for row in queue_rows}

    label_fields, label_rows = _read(labels_path)
    for field in META_FIELDS:
        if field not in label_fields:
            label_fields.append(field)
    if "stratum" not in label_fields:
        # 插到 label 之后，保持人工判读列在前、元数据在后
        at = label_fields.index("label") + 1 if "label" in label_fields else len(label_fields)
        label_fields.insert(at, "stratum")

    window_counts = Counter()
    for row in label_rows:
        stratum = (queue_by_id.get(row.get("event_id", ""), {}) or {}).get("stratum", "")
        row["stratum"] = stratum
        derived = derive_three_layer(row.get("label", ""))
        for field, value in derived.items():
            # 已有非 unknown 合法值则保留，便于人工后续修订
            current = str(row.get(field) or "").strip()
            if current in {"present", "absent", "change", "no_change",
                           "permitted", "boundary_crossing", "unlicensed"}:
                continue
            row[field] = value
        window_counts[row[WINDOW_FIELD]] += 1
    _write(labels_path, label_fields, label_rows)

    for field in META_FIELDS:
        if field not in queue_fields:
            queue_fields.append(field)
    for row in queue_rows:
        derived = derive_three_layer(row.get("label", ""))
        for field, value in derived.items():
            current = str(row.get(field) or "").strip()
            if current in {"present", "absent", "change", "no_change",
                           "permitted", "boundary_crossing", "unlicensed"}:
                continue
            row[field] = value
    _write(queue_path, queue_fields, queue_rows)

    feature_fields, feature_rows = _read(features_path)
    for field in FEATURE_META:
        if field not in feature_fields:
            feature_fields.append(field)
    known = 0
    for row in feature_rows:
        event_id = row.get("event_id", "")
        label = queue_by_id.get(event_id, {})
        stratum = label.get("stratum", "")
        row["stratum"] = stratum
        is_known = "1" if stratum in KNOWN_SITE_STRATA else "0"
        row["known_site"] = is_known
        known += int(is_known == "1")
        derived = derive_three_layer(label.get("label", ""))
        for field, value in derived.items():
            row[field] = value
    _write(features_path, feature_fields, feature_rows)

    report = {
        "generated_at": "2026-12-06",
        "schema": {
            GEOMORPH_FIELD: ["present", "absent", "unknown"],
            WINDOW_FIELD: ["change", "no_change", "unknown"],
            COMPLIANCE_FIELD: ["permitted", "boundary_crossing", "unlicensed", "unknown"],
        },
        "verified_labels": {
            "rows": len(label_rows),
            "window_change": dict(Counter(row[WINDOW_FIELD] for row in label_rows)),
            "geomorph_history": dict(Counter(row[GEOMORPH_FIELD] for row in label_rows)),
            "compliance_status": dict(Counter(row[COMPLIANCE_FIELD] for row in label_rows)),
        },
        "labeling_queue": {"rows": len(queue_rows),
                           "labeled": sum(bool(str(r.get("label") or "").strip())
                                          for r in queue_rows)},
        "features_m1": {"rows": len(feature_rows), "known_site": known},
        "derivation_basis": (
            "positive=变化候选队列经两期 Wayback 目视复核确认涉矿变化，记 change；"
            "negative=同队列复核排除涉矿变化，记 no_change；未标注或无法判定记 unknown。"
            "compliance_status 一律 unknown：L8 许可台账未接入，禁止用遥感目视推断有证/无证。"
        ),
        "caveat": "现有 42 条 note 未逐条记录两期差异幅度，window_change 属弱变化证据，不等同现场核验。",
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="烟台标签三层 schema 迁移")
    parser.add_argument("--labels", type=Path, default=LABELS)
    parser.add_argument("--queue", type=Path, default=QUEUE)
    parser.add_argument("--features", type=Path, default=FEATURES)
    parser.add_argument("--report", type=Path, default=REPORT)
    args = parser.parse_args(argv)
    report = migrate(args.labels, args.queue, args.features, args.report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())