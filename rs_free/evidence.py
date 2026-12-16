"""T07 证据融合、事件跟踪、反证与许可核对。"""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml

from .util import now_iso, sha256_text, write_json

BEHAVIOR_HYPOTHESES = {
    "new_open_pit": ["合法新设矿山/工程清表", "农业翻耕或果园改造", "施工营地/道路", "滑坡或裸岩"],
    "old_mine_expansion": ["既有采坑正常扩界", "历史矿面配准偏移", "植被季节变化", "合法修复工程"],
    "pit_interior_activity": ["坑内回填/复绿", "积水/阴影变化", "无高程无法判定挖填"],
    "remining": ["历史裸面未完全复绿", "自然裸地", "治理后再次扰动"],
    "beach_dry_mining": ["自然退水露滩", "洪水冲刷/淤积", "农业翻耕", "河道整治清淤"],
    "in_water_optical": ["洪水泥沙羽流", "支流汇入/排污", "藻华", "合法清淤"],
    "in_water_sar": ["桥梁/码头/固定设施", "船舶正常航行", "养殖设施", "角反射器"],
    "nearshore_sea_sand": ["港口/锚地/航道维护", "自然波浪与潮汐", "养殖区", "缺AIS/潮位无法确认"],
    "river_encroachment": ["合法河道整治", "自然河道摆动/沙洲淤积", "农业围垦", "码头或工程临建"],
    "water_quality_anomaly": ["藻华自然暴发", "洪水泥沙/支流排污", "清淤扰动", "光照/水色季节变化"],
}


def classify_behavior(props: dict, domain: str) -> dict[str, Any]:
    """保留原始 target/subtype；按执行手册把 B_*→S8、C*→S9，绝不改算为采砂。"""
    subtype = props.get("subtype")
    target = props.get("target")
    bt = props.get("behavior_type")
    out: dict[str, Any] = {
        "source_target": target, "source_subtype": subtype,
        "behavior_type": bt or "unknown", "behavior_code": props.get("behavior_code"),
        "behavior_subtype": None,
    }
    if bt == "sar_bright_water_target":
        out.update({"behavior_type": "in_water_sar", "behavior_code": "S5-2s",
                    "behavior_subtype": "sar_bright_target"})
        return out
    if domain == "river":
        st = str(subtype or "").upper()
        if st.startswith("A1"):
            out.update({"behavior_type": "beach_dry_mining", "behavior_code": "S5-1",
                        "behavior_subtype": subtype})
        elif st.startswith("A2"):
            out.update({"behavior_type": "in_water_optical", "behavior_code": "S5-2o",
                        "behavior_subtype": subtype})
        elif st.startswith("B_"):
            out.update({"behavior_type": "river_encroachment", "behavior_code": "S8",
                        "behavior_subtype": subtype})
        elif st.startswith("C"):
            out.update({"behavior_type": "water_quality_anomaly", "behavior_code": "S9",
                        "behavior_subtype": subtype})
        elif target == "sand":
            out.update({"behavior_type": "beach_dry_mining", "behavior_code": "S5-1",
                        "behavior_subtype": subtype})
        elif target == "encroach":
            out.update({"behavior_type": "river_encroachment", "behavior_code": "S8",
                        "behavior_subtype": subtype})
        elif target == "water_anomaly":
            out.update({"behavior_type": "water_quality_anomaly", "behavior_code": "S9",
                        "behavior_subtype": subtype})
        return out
    mapping = {
        "new_open_pit": "S1-1", "old_mine_expansion": "S1-2",
        "pit_interior_activity": "S1-3", "underground_deformation": "S2",
        "remining": "S7",
    }
    out["behavior_type"] = bt or "unknown"
    out["behavior_code"] = props.get("behavior_code") or mapping.get(out["behavior_type"])
    return out


