"""T00 只读审计：数据、批次、哈希、证据链与写入副作用快照。"""
from __future__ import annotations

import csv
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

from .util import now_iso, sha256_file, write_json


def _hash_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"exists": False, "path": str(path)}
    return {"exists": True, "path": str(path), "size": path.stat().st_size,
            "sha256": sha256_file(path)}


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def audit_mining_belt(root: Path) -> dict[str, Any]:
    base = root / "data" / "yantai_open_cache" / "mining_belt"
    manifest_path = base / "manifest_2022_2026.json"
    manifest = _load_json(manifest_path)
    rows = []
    for scene in manifest.get("scenes") or []:
        chip = base / scene["chip"]
        if not chip.is_file():
            state = "missing"
        else:
            actual = sha256_file(chip)
            if not scene.get("sha256"):
                state = "no_reference_hash"
            elif actual == scene["sha256"]:
                state = "exact"
            else:
                state = "mismatch"
        rows.append({"scene_id": scene.get("scene_id"), "date": scene.get("date"),
                     "tile": scene.get("tile"), "state": state,
                     "declared_sha256": scene.get("sha256"),
                     "chip": scene.get("chip")})
    states = Counter(r["state"] for r in rows)
    dates = sorted({str(r["date"]) for r in rows if r["date"]})
    scenes = sorted({r["scene_id"] for r in rows if r["scene_id"]})
    return {
        "manifest": _hash_file(manifest_path),
        "aoi": manifest.get("aoi"), "bbox": manifest.get("bbox"),
        "crs": manifest.get("crs"), "resolution": manifest.get("resolution"),
        "band_order": manifest.get("band_order"),
        "declared_records": len(rows),
        "unique_scene_ids": len(scenes),
        "unique_dates": len(dates),
        "first_date": dates[0] if dates else None,
        "last_date": dates[-1] if dates else None,
        "state_counts": dict(states),
        "items": rows,
        "empty_scene_id": sum(1 for r in rows if not r["scene_id"]),
        "duplicate_scene_ids": [k for k, v in Counter(
            r["scene_id"] for r in rows).items() if v > 1],
        "dated_manifest_consistent": all(
            str(s.get("date")) == str(s.get("datetime") or "")[:10]
            for s in manifest.get("scenes") or []),
    }


def audit_probe_cache(root: Path) -> dict[str, Any]:
    base = root / "data" / "yantai_open_cache" / "ann02_probe"
    paths = sorted(base.glob("manifest_*.json"))
    if not paths:
        return {"exists": False}
    manifest = _load_json(paths[0])
    rows = []
    for scene in manifest.get("scenes") or []:
        chip = base / scene["chip"]
        state = "missing"
        if chip.is_file():
            state = "exact" if sha256_file(chip) == scene.get("sha256") else "mismatch"
        rows.append({"scene_id": scene.get("scene_id"), "date": scene.get("date"),
                     "state": state})
    return {"exists": True, "manifest": _hash_file(paths[0]),
            "scenes": len(rows),
            "state_counts": dict(Counter(r["state"] for r in rows)),
            "unique_dates": len({r["date"] for r in rows}),
            "bbox": manifest.get("bbox"), "items": rows}


def audit_release(root: Path) -> dict[str, Any]:
    latest_path = root / "data" / "yantai_releases" / "LATEST.json"
    latest = _load_json(latest_path)
    slot = (latest.get("slots") or {}).get("special_mining_belt") or {}
    run_id = slot.get("active_run_id")
    result: dict[str, Any] = {
        "latest": _hash_file(latest_path),
        "active_full_land": (latest.get("slots") or {}).get("yantai_full_land"),
        "special_mining_belt": slot,
        "run_id": run_id,
    }
    if not run_id:
        result["error"] = "no_active_mining_belt"
        return result
    pkg = root / "data" / "yantai_releases" / run_id
    checksum_path = pkg / "checksums.sha256"
    checks = {"total": 0, "ok": 0, "bad": []}
    if checksum_path.is_file():
        for line in checksum_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            h, _, name = line.partition("  ")
            name = name.strip()
            p = pkg / name
            checks["total"] += 1
            if p.is_file() and sha256_file(p) == h:
                checks["ok"] += 1
            else:
                checks["bad"].append(name)
    result["checksums"] = checks
    cand_path = pkg / "candidates.geojson"
    prov_path = pkg / "provenance_manifest.json"
    manifest_path = pkg / "manifest.json"
    funnel_path = pkg / "funnel_stats.json"
    candidates = _load_json(cand_path).get("features") or []
    provenance = _load_json(prov_path).get("events") or []
    manifest = _load_json(manifest_path)
    cand_ids = [f["properties"].get("event_id") for f in candidates]
    prov_ids = [e.get("event_id") for e in provenance]
    inter = sorted(set(cand_ids) & set(prov_ids))
    scene_refs = []
    for f in candidates:
        scene_refs.extend((f.get("properties") or {}).get("scene_ids") or [])
    manifest_ids = set(manifest.get("scene_ids") or [])
    funnel = _load_json(funnel_path)
    fu = funnel.get("funnel") or {}
    blocked = fu.get("blocked") or {}
    funnel_ok = sum(blocked.values()) + int(fu.get("events") or 0) == int(
        fu.get("components") or 0)
    result.update({
        "package_files": len([p for p in pkg.rglob("*") if p.is_file()]),
        "manifest": _hash_file(manifest_path),
        "manifest_summary": {
            "run_id": manifest.get("run_id"),
            "model_version": manifest.get("model_version"),
            "source_as_of": manifest.get("source_as_of"),
            "observed_through": manifest.get("observed_through"),
            "latest_evidence_date": manifest.get("latest_evidence_date"),
            "created_at": manifest.get("created_at"),
            "published_at": manifest.get("published_at"),
            "scene_count": manifest.get("scene_count"),
            "scene_ids_unique": len(manifest_ids),
        },
        "candidates": {
            "count": len(candidates), "event_ids": cand_ids,
            "empty_ids": sum(1 for x in cand_ids if not x),
            "duplicate_ids": [k for k, v in Counter(cand_ids).items() if v > 1],
            "provenance_count": len(provenance), "provenance_ids": prov_ids,
            "id_intersection": len(inter),
            "id_intersection_passed": len(inter) > 0 and set(cand_ids) == set(prov_ids),
            "scene_refs": len(scene_refs), "unique_scene_refs": len(set(scene_refs)),
            "scene_refs_subset_of_manifest": set(scene_refs) <= manifest_ids,
        },
        "funnel": {
            "raw": fu, "excluded_detail_count": len(funnel.get("excluded") or []),
            "blocked_sum": sum(blocked.values()),
            "funnel_equation_passed": funnel_ok,
            "funnel_equation": "components == sum(first_blocked) + events",
        },
    })
    return result


