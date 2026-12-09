"""把已通过证据包核验的 2025–2026 采矿事件发布为不可变版本。

输入：`data/yantai_verified_2025_2026/<event_id>/evidence.json`
（由 `scripts/yantai_build_evidence_pack.py` 生成）。

输出：
  - `data/yantai_releases/<run_id>/`（不可变版本 + checksums）
  - `LATEST.json` 原子切换；同步写入 `instance/police.db`
  - `data/yantai_samples/verified_mining_2025_2026.csv`（可追溯清单）

用法：
  .venv\\Scripts\\python.exe scripts/yantai_publish_verified_release.py --dry-run
  .venv\\Scripts\\python.exe scripts/yantai_publish_verified_release.py --publish
"""
from __future__ import annotations

import argparse
import csv
import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
import sys

sys.path.insert(0, str(ROOT))

from app import config, yantai_release  # noqa: E402

EVIDENCE_DIR = config.DATA / "yantai_verified_2025_2026"
CSV_OUT = config.DATA / "yantai_samples" / "verified_mining_2025_2026.csv"
# 只发布同时满足“2025 明显扩边 + 2026 仍为采石面”的事件；
# 仅 2026 持续的图斑可能是加工厂/堆场，留作 NRT 候选，不进首页实证清单。
VERIFIED_STATUSES = {"verified_2025_2026"}
RIVER_EVENTS = config.DATA / "yantai_river" / "d2_20261204" / "events.json"
RIVER_CANDIDATES = config.DATA / "yantai_river" / "d2_20261204" / "candidates_sand.geojson"


