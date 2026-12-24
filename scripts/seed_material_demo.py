"""生成隔离演示用的更正资料存储与合成事件（只含合成网格，不含真实数据）。

用法：
    .venv\\Scripts\\python.exe scripts/seed_material_demo.py
    .venv\\Scripts\\python.exe scripts/seed_material_demo.py --out .tmp/demo/store.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import material_impact  # noqa: E402

FIXTURE = ROOT / "data" / "eval_fixtures" / "02_更正回放输入.json"
DEFAULT_OUT = ROOT / "data" / "material_impact" / "store.json"


def ensure_synthetic_demo_case() -> dict | None:
    """当案例库为空时，写入 1 条纯合成演示案件与合法证据链（供 /workspace 与 E11/E12 离线复现）。"""
    import json as _json
    from app import case_store

    case_store.init_db()
    with case_store.read_conn() as conn:
        existing = conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0]
    if existing:
        return None
    actor = case_store.demo_actor()
    case_id = "CASE-DEMO00P071"
    ts = case_store.now_iso()
    snapshot = {
        "source": "synthetic_demo",
        "source_type": "hotspot",
        "source_id": "YT-E-2026-002",
        "snapshot_at": ts,
        "properties": {"name": "烟台 P07 合成演示样区", "synthetic": True},
    }
    with case_store.write_conn() as conn:
        conn.execute(
            """INSERT INTO cases(
                id, case_no, source_type, source_id, hotspot_id, hotspot_name, title, summary,
                priority_score, priority_level, priority_label, current_danger, current_danger_level,
                current_danger_label, lon, lat, status, assignee_id, assignee_name, created_by,
                created_at, updated_at, due_at, source, data_snapshot, region_code, department, is_demo
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                case_id, "DEMO-2026-0001", "hotspot", "YT-E-2026-002", "YT-E-2026-002",
                "烟台 P07 合成演示样区", "[合成演示] 烟台 P07 地表变化核查草稿",
                "用于隔离环境复现案件列表与国密/SHA-256 双链校验，不含真实警务数据。",
                0.71, "P2", "需复核", 0.0, "unknown", "待核查",
                120.222, 37.132, "待派单", None, None, actor["id"], ts, ts, None,
                "synthetic_demo（不含真实数据）",
                _json.dumps(snapshot, ensure_ascii=False), "yantai", "生态警务演示席", 1,
            ),
        )
        case_store.audit(conn, actor, "create_case", "case", case_id,
                         {"case_no": "DEMO-2026-0001", "synthetic": True})
    ev_bytes = "合成演示证据说明：用于隔离复现 SHA-256 + SM3 证据链校验。\n".encode("utf-8")
    case_store._add_bytes_evidence(
        actor, case_id, "demo_p07_note.txt", ev_bytes, "text/plain; charset=utf-8",
        "合成演练占位附件（不含真实案件材料）", 120.222, 37.132,
    )
    return {"case_id": case_id, "case_no": "DEMO-2026-0001", "synthetic": True}


def ensure_eval_seed_events() -> int:
    """当警告事件库缺少 57 题严测引用的 2 条公开历史样条时，从最小合成种子补入（不覆盖已有记录）。"""
    import json as _json
    from app import case_store

    seed_path = ROOT / "data" / "eval_fixtures" / "eval_seed_events.json"
    if not seed_path.is_file():
        return 0
    payload = _json.loads(seed_path.read_text(encoding="utf-8"))
    case_store.init_db()
    inserted = 0
    with case_store.write_conn() as conn:
        for run in payload.get("warning_runs") or []:
            cols = [c for c in run.keys() if c]
            exists = conn.execute("SELECT 1 FROM warning_runs WHERE run_id=?", (run["run_id"],)).fetchone()
            if not exists:
                placeholders = ",".join("?" for _ in cols)
                conn.execute(f"INSERT INTO warning_runs({','.join(cols)}) VALUES({placeholders})",
                             [run[c] for c in cols])
        for ev in payload.get("warning_events") or []:
            exists = conn.execute(
                "SELECT 1 FROM warning_events WHERE upper(event_id)=upper(?) LIMIT 1",
                (ev["event_id"],),
            ).fetchone()
            if not exists:
                cols = [c for c in ev.keys() if c]
                placeholders = ",".join("?" for _ in cols)
                conn.execute(f"INSERT INTO warning_events({','.join(cols)}) VALUES({placeholders})",
                             [ev[c] for c in cols])
                inserted += 1
    return inserted


