"""Phase 2 CLI：从本地公开缓存重算疑似采石扩边事件。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_quarry_watch.py --aoi mining_belt
  ... --aoi mining_belt --as-of 2026-10-31 --evidence
  ... --aoi A_control --out data/yantai_open_watch/A_control
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch.quarry_watch import Detector, Settings  # noqa: E402

CACHE_BASE = ROOT / "data" / "yantai_open_cache"
OUT_BASE = ROOT / "data" / "yantai_open_watch"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--aoi", default="mining_belt")
    parser.add_argument("--cache", default="")
    parser.add_argument("--out", default="")
    parser.add_argument("--as-of", default="")
    parser.add_argument("--evidence", action="store_true")
    parser.add_argument("--no-previews", action="store_true")
    parser.add_argument("--max-evidence", type=int, default=10)
    parser.add_argument("--min-area-ha", type=float, default=0.5)
    args = parser.parse_args()

    cache_dir = Path(args.cache) if args.cache else CACHE_BASE / args.aoi
    out_dir = Path(args.out) if args.out else OUT_BASE / args.aoi
    settings = Settings(min_area_ha=args.min_area_ha)
    detector = Detector(cache_dir=cache_dir, settings=settings,
                        as_of=args.as_of or None)
    results = detector.detect()
    out_dir.mkdir(parents=True, exist_ok=True)
    events_path = out_dir / f"quarry_events_{args.aoi}.geojson"
    events_path.write_text(json.dumps(
        {"type": "FeatureCollection", "name": events_path.stem,
         "features": results["events"]}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    summary = dict(results["summary"])
    summary["events_file"] = str(events_path.relative_to(ROOT))
    observations = [{
        "date": c["date"],
        "scene_ids": c["scene_ids"],
        "valid_ratio": round(float(c["valid_ratio"]), 4),
        "status": "valid" if c["valid_ratio"] >= 0.7 else "degraded",
    } for c in results["candidates"]]
    obs_path = out_dir / f"quarry_observations_{args.aoi}.json"
    obs_path.write_text(json.dumps({"aoi": args.aoi, "items": observations},
                                   ensure_ascii=False, indent=1), encoding="utf-8")
    summary["observations_file"] = str(obs_path.relative_to(ROOT))
    summary_path = out_dir / f"quarry_summary_{args.aoi}.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                            encoding="utf-8")
    evidence = None
    if args.evidence and results["events"]:
        evidence = detector.write_evidence(results, out_dir / "evidence",
                                           max_events=args.max_evidence)
        if not args.no_previews:
            try:
                evidence["previews"] = detector.write_10m_previews(
                    results, out_dir / "evidence", max_events=args.max_evidence)
            except Exception as exc:  # 预览失败不阻断发布，但显式记录
                evidence["previews"] = {"error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps({
        "events": len(results["events"]),
        "excluded": len(results["excluded"]),
        "events_file": str(events_path.relative_to(ROOT)),
        "summary_file": str(summary_path.relative_to(ROOT)),
        "observations_file": str(obs_path.relative_to(ROOT)),
        "evidence": evidence,
        "top": [{k: f["properties"][k] for k in
                 ("event_id", "area_ha", "first_alarm_date", "confirmed_date",
                  "confirm_count", "evidence_tier", "priority")}
                for f in results["events"][:10]],
    }, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()