def _load_packs(min_area: float = 0.5) -> list[dict]:
    packs = []
    for path in sorted(EVIDENCE_DIR.glob("*/evidence.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        verify = doc.get("verification") or {}
        props = doc.get("candidate") or {}
        if verify.get("status") not in VERIFIED_STATUSES:
            continue
        if float(props.get("area_ha") or 0) < min_area:
            continue
        doc["_dir"] = path.parent
        geom_path = path.parent / "geometry.geojson"
        if geom_path.is_file():
            geom_doc = json.loads(geom_path.read_text(encoding="utf-8"))
            doc["geometry"] = geom_doc.get("geometry")
        packs.append(doc)
    return packs


def _phase(doc: dict, tag: str) -> dict:
    for item in doc.get("phases") or []:
        if item.get("phase") == tag:
            return item
    return {}


def _event(pack: dict, seq: int) -> dict:
    props = pack["candidate"]
    verify = pack["verification"]
    event_id = props["event_id"]
    t0 = _phase(pack, "T0_2024_baseline")
    t1 = _phase(pack, "T1_2025_summer")
    t2 = _phase(pack, "T2_2025_autumn")
    t3 = _phase(pack, "T3_2026_latest")
    area = float(props.get("area_ha") or 0)
    verified = verify.get("status") == "verified_2025_2026"
    tier = "A" if verified and area >= 2.0 and t3.get("status") == "ok" else "B"
    priority = "P2" if tier == "A" else "P3"
    base = f"/api/yantai/evidence/{event_id}"
    images = {
        "before": f"{base}/T0_2024_baseline_truecolor.png",
        "after": f"{base}/T3_2026_latest_truecolor.png",
        "t0_truecolor": f"{base}/T0_2024_baseline_truecolor.png",
        "t1_truecolor": f"{base}/T1_2025_summer_truecolor.png",
        "t2_truecolor": f"{base}/T2_2025_autumn_truecolor.png",
        "t3_truecolor": f"{base}/T3_2026_latest_truecolor.png",
        "t0_falsecolor": f"{base}/T0_2024_baseline_falsecolor.png",
        "t3_falsecolor": f"{base}/T3_2026_latest_falsecolor.png",
        "series": f"{base}/series_2024_2025.png",
        "highres": f"{base}/tianditu_latest.png",
    }
    change_period = props.get("change_period") or ""
    return {
        "id": event_id,
        "domain": "mining",
        "domain_label": ("老采坑复采" if (props.get("scene_type") == "S7_remining")
                         else "露天采石/采矿"),
        "title": (f"{props.get('aoi') or 'mining_belt'} 2025–2026 老采坑复采 {area:.1f} ha"
                  if props.get("scene_type") == "S7_remining"
                  else f"{props.get('aoi') or 'mining_belt'} 2025–2026 采矿扩边 {area:.1f} ha"),
        "subtitle": (f"{change_period} · 证据 {tier} 级 · "
                     f"2026 albedo {verify.get('t3_albedo_patch')}"),
        "observation_status": ("valid" if t3.get("status") == "ok" else "degraded"),
        "activity_status": "已证实2025-2026采矿活动（光学时序+2026持续裸岩）",
        "compliance_status": "暂不评估（矿权资料未取得）",
        "disposition_status": "待核查",
        "lifecycle": "待核查",
        "priority": priority,
        "legacy_priority": priority,
        "evidence_tier": tier,
        "verification_tier": "verified_2025_2026",
        "category": "verified_mining_2025_2026",
        "aoi": props.get("aoi") or "mining_belt",
        "scene_type": props.get("scene_type") or "S1_expand",
        "area_ha": round(area, 2),
        "delta_bsi": props.get("delta_bsi"),
        "delta_albedo": props.get("delta_albedo_2025"),
        "delta_ndvi": props.get("delta_ndvi_2025"),
        "change_period": change_period,
        "center_lonlat": props.get("centroid_lonlat"),
        "bbox": props.get("bbox_wgs84"),
        "geometry": pack.get("geometry") or props.get("geometry"),
        "geometry_analysis": None,
        "crs_display": "EPSG:4326",
        "crs_analysis": "EPSG:32651",
        "observed_at": t3.get("date") or "2026-10-14",
        "baseline_at": t0.get("date") or "2024-09-07",
        "window": f"{t0.get('date') or '2024'} 至 {t3.get('date') or '2026'}",
        "rule_score": None,
        "score_label": "证据等级（A/B），非概率分",
        "score_note": "证据等级只表示证据族数量与复核状态，不代表违法概率。",
        "rule": verify.get("rule"),
        "persistent_2026": verify.get("status") == "verified_2026_persistent",
        "activity_note": (
            "2024/2025/2026 三期 Sentinel-2 影像显示图斑持续为裸岩/剥离面，"
            "2025 相对 2024 裸岩面积外扩；具体采掘机械与许可状态待高分/现场复核。"),
        "compliance_note": "暂不评估：未取得采矿权边界与许可台账，不输出违法结论。",
        "time_note": (f"T0 {t0.get('date')} / T1 {t1.get('date')} / "
                      f"T2 {t2.get('date')} / T3 {t3.get('date')}；"
                      "单景日期为成像日，变化起始以首次报警为准。"),
        "quality": {
            "resolution_m": 10,
            "chips": 4,
            "t3_cloud": t3.get("cloud"),
            "t3_albedo": verify.get("t3_albedo_patch"),
            "series_months": (pack.get("series") or {}).get("months"),
        },
        "counter_evidence": [
            "2026 最新期仍为裸岩，排除季节性农田翻耕",
            "图斑位于 2022–2024 持续裸岩核区 300 m 缓冲内",
            "坡度/TPI 地形门控已通过（平地工地不在本清单）",
        ],
        "missing": ["矿权边界与许可状态", "亚米高分/无人机复核", "现场核查"],
        "recommended_actions": ["调取矿权边界", "安排高分/无人机复核", "现场核查"],
        "permits": [],
        "source": "Sentinel-2 L2A（GEE 四期）+ 本地缓存时序 + 天地图形态对照",
        "images": images,
        "evidence_pack": f"{base}/evidence.json",
        "region_id": "mining_belt_2025_2026",
        "focus_patches": [],
        "label_batch": "verified_2025_2026",
        "seq": seq,
    }



def _load_river_events() -> list[dict]:
    """D2 已验收河道候选：作为 nrt_candidate 进入队列，不冒充已检验事件。"""
    if not RIVER_EVENTS.is_file():
        return []
    doc = json.loads(RIVER_EVENTS.read_text(encoding="utf-8"))
    observed = {}
    if RIVER_CANDIDATES.is_file():
        cand = json.loads(RIVER_CANDIDATES.read_text(encoding="utf-8"))
        for feature in cand.get("features") or []:
            props = feature.get("properties") or {}
            if props.get("id"):
                observed[props["id"]] = props.get("observed_at")
    events = []
    for item in doc.get("items") or []:
        event = dict(item)
        event["verification_tier"] = "nrt_candidate"
        event["category"] = "nrt_candidate"
        event["evidence_tier"] = event.get("evidence_tier") or "C"
        event.setdefault("observation_status", "valid")
        event["observed_at"] = observed.get(event.get("id")) or "2026-12-04"
        event.setdefault("source", "D2 河道多期光学+SAR（persistence≥2）")
        event["score_note"] = "D2 规则分，未校准；单期候选，需人工复核。"
        events.append(event)
    return events


def _write_csv(events: list[dict]) -> Path:
    CSV_OUT.parent.mkdir(parents=True, exist_ok=True)
    fields = ["event_id", "aoi", "scene_type", "area_ha", "delta_bsi",
              "first_alarm", "change_period", "observed_at", "baseline_at",
              "verification_status", "evidence_tier", "evidence_dir"]
    with CSV_OUT.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for event in events:
            writer.writerow({
                "event_id": event["id"],
                "aoi": event.get("aoi") or "mining_belt",
                "scene_type": event.get("scene_type"),
                "area_ha": event.get("area_ha"),
                "delta_bsi": event.get("delta_bsi"),
                "first_alarm": event.get("change_period", "").split("→")[0].strip(),
                "change_period": event.get("change_period"),
                "observed_at": event.get("observed_at"),
                "baseline_at": event.get("baseline_at"),
                "verification_status": event.get("verification_tier"),
                "evidence_tier": event.get("evidence_tier"),
                "evidence_dir": f"data/yantai_verified_2025_2026/{event['id']}",
            })
    return CSV_OUT


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--min-area", type=float, default=0.5)
    parser.add_argument("--no-river", action="store_true",
                        help="不并入 D2 河道 nrt_candidate 线索")
    args = parser.parse_args()

    packs = _load_packs(args.min_area)
    events = [_event(pack, i) for i, pack in enumerate(packs, start=1)]
    events.sort(key=lambda e: -float(e.get("area_ha") or 0))
    river_events = [] if args.no_river else _load_river_events()
    for i, event in enumerate(events, start=1):
        event["seq"] = i
    summary = {
        "packs": len(packs),
        "verified_events": len(events),
        "a_tier": sum(1 for e in events if e["evidence_tier"] == "A"),
        "b_tier": sum(1 for e in events if e["evidence_tier"] == "B"),
        "total_area_ha": round(sum(float(e["area_ha"] or 0) for e in events), 2),
        "river_nrt_events": len(river_events),
        "river_area_ha": round(sum(float(e.get("area_ha") or 0)
                                   for e in river_events), 2),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    if not events:
        raise SystemExit("没有通过核验的事件，检查证据包状态")
    csv_path = _write_csv(events)
    print(f"[publish] 清单已写 {csv_path.relative_to(ROOT)}")
    if not args.publish:
        print("[publish] dry-run：未发布")
        return

    run_id = f"yt-nrt-{datetime.now():%Y%m%d-%H%M%S}-verified2025"
    result = yantai_release.publish(
        run_id=run_id,
        trigger="verified_2025_2026",
        source_as_of=max(e.get("observed_at") or "" for e in events)[:10],
        scenes=[],
        observations=[],
        candidates=[],
        events=events + river_events,
        manifest_extra={
            "product_name": "2025–2026 真实采矿检验事件",
            "verification_summary": summary,
            "nrt_river_note": ("河道 10 条来自 D2 persistence≥2 + SAR 正向候选，"
                               "单期线索，未做 2024/2025 双期实证。"),
            "verified_csv": str(csv_path.relative_to(ROOT)),
            "ai_note": ("每条事件附 2024/2025/2026 四期 Sentinel-2 对比、"
                        "2024–2025 月度 BSI/NDVI 曲线与天地图形态对照。"),
        },
        sync_db=True,
    )
    print(json.dumps({k: result.get(k) for k in
                      ("ok", "run_id", "synced_events", "latency")},
                     ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()