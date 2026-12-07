"""方案二 D1.3 验收：滚动短窗 13 波段陆地候选一致性审计。

硬条件（任一不满足即非零退出）：
  1) 全部候选 valid_dates_count 非空（missing_valid_count == 0）；
  2) 全部候选包含 baseline_ndvi；
  3) 全部候选包含 hist_bare_years 与 first_bare_year 波段口径（允许
     first_bare_year 为 null——表示 2022–2024 从未裸化，但 history_status
     必须是 ok，不能是 missing_band_legacy_export）；
  4) 输出每个 AOI 的候选数/总面积/单斑最大面积，并与旧批次对比，
     用于核查龙口异常粘连大斑块是否解体。

用法：
  .venv\\Scripts\\python.exe scripts/audit_land_rolling_acceptance.py \
      --candidates data/yantai_gee/inbox/20261207 \
      --baseline outputs/方案2_陆地重算_20261206 \
      --out outputs/方案二_D1验收_20261207/acceptance.json
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(directory: Path) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for path in sorted(directory.glob("candidates_land_*.geojson")):
        if any(tag in path.name for tag in ("before_degrade", "marked")):
            continue
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        aoi = path.stem.replace("candidates_land_", "")
        out[aoi] = data.get("features") or []
    return out


def _summary(features: list[dict]) -> dict:
    props = [f.get("properties") or {} for f in features]
    areas = [float(p.get("area_ha") or 0) for p in props]
    max_item = max(props, key=lambda p: float(p.get("area_ha") or 0),
                   default=None)
    missing_valid = [p.get("id") for p in props
                     if p.get("valid_dates_count") is None]
    missing_baseline = [p.get("id") for p in props
                        if p.get("baseline_ndvi") is None]
    missing_history = [p.get("id") for p in props
                       if p.get("history_status") != "ok"]
    return {
        "candidates": len(features),
        "total_ha": round(sum(areas), 4),
        "max_patch_ha": round(max(areas), 4) if areas else None,
        "max_patch_id": (max_item or {}).get("id"),
        "missing_valid_count": len(missing_valid),
        "missing_valid_ids": missing_valid[:20],
        "missing_baseline_ndvi": len(missing_baseline),
        "missing_history_band": len(missing_history),
        "disturbance_classes": dict(Counter(
            p.get("disturbance_class") for p in props)),
        "window_start": sorted({str(p.get("window_start")) for p in props}),
        "window_end": sorted({str(p.get("window_end")) for p in props}),
        "window_days": sorted({str(p.get("window_days")) for p in props}),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="D1 滚动短窗陆地候选验收")
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    new = _load(args.candidates)
    if not new:
        print(f"{args.candidates} 下没有 candidates_land_*.geojson",
              file=sys.stderr)
        return 2
    old = _load(args.baseline) if args.baseline else {}
    report = {
        "generated_at": __import__("datetime").date.today().isoformat(),
        "candidates_dir": str(args.candidates),
        "baseline_dir": str(args.baseline) if args.baseline else None,
        "aois": {},
        "hard_conditions": {},
    }
    total_new = total_old = 0
    max_new = max_old = 0.0
    for aoi, features in new.items():
        summary = _summary(features)
        total_new += summary["candidates"]
        max_new = max(max_new, summary["max_patch_ha"] or 0)
        if aoi in old:
            old_summary = _summary(old[aoi])
            total_old += old_summary["candidates"]
            max_old = max(max_old, old_summary["max_patch_ha"] or 0)
            summary["baseline"] = {
                k: old_summary[k] for k in
                ("candidates", "total_ha", "max_patch_ha", "max_patch_id")
            }
            summary["delta"] = {
                "candidates": summary["candidates"] - old_summary["candidates"],
                "total_ha": round(summary["total_ha"] - old_summary["total_ha"], 4),
                "max_patch_ha": (
                    None if summary["max_patch_ha"] is None
                    or old_summary["max_patch_ha"] is None
                    else round(summary["max_patch_ha"]
                               - old_summary["max_patch_ha"], 4)),
            }
        report["aois"][aoi] = summary

    conditions = {
        "missing_valid_count_zero": all(
            item["missing_valid_count"] == 0 for item in report["aois"].values()),
        "baseline_ndvi_complete": all(
            item["missing_baseline_ndvi"] == 0 for item in report["aois"].values()),
        "history_bands_complete": all(
            item["missing_history_band"] == 0 for item in report["aois"].values()),
    }
    report["hard_conditions"] = conditions
    report["totals"] = {
        "candidates_new": total_new,
        "candidates_baseline": total_old or None,
        "max_patch_ha_new": round(max_new, 4),
        "max_patch_ha_baseline": round(max_old, 4) if old else None,
        "longkou_max_patch_ha": (
            report["aois"].get("longkou", {}).get("max_patch_ha")),
        "longkou_baseline_max_patch_ha": (
            report["aois"].get("longkou", {}).get("baseline", {})
            .get("max_patch_ha")),
    }
    text = json.dumps(report, ensure_ascii=False, indent=1)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text)
    return 0 if all(conditions.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())