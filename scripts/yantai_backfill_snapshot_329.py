"""方案2 第 1–2 步数据落地：329 条快照补字段并发布新版本。

不重跑河道检测（河道批次修复由方案 1 负责），只做**元数据回填**：
  1. 陆地 29 条用打标后的候选重新走 factor_mapper（含新 L4 低空间支撑门控），
     带 `degradation`、`data_quality_tags`、`valid_dates_count=null`；
  2. 河道 300 条沿用上一版本事件，补 `window_start/baseline_at/baseline_end/
     baseline_mode/images(status, scene_ids)` 与 `change_state/score_columns`；
  3. 河道 `images` 用修复后的逐景观测矩阵（scene_id 前 8 位回写日期）；
  4. 发布新不可变版本，`LATEST` 指向它；保留上一版本以便回滚。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_backfill_snapshot_329.py
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import yantai_release, yantai_layer_pipeline  # noqa: E402
from mining_watch import land_thresholds, layer_features, multisource  # noqa: E402
from scripts import yantai_merge_multisource as merge  # noqa: E402

THR = land_thresholds.load()
LAND_FILE = ROOT / "outputs" / "方案2_陆地重算_20261206" / "candidates_land_marked_degraded.geojson"
OUT_DIR = ROOT / "outputs" / "方案2_陆地重算_20261206"


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _enrich_legacy_event(event: dict, scene_index: dict,
                         aoi_by_id: dict[str, str],
                         segment_names: dict[str, str] | None = None) -> dict:
    """给沿用事件补时间/影像/变化状态字段（不重算证据分）。"""
    observed_at = str(event.get("observed_at") or "")[:10]
    window_start = str(event.get("window_start") or THR["target_start"])[:10]
    if not event.get("window_start"):
        event["window_start"] = window_start
    if not event.get("window_end"):
        event["window_end"] = observed_at
    if not event.get("baseline_at"):
        event["baseline_at"] = str(THR["baseline_start"])
    if not event.get("baseline_end"):
        event["baseline_end"] = str(THR["baseline_end"])
    if not event.get("baseline_mode"):
        event["baseline_mode"] = "same_season_baseline_window"
    if not event.get("window"):
        event["window"] = f"{event['window_start']} 至 {event['window_end']}"
    aoi = aoi_by_id.get(str(event.get("id"))) or event.get("aoi") or ""
    if not aoi and event.get("domain") == "river":
        label = str(event.get("subtitle") or "").split("·")[0].strip()
        for name, segment_id in (segment_names or {}).items():
            if name and (name in label or label.rstrip("河道") == name):
                aoi = segment_id
                break
    scene_ids, scene_date, gap_reason = merge._resolve_scene_ids(
        {"channel": event.get("domain"), "aoi": aoi}, scene_index, observed_at)
    if not scene_ids and event.get("domain") == "river":
        # 河道事件的 aoi 可能只在 layer_context/region 里；按 id 前缀兜底匹配。
        for segment_id, by_date in scene_index.items():
            if segment_id and segment_id in str(event.get("id") or ""):
                scene_ids = by_date.get(observed_at) or []
                if scene_ids:
                    scene_date = observed_at
                    gap_reason = None
                break
    images = event.get("images") if isinstance(event.get("images"), dict) else {}
    if not images.get("before") and not images.get("patches"):
        event["images"] = {
            "status": "ok" if scene_ids else "gap",
            "scene_ids": scene_ids,
            "patches": {},
        }
        if scene_ids:
            event["images"]["scene_date"] = scene_date
        else:
            event["images"]["gap_reason"] = gap_reason or (
                "候选链路未回传逐景 system:index；无本地场景清单可引用")
    event.setdefault("change_state", "归属未知")
    event.setdefault("change_state_note", "沿用历史事件，未重算变化状态")
    event.setdefault("score_columns", {
        "static_prior": None,
        "static_prior_note": "静态 AHP/灾害先验分未接入，写 null 不补 0",
        "dynamic_change": event.get("evidence_score"),
        "dynamic_change_note": "沿用上一版本证据排序分（未校准）",
    })
    return event


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="329 快照字段回填发布")
    parser.add_argument("--dry-run", action="store_true",
                        help="只计算并打印校验结果，不发布")
    args = parser.parse_args(argv)
    active = yantai_release.latest().get("active_run_id")
    if not active:
        raise SystemExit("没有活跃发布版本，无法回填")
    prev_dir = ROOT / "data" / "yantai_releases" / active
    prev_events = _read(prev_dir / "events_snapshot.json").get("items") or []
    candidates = _read(prev_dir / "candidates.geojson").get("features") or []
    observations = _read(prev_dir / "observations_delta.json").get("items") or []
    if len(prev_events) != 329:
        print(f"[warn] 上一版本事件数 {len(prev_events)} 不是 329，按实际条数回填",
              file=sys.stderr)

    layers = layer_features.active_layers(refresh=True)
    l1 = layers.get("L1_optical_change") or {}
    l1_dir = Path(l1.get("directory") or l1.get("dir") or "")
    obs_payload = multisource.read_json(l1_dir / "river_observations.json", {})
    segments = multisource.normalize_river_observation(obs_payload).get("segments") or []
    scene_index = merge._scene_index(segments)
    # 发布的 candidates.geojson 只保留精简属性；河道 aoi 从激活 L1 候选回填。
    river_aoi: dict[str, str] = {}
    river_candidates = multisource.read_json(
        l1_dir / "candidates_river.geojson", {}).get("features") or []
    for feature in river_candidates:
        props = feature.get("properties") or {}
        if props.get("id"):
            river_aoi[str(props["id"])] = str(props.get("aoi") or "")
    segment_names = {str(seg.get("name") or ""): str(seg.get("id") or "")
                     for seg in segments}

    land_features = (json.loads(LAND_FILE.read_text(encoding="utf-8")).get("features")
                     or []) if LAND_FILE.is_file() else []
    if not land_features:
        raise SystemExit(f"缺少打标陆地候选：{LAND_FILE}")
    as_of = max((str((f.get("properties") or {}).get("observed_at") or "")[:10]
                 for f in land_features), default="2026-12-03")
    land_events, _, _ = merge.fuse_candidates(
        land_features, [], as_of=as_of, layers=layers, observations=segments)
    land_by_id = {event["id"]: event for event in land_events}
    aoi_by_id = {str((feature.get("properties") or {}).get("id")): str(
        (feature.get("properties") or {}).get("aoi") or "")
        for feature in candidates}
    aoi_by_id.update({key: value for key, value in river_aoi.items() if value})

    merged: list[dict] = []
    replaced = 0
    for event in prev_events:
        if str(event.get("id") or "").startswith("GEE-L-") and event["id"] in land_by_id:
            merged.append(land_by_id[event["id"]])
            replaced += 1
        else:
            merged.append(_enrich_legacy_event(event, scene_index, aoi_by_id,
                                               segment_names))
    # 兜底：新增陆地事件（上一版本没有的 id）也加入，保证不丢。
    prev_ids = {str(e.get("id")) for e in prev_events}
    for event_id, event in land_by_id.items():
        if event_id not in prev_ids:
            merged.append(event)
            replaced += 1

    verification = _verify(merged)
    if args.dry_run:
        print(json.dumps({"prev": active, "dry_run": True,
                          "events": len(merged), **verification},
                         ensure_ascii=False, indent=2))
        return 0

    run_id = f"yt-nrt-{datetime.now():%Y%m%d-%H%M%S}-plan2-backfill"
    diff = yantai_layer_pipeline.compare_event_sets(active, merged, changed_slots=[])
    result = yantai_release.publish(
        run_id=run_id,
        trigger="plan2-snapshot-field-backfill",
        source_as_of=str(prev_events[0].get("observed_at") or THR["target_start"])[:10],
        scenes=[],
        observations=observations,
        candidates=candidates,
        events=merged,
        manifest_extra={
            "prev_run_id": active,
            "metadata_backfill": {
                "purpose": ("方案2：补 baseline_at/window_start/images 并给旧陆地候选打标；"
                            "不重跑河道检测"),
                "land_replaced": replaced,
                "land_total": len(land_events),
                "river_carried_over": sum(1 for e in merged
                                          if e.get("domain") == "river"),
                "threshold_config": THR["version"],
                "threshold_profile": THR["profile"],
            },
            "limitations": [
                "本版本为元数据回填：河道检测结果沿用上一版本，未重跑。",
                "旧陆地候选标记 degraded_threshold_mismatch_pending_recompute，"
                "valid_dates_count 置 null。",
                "InSAR 短基线（96 天）F10 封顶 0.33，不作年垂直沉降表述。",
            ],
        },
        extra_files={"diff_vs_prev.json": diff},
        sync_db=True,
    )
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "snapshot_backfill_verification.json").write_text(
        json.dumps({"prev_run_id": active, "run_id": run_id,
                    "publish_ok": result.get("ok"),
                    "gate": result.get("gate"), **verification},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"prev": active, "run_id": run_id,
                      "ok": result.get("ok"),
                      "events": len(merged), **verification},
                     ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


def _verify(events: list[dict]) -> dict:
    land = [e for e in events if str(e.get("id") or "").startswith("GEE-L-")]
    river = [e for e in events if e.get("domain") == "river"]
    def _tagged(event: dict) -> bool:
        return "degraded_threshold_mismatch_pending_recompute" in (
            event.get("data_quality_tags") or [])
    return {
        "land_count": len(land),
        "river_count": len(river),
        "baseline_at_missing": sum(1 for e in events if not e.get("baseline_at")),
        "window_start_missing": sum(1 for e in events if not e.get("window_start")),
        "images_gap": sum(1 for e in events
                          if (e.get("images") or {}).get("status") == "gap"),
        "images_gap_without_reason": sum(
            1 for e in events
            if (e.get("images") or {}).get("status") == "gap"
            and not (e.get("images") or {}).get("gap_reason")),
        "land_tagged": sum(1 for e in land if _tagged(e)),
        "land_valid_dates_null": sum(1 for e in land
                                     if (e.get("quality") or {}).get(
                                         "valid_dates_count") is None),
        "f10_full_score": sum(
            1 for e in events for f in (e.get("evidence_factors") or [])
            if str(f.get("id", "")).startswith("F10") and f.get("strength") == 1.0),
        "f10_low_support": sum(
            1 for e in events
            if ((e.get("sensor_quality") or {}).get("insar") or {}).get("status")
            == "low_spatial_support"),
    }


if __name__ == "__main__":
    raise SystemExit(main())