def _parameter_specs() -> dict[str, Any]:
    try:
        from dataclasses import asdict
        from mining_watch.river_models import RiverModelConfig
        river = asdict(RiverModelConfig())
    except Exception:
        river = {"version": "river_missing"}
    return {
        "yantai-open-quarry-v4": {
            "albedo_min": 0.22, "ndvi_max": 0.20, "min_valid_ratio": 0.70,
            "confirm_span_days": 15, "max_confirm_window_days": 90,
            "recovery_observations": 2, "min_area_ha": 0.5,
            "min_publish_area_ha": 2.0, "core_min_years": 2,
            "edge_adj_min_frac": 0.15, "core_max_dist_m": 60.0,
        },
        "rsfree-s1-1-v1": {
            "d_bsi": 0.15, "d_ndvi": -0.15, "d_albedo": 0.04,
            "bsi_abs": 0.30, "mndwi_max": 0.0, "z": 3.0,
            "min_area_ha": 0.5, "persist_span_days": 15, "persist_window_days": 90,
        },
        "rsfree-s1-3-v1": {
            "core_erosion_px": 3, "d_albedo": 0.06, "d_ndvi": -0.10,
            "min_area_ha": 0.2, "persist_span_days": 15,
            "persist_window_days": 90, "recovery_observations": 2,
        },
        "rsfree-s7-v1": {
            "hist_bare_min_years": 2, "recovery_ndvi": 0.35,
            "recovery_bsi": 0.15, "re_bare_albedo": 0.22,
            "re_bare_ndvi_max": 0.20, "re_bare_bsi_min": 0.25,
            "min_area_ha": 0.5,
        },
        "rsfree-sar-cfar-v1": {
            "tau_default_db": -18.0, "lee_k": 5, "contrast_db": 5.0,
            "bright_offset_db": 3.0, "mmu_px": 3, "corridor_m": 300.0,
        },
        "river-three-targets-v1": river,
    }


def parameter_hash_for(version: str) -> str:
    specs = _parameter_specs()
    return sha256_text(json.dumps(
        {"detector_version": version, "params": specs.get(version, {"status": "unregistered"})},
        sort_keys=True, ensure_ascii=False, default=str))[:16]


def load_evidence_config(root: Path) -> dict:
    p = root / "config_yantai_evidence.yaml"
    return yaml.safe_load(p.read_text(encoding="utf-8")) if p.is_file() else {}


def permit_status_for_geometry(geometry: dict, whitelist_features: list[dict],
                               change_interval: tuple[str | None, str | None] = (None, None)
                               ) -> dict[str, Any]:
    """按整个图斑与所有适用许可多边形求交，不只取质心或首个命中面。"""
    from shapely.geometry import shape
    from shapely.ops import unary_union
    if not whitelist_features:
        return {
            "status": "资料不足",
            "permit_matched": None,
            "coverage_fraction": None,
            "ledger_feature_count": 0,
            "requested_interval": list(change_interval),
            "reason": "许可台账 0 要素；不删除物理活动记录，等待真实边界与证号",
            "physical_activity_retained": True,
        }
    try:
        g = shape(geometry)
        if not g.is_valid:
            g = g.buffer(0)
    except Exception as exc:  # noqa: BLE001
        return {"status": "资料不足", "permit_matched": None,
                "reason": f"invalid_geometry:{exc}", "physical_activity_retained": True}
    features = []
    text_only_count = 0
    for f in whitelist_features:
        if f.get("geometry"):
            features.append(f)
        elif (f.get("properties") or {}).get("location_text"):
            text_only_count += 1
    if not features:
        return {"status": "资料不足", "permit_outcome": "unknown", "permit_matched": None,
                "coverage_fraction": None, "ledger_feature_count": 0,
                "text_only_records": text_only_count,
                "reason": "台账仅文字地点或无有效多边形" if text_only_count else "台账无有效多边形",
                "physical_activity_retained": True}
    matched_area = 0.0
    matched_features = []
    time_mismatch = False
    expired = False
    for f in features:
        geom = f.get("geometry") or {}
        if geom.get("type") == "Feature":
            geom = geom.get("geometry") or geom
        try:
            pg = shape(geom)
        except Exception:  # noqa: BLE001
            continue
        inter = g.intersection(pg)
        if inter.is_empty:
            continue
        matched_area += inter.area
        props = f.get("properties") or {}
        matched_features.append({
            "source": props.get("source"),
            "doc_no": props.get("doc_no") or props.get("permit_id"),
            "permit_category": props.get("permit_category") or props.get("category"),
            "valid_from": props.get("valid_from") or props.get("start_date") or props.get("issue_date"),
            "valid_to": props.get("valid_to") or props.get("end_date") or props.get("expire_date"),
            "version": props.get("version"),
            "coverage_complete": props.get("coverage_complete"),
            "verified_at": props.get("verified_at"),
        })
        start = props.get("valid_from") or props.get("start_date") or props.get("issue_date")
        end = props.get("valid_to") or props.get("end_date") or props.get("expire_date")
        fv, tv = change_interval
        if end and fv and str(fv) > str(end)[:10]:
            expired = True
            time_mismatch = True
        elif start and tv and str(tv) < str(start)[:10]:
            time_mismatch = True
        elif (start and fv and str(fv) < str(start)[:10]) or (end and tv and str(tv) > str(end)[:10]):
            time_mismatch = True
    frac = min(1.0, matched_area / max(g.area, 1e-9))
    if matched_area <= 0:
        status, outcome = "未匹配", "outside"
    elif expired:
        status, outcome = "时段不确定", "expired"
    elif frac >= 0.99:
        status, outcome = ("时段不确定", "partial") if time_mismatch else ("范围内", "full")
    else:
        status, outcome = "部分覆盖", "partial"
    return {
        "status": status,
        "permit_outcome": outcome,
        "permit_matched": matched_area > 0,
        "coverage_fraction": round(frac, 4),
        "matched_features": matched_features[:10],
        "ledger_feature_count": len(features),
        "time_mismatch": time_mismatch,
        "expired": expired,
        "requested_interval": list(change_interval),
        "physical_activity_retained": True,
    }


