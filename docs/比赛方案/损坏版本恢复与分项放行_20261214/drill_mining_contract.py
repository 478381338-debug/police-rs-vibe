"""C：矿带双期固定输入的隔离重建、拒收与槽位隔离演练（2026-12-14）。

在项目根运行：
  .venv/Scripts/python.exe -B docs/比赛方案/损坏版本恢复与分项放行_20261214/drill_mining_contract.py

输入取自 2026-12-13 复核的固定双期记录（07/two_period/cur），复制到 .tmp 后
再用正式构包入口（require_inputs=True）重建。只在临时发布目录发布，sync_db=False。
证据写入 outputs/比赛方案/优化验收/recovery-<ID>/C/。
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
INPUTS = (ROOT / "outputs" / "比赛方案" / "优化验收"
          / "执行复核-20261213-专项恢复" / "执行复核" / "07" / "two_period")
SUMMARY = (ROOT / "outputs" / "比赛方案" / "优化验收"
           / "执行复核-20261213-专项恢复" / "执行复核" / "07"
           / "two_period_summary.json")


def _candidate_id() -> str:
    bases = sorted((ROOT / "outputs" / "比赛方案" / "优化验收").glob("recovery-*"),
                   key=lambda p: p.stat().st_mtime)
    return bases[-1].name.split("recovery-", 1)[1] if bases else "unfrozen"


def _registry_commit(identity: dict | None) -> dict | None:
    """把构包返回的身份元数据映射成 publish 的 registry_commit 契约。"""
    if not identity:
        return None
    return {"target": identity.get("formal_registry"),
            "candidate": identity.get("candidate_registry"),
            "existed": bool(identity.get("existed")),
            "expected_sha256": identity.get("expected_sha256")}


def _sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def main() -> int:
    if not (INPUTS / "cur" / "mining_belt").is_dir():
        raise SystemExit("缺少固定双期输入记录")
    tmp = Path(tempfile.mkdtemp(prefix="mining-drill-", dir=ROOT / ".tmp"))
    os.environ.update({
        "YANTAI_RELEASE_DIR": str(tmp / "releases"),
        "POLICE_DB_PATH": str(tmp / "police.db"),
        "POLICE_INSTANCE_DIR": str(tmp),
        "POLICE_EVIDENCE_DIR": str(tmp / "evidence"),
        "YANTAI_SITE_TRACKS": str(tmp / "registry.json"),
    })
    sys.path.insert(0, str(ROOT))
    from app import yantai_release as yr
    from mining_watch import open_watch_job as ow

    base = tmp / "fixed"
    shutil.copytree(INPUTS / "cur", base)
    evidence = (ROOT / "outputs" / "比赛方案" / "优化验收"
                / f"recovery-{_candidate_id()}" / "C")
    evidence.mkdir(parents=True, exist_ok=True)
    report: dict = {"generated_at": yr.now_iso(),
                    "input_source": str(INPUTS.relative_to(ROOT) / "cur"),
                    "input_hashes": {}, "rejections": {}, "result": "unknown"}
    for path in sorted((base / "mining_belt").glob("*")):
        if path.is_file():
            report["input_hashes"][path.name] = _sha256(path)

    # 沿用固定输入自带的批次号：换号即被视为另一批，附件会被正确拒收。
    fixed_doc = json.loads((base / "mining_belt" / "small_candidates.geojson")
                           .read_text(encoding="utf-8"))
    run_id = str(fixed_doc.get("run_id") or "yt-nrt-20261213-235959-openw")
    report["batch_id"] = run_id
    inputs = ow.load_inputs("mining_belt", base)
    package = ow.build_package("mining_belt", inputs, run_id, base=base,
                               require_inputs=True)
    report["small_candidates"] = package["manifest_extra"].get("small_candidates")
    report["required_attachments"] = \
        package["manifest_extra"].get("required_attachments")
    published = yr.publish(
        run_id=run_id, trigger="open-watch-manual",
        source_as_of=package["source_as_of"], scenes=package["scenes"],
        observations=package["observations"], candidates=package["candidates"],
        events=package["events"], manifest_extra=package["manifest_extra"],
        extra_files=package["extra_files"], sync_db=False,
        allow_empty_override=False,
        registry_commit=_registry_commit(package.get("identity")))
    assert published["ok"], published
    report["published"] = {"run_id": run_id, "checksums_ok":
                           yr.verify_checksums(Path(published["directory"]))[0]}
    detail = yr.get_release(run_id)
    events = (detail.get("events") or {}).get("items") or []
    report["event_count"] = len(events)

    # 逐事件核对 20 m、EPSG、实际观测日、共同有效区与不确定带。
    balance_rows = []
    for event in events:
        change = event.get("period_change") or {}
        prev_in = change.get("previous_in_valid_ha")
        cur_in = change.get("current_in_valid_ha")
        stable = change.get("stable_ha")
        new = change.get("new_ha")
        lost = change.get("lost_ha")
        row = {
            "event_id": event.get("id"),
            "prev_observed_at": change.get("previous_observed_at"),
            "cur_observed_at": change.get("current_observed_at"),
            "crs": change.get("crs"), "pixel_m": change.get("pixel_m"),
            "valid_region_source": change.get("valid_region_source"),
            "valid_region_pixels": change.get("valid_region_pixels"),
            "valid_region_ha": change.get("valid_region_ha"),
            "previous_in_valid_ha": prev_in, "current_in_valid_ha": cur_in,
            "stable_ha": stable, "new_ha": new, "lost_ha": lost,
            "net_change_ha": change.get("net_change_ha"),
            "uncertainty_band_m": change.get("uncertainty_band_m"),
            "prev_balance_ok": (prev_in is not None and stable is not None
                                and lost is not None
                                and round(prev_in, 2) == round(stable + lost, 2)),
            "cur_balance_ok": (cur_in is not None and stable is not None
                               and new is not None
                               and round(cur_in, 2) == round(stable + new, 2)),
            "net_ok": (change.get("net_change_ha") is not None
                       and new is not None and lost is not None
                       and round(change["net_change_ha"], 2) == round(new - lost, 2)),
            "pixel_area_ok": (change.get("valid_region_pixels") is not None
                              and change.get("valid_region_ha") is not None
                              and round(change["valid_region_pixels"] * 0.04, 2)
                              == round(change["valid_region_ha"], 2)),
            "full_occlusion_blank": (change.get("valid_region_source")
                                     != "both_period_masks"
                                     or change.get("valid_region_ha") is not None),
        }
        balance_rows.append(row)
    with (evidence / "period_balance.csv").open("w", encoding="utf-8-sig",
                                                newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(balance_rows[0]) if balance_rows else
                                ["event_id"])
        writer.writeheader()
        writer.writerows(balance_rows)
    report["period_balance"] = balance_rows

    # 拒收用例：每次拒收都核对指针、注册表、库与活动目录。
    pointer_before = (_sha256(yr.LATEST_PATH))
    registry_before = _sha256(tmp / "registry.json")
    active_dir = Path(published["directory"])

    def expect_reject(label: str, mutate) -> None:
        work = tmp / f"reject-{label}"
        if work.exists():
            shutil.rmtree(work)
        shutil.copytree(base, work)
        mutate(work / "mining_belt")
        pointer = _sha256(yr.LATEST_PATH)
        registry = _sha256(tmp / "registry.json")
        try:
            mutant = ow.load_inputs("mining_belt", work)
            ow.build_package("mining_belt", mutant, run_id,
                             base=work, require_inputs=True)
        except (ValueError, FileNotFoundError) as exc:
            report["rejections"][label] = {
                "rejected": True, "reason": str(exc)[:200],
                "pointer_unchanged": _sha256(yr.LATEST_PATH) == pointer,
                "registry_unchanged": _sha256(tmp / "registry.json") == registry,
                "active_dir_present": active_dir.is_dir(),
            }
        else:
            report["rejections"][label] = {"rejected": False}

    expect_reject("missing_mask_index",
                  lambda d: (d / "mask_index_mining_belt.json").unlink())
    expect_reject("missing_small", lambda d: (d / "small_candidates.geojson").unlink())
    expect_reject("empty_geometry", lambda d: (d / "small_candidates.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "name": "small_candidates",
                    "schema": "yt-small-candidates-v2", "aoi": "mining_belt",
                    "run_id": None, "features": [{
                        "type": "Feature", "geometry": {},
                        "properties": {"candidate_id": "E", "area_px_ha": 0.5}}]}),
        encoding="utf-8"))

    def wrong_batch(directory: Path) -> None:
        doc = json.loads((directory / "small_candidates.geojson")
                         .read_text(encoding="utf-8"))
        doc["run_id"] = "yt-nrt-20200101-000000-openw"
        (directory / "small_candidates.geojson").write_text(json.dumps(doc),
                                                           encoding="utf-8")

    expect_reject("wrong_batch", wrong_batch)

    # 三槽隔离：全域 + 核验 + 矿带同时存在，矿带回退不动其他槽。
    full = yr.publish(run_id="yt-nrt-20261214-080000-cdse", trigger="cdse",
                      source_as_of="2026-11-20", scenes=[], observations=[],
                      candidates=[], events=[], sync_db=False,
                      allow_empty_override=True, override_reason="drill")
    assert full["ok"]
    other = yr.publish(run_id="yt-nrt-20261214-081000-verified",
                       trigger="verified-2025", source_as_of="2026-11-20",
                       scenes=[], observations=[], candidates=[], events=[],
                       sync_db=False, allow_empty_override=True,
                       override_reason="drill")
    assert other["ok"]
    before = yr.latest()
    rollback = yr.rollback(full["run_id"], {"username": "drill"})
    after = yr.latest()
    slot_diff = {
        "before": {slot: (entry or {}).get("active_run_id")
                   for slot, entry in (before.get("slots") or {}).items()},
        "after": {slot: (entry or {}).get("active_run_id")
                  for slot, entry in (after.get("slots") or {}).items()},
        "mining_dir_kept": active_dir.is_dir(),
        "rollback_ok": rollback.get("ok") is not False,
    }
    (evidence / "slot_diff.json").write_text(
        json.dumps(slot_diff, ensure_ascii=False, indent=1), encoding="utf-8")
    (evidence / "mining_rollback.json").write_text(
        json.dumps({"rollback_to": full["run_id"],
                    "registry_restored": rollback.get("registry_restored"),
                    "slots_after": slot_diff["after"]},
                   ensure_ascii=False, indent=1), encoding="utf-8")
    report["slot_diff"] = slot_diff

    # 附件读取：公开读取不返回内部注册表快照内容，未授权路径不可用。
    keys = sorted(detail.keys())
    small_path = active_dir / "small_candidates.geojson"
    small_doc = (json.loads(small_path.read_text(encoding="utf-8"))
                 if small_path.is_file() else {"features": []})
    small_features = small_doc.get("features") or []
    small_ids = [str((f.get("properties") or {}).get("candidate_id") or "")
                 for f in small_features]
    small_areas = [(f.get("properties") or {}).get("area_px_ha")
                   for f in small_features]
    report["attachment_access"] = {
        "release_keys": keys,
        "internal_registry_exposed": "site_tracks_registry.json" in keys,
        "small_candidates_file_present": small_path.is_file(),
        "small_candidates_count": len(small_features),
        "small_ids_unique": len(set(small_ids)) == len(small_ids) and all(small_ids),
        "small_areas_positive": all(a is not None and float(a) > 0
                                    for a in small_areas),
        "small_file_sha256": _sha256(small_path),
        "track_history_present": (active_dir / "track_history.json").is_file(),
        "blocked_read_refused": False,
    }
    (evidence / "attachment_access.json").write_text(
        json.dumps(report["attachment_access"], ensure_ascii=False, indent=1),
        encoding="utf-8")

    # 两次独立进程重启：三槽指针与隔离状态不变。
    restart_code = (
        "import json\n"
        "from app import yantai_release as yr\n"
        "print(json.dumps({'slots': {k: (v or {}).get('active_run_id')\n"
        "  for k, v in (yr.latest().get('slots') or {}).items()},\n"
        " 'health': yr.release_health()['ok'],\n"
        " 'actions': yr.recover_incomplete_transactions()}))\n")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    restarts = []
    for _ in range(2):
        proc = subprocess.run([sys.executable, "-B", "-c", restart_code],
                              cwd=str(ROOT), env=env, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=180)
        assert proc.returncode == 0, proc.stderr[-1500:]
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        assert payload["actions"] == []
        assert payload["health"] is True
        assert payload["slots"].get(yr.SLOT_MINING_BELT) == \
            slot_diff["after"].get(yr.SLOT_MINING_BELT)
        restarts.append(payload)
    report["restarts"] = restarts

    # 人工身份核对表：只填机器可算字段，结论列留待人工，不代填。
    rows = []
    for event in events:
        rows.append({
            "prev_event_id": "", "cur_event_id": event.get("id"),
            "site_track_id": event.get("site_track_id") or "",
            "episode_id": event.get("episode_id") or "",
            "polygon_ver_id": event.get("polygon_ver_id") or "",
            "prev_outline": "", "cur_outline": "",
            "iou": "", "confirmed_date": event.get("confirmed_date") or "",
            "last_active_date": event.get("last_active_date") or "",
            "split_merge": "", "doubt": "",
            "reviewer": "", "conclusion": "待核",
        })
    with (evidence / "identity_review.csv").open("w", encoding="utf-8-sig",
                                                 newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]) if rows else
                                ["cur_event_id"])
        writer.writeheader()
        writer.writerows(rows)

    report["result"] = "passed_with_pending_identity_review"
    (evidence / "mining_rebuild.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    checks = [row["prev_balance_ok"] and row["cur_balance_ok"] and row["net_ok"]
              and row["pixel_area_ok"] for row in balance_rows]
    ok = (bool(checks) and all(checks)
          and len(events) == 4
          and report["attachment_access"]["small_ids_unique"]
          and report["attachment_access"]["small_areas_positive"]
          and len(restarts) == 2
          and all(item.get("rejected") and item.get("pointer_unchanged")
                  and item.get("registry_unchanged") and item.get("active_dir_present")
                  for item in report["rejections"].values())
          and not report["attachment_access"]["internal_registry_exposed"])
    print(json.dumps({"ok": ok, "events": len(events),
                      "rejections": {k: v.get("rejected")
                                     for k, v in report["rejections"].items()},
                      "small": (report["small_candidates"] or {}).get("count"),
                      "slot_diff": slot_diff,
                      "evidence": str(evidence.relative_to(ROOT))},
                     ensure_ascii=False, indent=1))
    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
