"""高分复核样本库统一写入（方案 WP-5 / 修 G8）。

- 业务结论与训练标签分离：`confirmed -> positive`、`excluded -> negative`；
  `inconclusive` 只留在 hr_factors.json 与 review_state.json，不污染样本表；
- `truth_source` 固定为 `highres_visual_gf`，与 Wayback 历史底图、外业核查区分；
- 追加 `domain` 列（mining / river）；旧行缺省按 mining 解析，不回填脏数据；
- 主键 `(event_id, capture_date, truth_source)` 原子去重更新：先写临时文件再
  `os.replace`，重复提交不产生重复行。
"""
from __future__ import annotations

import csv
import os
import tempfile
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATH = ROOT / "data" / "yantai_samples" / "verified_labels.csv"

TRUTH_SOURCE = "highres_visual_gf"
REVIEW_TO_LABEL = {"confirmed": "positive", "excluded": "negative",
                   "inconclusive": None}
LABEL_TO_GEOMORPH = {"positive": ("present", "change"),
                     "negative": ("absent", "no_change")}
DOMAINS = ("mining", "river")

REQUIRED_FIELDS = [
    "event_id", "sensor", "sensor_gsd_m", "capture_date", "label", "stratum",
    "reason_code", "reviewer", "note", "truth_source",
    "geomorph_history", "window_change", "compliance_status", "domain",
]


def _clean(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:g}"
    return str(value).strip()


def normalize_domain(value: Any, *, default: str | None = "mining") -> str | None:
    text = _clean(value).lower()
    if text in DOMAINS:
        return text
    return default


def map_review_label(value: Any) -> str | None:
    """复核业务结论 → 训练标签；inconclusive/未知返回 None（不写样本表）。"""
    text = _clean(value).lower()
    if text in LABEL_TO_GEOMORPH:  # 已是训练标签时原样接受
        return text
    return REVIEW_TO_LABEL.get(text)


def build_label_row(review: dict[str, Any]) -> dict[str, str] | None:
    """把一条人工复核记录转成 verified_labels.csv 行；不合规返回 None。"""
    event_id = _clean(review.get("event_id"))
    capture = _clean(review.get("capture_date") or review.get("capture_date_after"))
    reviewer = _clean(review.get("reviewer"))
    label = map_review_label(review.get("label") or review.get("review_label"))
    if not event_id or not capture or not reviewer or label is None:
        return None
    geomorph, window = LABEL_TO_GEOMORPH[label]
    row = {
        "event_id": event_id,
        "sensor": _clean(review.get("sensor")),
        "sensor_gsd_m": _clean(review.get("sensor_gsd_m")),
        "capture_date": capture,
        "label": label,
        "stratum": _clean(review.get("stratum")) or "highres_review",
        "reason_code": _clean(review.get("reason_code")),
        "reviewer": reviewer,
        "note": _clean(review.get("note")),
        "truth_source": TRUTH_SOURCE,
        "geomorph_history": geomorph,
        "window_change": window,
        "compliance_status": _clean(review.get("compliance_status")) or "unknown",
        "domain": normalize_domain(review.get("domain")) or "mining",
    }
    return row


def _read_existing(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    if not path.is_file():
        return list(REQUIRED_FIELDS), []
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            header = [name for name in (reader.fieldnames or []) if name]
            rows = [dict(row) for row in reader]
    except (OSError, csv.Error):
        return list(REQUIRED_FIELDS), []
    for name in REQUIRED_FIELDS:
        if name not in header:
            header.append(name)
    return header, rows


def _row_key(row: dict[str, str]) -> tuple[str, str, str]:
    return (_clean(row.get("event_id")), _clean(row.get("capture_date")),
            _clean(row.get("truth_source")))


def upsert_verified_labels(rows: Iterable[dict[str, Any]],
                           path: str | Path | None = None) -> dict:
    """幂等写入样本表；返回 written/replaced/skipped 与目标路径。"""
    target = Path(path) if path else DEFAULT_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    header, existing = _read_existing(target)
    index = {_row_key(row): pos for pos, row in enumerate(existing)}
    written = replaced = skipped = 0
    for raw in rows:
        row = raw if "truth_source" in raw else build_label_row(raw)
        if not row:
            skipped += 1
            continue
        row = {name: _clean(row.get(name)) for name in header}
        row["truth_source"] = TRUTH_SOURCE
        row["domain"] = normalize_domain(row.get("domain")) or "mining"
        key = _row_key(row)
        if not key[0] or not key[1]:
            skipped += 1
            continue
        pos = index.get(key)
        if pos is None:
            index[key] = len(existing)
            existing.append(row)
            written += 1
        else:
            existing[pos] = row
            replaced += 1
    if written or replaced:
        fd, tmp_name = tempfile.mkstemp(prefix=".verified_labels-", suffix=".csv",
                                        dir=str(target.parent))
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            with tmp.open("w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=header, extrasaction="ignore")
                writer.writeheader()
                for row in existing:
                    writer.writerow({name: _clean(row.get(name)) for name in header})
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
    return {"path": str(target), "written": written, "replaced": replaced,
            "skipped": skipped, "total": len(existing)}


def domain_counts(path: str | Path | None = None) -> dict:
    """按 domain 统计正/负样本，供高分核实精确率基线报告使用。"""
    target = Path(path) if path else DEFAULT_PATH
    _header, rows = _read_existing(target)
    out: dict[str, dict[str, int]] = {}
    for row in rows:
        domain = normalize_domain(row.get("domain")) or "mining"
        label = _clean(row.get("label"))
        if label not in LABEL_TO_GEOMORPH:
            continue
        bucket = out.setdefault(domain, {"positive": 0, "negative": 0,
                                         "highres_visual_gf": 0})
        bucket[label] += 1
        if _clean(row.get("truth_source")) == TRUTH_SOURCE:
            bucket["highres_visual_gf"] += 1
    return out


__all__ = ["TRUTH_SOURCE", "REQUIRED_FIELDS", "REVIEW_TO_LABEL",
           "build_label_row", "map_review_label", "normalize_domain",
           "upsert_verified_labels", "domain_counts"]