def _scenario_code(behavior_type: str) -> str:
    if behavior_type in ("new_open_pit", "old_mine_expansion"):
        return "S1"
    if behavior_type == "pit_interior_activity":
        return "S2"
    if behavior_type == "remining":
        return "S7"
    if behavior_type in ("beach_dry_mining", "in_water_optical", "in_water_sar"):
        return "S5"
    if behavior_type == "nearshore_sea_sand":
        return "S5"
    if behavior_type == "river_encroachment":
        return "S8"
    if behavior_type == "water_quality_anomaly":
        return "S9"
    return "S1"


def _family_evidence(record: dict) -> dict[str, dict[str, float]]:
    """证据族去重：光学指数与同景分类器不重复加权。"""
    ev: dict[str, dict[str, float]] = {}
    metrics = record.get("change_metrics") or {}
    if record.get("domain") == "land":
        if metrics:
            ev["O"] = {"e": 0.80, "q": 0.85, "w": 0.30}
        ev["S"] = {"e": 0.55, "q": 0.60, "w": 0.30}
        if record.get("field_result"):
            ev["H"] = {"e": 1.0, "q": 1.0, "w": 0.05}
    else:
        if record.get("behavior_type") in ("beach_dry_mining",):
            if metrics:
                ev["O"] = {"e": 0.75, "q": 0.75, "w": 0.25}
        elif record.get("behavior_type") == "in_water_optical":
            if metrics:
                ev["O"] = {"e": 0.70, "q": 0.70, "w": 0.25}
        elif record.get("behavior_type") == "in_water_sar":
            ev["L"] = {"e": 0.55, "q": 0.55, "w": 0.10}
        elif record.get("behavior_type") == "river_encroachment":
            if metrics:
                ev["O"] = {"e": 0.70, "q": 0.70, "w": 0.25}
            ev["S"] = {"e": 0.50, "q": 0.55, "w": 0.28}
        elif record.get("behavior_type") == "water_quality_anomaly":
            if metrics:
                ev["O"] = {"e": 0.65, "q": 0.65, "w": 0.38}
        if record.get("behavior_type") in ("beach_dry_mining", "in_water_optical"):
            ev["S"] = {"e": 0.45, "q": 0.50, "w": 0.25}
        if record.get("field_result"):
            ev["H"] = {"e": 1.0, "q": 1.0, "w": 0.10}
    return ev


def compute_rank_score(record: dict, config: dict) -> dict[str, Any]:
    scenario = _scenario_code(record.get("behavior_type") or "")
    weights = ((config.get("scenarios") or {}).get(scenario) or {}).get("weights") or {}
    if not weights:
        return {"rank_score": None, "evidence_coverage": None,
                "reason": "no_expected_weight_configuration"}
    expected_total = sum(float(w) for w in weights.values())
    ev = _family_evidence(record)
    num = denom = 0.0
    covered = 0.0
    valid_families = []
    for fam, w in weights.items():
        w = float(w)
        if fam in ev:
            item = ev[fam]
            num += w * item["q"] * item["e"]
            denom += w * item["q"]
            covered += w
            valid_families.append(fam)
    score = None if denom <= 0 else round(100.0 * num / denom, 2)
    return {
        "rank_score": score,
        "evidence_coverage": round(covered / expected_total, 4) if expected_total > 0 else None,
        "scenario": scenario, "valid_families": sorted(valid_families),
        "missing_families": sorted(set(weights) - set(ev)),
        "note": "排序分未独立校准，只用于排查顺序，不是概率或置信度",
    }


