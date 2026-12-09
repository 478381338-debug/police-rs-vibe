"""执行方案 §4 八项硬指标验收（A1–A8）。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_open_watch_acceptance.py \\
      --aoi mining_belt --run-id <run_id> --case-id <case_id>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--aoi", default="mining_belt")
    parser.add_argument("--negative-aoi", default="A_control")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--case-id", default="")
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    from app import yantai_release, warning_store
    from mining_watch import open_s2_cache as osc

    cache_dir = ROOT / "data" / "yantai_open_cache" / args.aoi
    out_dir = ROOT / "data" / "yantai_open_watch" / args.aoi
    neg_dir = ROOT / "data" / "yantai_open_watch" / args.negative_aoi
    manifest = osc.load_manifest(cache_dir)
    scenes = manifest["scenes"]
    summary = json.loads((out_dir / f"quarry_summary_{args.aoi}.json")
                         .read_text(encoding="utf-8"))
    events = json.loads((out_dir / f"quarry_events_{args.aoi}.geojson")
                        .read_text(encoding="utf-8")).get("features") or []

    checks: dict[str, dict] = {}

    # A1 公开取数与离线复现
    years = sorted({int(s["year"]) for s in scenes})
    sha_ok = all(len(str(s.get("sha256") or "")) == 64
                 and (cache_dir / s["chip"]).is_file() for s in scenes)
    hrefs_ok = all(s.get("asset_hrefs") and s["asset_hrefs"].get("red")
                   for s in scenes)
    checks["A1"] = {
        "pass": years == [2022, 2023, 2024, 2025, 2026] and sha_ok and hrefs_ok,
        "years": years, "scenes": len(scenes),
        "chip_sha256_ok": sha_ok, "asset_hrefs_ok": hrefs_ok,
        "offline_source": "mining_watch.open_s2_cache 只读本地 chip，无网络调用",
    }

    # A2 辐射口径一致性
    # 按年流式合成，避免一次加载全部景（服务器 1.6 GB 内存也够用）。
    comps = {}
    for year in years:
        subset = [s for s in scenes if int(s.get("year") or 0) == year]
        comps[year] = osc.annual_composite(osc.stack_scenes(cache_dir, subset), year)
    drift = osc.stable_drift(comps)
    import math as _math

    _albedo_drift = drift.get("albedo")
    checks["A2"] = {
        "pass": (_albedo_drift is not None and _math.isfinite(float(_albedo_drift))
                 and float(_albedo_drift) < 0.02),
        "reflectance_median_drift": drift,
        "limit": 0.02,
        "scale_modes": sorted({str(s.get("scale_mode")) for s in scenes}),
    }

    # A3 逐像元质控与抗误报
    neg_summary = {}
    neg_events = []
    if (neg_dir / f"quarry_summary_{args.negative_aoi}.json").is_file():
        neg_summary = json.loads((neg_dir / f"quarry_summary_{args.negative_aoi}.json")
                                 .read_text(encoding="utf-8"))
        neg_events = json.loads((neg_dir / f"quarry_events_{args.negative_aoi}.geojson")
                                .read_text(encoding="utf-8")).get("features") or []
    water_excluded = [e for e in summary.get("excluded") or []
                      if e.get("exclusion_reason") == "water_fluctuation_excluded"]
    checks["A3"] = {
        "pass": len(neg_events) == 0,
        "negative_aoi": args.negative_aoi,
        "negative_events": len(neg_events),
        "negative_excluded": len(neg_summary.get("excluded") or []),
        "water_fluctuation_excluded": len(water_excluded),
        "terrain_flat_excluded": sum(
            1 for e in summary.get("excluded") or []
            if e.get("exclusion_reason") == "terrain_flat"),
    }

    # A4 真实时序双确认
    bad = []
    for feature in events:
        p = feature["properties"]
        d1, d2 = str(p.get("first_alarm_date") or ""), str(p.get("confirmed_date") or "")
        if not (len(d1) == 10 and len(d2) == 10):
            bad.append(p["event_id"])
            continue
        span = (__import__("datetime").date.fromisoformat(d2)
                - __import__("datetime").date.fromisoformat(d1)).days
        if span < 15 or int(p.get("confirm_count") or 0) < 2 \
                or float(p.get("valid_ratio_latest") or 0) < 0.7:
            bad.append(p["event_id"])
    checks["A4"] = {"pass": bool(events) and not bad, "events": len(events),
                    "violations": bad,
                    "min_confirm_count": min((int(f["properties"]["confirm_count"])
                                              for f in events), default=0)}

    # A5 面积与几何一致性
    rel = [float(f["properties"]["area_rel_error"]) for f in events]
    checks["A5"] = {"pass": bool(rel) and max(rel) < 0.005,
                    "max_area_rel_error": max(rel) if rel else None,
                    "limit": 0.005,
                    "multipart_events": sum(
                        1 for f in events
                        if f["geometry"]["type"] == "MultiPolygon")}

    # A6 幂等与去重（dry-run 零写入由外部哈希验证，这里校验事件 ID 唯一）
    ids = [f["properties"]["event_id"] for f in events]
    checks["A6"] = {"pass": len(ids) == len(set(ids)),
                    "unique_event_ids": len(set(ids)), "events": len(ids)}

    # A7 发布门禁与完整性
    active = yantai_release.latest().get("active_run_id")
    run_id = args.run_id or active
    directory = yantai_release.RELEASE_BASE / str(run_id)
    checks_ok, checksum_errors = (yantai_release.verify_checksums(directory)
                                  if directory.is_dir() else (False, ["版本目录不存在"]))
    release = (yantai_release.get_release(run_id) if directory.is_dir() else {})
    gate = release.get("gate") or {}
    synced_ids = [e.get("id") for e in warning_store.list_warning_events()
                  if e.get("run_id") == run_id]
    checks["A7"] = {
        "pass": bool(directory.is_dir()) and checks_ok and bool(gate.get("ok"))
        and active == run_id and len(synced_ids) >= 1,
        "run_id": run_id, "active_run_id": active,
        "gate_ok": gate.get("ok"), "checksums_ok": checks_ok,
        "checksum_errors": checksum_errors[:5],
        "warning_events_in_db": len(synced_ids),
    }

    # A8 案件全链闭环
    case_id = args.case_id
    chain = {}
    timeline = {}
    if not case_id:
        for event in events:
            from app import warning_store as ws
            case = ws.get_case_by_warning_event(event["properties"]["event_id"])
            if case:
                case_id = case["id"]
                break
    if case_id:
        from app import case_store
        admin = case_store.user_by_username("admin")
        chain = case_store.evidence_chain_report(case_id, admin, deep=True)
        event_id = None
        for event in events:
            case = warning_store.get_case_by_warning_event(
                event["properties"]["event_id"])
            if case and case["id"] == case_id:
                event_id = event["properties"]["event_id"]
                break
        if event_id:
            timeline = warning_store.event_timeline(event_id, admin)
    items = chain.get("items") or []
    checks["A8"] = {
        "pass": bool(chain.get("valid"))
        and all(bool(i.get("file_ok")) for i in items)
        and bool((timeline.get("case") or {}).get("id")),
        "case_id": case_id,
        "chain_valid": chain.get("valid"),
        "files_ok": all(bool(i.get("file_ok")) for i in items) if items else False,
        "timeline_case_status": (timeline.get("case") or {}).get("status"),
        "chain_summary": chain.get("chain"),
    }

    result = {"generated_at": __import__("datetime").datetime.now().isoformat(
        timespec="seconds"), "aoi": args.aoi, "run_id": run_id,
        "checks": checks,
        "all_pass": all(v.get("pass") for v in checks.values())}
    out = Path(args.out) if args.out else out_dir / "acceptance.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=1))
    if not result["all_pass"]:
        raise SystemExit(4)


if __name__ == "__main__":
    main()