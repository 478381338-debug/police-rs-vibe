"""把带 `low_spatial_support` 门控的 InSAR F10 结果发布到 L4 槽位。

对应《方案2》第 3 步第 2 条：F10 必须带 `valid_pixel_count` 与 `span_days`；
有效相干像元 ≤2 或跨度 <180 天时封顶 0.33，并明确“短基线 LOS 视线向
位移速率估算”，不得输出年垂直沉降表述。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_insar_publish_support.py \
      --run cdse-20261206-insar-support
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import yantai_layers  # noqa: E402

CDSE_BASE = ROOT / "data" / "yantai_cdse"


def _summary(items: dict) -> dict:
    return {
        "candidates": len(items),
        "full_score": sum(1 for item in items.values()
                          if item.get("strength") == 1.0),
        "low_spatial_support": sum(1 for item in items.values()
                                   if item.get("low_spatial_support")),
        "valid_lt_3px": sum(1 for item in items.values()
                            if int(item.get("valid_pixel_count") or 0) <= 2),
        "span_days": sorted({item.get("span_days") for item in items.values()
                             if item.get("span_days") is not None}),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="发布带空间支撑门控的 InSAR F10")
    parser.add_argument("--run", default="cdse-20261206-insar-support")
    args = parser.parse_args(argv)

    run_dir = CDSE_BASE / args.run
    payload_path = run_dir / "insar_f10.json"
    if not payload_path.is_file():
        raise SystemExit(f"缺少 {payload_path}")
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    items = payload.get("items") or {}
    run_manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    insar_meta = run_manifest.get("insar") or {}
    summary = _summary(items)

    files = {"insar_f10.json": payload_path}
    for name in ("insar_los_vel_utm32651.tif", "insar_coherence_utm32651.tif"):
        path = run_dir / name
        if path.is_file():
            files[name] = path
    manifest = {
        "source": "cdse",
        "data_date": str(run_manifest.get("as_of") or "2026-02-16")[:10],
        "crs": {"display": "EPSG:4326", "analysis": "EPSG:32651"},
        "scale_offset": "本层不涉及反射率换算",
        "derived_from": args.run,
        "insar": {
            "orbit_direction": insar_meta.get("orbit_direction"),
            "relative_orbit": insar_meta.get("relative_orbit"),
            "reference_date": insar_meta.get("reference_date"),
            "baseline_days": insar_meta.get("baseline_days"),
            "unit": insar_meta.get("unit"),
            "coherence_threshold": insar_meta.get("coherence_threshold"),
        },
        "f10_policy": {
            "low_spatial_support_pixel_max": 2,
            "low_spatial_support_span_days_max": 180,
            "low_support_strength_cap": 0.33,
            "semantics": ("单轨 LOS 视线向短基线增量等效速率；"
                          "不是年尺度垂直地表沉降量"),
        },
        "f10_summary": summary,
        "limitations": [
            "InSAR 为单轨 LOS，不是垂直沉降；sltd 一律拒绝。",
            "有效相干像元≤2 或观测跨度<180 天时 F10 封顶 0.33，仅作辅助参考信号。",
            "本批观测跨度 96 天（2025-11-12 至 2026-02-16），不得外推为年沉降量。",
        ],
    }
    info = yantai_layers.write_version(
        "L4_sar_insar", files, manifest=manifest, source="cdse",
        data_date=manifest["data_date"])
    yantai_layers.activate("L4_sar_insar", info["version"])
    print(json.dumps({
        "l4_version": info["version"],
        "run": args.run,
        **summary,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())