def build_patch_sensor_observations(
    record: dict,
    props: dict,
    dates: list[str],
    scene_ids: list[str],
) -> list[dict[str, Any]]:
    """生成单事件逐“图斑 × 过境 × 传感器”观测明细，严格判支持/冲突/无信息/覆盖不足。"""
    metrics = record.get("change_metrics") or {}
    props_ev = props.get("evidence") or {}
    ratios = record.get("valid_ratio_by_sensor") or {}
    tags = set(record.get("data_quality_tags") or [])
    behavior = str(record.get("behavior_type") or "")
    thresh_ver = str(record.get("detector_version") or "unregistered")
    obs_date = (dates[-1] if dates else None) or record.get("latest_active_date") or record.get("source_observed_at")
    orbit = props.get("relative_orbit")
    rows: list[dict[str, Any]] = []

    # 1) Sentinel-2 光学观测判定
    vr_s2 = ratios.get("sentinel-2")
    s2_degraded = bool(tags & {"optical_common_valid_below_0.30", "sar_only"})
    s2_scenes = [s for s in scene_ids if "S1" not in str(s).upper()] or scene_ids[:1] or [f"S2|{obs_date}"]
    opt_vals = [
        metrics.get(k) for k in ("delta_bsi", "delta_ndvi", "delta_ndbi", "delta_ndti",
                                  "bsi_z", "ndvi_z", "A1_area_ha", "area_ha", "area_px_ha")
        if isinstance(metrics.get(k), (int, float))
    ]
    if behavior in ("in_water_sar", "sar_bright_water_target"):
        s2_status = "insufficient_coverage" if (vr_s2 is None or float(vr_s2) < 0.30 or s2_degraded) else "no_info"
    elif vr_s2 is None or float(vr_s2) < 0.30 or s2_degraded:
        s2_status = "insufficient_coverage"
    elif not metrics or (opt_vals and all(abs(float(v)) == 0.0 for v in opt_vals)):
        s2_status = "no_info"
    else:
        s2_status = "supports"
    rows.append({
        "event_id": record.get("event_id"),
        "scene_id": s2_scenes[0] if s2_scenes else None,
        "is_baseline": False,
        "sensor": "sentinel-2",
        "valid_ratio": round(float(vr_s2), 4) if vr_s2 is not None else None,
        "denom_px": (props.get("valid_ratio_by_sensor_detail") or {}).get("corridor_px"),
        "acquisition_date": obs_date,
        "relative_orbit": orbit,
        "local_change_metric": {k: metrics.get(k) for k in ("delta_bsi", "delta_ndvi", "delta_ndbi", "delta_ndti") if k in metrics},
        "threshold_version": thresh_ver,
        "support_status": s2_status,
    })

    # 2) Sentinel-1 雷达观测判定（按行为独立校验，不以覆盖非空充当互证，也不单一按正负号归类）
    vr_s1 = ratios.get("sentinel-1")
    s1_degraded = bool(tags & {"optical_only", "missing_s1"})
    s1_scenes = [s for s in scene_ids if "S1" in str(s).upper()]
    d_vv = metrics.get("delta_vv_db")
    c_db = metrics.get("contrast_db_max")
    vv_max = metrics.get("vv_db_max")
    sar_ev_flag = props_ev.get("sar")
    if vr_s1 is not None or behavior in ("in_water_sar", "sar_bright_water_target") or d_vv is not None or c_db is not None:
        if (vr_s1 is None or float(vr_s1) < 0.30 or s1_degraded) and behavior not in ("in_water_sar", "sar_bright_water_target"):
            s1_status = "insufficient_coverage"
        elif behavior in ("in_water_sar", "sar_bright_water_target", "nearshore_sea_sand"):
            if (isinstance(c_db, (int, float)) and float(c_db) >= 5.0) or (isinstance(vv_max, (int, float)) and float(vv_max) > -10.0):
                s1_status = "supports"
            elif not metrics:
                s1_status = "no_info"
            else:
                s1_status = "no_info"
        elif behavior == "water_quality_anomaly":
            s1_status = "no_info"
        elif behavior == "beach_dry_mining":
            iso_pit = bool(metrics.get("isolated_pit_adjacent"))
            if sar_ev_flag not in (None, 0, False):
                s1_status = "supports"
            elif isinstance(d_vv, (int, float)):
                dv = float(d_vv)
                if dv == 0.0:
                    s1_status = "no_info"
                elif dv >= 1.5 or (iso_pit and dv <= -2.5):
                    s1_status = "supports"
                else:
                    s1_status = "no_info"
            else:
                s1_status = "no_info"
        elif behavior == "river_encroachment":
            if sar_ev_flag not in (None, 0, False):
                s1_status = "supports"
            elif isinstance(d_vv, (int, float)):
                dv = float(d_vv)
                if dv >= 1.5:
                    s1_status = "supports"
                elif dv <= -2.5:
                    s1_status = "conflicts"
                else:
                    s1_status = "no_info"
            else:
                s1_status = "no_info"
        else:
            s1_status = "supports" if (sar_ev_flag not in (None, 0, False)) else "no_info"

        rows.append({
            "event_id": record.get("event_id"),
            "scene_id": s1_scenes[0] if s1_scenes else f"S1|{obs_date}",
            "is_baseline": False,
            "sensor": "sentinel-1",
            "valid_ratio": round(float(vr_s1), 4) if vr_s1 is not None else None,
            "denom_px": (props.get("valid_ratio_by_sensor_detail") or {}).get("corridor_px"),
            "acquisition_date": obs_date,
            "relative_orbit": orbit,
            "local_change_metric": {k: metrics.get(k) for k in ("delta_vv_db", "contrast_db_max", "vv_db_max", "isolated_pit_adjacent") if k in metrics},
            "threshold_version": thresh_ver,
            "support_status": s1_status,
        })
    return rows


