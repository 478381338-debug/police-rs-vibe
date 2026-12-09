"""生成 2026-12-09 外业/无人机 30 点核查清单。

组成：
  - 14 条 `verified_2025_2026` 采石扩边点（必核，带证据包路径）；
  - 16 条排假阶段被拒的困难负对照（农田/建成区，验证排斥器是否误杀）。

输出：
  - `data/yantai_samples/field_verification_30_20261209.csv`
  - `data/yantai_samples/README_外业30点_20261209.md`

用法：
  .venv\\Scripts\\python.exe scripts/yantai_build_field_plan_20261209.py
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "data" / "yantai_verified_2025_2026"
REJECTED = ROOT / "data" / "yantai_2025_v2" / "mining_activity_annual_mining_belt_rejected.geojson"
CSV_OUT = ROOT / "data" / "yantai_samples" / "field_verification_30_20261209.csv"
README_OUT = ROOT / "data" / "yantai_samples" / "README_外业30点_20261209.md"

FIELDS = [
    "point_id", "kind", "aoi", "lon", "lat", "area_ha", "scene_type",
    "evidence_tier", "priority", "evidence_dir", "verify_rule",
    "photo_required", "photo_targets", "access_note",
    "status", "field_label", "field_note", "photo_path", "visit_date", "surveyor",
]


def _positives() -> list[dict]:
    rows = []
    for path in sorted(EVIDENCE.glob("*/evidence.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        verify = doc.get("verification") or {}
        if verify.get("status") != "verified_2025_2026":
            continue
        props = doc.get("candidate") or {}
        lon, lat = props["centroid_lonlat"]
        rows.append({
            "point_id": "",
            "kind": "verified_positive",
            "aoi": props.get("aoi") or "mining_belt",
            "lon": round(lon, 6),
            "lat": round(lat, 6),
            "area_ha": props.get("area_ha"),
            "scene_type": props.get("scene_type") or "S1_expand",
            "evidence_tier": "A" if float(props.get("area_ha") or 0) >= 2 else "B",
            "priority": "P2" if float(props.get("area_ha") or 0) >= 2 else "P3",
            "evidence_dir": f"data/yantai_verified_2025_2026/{props['event_id']}",
            "verify_rule": verify.get("rule") or "",
            "photo_required": "yes",
            "photo_targets": ("采掘台阶/剥离崖壁、骨料堆、破碎设备、运矿便道、"
                              "带 GPS 时间水印的全景"),
            "access_note": "按矿区道路进入；先联系属地自然资源所，确保安全。",
        })
    rows.sort(key=lambda r: (-float(r["area_ha"] or 0)))
    for i, row in enumerate(rows, start=1):
        row["point_id"] = f"FIELD-POS-{i:02d}"
    return rows


def _negatives(limit: int) -> list[dict]:
    if not REJECTED.is_file():
        return []
    doc = json.loads(REJECTED.read_text(encoding="utf-8"))
    features = sorted(doc.get("features") or [],
                      key=lambda f: -float(f["properties"].get("area_ha") or 0))
    rows = []
    for feature in features[:limit]:
        props = feature["properties"]
        lon, lat = props["centroid_lonlat"]
        rows.append({
            "point_id": "",
            "kind": "hard_negative",
            "aoi": props.get("aoi") or "mining_belt",
            "lon": round(lon, 6),
            "lat": round(lat, 6),
            "area_ha": props.get("area_ha"),
            "scene_type": "negative_control",
            "evidence_tier": "Q",
            "priority": "Q",
            "evidence_dir": "data/yantai_2025_v2/mining_activity_annual_mining_belt_rejected.geojson",
            "verify_rule": props.get("reject_reason") or "",
            "photo_required": "yes",
            "photo_targets": "地块用途全景、作物/大棚/厂房近景、现状说明",
            "access_note": "只从公共道路拍摄，不进入厂区/私人地块。",
        })
    for i, row in enumerate(rows, start=1):
        row["point_id"] = f"FIELD-NEG-{i:02d}"
    return rows


def main() -> None:
    positives = _positives()
    negatives = _negatives(30 - len(positives))
    rows = positives + negatives
    CSV_OUT.parent.mkdir(parents=True, exist_ok=True)
    with CSV_OUT.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            row.update({"status": "", "field_label": "", "field_note": "",
                        "photo_path": "", "visit_date": "", "surveyor": ""})
            writer.writerow(row)

    by_kind: dict[str, int] = {}
    for row in rows:
        by_kind[row["kind"]] = by_kind.get(row["kind"], 0) + 1
    README_OUT.write_text(
        "# 外业/无人机 30 点核查（2026-12-09）\n\n"
        f"- 点位：{len(rows)}（" + "、".join(f"{k} {v}" for k, v in by_kind.items()) + "）\n"
        f"- 清单：`{CSV_OUT.relative_to(ROOT)}`\n\n"
        "## 执行顺序\n\n"
        "1. 按 `priority` 先核 P2 大图斑（ANN-01/02 等），再核 P3。\n"
        "2. 每个点拍摄：带 GPS/时间水印的全景 1 张 + 采掘台阶/堆料/设备近景 3–5 张；"
        "负对照点拍地块用途与作物/厂房近景。\n"
        "3. 照片按 `point_id` 命名（如 `FIELD-POS-01_01.jpg`），"
        "填 `field_label`（confirmed / excluded / inconclusive）、`field_note`、"
        "`visit_date`、`surveyor`。\n"
        "4. 回填平台：证据模块上传照片（SM2/SHA256 存证），"
        "标注库写 `label_source=field_verified`。\n"
        "5. 全部回填后运行：\n\n"
        "```bash\n"
        ".venv\\Scripts\\python.exe scripts/yantai_model_gate.py\n"
        "```\n\n"
        "## 判定口径\n\n"
        "- `confirmed`：现场见采掘台阶、剥离面、堆料、破碎设备或运矿车辆之一；\n"
        "- `excluded`：农田/果园/大棚/厂房/自然裸地，无采掘迹象；\n"
        "- `inconclusive`：无法进入、视线遮挡或已复绿，需二次核查。\n\n"
        "## 注意\n\n"
        "- 负对照点只在公共道路拍摄，不进入厂区或私人地块；\n"
        "- 外业前联系属地自然资源所/矿区管理单位，遵守安全与保密要求；\n"
        "- 现场结论与影像证据不一致时，以现场为准并回写 `counter_evidence`。\n",
        encoding="utf-8")

    print(json.dumps({"points": len(rows), "by_kind": by_kind,
                      "csv": str(CSV_OUT.relative_to(ROOT)),
                      "readme": str(README_OUT.relative_to(ROOT))},
                     ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()