"""T01 资产目录、需求表、覆盖表与任务可执行性判定。"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np

from .util import now_iso, rel, sha256_file, write_json, write_jsonl

RIVER_REQUIREMENTS = [
    ("S5-1", "beach_dry_mining", "optical"),
    ("S5-2o", "in_water_optical", "optical"),
    ("S5-2s", "in_water_sar", "sar"),
    ("S5-3", "bank_excavation", "optical"),
    ("S5-4", "nearshore_sea_sand", "optical+sar"),
]
MINING_REQUIREMENTS = [
    ("S1-1", "new_open_pit", "optical"),
    ("S1-2", "old_mine_expansion", "optical"),
    ("S1-3", "pit_interior_activity", "optical"),
    ("S2", "underground_deformation", "sar_slc"),
    ("S7", "remining", "optical"),
]


def _asset_from_scene(scope: str, scene: dict, base: Path, restored_dir: Path | None,
                      restored_index: dict[str, dict]) -> dict[str, Any]:
    scene_id = scene["scene_id"]
    expected = scene.get("sha256")
    original = base / (scene.get("chip") or "")
    restored = None
    if restored_dir is not None:
        candidates = list(restored_dir.glob(f"chips/*/{scene_id}.tif"))
        restored = candidates[0] if candidates else None
    local_path = restored if restored and restored.is_file() else (
        original if original.is_file() else None)
    state = "missing"
    actual = None
    relation = None
    if local_path is not None:
        actual = sha256_file(local_path)
        if expected and actual == expected:
            state, relation = "exact", "exact_replay"
        elif expected:
            state, relation = "rebuilt", "rebuilt_same_scene"
        else:
            state, relation = "substitute", "substitute_unverified"
    if scene_id in restored_index and restored_index[scene_id].get("status"):
        state = restored_index[scene_id]["status"]
        relation = restored_index[scene_id].get("relation", relation)
        if restored_index[scene_id].get("chip"):
            local_path = Path(restored_index[scene_id]["chip"])
            if not local_path.is_absolute():
                local_path = Path.cwd() / local_path
    date = str(scene.get("date") or str(scene.get("datetime") or "")[:10])
    orbit = scene.get("relative_orbit")
    return {
        "scope_id": scope,
        "asset_id": f"{scope}::{scene_id}",
        "provider": "aws_sentinel_cogs_earth_search" if scope == "mining_belt"
                    else "local_cached_public_cog",
        "collection": scene.get("collection", "sentinel-2-l2a"),
        "product_id": scene.get("product_id") or scene_id,
        "scene_id": scene_id,
        "tile": scene.get("tile"),
        "relative_orbit": orbit,
        "pass_direction": scene.get("pass") or scene.get("orbit_state"),
        "polarization": scene.get("polarization"),
        "datetime": scene.get("datetime"),
        "date": date,
        "platform": scene.get("platform"),
        "processing_baseline": scene.get("processing_baseline"),
        "scale_mode": scene.get("scale_mode"),
        "boa_offset_applied": scene.get("boa_offset_applied"),
        "resolution_m": scene.get("resolution", 20),
        "crs": scene.get("crs", "EPSG:32651"),
        "bands": scene.get("band_order") or
                 ["blue", "green", "red", "nir", "swir16", "swir22", "scl"],
        "valid_ratio_declared": scene.get("valid_ratio"),
        "water_ratio_declared": scene.get("water_ratio"),
        "license": "Copernicus Sentinel Data Terms (free, open)",
        "source_terms_url": "https://registry.opendata.aws/sentinel-2-l2a-cogs/",
        "state": state,
        "relation": relation,
        "expected_sha256": expected,
        "sha256": actual,
        "local_path": rel(local_path, Path.cwd()) if local_path else None,
        "degraded_flags": (["no_local_raster"] if state == "missing"
                           else (["hash_differs_from_original"]
                                 if state == "rebuilt" else
                                 (["file_missing"] if state == "missing" else []))),
        "acquisition_id": f"S2|{date}|{orbit}",
        "observation_id": f"S2|{date}|{orbit}",
        "duplicate_of": scene.get("duplicate_of"),
        "dup_group": scene.get("dup_group"),
        "version": 1,
        "updated_at": now_iso(),
    }


def _restored_index(restored_dir: Path | None) -> dict[str, dict]:
    idx: dict[str, dict] = {}
    if not restored_dir or not restored_dir.exists():
        return idx
    for p in sorted(restored_dir.glob("manifest_*.json")):
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        for s in doc.get("scenes") or []:
            if s.get("scene_id"):
                # chip 相对 workspace 根
                item = dict(s)
                idx[s["scene_id"]] = item
    return idx


def _load_restored_state(path: Path | None) -> dict[str, dict]:
    out = {}
    if not path or not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("scene_id"):
            out[row["scene_id"]] = row
    return out


def build_assets(root: Path, restored_dir: Path | None = None,
                 state_path: Path | None = None) -> dict[str, Any]:
    root = Path(root)
    assets: list[dict[str, Any]] = []
    mb_base = root / "data" / "yantai_open_cache" / "mining_belt"
    mb_manifest = json.loads((mb_base / "manifest_2022_2026.json").read_text("utf-8"))
    restored = _load_restored_state(state_path)
    r_idx = _restored_index(restored_dir)
    for sid, row in restored.items():
        if sid not in r_idx and row.get("chip"):
            r_idx[sid] = row
    for scene in mb_manifest.get("scenes") or []:
        scene["_manifest_path"] = str(mb_base / "manifest_2022_2026.json")
        a = _asset_from_scene("mining_belt", scene, mb_base, restored_dir, r_idx)
        a["license"] = "Copernicus Sentinel Data Terms (free, open)"
        assets.append(a)
    # 冒烟探针与农业负对照：独立 scope，不能替换矿带
    for scope, sub, note in (
        ("ann02_probe", "ann02_probe", "读图/配准冒烟，不可替换整矿带"),
        ("A_control", "A_control", "农业负对照，不可替换整矿带"),
    ):
        base = root / "data" / "yantai_open_cache" / sub
        mp = sorted(base.glob("manifest_*.json"))
        if not mp:
            continue
        doc = json.loads(mp[0].read_text("utf-8"))
        for scene in doc.get("scenes") or []:
            scene["_manifest_path"] = str(mp[0])
            a = _asset_from_scene(scope, scene, base, None, {})
            a["note"] = note
            assets.append(a)
    # 河道本地 GEE 栅格（只登记唯一场景身份，不作为新增观测）
    river_assets = _river_stack_assets(root)
    assets.extend(river_assets)
    return {"assets": assets, "generated_at": now_iso(),
            "counts_by_scope": dict(Counter(a["scope_id"] for a in assets)),
            "counts_by_state": dict(Counter(a["state"] for a in assets))}


def _river_stack_assets(root: Path) -> list[dict[str, Any]]:
    stack = root / "data" / "yantai_gee" / "river_d2_20261207" / "river_stack"
    if not stack.exists():
        return []
    out = []
    seen: set[tuple] = set()
    for meta_path in sorted(stack.glob("R-*/*/*meta.json")):
        seg = meta_path.parent.parent.name
        dt = meta_path.parent.name
        role = meta_path.stem.replace("_meta", "")
        try:
            meta = json.loads(meta_path.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            continue
        for sensor in ("s2", "s1"):
            info = meta.get(sensor) or {}
            for sid in info.get("scenes") or []:
                key = (seg, dt, role, sensor, sid)
                if key in seen:
                    continue
                seen.add(key)
                out.append({
                    "scope_id": f"river::{seg}",
                    "asset_id": f"river::{seg}::{sid}::{role}",
                    "provider": "local_existing_gee_export",
                    "collection": "sentinel-2-l2a" if sensor == "s2" else
                                  "sentinel-1-grd",
                    "product_id": sid,
                    "scene_id": sid,
                    "date": meta.get("date"),
                    "window_target_date": dt,
                    "role": role,
                    "sensor": sensor,
                    "relative_orbit": info.get("relative_orbit"),
                    "pass_direction": info.get("pass"),
                    "state": "exact_local_reference" if meta_path.with_name(
                        f"{role}_{sensor}_t00.tif").is_file() else "metadata_only",
                    "license": "Copernicus Sentinel Data Terms (free, open)",
                    "source_note": "本地已有栅格；本轮仅重算，不新增观测",
                    "updated_at": now_iso(),
                })
    return out


def build_requirements(root: Path) -> list[dict[str, Any]]:
    reqs: list[dict[str, Any]] = []
    windows = {
        "baseline": {"start": "2022-01-01", "end": "2024-12-31"},
        "target": {"start": "2025-01-01", "end": "2026-09-22"},
    }
    for code, behavior, sensor in MINING_REQUIREMENTS:
        reqs.append({
            "requirement_id": f"REQ-mining_belt-{code}",
            "scope_id": "mining_belt", "behavior": behavior,
            "behavior_code": code, "sensor": sensor,
            "product_level": "L2A" if sensor == "optical" else "SLC/形变产品",
            "time_window": windows,
            "roles": ["historical_baseline", "target",
                      "environment_reference", "permit"],
            "must_have": ["同期可比两期光学", "有效掩膜", "配准通过"]
            if sensor == "optical" else ["同轨 SLC 或合格形变产品"],
            "min_coverage": 0.70, "min_independent_dates": 2,
            "max_time_diff_days": 30 if sensor == "optical" else 365,
            "on_missing": "gap_and_block_branch",
        })
    river_ids = ["R-五龙河", "R-大沽夹河", "R-界河", "R-王河"]
    for rid in river_ids:
        for code, behavior, sensor in RIVER_REQUIREMENTS:
            allowed = "sar_only_branch" if sensor == "sar" else "degraded_or_gap"
            reqs.append({
                "requirement_id": f"REQ-{rid}-{code}",
                "scope_id": rid, "behavior": behavior, "behavior_code": code,
                "sensor": sensor,
                "product_level": "S2 L2A 8-band" if sensor == "optical" else "S1 GRD/RTC",
                "time_window": {"target": "2026-11-19/2026-12-08",
                                "baseline": "2025-11-19/2025-12-20"},
                "roles": ["historical_baseline", "target", "independent",
                          "hydrology", "permit"],
                "must_have": ["河道几何/走廊", "共同有效区", "真实成像日期"],
                "min_coverage": 0.80,
                "min_independent_dates": 2,
                "max_time_diff_days": 24,
                "on_missing": allowed,
            })
    return reqs


def _river_geometry(river: dict, buffer_m: float = 300.0):
    from pyproj import Transformer
    from shapely.geometry import LineString, mapping
    from shapely.ops import transform as shp_transform
    coords = [(float(lon), float(lat)) for lat, lon in river.get("coords") or []]
    if len(coords) < 2:
        return None, None
    line = LineString(coords)
    fwd = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
    inv = Transformer.from_crs("EPSG:32651", "EPSG:4326", always_xy=True)
    line_utm = shp_transform(fwd.transform, line)
    corridor = line_utm.buffer(buffer_m)
    return mapping(shp_transform(inv.transform, corridor)), corridor.area / 1e6


def build_coverage(root: Path, assets_doc: dict | None = None) -> dict[str, Any]:
    root = Path(root)
    features: list[dict[str, Any]] = []
    # 矿带网格
    mb_manifest = json.loads((root / "data/yantai_open_cache/mining_belt/"
                              "manifest_2022_2026.json").read_text("utf-8"))
    bbox = mb_manifest["bbox"]
    from pyproj import Transformer
    fwd = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
    xs, ys = fwd.transform([bbox[0], bbox[2], bbox[0], bbox[2]],
                           [bbox[1], bbox[1], bbox[3], bbox[3]])
    area_m2 = abs(max(xs) - min(xs)) * abs(max(ys) - min(ys))
    if assets_doc is None:
        assets_doc = build_assets(root, None, None)
    mb_assets = [a for a in assets_doc.get("assets") or []
                 if a["scope_id"] == "mining_belt"]
    # 若调用方已恢复资产，覆盖由 preprocess 更新；此处先按原始状态
    present = [a for a in mb_assets if a["state"] in ("exact", "rebuilt", "substitute")]
    dates_present = sorted({a["date"] for a in present})
    features.append({
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [[
            [bbox[0], bbox[1]], [bbox[2], bbox[1]], [bbox[2], bbox[3]],
            [bbox[0], bbox[3]], [bbox[0], bbox[1]]]]},
        "properties": {
            "scope_id": "mining_belt", "domain": "land", "grid_id": "mining_belt_utm32651_20m",
            "target_area_m2": round(area_m2, 1),
            "valid_area_m2": round(area_m2 * (sum(
                float(a.get("valid_ratio_declared") or 0) for a in present)
                / len(present)), 1) if present else None,
            "common_valid_area_m2": None,
            "unknown_area_m2": round(area_m2, 1) if not present else None,
            "independent_observation_dates": len(dates_present),
            "last_valid_date": dates_present[-1] if dates_present else None,
            "declared_assets": 54, "local_assets_present": len(present),
            "detector_run": False,
            "status": "gap" if not present else (
                "degraded" if len(dates_present) < 6 else "valid_clear_or_candidate"),
            "skip_reason": "missing_raster" if not present else None,
            "updated_at": now_iso(),
        },
    })
    # 河道
    rivers_doc = json.loads((root / "data/yantai_rs/rivers_static.json").read_text("utf-8"))
    rivers = {it["id"]: it for it in rivers_doc.get("items") or []}
    full_path = root / "data/yantai_rs/rivers.json"
    if full_path.is_file():
        full_doc = json.loads(full_path.read_text("utf-8"))
        for it in full_doc.get("items") or []:
            if it.get("id") not in rivers and len(it.get("coords") or []) >= 2:
                rivers[it["id"]] = it
    manifest = json.loads((root / "data/yantai_river/d2_20261204/manifest.json").read_text("utf-8"))
    wb = manifest.get("water_balance") or {}
    for obs in manifest.get("observations") or []:
        sid = obs["segment_id"]
        river = rivers.get(sid)
        geom = None
        corridor_km2 = None
        if river:
            geom, corridor_km2 = _river_geometry(river, 300.0)
        stats = (wb.get(sid) or {}).get("stats") or {}
        geom_area = corridor_km2 or stats.get("corridor_km2")
        vr = obs.get("valid_ratio")
        valid_km2 = (geom_area * vr) if (geom_area is not None and vr is not None) else None
        status = obs.get("status")
        features.append({
            "type": "Feature", "geometry": geom,
            "properties": {
                "scope_id": sid, "domain": "river", "segment_name": obs.get("segment_name"),
                "target_area_km2": round(geom_area, 4) if geom_area else None,
                "valid_area_km2": round(valid_km2, 4) if valid_km2 is not None else None,
                "common_valid_area_km2": None,
                "unknown_area_km2": obs.get("unknown_km2"),
                "valid_ratio": vr,
                "source_mode": obs.get("source_mode") or stats.get("source_mode"),
                "optical_available": (obs.get("source_mode") or "").find("s2") >= 0,
                "sar_available": (obs.get("source_mode") or "").find("s1") >= 0,
                "independent_observation_dates": 1 if obs.get("date") else 0,
                "last_valid_date": obs.get("date") if status != "gap" else None,
                "candidates": obs.get("candidates"),
                "status": status,
                "geometry_source": ("rivers_static.json" if sid in {
                    x.get("id") for x in json.loads((root / "data/yantai_rs/rivers_static.json"
                                                    ).read_text("utf-8")).get("items") or []}
                    else ("rivers.json" if river else None)),
                "skip_reason": ("missing_river_geometry" if not river else
                                (obs.get("note") if status == "gap" else None)),
                "updated_at": now_iso(),
            },
        })
    return {"type": "FeatureCollection", "features": features,
            "generated_at": now_iso()}


def build_readiness(root: Path, audit: dict, assets_doc: dict) -> dict[str, Any]:
    mb_assets = [a for a in assets_doc["assets"] if a["scope_id"] == "mining_belt"]
    present = [a for a in mb_assets if a["state"] in ("exact", "rebuilt", "substitute")]
    dates = sorted({a["date"] for a in present})
    by_year = Counter(d[:4] for d in dates)
    baseline_dates = [d for d in dates if d[:4] in ("2022", "2023", "2024")]
    monitor_dates = [d for d in dates if d[:4] in ("2025", "2026")]
    optical_ready = len(baseline_dates) >= 1 and len(monitor_dates) >= 1
    mining = {}
    for code, behavior, sensor in MINING_REQUIREMENTS:
        if sensor == "sar_slc":
            mining[code] = {
                "behavior": behavior, "executable": False,
                "status": "blocked", "blocking": ["missing_verified_slc_or_deformation_product"],
                "degraded_condition": "仅保留地表异常，形变=null",
                "allowed_output": "仅地表异常，形变=null（deformation: null）",
            }
        else:
            mining[code] = {
                "behavior": behavior,
                "executable": optical_ready,
                "status": "degraded" if optical_ready and not (
                    len(baseline_dates) >= 3 and len(monitor_dates) >= 4) else (
                    "executable" if optical_ready else "blocked"),
                "blocking": [] if optical_ready else ["missing_baseline_or_target_optical"],
                "baseline_dates": len(baseline_dates),
                "monitor_dates": len(monitor_dates),
                "degraded_condition": "稀疏恢复场景下仅作局部可用；精确回放需 54 景全恢复",
                "allowed_output": "局部有效范围候选/缺口，不冒充整矿带已恢复",
            }
    rivers = {}
    for obs in audit["river"]["segments"]:
        sid = obs["segment_id"]
        if not obs["geometry_available"]:
            rivers[sid] = {
                "status": "blocked", "executable": False,
                "blocking": ["missing_river_geometry", "missing_s2_pre_post"],
                "allowed_output": "区域缺口与资料规格，不生成候选",
            }
            continue
        mode = obs.get("source_mode") or ""
        rivers[sid] = {
            "status": obs.get("status"),
            "executable_sar_only": "s1" in mode and "s2" not in mode,
            "executable_optical": "s2" in mode,
            "executable": obs.get("status") in ("valid", "degraded"),
            "blocking": [],
            "degraded_condition": (
                "valid_ratio<0.80 时报告 unknown 面积；sar_only 只允许独立雷达支路，"
                "禁止计算裸砂变化" if mode == "sar_only" or (
                    obs.get("valid_ratio") or 1) < 0.8 else None),
            "allowed_output": ("仅雷达/水体平衡支路" if mode == "sar_only"
                               else "双源或局部有效候选"),
        }
    return {
        "generated_at": now_iso(),
        "mining_belt": {
            "restored_assets": len(present), "declared_assets": len(mb_assets),
            "unique_observation_dates": len(dates),
            "dates_by_year": dict(by_year),
            "branches": mining,
        },
        "rivers": rivers,
    }


def build_inventory(root: str | Path, out_dir: str | Path,
                    restored_dir: str | Path | None = None) -> dict[str, Any]:
    root = Path(root).resolve()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    from .audit import run_audit
    audit_path = out_dir / "audit_t00.json"
    if audit_path.is_file():
        audit = json.loads(audit_path.read_text("utf-8"))
    else:
        audit = run_audit(root, out_dir)
    state_path = out_dir / "restoration_state.jsonl"
    assets_doc = build_assets(root, Path(restored_dir) if restored_dir else None,
                              state_path if state_path.is_file() else None)
    write_jsonl(out_dir / "assets.jsonl", assets_doc["assets"])
    write_json(out_dir / "assets_summary.json", {
        k: v for k, v in assets_doc.items() if k != "assets"})
    reqs = build_requirements(root)
    write_jsonl(out_dir / "requirements.jsonl", reqs)
    write_json(out_dir / "requirements_summary.json", {
        "count": len(reqs),
        "by_scope": dict(Counter(r["scope_id"] for r in reqs)),
        "by_behavior_code": dict(Counter(r["behavior_code"] for r in reqs)),
    })
    coverage = build_coverage(root, assets_doc)
    write_json(out_dir / "coverage.geojson", coverage)
    readiness = build_readiness(root, audit, assets_doc)
    write_json(out_dir / "readiness.json", readiness)
    summary = {
        "task_id": "T01", "generated_at": now_iso(),
        "assets": assets_doc["counts_by_scope"],
        "asset_states": assets_doc["counts_by_state"],
        "requirements": len(reqs),
        "coverage_features": len(coverage["features"]),
        "mining_restored": readiness["mining_belt"]["restored_assets"],
        "rivers": {k: v["status"] for k, v in readiness["rivers"].items()},
    }
    write_json(out_dir / "inventory_summary.json", summary)
    return summary