def _grade(record: dict, rank_info: dict,
           obs_rows: list[dict[str, Any]] | None = None) -> tuple[str, str]:
    if record.get("data_blocking"):
        return "E0", "关键数据或质量不足"
    dates = int(record.get("independent_dates") or 0)
    metric_ok = bool(record.get("change_metrics"))
    if not metric_ok:
        return "E0", "缺少通过质量检查的异常指标"
    if record.get("field_result") and record.get("field_confirmed") is True:
        return "E4", "有可追溯独立核查回执"
    counter = record.get("counter_evidence") or []
    unresolved_counter = [c for c in counter if "需排除" in str(c) or
                          "未排除" in str(c) or "not_excluded" in str(c) or
                          "missing" in str(c) or "no_" in str(c)]
    multi_source = len(rank_info.get("valid_families") or []) >= 2
    tags = set(record.get("data_quality_tags") or [])
    degraded_tags = {"missing_static", "optical_only", "degraded_fill",
                     "optical_common_valid_below_0.30", "sar_only"}
    if dates >= 2 and multi_source and not unresolved_counter and "E3" in _base_grade(record):
        return "E3", "明确行为形态与独立佐证同时存在且关键反证已验证"
    if tags & degraded_tags:
        return "E1", "数据降级（缺静态/单源/低共同有效覆盖）；保留 E1 线索，不升级"

    obs = obs_rows or []
    supporting = [o for o in obs if not o.get("is_baseline") and o.get("support_status") == "supports"]
    has_conflict = any(o.get("support_status") == "conflicts" for o in obs)
    supporting_sensors = {o.get("sensor") for o in supporting if o.get("sensor")}
    supporting_dates = len({o.get("acquisition_date") for o in supporting if o.get("acquisition_date")})
    if has_conflict:
        return "E1", "光雷证据方向冲突，暂不互证，保留 E1"
    if len(supporting_sensors) >= 2:
        return "E2", "多传感器图斑级特征相互支持；关键反证待核，不升级 E3"
    if int(record.get("persistence_scenes") or 0) >= 2 or supporting_dates >= 2 or (dates >= 2 and multi_source):
        return "E2", "多时相独立持续观测支持；关键反证待核，不升级 E3"
    return "E1", "单一有效异常且未满足多期持续或双源图斑互证；需追加独立观测或核查"


def _base_grade(record: dict) -> str:
    return "E3"


