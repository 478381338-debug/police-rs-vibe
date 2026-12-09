"""Phase 4：真实疑似预警的案件全链闭环（不造假、不越权定性）。

链路：预警研判 → 建案（冻结快照 + 防重）→ 派单 → 证据入库 → 复核 →
归档 → evidence_chain 深度核验 → 预警时间线反查。

证据只使用真实生成物：
  - 10 m 前后真彩/假彩对比图（含日期、瓦片与 Sentinel-2 署名）；
  - 事件几何 GeoJSON 与 provenance_manifest.json（含 SHA-256）；
  - 桌面核查纪要（明确标注哪些公开资料尚未取得，结论 inconclusive）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OPEN_WATCH = ROOT / "data" / "yantai_open_watch"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pick_event(event_id: str, aoi: str) -> dict:
    from app import warning_store

    if event_id:
        try:
            return warning_store.get_warning_event(event_id)
        except LookupError as exc:
            raise SystemExit(str(exc)) from exc
    candidates = [e for e in warning_store.list_warning_events()
                  if str(e.get("id") or "").startswith("YT-MB-")]
    if not candidates:
        raise SystemExit("台账中没有 YT-MB-* 真实疑似预警，先完成 Phase 3 发布")
    return sorted(candidates, key=lambda e: str(e.get("last_seen_at") or ""))[-1]


def _desk_note(event: dict, evidence_files: list[Path]) -> str:
    props = event
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="minutes")
    lines = [
        "# 桌面核查纪要（自动生成初稿，需人工补录许可核验）",
        "",
        f"- 预警编号：{props.get('id')}",
        f"- 生成时间：{now}",
        f"- 事件类型：{props.get('scene_type') or '疑似采石面扩边'}",
        f"- 面积：{props.get('area_ha')} ha（像元面积 {props.get('area_px_ha')} ha，"
        f"投影面积 {props.get('area_m2_utm32651')} m²，相对误差 {props.get('area_rel_error')}）",
        f"- 基线末次有效观测：{props.get('baseline_last_date')}",
        f"- 首次触发成像日：{props.get('first_alarm_date')}",
        f"- 确认成像日：{props.get('confirmed_date')}（确认次数 {props.get('confirm_count')}）",
        f"- 使用景：{', '.join(props.get('scene_ids') or [])}",
        f"- 地形：坡度 {props.get('slope_deg')}°，|TPI| {props.get('tpi_abs_m')} m"
        f"（terrain_unknown={props.get('terrain_unknown')}）",
        "",
        "## 影像核验结论",
        "",
        "多期 Sentinel-2 L2A（10 m 真彩/假彩）显示该图斑由植被/裸地转为亮色无植被面，",
        "亮度和裸土指数相对 2024 基线持续上升，且两期独立成像（间隔≥15 天）均满足判据。",
        "该结论只证明“地表变化事实”，不构成违法认定。",
        "",
        "## 公开许可资料核验",
        "",
        "本轮自动流程未取得可空间定位到该图斑的公开采矿许可/环评/处置原文。",
        "待人工核验清单：",
        "1. 全国矿业权人勘查开采信息公示系统（自然资源部）按矿权拐点核对；",
        "2. 山东省自然资源厅、烟台市/莱州市自然资源和规划局公开的采矿权出让与注销公告；",
        "3. 属地生态环境部门环评批复与矿山地质环境治理方案；",
        "4. 属地政府公开的矿产资源开发秩序整治通报。",
        "",
        "结论：verdict=inconclusive（地表扩边事实已由多期 Sentinel-2 核实，许可范围待协查）。",
        "",
        "## 证据清单",
        "",
    ]
    for path in evidence_files:
        lines.append(f"- {path.name} sha256={_sha256(path)}")
    return "\n".join(lines) + "\n"


def _collect_evidence(aoi: str, event_id: str, out_dir: Path) -> list[Path]:
    evidence_dir = out_dir / aoi / "evidence"
    files: list[Path] = []
    for pattern in (f"{event_id}_compare_*.png",
                    f"{event_id}_baseline_*.png",
                    f"{event_id}_latest_*.png",
                    f"geom_{event_id}.geojson"):
        files.extend(sorted(evidence_dir.glob(pattern)))
    provenance = evidence_dir / "provenance_manifest.json"
    if provenance.is_file():
        files.append(provenance)
    if not files:
        raise SystemExit(f"{evidence_dir} 下无 {event_id} 的真实证据文件")
    return files


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--aoi", default="mining_belt")
    parser.add_argument("--event-id", default="")
    parser.add_argument("--base", default=str(OPEN_WATCH))
    args = parser.parse_args()

    from app import case_store, storage, warning_store

    warning_store.init_db()
    admin = case_store.user_by_username("admin")
    reviewer = case_store.user_by_username("reviewer")
    if not admin or not reviewer:
        raise SystemExit("缺少 admin/reviewer 演示账号")

    out_dir = Path(args.base)
    event = _pick_event(args.event_id, args.aoi)
    event_id = event["id"]
    print(json.dumps({"step": "event", "event_id": event_id,
                      "area_ha": event.get("area_ha"),
                      "priority": event.get("priority")}, ensure_ascii=False))

    # 1. 预警核查与研判
    review = warning_store.record_warning_review(
        admin, event_id, "需补许可",
        note="多期 Sentinel-2 已核实地表扩边事实，许可范围需自然资源部门协查。",
        basis="双期独立成像（间隔≥15 天）+ 10 m 真彩/假彩人工复核")
    print(json.dumps({"step": "warning_review", "review_id": review["id"],
                      "lifecycle": review["lifecycle"]}, ensure_ascii=False))

    # 2. 建案（冻结快照）+ 重复建案必须被拒
    case = warning_store.create_case_from_warning_event(
        admin, event_id,
        title=f"{event_id} 疑似采石扩边核查",
        summary="公开 Sentinel-2 双期确认的地表扩边线索；许可状态待核。")
    case_id = case["id"]
    duplicate_blocked = False
    try:
        warning_store.create_case_from_warning_event(admin, event_id)
    except ValueError:
        duplicate_blocked = True
    print(json.dumps({"step": "create_case", "case_id": case_id,
                      "case_no": case.get("case_no"),
                      "duplicate_blocked": duplicate_blocked}, ensure_ascii=False))

    # 3. 任务派发
    task = case_store.create_task(
        admin, case_id, "桌面核验多期遥感影像与公开矿权/许可资料",
        None, None, "核验双期影像、面积一致性与公开许可来源；不得越权定性。")
    case_store.update_task(admin, task["id"], "核查中", "开始核查")
    print(json.dumps({"step": "task", "task_id": task["id"],
                      "status": "核查中"}, ensure_ascii=False))

    # 4. 证据入库 + 下载回验 SHA-256
    files = _collect_evidence(args.aoi, event_id, out_dir)
    note_path = out_dir / args.aoi / "evidence" / f"desk_note_{event_id}.md"
    note_path.write_text(_desk_note(event, files), encoding="utf-8")
    files.append(note_path)
    evidence_ids, verified = [], []
    for path in files:
        digest = _sha256(path)
        stored = storage.put_file(case_id, path.name, path, digest)
        ev = case_store.add_evidence(
            admin, case_id, task["id"], path.name, stored, digest,
            path.stat().st_size, None,
            event.get("confirmed_date") or event.get("latest_obs_date"),
            event.get("centroid_lonlat", [None, None])[0]
            if event.get("centroid_lonlat") else None,
            event.get("centroid_lonlat", [None, None])[1]
            if event.get("centroid_lonlat") else None,
            f"{event_id} 自动证据：{path.name}")
        evidence_ids.append(ev["id"])
        ev_row, downloaded = case_store.evidence_for_download(ev["id"], admin)
        verified.append(_sha256(downloaded) == digest)
    case_store.update_task(admin, task["id"], "已完成", "证据齐全，提交复核")
    print(json.dumps({"step": "evidence", "count": len(evidence_ids),
                      "sha256_match": all(verified),
                      "evidence_ids": evidence_ids}, ensure_ascii=False))

    # 5. 核查结论 + 复核 + 归档
    verification = case_store.record_verification(
        reviewer, case_id, "inconclusive",
        "地表扩边事实已由多期 Sentinel-2 核实；公开许可资料不足以判定合法性，"
        "待自然资源部门协查/外业核验。",
        evidence_id=evidence_ids[0])
    final_review = case_store.add_review(reviewer, case_id, "通过",
                                         "影像链与证据哈希一致，按 inconclusive 归档。")
    archived = case_store.archive_case(admin, case_id)
    print(json.dumps({"step": "close", "verdict": verification.get("verdict"),
                      "review": final_review.get("decision"),
                      "status": archived.get("status")}, ensure_ascii=False))

    # 6. 深度证据链 + 双向追溯
    chain = case_store.evidence_chain_report(case_id, admin, deep=True)
    timeline = warning_store.event_timeline(event_id, admin)
    items = chain.get("items") or []
    print(json.dumps({
        "step": "verify_chain",
        "case_id": case_id,
        "case_no": archived.get("case_no"),
        "chain_valid": chain.get("valid"),
        "chain_summary": chain.get("chain"),
        "files_ok": all(bool(item.get("file_ok")) for item in items) if items else False,
        "timeline_case_id": (timeline.get("case") or {}).get("id"),
        "timeline_case_status": (timeline.get("case") or {}).get("status"),
        "timeline_counts": timeline.get("counts"),
        "evidence_ids": evidence_ids,
    }, ensure_ascii=False, indent=1))
    if not chain.get("valid"):
        raise SystemExit(3)


if __name__ == "__main__":
    main()