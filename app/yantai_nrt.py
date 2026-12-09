"""烟台准实时增量分析编排。

流程：
  watch.check() 发现新景
    → 对每个 AOI 取当期景 + 上年同季基线景
    → BSI/NDVI/MNDWI 变化检测（mining_watch.anomalies）
    → 七族证据评分（mining_watch.evidence）
    → yantai_release.publish() 生成不可变版本并原子切换 LATEST

不依赖 Web 进程；`scripts/yantai_nrt_daemon.py` 与 `/api/yantai/releases/check`
都调用本模块。所有失败都返回结构化状态，不静默补 0 或伪造候选。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import threading
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np

from app import config, yantai_layers, yantai_release, yantai_watch
from mining_watch import anomalies, evidence as evidence_mod, fetch, indices, landcover as landcover_mod
from mining_watch import multisource
from mining_watch.settings import load_config

MULTI_BASE = config.DATA / "yantai_multisource"
GEE_INBOX = config.DATA / "yantai_gee" / "inbox"
GSCLOUD_INBOX = config.DATA / "yantai_gscloud" / "inbox"
HARMONIC_DIR = config.DATA / "yantai_harmonic"
# S1 新景观测台账：只登记观测与待 InSAR 队列，不触碰 LATEST。
OBSERVATION_LEDGER = config.DATA / "yantai_nrt" / "observations.jsonl"
# 评测可指定独立 CUSUM 状态目录，避免并行日期/生产状态互相污染。
CUSUM_STATE_DIR = Path(os.environ.get("POLICE_YANTAI_CUSUM_STATE_DIR")
                       or HARMONIC_DIR / "state")

_JOBS: dict[str, dict] = {}
_JOB_LOCK = threading.Lock()
_ACTIVE: str | None = None
_TRANSPORT_READY = False


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _run_id(trigger: str) -> str:
    return f"yt-nrt-{_now().astimezone():%Y%m%d-%H%M%S}-{trigger}"


def is_running() -> bool:
    with _JOB_LOCK:
        return _ACTIVE is not None


def job(job_id: str) -> dict | None:
    with _JOB_LOCK:
        item = _JOBS.get(job_id)
        return dict(item) if item else None


def start_async(mode: str = "cdse") -> dict | None:
    """后台启动一次检查；已有任务时返回 None（API 转 409）。"""
    global _ACTIVE
    with _JOB_LOCK:
        if _ACTIVE is not None:
            return None
        job_id = "NRTJOB-" + uuid.uuid4().hex[:10].upper()
        _ACTIVE = job_id
        _JOBS[job_id] = {"job_id": job_id, "mode": mode, "status": "running",
                         "started_at": _now().isoformat(timespec="seconds")}

    def _run():
        global _ACTIVE
        try:
            result = run_once(mode)
            status = "succeeded" if result.get("ok") else "failed"
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error": str(exc), "trace": traceback.format_exc()[-1200:]}
            status = "failed"
        finally:
            with _JOB_LOCK:
                _ACTIVE = None
        with _JOB_LOCK:
            item = _JOBS.get(job_id)
            if item:
                item.update({"status": status, "finished_at": _now().isoformat(timespec="seconds"),
                             "result": result})

    threading.Thread(target=_run, name="yantai-nrt", daemon=True).start()
    return job(job_id)


# ------------------------------------------------------------------ 取数与检测
def _prefer_public_assets(items: list[dict], bbox: list[float],
                          date_from: str, date_to: str,
                          max_cloud: float) -> list[dict]:
    """CDSE STAC 返回 s3://eodata 资产；无 S3 密钥时用同景 Earth Search COG 替换像素入口。

    目录仍来自 CDSE（用于 S1 枚举与新景发现），只是像元读取走公共 HTTPS COG。
    """
    if not items:
        return items
    has_s3 = any(str((asset or {}).get("href") or "").startswith("s3://")
                 for item in items
                 for asset in (item.get("assets") or {}).values())
    if not has_s3:
        return items
    try:
        cfg = load_config()
        twins = fetch.search_items(
            cfg.stac_endpoint, cfg.collection, bbox,
            f"{date_from}/{date_to}", max_cloud=max_cloud, limit=60)
    except Exception:  # noqa: BLE001 - 公共镜像不可用时保留 CDSE 原始资产
        return items
    by_id = {str(item.get("id")): item for item in twins}

    def _scene_key(item: dict) -> tuple[str, str]:
        props = item.get("properties") or {}
        day = str(props.get("datetime") or "")[:10]
        tile = str(props.get("s2:mgrs_tile") or "").upper().lstrip("T")
        if not tile:
            text = str(item.get("id") or "")
            match = re.search(r"(?:^|[_-])T?(\d{2}[A-Z]{3})(?:[_-]|$)", text)
            tile = match.group(1) if match else ""
        return day, tile

    by_key: dict[tuple[str, str], dict] = {}
    for twin in twins:
        key = _scene_key(twin)
        current = by_key.get(key)
        if current is None:
            by_key[key] = twin
            continue
        cloud_new = float((twin.get("properties") or {}).get("eo:cloud_cover") or 100)
        cloud_old = float((current.get("properties") or {}).get("eo:cloud_cover") or 100)
        if cloud_new < cloud_old:
            by_key[key] = twin

    for item in items:
        twin = by_id.get(str(item.get("id"))) or by_key.get(_scene_key(item))
        if not twin:
            continue
        item["assets"] = {**(item.get("assets") or {}),
                          **(twin.get("assets") or {})}
        props = item.setdefault("properties", {})
        twin_props = twin.get("properties") or {}
        # 像素入口换成 Earth Search 后，反射率口径必须跟着 twin 走；否则
        # CDSE 的 BOA offset 会叠加到已扣过 offset 的 COG 上，反射率整体负偏。
        for key in ("_scale_mode", "_boa_add_offset", "_reflectance_scale",
                    "_scale_source", "_scale_verified", "_processing_baseline",
                    "s2:processing_baseline", "earthsearch:boa_offset_applied"):
            if key in twin_props:
                props[key] = twin_props[key]
        props["_pixel_source"] = "earth-search"
    return items


def _search_items(bbox: list[float], date_from: str, date_to: str,
                  max_cloud: float = 40.0) -> tuple[list[dict], str, list[str]]:
    """CDSE 优先，失败回退 Earth Search；返回 items/source/errors。"""
    errors: list[str] = []
    try:
        from mining_watch.cdse_fetch import CDSEFetcher
        fetcher = CDSEFetcher()
        if fetcher.client_id and fetcher.client_secret:
            items = fetcher.search(bbox, f"{date_from}/{date_to}", max_cloud=max_cloud)
            items = _prefer_public_assets(items, bbox, date_from, date_to, max_cloud)
            if items:
                return items, "cdse", errors
            errors.append("CDSE 无可用景（常见于 2024 及更早基线），回退 Earth Search")
        errors.append("未配置 CDSE 凭据，使用 Earth Search")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"CDSE 检索失败：{exc}")
    cfg = load_config()
    items = fetch.search_items(
        cfg.stac_endpoint, cfg.collection, bbox,
        f"{date_from}/{date_to}", max_cloud=max_cloud, limit=60,
    )
    return items, "earth-search", errors


def _read_stack_resilient(pick: list[dict], bbox: list[float], **kwargs):
    """多景读取失败时退到单景重试，避免一景坏片让整个 AOI 归零。"""
    if not pick:
        raise RuntimeError("无可用影像")
    try:
        return fetch.read_stack(pick, bbox, **kwargs), pick
    except Exception:
        if len(pick) <= 1:
            raise
        one = pick[:1]
        return fetch.read_stack(one, bbox, **kwargs), one


def _composite(stack: dict) -> dict:
    bands = stack["bands"]
    valid = indices.valid_mask(bands["scl"], channel="land")
    merged = {key: anomalies.nanmedian(value, valid)
              for key, value in bands.items() if key != "scl"}
    # 分类码求中值会得到 5.5 这类非法值；逐像元取最新有效景的整数类别。
    merged["scl"] = _composite_scl(bands["scl"], valid)
    result = indices.compute_all(merged, channel="land")
    result["valid"] = np.any(valid, axis=0)
    _mask_invalid_indices(result)
    return result


def _mask_invalid_indices(result: dict) -> None:
    """无效像元上的指数一律置 NaN，避免暗区/水体残值参与差分会爆炸。"""
    valid = np.asarray(result["valid"], dtype=bool)
    for key, value in result.items():
        if key in ("valid", "scl"):
            continue
        arr = np.asarray(value)
        if arr.ndim == valid.ndim:
            result[key] = np.where(valid, arr, np.nan).astype("float32")


def _composite_scl(scl: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """离散 SCL 合成：逐像元取最新有效景的整数类别码，无效像元置 0。

    严禁对分类码求中值/插值，否则 SCL=5 与 SCL=6 会变成 5.5。
    """
    scl = np.asarray(scl)
    valid = np.asarray(valid, dtype=bool)
    if scl.ndim == 2:
        scl = scl[None, ...]
        valid = valid[None, ...]
    out = np.zeros(scl.shape[1:], dtype=np.int16)
    has_value = valid.any(axis=0)
    if not has_value.any():
        return out
    latest = valid.shape[0] - 1 - np.argmax(valid[::-1], axis=0)
    chosen = np.take_along_axis(scl, latest[None, ...], axis=0)[0]
    out[has_value] = np.rint(chosen[has_value]).astype(np.int16)
    return out


def _composite_bands(stack: dict, channel: str = "land") -> tuple[dict, dict]:
    """返回 (多波段中值合成, 指数) —— 河道模型需要原始波段与指数两套。"""
    bands = stack["bands"]
    valid = indices.valid_mask(bands["scl"], channel=channel)
    bands = indices.sanitize_reflectance(bands, valid)
    merged = {key: anomalies.nanmedian(value, valid)
              for key, value in bands.items() if key != "scl"}
    merged["scl"] = _composite_scl(bands["scl"], valid)
    idx = indices.compute_all(merged, channel=channel)
    idx["valid"] = np.any(valid, axis=0)
    _mask_invalid_indices(idx)
    return merged, idx


def _river_line_items() -> list[dict]:
    """加载静态河段中心线；rivers_static.json 优先于历史 rivers.json。"""
    items: list[dict] = []
    for path, origin in ((config.DATA / "yantai_rs" / "rivers_static.json", "static"),
                         (config.DATA / "yantai_rs" / "rivers.json", "legacy")):
        data = multisource.read_json(path, {})
        for item in data.get("items") or []:
            coords = item.get("coords") or []
            lonlat = [[float(c[1]), float(c[0])] for c in coords if len(c) >= 2]
            if len(lonlat) < 2:
                continue
            name = str(item.get("name") or item.get("id") or "")
            items.append({"id": str(item.get("id") or name), "name": name,
                          "line_lonlat": lonlat,
                          "aois": [str(x) for x in (item.get("aois") or [])],
                          "source": str(item.get("source") or origin)})
    return items


def _river_line_for_aoi(aoi) -> dict | None:
    """按 AOI 短码/河名/外包框重叠选择静态河段中心线。"""
    bbox = list(aoi.bbox)
    best: tuple[float, dict] | None = None
    for item in _river_line_items():
        if aoi.key in item["aois"]:
            return item
        name = item["name"]
        if name and (name in aoi.name or name in aoi.key):
            return item
        xs = [point[0] for point in item["line_lonlat"]]
        ys = [point[1] for point in item["line_lonlat"]]
        if max(xs) < bbox[0] or min(xs) > bbox[2]:
            continue
        if max(ys) < bbox[1] or min(ys) > bbox[3]:
            continue
        overlap = (min(max(xs), bbox[2]) - max(min(xs), bbox[0])) * \
                  (min(max(ys), bbox[3]) - max(min(ys), bbox[1]))
        if overlap > 0 and (best is None or overlap > best[0]):
            best = (overlap, item)
    return best[1] if best else None


def _corridor_for_aoi(aoi, shape: tuple[int, int], transform, crs) -> tuple:
    """按静态河段中心线 300 m 缓冲生成走廊。

    走廊缺失/有效像元不足时返回全 False 掩膜并显式标记
    ``gap_no_corridor``；禁止回退到 AOI 外接矩形（``aoi_bbox``）。
    """
    line = _river_line_for_aoi(aoi)
    if line:
        try:
            from scripts.run_river_pipeline import _corridor_mask, _utm_geometry

            _, corridor = _utm_geometry(line["line_lonlat"], 300.0)
            mask = _corridor_mask(shape, transform, corridor)
            if int(mask.sum()) >= 100:
                return mask, "river_line", line
        except Exception as exc:  # noqa: BLE001 - 几何失败按观测缺口处理
            line = {**line, "error": str(exc)}
    return np.zeros(shape, dtype=bool), "gap_no_corridor", line


def harmonic_gate_status() -> dict:
    """Stage 2 门禁状态：与 `get_model_gate_status` 共用同一扫描口径。

    NRT 侧不再单独猜目录；直接复用 agent_tools 的递归发现逻辑，避免
    “工具说 not_run、磁盘有实验目录”的两套结论（方案2 第 3 步）。
    """
    from app import agent_tools

    return agent_tools._harmonic_gate_status()


def _harmonic_packs(aoi_key: str) -> dict:
    """加载预拟合 BSI/NDVI 谐波参数包；缺任一指数则返回空。"""
    if os.environ.get("POLICE_YANTAI_DISABLE_HARMONIC") == "1":
        return {}
    from mining_watch import harmonic_baseline

    packs = {}
    harmonic_dir = config.DATA / "yantai_harmonic"
    for index in ("bsi", "ndvi"):
        path = harmonic_dir / f"harmonic_baseline_{aoi_key}_{index}.tif"
        if not path.is_file():
            return {}
        try:
            packs[index] = harmonic_baseline.read_parameter_pack(path)
        except Exception:
            return {}
    return packs


def _full_river_run_covers(day: str) -> str | None:
    """当天已有双源完整河道运行时不重复跑单光学 NRT 河道模型。"""
    base = config.DATA / "yantai_river"
    for record in reversed(multisource.list_runs(base)):
        if record.get("status") != "accepted":
            continue
        if str(record.get("as_of") or "")[:10] != day:
            continue
        directory = Path(str(record.get("directory") or base / str(record.get("run_id"))))
        manifest = multisource.read_json(directory / "manifest.json", {})
        for item in (manifest.get("water_balance") or {}).values():
            mode = (item.get("stats") or {}).get("source_mode") or item.get("source_mode")
            if mode == "dual_s1_s2":
                return str(record.get("run_id"))
    return None


def _river_gap_summary(aoi, obs: dict, line: dict | None = None,
                       corridor_source: str = "gap") -> dict:
    """河道缺口也写摘要，供 /api/river/* 与测试读取，不再静默不落盘。"""
    return {
        "segment_id": aoi.key,
        "segment_name": aoi.name,
        "river_id": (line or {}).get("id"),
        "features": [],
        "observation": obs,
        "water_balance": {},
        "gating": {},
        "summary": {"sand": 0, "encroach": 0, "water_anomaly": 0},
        "quality": {},
        "corridor_source": corridor_source,
    }


def _analyze_river_aoi(aoi, day, baseline_day, target_stack, target_pick, source,
                       valid_ratio, cloud, target_date: str,
                       nrt_cloud_max: float, baseline_from: str,
                       baseline_to: str):
    """河道 AOI：双源水体平衡 + 三目标轻量重算，替代陆地 BSI 检测。"""
    diag: dict[str, Any] = {
        "aoi": aoi.key,
        "target_date": target_date,
        "channel": "river",
        "source": source,
        "target_scene_ids": [it.get("id") for it in target_pick],
    }
    obs = {
        "aoi": aoi.key,
        "aoi_name": aoi.name,
        "target_date": target_date,
        "target_scenes": [it.get("id") for it in target_pick],
        "baseline_scenes": [],
        "valid_ratio": None if valid_ratio is None else round(valid_ratio, 4),
        "cloud_cover": round(cloud, 2),
        "status": ("valid" if (valid_ratio or 0) >= 0.80 else "degraded"),
        "baseline_insufficient": None,
        "source": source,
        "channel": "river",
        "delegated": "river_pipeline",
    }
    try:
        from mining_watch import environment_gates

        env = environment_gates.gates(aoi.key, target_date)
        obs["environment"] = env
        diag["environment"] = env
    except Exception as exc:  # noqa: BLE001
        obs["environment_error"] = str(exc)
        env = {}

    full_run = _full_river_run_covers(target_date)
    if full_run:
        obs["delegated"] = "river_pipeline_full"
        diag.update({"status": "delegated_full", "full_run_id": full_run,
                     "note": "已有双源完整河道运行，NRT 不重复出候选"})
        return [], [obs], [], diag, _river_gap_summary(aoi, obs, corridor_source="delegated_full")

    try:
        baseline_items, _, _ = _search_items(bbox=list(aoi.bbox),
                                             date_from=baseline_from,
                                             date_to=baseline_to,
                                             max_cloud=nrt_cloud_max)
    except Exception as exc:  # noqa: BLE001
        baseline_items = []
        diag["baseline_error"] = str(exc)
    baseline_pick = (fetch.pick_scenes(
        baseline_items, 2, reference=target_pick[0] if target_pick else None,
        bbox=list(aoi.bbox))
        if baseline_items else [])
    obs["baseline_scenes"] = [it.get("id") for it in baseline_pick]
    if not baseline_pick:
        obs["baseline_insufficient"] = True
        diag.update({"status": "degraded", "error": "河道上年同季基线缺失"})
        return [], [obs], [], diag, _river_gap_summary(
            aoi, obs, corridor_source="baseline_missing")

    try:
        grid = (target_stack["crs"], target_stack["transform"],
                target_stack["shape"][0], target_stack["shape"][1])
        baseline_stack, baseline_pick = _read_stack_resilient(
            baseline_pick, list(aoi.bbox), resolution=20, grid=grid, workers=2)
    except Exception as exc:  # noqa: BLE001
        obs["baseline_insufficient"] = True
        diag.update({"status": "degraded", "error": f"河道基线读取失败：{exc}"})
        return [], [obs], [], diag, _river_gap_summary(
            aoi, obs, corridor_source="baseline_read_failed")

    try:
        bands_post, idx_post = _composite_bands(target_stack, channel="river")
        bands_pre, idx_pre = _composite_bands(baseline_stack, channel="river")
        corridor, corridor_source, line = _corridor_for_aoi(
            aoi, idx_post["valid"].shape, target_stack["transform"],
            target_stack["crs"])
        if corridor_source != "river_line":
            obs.update({
                "status": "gap_no_corridor",
                "corridor_source": corridor_source,
                "segment_id": (line or {}).get("id") or aoi.key,
            })
            diag.update({
                "status": "gap_no_corridor",
                "channel": "river",
                "corridor_source": corridor_source,
                "candidates": 0,
                "note": "无有效静态河段走廊或走廊像元不足，显式缺口，不回退 AOI 矩形框",
            })
            summary = {
                "segment_id": aoi.key,
                "segment_name": aoi.name,
                "river_id": (line or {}).get("id"),
                "features": [],
                "observation": obs,
                "water_balance": {},
                "gating": {},
                "summary": {"sand": 0, "encroach": 0, "water_anomaly": 0},
                "quality": {},
                "corridor_source": corridor_source,
            }
            return [], [obs], [], diag, summary
        from mining_watch import river_models

        weather = env.get("river") if isinstance(env, dict) and env.get("available") else {}
        rain = (weather or {}).get("rain_7d_mm")
        wind = (weather or {}).get("wind_ms")
        baseline_dates = sorted(
            str((it.get("properties") or {}).get("datetime") or "")[:10]
            for it in baseline_pick)
        baseline_dates = [d for d in baseline_dates if len(d) == 10]
        baseline_actual = baseline_dates[-1] if baseline_dates else baseline_day.isoformat()
        obs["baseline_at"] = baseline_actual
        inputs = river_models.RiverModelInputs(
            corridor_mask=corridor,
            transform=target_stack["transform"],
            crs=str(target_stack["crs"]),
            pixel_size_m=float(abs(target_stack["transform"].a)),
            observed_at=target_date,
            baseline_at=baseline_actual,
            segment_id=str((line or {}).get("id") or aoi.key),
            scene_ids=[it.get("id") for it in target_pick],
            bands_pre={key: value for key, value in bands_pre.items() if key != "scl"},
            bands_post={key: value for key, value in bands_post.items() if key != "scl"},
            scl_pre=bands_pre.get("scl"), scl_post=bands_post.get("scl"),
            valid_pre=idx_pre.get("valid"), valid_post=idx_post.get("valid"),
            rain_7d_mm=rain, wind_ms=wind,
        )
        whitelist = river_models.load_whitelist(
            str(config.DATA / "river_whitelist"))
        result = river_models.analyze_river_models(inputs, whitelist=whitelist)
    except Exception as exc:  # noqa: BLE001
        diag.update({"status": "degraded", "error": f"河道模型失败：{exc}"})
        return [], [obs], [], diag, _river_gap_summary(
            aoi, obs, corridor_source="model_failed")

    quality = dict(result.get("quality") or {})
    if inputs.vv_post is None:
        quality.setdefault("suppressed", []).append(
            "s1_missing：无 S1 时 A2 亮靶/C4 油膜记 null，不输出该证据")
        quality["s1_missing"] = True
    obs.update({
        "status": quality.get("observation_status") or obs["status"],
        "valid_ratio": quality.get("valid_ratio", obs["valid_ratio"]),
        "source_mode": quality.get("source_mode"),
        "scale_tier": quality.get("scale_tier"),
        "corridor_source": corridor_source,
        "segment_id": (line or {}).get("id") or aoi.key,
    })
    from scripts.run_river_pipeline import _event_from_feature

    features = [feature for feature in result.get("candidates") or []
                if feature.get("geometry")]
    from mining_watch import quality_gates

    features, health_report = quality_gates.filter_features(
        features, corridor_source=corridor_source)
    if health_report.get("rejected_count"):
        diag["health_gate"] = health_report
    events = []
    for feature in features:
        props = feature.setdefault("properties", {})
        props["aoi"] = aoi.key
        props.setdefault("aoi_name", aoi.name)
        props["channel"] = "river"
        props["corridor_source"] = corridor_source
        props.setdefault("observed_at", target_date)
        props.setdefault("valid_frac", obs["valid_ratio"])
        props.setdefault("area_m2_utm32651", round(
            float(props.get("area_ha") or 0) * 10000.0, 2))
        event = _event_from_feature(feature, f"nrt-{target_date}", aoi.name)
        event["channel"] = "river"
        event["observation_status"] = event.get("observation_status") or "degraded"
        event["activity_status"] = event.get("activity_status") or "物理变化线索（待核）"
        event["compliance_status"] = (event.get("compliance_status")
                                      or "暂不评估（资料未取得）")
        event["disposition_status"] = event.get("disposition_status") or "待复核"
        river_tier = str(props.get("tier") or "三级")
        event["evidence_tier"] = {"一级": "B", "二级": "C",
                                  "三级": "D"}.get(river_tier, "D")
        # 河道 rank_score 是 0–100 连续物理排序分，直接作为细排分参与同优先级排序。
        event["rank_score_continuous"] = props.get("rank_score")
        event["evidence_score"] = props.get("rank_score")
        event["subtitle"] = (
            f"{aoi.name} · {float(props.get('area_ha') or 0):.2f} ha · "
            f"证据 {event['evidence_tier']} / {event.get('priority')}")
        events.append(event)
    summary = {
        "segment_id": aoi.key,
        "segment_name": aoi.name,
        "river_id": (line or {}).get("id"),
        "features": features,
        "observation": obs,
        "water_balance": (result.get("water_balance").stats
                          if result.get("water_balance") is not None else {}),
        "gating": result.get("gating") or {},
        "summary": result.get("summary") or {},
        "quality": quality,
        "corridor_source": corridor_source,
    }
    diag.update({
        "status": obs["status"],
        "channel": "river",
        "detector": "river_balance",
        "corridor_source": corridor_source,
        "candidates": len(features),
        "model": result.get("summary"),
    })
    return features, [obs], events, diag, summary


def _align_indices_to_pack(idx: dict, pack, stack: dict) -> dict:
    """把当期指数重采样到谐波参数包网格，避免轻微 shape 偏差静默回退。"""
    from rasterio.enums import Resampling
    from rasterio.warp import reproject

    shape = tuple(pack.shape)
    nd_keys = {"bsi", "ndvi", "ndbi", "mndwi", "ngi", "ndwi", "ndti", "boi"}
    out = {}
    for key, value in idx.items():
        arr = np.asarray(value)
        if key not in ("valid", "scl") and arr.shape == tuple(idx["valid"].shape):
            # 重采样前先做物理边界保护，负值/越界不能随双线性扩散。
            arr = np.where(np.asarray(idx["valid"], dtype=bool), arr, np.nan)
            if key in nd_keys:
                arr = np.clip(arr, -1.0, 1.0)
        if arr.shape == shape:
            out[key] = arr
            continue
        src_crs = str(stack.get("crs"))
        dst_crs = pack.crs or src_crs
        if key == "valid":
            dst = np.zeros(shape, dtype="uint8")
            reproject(source=arr.astype("uint8"), destination=dst,
                      src_transform=stack["transform"], src_crs=src_crs,
                      dst_transform=pack.transform, dst_crs=dst_crs,
                      src_nodata=0, dst_nodata=0, resampling=Resampling.nearest)
            out[key] = dst.astype(bool)
        elif key == "scl":
            dst = np.zeros(shape, dtype="float32")
            reproject(source=arr.astype("float32"), destination=dst,
                      src_transform=stack["transform"], src_crs=src_crs,
                      dst_transform=pack.transform, dst_crs=dst_crs,
                      src_nodata=0, dst_nodata=0, resampling=Resampling.nearest)
            out[key] = dst
        else:
            dst = np.full(shape, np.nan, dtype="float32")
            reproject(source=arr.astype("float32"), destination=dst,
                      src_transform=stack["transform"], src_crs=src_crs,
                      dst_transform=pack.transform, dst_crs=dst_crs,
                      src_nodata=np.nan, dst_nodata=np.nan,
                      resampling=Resampling.bilinear)
            out[key] = dst
    return out


def _harmonic_settings(cfg) -> dict:
    """谐波/在线残差参数（config_yantai.yaml → harmonic），带安全默认值。"""
    raw = dict(getattr(cfg, "harmonic", None) or {})
    strong = raw.get("strong_z", 8.0)
    try:
        strong_z = float(strong) if strong not in (None, "", "none", "None") else None
    except (TypeError, ValueError):
        strong_z = 8.0
    return {
        "min_mad": float(raw.get("min_mad", 0.025)),
        "shrink_alpha": float(raw.get("shrink_alpha", 0.0) or 0.0),
        "max_mad_percentile": (
            float(raw["max_mad_percentile"])
            if raw.get("max_mad_percentile") not in (None, "", "none", "None")
            else None),
        "z_clip": (float(raw["z_clip"]) if raw.get("z_clip") not in (None, "")
                   else None),
        "scene_debias": str(raw.get("scene_debias", "global_median")),
        "scene_debias_gates": bool(raw.get("scene_debias_gates", False)),
        "trend_mode": str(raw.get("trend_mode", "clamp")),
        "trend_end": str(raw.get("trend_end", "2024-12-31")),
        "cusum_k": float(raw.get("cusum_k", 0.5)),
        "cusum_h": float(raw.get("cusum_h", 5.0)),
        "confirm_scenes": int(raw.get("confirm_scenes", 2)),
        "min_span_days": int(raw.get("min_span_days", 15)),
        "strong_z": strong_z,
        "allow_single_scene_strong": bool(raw.get("allow_single_scene_strong", False)),
        "require_confirm": bool(raw.get("require_confirm", False)),
    }


def _scene_bias(r: np.ndarray, valid: np.ndarray, mode: str,
                strata: np.ndarray | None = None) -> tuple[Any, dict]:
    """估计当期场景级残差偏移（湿土/冻融/大气整景偏移）。

    返回 (bias, diag)；bias 为标量或逐像元数组。mode=off 时 bias=0。
    """
    mode = str(mode or "off").lower()
    if mode in ("off", "none", "0"):
        return 0.0, {"mode": "off"}
    r = np.asarray(r, dtype="float64")
    valid = np.asarray(valid, dtype=bool) & np.isfinite(r)
    if not valid.any():
        return 0.0, {"mode": mode, "reason": "no_valid_pixels"}
    global_med = float(np.median(r[valid]))
    if mode.startswith("stratified") and strata is not None:
        strata = np.asarray(strata)
        if strata.shape == r.shape:
            bias = np.full(r.shape, global_med, dtype="float64")
            per_class = {}
            for sid in np.unique(strata[valid]):
                sel = valid & (strata == sid)
                if int(sel.sum()) < 500:
                    continue
                med = float(np.median(r[sel]))
                bias[sel] = med
                per_class[str(int(sid))] = round(med, 6)
            return bias, {"mode": "stratified_lc_median",
                          "global_median": round(global_med, 6),
                          "per_class": per_class}
    return global_med, {"mode": "global_median",
                        "median": round(global_med, 6),
                        "n_pixels": int(valid.sum())}


def _quantiles(values: np.ndarray, mask: np.ndarray) -> dict:
    arr = np.asarray(values, dtype="float64")
    sel = np.asarray(mask, dtype=bool) & np.isfinite(arr)
    if not sel.any():
        return {"n": 0}
    q = np.percentile(arr[sel], [1, 50, 90, 95, 99])
    return {
        "n": int(sel.sum()),
        "p01": round(float(q[0]), 5),
        "p50": round(float(q[1]), 5),
        "p90": round(float(q[2]), 5),
        "p95": round(float(q[3]), 5),
        "p99": round(float(q[4]), 5),
        "min": round(float(arr[sel].min()), 5),
        "max": round(float(arr[sel].max()), 5),
    }


def _distribution_summary(idx_now: dict, idx_base: dict,
                          z_override: np.ndarray | None,
                          thr) -> dict:
    """记录真实 BSI/ΔBSI/ΔNDVI/z 的分位数，供阈值重标定（Phase 4）。"""
    valid = (np.asarray(idx_now["valid"], dtype=bool)
             & np.asarray(idx_base["valid"], dtype=bool)
             & np.isfinite(idx_now["bsi"]) & np.isfinite(idx_base["bsi"])
             & np.isfinite(idx_now["ndvi"]) & np.isfinite(idx_base["ndvi"]))
    delta = idx_now["bsi"] - idx_base["bsi"]
    drop = idx_base["ndvi"] - idx_now["ndvi"]
    if z_override is not None and np.shape(z_override) == np.shape(delta):
        z = z_override
    else:
        z = anomalies.robust_z(delta, valid)
    return {
        "valid_px": int(valid.sum()),
        "thresholds": {"delta_bsi": thr.delta_bsi, "ndvi_drop": thr.ndvi_drop,
                       "bsi_abs": thr.bsi_abs, "z": thr.z},
        "bsi_now": _quantiles(idx_now["bsi"], valid),
        "bsi_base": _quantiles(idx_base["bsi"], valid),
        "delta_bsi": _quantiles(delta, valid),
        "ndvi_drop": _quantiles(drop, valid),
        "z_bsi": _quantiles(z, valid),
        "candidate_gate_frac": {
            "delta": round(float(np.mean(delta[valid] > thr.delta_bsi)), 4)
            if valid.any() else None,
            "drop": round(float(np.mean(drop[valid] > thr.ndvi_drop)), 4)
            if valid.any() else None,
            "bsi_abs": round(float(np.mean(idx_now["bsi"][valid] > thr.bsi_abs)), 4)
            if valid.any() else None,
            "z": round(float(np.mean(z[valid] > thr.z)), 4)
            if valid.any() else None,
        },
    }


def _analyze_aoi(aoi, target_date: str,
                 cfg) -> tuple[list[dict], list[dict], list[dict], dict]:
    """单 AOI 增量检测；返回候选、观测记录与诊断。"""
    bbox = list(aoi.bbox)
    target = _now().date()
    try:
        day = datetime.strptime(target_date, "%Y-%m-%d").date()
    except ValueError:
        day = target
    target_from = f"{day.isoformat()}T00:00:00Z"
    target_to = f"{day.isoformat()}T23:59:59Z"
    baseline_day = day.replace(year=day.year - 1)
    baseline_from = (baseline_day - timedelta(days=15)).isoformat()
    baseline_to = (baseline_day + timedelta(days=15)).isoformat()

    diag: dict[str, Any] = {"aoi": aoi.key, "target_date": target_date,
                            "target_scene_ids": []}
    try:
        nrt_cloud_max = max(float(cfg.max_cloud), 40.0)
        target_items, source, errors = _search_items(bbox, target_from, target_to,
                                                     max_cloud=nrt_cloud_max)
    except Exception as exc:  # noqa: BLE001
        diag.update({"status": "gap", "error": f"当期检索失败：{exc}"})
        return [], [{"aoi": aoi.key, "target_date": target_date, "status": "gap",
                     "valid_ratio": None, "error": str(exc)}], [], diag
    if not target_items:
        diag.update({"status": "gap", "error": "当期无可用景"})
        return [], [{"aoi": aoi.key, "target_date": target_date, "status": "gap",
                     "valid_ratio": None, "error": "当期无可用景"}], [], diag
    try:
        target_pick = fetch.pick_scenes(
            target_items, min(cfg.max_scenes, 2), bbox=bbox)
        target_stack, target_pick = _read_stack_resilient(
            target_pick, bbox, resolution=20, workers=2)
    except Exception as exc:  # noqa: BLE001
        diag.update({"status": "gap", "error": f"当期读取失败：{exc}"})
        return [], [{"aoi": aoi.key, "target_date": target_date, "status": "gap",
                     "valid_ratio": None, "error": str(exc)}], [], diag

    idx_now = _composite(target_stack)
    valid_stats = landcover_mod.valid_ratio_land(
        idx_now["valid"], bbox, target_stack["transform"])
    valid_ratio = valid_stats["valid_ratio"]
    diag.update(valid_stats)
    cloud = float(np.mean([float(it.get("properties", {}).get("eo:cloud_cover") or 0)
                           for it in target_pick]))
    diag["target_scene_ids"] = [it.get("id") for it in target_pick]
    if str(cfg.aoi_types.get(aoi.key)) == "river_sand":
        # 河道 AOI 不走陆地 BSI 检测：直接驱动双源水体平衡/三目标轻量重算。
        # 河道的有效率必须按全图（含水面）算，不能套陆地分母。
        candidates, observations, events, river_diag, summary = _analyze_river_aoi(
            aoi, day, baseline_day, target_stack, target_pick, source,
            valid_stats.get("valid_ratio_all", valid_ratio), cloud, target_date,
            nrt_cloud_max, baseline_from, baseline_to)
        river_diag["target_scene_ids"] = diag["target_scene_ids"]
        river_diag.update(valid_stats)
        return candidates, observations, events, river_diag | {"river_summary": summary}

    # ---- 优先走“离线谐波基线参数化 + 在线单景残差递推” ----
    from mining_watch import harmonic_baseline

    settings = _harmonic_settings(cfg)
    packs = _harmonic_packs(aoi.key)
    harmonic_used = bool(packs)
    baseline_pick: list[dict] = []
    z_override = None
    confirm_mask = None
    bias: Any = 0.0
    bias_ndvi: Any = 0.0
    # 门控去偏默认关闭；无谐波包时也必须已定义，否则陆地检测整体 UnboundLocal。
    gate_bias: Any = 0.0
    gate_bias_ndvi: Any = 0.0
    idx_base: dict[str, Any] | None = None
    if harmonic_used:
        try:
            target_iso = day.isoformat()
            idx_base = {
                "bsi": harmonic_baseline.predict(
                    packs["bsi"], target_iso,
                    trend_mode=settings["trend_mode"],
                    trend_end=settings["trend_end"]),
                "ndvi": harmonic_baseline.predict(
                    packs["ndvi"], target_iso,
                    trend_mode=settings["trend_mode"],
                    trend_end=settings["trend_end"]),
                "valid": np.ones_like(idx_now["valid"], dtype=bool),
            }
            if idx_base["bsi"].shape != idx_now["bsi"].shape:
                if packs["bsi"].transform is not None:
                    idx_now = _align_indices_to_pack(idx_now, packs["bsi"],
                                                     target_stack)
                    target_stack["transform"] = packs["bsi"].transform
                    target_stack["crs"] = packs["bsi"].crs or target_stack["crs"]
                    target_stack["shape"] = tuple(packs["bsi"].shape)
                    valid_stats = landcover_mod.valid_ratio_land(
                        idx_now["valid"], bbox, target_stack["transform"])
                    valid_ratio = valid_stats["valid_ratio"]
                    diag.update(valid_stats)
                    diag["harmonic_realigned"] = {
                        "shape": list(target_stack["shape"]),
                        "crs": target_stack["crs"],
                    }
                if idx_base["bsi"].shape != idx_now["bsi"].shape:
                    raise ValueError(
                        f"谐波参数包网格 {idx_base['bsi'].shape} 与当期 "
                        f"{idx_now['bsi'].shape} 不一致且无法对齐")
            idx_base["valid"] = (
                np.isfinite(idx_base["bsi"]) & np.isfinite(idx_base["ndvi"])
            )
            shrink_alpha = float(settings.get("shrink_alpha") or 0.0)
            max_mad_pct = settings.get("max_mad_percentile")
            max_mad = (harmonic_baseline.mad_percentile(
                packs["bsi"], max_mad_pct, valid=idx_base["valid"])
                if max_mad_pct is not None else None)
            bg_mad = (harmonic_baseline.background_mad(
                packs["bsi"], valid=idx_base["valid"])
                if shrink_alpha > 0 else None)
            valid_now = (np.asarray(idx_now["valid"], dtype=bool)
                         & np.isfinite(idx_now["bsi"])
                         & np.isfinite(idx_now["ndvi"]))
            r_bsi, z_bsi = harmonic_baseline.residual_z(
                packs["bsi"], target_iso, idx_now["bsi"],
                min_mad=settings["min_mad"],
                shrink_alpha=shrink_alpha, bg_mad=bg_mad, max_mad=max_mad,
                trend_mode=settings["trend_mode"],
                trend_end=settings["trend_end"])
            strata = None
            if str(settings["scene_debias"]).startswith("stratified"):
                try:
                    strata = landcover_mod.load_worldcover_grid(
                        bbox, target_stack["shape"][1], target_stack["shape"][0],
                        target_stack["transform"])
                except Exception as exc:  # noqa: BLE001 - 缺 WorldCover 时退全局中值
                    diag["scene_bias_strata_error"] = str(exc)
                    strata = None
            bias, bias_diag = _scene_bias(
                r_bsi, valid_now, settings["scene_debias"], strata)
            r_ndvi = (np.asarray(idx_now["ndvi"], dtype="float64")
                      - np.asarray(idx_base["ndvi"], dtype="float64"))
            bias_ndvi, bias_ndvi_diag = _scene_bias(
                r_ndvi, valid_now, settings["scene_debias"], strata)
            # 门控去偏为实验开关：默认只用 z 去偏，避免整景偏移放大相对异常。
            gate_bias = bias if settings.get("scene_debias_gates") else 0.0
            gate_bias_ndvi = (bias_ndvi if settings.get("scene_debias_gates")
                              else 0.0)
            scale = harmonic_baseline.residual_scale(
                packs["bsi"], min_mad=settings["min_mad"],
                shrink_alpha=shrink_alpha, bg_mad=bg_mad,
                max_mad=max_mad).reshape(np.shape(r_bsi))
            z_bsi = (r_bsi - bias) / scale
            if settings["z_clip"] is not None:
                z_bsi = np.clip(z_bsi, -settings["z_clip"], settings["z_clip"])
            z_override = z_bsi
            delta = idx_now["bsi"] - idx_base["bsi"]
            drop = idx_base["ndvi"] - idx_now["ndvi"]

            state_path = CUSUM_STATE_DIR / f"{aoi.key}_cusum_state.npz"
            state = harmonic_baseline.CusumState.load(
                state_path, shape=z_bsi.shape)
            if tuple(state.s.shape) != tuple(np.shape(z_bsi)):
                diag["cusum_state_reset"] = {
                    "old": list(state.s.shape), "new": list(np.shape(z_bsi))}
                state = harmonic_baseline.CusumState.initialize(np.shape(z_bsi))
            d = np.where(np.isfinite(z_bsi),
                         z_bsi - float(cfg.thresholds.z), np.nan)
            d_clip = float((settings["strong_z"] or 8.0) + 2.0)
            state, cinfo = harmonic_baseline.update_cusum(
                state, d, when=target_iso,
                k=settings["cusum_k"], h=settings["cusum_h"],
                confirm_scenes=settings["confirm_scenes"],
                min_span_days=settings["min_span_days"],
                strong_z=None, d_clip=d_clip)
            confirmed = cinfo["confirmed"]
            strong_px = 0
            if (settings["allow_single_scene_strong"]
                    and settings["strong_z"] is not None):
                # 单景硬穿必须同时有物理突变（ΔBSI/ΔNDVI ≥0.25），不能只看 z。
                strong_ok = (np.isfinite(z_bsi)
                             & (z_bsi >= float(settings["strong_z"]))
                             & (np.asarray(delta) >= 0.25)
                             & (np.asarray(drop) >= 0.25))
                strong_px = int(strong_ok.sum())
                confirmed = confirmed | strong_ok
            state.save(state_path)
            confirm_mask = confirmed
            diag.update({
                "detector": "harmonic_baseline",
                "cusum_confirmed_px": int(confirmed.sum()),
                "strong_single_scene_px": strong_px,
                "harmonic_scene_bias_bsi": bias_diag,
                "harmonic_scene_bias_ndvi": bias_ndvi_diag,
                "harmonic_scene_debias_gates": bool(
                    settings.get("scene_debias_gates")),
                "harmonic_min_mad": settings["min_mad"],
                "harmonic_shrink_alpha": shrink_alpha,
                "harmonic_max_mad": (None if max_mad is None
                                     else round(float(max_mad), 6)),
                "harmonic_bg_mad": (None if bg_mad is None
                                    else round(float(bg_mad), 6)),
                "harmonic_trend_mode": settings["trend_mode"],
                "harmonic_settings": settings,
            })
        except Exception as exc:  # noqa: BLE001
            diag["harmonic_error"] = str(exc)
            harmonic_used = False
            idx_base = None

    if not harmonic_used:
        try:
            baseline_items, _, _ = _search_items(bbox, baseline_from, baseline_to,
                                                 max_cloud=nrt_cloud_max)
        except Exception as exc:  # noqa: BLE001
            baseline_items = []
            diag["baseline_error"] = str(exc)
        baseline_pick = (fetch.pick_scenes(
        baseline_items, 2, reference=target_pick[0] if target_pick else None,
        bbox=list(aoi.bbox))
        if baseline_items else [])
        diag.update({
            "source": source,
            "target_scenes": [it.get("id") for it in target_pick],
            "baseline_scenes": [it.get("id") for it in baseline_pick],
            "errors": errors,
            "detector": "same_date_baseline",
        })
    else:
        diag.update({
            "source": source,
            "target_scenes": [it.get("id") for it in target_pick],
            "baseline_scenes": [],
            "errors": errors,
        })

    min_valid_ratio = float((getattr(cfg, "nrt", None) or {}).get(
        "min_valid_ratio", 0.80))
    obs = {
        "aoi": aoi.key,
        "aoi_name": aoi.name,
        "target_date": target_date,
        "target_scenes": [it.get("id") for it in target_pick],
        "baseline_scenes": [it.get("id") for it in baseline_pick],
        "valid_ratio": None if valid_ratio is None else round(valid_ratio, 4),
        "valid_ratio_land": (None if valid_stats.get("valid_ratio_land") is None
                             else round(valid_stats["valid_ratio_land"], 4)),
        "valid_ratio_all": (None if valid_stats.get("valid_ratio_all") is None
                            else round(valid_stats["valid_ratio_all"], 4)),
        "land_fraction": (None if valid_stats.get("land_fraction") is None
                          else round(valid_stats["land_fraction"], 4)),
        "valid_ratio_denominator": valid_stats.get("denominator"),
        "cloud_cover": round(cloud, 2),
        "status": ("valid" if (valid_ratio or 0) >= min_valid_ratio
                   else "degraded"),
        "baseline_insufficient": not (bool(baseline_pick) or harmonic_used),
        "source": source,
    }
    try:
        from mining_watch import environment_gates
        env = environment_gates.gates(aoi.key, target_date)
        obs["environment"] = env
        diag["environment"] = env
    except Exception as exc:  # noqa: BLE001
        obs["environment_error"] = str(exc)
    if not baseline_pick and not harmonic_used:
        diag["status"] = "degraded"
        return [], [obs], [], diag

    if idx_base is None:
        try:
            grid = (target_stack["crs"], target_stack["transform"],
                    target_stack["shape"][0], target_stack["shape"][1])
            baseline_stack, baseline_pick = _read_stack_resilient(
                baseline_pick, bbox, resolution=20, grid=grid, workers=2)
            idx_base = _composite(baseline_stack)
        except Exception as exc:  # noqa: BLE001
            diag.update({"status": "degraded", "error": f"基线读取失败：{exc}"})
            obs["baseline_insufficient"] = True
            return [], [obs], [], diag

    diag["index_distributions"] = _distribution_summary(
        idx_now, idx_base, z_override, cfg.thresholds)

    try:
        lc_grid = landcover_mod.load_worldcover_grid(
            bbox, target_stack["shape"][1], target_stack["shape"][0],
            target_stack["transform"],
        )
        layer_grids: dict[str, Any] = {}
        try:
            from mining_watch import layer_features
            h, w = target_stack["shape"]
            transform = target_stack["transform"]
            layer_grids = {
                "dyn_crops": layer_features.load_grid(
                    "L2_dynamic_lulc", "dw_crops_prob.tif", bbox, w, h,
                    transform, band=1, resampling="bilinear"),
                "dyn_built": layer_features.load_grid(
                    "L2_dynamic_lulc", "dw_crops_prob.tif", bbox, w, h,
                    transform, band=3, resampling="bilinear"),
                "slope_deg": layer_features.load_grid(
                    "L5_terrain_dem", "dem_slope_tpi_utm32651.tif", bbox, w, h,
                    transform, band=1, resampling="bilinear"),
                "tpi": layer_features.load_grid(
                    "L5_terrain_dem", "dem_slope_tpi_utm32651.tif", bbox, w, h,
                    transform, band=2, resampling="bilinear"),
                "ae_cosine_dist": layer_features.load_grid(
                    "L3_alphaearth_emb", "embedding_change.tif", bbox, w, h,
                    transform, band=1, resampling="bilinear"),
            }
        except Exception as exc:  # noqa: BLE001
            diag["layer_grid_error"] = str(exc)
        patch_layers = {key: value for key, value in layer_grids.items()
                        if key != "dyn_built"}
        patches = anomalies.detect_patches(
            idx_now, idx_base, target_stack["transform"], target_stack["crs"],
            cfg.thresholds, landcover=lc_grid, z_override=z_override,
            confirm_mask=confirm_mask,
            require_confirm=bool(settings["require_confirm"]),
            delta_bias=gate_bias, drop_bias=gate_bias_ndvi,
            **patch_layers,
        )
        for patch in patches:
            patch.track = "nrt_new"
        zone_mask = None
        zone_enabled = bool((getattr(cfg, "nrt", None) or {}).get(
            "remining_zone", True))
        if harmonic_used and zone_enabled:
            try:
                from mining_watch import remining_zone

                h, w = target_stack["shape"]
                px_area = abs(float(target_stack["transform"].a)
                              * float(target_stack["transform"].e))
                zone = remining_zone.build_remining_zone(
                    packs["bsi"], packs["ndvi"],
                    valid=np.asarray(idx_base["valid"], dtype=bool),
                    landcover=lc_grid,
                    dyn_built=layer_grids.get("dyn_built"),
                    slope_deg=layer_grids.get("slope_deg"),
                    tpi=layer_grids.get("tpi"),
                    pixel_area_m2=px_area,
                    require_terrain=bool((getattr(cfg, "nrt", None) or {}).get(
                        "remining_require_terrain", True)),
                )
                zone_mask = zone.mask
                diag["remining_zone"] = zone.diagnostics
            except Exception as exc:  # noqa: BLE001
                diag["remining_zone_error"] = str(exc)
        if zone_mask is not None and zone_mask.any():
            try:
                from dataclasses import replace

                from mining_watch import remining_zone, scenario_router

                pack7 = scenario_router.DETECTION_PACKS["S7"]
                thr7 = replace(
                    cfg.thresholds,
                    delta_bsi=float(pack7["delta_bsi"]),
                    ndvi_drop=float(pack7["ndvi_drop"]),
                    z=float(pack7["z"]),
                    min_area_m2=float((getattr(cfg, "nrt", None) or {}).get(
                        "s7_min_area_m2", pack7["min_area_m2"])),
                )
                secondary = anomalies.detect_patches(
                    idx_now, idx_base, target_stack["transform"],
                    target_stack["crs"], thr7, landcover=lc_grid,
                    z_override=z_override, zone_mask=zone_mask,
                    delta_bias=gate_bias, drop_bias=gate_bias_ndvi,
                    **patch_layers,
                )
                for patch in secondary:
                    patch.track = "remining_s7"
                    patch.scenario = "S7"
                    patch.in_remining_zone = True
                patches, merge_info = remining_zone.merge_tracks(
                    patches, secondary, iou_threshold=0.30)
                diag["s7_candidates"] = len(secondary)
                diag["track_merge"] = merge_info
            except Exception as exc:  # noqa: BLE001
                diag["s7_track_error"] = str(exc)
        if zone_mask is not None and zone_mask.any():
            # 主轨图斑是否落在 remining_zone 内（用于证据细排分，不增删图斑）。
            from rasterio.transform import rowcol

            for patch in patches:
                if patch.in_remining_zone:
                    continue
                try:
                    row, col = rowcol(target_stack["transform"],
                                      patch.geometry.centroid.x,
                                      patch.geometry.centroid.y)
                    if 0 <= row < zone_mask.shape[0] and 0 <= col < zone_mask.shape[1]:
                        patch.in_remining_zone = bool(zone_mask[row, col])
                except Exception:
                    continue
        total_patches = len(patches)
        # 正式发布每 AOI 默认 Top-30；A/B 评测可设 0 统计全量图斑与面积。
        cap_raw = os.environ.get("POLICE_YANTAI_MAX_PATCHES")
        if cap_raw is None:
            cap_raw = str((getattr(cfg, "nrt", None) or {}).get(
                "max_patches_per_aoi", 30))
        try:
            cap = int(cap_raw)
        except (TypeError, ValueError):
            cap = 30
        patches = sorted(patches, key=lambda p: p.area_m2, reverse=True)
        if cap > 0:
            patches = patches[:cap]
        diag["total_patches_before_cap"] = total_patches
        diag["max_patches_per_aoi"] = cap
        diag["require_confirm"] = bool(settings["require_confirm"])
    except Exception as exc:  # noqa: BLE001
        diag.update({"status": "degraded", "error": f"变化检测失败：{exc}"})
        return [], [obs], [], diag

    candidates = []
    events = []
    for patch in patches:
        props = patch.as_properties()
        try:
            geom = multisource.transform_geometry(
                {"type": "Polygon", "coordinates": [list(map(list, patch.geometry.exterior.coords))]},
                str(target_stack["crs"]), "EPSG:4326",
            )
        except Exception:
            geom = None
        if not geom:
            continue
        area_m2 = float(patch.area_m2)
        props.update({
            "id": f"NRT-{day:%Y%m%d}-{aoi.key.upper()}-{patch.patch_id:03d}",
            "aoi": aoi.key,
            "aoi_name": aoi.name,
            "area_m2_utm32651": round(area_m2, 2),
            "area_ha": round(area_m2 / 10000.0, 4),
            "delta_bsi": round(float(patch.mean_delta_bsi), 4),
            "d_ndvi": round(-float(patch.mean_ndvi_drop), 4),
            "valid_frac": None if valid_ratio is None else round(valid_ratio, 4),
            "valid_dates_count": len(target_pick),
            "observed_at": target_date,
            "center_lonlat": ([patch.centroid_lon, patch.centroid_lat]
                              if patch.centroid_lon is not None else None),
            "geometry": geom,
            "platform": "cdse" if source == "cdse" else "earth-search",
            "channel": "river" if str(cfg.aoi_types.get(aoi.key)) == "river_sand" else "land",
            "aoi_type": cfg.aoi_types.get(aoi.key),
            "layer": patch.layer or "mine_candidate",
            "layer_reason": patch.layer_reason,
            "temporal_confirm": bool(getattr(patch, "temporal_confirm", True)),
            "track": getattr(patch, "track", "nrt_new"),
            "dual_track_hit": bool(getattr(patch, "dual_track_hit", False)),
            "in_remining_zone": bool(getattr(patch, "in_remining_zone", False)),
            "scenario": (getattr(patch, "scenario", None)
                         or ("S7" if getattr(patch, "track", "") == "remining_s7"
                             else None)),
        })
        if props["track"] == "remining_s7":
            # 让证据路由器按复采/扩边（S7）权重，而不是默认 S1。
            props["reexploitation"] = True
        try:
            from mining_watch import layer_features

            layer_features.enrich_feature(
                {"type": "Feature", "geometry": geom, "properties": props})
        except Exception as exc:  # noqa: BLE001
            diag["enrich_error"] = str(exc)
        result = evidence_mod.score_candidate(props, as_of=target_date)
        corr = result["corroboration"]
        farmland = bool(corr.get("farmland_observation"))
        water_observation = bool(corr.get("water_observation"))
        domain = "river" if props["channel"] == "river" else "mining"
        if domain == "river":
            domain_label = "河道采砂"
        elif water_observation:
            domain_label = "水体/消落带（待排除）"
        elif farmland:
            domain_label = "倾向农田管理"
        else:
            domain_label = "露天采矿/堆场"
        event = {
            "id": props["id"],
            "domain": domain,
            "domain_label": domain_label,
            "title": f"准实时候选 {props['id']}",
            "subtitle": (f"{aoi.name} · {props['area_ha']:.2f} ha · "
                         f"证据 {corr['evidence_tier']} / {corr['priority']}"),
            "observation_status": obs["status"],
            "activity_status": ("非采掘变化（水体/库区波动）" if water_observation
                                else ("倾向农田管理（待复核）" if farmland
                                      else "变化线索（待核）")),
            "compliance_status": "暂不评估（资料未取得）",
            "disposition_status": "待复核",
            "priority": corr["priority"],
            "legacy_priority": None,
            "lifecycle": "待复核",
            "area_ha": props["area_ha"],
            "center_lonlat": props["center_lonlat"],
            "bbox": _bbox(geom),
            "geometry": geom,
            "crs_display": "EPSG:4326",
            "crs_analysis": "EPSG:32651",
            "observed_at": target_date,
            "baseline_at": ("2022-2024 谐波基线" if harmonic_used
                            else baseline_day.isoformat()),
            "window": (f"2022-01-01 至 {target_date}（K=2 谐波基线）"
                       if harmonic_used else
                       f"{baseline_day.isoformat()} 至 {target_date}"),
            "rule_score": corr["score"],
            "score_label": "多源证据排序分（未校准）",
            "score_note": "排序分不是违法概率；缺失族按 0 计分只表示证据不足。",
            "rule": (f"ΔBSI={props['delta_bsi']:+.3f}、ΔNDVI={props['d_ndvi']:+.3f}、"
                     f"面积 {props['area_ha']:.2f} ha；当期 {len(target_pick)} 景、"
                     f"基线 {len(baseline_pick)} 景"),
            "activity_note": ("水体概率高且无直接结构证据，按水体/消落带波动处理；待复核。"
                              if water_observation else
                              ("农田负样本强且无直接结构证据，倾向农田管理；待承包/农事记录复核。"
                               if farmland else "存在光谱变化线索；未取得许可与现场材料，活动性质待判。")),
            "compliance_note": "未取得许可/管理范围，合规状态暂不评估。",
            "time_note": "成像日期不是活动起始时间；单次新景只说明本次观测有变化线索。",
            "quality": {
                "resolution_m": 10,
                "swir_m": 20,
                "valid_ratio": props["valid_frac"],
                "valid_dates_count": len(target_pick),
                "cloud_pct_now": obs["cloud_cover"],
                "baseline_insufficient": not (bool(baseline_pick) or harmonic_used),
                "temporal_confirm": props.get("temporal_confirm"),
                "detector": ("harmonic_baseline" if harmonic_used
                             else "same_date_baseline"),
            },
            "counter_evidence": [f"{x}" for x in corr.get("top_counter") or []],
            "missing": corr.get("missing_notes") or [],
            "recommended_actions": result["next_checks"],
            "permits": [],
            "source": f"{source} Sentinel-2 L2A（NRT）",
            "images": {},
            "region_id": None,
            "focus_patches": [],
            "scenario": result["scenario"],
            "evidence_factors": result["evidence_factors"],
            "corroboration": corr,
            "evidence_chain": result["evidence_chain"],
            "factor_summary": result["factor_summary"],
            "next_checks": result["next_checks"],
            "evidence_priority": corr["priority"],
            "evidence_tier": corr["evidence_tier"],
            "evidence_score": corr["score"],
            "rank_score_continuous": corr.get("rank_score_continuous"),
            "evidence_coverage": corr.get("evidence_coverage"),
            "track": props.get("track"),
            "dual_track_hit": props.get("dual_track_hit"),
            "in_remining_zone": props.get("in_remining_zone"),
            "coverage_label": corr.get("coverage_label"),
            "evidence_family_sources": {
                fam: ("CDSE S2 L2A" if source == "cdse" else "Earth Search S2 L2A")
                for fam, score in corr["family_scores"].items() if score > 0
            },
            "data_platforms": [source, "s2-l2a"],
            "source_type": "yantai_nrt",
        }
        candidates.append({"type": "Feature", "geometry": geom, "properties": props})
        events.append(event)
    diag["candidates"] = len(candidates)
    diag["status"] = obs["status"]
    return candidates, [obs], events, diag


def _bbox(geometry: dict | None) -> list[float] | None:
    if not geometry:
        return None
    try:
        from shapely.geometry import shape

        minx, miny, maxx, maxy = shape(geometry).bounds
        return [round(minx, 6), round(miny, 6), round(maxx, 6), round(maxy, 6)]
    except Exception:
        return None


# ---------------------------------------------------------------- 模式入口
def _record_observation_ledger(observations: list[dict], extra: dict) -> None:
    """追加 S1/无候选观测到台账；不发布版本、不动 LATEST。"""
    OBSERVATION_LEDGER.parent.mkdir(parents=True, exist_ok=True)
    stamp = _now().isoformat()
    with OBSERVATION_LEDGER.open("a", encoding="utf-8") as fh:
        for item in observations:
            fh.write(json.dumps({"recorded_at": stamp, **item,
                                 **({"meta": extra} if extra else {})},
                                ensure_ascii=False) + "\n")


def _publish_baseline(watch_result: dict) -> dict:
    scenes = watch_result.get("latest") or []
    if not scenes:
        return {"ok": True, "status": "no_data", "detail": "首次基线无可登记景"}
    run_id = _run_id("baseline")
    observations = [{
        "scene_id": scene.get("id"),
        "tile": scene.get("tile"),
        "datetime": scene.get("datetime"),
        "cloud_cover": scene.get("cloud_cover"),
        "status": ("valid" if (scene.get("cloud_cover") or 0) <= 40 else "degraded"),
        "source": scene.get("source"),
    } for scene in scenes]
    source_as_of = max((str(scene.get("datetime") or "") for scene in scenes),
                       default="")[:19] or str(_now().date())
    result = yantai_release.publish(
        run_id=run_id, trigger="baseline", source_as_of=source_as_of,
        scenes=scenes, observations=observations, candidates=[], events=[],
        manifest_extra={"watch": {"source": watch_result.get("source"),
                                  "counts": watch_result.get("counts")}},
    )
    return {"ok": result["ok"], "status": "baseline", **result}


def _is_s2(scene: dict) -> bool:
    text = f"{scene.get('collection') or ''} {scene.get('product_type') or ''} {scene.get('id') or ''}"
    upper = text.upper()
    if "SENTINEL-2" in upper or "MSIL2A" in upper or "MSIL1C" in upper:
        return True
    # Earth Search/STAC 常见 id：S2B_51STB_20261203_0_L2A
    return any(tag in upper for tag in ("S2A", "S2B", "S2C")) or "L2A" in upper


def _ensure_transport() -> None:
    """本机 GDAL 的 curl+Schannel 对 HTTPS 握手失败；按项目既有方案起本地隧道。"""
    global _TRANSPORT_READY
    if _TRANSPORT_READY:
        return
    try:
        message = fetch.configure_transport(verbose=True)
        print(f"[nrt] transport: {message}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[nrt] transport 探测失败，继续尝试直连：{exc}", flush=True)
    _TRANSPORT_READY = True


def _observation_segments(observations: list[dict]) -> list[dict]:
    segments: dict[str, dict] = {}
    for obs in observations:
        key = str(obs.get("aoi") or obs.get("aoi_name") or "unknown")
        seg = segments.setdefault(key, {
            "id": key, "name": obs.get("aoi_name") or key, "observations": [],
        })
        seg["observations"].append({
            "date": obs.get("target_date"),
            "scene_id": (obs.get("target_scenes") or [None])[0],
            "valid_ratio": obs.get("valid_ratio"),
            "status": obs.get("status"),
            "cloud_pct": obs.get("cloud_cover"),
        })
    return list(segments.values())


def _commit_l1_from_payload(candidates: list[dict], observations: list[dict], *,
                            source: str, data_date: str) -> dict:
    """把本次候选与观测镜像进 L1_optical_change 槽位。"""
    import tempfile

    from app import yantai_layers

    land = [f for f in candidates
            if str((f.get("properties") or {}).get("channel") or "") != "river"]
    river = [f for f in candidates
             if str((f.get("properties") or {}).get("channel") or "") == "river"]
    with tempfile.TemporaryDirectory(prefix="yantai-l1-nrt-") as tmp:
        root = Path(tmp)
        land_path = root / "candidates_land.geojson"
        land_path.write_text(json.dumps({
            "type": "FeatureCollection", "name": "candidates_land",
            "features": land}, ensure_ascii=False), encoding="utf-8")
        files = {"candidates_land.geojson": land_path}
        if river:
            river_path = root / "candidates_river.geojson"
            river_path.write_text(json.dumps({
                "type": "FeatureCollection", "name": "candidates_river",
                "features": river}, ensure_ascii=False), encoding="utf-8")
            files["candidates_river.geojson"] = river_path
        segments = _observation_segments(observations)
        if segments:
            obs_path = root / "river_observations.json"
            obs_path.write_text(json.dumps({"segments": segments},
                                           ensure_ascii=False), encoding="utf-8")
            files["river_observations.json"] = obs_path
        return yantai_layers.write_version(
            "L1_optical_change", files, source=source, data_date=data_date,
            manifest={
                "source": source,
                "data_date": data_date,
                "trigger": "nrt_mirror",
                "limitations": [
                    "准实时单期/双期对比，不等于连续监测。",
                    "候选是变化线索，不是违法概率。",
                ],
            })


def mirror_release_to_l1(run_id: str) -> dict:
    """按已发布版本回填 L1 槽位（供运维/前端在 NRT 后补镜像）。"""
    detail = yantai_release.get_release(run_id)
    manifest = detail.get("manifest") or {}
    features = (detail.get("candidates") or {}).get("features") or []
    observations = (detail.get("observations") or {}).get("items") or []
    source = str((manifest.get("watch") or {}).get("source") or "cdse")
    data_date = str(manifest.get("source_as_of") or "")[:10] or str(_now().date())
    return _commit_l1_from_payload(features, observations,
                                   source=source, data_date=data_date)


def _write_river_nrt_summary(summaries: list[dict], as_of: str,
                             features: list[dict] | None = None) -> dict:
    """把本次 NRT 河道结果写成 /api/river/* 可读的轻量摘要。

    features 给定时只写发布包实际保留的河道候选，保证 API 与 release 计数一致。
    """
    base_dir = config.DATA / "yantai_river" / "nrt_latest"
    targets = {"sand": [], "encroach": [], "water_anomaly": []}
    segments: list[dict] = []
    observations: list[dict] = []
    balances: dict[str, Any] = {}
    source_features = (features if features is not None else
                       [feature for summary in summaries
                        for feature in (summary.get("features") or [])])
    for feature in source_features:
        target = str((feature.get("properties") or {}).get("target") or "")
        if target in targets:
            targets[target].append(feature)
    for summary in summaries:
        obs = dict(summary.get("observation") or {})
        observations.append(obs)
        segments.append({
            "id": summary.get("segment_id"),
            "name": summary.get("segment_name"),
            "observations": [{
                "date": obs.get("target_date"),
                "status": obs.get("status"),
                "valid_ratio": obs.get("valid_ratio"),
                "source_mode": obs.get("source_mode"),
                "scale_tier": obs.get("scale_tier"),
            }],
        })
        balances[str(summary.get("segment_id"))] = {
            "stats": summary.get("water_balance") or {},
            "gating": summary.get("gating") or {},
            "summary": summary.get("summary") or {},
            "quality": summary.get("quality") or {},
        }
    base_dir.mkdir(parents=True, exist_ok=True)
    for target, features in targets.items():
        multisource.write_json(base_dir / f"candidates_{target}.geojson", {
            "type": "FeatureCollection",
            "name": f"candidates_{target}_nrt",
            "features": features,
        })
    multisource.write_json(base_dir / "river_observations.json", {
        "segments": segments,
        "generated_at": multisource.now_iso(),
    })
    counts = {target: len(features) for target, features in targets.items()}
    manifest = {
        "run_id": "nrt_latest",
        "platform": "river",
        "status": "accepted",
        "as_of": as_of,
        "crs": {"display": "EPSG:4326", "analysis": "EPSG:32651"},
        "scale_offset": {
            "sentinel2": "CDSE/Earth Search 反射率 0~1；PB>=04.00 已按 BOA_ADD_OFFSET 归一",
        },
        "target_date": as_of,
        "counts": counts,
        "observations": observations,
        "water_balance": balances,
        "limitations": [
            "NRT 河道为单光学轻量重算；无 S1 时 A2 亮靶/C4 油膜记 null。",
            "河道候选是物理活动线索，不是违法结论；合规状态需叠加许可红线与现场核查。",
            "完整双源三目标结果由 scripts/run_river_pipeline.py 优先产出。",
        ],
        "source": "yantai_nrt",
        "generated_at": multisource.now_iso(),
    }
    multisource.write_json(base_dir / "manifest.json", manifest)
    try:
        multisource.register_run(config.DATA / "yantai_river", {
            "run_id": "nrt_latest",
            "platform": "river",
            "status": "accepted",
            "as_of": as_of,
            "counts": counts,
            "directory": str(base_dir),
        })
    except ValueError:
        pass
    return {"status": "ok", "directory": str(base_dir), "counts": counts}


def run_cdse(days: int | None = None) -> dict:
    watch_result = yantai_watch.check(days=days or 3)
    trigger_label = "cdse"
    if watch_result.get("first_baseline"):
        # 首次基线：有清晰 S2 时直接做一次引导分析，否则只登记观测。
        latest = watch_result.get("latest") or []
        trigger = [scene for scene in latest
                   if _is_s2(scene) and (scene.get("cloud_cover") or 0) <= 40][:3]
        if not trigger:
            return _publish_baseline(watch_result)
        trigger_label = "baseline"
    else:
        trigger = watch_result.get("trigger_scenes") or []
    if not trigger:
        return {"ok": True, "status": "no_new",
                "watch": {k: watch_result.get(k) for k in
                          ("checked_at", "source", "source_degraded", "counts", "errors")}}

    source_as_of = max((str(scene.get("datetime") or "") for scene in trigger),
                       default="")[:19] or str(_now().date())
    # FIX-2：只有 S2 新景才做光学重算；S1 SLC 只登记待 InSAR 处理。
    s2_triggers = [scene for scene in trigger if _is_s2(scene)]
    if not s2_triggers:
        observations = [{
            "scene_id": scene.get("id"),
            "tile": scene.get("tile"),
            "datetime": scene.get("datetime"),
            "cloud_cover": scene.get("cloud_cover"),
            "status": "gap",
            "channel": "sar",
            "pending_insar": True,
            "source": watch_result.get("source"),
        } for scene in trigger]
        _record_observation_ledger(observations, {
            "channel": "sar",
            "pending_insar": True,
            "trigger": trigger_label,
            "source": watch_result.get("source"),
            "source_degraded": watch_result.get("source_degraded"),
            "s1_new_scenes": [scene.get("id") for scene in trigger],
        })
        return {"ok": True, "status": "s1_pending_insar",
                "run_id": None, "candidates": 0, "events": 0,
                "observations": len(observations),
                "latency": "仅登记观测台账，不发布版本（空发布保护）"}

    _ensure_transport()
    dates = []
    for scene in s2_triggers:
        day = str(scene.get("datetime") or "")[:10]
        if day and day not in dates:
            dates.append(day)
    dates = dates[:2]  # 单次最多处理两天，避免任务过长
    cfg = load_config()
    candidates, observations, events, diags = [], [], [], []
    river_summaries: list[dict] = []
    river_note = None
    seen_scene_sets: set[tuple[str, tuple[str, ...]]] = set()
    deduped = 0
    for day in dates:
        for aoi in cfg.aois.values():
            aoi_candidates, aoi_obs, aoi_events, diag = _analyze_aoi(aoi, day, cfg)
            scene_ids = tuple(sorted(diag.get("target_scene_ids") or []))
            if scene_ids and (aoi.key, scene_ids) in seen_scene_sets:
                diag["deduplicated"] = True
                diags.append(diag)
                deduped += 1
                continue
            if scene_ids:
                seen_scene_sets.add((aoi.key, scene_ids))
            candidates.extend(aoi_candidates)
            observations.extend(aoi_obs)
            events.extend(aoi_events)
            if diag.get("river_summary"):
                river_summaries.append(diag["river_summary"])
            diags.append(diag)

    land_pairs = [(candidate, event) for candidate, event in zip(candidates, events)
                  if str((candidate.get("properties") or {}).get("channel")
                         or "") != "river"]
    river_pairs = [(candidate, event) for candidate, event in zip(candidates, events)
                   if str((candidate.get("properties") or {}).get("channel")
                          or "") == "river"]

    def _by_area(pairs):
        return sorted(pairs, key=lambda pair: float(
            pair[0]["properties"].get("area_m2_utm32651") or 0), reverse=True)

    def _gate_pairs(pairs, channel: str):
        from mining_watch import quality_gates

        kept, rejected = [], []
        for candidate, event in pairs:
            props = candidate.get("properties") or {}
            ok, bad = quality_gates.feature_health(props)
            if ok:
                kept.append((candidate, event))
            else:
                rejected.append({"id": props.get("id"), "reasons": bad})
        report = {
            "channel": channel,
            "input": len(pairs),
            "kept": len(kept),
            "rejected": len(rejected),
            "sample_rejected": rejected[:20],
        }
        return kept, report

    # 先剔除光谱越界/退化走廊，再按面积截断；记录过滤与配额详情。
    land_pairs, land_gate = _gate_pairs(land_pairs, "land")
    river_pairs, river_gate = _gate_pairs(river_pairs, "river")
    land_before, river_before = len(land_pairs), len(river_pairs)
    land_pairs = _by_area(land_pairs)[:300]
    river_pairs = _by_area(river_pairs)[:300]
    if (land_gate["rejected"] or river_gate["rejected"]
            or land_before > 300 or river_before > 300):
        diags.append({
            "status": "quota_filter",
            "land": {**land_gate, "after_gate": land_before, "quota_kept": len(land_pairs)},
            "river": {**river_gate, "after_gate": river_before, "quota_kept": len(river_pairs)},
            "quota": 300,
            "note": "截断前先剔除光谱越界与退化走廊；配额仅限制写回条数",
        })
    pairs = land_pairs + river_pairs
    candidates = [pair[0] for pair in pairs]
    events = [pair[1] for pair in pairs]
    if river_summaries:
        try:
            river_release_features = [
                candidate for candidate in candidates
                if str((candidate.get("properties") or {}).get("channel")
                       or "") == "river"]
            river_note = _write_river_nrt_summary(
                river_summaries, dates[-1], features=river_release_features)
        except Exception as exc:  # noqa: BLE001
            river_note = {"status": "error", "error": str(exc)}
    run_id = _run_id(trigger_label)

    # FIX-4：先镜像 L1 再发布，使 manifest.slot_snapshot 完整可回滚。
    l1_info = None
    l1_error = None
    previous_l1 = None
    snapshot = None
    if candidates:
        try:
            from app import yantai_layers

            previous_l1 = (yantai_layers.read_registry()["slots"]
                           .get("L1_optical_change") or {}).get("active_version")
            analysis_sources = {str(item.get("source")) for item in diags
                                if item.get("source")}
            l1_source = ("earth-search" if "earth-search" in analysis_sources
                         else "cdse")
            l1_info = _commit_l1_from_payload(
                candidates, observations, source=l1_source,
                data_date=dates[0] if dates else str(_now().date()))
            snapshot = yantai_layers.snapshot()
            diags.append({"status": "l1_mirrored",
                          "slot": "L1_optical_change",
                          "version": l1_info.get("version")})
        except Exception as exc:  # noqa: BLE001
            l1_error = str(exc)
            diags.append({"status": "l1_mirror_failed", "error": l1_error})

    manifest_extra = {
        "analysis": {"aoi_count": len(cfg.aois), "dates": dates,
                     "diagnostics": diags,
                     "stage2_gate": harmonic_gate_status(),
                     "s2_scene_count": len(s2_triggers),
                     "deduplicated": deduped},
        "watch": {"source": watch_result.get("source"),
                  "source_degraded": watch_result.get("source_degraded"),
                  "counts": watch_result.get("counts"),
                  "errors": watch_result.get("errors")},
    }
    if snapshot:
        manifest_extra["slot_snapshot"] = snapshot
    if l1_info:
        manifest_extra["l1_mirror"] = {
            "slot": l1_info.get("slot"), "version": l1_info.get("version")}
    if river_note:
        manifest_extra["river_nrt"] = river_note
    result = yantai_release.publish(
        run_id=run_id, trigger=trigger_label, source_as_of=source_as_of,
        scenes=trigger, observations=observations, candidates=candidates,
        events=events, manifest_extra=manifest_extra,
    )
    if not result["ok"] and l1_info:
        # 发布门禁失败：有旧版本则回退指针；首次建槽则停用，避免残留未发布激活态。
        try:
            from app import yantai_layers

            if previous_l1:
                yantai_layers.activate("L1_optical_change", str(previous_l1))
                l1_error = (l1_error or "") + "；发布失败，L1 已回退"
            else:
                yantai_layers.deactivate_slot(
                    "L1_optical_change", "release_gate_failed")
                l1_error = (l1_error or "") + "；发布失败，首次建槽已停用"
        except Exception as exc:  # noqa: BLE001
            l1_error = f"{l1_error or ''}；L1 回退失败：{exc}"
    return {"ok": result["ok"], "status": "published" if result["ok"] else "gate_failed",
            "run_id": run_id, "candidates": len(candidates),
            "events": len(events), "observations": len(observations),
            "deduplicated": deduped,
            "s1_pending_insar": len([scene for scene in trigger
                                     if not _is_s2(scene)]),
            "l1": l1_info, "l1_error": l1_error,
            "river": river_note, "release": result}


def run_gee() -> dict:
    """GEE 模式：扫描 inbox 导出文件 → 导入 → 多源融合 → 发布。"""
    return _run_inbox_mode("gee", GEE_INBOX)


def run_gscloud_inbox() -> dict:
    return _run_inbox_mode("gscloud", GSCLOUD_INBOX)


def _batch_fingerprint(batch: Path) -> str:
    """批次内容指纹：相对路径 + 字节大小 + mtime，排除处理标记文件。"""
    digest = hashlib.sha256()
    skip = {".nrt_processed.json", ".layer_processed.json"}
    for path in sorted(batch.rglob("*")):
        if not path.is_file() or path.name in skip or path.name.startswith("."):
            continue
        rel = str(path.relative_to(batch)).replace("\\", "/")
        stat = path.stat()
        digest.update(f"{rel}\0{stat.st_size}\0{int(stat.st_mtime)}\n".encode())
    return digest.hexdigest()


def _read_processed_marker(batch: Path) -> dict:
    try:
        data = json.loads((batch / ".nrt_processed.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_processed_marker(batch: Path, payload: dict) -> None:
    try:
        (batch / ".nrt_processed.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def _discard_platform_run(base: Path, run_id: str) -> None:
    """回滚本次失败创建的平台运行目录及其注册记录。"""
    directory = base / run_id
    shutil.rmtree(directory, ignore_errors=True)
    try:
        runs = [record for record in multisource.list_runs(base)
                if str(record.get("run_id")) != run_id]
        multisource.write_json(multisource.registry_path(base), {"runs": runs})
    except Exception:  # noqa: BLE001
        pass


def _run_inbox_mode(mode: str, inbox: Path) -> dict:
    if not inbox.is_dir():
        return {"ok": True, "status": "no_inbox", "inbox": str(inbox)}
    batches = [p for p in inbox.iterdir() if p.is_dir() and any(p.rglob("*"))]
    if mode == "gscloud":
        # gscloud 常直接投递 .zip/.tar.gz；NRT 只扫目录，先收进批次目录，
        # 复用 _ingest_gscloud_batch 的解压与两阶段逻辑。
        suffixes = (".zip", ".tar", ".tar.gz", ".tgz")
        for path in list(inbox.iterdir()):
            if not path.is_file() or not path.name.lower().endswith(suffixes):
                continue
            holder = inbox / f".batch-{path.stem}"
            holder.mkdir(exist_ok=True)
            target = holder / path.name
            if not target.exists():
                path.replace(target)
            if holder not in batches:
                batches.append(holder)
    if not batches:
        return {"ok": True, "status": "no_new", "inbox": str(inbox)}
    batch = sorted(batches)[-1]
    fingerprint = _batch_fingerprint(batch)
    marker = _read_processed_marker(batch)
    if (marker.get("fingerprint") == fingerprint
            and marker.get("status") in ("published", "waiting_incomplete",
                                         "awaiting_review")):
        return {"ok": True, "status": "no_new",
                "detail": "批次无新增文件，跳过重复处理",
                "batch": str(batch)}
    run_id = f"{mode}-nrt-{_now().astimezone():%Y%m%d-%H%M%S}"
    platform_base = config.DATA / ("yantai_gee" if mode == "gee" else "yantai_gscloud")
    prev_snapshot = yantai_layers.snapshot()
    slot_ctx: dict = {}
    slot_changed: list[str] = []
    slot_notes: list[str] = []
    candidates = []
    events = []
    observations = []
    try:
        from app import yantai_layer_pipeline as layer_pipeline

        if mode == "gee":
            has_land = any(batch.rglob("candidates_land*.geojson"))
            rasters = sorted(batch.glob("*land_raster_*.tif"))
            if not has_land:
                if rasters:
                    # 栅格 → 候选自动衔接，避免把统计栅格当空批次。
                    from scripts import gee_land_raster_to_candidates

                    code = gee_land_raster_to_candidates.main(["--src", str(batch)])
                    has_land = any(batch.rglob("candidates_land*.geojson"))
                    if code != 0 and not has_land:
                        _write_processed_marker(batch, {
                            "fingerprint": fingerprint, "status": "failed",
                            "error": "land_raster_to_candidates 失败",
                            "at": _now().isoformat(timespec="seconds")})
                        return {"ok": False, "status": "raster_convert_failed",
                                "batch": str(batch)}
                else:
                    # 只有 manifest/river_observations：半成品批次，不建空目录。
                    _write_processed_marker(batch, {
                        "fingerprint": fingerprint,
                        "status": "waiting_incomplete",
                        "missing": ["candidates_land"],
                        "at": _now().isoformat(timespec="seconds")})
                    return {"ok": True, "status": "incomplete_batch",
                            "batch": str(batch),
                            "missing": ["candidates_land"]}
            try:
                # 复用槽位管线：标准化同一 run_id，并把 L1–L6 写入 8 槽位库。
                changed, notes = layer_pipeline._ingest_gee_batch(
                    batch,
                    ["L1_optical_change", "L2_dynamic_lulc", "L3_alphaearth_emb",
                     "L4_sar_insar", "L5_terrain_dem", "L6_history_night"],
                    "", run_id=run_id, context=slot_ctx)
                slot_changed = changed
                slot_notes.extend(notes)
            except Exception as exc:  # noqa: BLE001
                slot_notes.append(f"槽位入库失败：{exc}")
                slot_changed = slot_ctx.get("changed") or []
                if not (isinstance(slot_ctx.get("ingest_dir"), Path)
                        and slot_ctx["ingest_dir"].is_dir()):
                    _discard_platform_run(platform_base, run_id)
                    _write_processed_marker(batch, {
                        "fingerprint": fingerprint, "status": "failed",
                        "error": f"gee 槽位入库失败：{exc}",
                        "at": _now().isoformat(timespec="seconds")})
                    return {"ok": False, "status": "ingest_failed",
                            "batch": str(batch), "notes": slot_notes}
            ingest_dir = Path(slot_ctx.get("ingest_dir")
                              or (config.DATA / "yantai_gee" / run_id))
            src = ingest_dir / "candidates_land.geojson"
            candidates = multisource.read_json(src, {}).get("features") or []
            observations = (multisource.normalize_river_observation(
                multisource.read_json(ingest_dir / "river_observations.json", {})
            ).get("segments") or [])
        else:
            try:
                changed, notes = layer_pipeline._ingest_gscloud_batch(
                    batch, ["L7_highres_verify"], "",
                    run_id=run_id, context=slot_ctx)
                slot_changed = changed
                slot_notes.extend(notes)
            except Exception as exc:  # noqa: BLE001
                slot_notes.append(f"L7 入库失败：{exc}")
                slot_changed = slot_ctx.get("changed") or []
                if not (isinstance(slot_ctx.get("ingest_dir"), Path)
                        and slot_ctx["ingest_dir"].is_dir()):
                    _discard_platform_run(platform_base, run_id)
                    _write_processed_marker(batch, {
                        "fingerprint": fingerprint, "status": "failed",
                        "error": f"gscloud 摄取失败：{exc}",
                        "at": _now().isoformat(timespec="seconds")})
                    return {"ok": False, "status": "ingest_failed",
                            "batch": str(batch), "notes": slot_notes}
        if (mode == "gscloud" and not slot_changed
                and slot_ctx.get("status") == "awaiting_review"):
            # 阶段 A：切片与预标注入池，不移动发布指针，等人工判读。
            _write_processed_marker(batch, {
                "fingerprint": fingerprint, "status": "awaiting_review",
                "platform_run": run_id, "patches": slot_ctx.get("patches") or 0,
                "at": _now().isoformat(timespec="seconds")})
            return {"ok": True, "status": "awaiting_review",
                    "batch": str(batch), "platform_run": run_id,
                    "patches": slot_ctx.get("patches") or 0,
                    "slot_ingest": {"changed": [], "notes": slot_notes}}
    except Exception as exc:  # noqa: BLE001
        _discard_platform_run(platform_base, run_id)
        _write_processed_marker(batch, {
            "fingerprint": fingerprint, "status": "failed", "error": str(exc),
            "at": _now().isoformat(timespec="seconds")})
        return {"ok": False, "status": "ingest_error", "error": str(exc),
                "trace": traceback.format_exc()[-1200:]}

    # 融合最新平台运行
    try:
        from scripts import yantai_merge_multisource as merge
        merge_run = f"multisource-nrt-{_now().astimezone():%Y%m%d-%H%M%S}"
        old = (merge.GEE_BASE, merge.CDSE_BASE, merge.GSCLOUD_BASE,
               merge.EVIDENCE_DIR, merge.MULTI_BASE)
        merge.GEE_BASE = config.DATA / "yantai_gee"
        merge.CDSE_BASE = config.DATA / "yantai_cdse"
        merge.GSCLOUD_BASE = config.DATA / "yantai_gscloud"
        merge.EVIDENCE_DIR = config.DATA / "yantai_evidence"
        merge.MULTI_BASE = MULTI_BASE
        try:
            code = merge.main_with_args([
                "--run-id", merge_run, "--as-of", str(_now().date()), "--sync-db",
            ])
        finally:
            (merge.GEE_BASE, merge.CDSE_BASE, merge.GSCLOUD_BASE,
             merge.EVIDENCE_DIR, merge.MULTI_BASE) = old
        if code != 0:
            _discard_platform_run(platform_base, run_id)
            _write_processed_marker(batch, {
                "fingerprint": fingerprint, "status": "failed",
                "error": "multisource 融合失败",
                "at": _now().isoformat(timespec="seconds")})
            return {"ok": False, "status": "merge_failed", "batch": str(batch)}
        payload = multisource.read_json(
            config.DATA / "yantai_evidence" / "events_multisource.json", {})
        events = payload.get("display") or []
        candidates = [
            {"type": "Feature", "geometry": event.get("geometry"),
             "properties": {k: event.get(k) for k in
                            ("id", "area_ha", "center_lonlat", "observed_at",
                             "evidence_tier", "evidence_priority")}}
            for event in events if event.get("geometry")
        ]
    except Exception as exc:  # noqa: BLE001
        _discard_platform_run(platform_base, run_id)
        _write_processed_marker(batch, {
            "fingerprint": fingerprint, "status": "failed", "error": str(exc),
            "at": _now().isoformat(timespec="seconds")})
        return {"ok": False, "status": "merge_error", "error": str(exc),
                "trace": traceback.format_exc()[-1200:]}

    snapshot = yantai_layers.snapshot()
    manifest_extra: dict = {
        "batch": str(batch), "merge_run": merge_run,
        "slot_ingest": {"changed": slot_changed, "notes": slot_notes},
    }
    if snapshot:
        manifest_extra["slot_snapshot"] = snapshot
    release = yantai_release.publish(
        run_id=_run_id(mode), trigger=mode, source_as_of=str(_now().date()),
        scenes=[], observations=observations, candidates=candidates, events=events,
        manifest_extra=manifest_extra,
    )
    if not release["ok"]:
        # 门禁失败：槽位必须回到发布前状态，不能残留未发布激活版本。
        try:
            if prev_snapshot:
                yantai_layers.restore_snapshot(prev_snapshot)
            else:
                for slot in slot_changed:
                    yantai_layers.deactivate_slot(slot, "release_gate_failed")
        except Exception as exc:  # noqa: BLE001
            slot_notes.append(f"槽位回退失败：{exc}")
            for slot in slot_changed:
                if slot not in prev_snapshot:
                    try:
                        yantai_layers.deactivate_slot(slot, "release_gate_failed")
                    except Exception:  # noqa: BLE001
                        pass
        _discard_platform_run(platform_base, run_id)
        _write_processed_marker(batch, {
            "fingerprint": fingerprint, "status": "failed",
            "error": "发布门禁未通过",
            "at": _now().isoformat(timespec="seconds")})
        return {"ok": False, "status": "gate_failed", "batch": str(batch),
                "gate": release.get("gate"), "slot_ingest": manifest_extra["slot_ingest"]}
    _write_processed_marker(batch, {
        "fingerprint": _batch_fingerprint(batch), "status": "published",
        "run_id": release["run_id"], "platform_run": run_id,
        "at": _now().isoformat(timespec="seconds")})
    return {"ok": True, "status": "published", "run_id": release["run_id"],
            "platform_run": run_id, "candidates": len(candidates),
            "events": len(events), "slot_ingest": manifest_extra["slot_ingest"]}


def run_once(mode: str = "cdse", days: int | None = None) -> dict:
    mode = (mode or "cdse").strip().lower()
    if mode == "cdse":
        return run_cdse(days=days)
    if mode == "gee":
        return run_gee()
    if mode in ("gscloud", "gscloud-inbox"):
        return run_gscloud_inbox()
    if mode in ("open", "open-watch"):
        return run_open_watch()
    return {"ok": False, "status": "bad_mode", "mode": mode}


def run_open_watch(aoi: str = "mining_belt", as_of: str | None = None,
                   publish: bool = True) -> dict:
    """公开 Sentinel-2 缓存增量：逐期双确认 → 发布（Phase 5 稳态入口）。

    与 `scripts/yantai_quarry_watch.py` / `yantai_publish_open_watch.py`
    共用 `mining_watch.open_watch_job`，不重复实现判据。
    """
    try:
        from mining_watch import open_watch_job

        result = open_watch_job.run(aoi=aoi, as_of=as_of, publish=publish)
        release = result.get("release") or {}
        return {"ok": True, "status": "published" if release.get("ok") else "analyzed",
                "aoi": aoi, "events": result.get("events"),
                "excluded": result.get("excluded"),
                "run_id": release.get("run_id"),
                "gate": (release.get("gate") or {}).get("ok"),
                "release": release}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": "error", "aoi": aoi,
                "error": f"{type(exc).__name__}: {exc}"}