def site_tracks(records: list[dict], *, distance_m: float = 150.0) -> list[dict]:
    """站点—活动期—几何版本三层身份，不因图斑拆分/合并重复统计。"""
    from shapely.geometry import shape
    from shapely.ops import transform as shp_transform
    from pyproj import Transformer
    fwd = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
    geoms = {}
    for r in records:
        try:
            g = shp_transform(fwd.transform, shape(r["geometry"]))
            geoms[r["event_id"]] = g
        except Exception:  # noqa: BLE001
            continue
    ids = [r["event_id"] for r in records]
    parent = {i: i for i in ids}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    by_id = {r["event_id"]: r for r in records}
    for i, a in enumerate(ids):
        ga = geoms.get(a)
        ra = by_id.get(a) or {}
        if ga is None:
            continue
        for b in ids[i + 1:]:
            gb = geoms.get(b)
            rb = by_id.get(b) or {}
            if gb is None:
                continue
            if (ra.get("domain") == rb.get("domain")
                    and ra.get("behavior_type") == rb.get("behavior_type")
                    and ga.distance(gb) <= distance_m):
                union(a, b)
    clusters = defaultdict(list)
    for r in records:
        clusters[find(r["event_id"])].append(r)
    out = []
    for root_id, members in clusters.items():
        members.sort(key=lambda x: (str(x.get("first_visible_date") or ""),
                                    x["event_id"]))
        anchor = members[0]
        site_id = "SITE-" + sha256_text(
            f"{anchor.get('domain')}|{anchor.get('behavior_type')}|"
            f"{round(anchor.get('centroid_lonlat', [0, 0])[0], 5)}|"
            f"{round(anchor.get('centroid_lonlat', [0, 0])[1], 5)}")[:12]
        episode = "EP-" + sha256_text(
            f"{site_id}|{members[0].get('first_visible_date')}")[:10]
        for idx, m in enumerate(members):
            m["site_track_id"] = site_id
            m["episode_id"] = episode
            gid = (m.get("geometry") or {}).get("coordinates")
            m["polygon_ver_id"] = "PV-" + sha256_text(str(gid))[:10]
            out.append(m)
    return out


def _area_centroid_lonlat(geometry: dict) -> tuple[float | None, list[float] | None]:
    try:
        from shapely.geometry import shape
        from shapely.ops import transform as shp_transform
        from pyproj import Transformer
        fwd = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
        g = shp_transform(fwd.transform, shape(geometry))
        if not g.is_valid:
            g = g.buffer(0)
        lon, lat = Transformer.from_crs("EPSG:32651", "EPSG:4326",
                                        always_xy=True).transform(
            g.centroid.x, g.centroid.y)
        return round(float(g.area) / 10000.0, 3), [round(float(lon), 6),
                                                    round(float(lat), 6)]
    except Exception:  # noqa: BLE001
        return None, None


def _default_detector_version(behavior: str, source_name: str, props: dict) -> str:
    if props.get("detector_version"):
        return str(props["detector_version"])
    if props.get("behavior_type") == "sar_bright_water_target" or source_name == "river_sar_branch":
        return "rsfree-sar-cfar-v1"
    if behavior in ("beach_dry_mining", "in_water_optical", "river_encroachment",
                    "water_quality_anomaly"):
        return "river-three-targets-v1"
    if behavior == "old_mine_expansion":
        return "yantai-open-quarry-v4"
    if behavior == "pit_interior_activity":
        return "rsfree-s1-3-v1"
    if behavior == "new_open_pit":
        return "rsfree-s1-1-v1"
    if behavior == "remining":
        return "rsfree-s7-v1"
    return str(props.get("detector_version") or "unregistered")