def audit_river(root: Path) -> dict[str, Any]:
    manifest_path = root / "data" / "yantai_river" / "d2_20261204" / "manifest.json"
    manifest = _load_json(manifest_path)
    rivers_doc = _load_json(root / "data" / "yantai_rs" / "rivers_static.json")
    river_ids = {it.get("id") for it in rivers_doc.get("items") or []}
    rivers_full_p = root / "data" / "yantai_rs" / "rivers.json"
    river_ids_all = set(river_ids)
    if rivers_full_p.is_file():
        full = _load_json(rivers_full_p)
        river_ids_all |= {it.get("id") for it in full.get("items") or []
                          if len(it.get("coords") or []) >= 2}
    observations = manifest.get("observations") or []
    water_balance = manifest.get("water_balance") or {}
    segs = []
    for obs in observations:
        sid = obs.get("segment_id")
        wb = (water_balance.get(sid) or {}).get("stats") or {}
        segs.append({
            "segment_id": sid, "status": obs.get("status"),
            "source_mode": obs.get("source_mode") or wb.get("source_mode"),
            "valid_ratio": obs.get("valid_ratio"),
            "candidates": obs.get("candidates"),
            "geometry_available": sid in river_ids_all,
            "geometry_source": ("rivers_static.json" if sid in river_ids
                                else ("rivers.json" if sid in river_ids_all else None)),
            "A_N_km2": obs.get("A_N_km2"), "A_R_km2": obs.get("A_R_km2"),
            "unknown_km2": obs.get("unknown_km2"),
        })
    # 11-24 与 12-04 target S1 场景去重检查
    stack = root / "data" / "yantai_gee" / "river_d2_20261207" / "river_stack"
    window_s1 = {}
    for seg in ("R-大沽夹河", "R-五龙河", "R-界河"):
        for dt in ("2026-11-24", "2026-12-04"):
            p = stack / seg / dt / "target_meta.json"
            if p.is_file():
                meta = _load_json(p)
                window_s1[f"{seg}|{dt}"] = {
                    "s1_scenes": (meta.get("s1") or {}).get("scenes"),
                    "s2_scenes": (meta.get("s2") or {}).get("scenes"),
                    "date": meta.get("date"),
                }
    same_s1 = []
    for seg in ("R-大沽夹河", "R-五龙河", "R-界河"):
        a = window_s1.get(f"{seg}|2026-11-24") or {}
        b = window_s1.get(f"{seg}|2026-12-04") or {}
        if a.get("s1_scenes") and a.get("s1_scenes") == b.get("s1_scenes"):
            same_s1.append(seg)
    whitelist_dir = root / "data" / "river_whitelist"
    whitelist = {}
    for name in ("river_blue_line.geojson", "sand_permits.geojson",
                 "dredging_projects.geojson"):
        p = whitelist_dir / name
        count = len((_load_json(p).get("features") or [])) if p.is_file() else None
        whitelist[name] = count
    multisource = _load_json(root / "data" / "yantai_multisource" / "acceptance.json")
    return {
        "manifest": _hash_file(manifest_path),
        "as_of": manifest.get("as_of"),
        "target_date": manifest.get("target_date"),
        "baseline_date": manifest.get("baseline_date"),
        "counts": manifest.get("counts"),
        "segments": segs,
        "river_static_ids": sorted(river_ids),
        "river_full_list_ids": sorted(river_ids_all),
        "missing_river_geometry": sorted({o.get("segment_id") for o in observations}
                                         - river_ids_all),
        "same_s1_across_windows": same_s1,
        "window_meta": window_s1,
        "whitelist_feature_counts": whitelist,
        "gscloud_accepted": ((multisource.get("platforms") or {}).get("gscloud")
                             or {}).get("accepted_run"),
        "multisource_result": multisource.get("result"),
        "multisource_failures": multisource.get("failures"),
        "limitations": manifest.get("limitations"),
    }


