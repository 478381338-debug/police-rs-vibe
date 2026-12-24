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


def main() -> int:
    parser = argparse.ArgumentParser(description="生成更正资料演示存储")
    parser.add_argument("--fixture", default=str(FIXTURE))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--skip-case", action="store_true", help="跳过空库合成案件初始化")
    args = parser.parse_args()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fixture = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
    result = material_impact.seed_demo_store(fixture, out_path)
    demo_case = None if args.skip_case else ensure_synthetic_demo_case()
    seeded_events = 0 if args.skip_case else ensure_eval_seed_events()
    print(json.dumps({
        "store": result["store"],
        "demo_events": result["demo_events"],
        "revisions": result["revisions"],
        "receipts": [{"change_id": item["change_id"], "status": item["status"]}
                     for item in result["receipts"]],
        "demo_case": demo_case,
        "seeded_events": seeded_events,
        "synthetic": True,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
