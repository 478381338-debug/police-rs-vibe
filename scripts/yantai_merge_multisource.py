"""三平台多源证据融合与预警入库。

读取最新已验收运行：
  data/yantai_gee/<run_id>/candidates_land.geojson + candidates_river.geojson
  data/yantai_gee/<run_id>/viirs_f09.json
  data/yantai_cdse/<run_id>/insar_f10.json
  data/yantai_gscloud/<run_id>/hr_factors.json

输出：
  data/yantai_evidence/events_multisource.json   （不覆盖 events.json）
  data/yantai_multisource/<run_id>/events_display.json
  data/yantai_multisource/runs.json

`--sync-db` 时写入 warning_runs / warning_events：
  product="multisource_gee_cdse_gscloud"
  model_version="yantai-evidence-v2-multisource"
已有事件的人工 disposition_status / warning_reviews 不会被覆盖。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_merge_multisource.py \
      --run-id multisource-20261201 --sync-db
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import evidence as evidence_mod  # noqa: E402
from mining_watch import factor_mapper  # noqa: E402
from mining_watch import land_thresholds  # noqa: E402
from mining_watch import layer_features  # noqa: E402
from mining_watch import multisource  # noqa: E402
from mining_watch import scenario_router  # noqa: E402

LAND_THR = land_thresholds.load()
BASELINE_START = str(LAND_THR["baseline_start"])
BASELINE_END = str(LAND_THR["baseline_end"])
TARGET_START = str(LAND_THR["target_start"])
SCENE_MATCH_DAYS = 7

GEE_BASE = ROOT / "data" / "yantai_gee"
CDSE_BASE = ROOT / "data" / "yantai_cdse"
GSCLOUD_BASE = ROOT / "data" / "yantai_gscloud"
EVIDENCE_DIR = ROOT / "data" / "yantai_evidence"
MULTI_BASE = ROOT / "data" / "yantai_multisource"

LAYER_SCENARIO = {
    "mine_candidate": "S1",
    "river_candidate": "S5",
    "other_bare": "S7",
    "farmland_management": "S1",
    "uncertain": "S1",
}
FAMILY_SOURCE = {
    "O": "GEE S2_SR_HARMONIZED + Dynamic World",
    "S": "高分 GF-1/GF-2 复核",
    "L": "高分 GF-2 0.8 m 机械/车辆",
    "D": "CDSE S1 IW SLC 同轨 InSAR",
    "T": "GEE VIIRS DNB 月度",
    "C": "许可/边界资料（未取得）",
    "H": "人工核验（未取得）",
}
# 河道三目标分别映射领域标签，禁止统一覆写为“河道采砂”。
RIVER_TARGET_LABELS = {
    "sand": "河道采砂",
    "encroach": "河道侵占",
    "water_anomaly": "水体扰动/水色异常",
}


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _valid_ratio_of(props: dict) -> tuple[float | None, str, str | None]:
    """B6：有效比例只从真实生产者取值，并带来源与缺失原因。

    优先 `valid_frac`（斑块平均有效景数 / 目标景总数）；旧数据只有
    `valid_dates_count` 与分母时现算；两者都缺时返回 None + 明确原因，
    绝不移用整景云量或补 0。
    """
    ratio = _num(props.get("valid_frac"))
    if ratio is not None:
        return ratio, "valid_frac_producer", props.get("valid_frac_reason")
    count = _num(props.get("valid_dates_count"))
    denominator = _num(props.get("valid_frac_denominator"))
    if count is not None and denominator and denominator > 0:
        return (round(count / denominator, 4),
                "derived_valid_dates_over_target_scenes",
                props.get("valid_frac_reason"))
    status = str(props.get("valid_frac_status")
                 or props.get("valid_dates_count_status") or "")
    reason = props.get("valid_frac_reason")
    if not reason:
        if status == "missing_band_legacy_export":
            reason = "旧版 9 波段导出无 valid_dates_count 波段，有效比例缺失"
        elif status == "missing_valid_dates_band_legacy_export":
            reason = "旧版导出无 valid_dates_count 波段，有效比例缺失"
        elif status == "missing_target_scene_count_band":
            reason = "缺目标景总数分母，无法计算有效比例"
        else:
            reason = "来源未提供 valid_frac / valid_dates_count 与分母"
    return None, "missing_source", reason


def _load_platform() -> dict:
    gee = multisource.latest_run(GEE_BASE)
    cdse = multisource.latest_run(CDSE_BASE)
    gscloud = multisource.latest_run(GSCLOUD_BASE)
    return {
        "gee": gee,
        "cdse": cdse,
        "gscloud": gscloud,
        "manifests": {
            "gee": multisource.manifest_of(gee) if gee else {},
            "cdse": multisource.manifest_of(cdse) if cdse else {},
            "gscloud": multisource.manifest_of(gscloud) if gscloud else {},
        },
    }


def _layer_payload(layers: dict, slot_id: str, filename: str) -> dict:
    return layer_features.slot_json(slot_id, filename, layers=layers)


def _features(path: Path) -> list[dict]:
    data = multisource.read_json(path, {})
    return data.get("features") or []


def _features_observations(gee_dir: Path | None) -> list[dict]:
    if gee_dir is None:
        return []
    payload = multisource.read_json(gee_dir / "river_observations.json", {})
    return multisource.normalize_river_observation(payload).get("segments") or []


def _viirs_by_event(path: Path) -> dict[str, dict]:
    payload = multisource.read_json(path, {})
    out: dict[str, dict] = {}
    for item in payload.get("items") or []:
        event_id = item.get("event_id")
        if not event_id or not item.get("valid"):
            continue
        current = out.get(event_id)
        if current is None or str(item.get("month") or "") > str(current.get("month") or ""):
            out[event_id] = item
    return out


def _normalized_patches(meta: dict) -> dict:
    """兼容 schema v1（文件名键）与 v2（before/after 对象）的切片结构。"""
    patches = meta.get("patches") or {}
    if not any(isinstance(value, dict) and ("png" in value or "tif" in value)
               for value in patches.values()):
        return patches
    out: dict[str, dict] = {}
    for role, name in (("before", "before_hr.png"), ("after", "after_hr.png"),
                       ("side_by_side", "side_by_side.png"),
                       ("preannotated", "preannotated.png")):
        value = patches.get(role)
        if isinstance(value, dict) and value.get("png"):
            out[name] = value
    return out


def _patch_dates(meta: dict) -> tuple[str | None, str | None]:
    patches = meta.get("patches") or {}
    after = patches.get("after") if isinstance(patches.get("after"), dict) else {}
    before = patches.get("before") if isinstance(patches.get("before"), dict) else {}
    after_date = after.get("capture_date") or meta.get("capture_date_after")
    before_date = before.get("capture_date") or meta.get("capture_date_before")
    return before_date, after_date


def _hr_items(path: Path) -> dict[str, dict]:
    payload = multisource.read_json(path, {})
    if payload.get("status") != "reviewed":
        return {}
    items = payload.get("items") or {}
    patches_dir = path.parent / "patches"
    for event_id, item in items.items():
        meta = multisource.read_json(patches_dir / event_id / "meta.json", {})
        patches = _normalized_patches(meta)
        if patches:
            item["patches"] = patches
            registration = next(
                (p.get("registration_error_px") for p in patches.values()
                 if isinstance(p, dict) and p.get("registration_error_px") is not None),
                None)
            if registration is None:
                registration = (meta.get("registration") or {}).get("error_px")
            item["registration_error_px"] = registration
        before_date, after_date = _patch_dates(meta)
        item["capture_date_before"] = (item.get("capture_date_before")
                                       or before_date)
        item["capture_date_after"] = (item.get("capture_date_after")
                                      or after_date or item.get("capture_date"))
    return items


def _insar_items(path: Path) -> dict[str, dict]:
    payload = multisource.read_json(path, {})
    return payload.get("items") or {}

def _merge_hr(hr: dict | None, factors: list[dict]) -> list[str]:
    if not hr:
        return []
    added = []
    for factor in hr.get("factors") or []:
        if factor.get("strength") is None:
            continue
        factors.append({
            **factor,
            "source": factor.get("source") or f"{hr.get('sensor') or '高分'} 目视复核",
            "sensor_gsd_m": factor.get("sensor_gsd_m", hr.get("sensor_gsd_m")),
            "observed_at": factor.get("observed_at") or hr.get("capture_date"),
        })
        added.append(factor.get("id"))
    return added

def _layer_context(props: dict, layers: dict | None) -> dict:
    context = {
        "dw_crops_p50": props.get("dw_crops_p50"),
        "dw_crops_max": props.get("dw_crops_max"),
        "dw_recovery": props.get("dw_recovery"),
        "dw_water_p50": props.get("dw_water_p50"),
        "dw_water_max": props.get("dw_water_max"),
        "dw_base_water_p50": props.get("dw_base_water_p50"),
        "dw_flooded_veg_p50": props.get("dw_flooded_veg_p50"),
        "base_water_frac": props.get("base_water_frac"),
        "ae_cosine_dist": props.get("ae_cosine_dist"),
        "ae_mine_similarity": props.get("ae_mine_similarity"),
        "slope_deg": props.get("slope_deg"),
        "tpi": props.get("tpi"),
        "hist_bare_years": props.get("hist_bare_years"),
        "s1_dvv_db": props.get("dvv_db"),
        "s1_dvh_db": props.get("dvh_db"),
        "permit_status": props.get("permit_status"),
    }
    context = {key: value for key, value in context.items() if value is not None}
    if layers:
        context["versions"] = {
            slot: info.get("version") for slot, info in layers.items()
        }
    return context

def _scenario(props: dict) -> str:
    explicit = props.get("scenario")
    if isinstance(explicit, dict):
        explicit = explicit.get("primary")
    if explicit:
        return str(explicit)
    return scenario_router.route(props).primary


_AOI_TYPES_CACHE: dict[str, str] | None = None


def _aoi_types() -> dict[str, str]:
    global _AOI_TYPES_CACHE
    if _AOI_TYPES_CACHE is None:
        try:
            from mining_watch.settings import load_config

            _AOI_TYPES_CACHE = load_config().aoi_types
        except Exception:
            _AOI_TYPES_CACHE = {}
    return _AOI_TYPES_CACHE


def _first_date(text: Any) -> str | None:
    import re

    match = re.search(r"(\d{4}-\d{2}-\d{2})", str(text or ""))
    return match.group(1) if match else None


def _scene_index(observations: list[dict] | None) -> dict[str, dict[str, list[str]]]:
    """segment_id → {date: [scene_id,...]}，用于给河道事件挂真实影像 ID。"""
    index: dict[str, dict[str, list[str]]] = {}
    for segment in observations or []:
        seg_id = str(segment.get("id") or segment.get("name") or "")
        if not seg_id:
            continue
        for obs in segment.get("observations") or []:
            date = str(obs.get("date") or "")[:10]
            scene_id = obs.get("scene_id")
            if not date or not scene_id:
                continue
            bucket = index.setdefault(seg_id, {}).setdefault(date, [])
            if scene_id not in bucket:
                bucket.append(scene_id)
    return index


def _resolve_scene_ids(props: dict, scene_index: dict[str, dict[str, list[str]]] | None,
                       observed_at: str) -> tuple[list[str], str | None, str | None]:
    """返回 (scene_ids, scene_date, gap_reason)。

    河道事件按 segment_id + 观测日期精确匹配；匹配不到时在 ±7 天内取最近
    观测并显式返回实际日期，绝不把别的日期当成本期影像。
    """
    channel = str(props.get("channel") or "")
    aoi = str(props.get("aoi") or "")
    if channel != "river":
        return [], None, ("陆地候选来自 GEE 统计栅格，仅导出聚合统计量，"
                          "未回传逐景 system:index")
    direct = props.get("scene_ids") or props.get("target_scenes")
    if direct:
        return [str(item) for item in direct], observed_at, None
    if not scene_index:
        return [], None, "河道候选未携带 scene_ids，且无逐景观测索引"
    by_date = scene_index.get(aoi) or {}
    if observed_at in by_date:
        return list(by_date[observed_at]), observed_at, None
    candidates = sorted(by_date)
    if candidates:
        from datetime import date as _date

        try:
            target = _date.fromisoformat(observed_at)
        except ValueError:
            target = None
        if target is not None:
            nearest = min(candidates, key=lambda value: abs(
                (_date.fromisoformat(value) - target).days))
            if abs((_date.fromisoformat(nearest) - target).days) <= SCENE_MATCH_DAYS:
                return list(by_date[nearest]), nearest, None
    return [], None, ("河道逐景观测矩阵中无该日期（±7 天）可用 scene_id，"
                      "按缺口标记，不引用其他日期影像")


def _change_state(props: dict, window_start: str, observed_at: str
                  ) -> tuple[str, str]:
    """三类变化状态：新近扰动 / 历史持续迹地 / 归属未知。

    只做证据分组，不给违法概率；历史持续迹地不等于新增扰动。
    """
    hist_years = _num(props.get("hist_bare_years"))
    first_year = _num(props.get("first_bare_year"))
    start_year = _num(str(window_start)[:4])
    if (hist_years is not None and hist_years >= 1) or (
            first_year is not None and start_year is not None
            and first_year < start_year):
        return ("历史持续迹地",
                "历史裸地年份早于本观测窗，属既有迹地上下文，不按新增扰动计")
    alarm = _num(props.get("alarm_scenes"))
    if str(props.get("channel") or "") != "river" and alarm is not None \
            and alarm >= LAND_THR["alarm_min"]:
        return ("新近扰动",
                "观测窗内出现跨景持续变化线索；成像日期不是活动起始日期")
    return ("归属未知",
            "缺少明确历史裸地基线或跨景 alarm 证据，不能归入新近扰动或历史迹地")


def _event_from_candidate(props: dict, *, insar: dict | None, viirs: dict | None,
                          hr: dict | None, platform_runs: dict, as_of: str,
                          config: dict, layers: dict | None = None,
                          scene_index: dict[str, dict[str, list[str]]] | None = None,
                          hr_preview: dict | None = None
                          ) -> tuple[dict, dict]:
    if not props.get("aoi_type") and props.get("aoi"):
        aoi_type = _aoi_types().get(str(props["aoi"]))
        if aoi_type:
            props = {**props, "aoi_type": aoi_type}
    if layers:
        feature = layer_features.enrich_feature(
            {"type": "Feature", "geometry": props.get("geometry_wgs84") or
             props.get("geometry"), "properties": props}, layers=layers)
        props = feature.get("properties") or props
        if isinstance(props.get("insar"), dict) and props["insar"].get("coherence") is not None:
            insar = props["insar"]
        if isinstance(props.get("viirs"), dict):
            viirs = props["viirs"]
        if isinstance(props.get("highres"), dict):
            hr = props["highres"]
    # 统一走 factor_mapper：候选级因子/负因子/双级质量门只有一套口径。
    mapped = factor_mapper.map_candidate_factors(
        {**props, "insar": insar, "viirs": viirs, "highres": hr,
         "highres_label": (hr or {}).get("label"),
         "highres_reason_code": (hr or {}).get("reason_code")}, as_of=as_of)
    factors: list[dict] = mapped["factors"]
    hr_added = _merge_hr(hr, factors)
    negatives = mapped["negatives"]
    quality = mapped["quality"]
    sensor_quality = mapped["sensor_quality"]
    env: dict = {}
    if props.get("aoi"):
        try:
            from mining_watch import environment_gates

            env = environment_gates.gates(str(props.get("aoi")), as_of)
        except Exception:
            env = {}
    if (env.get("sar") or {}).get("deweight"):
        sensor_quality.setdefault("sar", {
            "status": "rain_deweighted",
            "rain_48h_mm": (env.get("sar") or {}).get("rain_48h_mm"),
            "note": "过境前 48 h 降水≥10 mm：ΔVV 全区抬升需去混淆，不改其他模态",
        })

    scenario = _scenario(props)
    result = evidence_mod.evaluate(
        scenario, factors, negatives=negatives, quality=quality,
        config=config, as_of=as_of, raw_props=props,
    )
    routed = scenario_router.route({**props, "insar": insar, "viirs": viirs,
                                    "highres": hr})
    result["scenario"].update({
        "secondary": routed.secondary,
        "rationale": routed.rationale,
        "confidence": routed.confidence,
        "detection": routed.detection,
    })
    corr = result["corroboration"]
    corr["sensor_quality"] = sensor_quality
    event_id = str(props.get("id") or props.get("event_id") or "")
    geometry = props.get("geometry_wgs84") or props.get("geometry")
    center = props.get("center_lonlat")
    if not center:
        center = multisource.center_lonlat(geometry) if geometry else None
    area_m2 = _num(props.get("area_m2_utm32651"))
    area_ha = _num(props.get("area_ha")) or (round(area_m2 / 10000, 4) if area_m2 else None)
    domain = "river" if (props.get("channel") == "river" or props.get("layer") == "river_candidate") else "mining"
    river_tier = str(props.get("tier") or "") if domain == "river" else ""
    if domain == "river":
        target = str(props.get("target") or "").lower()
        domain_label = RIVER_TARGET_LABELS.get(target, "河道线索")
        # 河道三目标自带物理分级；七族证据模型缺 InSAR/高分族，会把单源
        # 河道候选系统性压成 D/Q，必须沿用检测目标自身的分级与排序分。
        river_grade = {"一级": ("B", "P1"), "二级": ("C", "P2"),
                       "三级": ("D", "P3")}.get(river_tier)
        evidence_score = _num(corr.get("score")) or 0.0
        quality_blocked = bool(
            (corr.get("quality_gate") or {}).get("blocked")
            or props.get("degradation")
            or str(props.get("observation_status") or "") in ("gap", "degraded")
            or any(tag in {"gap_observation", "degraded_observation",
                           "scale_limited"}
                   for tag in (props.get("data_quality_tags") or [])))
        if river_grade and evidence_score > 0 and not quality_blocked:
            corr["evidence_tier"] = river_grade[0]
            corr["priority"] = river_grade[1]
            corr["priority_basis"] = f"river_tier:{river_tier};score>0"
        elif river_grade:
            # 0 分/质量降级不得被物理 tier 覆写成 P2；固定 D/Q 或 P3 复核观察。
            corr["evidence_tier"] = "D"
            corr["priority"] = "Q" if evidence_score <= 0 else "P3"
            corr["priority_basis"] = (
                f"river_tier:{river_tier};blocked_by_zero_score_or_quality")
    else:
        water = bool(corr.get("water_observation"))
        farmland_label = bool(corr.get("farmland_observation"))
        if water:
            domain_label = "水体/消落带（待排除）"
        elif farmland_label:
            domain_label = "倾向农田管理"
        else:
            domain_label = "露天采矿/堆场"
    farmland = bool(corr.get("farmland_observation"))
    water_observation = bool(corr.get("water_observation"))
    platforms = ["GEE"]
    if insar:
        platforms.append("CDSE")
    if hr:
        platforms.append("gscloud")

    family_sources = {fam: FAMILY_SOURCE[fam] for fam, score in corr["family_scores"].items()
                      if score > 0}
    hr_patch_urls = {}
    if hr:
        for key in ("before_hr.png", "after_hr.png", "side_by_side.png",
                    "preannotated.png"):
            if (hr.get("patches") or {}).get(key):
                hr_patch_urls[key] = f"/api/yantai/asset/gscloud/{event_id}/{key}"
    preview_urls = {}
    if hr_preview:
        for key in ("before_hr.png", "after_hr.png", "side_by_side.png",
                    "preannotated.png"):
            if (hr_preview.get("patches") or {}).get(key):
                preview_urls[key] = (f"/api/yantai/asset/gscloud/{event_id}/{key}"
                                     f"?run_id={hr_preview.get('run_id')}")

    observed_at = str(props.get("observed_at") or as_of)[:10]
    if domain == "river":
        # 河道必须用同季真实基线日，禁止复用陆地 2022–2024 基线。
        window_start = str(
            props.get("window_start") or props.get("baseline_at")
            or props.get("baseline_date") or observed_at)[:10]
        baseline_at = str(props.get("baseline_at") or props.get("baseline_date")
                          or window_start)[:10]
    else:
        window_start = str(
            props.get("window_start") or _first_date(props.get("window"))
            or TARGET_START)[:10]
        baseline_at = str(props.get("baseline_at") or BASELINE_START)[:10]
    window_end = str(props.get("window_end") or observed_at)[:10]
    scene_ids, scene_date, scene_gap = _resolve_scene_ids(
        props, scene_index, observed_at)
    images_payload: dict[str, Any] = {
        "status": "ok" if scene_ids else "gap",
        "scene_ids": scene_ids,
        "patches": {},
    }
    if scene_ids and scene_date:
        images_payload["scene_date"] = scene_date
    if not scene_ids:
        images_payload["gap_reason"] = scene_gap
    if hr_patch_urls:
        images_payload["status"] = "ok"
        images_payload["patches"] = hr_patch_urls
        images_payload.pop("gap_reason", None)
    quality_tags = list(props.get("data_quality_tags") or [])
    if props.get("degradation") and \
            props["degradation"].get("code") not in quality_tags:
        quality_tags.append(str(props["degradation"]["code"]))
    change_state, change_state_note = _change_state(props, window_start, observed_at)
    valid_ratio, valid_ratio_source, valid_ratio_reason = _valid_ratio_of(props)

    event = {
        "id": event_id,
        "domain": domain,
        "domain_label": domain_label,
        "title": f"多源候选 {event_id}",
        "subtitle": (f"{props.get('aoi_name') or props.get('aoi') or '烟台'} · "
                     f"{(f'{area_ha:.2f} ha' if area_ha is not None else '面积未知')} · "
                     f"证据 {corr['evidence_tier']} / {corr['priority']}"),
        "observation_status": (
            "valid" if (valid_ratio or 0) >= 0.80 else "degraded"),
        "activity_status": (
            "高分已排除（待确认）" if str((hr or {}).get("label") or "") == "excluded"
            else ("非采掘变化（水体/库区波动）" if water_observation
                  else ("倾向农田管理（待复核）" if farmland else "变化线索（待核）"))),
        "change_state": change_state,
        "change_state_note": change_state_note,
        "score_columns": {
            "static_prior": None,
            "static_prior_note": ("静态 AHP/灾害先验分按区域或点位单独计算，"
                                  "本事件未接入，写 null 不补 0"),
            "dynamic_change": corr["score"],
            "dynamic_change_note": "变化检测 + 多源证据排序分（未校准），不是违法概率",
        },
        "compliance_status": "暂不评估（资料未取得）",
        "disposition_status": "待研判",
        "priority": corr["priority"],
        "legacy_priority": None,
        "lifecycle": "待研判",
        "area_ha": area_ha,
        "center_lonlat": center,
        "bbox": props.get("bbox_wgs84") or _bbox_of(geometry),
        "geometry": geometry,
        "geometry_analysis": props.get("geometry_utm"),
        "crs_display": "EPSG:4326",
        "crs_analysis": "EPSG:32651",
        "observed_at": observed_at,
        "window_start": window_start,
        "window_end": window_end,
        "baseline_at": baseline_at,
        "baseline_end": props.get("baseline_end") or BASELINE_END,
        "baseline_mode": props.get("baseline_mode") or "same_season_baseline_window",
        "window": props.get("window") or f"{window_start} 至 {window_end}",
        "rule_score": corr["score"],
        "score_label": "多源证据排序分（未校准）",
        "score_note": "七族证据排序分不是违法概率；缺失族按 0 计分只表示证据不足。",
        "rule": (f"GEE 候选：r_bsi={props.get('r_bsi', '—')}、z_bsi={props.get('z_bsi', '—')}、"
                 f"BSI={props.get('BSI', '—')}、有效观测 {props.get('valid_dates_count', '—')} 期"),
        "activity_note": ("Dynamic World 水体概率高且无直接结构证据，按水体/消落带波动处理；待复核。"
                          if water_observation else
                          ("Dynamic World 耕地概率高且无直接结构证据，倾向农田管理；待承包/农事记录复核。"
                           if farmland else "多源证据提示地表变化，活动性质待判；未取得许可与现场材料。")),
        "compliance_note": "未取得采矿权/采砂许可、河道管理范围与禁采期，合规状态暂不评估。",
        "time_note": "观测日期是影像成像日期，不是活动起始时间；河道逐日矩阵只看观测有无。",
        "quality": {
            "resolution_m": 10,
            "swir_m": 20,
            "valid_ratio": valid_ratio,
            "valid_ratio_source": valid_ratio_source,
            "valid_ratio_status": ("ok" if valid_ratio is not None
                                   else "missing_source"),
            "valid_ratio_reason": valid_ratio_reason,
            "valid_dates_count": props.get("valid_dates_count"),
            "valid_dates_count_scope": props.get("valid_dates_count_scope"),
            "valid_ratio_denominator": props.get("valid_frac_denominator"),
            "max_gap_days": props.get("max_gap_days"),
            "cloud_pct_now": props.get("cloud_pct"),
            "registration_error_px": (hr or {}).get("registration_error_px"),
            "registration_error_m": (round(hr["registration_error_px"] * 10, 1)
                                     if (hr or {}).get("registration_error_px") is not None else None),
            "baseline_insufficient": props.get("baseline_insufficient"),
            "river_tier": river_tier or None,
            "river_rank_score": props.get("rank_score") if domain == "river" else None,
            "priority_basis": corr.get("priority_basis")
                              or "seven_family_evidence",
        },
        "counter_evidence": [
            f"{n['id']} {n.get('note') or ''}".strip() for n in negatives
        ] + ["缺失族按 0 计分，只表示没有该族证据，不等于确认不存在"],
        "missing": corr.get("missing_notes") or corr.get("missing") or [],
        "recommended_actions": result["next_checks"],
        "permits": [],
        "source": " + ".join(platforms) + " 多源融合",
        "images": images_payload,
        "data_quality_tags": quality_tags,
        "degradation": props.get("degradation"),
        "region_id": None,
        "focus_patches": [],
        "scenario": result["scenario"],
        "evidence_factors": result["evidence_factors"],
        "corroboration": corr,
        "sensor_quality": sensor_quality,
        "evidence_chain": result["evidence_chain"],
        "factor_summary": result["factor_summary"],
        "next_checks": result["next_checks"],
        "evidence_priority": corr["priority"],
        "evidence_tier": corr["evidence_tier"],
        "evidence_score": corr["score"],
        "rank_score_continuous": corr.get("rank_score_continuous"),
        "evidence_coverage": corr.get("evidence_coverage"),
        "coverage_label": corr.get("coverage_label"),
        "evidence_family_sources": family_sources,
        "data_platforms": platforms,
        "source_type": "yantai_multisource",
        "hr_review": ({
            "sensor": hr.get("sensor"),
            "sensor_gsd_m": hr.get("sensor_gsd_m"),
            "capture_date": hr.get("capture_date"),
            "capture_date_before": hr.get("capture_date_before"),
            "capture_date_after": (hr.get("capture_date_after")
                                   or hr.get("capture_date")),
            "patches": hr_patch_urls,
            "registration_error_px": hr.get("registration_error_px"),
            "pre_annotations": hr.get("pre_annotations"),
            "label": hr.get("label"),
            "reason_code": hr.get("reason_code"),
            "note": "高分目视复核，不是现场核查；图角保留传感器/分辨率/日期。",
        } if hr else None),
        "hr_preview": ({
            "sensor": hr_preview.get("sensor"),
            "sensor_gsd_m": hr_preview.get("sensor_gsd_m"),
            "capture_date_before": hr_preview.get("capture_date_before"),
            "capture_date_after": (hr_preview.get("capture_date")
                                   or hr_preview.get("capture_date_after")),
            "patches": preview_urls,
            "registration_error_px": hr_preview.get("registration_error_px"),
            "pre_annotations": hr_preview.get("pre_annotations"),
            "status": hr_preview.get("status"),
            "run_id": hr_preview.get("run_id"),
            "f07_allowed": hr_preview.get("f07_allowed"),
            "note": "待复核预览：只展示切片与预标注，不写入证据因子、不改变排序分。",
        } if (hr_preview and not hr) else None),
        "insar": (insar if insar else None),
        "dynamic_world": ({
            "crops_p50": props.get("dw_crops_p50"),
            "crops_max": props.get("dw_crops_max"),
            "recovery": props.get("dw_recovery"),
            "water_p50": props.get("dw_water_p50"),
            "water_max": props.get("dw_water_max"),
            "base_water_p50": props.get("dw_base_water_p50"),
            "flooded_veg_p50": props.get("dw_flooded_veg_p50"),
            "note": "Dynamic World 只做 N01/N02/N06 软降权或水体观察，不硬删除。",
        } if (props.get("dw_crops_p50") is not None
              or props.get("dw_crops_max") is not None
              or props.get("dw_water_p50") is not None) else None),
        "semantic_layer": ({
            "ae_cosine_dist": props.get("ae_cosine_dist"),
            "ae_mine_similarity": props.get("ae_mine_similarity"),
            "ae_farmland_similarity": props.get("ae_farmland_similarity"),
            "note": "AlphaEarth 年度嵌入只作辅助排序与难负样本压制，不单独构成证据。",
        } if props.get("ae_cosine_dist") is not None else None),
        "terrain": ({
            "slope_deg": props.get("slope_deg"),
            "tpi": props.get("tpi"),
            "roughness": props.get("roughness"),
            "note": "DEM 坡度/TPI 只用于分离平原条田与丘陵采坑。",
        } if props.get("slope_deg") is not None else None),
        "layer_context": _layer_context(props, layers),
        "environment": env,
        "multisource_inputs": platform_runs,
    }
    if hr_patch_urls.get("before_hr.png"):
        event["images"].update({
            "before": "/api/yantai/asset/gscloud/" + event_id + "/before_hr.png",
            "after": "/api/yantai/asset/gscloud/" + event_id + "/after_hr.png",
            "side_by_side": "/api/yantai/asset/gscloud/" + event_id + "/side_by_side.png",
        })
    elif preview_urls.get("before_hr.png"):
        event["images"].update({
            "before": preview_urls["before_hr.png"],
            "after": preview_urls.get("after_hr.png"),
            "side_by_side": preview_urls.get("side_by_side"),
            "highres_preview": True,
        })
    evidence_input = {
        "scenario": scenario,
        "factors": factors,
        "negatives": negatives,
        "quality": quality,
        "next_checks": result["next_checks"],
    }
    return event, evidence_input


def _attach_geometry(feature: dict) -> dict:
    """候选可能是 EPSG:32651；转成 WGS84 展示几何，面积保持 32651。"""
    props = dict(feature.get("properties") or {})
    geometry = feature.get("geometry")
    if geometry and _looks_projected(geometry):
        geometry = multisource.transform_geometry(geometry, "EPSG:32651", "EPSG:4326")
        props["geometry_utm"] = feature.get("geometry")
    props["geometry_wgs84"] = geometry
    props.setdefault("platform", "gee")
    return props


def _bbox_of(geometry: dict | None) -> list[float] | None:
    if not geometry:
        return None
    try:
        from shapely.geometry import shape

        minx, miny, maxx, maxy = shape(geometry).bounds
        return [round(minx, 6), round(miny, 6), round(maxx, 6), round(maxy, 6)]
    except Exception:
        return None


def _should_sync(event: dict) -> bool:
    """入队门槛：质量门拦截的不入；Q 级只保留重要河道段。"""
    corr = event.get("corroboration") or {}
    if corr.get("quality_gate"):
        return False
    if event.get("priority") == "Q":
        return event.get("domain") == "river"
    return True


def _looks_projected(geometry: dict) -> bool:
    coords = geometry.get("coordinates")
    while isinstance(coords, (list, tuple)) and coords and isinstance(coords[0], (list, tuple)):
        coords = coords[0]
    return isinstance(coords, (list, tuple)) and len(coords) >= 2 and abs(float(coords[0])) > 180


def _resolve_inputs(*, layers: dict | None, gee_dir: Path | None,
                    cdse_dir: Path | None, gscloud_dir: Path | None) -> dict:
    """槽位激活版本优先；没有槽位时回退平台最新运行目录。"""
    layers = layers or {}
    viirs_source = _layer_payload(layers, "L6_history_night", "viirs_f09.json")
    if viirs_source:
        viirs = {k: v for k, v in layer_features.items_index(viirs_source).items()
                 if v.get("valid", True)}
        viirs_origin = "L6_history_night"
    else:
        viirs = _viirs_by_event(gee_dir / "viirs_f09.json") if gee_dir else {}
        viirs_origin = str(gee_dir) if gee_dir else None

    insar_source = _layer_payload(layers, "L4_sar_insar", "insar_f10.json")
    cdse_insar = _insar_items(cdse_dir / "insar_f10.json") if cdse_dir else {}
    if cdse_insar:
        # 三平台融合以 CDSE 平台运行目录为 F10 权威来源；L4 槽位可能停留在旧批次。
        insar = cdse_insar
        insar_origin = str(cdse_dir)
    elif insar_source:
        insar = layer_features.items_index(insar_source)
        insar_origin = "L4_sar_insar"
    else:
        insar = {}
        insar_origin = None

    hr_layers = layers.get("L7_highres_verify")
    if hr_layers:
        hr_payload = _layer_payload(layers, "L7_highres_verify", "hr_factors.json")
        if hr_payload.get("status") == "reviewed":
            hr = layer_features.items_index(hr_payload)
            patches_dir = Path(hr_layers["dir"]) / "patches"
            for event_id, item in hr.items():
                meta = multisource.read_json(patches_dir / event_id / "meta.json", {})
                patches = _normalized_patches(meta)
                if patches:
                    item["patches"] = patches
                    reg = next(
                        (p.get("registration_error_px") for p in patches.values()
                         if isinstance(p, dict)
                         and p.get("registration_error_px") is not None), None)
                    item["registration_error_px"] = (
                        reg if reg is not None
                        else (meta.get("registration") or {}).get("error_px"))
                before_date, after_date = _patch_dates(meta)
                item["capture_date_before"] = item.get("capture_date_before") or before_date
                item["capture_date_after"] = (item.get("capture_date_after")
                                              or after_date or item.get("capture_date"))
            hr_origin = "L7_highres_verify"
        else:
            hr = {}
            hr_origin = None
    else:
        hr = _hr_items(gscloud_dir / "hr_factors.json") if gscloud_dir else {}
        hr_origin = str(gscloud_dir) if gscloud_dir else None
    preview = _hr_preview(gscloud_dir)
    return {
        "viirs": viirs, "insar": insar, "hr": hr, "preview": preview,
        "origins": {"viirs": viirs_origin, "insar": insar_origin, "hr": hr_origin},
    }


def _hr_preview(gscloud_dir: Path | None) -> dict[str, dict]:
    """待复核批次只挂预览，不写入任何证据因子、不改排序分。"""
    from mining_watch import highres_state

    if not gscloud_dir or not (Path(gscloud_dir) / highres_state.STATE_FILE).is_file():
        # latest_run 只认 accepted；awaiting_review 批次要按 review_state 单独找。
        candidates = sorted(
            Path(GSCLOUD_BASE).glob(f"*/{highres_state.STATE_FILE}"),
            key=lambda p: p.stat().st_mtime, reverse=True)
        if not candidates:
            return {}
        gscloud_dir = candidates[0].parent
    state = highres_state.read(gscloud_dir)
    out: dict[str, dict] = {}
    for event_id, record in (state.get("items") or {}).items():
        if str(record.get("status")) not in ("awaiting_review", "review_draft",
                                             "reviewed"):
            continue
        meta = multisource.read_json(gscloud_dir / "patches" / event_id / "meta.json", {})
        after = (meta.get("patches") or {}).get("after") or {}
        before = (meta.get("patches") or {}).get("before") or {}
        out[event_id] = {
            "sensor": after.get("sensor") or record.get("sensor"),
            "sensor_gsd_m": after.get("sensor_gsd_m") or record.get("sensor_gsd_m"),
            "capture_date": after.get("capture_date") or record.get("capture_date"),
            "capture_date_before": (before.get("capture_date")
                                    or record.get("capture_date_before")),
            "patches": _normalized_patches(meta),
            "registration_error_px": (meta.get("registration") or {}).get("error_px"),
            "pre_annotations": meta.get("pre_annotations"),
            "status": record.get("status"),
            "run_id": gscloud_dir.name,
            "f07_allowed": bool(meta.get("f07_allowed")),
            "note": "待复核预览，不参与评分；提交 L7 后才进入证据融合。",
        }
    return out


def fuse_candidates(land: list[dict], river: list[dict], *, as_of: str,
                    layers: dict | None = None, gee_dir: Path | None = None,
                    cdse_dir: Path | None = None,
                    gscloud_dir: Path | None = None,
                    observations: list[dict] | None = None
                    ) -> tuple[list[dict], dict, dict]:
    """候选 → 七族证据事件；供 CLI、NRT 与槽位流水线共用。"""
    config = evidence_mod.load_config()
    if observations is None and layers:
        # 槽位调用未显式传观测时，从激活的 L1 读河道逐景观测，
        # 让河道事件能挂真实 scene_id；日期按 scene_id 回写。
        l1 = layers.get("L1_optical_change")
        if l1:
            directory = Path(l1.get("directory") or l1.get("dir") or "")
            payload = multisource.read_json(directory / "river_observations.json", {})
            observations = multisource.normalize_river_observation(
                payload).get("segments") or []
    scene_index = _scene_index(observations)
    inputs = _resolve_inputs(layers=layers, gee_dir=gee_dir, cdse_dir=cdse_dir,
                             gscloud_dir=gscloud_dir)
    from mining_watch import quality_gates

    events = []
    evidence_map = {}
    gate_rejected: list[dict] = []
    seen_ids: set[str] = set()
    duplicate_ids: list[str] = []
    for feature in land + river:
        props = _attach_geometry(feature)
        event_id = props.get("id")
        if not event_id:
            continue
        healthy, reasons = quality_gates.feature_health(props)
        if not healthy:
            gate_rejected.append({"id": event_id, "reasons": reasons})
            continue
        if event_id in seen_ids:
            duplicate_ids.append(str(event_id))
            continue
        seen_ids.add(str(event_id))
        if not props.get("observed_at"):
            props["observed_at"] = as_of
        observed = str(props.get("observed_at") or "")[:10]
        if observed and observed > str(as_of)[:10]:
            raise ValueError(
                f"候选 {event_id} observed_at={observed} 晚于 as_of={as_of}，"
                "禁止未来日期流入发布包")
        event, evidence_input = _event_from_candidate(
            props,
            insar=inputs["insar"].get(event_id),
            viirs=inputs["viirs"].get(event_id),
            hr=inputs["hr"].get(event_id),
            platform_runs={
                "gee": gee_dir.name if gee_dir else None,
                "cdse": cdse_dir.name if cdse_dir else None,
                "gscloud": gscloud_dir.name if gscloud_dir else None,
                "layers": (layer_features.layer_inventory(layers) if layers else None),
            },
            as_of=as_of,
            config=config,
            layers=layers,
            scene_index=scene_index,
            hr_preview=inputs.get("preview", {}).get(str(event_id)),
        )
        events.append(event)
        evidence_map[event_id] = evidence_input
    inputs["quality_gate"] = {
        "input": len(land) + len(river),
        "kept": len(events),
        "rejected": len(gate_rejected),
        "duplicate_ids": duplicate_ids[:50],
        "rejected_sample": gate_rejected[:50],
    }
    return events, evidence_map, inputs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="三平台多源证据融合")
    parser.add_argument("--run-id", default=f"multisource-{date.today():%Y%m%d}")
    parser.add_argument("--as-of", default=date.today().isoformat())
    parser.add_argument("--gee-run", default=None)
    parser.add_argument("--cdse-run", default=None)
    parser.add_argument("--gscloud-run", default=None)
    parser.add_argument("--candidates", type=Path,
                        help="离线测试用：直接指定候选 GeoJSON，跳过 GEE 运行目录")
    parser.add_argument("--sync-db", action="store_true")
    args = parser.parse_args(argv)

    platforms = _load_platform()
    gee_dir = GEE_BASE / args.gee_run if args.gee_run else platforms["gee"]
    cdse_dir = CDSE_BASE / args.cdse_run if args.cdse_run else platforms["cdse"]
    gscloud_dir = GSCLOUD_BASE / args.gscloud_run if args.gscloud_run else platforms["gscloud"]

    if args.candidates:
        land = _features(args.candidates)
        river = []
        gee_dir = args.candidates.parent
    else:
        if not gee_dir:
            print("没有已验收的 GEE 运行；先执行 GEE 导出/导入，或指定 --candidates",
                  file=sys.stderr)
            return 2
        land = _features(gee_dir / "candidates_land.geojson")
        river = _features(gee_dir / "candidates_river.geojson")
    active_layers = layer_features.active_layers()
    observations = _features_observations(gee_dir)
    events, evidence_map, layer_inputs = fuse_candidates(
        land, river, as_of=args.as_of, layers=active_layers,
        gee_dir=gee_dir, cdse_dir=cdse_dir, gscloud_dir=gscloud_dir,
        observations=observations,
    )
    viirs, insar, hr = layer_inputs["viirs"], layer_inputs["insar"], layer_inputs["hr"]

    data_gaps = {}
    if not hr:
        data_gaps["highres"] = {
            "status": "unavailable_2025_2026",
            "detail": ("gscloud 烟台无 dataexists=1 的 GF 景；sasclouds 14 景申请待平台审核；"
                       "CRESDA 需实名与单位书面许可"),
            "affected_factors": ["F02", "F04", "F05", "F06", "F07"],
            "policy": "缺失写 null，不补 0；高分未复核前不宣称台阶/硐口/机械证据。",
        }
    if not viirs:
        data_gaps["viirs_f09"] = {
            "status": "unavailable",
            "detail": "GEE VIIRS 未导出；不补 0，T 族按缺测。",
        }
    if not river:
        data_gaps["river_candidates"] = {
            "status": "unavailable",
            "detail": ("GEE 河道候选为空；河道观测矩阵仍可用，逐峰/浑浊度不生成候选。"),
        }

    manifest = {
        "version": "2.0",
        "as_of": args.as_of,
        "run_id": args.run_id,
        "status": "accepted",
        "platform": "multisource",
        "degraded_modes": sorted(data_gaps),
        "data_gaps": data_gaps,
        "crs": {"display": "EPSG:4326", "analysis": "EPSG:32651"},
        "scale_offset": {
            "note": "各平台口径独立记录；本层不重新换算反射率",
            "gee": "DN * 0.0001",
            "cdse": "PB>=04.00 → (DN-1000)/10000",
        },
        "model_version": "yantai-evidence-v2-multisource",
        "product": "multisource_gee_cdse_gscloud",
        "inputs": {
            "gee": str(gee_dir) if gee_dir else None,
            "cdse": str(cdse_dir) if cdse_dir else None,
            "gscloud": str(gscloud_dir) if gscloud_dir else None,
            "layers": layer_features.layer_inventory(active_layers),
            "layer_origins": layer_inputs["origins"],
            "viirs_items": len(viirs),
            "insar_items": len(insar),
            "hr_items": len(hr),
        },
        "counts": {
            "events": len(events),
            "quality_gate": layer_inputs.get("quality_gate"),
            "tiers": {tier: sum(1 for e in events if e.get("evidence_tier") == tier)
                      for tier in ("A", "B", "C", "D")},
            "priorities": {p: sum(1 for e in events if e.get("priority") == p)
                           for p in ("P1", "P2", "P3", "Q")},
            "synced": sum(1 for e in events if _should_sync(e)),
            "sync_note": "质量门拦截不入队；Q 级只保留重要河道段。",
        },
        "limitations": [
            "融合分是同情景排序分，不是违法概率，不自动改写业务优先级。",
            "10–20 m 光学与 0.8 m 高分、InSAR 相干覆盖必须分开陈述，不能混为一谈。",
            "未取得许可/边界/现场材料时，compliance_status 保持暂不评估。",
            "缺失值写 null，不补 0；N01/N02 只软降权，不硬删除。",
        ],
        "generated_at": multisource.now_iso(),
    }
    payload = {
        **manifest,
        "events": evidence_map,
        "display": events,
    }
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    multisource.write_json(EVIDENCE_DIR / "events_multisource.json", payload)
    run_dir = MULTI_BASE / args.run_id
    multisource.write_json(run_dir / "events_display.json", {
        "run_id": args.run_id, "as_of": args.as_of, "items": events,
    })
    multisource.write_json(run_dir / "manifest.json", manifest)
    multisource.register_run(MULTI_BASE, {
        "run_id": args.run_id, "platform": "multisource", "status": "accepted",
        "as_of": args.as_of, "counts": manifest["counts"], "directory": str(run_dir),
    })

    if args.sync_db:
        from app import warning_store
        synced = [event for event in events if _should_sync(event)]
        warning_store.sync_events(
            synced,
            run_id=args.run_id,
            product="multisource_gee_cdse_gscloud",
            model_version="yantai-evidence-v2-multisource",
            source_as_of=args.as_of,
            region="烟台多源融合",
            input_manifest={
                **manifest["inputs"],
                "run_id": args.run_id,
                "synced_event_ids": [event["id"] for event in synced],
                "sync_rule": "quality_gate 拦截不入队；Q 级只保留河道段",
            },
        )
        print(f"已写入 warning_runs/warning_events：{args.run_id}（{len(synced)} 条入队）")
        stale = warning_store.supersede_stale_events(args.run_id)
        print(f"旧批次未研判事件已归档：{stale['superseded']} 条"
              f"（保留人工研判 {stale['skipped_reviewed']} 条）")

    print(f"写入 {EVIDENCE_DIR / 'events_multisource.json'}")
    print(f"  事件 {len(events)} 个，等级 {manifest['counts']['tiers']}，"
          f"优先级 {manifest['counts']['priorities']}")
    return 0


def main_with_args(argv: list[str]) -> int:
    return main(argv)


if __name__ == "__main__":
    raise SystemExit(main())