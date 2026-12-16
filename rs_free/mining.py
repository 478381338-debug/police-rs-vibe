"""T05 采矿行为分开建模：S1-1 新增、S1-2 扩边、S1-3 坑内、S7 复采与漏检复盘。"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np
from scipy import ndimage

from .util import now_iso, rel, sha256_file, write_json, write_jsonl

MINING_BASELINE_YEARS = (2022, 2023, 2024)
MINING_MONITOR_YEARS = (2025, 2026)


def _restored_scenes(root: Path, restored_dir: Path | None) -> list[dict]:
    scenes: dict[str, dict] = {}
    if not restored_dir or not restored_dir.exists():
        return []
    for mp in sorted(restored_dir.glob("manifest_*.json")):
        try:
            doc = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        for s in doc.get("scenes") or []:
            sid = s.get("scene_id")
            if not sid:
                continue
            item = dict(s)
            chip = Path(item.get("chip") or "")
            if not chip.is_absolute():
                chip = root / chip
            if chip.is_file():
                item["chip"] = str(chip.resolve())
                scenes[sid] = item
    return sorted(scenes.values(), key=lambda s: (s.get("date") or "", s["scene_id"]))


def build_replay_cache(root: Path, restored_dir: Path, replay_dir: Path,
                       as_of: str | None = None) -> dict[str, Any]:
    """用已验收的恢复栅格构造隔离缓存清单；绝不写原始缓存目录。"""
    scenes = _restored_scenes(root, restored_dir)
    if as_of:
        scenes = [s for s in scenes if str(s.get("date"))[:10] <= as_of]
    replay_dir.mkdir(parents=True, exist_ok=True)
    ys = sorted({str(s.get("year") or str(s.get("date"))[:4]) for s in scenes})
    manifest = {
        "aoi": "mining_belt_restored_replay",
        "bbox": None, "crs": "EPSG:32651", "resolution": 20,
        "years": [int(y) for y in ys if str(y).isdigit()],
        "band_order": ["blue", "green", "red", "nir", "swir16", "swir22", "scl"],
        "source_restored_dir": str(restored_dir),
        "scenes": scenes,
        "generated_at": now_iso(),
    }
    mp = replay_dir / "manifest_2022_2026.json"
    write_json(mp, manifest)
    return {"replay_dir": str(replay_dir), "manifest": str(mp),
            "scenes": len(scenes), "dates": len({s.get("date") for s in scenes})}


def _load_replay_observations(replay_dir: Path):
    from mining_watch import open_s2_cache as osc
    manifest = osc.load_manifest(replay_dir)
    obs = osc.daily_observations(replay_dir, manifest["scenes"])
    return manifest, obs


def _to_wgs84_geojson(mask: np.ndarray, transform, crs: str = "EPSG:32651"):
    from rasterio.features import shapes
    from pyproj import Transformer
    from shapely.geometry import shape, mapping
    from shapely.ops import transform as shp_transform
    inv = Transformer.from_crs(crs, "EPSG:4326", always_xy=True)
    feats = []
    for geom, value in shapes(mask.astype("uint8"), mask=mask,
                              transform=transform):
        if not int(value):
            continue
        g = shp_transform(inv.transform, shape(geom))
        if g.is_empty:
            continue
        feats.append(g)
    return feats


def _robust_z(arr: np.ndarray, valid: np.ndarray) -> np.ndarray:
    out = np.full(arr.shape, np.nan, dtype="float32")
    ok = valid & np.isfinite(arr)
    if int(ok.sum()) < 10:
        return out
    med = float(np.median(arr[ok]))
    mad = float(np.median(np.abs(arr[ok] - med)))
    sigma = max(1.4826 * mad, 0.01)
    out[ok] = (arr[ok] - med) / sigma
    return out


def _event_feature(geom, props: dict) -> dict:
    from shapely.geometry import mapping
    return {"type": "Feature", "properties": props, "geometry": mapping(geom)}


def _composite_from_obs(obs: list[dict[str, Any]], years: tuple[int, ...]) -> dict | None:
    subset = [o for o in obs if int(o["scene"].get("year") or 0) in years]
    if not subset:
        return None
    from mining_watch import open_s2_cache as osc
    years_present = sorted({int(o["scene"].get("year") or 0) for o in subset})
    comps = [osc.annual_composite(subset, y) for y in years_present]
    out = {}
    for name in ("albedo", "ndvi", "bsi", "mndwi"):
        arr = np.stack([c[name] for c in comps])
        out[name] = np.nanmedian(arr, axis=0)
    out["water_freq"] = np.nanmax(np.stack([c["water_freq"] for c in comps]), axis=0)
    out["valid_obs_count"] = np.sum(np.stack(
        [c["valid_obs_count"] for c in comps]), axis=0)
    out["dates"] = sorted({o["scene"].get("date") for o in subset})
    out["scene_ids"] = sorted({s for o in subset for s in (o.get("scene_ids") or [])})
    return out


def detect_new_open_pit(obs: list[dict], base: dict, transform,
                        out_dir: Path) -> dict[str, Any]:
    """S1-1：不要求邻近旧矿面，独立扫描新增强裸地/植被下降。"""
    monitor = [o for o in obs if int(o["scene"].get("year") or 0) in MINING_MONITOR_YEARS]
    if not monitor:
        return {"behavior": "S1-1", "status": "gap", "reason": "no_monitor_observation",
                "events": [], "funnel": {"components": 0, "events": 0}}
    # 分季节/同季近似：按日期逐景对比基线中位
    hits = []
    valid_masks = []
    raw_union = np.zeros(base["ndvi"].shape, dtype=bool)
    for ob in monitor:
        with np.errstate(all="ignore"):
            d_bsi = ob["bsi"] - base["bsi"]
            d_ndvi = ob["ndvi"] - base["ndvi"]
            d_alb = ob["albedo"] - base["albedo"]
        valid = np.asarray(ob["valid"], dtype=bool) & np.isfinite(d_bsi)
        z = _robust_z(d_bsi, valid)
        cand = (valid & (d_bsi > 0.15) & (d_ndvi < -0.15) & (d_alb > 0.04)
                & (ob["bsi"] > 0.30) & (np.nan_to_num(ob["mndwi"], nan=0.0) <= 0)
                & (np.nan_to_num(z, nan=0.0) > 3.0))
        hits.append((str(ob["scene"].get("date")), cand))
        raw_union |= cand
        valid_masks.append(valid)
    if not any(bool(v.any()) for v in valid_masks):
        out = {"behavior": "S1-1", "behavior_type": "new_open_pit",
               "status": "gap", "reason": "optical_all_cloud",
               "monitor_dates": [o["scene"].get("date") for o in monitor],
               "funnel": {"raw_candidate_pixels": 0,
                          "persistent_candidate_pixels": 0,
                          "components": 0, "blocked": {}, "events": 0},
               "events": [],
               "note": "光学全云禁止计算光学变化；SAR 仅可运行满足独立条件的支路"}
        write_json(out_dir / "mining_s1_new_open_pit.geojson",
                   {"type": "FeatureCollection", "features": []})
        return out
    from mining_watch.quarry_watch import _persistent_mask
    persistent = _persistent_mask(hits, 15, 90, 2, valid_masks=valid_masks)
    labels, count = ndimage.label(persistent, structure=np.ones((3, 3)))
    min_px = int(np.ceil(0.5 * 10000 / (20 * 20)))
    events = []
    blocked = Counter()
    import rasterio.features
    for lab in range(1, count + 1):
        comp = labels == lab
        px = int(comp.sum())
        if px < min_px:
            blocked["min_area"] += 1
            continue
        geoms = _to_wgs84_geojson(comp, transform)
        if not geoms:
            continue
        from shapely.ops import unary_union
        g = unary_union(geoms)
        area_ha = float(comp.sum()) * 400.0 / 10000.0
        monitor_sids = sorted({sid for o in monitor for sid in
                               (o.get("scene_ids") or [])})
        monitor_dates = [str(o["scene"].get("date"))[:10] for o in monitor]
        hit_dates = [d for d, m in hits if m[comp].any()]
        props = {
            "event_id": f"RSFREE-S1-1-{lab:04d}",
            "behavior_type": "new_open_pit", "behavior_code": "S1-1",
            "scene_ids": monitor_sids,
            "dates": monitor_dates,
            "first_visible_date": hit_dates[0] if hit_dates else monitor_dates[-1],
            "latest_active_date": hit_dates[-1] if hit_dates else monitor_dates[-1],
            "independent_dates": len(set(hit_dates)),
            "area_ha": round(area_ha, 3),
            "area_px_ha": round(area_ha, 3),
            "area_m2_utm32651": round(area_ha * 10000, 1),
            "detector_version": "rsfree-s1-1-v1",
            "first_visible_date": hits[0][0] if hits else None,
            "confirmed_date": monitor[-1]["scene"].get("date"),
            "independent_dates": len(monitor),
            "valid_ratio": round(float(np.mean([m[comp].mean() for m in valid_masks])), 4),
            "change_metrics": {"rule": "dBSI>0.15,dNDVI<-0.15,dAlbedo>0.04,BSI>0.30,MNDWI<=0,z>3,persist>=2"},
            "counter_evidence": ["需排除农业翻耕、施工清表、滑坡、裸岩"],
            "status": "candidate",
        }
        events.append(_event_feature(g, props))
    status = "candidate" if events else "valid_clear"
    out = {
        "behavior": "S1-1", "behavior_type": "new_open_pit", "status": status,
        "monitor_dates": [o["scene"].get("date") for o in monitor],
        "funnel": {"raw_candidate_pixels": int(raw_union.sum()),
                   "persistent_candidate_pixels": int(persistent.sum()),
                   "components": int(count),
                   "blocked": dict(blocked), "events": len(events)},
        "events": events,
        "note": "稀疏恢复时仅局部有效；单日期不可冒充整矿带 valid_clear",
    }
    write_json(out_dir / "mining_s1_new_open_pit.geojson",
               {"type": "FeatureCollection", "features": events})
    return out


def detect_interior_activity(obs: list[dict], base: dict, core: np.ndarray,
                             transform, worldcover: np.ndarray | None = None
                             ) -> dict[str, Any]:
    """S1-3：稳定坑界内部平面扰动（缺高程时体积为 null）。"""
    monitor = [o for o in obs if int(o["scene"].get("year") or 0) in MINING_MONITOR_YEARS]
    interior = ndimage.binary_erosion(np.asarray(core, dtype=bool), iterations=3)
    if not monitor or int(interior.sum()) < 25:
        return {"behavior": "S1-3", "behavior_type": "pit_interior_activity",
                "status": "gap",
                "reason": "insufficient_core_or_monitor",
                "volume_m3": None, "depth_m": None,
                "note": "缺可比多期高程，仅平面扰动，体积/挖深 null",
                "events": [], "funnel": {"components": 0, "events": 0}}
    hits, valids = [], []
    for ob in monitor:
        with np.errstate(all="ignore"):
            d_alb = ob["albedo"] - base["albedo"]
            d_ndvi = ob["ndvi"] - base["ndvi"]
        valid = np.asarray(ob["valid"], dtype=bool) & np.isfinite(d_alb)
        cand = (valid & interior & ((d_alb > 0.06) | (d_ndvi < -0.10)))
        hits.append((str(ob["scene"].get("date")), cand))
        valids.append(valid)
    from mining_watch.quarry_watch import _persistent_mask
    persistent = _persistent_mask(hits, 15, 90, 2, valid_masks=valids)
    labels, count = ndimage.label(persistent, structure=np.ones((3, 3)))
    min_px = int(np.ceil(0.2 * 10000 / 400))
    events, blocked = [], Counter()
    for lab in range(1, count + 1):
        comp = labels == lab
        if int(comp.sum()) < min_px:
            blocked["min_area"] += 1
            continue
        geoms = _to_wgs84_geojson(comp, transform)
        if not geoms:
            continue
        from shapely.ops import unary_union
        area_ha = float(comp.sum()) * 400.0 / 10000.0
        monitor_dates = [str(o["scene"].get("date"))[:10] for o in monitor]
        hit_dates = [d for d, m in hits if m[comp].any()]
        monitor_sids = sorted({sid for o in monitor for sid in
                               (o.get("scene_ids") or [])})
        vr = float(np.mean([m[comp].mean() for m in valids])) if valids else None
        lc = {}
        ce = ["需排除：坑内回填/复绿、积水阴影、施工清表", "缺高程：体积与挖深为 null"]
        if worldcover is not None and worldcover.shape == comp.shape:
            codes = worldcover[comp]
            if codes.size:
                lc = {"dominant_code": int(np.bincount(codes).argmax()),
                      "cropland_frac": round(float((codes == 40).mean()), 4),
                      "bare_frac": round(float((codes == 60).mean()), 4),
                      "built_frac": round(float((codes == 50).mean()), 4)}
                if lc["cropland_frac"] >= 0.5:
                    ce.append("地类反证：WorldCover 耕地占比>=0.5，需优先排除农田活动")
        events.append(_event_feature(unary_union(geoms), {
            "event_id": f"RSFREE-S1-3-{lab:04d}",
            "behavior_type": "pit_interior_activity", "behavior_code": "S1-3",
            "scene_ids": monitor_sids,
            "dates": monitor_dates,
            "first_visible_date": hit_dates[0] if hit_dates else monitor_dates[-1],
            "latest_active_date": hit_dates[-1] if hit_dates else monitor_dates[-1],
            "independent_dates": len(set(hit_dates)),
            "valid_ratio": round(vr, 4) if vr is not None else None,
            "area_ha": round(area_ha, 3),
            "area_m2_utm32651": round(area_ha * 10000, 1),
            "volume_m3": None, "depth_m": None,
            "volume_reason": "no_comparable_dem_or_dsm",
            "landcover": lc,
            "counter_evidence": ce,
            "detector_version": "rsfree-s1-3-v1",
            "change_metrics": {"rule": "core_eroded_60m & (dAlbedo>0.06 | dNDVI<-0.10), persist>=2"},
            "status": "candidate",
        }))
    return {"behavior": "S1-3", "behavior_type": "pit_interior_activity",
            "status": "candidate" if events else (
                "valid_clear" if int(interior.sum()) >= 25 else "gap"),
            "volume_m3": None, "depth_m": None,
            "note": "缺可比多期高程，仅平面扰动；体积/挖深/采量均为 null",
            "funnel": {"raw_candidate_pixels": int(sum(int(c[1].sum()) for c in hits)),
                       "persistent_candidate_pixels": int(persistent.sum()),
                       "components": int(count), "blocked": dict(blocked),
                       "events": len(events)},
            "events": events}


def detect_remining(obs: list[dict], base: dict, transform) -> dict[str, Any]:
    """S7：历史裸面→恢复/停用→再裸化。"""
    monitor = sorted([o for o in obs
                      if int(o["scene"].get("year") or 0) in MINING_MONITOR_YEARS],
                     key=lambda o: str(o["scene"].get("date")))
    if not monitor:
        return {"behavior": "S7", "behavior_type": "remining", "status": "gap",
                "reason": "no_monitor_observation", "events": [],
                "funnel": {"components": 0, "events": 0}}
    hist_bare = base.get("bare_years")
    if hist_bare is None:
        return {"behavior": "S7", "behavior_type": "remining", "status": "gap",
                "reason": "no_baseline_bare_history", "events": [],
                "funnel": {"components": 0, "events": 0}}
    hist = np.asarray(hist_bare) >= 2
    if len(monitor) < 2:
        return {"behavior": "S7", "behavior_type": "remining", "status": "gap",
                "reason": "insufficient_monitor_dates", "events": [],
                "funnel": {"components": 0, "events": 0}}
    if int(hist.sum()) < 25:
        return {"behavior": "S7", "behavior_type": "remining", "status": "gap",
                "reason": "no_historical_bare_face", "events": [],
                "funnel": {"components": 0, "events": 0}}
    recovered_seen = np.zeros(hist.shape, dtype=bool)
    rebare_seen = np.zeros(hist.shape, dtype=bool)
    for ob in monitor:
        green = (ob["valid"] & hist & (np.nan_to_num(ob["ndvi"], nan=0) > 0.35)
                 & (np.nan_to_num(ob["bsi"], nan=1) < 0.15))
        recovered_seen |= green
        bare = (ob["valid"] & hist & recovered_seen & (ob["albedo"] > 0.22)
                & (np.nan_to_num(ob["ndvi"], nan=1) <= 0.20)
                & (np.nan_to_num(ob["bsi"], nan=0) > 0.25))
        rebare_seen |= bare
    labels, count = ndimage.label(rebare_seen, structure=np.ones((3, 3)))
    min_px = int(np.ceil(0.5 * 10000 / 400))
    events, blocked = [], Counter()
    for lab in range(1, count + 1):
        comp = labels == lab
        if int(comp.sum()) < min_px:
            blocked["min_area"] += 1
            continue
        geoms = _to_wgs84_geojson(comp, transform)
        if not geoms:
            continue
        from shapely.ops import unary_union
        area_ha = float(comp.sum()) * 400 / 10000
        monitor_dates = [str(o["scene"].get("date"))[:10] for o in monitor]
        monitor_sids = sorted({sid for o in monitor for sid in
                               (o.get("scene_ids") or [])})
        events.append(_event_feature(unary_union(geoms), {
            "event_id": f"RSFREE-S7-{lab:04d}", "behavior_type": "remining",
            "behavior_code": "S7", "scene_ids": monitor_sids,
            "dates": monitor_dates,
            "first_visible_date": monitor_dates[0],
            "latest_active_date": monitor_dates[-1],
            "independent_dates": len(set(monitor_dates)),
            "area_ha": round(area_ha, 3),
            "area_m2_utm32651": round(area_ha * 10000, 1),
            "detector_version": "rsfree-s7-v1",
            "change_metrics": {"rule": "hist_bare>=2 & recovered(ndvi>0.35,bsi<0.15) & rebare(albedo>0.22,ndvi<=0.20,bsi>0.25)"},
            "status": "candidate",
        }))
    return {"behavior": "S7", "behavior_type": "remining",
            "status": "candidate" if events else "valid_clear",
            "reason": None if events else (
                "no_recovery_stage_observed" if not recovered_seen.any()
                else "recovered_without_rebare"),
            "monitor_dates": len(monitor),
            "historical_bare_pixels": int(hist.sum()),
            "recovered_pixels": int(recovered_seen.sum()),
            "funnel": {"raw_candidate_pixels": int(rebare_seen.sum()),
                       "components": int(count), "blocked": dict(blocked),
                       "events": len(events)},
            "events": events}


def _area_threshold_ablation(diag_events: list[dict], diag_excl: list[dict],
                             results: dict) -> dict:
    """发布门槛 0.5/1/2ha 对照：只释放 publish_area 拦截项；上游 min_area 不可逆需重跑提取。"""
    eligible = [e for e in diag_excl if e.get("blocked_stage") == "publish_area"
                and float(e.get("area_px_ha") or 0) >= 0.5]
    out = {}
    for th in (0.5, 1.0, 2.0):
        released = [e for e in eligible if float(e.get("area_px_ha") or 0) >= th]
        out[f"{th}ha"] = {
            "published_components": len(diag_events) + len(released),
            "released_from_publish_area": len(released),
            "note": "仅统计已通过 landcover/context/terrain/support 的组件；"
                    "<0.5ha 与上游拦截不在可释放范围",
        }
    summary = results.get("summary") or {}
    out["upstream_min_area_irrecoverable"] = int(
        ((summary.get("funnel") or {}).get("blocked") or {}).get("min_area", 0))
    out["exploration_pool_0.2_0.5ha"] = {
        "count": 0, "reason": "min_area_ha=0.5 上游拦截；需独立细尺度通道或降低 min_area 重跑"}
    out["note"] = ("0.5/1/2ha 门槛对照基于同一冻结检测结果的 publish_area 分流；"
                   "只降低发布门槛无法找回上游 min_area/landcover/context 拦截图斑")
    return out


def compare_mining_baselines(obs: list[dict], base: dict, transform,
                             out_dir: Path, as_of: str = "2026-09-22") -> dict[str, Any]:
    """手册 7.1：对比旧版合成、同季稳健 Z 基线与 K=2 Huber 谐波基线三种方法。"""
    from mining_watch import harmonic_baseline as hb
    from mining_watch.quarry_watch import _persistent_mask

    base_obs = [o for o in obs if int(o["scene"].get("year") or 0) in MINING_BASELINE_YEARS
                and str(o["scene"].get("date") or "")[:10] <= as_of]
    mon_obs = [o for o in obs if int(o["scene"].get("year") or 0) in MINING_MONITOR_YEARS
               and str(o["scene"].get("date") or "")[:10] <= as_of]
    if len(base_obs) < 6 or not mon_obs:
        doc = {"status": "degraded", "reason": "insufficient_baseline_or_monitor_obs",
               "baseline_obs": len(base_obs), "monitor_obs": len(mon_obs)}
        write_json(out_dir / "mining_baseline_comparison.json", doc)
        return doc

    # 1) 旧版基线对照
    old_hits, old_valids = [], []
    for ob in mon_obs:
        with np.errstate(all="ignore"):
            d_bsi = ob["bsi"] - base["bsi"]
            d_ndvi = ob["ndvi"] - base["ndvi"]
            d_alb = ob["albedo"] - base["albedo"]
        v = np.asarray(ob["valid"], dtype=bool) & np.isfinite(d_bsi)
        c = v & (d_bsi > 0.15) & (d_ndvi < -0.15) & (d_alb > 0.04) & (ob["albedo"] >= 0.22)
        old_hits.append((str(ob["scene"].get("date")), c))
        old_valids.append(v)
    old_pers = _persistent_mask(old_hits, 15, 90, 2, valid_masks=old_valids)
    _, old_cnt = ndimage.label(old_pers, structure=np.ones((3, 3)))

    # 2) 同季稳健中位数 + MAD 稳健 Z 值（按早夏 5-6 月 vs 盛夏秋 7-9 月分组）
    def _season(dt: str) -> str:
        m = int(str(dt)[5:7]) if len(str(dt)) >= 7 else 7
        return "early" if m <= 6 else "late"

    season_stats: dict[str, dict[str, np.ndarray]] = {}
    for sk in ("early", "late"):
        sub = [o for o in base_obs if _season(o["scene"].get("date")) == sk] or base_obs
        bsi_st = np.stack([np.where(o["valid"], o["bsi"], np.nan) for o in sub])
        ndvi_st = np.stack([np.where(o["valid"], o["ndvi"], np.nan) for o in sub])
        with np.errstate(all="ignore"):
            b_med = np.nanmedian(bsi_st, axis=0)
            b_mad = np.nanmedian(np.abs(bsi_st - b_med), axis=0)
            n_med = np.nanmedian(ndvi_st, axis=0)
        season_stats[sk] = {
            "bsi_med": b_med,
            "bsi_sig": np.maximum(1.4826 * np.nan_to_num(b_mad, nan=0.025), 0.025),
            "ndvi_med": n_med,
        }
    rob_hits, rob_valids = [], []
    for ob in mon_obs:
        st = season_stats[_season(ob["scene"].get("date"))]
        v = np.asarray(ob["valid"], dtype=bool) & np.isfinite(st["bsi_med"])
        with np.errstate(all="ignore"):
            z_bsi = (ob["bsi"] - st["bsi_med"]) / st["bsi_sig"]
            d_ndvi = ob["ndvi"] - st["ndvi_med"]
        c = v & (np.nan_to_num(z_bsi, nan=0.0) > 3.0) & (np.nan_to_num(d_ndvi, nan=0.0) < -0.15)
        rob_hits.append((str(ob["scene"].get("date")), c))
        rob_valids.append(v)
    rob_pers = _persistent_mask(rob_hits, 15, 90, 2, valid_masks=rob_valids)
    _, rob_cnt = ndimage.label(rob_pers, structure=np.ones((3, 3)))

    # 3) K=2 Huber 谐波基线（仅用 2022–2024 基线年拟合，trend_mode="clamp" 防漂移/防未来泄漏）
    b_dates = [str(o["scene"].get("date"))[:10] for o in base_obs]
    bsi_series = np.stack([np.where(o["valid"], o["bsi"], np.nan) for o in base_obs])
    ndvi_series = np.stack([np.where(o["valid"], o["ndvi"], np.nan) for o in base_obs])
    fit_bsi = hb.fit_harmonic(bsi_series, b_dates, min_obs=min(6, len(base_obs)))
    fit_ndvi = hb.fit_harmonic(ndvi_series, b_dates, min_obs=min(6, len(base_obs)))
    bg_mad = hb.background_mad(fit_bsi)
    max_mad = hb.mad_percentile(fit_bsi, 75.0)
    harm_hits, harm_valids = [], []
    for ob in mon_obs:
        dt = str(ob["scene"].get("date"))[:10]
        r_bsi, z_bsi = hb.residual_z(
            fit_bsi, dt, np.where(ob["valid"], ob["bsi"], np.nan),
            min_mad=0.025, shrink_alpha=0.35, bg_mad=bg_mad, max_mad=max_mad,
            trend_mode="clamp", trend_end="2024-12-31")
        r_ndvi, _ = hb.residual_z(
            fit_ndvi, dt, np.where(ob["valid"], ob["ndvi"], np.nan),
            min_mad=0.025, shrink_alpha=0.35, trend_mode="clamp", trend_end="2024-12-31")
        v = np.asarray(ob["valid"], dtype=bool) & np.isfinite(z_bsi)
        c = v & (np.nan_to_num(z_bsi, nan=0.0) > 3.0) & (np.nan_to_num(r_bsi, nan=0.0) > 0.12) & (
            np.nan_to_num(r_ndvi, nan=0.0) < -0.10)
        harm_hits.append((dt, c))
        harm_valids.append(v)
    harm_pers = _persistent_mask(harm_hits, 15, 90, 2, valid_masks=harm_valids)
    _, harm_cnt = ndimage.label(harm_pers, structure=np.ones((3, 3)))

    def _iou(a: np.ndarray, b: np.ndarray) -> float:
        u = int((a | b).sum())
        return round(int((a & b).sum()) / u, 4) if u > 0 else 0.0

    doc = {
        "generated_at": now_iso(),
        "status": "ok",
        "baseline_dates": len(base_obs),
        "monitor_dates": len(mon_obs),
        "methods": {
            "old_composite": {
                "persistent_pixels": int(old_pers.sum()),
                "components": int(old_cnt),
                "area_ha": round(float(old_pers.sum()) * 0.04, 2),
            },
            "seasonal_robust_z": {
                "persistent_pixels": int(rob_pers.sum()),
                "components": int(rob_cnt),
                "area_ha": round(float(rob_pers.sum()) * 0.04, 2),
                "iou_vs_old": _iou(rob_pers, old_pers),
            },
            "harmonic_huber_k2": {
                "persistent_pixels": int(harm_pers.sum()),
                "components": int(harm_cnt),
                "area_ha": round(float(harm_pers.sum()) * 0.04, 2),
                "iou_vs_old": _iou(harm_pers, old_pers),
                "iou_vs_seasonal": _iou(harm_pers, rob_pers),
                "trend_mode": "clamp_2024_12_31",
                "shrink_alpha": 0.35,
            },
        },
        "note": "三种基线均严格仅使用 2022–2024 基线年，禁止未来影像泄漏",
    }
    write_json(out_dir / "mining_baseline_comparison.json", doc)
    return doc


def run_single_factor_ablations(root: Path, restored_dir: Path, out_dir: Path,
                                as_of: str = "2026-09-22") -> dict[str, Any]:
    """手册 7.3：每次只改一个因素的单因素消融 + 0.2–0.5ha 细尺度池 + A_control 负对照。"""
    from mining_watch.quarry_watch import Detector, Settings
    replay_dir = out_dir / "replay_cache"
    if not (replay_dir / "manifest_2022_2026.json").is_file():
        build_replay_cache(root, restored_dir, replay_dir, as_of=as_of)

    configs = [
        ("baseline_v4", "原版默认参数（对照）", {}),
        ("no_core_proximity", "解除历史矿面邻近约束", {"edge_adj_min_frac": 0.0, "core_max_dist_m": 1e9}),
        ("soft_cropland", "取消单期耕地硬排除（改反证保留）", {"cropland_min_dates": 999}),
        ("dark_mineral_branch", "放宽亮度下限至0.14以纳入非高亮矿物", {"albedo_min": 0.14}),
        ("fine_scale_02ha", "细尺度探索通道（min_area=0.2ha, publish=0.2ha）",
         {"min_area_ha": 0.2, "min_publish_area_ha": 0.2}),
    ]
    experiments = {}
    for key, label, ov in configs:
        det = Detector(cache_dir=replay_dir, settings=Settings(**ov), as_of=as_of)
        res = det.detect()
        evs = res.get("events") or []
        sm = res.get("summary") or {}
        info: dict[str, Any] = {
            "label": label,
            "overrides": ov,
            "events_count": len(evs),
            "event_ids": [e.get("properties", {}).get("event_id") for e in evs[:20]],
            "funnel": sm.get("funnel"),
            "excluded_count": len(res.get("excluded") or []),
        }
        if key == "fine_scale_02ha":
            pool_02_05 = [
                {
                    "event_id": e.get("properties", {}).get("event_id"),
                    "area_ha": e.get("properties", {}).get("area_px_ha"),
                    "first_alarm_date": e.get("properties", {}).get("first_alarm_date"),
                }
                for e in evs
                if 0.2 <= float(e.get("properties", {}).get("area_px_ha") or 0) < 0.5
            ]
            info["exploration_pool_0.2_0.5ha"] = {
                "count": len(pool_02_05),
                "items": pool_02_05[:20],
                "note": "仅作细尺度探索池，不混入 2ha 正式发布队列",
            }
        experiments[key] = info

    # A_control 农业负对照验证（如本地缓存存在）
    ac_dir = root / "data/yantai_open_cache/A_control"
    ac_res: dict[str, Any] = {"status": "missing"}
    if (ac_dir / "manifest_2022_2026.json").is_file():
        ac_rows = {}
        for key, label, ov in configs[:4]:
            det_ac = Detector(cache_dir=ac_dir, settings=Settings(**ov), as_of=as_of)
            r_ac = det_ac.detect()
            ac_rows[key] = {
                "events_count": len(r_ac.get("events") or []),
                "alarm_free_passed": len(r_ac.get("events") or []) == 0,
            }
        ac_res = {"status": "ok", "cache_dir": "data/yantai_open_cache/A_control",
                  "results": ac_rows}

    doc = {
        "generated_at": now_iso(),
        "as_of": as_of,
        "experiments": experiments,
        "a_control_negative_control": ac_res,
        "note": "单因素消融仅在隔离缓存运行，不修改正式参数与发布指针",
    }
    write_json(out_dir / "mining_ablation_report.json", doc)
    return doc


def detect_auxiliary_mining_behaviors(replay_dir: Path, base: dict, core: np.ndarray,
                                      transform, out_dir: Path,
                                      as_of: str = "2026-09-22") -> dict[str, Any]:
    """手册 7.2：补充 S3 新设施、S4 道路与运输、S6 堆场/排土场 辅助证据分支。"""
    from mining_watch import open_s2_cache as osc
    from mining_watch.quarry_watch import _persistent_mask
    from shapely.ops import unary_union

    manifest = osc.load_manifest(replay_dir)
    scenes = [s for s in (manifest.get("scenes") or []) if str(s.get("date"))[:10] <= as_of]
    by_date: dict[str, list[dict]] = {}
    for s in scenes:
        by_date.setdefault(str(s.get("date"))[:10], []).append(s)

    base_ndbi_list, mon_items = [], []
    for dt, scs in sorted(by_date.items()):
        yr = int(dt[:4])
        ndbis, valids, albs, bsis = [], [], [], []
        for s in scs:
            chip = osc.read_chip(osc.scene_path(replay_dir, s))
            b = chip["bands"]
            idx = osc.indices_of(chip)
            with np.errstate(all="ignore"):
                ndbi = (b["swir16"] - b["nir"]) / (b["swir16"] + b["nir"])
            v = idx["valid"] & np.isfinite(ndbi)
            ndbis.append(np.where(v, ndbi, np.nan))
            valids.append(v)
            albs.append(idx["albedo"])
            bsis.append(idx["bsi"])
        if not valids:
            continue
        v_union = np.logical_or.reduce(valids)
        ndbi_m = np.nanmedian(np.stack(ndbis), axis=0)
        alb_m = np.nanmedian(np.stack(albs), axis=0)
        bsi_m = np.nanmedian(np.stack(bsis), axis=0)
        if yr in MINING_BASELINE_YEARS:
            base_ndbi_list.append(ndbi_m)
        elif yr in MINING_MONITOR_YEARS:
            mon_items.append({"date": dt, "valid": v_union, "ndbi": ndbi_m,
                              "albedo": alb_m, "bsi": bsi_m,
                              "scene_ids": [s["scene_id"] for s in scs]})

    if not base_ndbi_list or not mon_items:
        doc = {"status": "gap", "reason": "insufficient_obs_for_s3_s4_s6"}
        write_json(out_dir / "mining_aux_behaviors.json", doc)
        return doc

    base_ndbi = np.nanmedian(np.stack(base_ndbi_list), axis=0)
    near_mine = ndimage.binary_dilation(np.asarray(core, dtype=bool), iterations=15)

    s3_hits, s4_hits, s6_hits, valids = [], [], [], []
    for item in mon_items:
        v = item["valid"]
        d_ndbi = item["ndbi"] - base_ndbi
        d_alb = item["albedo"] - base["albedo"]
        d_bsi = item["bsi"] - base["bsi"]
        s3_hits.append((item["date"], v & near_mine & (d_ndbi > 0.10) & (item["ndbi"] > 0.05)))
        s4_hits.append((item["date"], v & near_mine & ~core & (d_bsi > 0.12) & (d_alb > 0.03)))
        s6_hits.append((item["date"], v & near_mine & ~core & (d_alb > 0.08) & (item["albedo"] > 0.25) & (d_bsi > 0.10)))
        valids.append(v)

    def _extract(hits, code, btype, min_px, filter_mode: str, note: str):
        pers = _persistent_mask(hits, 15, 90, 2, valid_masks=valids)
        labels, count = ndimage.label(pers, structure=np.ones((3, 3)))
        feats = []
        for lab in range(1, count + 1):
            comp = labels == lab
            px = int(comp.sum())
            if px < min_px:
                continue
            ys, xs = np.where(comp)
            h_px = int(ys.max() - ys.min() + 1)
            w_px = int(xs.max() - xs.min() + 1)
            rect_ratio = px / max(h_px * w_px, 1)
            aspect = max(h_px, w_px) / max(min(h_px, w_px), 1)
            if filter_mode == "compact" and rect_ratio < 0.45:
                continue
            if filter_mode == "elongated" and aspect < 2.5:
                continue
            geoms = _to_wgs84_geojson(comp, transform)
            if not geoms:
                continue
            g = unary_union(geoms)
            feats.append(_event_feature(g, {
                "event_id": f"RSFREE-{code}-{len(feats)+1:04d}",
                "behavior_code": code,
                "behavior_type": btype,
                "area_ha": round(px * 0.04, 3),
                "rect_compactness": round(rect_ratio, 3),
                "aspect_ratio": round(aspect, 2),
                "detector_version": f"rsfree-{code.lower()}-v1",
                "note": note,
            }))
        return {"behavior": code, "behavior_type": btype,
                "status": "candidate" if feats else "valid_clear",
                "components_raw": int(count), "events_count": len(feats),
                "events_full": feats,
                "events_preview": feats[:50], "note": note}

    s3 = _extract(s3_hits, "S3", "new_facility", 4, "compact",
                  "20m 中分光学仅作规则屋顶/硬化辅助线索，不替代高分设施识别")
    s4 = _extract(s4_hits, "S4", "haul_road", 6, "elongated",
                  "矿区邻域线状通道扩展线索；单源中分光学不能推断运输频次或车辆")
    s6 = _extract(s6_hits, "S6", "stockpile_dump", 8, "any",
                  "采坑外缘亮色堆体增量线索；单列堆场，不重复计入开挖面积")

    # 交叉去重与几何有效性检查，输出全量 GeoJSON 要素（不截断）
    aux_manifest = {}
    for name, obj in (("mining_s3_facilities.geojson", s3),
                      ("mining_s4_roads.geojson", s4),
                      ("mining_s6_stockpiles.geojson", s6)):
        full_feats = []
        seen_ids: set[str] = set()
        for f in obj["events_full"]:
            eid = (f.get("properties") or {}).get("event_id")
            if not eid or eid in seen_ids or not f.get("geometry"):
                continue
            seen_ids.add(eid)
            full_feats.append(f)
        out_p = out_dir / name
        write_json(out_p, {"type": "FeatureCollection", "features": full_feats})
        aux_manifest[obj["behavior"]] = {
            "geojson": name,
            "features_written": len(full_feats),
            "events_count": obj["events_count"],
            "sha256": sha256_file(out_p),
        }

    doc = {
        "generated_at": now_iso(),
        "status": "ok",
        "branches": {
            "S3": {k: v for k, v in s3.items() if k not in ("events_full", "events_preview")},
            "S4": {k: v for k, v in s4.items() if k not in ("events_full", "events_preview")},
            "S6": {k: v for k, v in s6.items() if k not in ("events_full", "events_preview")},
        },
        "reconciliation": aux_manifest,
        "note": "辅助证据分支与 S1-1/S1-2/S1-3/S7 分列，已输出全量要素，不重复计入开挖面积",
    }
    write_json(out_dir / "mining_aux_behaviors.json", doc)
    return doc


def run_old_detector(root: Path, restored_dir: Path, out_dir: Path,
                     as_of: str = "2026-09-22",
                     settings_overrides: dict | None = None,
                     replay_subdir: str = "replay_cache",
                     write_evidence: bool = False) -> dict[str, Any]:
    from mining_watch.quarry_watch import Detector, Settings
    replay_dir = out_dir / replay_subdir
    cache = build_replay_cache(root, restored_dir, replay_dir, as_of=as_of)
    overrides = dict(settings_overrides or {})
    det = Detector(cache_dir=replay_dir, settings=Settings(**overrides),
                   as_of=as_of)
    results = det.detect()
    summary = results["summary"]
    events = results["events"]
    path = out_dir / "mining_old_events.geojson"
    write_json(path, {"type": "FeatureCollection", "features": events})
    evidence = None
    if write_evidence and events:
        try:
            evidence = det.write_evidence(results, out_dir / "mining_evidence",
                                          max_events=20)
        except Exception as exc:  # noqa: BLE001
            evidence = {"error": f"{type(exc).__name__}: {exc}"}
    # 保存可追溯的连通块去向（用于 17 点末端归因，不写内存掩膜）
    try:
        from shapely.geometry import mapping
        from shapely.ops import transform as shp_transform
        from pyproj import Transformer
        inv = Transformer.from_crs("EPSG:32651", "EPSG:4326", always_xy=True)
        def _g4326(g):
            if g is None:
                return None
            try:
                from shapely.geometry import shape as _shape
                gg = _shape(g) if isinstance(g, dict) else g
                return mapping(shp_transform(inv.transform, gg))
            except Exception:
                return None
        diag_excl = []
        for e in results.get("excluded") or []:
            rec = {k: e.get(k) for k in (
                "blocked_stage", "blocked_reason", "area_px_ha", "area_vec_ha",
                "first_alarm_date", "confirmed_date", "worldcover",
                "worldcover_bare_frac", "slope_deg", "tpi_abs_m",
                "edge_adjacency", "core_min_dist_m", "candidate_pool",
                "candidate_id")}
            rec["geometry"] = _g4326(e.get("geom_utm"))
            diag_excl.append(rec)
        diag_events = []
        for ev in events:
            pr = ev.get("properties") or {}
            diag_events.append({
                "event_id": pr.get("event_id"),
                "area_px_ha": pr.get("area_px_ha"),
                "first_alarm_date": pr.get("first_alarm_date"),
                "confirmed_date": pr.get("confirmed_date"),
                "geometry": ev.get("geometry"),
                "blocked_stage": None,
            })
        write_json(out_dir / "mining_old_diagnostics.json", {
            "generated_at": now_iso(), "events": diag_events,
            "excluded": diag_excl,
            "funnel": results.get("summary", {}).get("funnel"),
            "area_threshold_ablation": _area_threshold_ablation(diag_events, diag_excl, results),
            "short_time_pool": [
                {"area_px_ha": e.get("area_px_ha"),
                 "blocked_stage": e.get("blocked_stage"),
                 "blocked_reason": e.get("blocked_reason"),
                 "first_alarm_date": e.get("first_alarm_date")}
                for e in diag_excl
                if e.get("blocked_stage") in ("publish_area", "support", "cover")][:50],
            "small_patch_pool": [
                {"candidate_id": e.get("candidate_id"),
                 "area_px_ha": e.get("area_px_ha"),
                 "blocked_stage": e.get("blocked_stage"),
                 "blocked_reason": e.get("blocked_reason"),
                 "geometry": e.get("geometry")}
                for e in diag_excl if e.get("candidate_pool") == "small_candidate"][:50],
        })
    except Exception:  # noqa: BLE001
        pass
    out = {
        "behavior": "S1-2", "behavior_type": "old_mine_expansion",
        "detector_version": summary.get("model_version"),
        "status": "candidate" if events else summary.get("data_status", "valid_clear"),
        "data_status": summary.get("data_status"),
        "data_status_reasons": summary.get("data_status_reasons"),
        "replay_cache": cache,
        "settings": summary.get("settings"),
        "baseline_years": summary.get("baseline_years"),
        "observed_through": summary.get("observed_through"),
        "funnel": summary.get("funnel"),
        "events": events,
        "excluded_count": len(results.get("excluded") or []),
        "excluded": results.get("excluded") or [],
        "observations": summary.get("observations"),
        "baseline_last_date": summary.get("baseline_last_date"),
        "evidence": evidence,
        "generated_at": now_iso(),
    }
    return out


def run_behavior_detectors(root: str | Path, restored_dir: str | Path,
                           out_dir: str | Path,
                           as_of: str = "2026-09-22") -> dict[str, Any]:
    root = Path(root).resolve()
    restored_dir = Path(restored_dir)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    replay_dir = out_dir / "behavior_cache"
    cache = build_replay_cache(root, restored_dir, replay_dir, as_of=as_of)
    manifest, obs = _load_replay_observations(replay_dir)
    result: dict[str, Any] = {
        "task_id": "T05", "generated_at": now_iso(), "as_of": as_of,
        "cache": cache, "observations": len(obs),
        "observation_dates": [o["scene"].get("date") for o in obs],
    }
    if not obs:
        result["status"] = "gap"
        result["reason"] = "no_restored_chips"
        write_json(out_dir / "mining_behavior_results.json", result)
        return result
    # 基线合成与核心
    base = _composite_from_obs(obs, MINING_BASELINE_YEARS)
    first = obs[0]
    import rasterio
    with rasterio.open(manifest["scenes"][0]["chip"]) as src:
        transform = src.transform
        shape = (src.height, src.width)
    if base is None:
        result["status"] = "gap"
        result["reason"] = "no_baseline_observation_before_cutoff"
        write_json(out_dir / "mining_behavior_results.json", result)
        return result
    years = sorted({int(o["scene"].get("year") or 0) for o in obs
                    if int(o["scene"].get("year") or 0) in MINING_BASELINE_YEARS})
    bare_years = np.zeros(shape, dtype="int16")
    for y in years:
        c = _composite_from_obs(obs, (y,))
        bare = ((c["albedo"] >= 0.22) & (c["ndvi"] <= 0.20)
                & (np.nan_to_num(c["mndwi"], nan=0) <= 0))
        bare_years += bare.astype("int16")
    base["bare_years"] = bare_years
    core = bare_years >= 2
    worldcover = None
    try:
        from mining_watch.quarry_watch import Detector, Settings
        _layer_det = Detector(cache_dir=replay_dir, settings=Settings(), as_of=as_of)
        worldcover = _layer_det._worldcover()
    except Exception:  # noqa: BLE001
        worldcover = None
    s11 = detect_new_open_pit(obs, base, transform, out_dir)
    s13 = detect_interior_activity(obs, base, core, transform, worldcover=worldcover)
    s7 = detect_remining(obs, base, transform)
    write_json(out_dir / "mining_s1_interior.geojson",
               {"type": "FeatureCollection", "features": s13["events"]})
    write_json(out_dir / "mining_s7_remining.geojson",
               {"type": "FeatureCollection", "features": s7["events"]})
    old = run_old_detector(root, restored_dir, out_dir, as_of=as_of)
    baseline_cmp = compare_mining_baselines(obs, base, transform, out_dir, as_of=as_of)
    ablations = run_single_factor_ablations(root, restored_dir, out_dir, as_of=as_of)
    aux = detect_auxiliary_mining_behaviors(replay_dir, base, core, transform, out_dir, as_of=as_of)
    result.update({
        "status": "degraded" if not cache["scenes"] >= 54 else "complete",
        "baseline_years_present": years,
        "monitor_years_present": sorted({int(o["scene"].get("year") or 0)
                                        for o in obs
                                        if int(o["scene"].get("year") or 0) in MINING_MONITOR_YEARS}),
        "restored_scenes": cache["scenes"], "restored_dates": cache["dates"],
        "branches": {
            "S1-1": {k: v for k, v in s11.items() if k != "events"},
            "S1-2": {k: v for k, v in old.items() if k not in ("events", "excluded")},
            "S1-3": {k: v for k, v in s13.items() if k != "events"},
            "S2": {"status": "blocked", "reason": "missing_verified_slc_or_deformation",
                   "deformation_mm": None,
                   "allowed_output": "仅地表异常，形变=null"},
            "S7": {k: v for k, v in s7.items() if k != "events"},
        },
        "auxiliary_branches": aux.get("branches") or {},
        "baseline_comparison": baseline_cmp,
        "ablation_summary": {
            "experiments": {
                k: {"events_count": v.get("events_count"), "label": v.get("label")}
                for k, v in (ablations.get("experiments") or {}).items()
            },
            "a_control_negative_control": ablations.get("a_control_negative_control"),
        },
        "events_by_behavior": {
            "S1-1": s11["events"], "S1-2": old["events"],
            "S1-3": s13["events"], "S7": s7["events"],
        },
        "all_events": (s11["events"] + old["events"] + s13["events"] + s7["events"]),
    })
    write_json(out_dir / "mining_behavior_results.json", result)
    return result
