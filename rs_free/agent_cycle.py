"""P0-4 通用智能体闭环演示：新 AOI 发现缺口→检索→下载→校验→重算→关闭→重启复用。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .orchestrator import Gap, advance
from .util import now_iso, sha256_file, write_json, write_jsonl

BANDS = ("blue", "green", "red", "nir", "swir16", "swir22", "scl")


def _append_ledger_count(run_dir: Path) -> int:
    p = run_dir / "acquisition_ledger.jsonl"
    return len(p.read_text("utf-8").splitlines()) if p.is_file() else 0


def _pick_scene(adapter, bbox: list[float], dt_range: str) -> dict:
    from mining_watch import fetch
    res = adapter.search_earth_search(bbox, dt_range, max_items=100)
    items = [it for it in res.get("items") or []
             if fetch.overlap_fraction(it, bbox) >= 0.5]
    items.sort(key=lambda it: (float((it.get("properties") or {}).get(
        "eo:cloud_cover") if (it.get("properties") or {}).get("eo:cloud_cover")
        is not None else 100)))
    if not items:
        raise RuntimeError(f"no free scene in {dt_range}")
    return items[0]


def _fetch_chip(adapter, item: dict, bbox: list[float], grid, dest: Path,
                run_dir: Path, role: str) -> dict:
    from mining_watch import fetch
    from scripts import yantai_fetch_open_s2 as yf
    hrefs = {b: fetch.asset_href(item, b) for b in BANDS}
    if any(not h for h in hrefs.values()):
        raise RuntimeError("missing_b7_band")
    for b, href in hrefs.items():
        d = adapter.policy.authorize_url(href, "earth_search", "cog_read",
                                         bytes_estimate=1024)
        if not d.allowed:
            raise PermissionError(d.reason)
        pr = adapter.range_probe(href, "earth_search", 512)
        if not pr.get("ok"):
            raise RuntimeError(f"range_probe_failed:{b}")
    fetch.configure_transport(verbose=False)
    scl = yf.read_scl_only(item, bbox, grid)
    ratio, water = yf.valid_ratio_of(scl)
    stack = fetch.read_stack([item], bbox, resolution=20, grid=grid,
                             bands=BANDS, workers=2)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tif.tmp")
    yf.write_chip(tmp, stack, scl)
    tmp.replace(dest)
    from .preprocess import validate_chip
    chk = validate_chip(dest, list(BANDS))
    if not chk["ok"]:
        dest.unlink(missing_ok=True)
        raise RuntimeError("chip_validation_failed:" + ";".join(chk["errors"]))
    adapter.policy.record_transfer("earth_search", "new_aoi_chip", str(dest),
                                   dest.stat().st_size, "ok",
                                   "GDAL range stream; bytes=output_chip")
    return {
        "role": role, "scene_id": item["id"],
        "date": str((item.get("properties") or {}).get("datetime"))[:10],
        "cloud_cover": (item.get("properties") or {}).get("eo:cloud_cover"),
        "valid_ratio": round(ratio, 4), "water_ratio": round(water, 4),
        "chip": dest.as_posix(), "sha256": sha256_file(dest),
        "bytes": dest.stat().st_size,
    }


def _chip_observation(path: Path, scene_id: str, date: str) -> tuple[dict, Any]:
    from mining_watch import open_s2_cache as osc
    chip = osc.read_chip(path)
    idx = osc.indices_of(chip)
    obs = {
        "scene": {"date": date, "year": int(date[:4]), "scene_id": scene_id},
        "scene_ids": [scene_id],
        "valid": idx["valid"], "albedo": idx["albedo"], "ndvi": idx["ndvi"],
        "bsi": idx["bsi"], "mndwi": idx["mndwi"],
    }
    return obs, chip["transform"]


def run_new_aoi_cycle(root: str | Path, run_dir: str | Path, adapter,
                      run_id: str, *, bbox: list[float] | None = None,
                      restart: bool = False,
                      scope_id: str = "new_aoi_penglai_probe",
                      windows: dict[str, str] | None = None) -> dict[str, Any]:
    from .util import sha256_text
    root = Path(root).resolve()
    run_dir = Path(run_dir)
    work = run_dir / "new_aoi_cycle" / scope_id if scope_id != "new_aoi_penglai_probe" else run_dir / "new_aoi_cycle"
    work.mkdir(parents=True, exist_ok=True)
    bbox = bbox or [120.72, 37.78, 120.80, 37.84]
    windows = windows or {"baseline": "2025-05-01/2025-09-30",
                          "target": "2026-05-01/2026-09-30"}
    idem_key = sha256_text(json.dumps({"scope": scope_id, "bbox": bbox, "windows": windows}, sort_keys=True))[:16]
    manifest_p = work / "manifest.json"
    gap = Gap(
        gap_id=f"GAP-{scope_id.upper()}-001" if scope_id != "new_aoi_penglai_probe" else "GAP-NEWAOI-DEMO-001",
        scope_id=scope_id,
        event_id=None, behavior="new_open_pit", role="target+baseline",
        reason="missing_pre_post_optical", reference=None, expected_items=2,
        local_items_found=0, affected_tasks=["T04", "T05"],
        blocking_scope="new_aoi_demo", priority="P1",
        next_action="search_free_catalog", bbox=bbox,
        required_spec={"bbox": bbox, "sensor": "Sentinel-2 L2A 7-band 20m",
                       "windows": windows, "idempotency_key": idem_key},
        dedupe_key=f"{scope_id}|S2|pre_post|usable|{idem_key}").to_dict()
    transitions = [{"state": "detected", "note": "新 AOI 需求生成", "at": now_iso()}]
    before_ledger = _append_ledger_count(run_dir)
    manifest = {}
    reused = False
    if restart and manifest_p.is_file():
        manifest = json.loads(manifest_p.read_text("utf-8"))
        ok = all(Path(a["chip"]).is_file() and sha256_file(a["chip"]) == a["sha256"]
                 for a in manifest.get("assets") or [])
        if ok and len(manifest.get("assets") or []) == 2:
            reused = True
    if not reused:
        advance(gap, "searching", "Earth Search 免费检索")
        transitions.append({"state": "searching", "note": "Earth Search 公开目录", "at": now_iso()})
        from mining_watch import fetch
        grid = ("EPSG:32651",) + fetch._grid_for(bbox, "EPSG:32651", 20)
        assets = []
        try:
            for role in ("baseline", "target"):
                item = _pick_scene(adapter, bbox, windows[role])
                dest = work / "chips" / str((item.get("properties") or {}).get(
                    "datetime", "")[:4]) / f"{item['id']}.tif"
                if dest.is_file() and (work / "state_assets.jsonl").is_file():
                    old = [json.loads(l) for l in (work / "state_assets.jsonl").read_text(
                        "utf-8").splitlines() if l.strip()]
                    hit = next((x for x in old if x.get("scene_id") == item["id"]
                                and x.get("sha256") == sha256_file(dest)), None)
                    if hit:
                        assets.append(hit)
                        continue
                if role == "baseline":
                    if gap["acquisition_state"] == "searching":
                        advance(gap, "downloading", "检索命中并准备下载")
                        transitions.append({"state": "downloading", "note": item["id"], "at": now_iso()})
                assets.append(_fetch_chip(adapter, item, bbox, grid, dest, run_dir, role))
        except Exception as exc:  # noqa: BLE001
            fail_reason = f"{type(exc).__name__}: {exc}"
            advance(gap, "waiting_external", f"受控等待：{fail_reason}")
            transitions.append({"state": "waiting_external", "note": fail_reason, "at": now_iso()})
            after_ledger = _append_ledger_count(run_dir)
            report = {
                "generated_at": now_iso(), "run_id": run_id,
                "scope_id": scope_id, "bbox": bbox, "idempotency_key": idem_key,
                "gap_id": gap["gap_id"], "status": gap["status"],
                "acquisition_state": "waiting_external",
                "failure_reason": fail_reason,
                "next_trigger": "配置/联网放行或新合规影像到达",
                "state_transitions": transitions, "gap": gap,
                "assets": assets, "restart_reused_without_network": False,
                "restart_network_ledger_delta": after_ledger - before_ledger,
                "receipt": f"缺口 {gap['gap_id']} waiting_external（{fail_reason}）",
            }
            write_json(work / "cycle_report.json", report)
            if scope_id == "new_aoi_penglai_probe":
                write_json(run_dir / "new_aoi_cycle_report.json", report)
            return report
        manifest = {"run_id": run_id, "scope_id": scope_id,
                    "bbox": bbox, "windows": windows, "idempotency_key": idem_key,
                    "generated_at": now_iso(), "assets": assets}
        write_json(manifest_p, manifest)
        write_jsonl(work / "state_assets.jsonl", assets)
        if gap["acquisition_state"] == "downloading":
            advance(gap, "validating", "两期 7 波段 GeoTIFF 校验通过")
            transitions.append({"state": "validating", "note": "可读/波段/网格/哈希", "at": now_iso()})
    else:
        assets = manifest["assets"]
        advance(gap, "searching", "重启检测到已验收资产，跳过检索与下载")
        transitions.append({"state": "searching", "note": "restart reuse: 0 network", "at": now_iso()})
        advance(gap, "downloading", "复用已校验缓存文件，不重复下载")
        transitions.append({"state": "downloading", "note": "reused verified chips", "at": now_iso()})
        advance(gap, "validating", "重启复核哈希一致")
        transitions.append({"state": "validating", "note": "sha256 unchanged", "at": now_iso()})
    # 若首轮因复用已缓存文件未推进状态，补推到 validating
    if gap["acquisition_state"] == "searching":
        advance(gap, "downloading", "复用已校验缓存/已下载资产")
        transitions.append({"state": "downloading", "note": "assets ready", "at": now_iso()})
    if gap["acquisition_state"] == "downloading":
        advance(gap, "validating", "两期 7 波段 GeoTIFF 校验通过")
        transitions.append({"state": "validating", "note": "可读/波段/网格/哈希", "at": now_iso()})
    # 定向重算（本地，不联网）
    base_asset = next(a for a in assets if a["role"] == "baseline")
    tgt_asset = next(a for a in assets if a["role"] == "target")
    base_obs, transform = _chip_observation(Path(base_asset["chip"]),
                                            base_asset["scene_id"], base_asset["date"])
    tgt_obs, _ = _chip_observation(Path(tgt_asset["chip"]),
                                   tgt_asset["scene_id"], tgt_asset["date"])
    base = {k: base_obs[k] for k in ("albedo", "ndvi", "bsi", "mndwi")}
    from .mining import detect_new_open_pit
    det = detect_new_open_pit([tgt_obs], base, transform, work / "reanalysis")
    write_json(work / "reanalysis" / "detection_result.json", det)
    if gap["acquisition_state"] == "downloading":
        advance(gap, "validating", "资产校验完成")
        transitions.append({"state": "validating", "note": "hash/grid/bands", "at": now_iso()})
    if gap["acquisition_state"] == "validating":
        advance(gap, "reanalyzing", "调用 S1-1 行为检测器重算")
        transitions.append({"state": "reanalyzing", "note": "S1-1 rsfree-s1-1-v1", "at": now_iso()})
    if gap["acquisition_state"] == "reanalyzing":
        advance(gap, "resolved",
                "数据缺口关闭：合格资产+独立日期+真实重算+回执；不因 0 候选而拒绝关闭",
                evidence="new_aoi_cycle/reanalysis/detection_result.json")
        transitions.append({"state": "resolved", "note": "数据缺口关闭", "at": now_iso()})
    after_ledger = _append_ledger_count(run_dir)
    result_hash = sha256_file(work / "reanalysis" / "detection_result.json")
    report = {
        "generated_at": now_iso(), "run_id": run_id,
        "scope_id": "new_aoi_penglai_probe", "bbox": bbox,
        "gap_id": gap["gap_id"], "status": gap["status"],
        "acquisition_state": gap["acquisition_state"],
        "state_transitions": transitions, "gap": gap,
        "assets": assets, "detection": {
            "status": det.get("status"), "events": len(det.get("events") or []),
            "funnel": det.get("funnel"), "detector_version": "rsfree-s1-1-v1",
            "result_sha256": result_hash},
        "restart_reused_without_network": reused,
        "restart_network_ledger_delta": after_ledger - before_ledger,
        "note": "隔离新 AOI 流程演示，不进入业务产物；证明通用发现→补数→重算→关闭链路",
        "receipt": ("新 AOI 缺口 resolved：真实免费资产 2 个，重算状态 "
                    f"{det.get('status')}，候选 {len(det.get('events') or [])}，"
                    f"重启复用={reused}，重启新增账本行={after_ledger - before_ledger}"),
    }
    write_json(work / "cycle_report.json", report)
    if not restart:
        write_json(run_dir / "new_aoi_cycle_report.json", report)
    else:
        # 二次运行结果写回最终报告，记录复用与结果一致性
        prev = json.loads((run_dir / "new_aoi_cycle_report.json").read_text("utf-8")) \
            if (run_dir / "new_aoi_cycle_report.json").is_file() else report
        prev["restart_reused_without_network"] = reused
        prev["restart_network_ledger_delta"] = after_ledger - before_ledger
        prev["restart_result_sha256_same"] = (
            result_hash == (prev.get("detection") or {}).get("result_sha256"))
        prev["restart_receipt"] = report["receipt"]
        write_json(run_dir / "new_aoi_cycle_report.json", prev)
    return report
