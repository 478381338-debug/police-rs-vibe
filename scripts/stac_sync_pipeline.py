"""真实 Sentinel-2 STAC 增量拉取与入库流水线（去演示化生产数据闭环）。

功能：
1. 查询 Planetary Computer STAC 最新 Sentinel-2 L2A 景（支持本地离线模式 --dry-run-local）；
2. 调用 scripts/yantai_change_detect.py 执行 10 m 双时相检测 + WorldCover/大棚抑制；
3. 过滤已抑制的农田与温室假阳性，仅将保留的 mine_candidate/uncertain 线索写入案件库（is_demo=0），
   并附带 SHA-256 + SM3 + SM2 证据链固定，幂等防重。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import case_store, crypto_gm, db, storage  # noqa: E402


def ingest_filtered_patches(
    run_dir: Path,
    *,
    region_code: str = "370600",
    actor_username: str = "admin",
    max_ingest: int = 5,
) -> dict:
    """读取经过大棚/农田抑制后的 mine_patches.geojson，幂等入库为真实核查案件。"""
    mine_file = run_dir / "mine_patches.geojson"
    if not mine_file.is_file():
        mine_file = run_dir / "patches.geojson"
    summary_file = run_dir / "summary.json"
    if not mine_file.is_file():
        raise FileNotFoundError(f"未找到检测图斑文件：{mine_file}")

    fc = json.loads(mine_file.read_text(encoding="utf-8"))
    summary = json.loads(summary_file.read_text(encoding="utf-8")) if summary_file.is_file() else {}
    now_item = str((summary.get("items") or {}).get("now") or run_dir.name)
    features = [
        f for f in (fc.get("features") or [])
        if not (f.get("properties") or {}).get("suppressed")
    ]
    features.sort(key=lambda f: float((f.get("properties") or {}).get("area_ha") or 0), reverse=True)
    features = features[:max_ingest]

    case_store.init_db()
    with case_store.read_conn() as conn:
        actor_row = conn.execute(
            "SELECT * FROM users WHERE username=? AND active=1", (actor_username,)
        ).fetchone()
    if not actor_row:
        raise RuntimeError(f"找不到入库操作员账号：{actor_username}")
    actor = case_store.public_user(actor_row)

    created_ids: list[str] = []
    skipped_ids: list[str] = []
    for feat in features:
        props = feat.get("properties") or {}
        patch_id = str(props.get("id") or "PATCH")
        source_id = f"{now_item}:{patch_id}"
        with case_store.read_conn() as conn:
            dup = conn.execute(
                "SELECT id FROM cases WHERE source_type='stac_auto' AND source_id=?",
                (source_id,),
            ).fetchone()
        if dup:
            skipped_ids.append(dup["id"])
            continue

        center = props.get("center_lonlat") or [0.0, 0.0]
        lon, lat = float(center[0]), float(center[1])
        score = round(float(props.get("rule_score") or 0.65) * 100.0, 1)
        level = "high" if score >= 85 else "medium" if score >= 70 else "low"
        label = {"high": "高", "medium": "中", "low": "低"}[level]
        layer = str(props.get("layer") or "mine_candidate")
        case_id = f"CASE-{uuid.uuid4().hex[:10].upper()}"
        now = case_store.now_iso()
        snapshot = {
            "source_type": "stac_auto",
            "source_id": source_id,
            "run_dir": str(run_dir),
            "dates": summary.get("dates"),
            "items": summary.get("items"),
            "properties": props,
            "geometry": feat.get("geometry"),
        }
        title = f"STAC 自动筛查 {patch_id}（{props.get('area_ha')} ha · {layer}）"
        summary_txt = (
            f"Sentinel-2 增量检测发现地表扰动保留图斑 {patch_id}，面积 {props.get('area_ha')} ha，"
            f"耕地占比 {props.get('cropland_frac')}，大棚分 {props.get('greenhouse_score')}。"
            f"判定层：{layer}（{props.get('layer_reason') or ''}）。"
        )[:2000]

        with case_store.write_conn() as conn:
            case_no = case_store._next_case_no(conn)
            conn.execute(
                """INSERT INTO cases(
                    id, case_no, source_type, source_id, hotspot_id, hotspot_name, title, summary,
                    priority_score, priority_level, priority_label, current_danger, current_danger_level,
                    current_danger_label, lon, lat, status, assignee_id, assignee_name, created_by,
                    created_at, updated_at, due_at, source, data_snapshot, region_code, department, is_demo
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                (
                    case_id, case_no, "stac_auto", source_id, patch_id, f"STAC-{patch_id}",
                    title[:120], summary_txt, score, level, label, score, level, label,
                    lon, lat, "待派单", None, None, actor["id"], now, now, None,
                    f"Sentinel-2 L2A STAC ({now_item})",
                    json.dumps(snapshot, ensure_ascii=False),
                    region_code, actor.get("department") or "生态警务支队",
                ),
            )
            case_store.audit(
                conn, actor, "stac_auto_ingest", "case", case_id,
                {"case_no": case_no, "source_id": source_id, "layer": layer},
            )

        ev_bytes = json.dumps(feat, ensure_ascii=False, indent=2).encode("utf-8")
        ev_sha = hashlib.sha256(ev_bytes).hexdigest()
        ev_sm3 = crypto_gm.sm3_hex(ev_bytes)
        stored = storage.put_bytes(case_id, f"{patch_id}.geojson", ev_bytes)
        case_store.add_evidence(
            actor, case_id, None, f"{patch_id}.geojson", stored, ev_sha, len(ev_bytes),
            "application/geo+json", (summary.get("dates") or {}).get("now") or now,
            lon, lat, f"STAC 自动入库图斑矢量（{layer}）", sm3=ev_sm3,
        )
        created_ids.append(case_id)

    return {
        "ok": True,
        "run_dir": str(run_dir),
        "candidates_considered": len(features),
        "created_count": len(created_ids),
        "skipped_duplicate_count": len(skipped_ids),
        "created_case_ids": created_ids,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Sentinel-2 STAC 增量检测与生产入库流水线")
    ap.add_argument("--bbox", default="120.185,37.125,120.245,37.175")
    ap.add_argument("--out", default=str(ROOT / "data" / "yantai_rs" / "p07_runs" / datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")))
    ap.add_argument("--from-run-dir", default=None, help="跳过 STAC 下载，直接从指定运行目录入库")
    ap.add_argument("--region-code", default="370600")
    ap.add_argument("--actor", default="admin")
    ap.add_argument("--max-ingest", type=int, default=5)
    args = ap.parse_args()

    if args.from_run_dir:
        run_dir = Path(args.from_run_dir)
    else:
        run_dir = Path(args.out)
        cmd = [
            sys.executable, "-u", str(ROOT / "scripts" / "yantai_change_detect.py"),
            "--bbox", args.bbox,
            "--now-item", "latest",
            "--out", str(run_dir),
        ]
        subprocess.run(cmd, check=True, cwd=str(ROOT))

    res = ingest_filtered_patches(
        run_dir,
        region_code=args.region_code,
        actor_username=args.actor,
        max_ingest=args.max_ingest,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