def build_evidence_records(root: Path, events: list[dict], out_dir: Path,
                           source_name: str, whitelist_features: list[dict] | None = None,
                           request_window: str = "2025-05-01/2026-09-22",
                           baseline_window: str = "2022-01-01/2024-12-31",
                           observed_through: str = "2026-09-22",
                           run_id: str | None = None,
                           default_gap_ids: list[str] | None = None) -> list[dict]:
    out_dir.mkdir(parents=True, exist_ok=True)
    config = load_evidence_config(root)
    whitelist_features = whitelist_features or []
    default_gap_ids = default_gap_ids or []
    records = []
    for idx, f in enumerate(events):
        props = dict(f.get("properties") or {})
        geom = f.get("geometry")
        if not geom:
            continue
        domain = "river" if ("segment_id" in props or source_name.startswith("river")) else "land"
        cls = classify_behavior(props, domain)
        behavior = cls["behavior_type"]
        area_ha, centroid = _area_centroid_lonlat(geom)
        area_ha = props.get("area_ha") or area_ha
        event_id = props.get("event_id") or props.get("id") or f"EV-{source_name}-{idx+1:04d}"
        scene_ids = list(props.get("scene_ids") or [])
        dates = sorted({str(d)[:10] for d in (props.get("dates") or [])})
        if not dates:
            import re
            dates = sorted({f"{m[:4]}-{m[4:6]}-{m[6:8]}"
                            for sid in scene_ids
                            for m in re.findall(r"_(20\d{6})_", str(sid))})
        independent_dates = props.get("independent_dates") or len(dates) or 1
        metrics = props.get("change_metrics") or props.get("metrics") or {}
        vr = props.get("valid_ratio_by_sensor")
        if not isinstance(vr, dict) or all(v is None for v in vr.values()):
            vr2 = {}
            if props.get("valid_ratio") is not None:
                vr2["sentinel-2"] = float(props["valid_ratio"])
            elif props.get("valid_ratio_latest") is not None:
                vr2["sentinel-2"] = float(props["valid_ratio_latest"])
            elif props.get("valid_ratio_first") is not None:
                vr2["sentinel-2"] = float(props["valid_ratio_first"])
            else:
                vr2["sentinel-2"] = None
            vr = vr2
        dv = _default_detector_version(behavior, source_name, props)
        gap_ids = props.get("gap_ids")
        if gap_ids is None:
            gap_ids = list(default_gap_ids)
        record = {
            "run_id": run_id or props.get("run_id") or "rsfree_unspecified",
            "event_id": event_id,
            "site_track_id": None,
            "episode_id": None,
            "polygon_ver_id": None,
            "domain": domain,
            "segment_id": props.get("segment_id"),
            "behavior_type": behavior,
            "behavior_code": cls.get("behavior_code"),
            "behavior_subtype": props.get("behavior_subtype") or cls.get("behavior_subtype"),
            "source_target": cls.get("source_target"),
            "source_subtype": cls.get("source_subtype"),
            "geometry": geom,
            "crs": "EPSG:4326",
            "centroid_lonlat": centroid,
            "area_ha": area_ha,
            "location_uncertainty_m": 20 if domain == "land" else 10,
            "request_window": props.get("request_window") or request_window,
            "baseline_window": props.get("baseline_window") or baseline_window,
            "last_unseen_date": props.get("last_unseen_date"),
            "first_visible_date": props.get("first_visible_date") or
                                  (dates[-1] if dates else props.get("observed_at")),
            "latest_active_date": props.get("latest_active_date") or
                                  props.get("confirmed_date") or
                                  (dates[-1] if dates else props.get("observed_at")),
            "observed_through": props.get("observed_through") or observed_through,
            "acquisition_ids": scene_ids,
            "independent_dates": int(independent_dates),
            "valid_ratio_by_sensor": vr,
            "valid_ratio_by_sensor_detail": props.get("valid_ratio_by_sensor_detail"),
            "data_quality_tags": props.get("data_quality_tags") or [],
            "change_metrics": metrics,
            "evidence_refs": props.get("evidence_refs") or [
                {"source": source_name, "scene_ids": scene_ids}],
            "counter_evidence": props.get("counter_evidence") or
                                [f"需排除：{h}" for h in
                                 BEHAVIOR_HYPOTHESES.get(behavior, [])],
            "alternative_hypotheses": BEHAVIOR_HYPOTHESES.get(behavior, []),
            "gap_ids": gap_ids,
            "evidence_grade": None,
            "evidence_coverage": None,
            "rank_score": None,
            "physical_change": not bool(props.get("data_blocking")),
            "activity_interpretation": props.get("activity_interpretation") or
                                       "遥感物理变化线索；活动性质待独立核验",
            "permit_status": None,
            "review_method": "remote_sensing_detection_not_field_confirmed",
            "field_result": props.get("field_result"),
            "detector_version": dv,
            "parameter_hash": parameter_hash_for(dv),
            "provenance_ref": None,
            "source_name": source_name,
            "persistence_scenes": props.get("persistence_scenes") or independent_dates,
            "source_request_date": props.get("request_date"),
            "source_observed_at": props.get("observed_at"),
        }
        if props.get("rain_7d_mm") is not None:
            record["change_metrics"] = {**metrics, "rain_7d_mm": props["rain_7d_mm"]}
        if props.get("water_balance_km2"):
            record["change_metrics"] = {**record["change_metrics"],
                                        "water_balance_km2": props["water_balance_km2"]}
        rank = compute_rank_score(record, config)
        record["rank_score"] = rank["rank_score"]
        record["evidence_coverage"] = rank["evidence_coverage"]
        record["grade_basis"] = rank
        obs_rows = build_patch_sensor_observations(record, props, dates, scene_ids)
        record["patch_sensor_observations"] = obs_rows
        grade, reason = _grade(record, rank, obs_rows)
        record["evidence_grade"] = grade
        record["grade_reason"] = reason
        # 计算旧版覆盖度口径以便输出 grade_diff.jsonl
        ratios_old = record.get("valid_ratio_by_sensor") or {}
        old_dual = (ratios_old.get("sentinel-1") is not None and ratios_old.get("sentinel-2") is not None)
        if record.get("data_blocking") or not record.get("change_metrics"):
            old_g = "E0"
        elif set(record.get("data_quality_tags") or []) & {"missing_static", "optical_only", "degraded_fill", "optical_common_valid_below_0.30", "sar_only"}:
            old_g = "E1"
        elif (int(record.get("independent_dates") or 0) >= 2 and len(rank.get("valid_families") or []) >= 2) or int(record.get("persistence_scenes") or 0) >= 2 or old_dual:
            old_g = "E2"
        else:
            old_g = "E1"
        record["_old_coverage_grade"] = old_g
        record["permit_status"] = permit_status_for_geometry(
            geom, whitelist_features,
            (record.get("last_unseen_date"), record.get("first_visible_date")))
        records.append(record)
    records = site_tracks(records)
    obs_all = []
    grade_diffs = []
    for r in records:
        r["provenance_ref"] = f"provenance#{r['event_id']}"
        obs_all.extend(r.pop("patch_sensor_observations", []))
        og = r.pop("_old_coverage_grade", r["evidence_grade"])
        grade_diffs.append({
            "event_id": r["event_id"],
            "segment_id": r.get("segment_id"),
            "behavior_type": r.get("behavior_type"),
            "old_grade": og,
            "new_grade": r["evidence_grade"],
            "changed": og != r["evidence_grade"],
            "reason": r.get("grade_reason"),
            "independent_dates": r.get("independent_dates"),
            "persistence_scenes": r.get("persistence_scenes"),
        })
    from .util import write_jsonl
    write_jsonl(out_dir / "patch_sensor_observations.jsonl", obs_all)
    write_jsonl(out_dir / "grade_diff.jsonl", grade_diffs)
    write_json(out_dir / "events_fused.json", {
        "generated_at": now_iso(), "source": source_name,
        "records": records,
        "grade_counts": {g: sum(1 for r in records if r["evidence_grade"] == g)
                         for g in ("E0", "E1", "E2", "E3", "E4")},
        "grade_changed_count": sum(1 for d in grade_diffs if d["changed"]),
        "note": "E4 只能由独立核查回执产生；E2 需图斑级多源特征相互支持或独立多期持续，非空覆盖不自动升 E2",
    })
    return records

def evidence_card(record: dict) -> str:
    p = record.get("permit_status") or {}
    return (
        f"### {record['event_id']}\n"
        f"- 行为：{record['behavior_type']}；等级：{record.get('evidence_grade')}"
        f"（{record.get('grade_reason')}）\n"
        f"- 位置：{record.get('centroid_lonlat')}；面积：{record.get('area_ha')} ha\n"
        f"- 时间：{record.get('first_visible_date')} → {record.get('latest_active_date')}；"
        f"独立日期数 {record.get('independent_dates')}\n"
        f"- 排序分：{record.get('rank_score')}（未校准排查顺序，不是概率）；"
        f"证据覆盖率：{record.get('evidence_coverage')}\n"
        f"- 物理变化：{record.get('physical_change')}；活动解释："
        f"{record.get('activity_interpretation')}\n"
        f"- 许可：{p.get('status')}（{p.get('reason', '')}）；物理活动记录保留="
        f"{p.get('physical_activity_retained')}\n"
        f"- 反证/待查：{'; '.join(str(x) for x in record.get('counter_evidence') or [])}\n"
    )
