"""Stage 2 A/B：同一目标日、同一 AOI，对比 same_date 与 harmonic 基线。

直接调用 `app.yantai_nrt._analyze_aoi`，绕过增量监听状态，不写正式发布包；
结果落到 data/yantai_stage2/<date>/<mode>/，再交给 yantai_stage2_eval.py。

用法：
  # 谐波包到位后，先跑 same-date，再跑 harmonic
  .venv\\Scripts\\python.exe scripts/yantai_stage2_ab.py --date 2026-12-03
  # 只跑其中一种
  ... --mode same-date
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_AOIS = ("zhaoyuan", "laizhou", "longkou", "penglai", "qixia", "A_control")


def _run_mode(mode: str, date: str, aois: list[str], out_root: Path) -> dict:
    os.environ["POLICE_YANTAI_INCLUDE_CONTROL"] = "1"
    if mode == "same-date":
        os.environ["POLICE_YANTAI_DISABLE_HARMONIC"] = "1"
    else:
        os.environ.pop("POLICE_YANTAI_DISABLE_HARMONIC", None)

    from app import yantai_nrt
    from mining_watch.settings import load_config

    cfg = load_config()
    selected = [cfg.aois[key] for key in aois if key in cfg.aois]
    missing = sorted(set(aois) - {aoi.key for aoi in selected})
    if missing:
        raise SystemExit(f"配置缺少 AOI：{','.join(missing)}")

    yantai_nrt._ensure_transport()
    candidates: list[dict] = []
    events: list[dict] = []
    observations: list[dict] = []
    diags: list[dict] = []
    for aoi in selected:
        aoi_candidates, aoi_obs, aoi_events, diag = yantai_nrt._analyze_aoi(
            aoi, date, cfg)
        candidates.extend(aoi_candidates)
        observations.extend(aoi_obs)
        events.extend(aoi_events)
        diags.append(diag)
        print(f"[{mode}] {aoi.key}: candidates={len(aoi_candidates)} "
              f"detector={diag.get('detector')} status={diag.get('status')}",
              flush=True)

    directory = out_root / mode
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "candidates.geojson").write_text(json.dumps(
        {"type": "FeatureCollection", "features": candidates},
        ensure_ascii=False), encoding="utf-8")
    (directory / "events_snapshot.json").write_text(json.dumps(
        {"items": events, "generated_at": datetime.now().astimezone().isoformat()},
        ensure_ascii=False), encoding="utf-8")
    (directory / "observations.json").write_text(json.dumps(
        {"items": observations}, ensure_ascii=False), encoding="utf-8")
    (directory / "diag.json").write_text(json.dumps(
        {"mode": mode, "date": date, "aois": aois, "diags": diags},
        ensure_ascii=False, indent=2), encoding="utf-8")
    detectors: dict[str, int] = {}
    for diag in diags:
        key = str(diag.get("detector") or "unknown")
        detectors[key] = detectors.get(key, 0) + 1
    print(f"[{mode}] 完成：{len(candidates)} 候选，detector={detectors}", flush=True)
    return {"directory": str(directory), "candidates": len(candidates),
            "events": len(events), "detectors": detectors}


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 2 same-date / harmonic A/B")
    parser.add_argument("--date", required=True, help="目标日 YYYY-MM-DD")
    parser.add_argument("--mode", choices=["both", "same-date", "harmonic"],
                        default="both")
    parser.add_argument("--aois", default=",".join(DEFAULT_AOIS))
    parser.add_argument("--out", type=Path,
                        default=ROOT / "data" / "yantai_stage2")
    args = parser.parse_args()

    aois = [part.strip() for part in args.aois.split(",") if part.strip()]
    out_root = args.out / args.date
    modes = ["same-date", "harmonic"] if args.mode == "both" else [args.mode]
    summary = {"date": args.date, "aois": aois, "runs": {}}
    for mode in modes:
        summary["runs"][mode] = _run_mode(mode, args.date, aois, out_root)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("下一步：python scripts/yantai_stage2_eval.py "
          f"--baseline-run {out_root}/same-date --harmonic-run {out_root}/harmonic "
          f"--out {out_root}/report")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())