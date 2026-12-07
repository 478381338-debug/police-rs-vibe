"""方案 1：隔离重跑 2026-12-03 河道批次（不覆盖历史归档）。

输出到 data/yantai_river/rerun_20261203_clean/：
  candidates_river.geojson / candidates_<target>.geojson
  observations.json / manifest.json / health_report.json

验收硬条件（不通过即非零退出）：
  - 光谱指标全部落在物理区间；
  - 无 corridor_source=aoi_bbox；
  - 候选 ID 唯一数 == 候选总数。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config, yantai_nrt  # noqa: E402
from mining_watch import quality_gates  # noqa: E402
from mining_watch.settings import load_config  # noqa: E402

DAY = "2026-12-03"
OUT_DIR = config.DATA / "yantai_river" / "rerun_20261203_clean"


def _baseline_date(day: str) -> str:
    target = date.fromisoformat(day)
    return target.replace(year=target.year - 1).isoformat()


def _write(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                    encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", default=DAY)
    parser.add_argument("--aoi", action="append", default=None,
                        help="只跑指定 AOI 短码；默认全部 river_sand AOI")
    args = parser.parse_args()

    cfg = load_config()
    # 本机 GDAL 的 Schannel 读不了含中文的工作区证书路径，按既有方案启用本地隧道。
    yantai_nrt._ensure_transport()
    river_keys = [key for key, kind in cfg.aoi_types.items()
                  if str(kind) == "river_sand"]
    if args.aoi:
        river_keys = [key for key in river_keys if key in set(args.aoi)]
    if not river_keys:
        print("没有 river_sand AOI", file=sys.stderr)
        return 2

    all_candidates: list[dict] = []
    observations: list[dict] = []
    diagnostics: list[dict] = []
    for key in river_keys:
        aoi = cfg.aois[key]
        print(f"[{key}] 重跑 {args.day} ...", file=sys.stderr)
        candidates, obs, _events, diag = yantai_nrt._analyze_aoi(aoi, args.day, cfg)
        river = [f for f in candidates
                 if str((f.get("properties") or {}).get("channel")) == "river"]
        all_candidates.extend(river)
        observations.extend(obs)
        diagnostics.append(diag)
        print(f"[{key}] 候选 {len(river)}，状态 "
              f"{diag.get('status')}，走廊 {diag.get('corridor_source')}",
              file=sys.stderr)

    kept, report = quality_gates.filter_features(all_candidates)
    duplicates = quality_gates.duplicate_ids(kept)
    counts = {target: sum(1 for f in kept
                          if (f.get("properties") or {}).get("target") == target)
              for target in ("sand", "encroach", "water_anomaly")}
    corridor_sources = sorted({str((f.get("properties") or {}).get("corridor_source"))
                               for f in kept})
    manifest = {
        "run_id": "rerun_20261203_clean",
        "platform": "river",
        "status": "accepted" if not duplicates and not report["rejected_count"] else "rejected",
        "as_of": args.day,
        "target_date": args.day,
        "baseline_date": _baseline_date(args.day),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "batch_status": "clean",
        "crs": {"display": "EPSG:4326", "analysis": "EPSG:32651"},
        "counts": {"total": len(kept), **counts},
        "unique_ids": len({str((f.get("properties") or {}).get("id")) for f in kept}),
        "corridor_sources": corridor_sources,
        "health_gate": report,
        "duplicate_ids": duplicates,
        "observations": observations,
        "diagnostics": diagnostics,
        "scale_offset": {
            "sentinel2": "Earth Search L2A 反射率 0~1；PB>=04.00 已按 BOA_ADD_OFFSET 归一"
        },
        "limitations": [
            "隔离重跑批次，未覆盖历史发布；验收通过后才允许切换。",
            "候选是物理变化线索，不是违法概率。",
            "缺口河段显式记录 gap_no_corridor，不回退 AOI 矩形框。",
        ],
    }

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    _write(OUT_DIR / "candidates_river.geojson", {
        "type": "FeatureCollection", "name": "candidates_river",
        "features": kept})
    for target in ("sand", "encroach", "water_anomaly"):
        _write(OUT_DIR / f"candidates_{target}.geojson", {
            "type": "FeatureCollection", "name": f"candidates_{target}",
            "features": [f for f in kept
                         if (f.get("properties") or {}).get("target") == target]})
    _write(OUT_DIR / "observations.json", {"items": observations})
    _write(OUT_DIR / "health_report.json", report)
    _write(OUT_DIR / "manifest.json", manifest)

    print(json.dumps({key: manifest[key] for key in
                      ("status", "counts", "unique_ids", "corridor_sources")},
                     ensure_ascii=False, indent=1))
    failed = bool(duplicates or report["rejected_count"])
    if any(source != "river_line" for source in corridor_sources):
        failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())