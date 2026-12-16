"""T04 统一预处理、场景去重、覆盖复算与证据链硬检查。"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import rasterio

from .util import now_iso, rel, sha256_file, write_json

EXPECTED_BANDS_7 = ["blue", "green", "red", "nir", "swir16", "swir22", "scl"]
EXPECTED_BANDS_8 = ["blue", "green", "red", "rededge1", "nir", "swir16",
                    "swir22", "scl"]
BAD_SCL = {0, 1, 3, 8, 9, 10, 11}
VALID_SCL = {2, 4, 5, 6, 7}


def validate_chip(path: str | Path, expected_bands: list[str] | None = None,
                  expected_crs: str = "EPSG:32651",
                  expected_res: float = 20.0) -> dict[str, Any]:
    path = Path(path)
    result: dict[str, Any] = {"path": str(path), "ok": False, "errors": [],
                              "warnings": []}
    if not path.is_file():
        result["errors"].append("file_missing")
        return result
    if path.stat().st_size < 1024:
        result["errors"].append("file_too_small")
        return result
    head = path.open("rb").read(16)
    if b"<html" in head.lower() or b"<!doctype" in head.lower():
        result["errors"].append("html_disguised_as_tiff")
        return result
    try:
        with rasterio.open(path) as src:
            result.update({
                "driver": src.driver, "width": src.width, "height": src.height,
                "count": src.count, "dtype": src.dtypes[0], "crs": str(src.crs),
                "transform": tuple(src.transform)[:6],
                "nodata": src.nodata,
                "bands": [src.descriptions[i] or f"band{i+1}"
                          for i in range(src.count)],
                "res_m": (abs(src.transform.a), abs(src.transform.e)),
            })
            expected_bands = expected_bands or (
                EXPECTED_BANDS_7 if src.count == 7 else EXPECTED_BANDS_8
                if src.count == 8 else None)
            if src.count not in (7, 8):
                result["errors"].append(f"unexpected_band_count:{src.count}")
            if expected_bands and src.count != len(expected_bands):
                result["errors"].append("band_count_mismatch")
            if src.crs is None or str(src.crs) != expected_crs:
                result["errors"].append(f"crs_mismatch:{src.crs}")
            res = (abs(src.transform.a), abs(src.transform.e))
            if any(abs(v - expected_res) > 1e-3 for v in res):
                result["errors"].append(f"resolution_mismatch:{res}")
            data = src.read()
            raw = data.astype("float32")
            valid_nodata = raw != (src.nodata if src.nodata is not None else -32768)
            scl = raw[-1]
            scl_valid = np.isin(scl.astype("int16"), list(VALID_SCL))
            valid = valid_nodata & scl_valid
            shared_valid = valid[-1]
            result["valid_ratio_recomputed"] = round(float(shared_valid.mean()), 4)
            result["scl_counts"] = dict(Counter(
                int(v) for v in np.unique(scl.astype("int16"))))
            result["nodata_fraction"] = round(float((~valid_nodata).mean()), 4)
            # 反射率范围检查：第 1-6 波段编码为 ×10000 的 int16
            opt = raw[:-1] / 10000.0
            opt[~(valid_nodata[:-1])] = np.nan
            finite = opt[np.isfinite(opt)]
            if finite.size:
                result["reflectance_min"] = round(float(finite.min()), 4)
                result["reflectance_max"] = round(float(finite.max()), 4)
                if finite.min() < -0.2 or finite.max() > 2.0:
                    result["warnings"].append("reflectance_out_of_expected_range")
            if not np.isfinite(raw[:-1][valid_nodata[:-1]]).any():
                result["errors"].append("empty_raster")
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"raster_read_failed:{type(exc).__name__}:{exc}")
        return result
    result["ok"] = not result["errors"]
    return result


def dedupe_observations(scenes: list[dict[str, Any]]) -> dict[str, Any]:
    """按 acquisition_id/observation_id 去重，区分同次过境多瓦片与独立日期。"""
    assets = len(scenes)
    acquisitions = defaultdict(list)
    for s in scenes:
        aid = s.get("acquisition_id") or (
            f"S2|{str(s.get('date') or '')[:10]}|{s.get('relative_orbit')}")
        acquisitions[aid].append(s.get("scene_id") or s.get("asset_id"))
    obs = {}
    for aid, members in acquisitions.items():
        obs[aid] = sorted(str(m) for m in members if m)
    # 同场景跨窗口检查
    scene_windows = defaultdict(set)
    for s in scenes:
        if s.get("scene_id") and s.get("window_target_date"):
            scene_windows[s["scene_id"]].add(s["window_target_date"])
    repeated = {k: sorted(v) for k, v in scene_windows.items() if len(v) > 1}
    return {
        "assets": assets,
        "acquisitions": len(acquisitions),
        "independent_dates": len({aid.split("|")[1] for aid in acquisitions
                                  if aid.startswith("S2|")}),
        "duplicate_assets_within_acquisition": assets - len(acquisitions),
        "observations": obs,
        "scene_reused_across_windows": repeated,
        "generated_at": now_iso(),
    }


def preprocess_restored(root: str | Path, restored_dir: str | Path,
                        out_dir: str | Path) -> dict[str, Any]:
    root = Path(root).resolve()
    restored_dir = Path(restored_dir)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifests = sorted(restored_dir.glob("manifest_*.json"))
    scenes: list[dict] = []
    seen = set()
    for mp in manifests:
        doc = json.loads(mp.read_text(encoding="utf-8"))
        for s in doc.get("scenes") or []:
            if s["scene_id"] in seen:
                continue
            seen.add(s["scene_id"])
            scenes.append(s)
    checks = []
    valid_masks: dict[str, np.ndarray] = {}
    grid_info = None
    for s in scenes:
        chip = Path(s["chip"])
        if not chip.is_absolute():
            chip = root / chip
        r = validate_chip(chip, EXPECTED_BANDS_7)
        r["scene_id"] = s["scene_id"]
        r["date"] = s.get("date")
        r["declared_sha256"] = s.get("sha256") or s.get("restored_sha256")
        r["hash_ok"] = (r.get("declared_sha256") is None
                        or sha256_file(chip) == r["declared_sha256"])
        if not r["hash_ok"]:
            r["errors"].append("hash_mismatch")
            r["ok"] = False
        checks.append(r)
        if r["ok"]:
            with rasterio.open(chip) as src:
                scl = src.read(src.count).astype("int16")
                valid = np.isin(scl, list(VALID_SCL))
                # 同日多瓦片：逐像元并集，禁止后片覆盖前片
                if s["date"] in valid_masks:
                    valid_masks[s["date"]] = valid_masks[s["date"]] | valid
                else:
                    valid_masks[s["date"]] = valid
                if grid_info is None:
                    grid_info = {"width": src.width, "height": src.height,
                                 "crs": str(src.crs),
                                 "transform": tuple(src.transform)[:6],
                                 "pixel_m": abs(src.transform.a)}
    # 时相与共同有效覆盖
    baseline_dates = sorted(d for d in valid_masks if d[:4] in ("2022", "2023", "2024"))
    monitor_dates = sorted(d for d in valid_masks if d[:4] in ("2025", "2026"))
    cov = {
        "grid": grid_info,
        "total_assets": len(scenes),
        "valid_assets": sum(1 for c in checks if c["ok"]),
        "invalid_assets": [c["scene_id"] for c in checks if not c["ok"]],
        "baseline_dates": baseline_dates,
        "monitor_dates": monitor_dates,
        "independent_observation_dates": len(set(baseline_dates) | set(monitor_dates)),
    }
    if valid_masks and grid_info:
        total_px = grid_info["height"] * grid_info["width"]
        base_any = np.zeros((grid_info["height"], grid_info["width"]), dtype=bool)
        for d in baseline_dates:
            base_any |= valid_masks[d]
        tgt_any = np.zeros_like(base_any)
        for d in monitor_dates:
            tgt_any |= valid_masks[d]
        common = base_any & tgt_any
        cov.update({
            "target_area_m2": round(total_px * grid_info["pixel_m"] ** 2, 1),
            "baseline_valid_area_m2": round(float(base_any.mean()) * total_px
                                             * grid_info["pixel_m"] ** 2, 1),
            "target_valid_area_m2": round(float(tgt_any.mean()) * total_px
                                           * grid_info["pixel_m"] ** 2, 1),
            "common_valid_area_m2": round(float(common.mean()) * total_px
                                           * grid_info["pixel_m"] ** 2, 1),
            "common_valid_ratio": round(float(common.mean()), 4),
            "unknown_area_m2": round(float((~common).mean()) * total_px
                                      * grid_info["pixel_m"] ** 2, 1),
            "per_date_valid_ratio": {
                d: round(float(m.mean()), 4) for d, m in sorted(valid_masks.items())},
        })
    dedupe = dedupe_observations(scenes)
    report = {
        "task_id": "T04", "generated_at": now_iso(), "root": str(root),
        "restored_dir": str(restored_dir),
        "chip_checks": checks,
        "coverage": cov,
        "dedupe": dedupe,
        "same_date_mask_merge": "union_or",
        "all_checks_passed": all(c["ok"] for c in checks) and len(checks) > 0,
    }
    write_json(out_dir / "preprocess_report.json", report)
    return report


def check_evidence_chain(package_dir: str | Path,
                         manifest: dict | None = None) -> dict[str, Any]:
    """T04 证据链硬检查：实现 A04 等验收。"""
    pkg = Path(package_dir)
    errors: list[str] = []
    warnings: list[str] = []
    checksums = {"total": 0, "ok": 0, "bad": []}
    cs_path = pkg / "checksums.sha256"
    if cs_path.is_file():
        for line in cs_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            h, _, name = line.partition("  ")
            p = pkg / name.strip()
            checksums["total"] += 1
            if p.is_file() and sha256_file(p) == h:
                checksums["ok"] += 1
            else:
                checksums["bad"].append(name.strip())
                errors.append(f"checksum_failed:{name.strip()}")
    else:
        warnings.append("no_checksums_file")
    cand_p = pkg / "candidates.geojson"
    prov_p = pkg / "provenance_manifest.json"
    manifest_p = pkg / "manifest.json"
    if not cand_p.is_file() or not prov_p.is_file():
        errors.append("missing_candidates_or_provenance")
        return {"ok": False, "errors": errors, "warnings": warnings,
                "checksums": checksums}
    cand = json.loads(cand_p.read_text("utf-8")).get("features") or []
    prov = json.loads(prov_p.read_text("utf-8")).get("events") or []
    if manifest is None and manifest_p.is_file():
        manifest = json.loads(manifest_p.read_text("utf-8"))
    cand_ids = [f.get("properties", {}).get("event_id") for f in cand]
    prov_ids = [e.get("event_id") for e in prov]
    if any(not x for x in cand_ids + prov_ids):
        errors.append("empty_event_id")
    if len(cand_ids) != len(set(cand_ids)):
        errors.append("duplicate_candidate_event_id")
    if len(prov_ids) != len(set(prov_ids)):
        errors.append("duplicate_provenance_event_id")
    if set(cand_ids) != set(prov_ids):
        errors.append(
            f"event_id_set_mismatch:candidates={len(cand_ids)}:provenance={len(prov_ids)}"
            f":intersection={len(set(cand_ids) & set(prov_ids))}")
    declared = set((manifest or {}).get("scene_ids") or [])
    for f in cand:
        props = f.get("properties") or {}
        refs = props.get("scene_ids") or []
        if not refs:
            errors.append(f"missing_scene_refs:{props.get('event_id')}")
        elif declared and not set(refs) <= declared:
            errors.append(f"scene_ref_not_in_manifest:{props.get('event_id')}")
        if props.get("area_m2_utm32651") and props.get("area_px_ha"):
            rel_err = abs(float(props["area_px_ha"]) * 10000 -
                          float(props["area_m2_utm32651"])) / max(
                float(props["area_m2_utm32651"]), 1.0)
            if rel_err > 0.05:
                errors.append(f"area_inconsistency:{props.get('event_id')}:{rel_err:.3f}")
    funnel_p = pkg / "funnel_stats.json"
    if funnel_p.is_file():
        fu = (json.loads(funnel_p.read_text("utf-8")).get("funnel") or {})
        blocked = fu.get("blocked") or {}
        if sum(blocked.values()) + int(fu.get("events") or 0) != int(
                fu.get("components") or 0):
            errors.append("funnel_equation_mismatch")
        if fu.get("excluded_total") is not None and len(
                json.loads(funnel_p.read_text("utf-8")).get("excluded") or []) != int(
                fu.get("excluded_total")):
            warnings.append("excluded_detail_count_differs_from_excluded_total")
    return {"ok": not errors, "errors": errors, "warnings": warnings,
            "checksums": checksums, "candidate_count": len(cand),
            "provenance_count": len(prov),
            "candidate_ids": cand_ids, "provenance_ids": prov_ids,
            "checked_at": now_iso()}