def audit_samples(root: Path) -> dict[str, Any]:
    def _csv(path: Path) -> list[dict]:
        if not path.is_file():
            return []
        with path.open(encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))
    verified = _csv(root / "data" / "yantai_samples" / "verified_labels.csv")
    field = _csv(root / "data" / "yantai_samples" /
                 "field_verification_30_20261209.csv")
    readiness_path = root / "data" / "yantai_samples" / "blind60" / "READINESS.json"
    readiness = _load_json(readiness_path) if readiness_path.is_file() else {}
    return {
        "verified_labels": {
            "path": "data/yantai_samples/verified_labels.csv",
            "rows": len(verified),
            "labels": dict(Counter(r.get("label") for r in verified)),
            "strata": dict(Counter(r.get("stratum") for r in verified)),
            "geomorph_history": dict(Counter(r.get("geomorph_history") for r in verified)),
            "window_change": dict(Counter(r.get("window_change") for r in verified)),
            "truth_source": dict(Counter(r.get("truth_source") for r in verified)),
        },
        "field_30": {
            "path": "data/yantai_samples/field_verification_30_20261209.csv",
            "rows": len(field),
            "kinds": dict(Counter(r.get("kind") for r in field)),
            "field_label_nonempty": sum(1 for r in field if (r.get("field_label") or "").strip()),
            "note": "现场标签为空，仅作参考点/负对照，不是现场核验真值",
        },
        "blind60": {
            "path": "data/yantai_samples/blind60/READINESS.json",
            "n_tasks": readiness.get("n_tasks"),
            "human_labels_present": readiness.get("human_labels_present"),
            "m2_gate_passed": readiness.get("m2_gate_passed"),
            "ready_for_human_labeling": readiness.get("ready_for_human_labeling"),
        },
    }


def audit_ab(root: Path) -> dict[str, Any]:
    path = root / "docs" / "算法AB对比-20261210.json"
    if not path.is_file():
        return {"exists": False}
    d = _load_json(path)
    return {
        "path": "docs/算法AB对比-20261210.json",
        "sha256": sha256_file(path),
        "old": d.get("old"),
        "new": (d.get("new") or {}).get("stats"),
        "overlap": d.get("overlap"),
        "radius_m": d.get("radius_m"),
        "labels_file": d.get("labels_file"),
    }


def run_audit(root: str | Path, out_dir: str | Path) -> dict[str, Any]:
    root = Path(root).resolve()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    snapshot_paths = [
        "data/yantai_releases/LATEST.json",
        "data/yantai_open_cache/mining_belt/manifest_2022_2026.json",
        "data/yantai_releases/yt-nrt-20261210-022000-openw/manifest.json",
        "data/yantai_river/d2_20261204/manifest.json",
        "data/yantai_multisource/acceptance.json",
        "data/yantai_multisource/runs.json",
        "data/yantai_river/runs.json",
        "data/yantai_rs/rivers_static.json",
        "data/yantai_samples/verified_labels.csv",
        "data/yantai_samples/field_verification_30_20261209.csv",
        "data/yantai_samples/blind60/READINESS.json",
        "config_yantai.yaml",
        "config_yantai_evidence.yaml",
        "config_land_thresholds.json",
    ]
    snapshot = {p: _hash_file(root / p) for p in snapshot_paths}
    result = {
        "task_id": "T00", "generated_at": now_iso(), "mode": "read_only_audit",
        "workspace": str(root),
        "money_budget_cny": 0,
        "input_snapshot": snapshot,
        "mining_belt": audit_mining_belt(root),
        "ann02_probe": audit_probe_cache(root),
        "release": audit_release(root),
        "river": audit_river(root),
        "samples": audit_samples(root),
        "algorithm_ab": audit_ab(root),
    }
    # 关键风险结论
    result["high_risk_findings"] = {
        "mining_belt_chips_missing": result["mining_belt"]["state_counts"].get("missing", 0),
        "release_events_disjoint": not result["release"]["candidates"]["id_intersection_passed"],
        "funnel_equation_ok": result["release"]["funnel"]["funnel_equation_passed"],
        "river_geometry_missing": result["river"]["missing_river_geometry"],
        "river_sar_duplicate_windows": result["river"]["same_s1_across_windows"],
        "field_labels_empty": result["samples"]["field_30"]["field_label_nonempty"] == 0,
        "blind_labels_missing": not result["samples"]["blind60"].get("human_labels_present"),
        "release_checksums_ok": (result["release"]["checksums"]["bad"] == []
                                 and result["release"]["checksums"]["total"] > 0),
    }
    write_json(out_dir / "audit_t00.json", result)
    return result
