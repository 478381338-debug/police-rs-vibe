"""T08 智能体主动发现、免费补数、状态机、回执与定向重算（纯本地确定性）。"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .util import append_jsonl, now_iso, read_jsonl, rel, sha256_file, write_json, write_jsonl

STATES = ["detected", "searching", "downloading", "validating", "reanalyzing",
          "resolved"]
BRANCHES = ["waiting_external", "retry_after", "blocked_policy", "needs_review"]
TRANSITIONS = {
    "detected": ["searching", "blocked_policy", "needs_review"],
    "searching": ["downloading", "waiting_external", "retry_after",
                  "blocked_policy", "needs_review"],
    "downloading": ["validating", "retry_after", "waiting_external"],
    "validating": ["reanalyzing", "searching", "needs_review"],
    "reanalyzing": ["resolved", "needs_review", "searching"],
    "resolved": [],
    "waiting_external": ["searching", "needs_review"],
    "retry_after": ["searching"],
    "blocked_policy": ["searching"],
    "needs_review": ["searching"],
}


@dataclass
class Gap:
    gap_id: str
    scope_id: str
    event_id: str | None
    behavior: str
    role: str
    reason: str
    reference: str | None
    expected_items: int
    local_items_found: int
    affected_tasks: list[str]
    blocking_scope: str
    priority: str
    status: str = "pending"
    acquisition_state: str = "detected"
    max_incremental_cost_cny: float = 0.0
    attempts: list[dict] = field(default_factory=list)
    next_action: str = ""
    next_check_at: str | None = None
    resolution_evidence: list[str] = field(default_factory=list)
    bbox: list[float] | None = None
    required_spec: dict = field(default_factory=dict)
    dedupe_key: str = ""
    children: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def advance(gap: dict, target: str, note: str = "", evidence: str | None = None,
            at: str | None = None) -> dict:
    cur = gap.get("acquisition_state") or "detected"
    if target not in STATES and target not in BRANCHES:
        raise ValueError(f"unknown state {target}")
    if target != cur and target not in TRANSITIONS.get(cur, []):
        raise ValueError(f"invalid gap transition {cur} -> {target}")
    gap["acquisition_state"] = target
    if target == "resolved":
        gap["status"] = "resolved"
        gap["next_action"] = "none"
    elif target in ("waiting_external", "blocked_policy"):
        gap["status"] = "unresolved"
        gap["next_action"] = note or target
    elif target == "needs_review":
        gap["status"] = "needs_review"
        gap["next_action"] = note or target
    else:
        gap["status"] = "pending"
    entry = {"at": at or now_iso(), "state": target, "note": note,
             "evidence": evidence}
    gap.setdefault("attempts", []).append(entry)
    if evidence:
        gap.setdefault("resolution_evidence", []).append(evidence)
    return gap


def discover_gaps(root: Path, run_dir: Path) -> dict[str, Any]:
    from .audit import run_audit
    audit_p = run_dir / "audit_t00.json"
    audit = (json.loads(audit_p.read_text("utf-8")) if audit_p.is_file()
             else run_audit(root, run_dir))
    assets = read_jsonl(run_dir / "assets.jsonl")
    mb = [a for a in assets if a.get("scope_id") == "mining_belt"]
    usable_states = ("exact", "rebuilt", "substitute")
    found = [a for a in mb if a.get("state") in usable_states]
    exact_assets = [a for a in mb if a.get("state") == "exact"]
    non_exact = [a for a in mb if a.get("state") in ("rebuilt", "substitute")]
    missing = [a for a in mb if a.get("state") == "missing"]
    state_rows = read_jsonl(run_dir / "restoration_state.jsonl")
    by_scene = {r["scene_id"]: r for r in state_rows if r.get("scene_id")}
    gaps: list[dict] = []
    # 1) 可用分析缺口（exact+rebuilt 均可用于本轮重算）
    mb_usable = Gap(
        gap_id="GAP-MB-USABLE-001", scope_id="mining_belt", event_id=None,
        behavior="open_pit_expansion", role="usable_recompute",
        reason="missing_raster",
        reference="data/yantai_open_cache/mining_belt/manifest_2022_2026.json",
        expected_items=len(mb), local_items_found=len(found),
        affected_tasks=["T04", "T05"], blocking_scope="usable_analysis",
        priority="P0", next_action="search_local_by_hash",
        bbox=audit["mining_belt"].get("bbox"),
        required_spec={
            "sensor": "Sentinel-2 L2A",
            "bands": ["blue", "green", "red", "nir", "swir16", "swir22", "scl"],
            "crs": "EPSG:32651", "resolution_m": 20,
            "quality_contract": "可读、网格一致、7 波段完整；exact 与 rebuilt 分列",
            "acceptance": "可读 GeoTIFF + 场景与元数据一致"},
        dedupe_key="mining_belt|usable_analysis|optical|chips",
        children=[{
            "gap_id": f"GAP-MB-ASSET-{a['scene_id']}", "asset_id": a["asset_id"],
            "scene_id": a["scene_id"], "date": a.get("date"),
            "state": a.get("state"),
            "acquisition_state": "resolved" if a.get("state") in usable_states else "detected",
            "relation": a.get("relation"),
        } for a in mb]).to_dict()
    if found:
        advance(mb_usable, "searching", "本地同哈希检索与免费公共源检索",
                evidence="local_hash_search.json + restoration_state.jsonl")
        advance(mb_usable, "downloading", f"真实免费栅格就绪 {len(found)}/{len(mb)}")
        advance(mb_usable, "validating", "逐景可读性/网格/波段/哈希校验")
    else:
        mb_usable["attempts"].append({
            "at": now_iso(), "state": "detected", "note": "本地与公共源均无可用栅格",
            "evidence": "local_hash_search.json"})
    gaps.append(mb_usable)
    # 2) 原文件精确恢复缺口（rebuilt 不可冒充 exact；未证逐像元等价前不关闭）
    mb_exact = Gap(
        gap_id="GAP-MB-EXACT-001", scope_id="mining_belt", event_id=None,
        behavior="historical_exact_replay", role="exact_replay_only",
        reason="rebuilt_hash_not_equal_original",
        reference="data/yantai_open_cache/mining_belt/manifest_2022_2026.json",
        expected_items=len(mb), local_items_found=len(exact_assets),
        affected_tasks=["T03", "T04", "T05"], blocking_scope="exact_replay_only",
        priority="P1", next_action="request_original_bytes_or_validate_numerical_equivalence",
        bbox=audit["mining_belt"].get("bbox"),
        required_spec={
            "quality_contract": "与原清单 sha256 逐字节一致；同景重建单列且需逐像元等价证明",
            "acceptance": "54/54 原哈希一致才可声明按原文件精确恢复"},
        dedupe_key="mining_belt|exact_replay_only|original_hash|chips",
        children=[{
            "gap_id": f"GAP-MB-REBUILT-{a['scene_id']}", "asset_id": a["asset_id"],
            "scene_id": a["scene_id"], "state": a.get("state"),
            "expected_sha256": a.get("expected_sha256"), "sha256": a.get("sha256"),
            "acquisition_state": "needs_review",
            "reason": "same_scene_rebuilt_pixel_equivalence_unverified",
        } for a in non_exact]).to_dict()
    advance(mb_exact, "searching",
            "原哈希副本本地检索与免费公共源按原场景恢复检索",
            evidence="local_hash_search.json")
    advance(mb_exact, "waiting_external",
            f"仅 {len(exact_assets)}/54 原哈希一致，{len(non_exact)} 片 rebuilt 保持单列，"
            "不声明精确恢复、不作为失败关闭")
    gaps.append(mb_exact)
    # 3) 河道缺口
    river = audit["river"]
    wanghe_fetch_p = run_dir / "wanghe_fetch_report.json"
    if not wanghe_fetch_p.is_file():
        wanghe_fetch_p = run_dir / "river_wanghe/wanghe_fetch_report.json"
    wanghe_fetch = (json.loads(wanghe_fetch_p.read_text("utf-8"))
                    if wanghe_fetch_p.is_file() else None)
    for obs in river["segments"]:
        sid = obs["segment_id"]
        if sid == "R-王河":
            g = Gap(
                gap_id="GAP-RIVER-WANGHE-S2-001", scope_id=sid, event_id=None,
                behavior="beach_dry_mining", role="target+baseline",
                reason="missing_pre_post_s2", reference="data/yantai_rs/rivers.json",
                expected_items=2, local_items_found=0,
                affected_tasks=["T04", "T06", "T08"],
                blocking_scope="river_segment", priority="P0",
                next_action="search_earth_search_free",
                required_spec={"sensor": "Sentinel-2 L2A",
                               "bands": ["blue", "green", "red", "rededge1",
                                         "nir", "swir16", "swir22", "scl"],
                               "resolution_m": 10, "crs": "EPSG:32651",
                               "target_window": "2026-11-19/2026-12-08",
                               "baseline_window": "2025-11-19/2025-12-20",
                               "min_valid_ratio": 0.30},
                dedupe_key=f"{sid}|optical|pre_post|s2").to_dict()
            gaps.append(g)
            wh_cons_p = run_dir / "wanghe_consumption_manifest.json"
            wh_cons = (json.loads(wh_cons_p.read_text("utf-8"))
                       if wh_cons_p.is_file() else {})
            sub_gaps = wh_cons.get("sub_gaps") or {}
            wh_local = 7 if wh_cons.get("all_7_consumed") else (
                len([a for a in (wh_cons.get("assets") or {}).values() if a.get("consumed_in_compute")])
            )
            gaps.append(Gap(
                gap_id="GAP-RIVER-WANGHE-STATIC-001", scope_id=sid, event_id=None,
                behavior="beach_dry_mining", role="static_and_sar_reference",
                reason="missing_merit_hand_and_sync_s1_hydrology" if wh_local == 7 else "missing_s1_static_hydrology",
                reference="data/yantai_gee/river_d2_20261207/river_stack",
                expected_items=3, local_items_found=wh_local,
                affected_tasks=["T06", "T07"], blocking_scope="river_degraded_only",
                priority="P1", next_action="request_sync_s1_merit_hand_and_hydrology",
                required_spec={"need": "同步 S1 GRD、原始 MERIT HAND、实测水位",
                               "consumed_sub_gaps": sub_gaps},
                children=[
                    {"gap_id": "GAP-RIVER-WANGHE-STATIC-5", "role": "static_5_glo30_jrc",
                     "status": "resolved" if sub_gaps.get("static_layers_5") == "resolved" else "unresolved"},
                    {"gap_id": "GAP-RIVER-WANGHE-SAR-RTC", "role": "s1_rtc_orbit_171",
                     "status": sub_gaps.get("sar_rtc_orbit_171") or "unresolved"},
                    {"gap_id": "GAP-RIVER-WANGHE-MERIT-HYDRO", "role": "merit_hand_and_measured_hydro",
                     "status": "waiting_external"},
                ],
                dedupe_key=f"{sid}|static|s1|hydrology").to_dict())
        elif obs["status"] in ("degraded", "gap"):
            g = Gap(
                gap_id=f"GAP-RIVER-{sid.replace('R-', '')}-OPTICAL",
                scope_id=sid, event_id=None, behavior="beach_dry_mining",
                role="independent_reproduction",
                reason=f"observation_{obs['status']}",
                reference=f"data/yantai_river/d2_20261204/manifest.json#{sid}",
                expected_items=2,
                local_items_found=1 if obs["status"] == "degraded" else 0,
                affected_tasks=["T06"], blocking_scope="river_segment_coverage",
                priority="P0" if sid == "R-大沽夹河" else "P1",
                next_action="search_independent_free_optical",
                required_spec={"sensor": "Sentinel-2 L2A",
                               "min_valid_ratio": 0.80,
                               "note": "优先补共同有效区/独立日期；缺水位时保留自然解释"},
                dedupe_key=f"{sid}|optical|independent|coverage").to_dict()
            gaps.append(g)
    # 4) 全局非空间任务（单列，不放 gaps.geojson）
    gaps.append(Gap(
        gap_id="GAP-HYDRO-PILOT-001", scope_id="river_pilot", event_id=None,
        behavior="hydrology_counter_evidence", role="hydrology",
        reason="missing_station_records_and_water_level", reference=None,
        expected_items=4, local_items_found=0,
        affected_tasks=["T06", "T07"], blocking_scope="attribution_only",
        priority="P1", next_action="request_hydrology_records_from_authority",
        required_spec={"need": "站点名/位置/上下游/时间/单位/基准/来源，过境时刻及24/72/168h雨量"},
        dedupe_key="river|hydrology|all_segments").to_dict())
    gaps.append(Gap(
        gap_id="GAP-PERMIT-LEDGER-001", scope_id="river_pilot", event_id=None,
        behavior="permit_check", role="permit",
        reason="empty_whitelist_geometries", reference="data/river_whitelist/",
        expected_items=3, local_items_found=0,
        affected_tasks=["T07"], blocking_scope="permit_only", priority="P1",
        next_action="request_valid_permit_boundaries",
        required_spec={"need": "真实边界、证号、用途、有效期、坐标系"},
        dedupe_key="river|permit|whitelist").to_dict())
    if wanghe_fetch and wanghe_fetch.get("status") == "resolved":
        g = next(x for x in gaps if x["gap_id"] == "GAP-RIVER-WANGHE-S2-001")
        g["local_items_found"] = 2
        advance(g, "searching", "Earth Search 窗口检索完成")
        advance(g, "downloading", "两期 S2 8 波段栅格已下载")
        advance(g, "validating", "波段/网格/哈希校验通过",
                evidence="wanghe_fetch_report.json")
    for g in gaps:
        g["spatial"] = bool(g["scope_id"].startswith("R-") or g["scope_id"] == "mining_belt")
    return {"generated_at": now_iso(), "gaps": gaps}


def write_gaps(root: Path, run_dir: Path, gaps_doc: dict) -> None:
    from shapely.geometry import LineString, mapping
    from shapely.ops import transform as shp_transform
    from pyproj import Transformer
    from .river import river_segments
    rivers = {x["id"]: x for x in river_segments(Path(root))}
    fwd = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
    inv = Transformer.from_crs("EPSG:32651", "EPSG:4326", always_xy=True)
    write_jsonl(run_dir / "gap_tasks.jsonl", gaps_doc["gaps"])
    feats = []
    nonspatial = []
    for g in gaps_doc["gaps"]:
        geom = None
        sid = g.get("scope_id")
        if sid in rivers and len(rivers[sid].get("line_lonlat") or []) >= 2:
            line_utm = shp_transform(fwd.transform,
                                     LineString(rivers[sid]["line_lonlat"]))
            corridor = line_utm.buffer(300.0)
            geom = mapping(shp_transform(inv.transform, corridor))
        elif g.get("bbox"):
            b = g["bbox"]
            geom = {"type": "Polygon", "coordinates": [[
                [b[0], b[1]], [b[2], b[1]], [b[2], b[3]], [b[0], b[3]],
                [b[0], b[1]]]]}
        if geom is None:
            nonspatial.append(g)
            continue
        feats.append({"type": "Feature", "geometry": geom, "properties": {
            "gap_id": g["gap_id"], "scope_id": g["scope_id"],
            "behavior": g["behavior"], "role": g["role"],
            "reason": g["reason"], "priority": g["priority"],
            "status": g["status"], "acquisition_state": g["acquisition_state"],
            "expected_items": g["expected_items"],
            "local_items_found": g["local_items_found"],
            "next_action": g["next_action"],
            "affected_tasks": g["affected_tasks"],
            "blocking_scope": g["blocking_scope"],
            "spatial": True, "cost_cny": 0,
        }})
    write_json(run_dir / "gaps.geojson", {
        "type": "FeatureCollection", "generated_at": now_iso(),
        "features": feats,
        "note": "仅空间缺口；无空间范围的全局任务见 gap_tasks_nonspatial.jsonl"})
    write_jsonl(run_dir / "gap_tasks_nonspatial.jsonl", nonspatial)


class AgentTools:
    """手册 10.2 的 11 个工具契约：真实执行优先，上下文缺失时显式报错。"""

    def __init__(self, context: dict[str, Any]):
        self.ctx = context

    def inspect_data_inventory(self, scope: str, time_range: dict,
                               asset_catalog: str) -> dict:
        rows = [a for a in read_jsonl(asset_catalog)
                if scope in ("*", None, "") or a.get("scope_id") == scope]
        return {
            "tool": "inspect_data_inventory", "scope": scope,
            "files": len(rows),
            "present": sum(1 for a in rows if a.get("state") not in
                           ("missing", "corrupt", "metadata_only")),
            "hash_ok": sum(1 for a in rows if a.get("sha256") and (
                a.get("expected_sha256") in (None, a.get("sha256")))),
            "unique_observations": len({a.get("observation_id") for a in rows
                                        if a.get("observation_id")}),
            "unique_dates": len({a.get("date") for a in rows if a.get("date")}),
            "damaged": [a.get("asset_id") for a in rows
                        if a.get("state") in ("mismatch", "corrupt")],
            "items": rows[:50],
        }

    def check_task_readiness(self, scope: str, behavior: str,
                             requirement_version: str) -> dict:
        return self.ctx.get("readiness", {}).get(scope, {}).get(
            "branches", {}).get(behavior) or {
            "tool": "check_task_readiness", "scope": scope, "behavior": behavior,
            "executable": False, "status": "blocked",
            "blocking": ["not_evaluated_in_current_context"]}

    def find_missing_observations(self, scope: str, grid: str,
                                  time_window: str) -> dict:
        gaps = [g for g in self.ctx.get("gaps", [])
                if g.get("scope_id") in (scope, "*") or
                (scope == "river_pilot" and str(g.get("scope_id", "")).startswith("R-"))]
        return {"tool": "find_missing_observations", "scope": scope,
                "gaps": [{"gap_id": g["gap_id"], "reason": g["reason"],
                          "status": g["status"],
                          "acquisition_state": g["acquisition_state"]} for g in gaps],
                "zero_event_scope_still_checked": True}

    def search_available_scenes(self, gap_id: str, allowed_sources: list[str],
                                time_window: str, public_bbox: list[float]) -> dict:
        adapter = self.ctx.get("adapter")
        if adapter is None:
            return {"tool": "search_available_scenes", "gap_id": gap_id,
                    "status": "blocked", "executed": False,
                    "reason": "no_authorized_adapter_context"}
        if "earth_search" in allowed_sources or not allowed_sources:
            try:
                res = adapter.search_earth_search(public_bbox, time_window, max_items=50)
                items = [{"id": it.get("id"),
                          "datetime": (it.get("properties") or {}).get("datetime"),
                          "cloud_cover": (it.get("properties") or {}).get("eo:cloud_cover")}
                         for it in res.get("items") or []]
                return {"tool": "search_available_scenes", "gap_id": gap_id,
                        "executed": True, "provider": "earth_search",
                        "policy_basis": adapter.policy.providers["earth_search"]["free_basis"],
                        "items": items[:20], "items_found": len(items),
                        "pages": res.get("pages"), "paid_calls": 0}
            except Exception as exc:  # noqa: BLE001
                return {"tool": "search_available_scenes", "gap_id": gap_id,
                        "executed": False,
                        "status": "blocked" if isinstance(exc, PermissionError) else "failed",
                        "error": f"{type(exc).__name__}: {exc}",
                        "paid_calls": 0}
        return {"tool": "search_available_scenes", "gap_id": gap_id,
                "executed": False, "reason": "no_registered_adapter_for_source"}

    def fetch_authorized_data(self, asset_id: str, byte_limit: int,
                              staging_path: str) -> dict:
        cb = self.ctx.get("fetch_callback")
        if cb is None:
            return {"tool": "fetch_authorized_data", "asset_id": asset_id,
                    "executed": False, "status": "blocked",
                    "reason": "no_authorized_fetcher_context", "paid_calls": 0}
        try:
            res = cb(asset_id=asset_id, byte_limit=byte_limit,
                     staging_path=staging_path)
            res = dict(res or {})
            ok = res.get("ok", True)
            executed = bool(res.get("executed", ok)) and bool(ok)
            if res.get("status") in ("blocked", "failed", "unresolved"):
                executed = False
            out = {
                **res,
                "tool": "fetch_authorized_data",
                "executed": executed,
                "asset_id": asset_id,
                "byte_limit": byte_limit,
                "staging_path": staging_path,
                "paid_calls": int(res.get("paid_calls") or 0),
            }
            if executed:
                out.setdefault("policy_checked", True)
            return out
        except Exception as exc:  # noqa: BLE001
            return {"tool": "fetch_authorized_data", "asset_id": asset_id,
                    "executed": False, "status": "failed",
                    "reason": f"{type(exc).__name__}: {exc}", "paid_calls": 0}

    def validate_new_assets(self, metadata: dict, file_path: str,
                            quality_gates: dict) -> dict:
        from .preprocess import validate_chip
        import numpy as np
        import rasterio

        meta = dict(metadata or {})
        gates = dict(quality_gates or {})
        sensor = str(meta.get("sensor") or ("sentinel-1" if meta.get("polarization") else "sentinel-2")).lower()
        p = Path(file_path)
        if not p.is_file():
            return {"tool": "validate_new_assets", "usable": False,
                    "checks": {"ok": False, "errors": ["file_missing"]},
                    "can_use_for": [], "reason": "file_missing"}

        # 支持 SAR / 静态栅格 / 光学分传感器质检
        if "s1" in sensor or "sentinel-1" in sensor or sensor == "sar":
            errors = []
            details: dict[str, Any] = {"sensor": "sentinel-1"}
            try:
                with rasterio.open(p) as src:
                    arr = src.read(1).astype("float32")
                    details["crs"] = str(src.crs)
                    details["shape"] = [src.height, src.width]
                    details["count"] = src.count
                    if not src.crs:
                        errors.append("missing_crs")
                    if meta.get("polarization") and meta["polarization"] not in ("VV", "VH", "VV+VH"):
                        errors.append(f"invalid_polarization:{meta['polarization']}")
                    finite = np.isfinite(arr)
                    valid = finite & (arr > -45.0) & (arr < 15.0)
                    vr = float(valid.sum()) / max(arr.size, 1)
                    details["valid_ratio_db"] = round(vr, 4)
                    if finite.any() and float(np.nanmax(arr[finite])) > 20.0 and meta.get("unit") == "db":
                        errors.append("sar_unit_not_db")
                    min_vr = float(gates.get("min_valid_ratio", 0.30))
                    if vr < min_vr:
                        errors.append(f"sar_valid_below_{min_vr}")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"raster_open_failed:{type(exc).__name__}")
            usable = not errors
            return {"tool": "validate_new_assets", "usable": usable,
                    "checks": {"ok": usable, "errors": errors, **details},
                    "can_use_for": ["sar_water_scatter"] if usable else [],
                    "reason": ";".join(errors) or None}

        if sensor in ("static", "dem", "hand", "jrc_gsw"):
            errors = []
            details = {"sensor": sensor}
            try:
                with rasterio.open(p) as src:
                    arr = src.read(1).astype("float32")
                    details["crs"] = str(src.crs)
                    details["shape"] = [src.height, src.width]
                    if not src.crs:
                        errors.append("missing_crs")
                    nd = src.nodata
                    valid = np.isfinite(arr) & ((arr != nd) if nd is not None else True)
                    vr = float(valid.sum()) / max(arr.size, 1)
                    details["valid_ratio"] = round(vr, 4)
                    if vr <= 0.0:
                        errors.append("static_empty_valid")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"raster_open_failed:{type(exc).__name__}")
            usable = not errors
            return {"tool": "validate_new_assets", "usable": usable,
                    "checks": {"ok": usable, "errors": errors, **details},
                    "can_use_for": ["terrain_hydro_context"] if usable else [],
                    "reason": ";".join(errors) or None}

        r = validate_chip(file_path, expected_bands=meta.get("bands"))
        min_vr = float(gates.get("min_valid_ratio", 0.0))
        if r.get("ok") and r.get("valid_ratio") is not None and float(r["valid_ratio"]) < min_vr:
            r["ok"] = False
            r["errors"].append(f"valid_ratio_below_{min_vr}")
        return {"tool": "validate_new_assets", "usable": r["ok"],
                "checks": r, "can_use_for": ["optical_change"] if r["ok"] else [],
                "reason": ";".join(r["errors"]) or None}

    def run_behavior_detector(self, input_hashes: list[str],
                              detector_version: str, scope: str) -> dict:
        cb = self.ctx.get("detector_callback")
        if cb is None:
            return {"tool": "run_behavior_detector", "executed": False,
                    "status": "blocked", "reason": "no_detector_context",
                    "scope": scope, "detector_version": detector_version,
                    "input_hashes": list(input_hashes)}
        try:
            res = cb(input_hashes=input_hashes, detector_version=detector_version,
                     scope=scope)
            res = dict(res or {})
            ok = res.get("ok", True)
            executed = bool(res.get("executed", ok)) and bool(ok)
            if res.get("status") in ("input_mismatch", "failed", "blocked"):
                executed = False
            res.update({"tool": "run_behavior_detector", "executed": executed,
                        "scope": scope, "detector_version": detector_version,
                        "input_hashes": list(input_hashes)})
            return res
        except Exception as exc:  # noqa: BLE001
            return {"tool": "run_behavior_detector", "executed": False,
                    "status": "failed", "reason": f"{type(exc).__name__}: {exc}"}

    def check_counter_evidence(self, candidate: dict, time_env: dict) -> dict:
        ce = list(candidate.get("counter_evidence") or [])
        env = dict(time_env or {})
        support = dict(candidate.get("change_metrics") or {})
        exclude: list[dict] = []
        conflict: list[dict] = []
        pending: list[str] = []
        evidence_links: list[str] = []

        if env.get("water_level_measured") is not None:
            evidence_links.append(str(env.get("hydro_ref") or "hydrology_station"))
            if env.get("natural_flood_drawdown"):
                exclude.append({"factor": "hydrology", "reason": "matched_water_level_drawdown"})
        else:
            pending.append("hydrology_station_match")

        if env.get("permit_status") == "authorized_covered":
            exclude.append({"factor": "permit", "reason": "within_valid_permit_boundary",
                            "ref": env.get("permit_ref")})
            evidence_links.append(str(env.get("permit_ref") or "permit_ledger"))
        elif env.get("permit_status") in (None, "insufficient_records", "unknown"):
            pending.append("permit_boundary")

        if env.get("engineering_overlap"):
            exclude.append({"factor": "engineering", "reason": str(env["engineering_overlap"])})
        conflict_val = env.get("optical_sar_conflict") or candidate.get("optical_sar_conflict")
        if conflict_val:
            conflict.append({"factor": "sensor_conflict", "detail": str(conflict_val)})
        for c in ce:
            if any(tok in str(c) for tok in ("需排除", "未排除", "not_excluded", "missing", "no_")):
                pending.append(str(c))
        pending_unique = list(dict.fromkeys(pending or ["alternative_land_use"]))
        upgrade_allowed = bool(not pending_unique and not exclude and not conflict and support)
        return {
            "tool": "check_counter_evidence",
            "supports": support,
            "support": support,
            "excludes": exclude,
            "exclude": exclude,
            "conflicts": conflict,
            "conflict": conflict,
            "missing": pending_unique,
            "pending": pending_unique,
            "evidence_links": evidence_links,
            "upgrade_allowed": upgrade_allowed,
            "note": "反证、水文与许可逐项核对；缺关键实测资料时不升级高可信",
        }

    def create_data_request(self, gap: dict, attempted: list[dict]) -> dict:
        return {"tool": "create_data_request", "gap_id": gap.get("gap_id"),
                "spec": gap.get("required_spec") or {},
                "impact": gap.get("affected_tasks") or [],
                "acceptable_substitutes": gap.get("required_spec", {}).get(
                    "substitutes", ["同期其他独立免费光学", "独立雷达支路"]),
                "attempted": attempted,
                "next_check_condition": gap.get("next_check_at") or
                "待新影像/授权状态变化或到达 retry_after",
                "no_auto_purchase": True}

    def rerun_affected_tasks(self, changed_assets: list[str],
                             dependencies: dict, old_run_id: str) -> dict:
        cb = self.ctx.get("rerun_callback")
        affected = set()
        for asset in changed_assets:
            affected |= set(dependencies.get(asset) or [])
        if not changed_assets or not affected:
            return {"tool": "rerun_affected_tasks", "executed": False,
                    "status": "no_affected_tasks",
                    "old_run_id": old_run_id, "affected_tasks": [],
                    "changed_assets": list(changed_assets),
                    "scope": "无匹配的下游依赖任务，零重算"}
        if cb is None:
            return {"tool": "rerun_affected_tasks", "executed": False,
                    "status": "plan_only_no_executor",
                    "old_run_id": old_run_id, "affected_tasks": sorted(affected),
                    "changed_assets": list(changed_assets),
                    "scope": "无执行回调(plan-only)，仅将只重算上述 affected_tasks（其余任务不重算）"}
        try:
            res = cb(changed_assets=changed_assets, dependencies=dependencies,
                     old_run_id=old_run_id)
            res = dict(res or {})
            ok = res.get("ok", True)
            executed = bool(res.get("executed", ok)) and bool(ok)
            if res.get("status") in ("no_affected_tasks", "failed", "blocked"):
                executed = False
            res.update({"tool": "rerun_affected_tasks", "executed": executed,
                        "old_run_id": old_run_id,
                        "affected_tasks": sorted(affected),
                        "changed_assets": list(changed_assets)})
            return res
        except Exception as exc:  # noqa: BLE001
            return {"tool": "rerun_affected_tasks", "executed": False,
                    "status": "failed", "reason": f"{type(exc).__name__}: {exc}"}

    def explain_detection_result(self, event_id: str, frozen_evidence: dict) -> dict:
        return {"tool": "explain_detection_result", "event_id": event_id,
                "facts": frozen_evidence, "boundary":
                "遥感线索；不构成违法结论；未取得现场回执"}

    def explain_missed_detection(self, area_id: str, frozen_evidence: dict) -> dict:
        return {"tool": "explain_missed_detection", "area_id": area_id,
                "first_blocking_stage": frozen_evidence.get("first_blocking_stage"),
                "observability": frozen_evidence.get("observability"),
                "boundary": "先判可观测性，再判检测口径"}


def make_receipt(run_dir: Path, gaps_doc: dict, restore_summary: dict | None,
                 comparison: dict | None = None) -> dict:
    ledger = read_jsonl(run_dir / "acquisition_ledger.jsonl")
    paid_calls = sum(1 for row in ledger
                     if float(row.get("estimated_cost_cny") or 0) > 0
                     or row.get("operation") in ("paid", "trial", "requester_pays"))
    denied = sum(1 for row in ledger if row.get("allowed") is False)
    gaps = gaps_doc["gaps"]
    resolved = [g for g in gaps if g["status"] == "resolved"]
    remaining = [g for g in gaps if g["status"] != "resolved"]
    cmp = comparison or {}
    counts = cmp.get("counts") or {}
    rs = restore_summary or {}
    sc = rs.get("state_counts") or {}
    added_assets = (int(sc.get("exact", 0)) + int(sc.get("rebuilt", 0)) +
                    int(sc.get("substitute", 0))) if sc else (
        int(rs.get("exact", 0)) + int(rs.get("rebuilt", 0)) +
        int(rs.get("substitute", 0)))
    # 补数自由文本从实际结果生成
    river_meta = read_jsonl(run_dir / "river_replay_summary.json") if False else None
    try:
        rsum = json.loads((run_dir / "river_replay_summary.json").read_text("utf-8"))
    except Exception:  # noqa: BLE001
        rsum = {}
    text = (
        f"本轮可用资产 {added_assets} 个（exact {sc.get('exact', 0)} / rebuilt {sc.get('rebuilt', 0)}），"
        f"独立日期 {cmp.get('observation_dates', rs.get('new_independent_dates', 0))} 天，"
        f"矿带共同有效比例 {cmp.get('coverage_after')}。"
        f"重算 {cmp.get('reanalyzed_units', 0)} 个单元，"
        f"旧发布 3 条与新结果空间匹配 {len(cmp.get('geometry_iou') or [])} 条；"
        f"新增/保留/降级/撤回 {counts.get('added', 0)}/{counts.get('retained', 0)}/"
        f"{counts.get('downgraded', 0)}/{counts.get('withdrawn', 0)}（几何偏移 "
        f"{counts.get('shifted_geometry', 0)}）。河道最终候选 "
        f"{rsum.get('candidates_total', 'null')} 条。"
        f"缺口 resolved {len(resolved)} 项、未解决 {len(remaining)} 项"
        f"（{', '.join(g['gap_id'] for g in remaining) or '无'}）。"
        f"本轮付费调用 {paid_calls} 次（策略拒绝 {denied} 次，均未发出请求），依据见请求账本。"
    )
    receipt = {"generated_at": now_iso(), "text": text,
               "paid_calls": paid_calls, "denied_before_request": denied,
               "resolved_gaps": [g["gap_id"] for g in resolved],
               "remaining_gaps": [g["gap_id"] for g in remaining],
               "restored_summary": restore_summary, "comparison": cmp}
    append_jsonl(run_dir / "gap_receipts.jsonl", receipt)
    return receipt


def rerun_mining_after_restore(root: Path, run_dir: Path,
                               as_of: str = "2026-09-25") -> dict:
    """定向重算矿带；run_id 由输入哈希与规则版本确定，回执唯一可追溯。"""
    from .mining import run_behavior_detectors
    from .preprocess import preprocess_restored
    from .util import sha256_text
    restored = run_dir / "restored" / "mining_belt"
    input_hashes: list[str] = []
    for mp in sorted(restored.glob("manifest_*.json")):
        try:
            doc = json.loads(mp.read_text("utf-8"))
            input_hashes += [s.get("sha256") or s.get("restored_sha256")
                             for s in doc.get("scenes") or []]
        except Exception:  # noqa: BLE001
            pass
    input_hash = sha256_text("|".join(sorted(h for h in input_hashes if h)))
    rule_version = "mining_rules_rsfree_v1"
    pre_p = run_dir / "preprocess_report.json"
    mr_p = run_dir / "mining_behavior_results.json"
    existing_mr = None
    existing_t04 = None
    if pre_p.is_file() and mr_p.is_file():
        try:
            existing_mr = json.loads(mr_p.read_text("utf-8"))
            existing_t04 = json.loads(pre_p.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            existing_mr = None
            existing_t04 = None
    reused = bool(
        existing_mr and existing_t04
        and existing_mr.get("input_hash") == input_hash
        and existing_mr.get("rule_version") == rule_version
        and existing_mr.get("status") != "gap"
    )
    if reused:
        t04 = existing_t04
        out = existing_mr
    else:
        t04 = preprocess_restored(root, restored, run_dir)
        out = run_behavior_detectors(root, restored, run_dir, as_of="2026-09-22")
        if isinstance(out, dict):
            out["input_hash"] = input_hash
            out["rule_version"] = rule_version
            write_json(mr_p, out)
    old_pkg = root / "data/yantai_releases/yt-nrt-20261210-022000-openw"
    old_cands = []
    if (old_pkg / "candidates.geojson").is_file():
        old_cands = json.loads((old_pkg / "candidates.geojson").read_text("utf-8")).get(
            "features") or []
    new_cands = out.get("events_by_behavior", {}).get("S1-2") or []
    old_ids = {f["properties"].get("event_id") for f in old_cands}
    new_ids = {f["properties"].get("event_id") for f in new_cands}
    retained_ids = sorted(old_ids & new_ids)
    from shapely.geometry import shape
    matched_pairs = []
    old_matched, new_matched = set(), set()
    for of in old_cands:
        om = of["properties"].get("event_id")
        try:
            a = shape(of["geometry"])
        except Exception:  # noqa: BLE001
            continue
        best = None
        for nf in new_cands:
            nm = nf["properties"].get("event_id")
            try:
                b = shape(nf["geometry"])
                inter = a.intersection(b).area
                union = a.union(b).area
                iou = inter / union if union > 0 else 0.0
            except Exception:  # noqa: BLE001
                continue
            if best is None or iou > best[0]:
                best = (iou, nm)
        if best and best[0] >= 0.5:
            old_matched.add(om)
            new_matched.add(best[1])
            matched_pairs.append({"old_event_id": om, "new_event_id": best[1],
                                  "iou": round(best[0], 4),
                                  "exact_id": om == best[1]})
    matched_pairs.sort(key=lambda x: (not x["exact_id"], -x["iou"]))
    shifted = sorted(o for o in old_matched if o not in retained_ids)
    added = sorted(n for n in new_ids if n not in new_matched)
    withdrawn = sorted(old_ids - old_matched)
    cov = t04.get("coverage") or {}
    cmp = {
        "old_release": "yt-nrt-20261210-022000-openw",
        "old_candidate_count": len(old_cands),
        "new_candidate_count": len(new_cands),
        "retained_ids": sorted(old_matched), "retained_exact_ids": sorted(
            set(retained_ids) & new_ids),
        "shifted_geometry_ids": shifted,
        "added_ids": added, "withdrawn_ids": withdrawn,
        "geometry_iou": matched_pairs,
        "counts": {"added": len(added), "retained": len(old_matched),
                   "downgraded": 0, "withdrawn": len(withdrawn),
                   "shifted_geometry": len(shifted)},
        "coverage_after": cov.get("common_valid_ratio"),
        "coverage_before": 0.0 if not cov.get("valid_assets") else None,
        "common_valid_area_m2": cov.get("common_valid_area_m2"),
        "same_date_mask_merge": t04.get("same_date_mask_merge"),
        "reanalyzed_units": 1,
        "restored_assets": cov.get("valid_assets"),
        "observation_dates": cov.get("independent_observation_dates"),
        "beam": "mining_belt_replay",
    }
    write_json(run_dir / "comparison.json", cmp)
    input_hashes = []
    for mp in sorted((restored).glob("manifest_*.json")):
        try:
            doc = json.loads(mp.read_text("utf-8"))
            input_hashes += [s.get("sha256") or s.get("restored_sha256")
                             for s in doc.get("scenes") or []]
        except Exception:  # noqa: BLE001
            pass
    input_hash = sha256_text("|".join(sorted(h for h in input_hashes if h)))
    rule_version = "mining_rules_rsfree_v1"
    run_id = "rsfree-recompute-" + sha256_text(
        f"{input_hash}|{rule_version}|2026-09-22")[:12]
    from .util import write_jsonl as _wj
    legacy = run_dir / "recompute_receipts_legacy.jsonl"
    cur = run_dir / "recompute_receipts.jsonl"
    if cur.is_file() and not legacy.is_file():
        legacy.write_text(cur.read_text(encoding="utf-8"), encoding="utf-8")
    receipt = {
        "generated_at": now_iso(), "new_run_id": run_id,
        "input_hash": input_hash, "rule_version": rule_version,
        "changed_assets": cov.get("valid_assets"),
        "trigger": "restored_assets_complete_or_changed",
        "reused": reused,
        "comparison": cmp,
        "behavior_result_path": rel(run_dir / "mining_behavior_results.json", root),
    }
    _wj(cur, [receipt])
    return {"t04": t04, "behavior": out, "comparison": cmp, "receipt": receipt}



def rerun_affected_tasks(changed_assets: list[str], dependencies: dict,
                         old_run_id: str) -> dict:
    return AgentTools({}).rerun_affected_tasks(changed_assets, dependencies,
                                               old_run_id)