def ensure_synthetic_audit_batch() -> dict | None:
    """当主动查漏目录为空时，写入 1 个合法、脱敏的纯合成盲审批次供 reviewer 直接体验 /yantai/audit。"""
    from PIL import Image, ImageDraw
    from app import missed_alert_audit as maa

    audit_id = "MAA-de0020260001"
    audit_dir = maa.AUDIT_DIR / audit_id
    audit_json = audit_dir / "audit.json"
    if audit_json.is_file():
        return {"audit_id": audit_id, "created": False}

    # 若已有任意真实/其他批次，不覆盖
    if maa.AUDIT_DIR.is_dir():
        existing = [d for d in maa.AUDIT_DIR.iterdir() if d.is_dir() and (d / "audit.json").is_file()]
        if existing:
            return {"audit_id": existing[0].name, "created": False}

    prev_dir = audit_dir / "previews"
    prev_dir.mkdir(parents=True, exist_ok=True)
    ts = "2026-12-24T00:00:00Z"
    unit_ids = [f"MU-de00202600{i:02x}" for i in range(1, 7)]
    base_lon, base_lat = 120.205, 37.140
    units = []
    for idx, uid in enumerate(unit_ids):
        col, row = idx % 3, idx // 3
        lon0 = round(base_lon + col * 0.008, 5)
        lat0 = round(base_lat + row * 0.006, 5)
        lon1, lat1 = round(lon0 + 0.004, 5), round(lat0 + 0.003, 5)
        # 生成前后双期纯合成对比预览图（仅示意，非真实卫星像元）
        for kind, bg, accent in (
            ("before", (54, 88, 62), (105, 138, 92)),
            ("after", (68, 84, 58), (168, 118, 74) if idx % 2 == 0 else (112, 138, 90)),
        ):
            img = Image.new("RGB", (240, 180), bg)
            dr = ImageDraw.Draw(img)
            for gx in range(0, 240, 30):
                dr.line([(gx, 0), (gx, 180)], fill=(255, 255, 255), width=1)
            for gy in range(0, 180, 30):
                dr.line([(0, gy), (240, gy)], fill=(255, 255, 255), width=1)
            dr.rectangle([68, 46, 172, 134], fill=accent, outline=(245, 222, 120), width=2)
            dr.text((10, 10), f"SYNTHETIC DEMO {uid[-4:]}", fill=(240, 245, 250))
            dr.text((10, 156), f"{'2023-11 (PRE)' if kind == 'before' else '2026-11 (POST)'}", fill=(240, 245, 250))
            img.save(prev_dir / f"{uid}_{kind}.png")
        units.append({
            "unit_id": uid,
            "cell_ids": [f"C000{col:02d}_000{row:02d}"],
            "cell_count": 1,
            "geometry_wgs84": {
                "type": "Polygon",
                "coordinates": [[[lon0, lat0], [lon1, lat0], [lon1, lat1], [lon0, lat1], [lon0, lat0]]],
            },
            "valid_ratio": round(0.86 + (idx % 3) * 0.04, 3),
            "valid_area_ha": round(0.86 + (idx % 3) * 0.04, 3),
            "signal_pixels": 6 + idx * 2,
            "feature_refs": [f"SYNTH-REF-{idx + 1:02d}"],
            "missing_features": [] if idx < 5 else ["highres_confirm"],
            "stratum": "suppression_near" if idx < 3 else "unalerted_bg",
            "sampling_probability": 0.5,
            "b_score": round(0.45 + idx * 0.06, 3),
            "bp_score": round(0.48 + idx * 0.06, 3),
            "c_score": round(0.52 + idx * 0.06, 3),
            "persistence_max": 2 + (idx % 2),
            "persistence_mean": 1.8,
            "mean_delta_bsi": round(0.11 + idx * 0.02, 3),
            "mean_delta_ndvi": round(-0.12 - idx * 0.015, 3),
            "signal_margin": round(0.02 + idx * 0.01, 3),
            "suppression_ids": [f"SUP-DEMO-{idx + 1}"] if idx < 2 else [],
            "suppression_overlap_m2": 1200.0 if idx < 2 else 0.0,
            "nearest_suppression_m": 45.0 if idx < 2 else 280.0,
            "nearest_alarm_id": "YT-E-2026-002",
            "nearest_alarm_m": round(180.0 + idx * 60.0, 1),
            "hypothesis": "synthetic_demo_only",
        })

    audit_payload = {
        "audit_id": audit_id,
        "release_id": "synthetic-demo-release-v1",
        "release_source_as_of": "2026-12-24",
        "mask_digest": "synthetic0000",
        "rule_version": maa.RULE_VERSION,
        "rule_digest": maa.RULE_DIGEST,
        "grid_version": maa.GRID_VERSION,
        "seed": 20261224,
        "budget_minutes": 60,
        "units_per_group": 2,
        "aoi": "p07",
        "status": "frozen",
        "created_at": ts,
        "updated_at": ts,
        "created_by": "seed_material_demo (synthetic)",
        "frame": {
            "total_cells": 24,
            "valid_cells": 18,
            "candidate_units": 6,
            "note": "纯合成演示抽样框，仅用于隔离环境功能体验，不含真实警务数据。",
        },
        "selected_unit_ids": unit_ids,
        "units": units,
        "groups": {
            "A": unit_ids[:2],
            "B": unit_ids[2:4],
            "B+": unit_ids[4:6],
            "C": [unit_ids[0], unit_ids[3]],
        },
        "group_labels": {
            "A": "A 分层随机（合成）",
            "B": "B 规则排序（合成）",
            "B+": "B+ 上下文规则（合成）",
            "C": "C 证据组合（合成）",
        },
        "notes": [
            "本批次为纯合成演示样例，用于 reviewer 等角色首次打开 /yantai/audit 时直接体验盲审队列。",
            "不代表真实漏报率或执法评价指标。",
        ],
        "synthetic": True,
        "evidence_index": {f"SYNTH-REF-{i:02d}": {"kind": "synthetic_demo"} for i in range(1, 7)},
    }
    audit_json.write_text(json.dumps(audit_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (audit_dir / "reviews.json").write_text(
        json.dumps({"items": [], "updated_at": ts}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {"audit_id": audit_id, "created": True, "units": len(units), "synthetic": True}


def main() -> int:
    parser = argparse.ArgumentParser(description="生成更正资料演示存储")
    parser.add_argument("--fixture", default=str(FIXTURE))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--skip-case", action="store_true", help="跳过空库合成案件初始化")
    parser.add_argument("--skip-audit", action="store_true", help="跳过合成主动查漏审计批次初始化")
    args = parser.parse_args()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fixture = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
    result = material_impact.seed_demo_store(fixture, out_path)
    demo_case = None if args.skip_case else ensure_synthetic_demo_case()
    seeded_events = 0 if args.skip_case else ensure_eval_seed_events()
    demo_audit = None if args.skip_audit else ensure_synthetic_audit_batch()
    print(json.dumps({
        "store": result["store"],
        "demo_events": result["demo_events"],
        "revisions": result["revisions"],
        "receipts": [{"change_id": item["change_id"], "status": item["status"]}
                     for item in result["receipts"]],
        "demo_case": demo_case,
        "seeded_events": seeded_events,
        "demo_audit": demo_audit,
        "synthetic": True,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
