"""三平台接入验收自检（离线，不联网）。

检查项：
1. 三个平台目录存在 manifest，且 run_id/as_of/crs/scale_offset/limitations 齐全；
2. GEE 候选面积按 EPSG:32651 重算、展示几何无 NaN；
3. CDSE InSAR 不含 sltd，coherence<0.35 的 F10 必须为 null；
4. 高分 F07 仅在 sensor_gsd_m<=1.0 时出现；
5. 多源事件保留四态字段，合规状态不出现违法结论。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_multisource_check.py --allow-planned
  .venv\\Scripts\\python.exe scripts/yantai_multisource_check.py --out data/yantai_multisource/acceptance.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import multisource  # noqa: E402

BASES = {
    "gee": ROOT / "data" / "yantai_gee",
    "cdse": ROOT / "data" / "yantai_cdse",
    "gscloud": ROOT / "data" / "yantai_gscloud",
}


def _features(path: Path) -> list[dict]:
    payload = multisource.read_json(path, {})
    return payload.get("features") or []


def check_platform(platform: str, allow_planned: bool) -> dict:
    base = BASES[platform]
    accepted = multisource.latest_run(base, status="accepted")
    planned = multisource.latest_run(base, status="planned")
    target = accepted or (planned if allow_planned else None)
    result = {
        "platform": platform,
        "base": str(base),
        "accepted_run": accepted.name if accepted else None,
        "planned_run": planned.name if planned else None,
        "checked_run": target.name if target else None,
        "status": "missing",
        "errors": [],
        "warnings": [],
        "counts": {},
    }
    if not target:
        result["errors"].append("没有 accepted 运行" + ("（也没有 planned）" if not planned else ""))
        return result
    manifest = multisource.manifest_of(target)
    result["manifest_status"] = manifest.get("status")
    errors = multisource.validate_manifest(manifest, platform)
    result["errors"].extend(errors)
    result["status"] = "ok" if not errors else "failed"
    if platform == "gee":
        land = _features(target / "candidates_land.geojson")
        river = _features(target / "candidates_river.geojson")
        result["counts"] = {"land": len(land), "river": len(river)}
        result["errors"].extend(multisource.validate_candidates(land, platform="gee"))
        result["errors"].extend(multisource.validate_candidates(river, platform="gee"))
        observations = multisource.normalize_river_observation(
            multisource.read_json(target / "river_observations.json", {})
        )
        result["counts"]["river_segments"] = len(observations.get("segments") or [])
        if not observations.get("segments"):
            result["warnings"].append("河道观测矩阵为空；API 显示缺测，不补 0")
    if platform == "cdse":
        if manifest.get("status") == "accepted":
            result["errors"].extend(multisource.validate_insar_manifest(manifest))
        f10 = multisource.read_json(target / "insar_f10.json", {})
        items = f10.get("items") or {}
        result["counts"]["f10_items"] = len(items)
        for event_id, item in items.items():
            try:
                coherence = item.get("coherence")
                if coherence is not None and float(coherence) < 0.35 and item.get("strength") is not None:
                    result["errors"].append(
                        f"{event_id}: coherence<0.35 但 F10 strength={item.get('strength')}，应为 null"
                    )
            except (TypeError, ValueError):
                result["errors"].append(f"{event_id}: coherence 非数值")
    if platform == "gscloud":
        factors = multisource.read_json(target / "hr_factors.json", {})
        items = factors.get("items") or {}
        result["counts"]["reviewed_events"] = len(items)
        for event_id, item in items.items():
            for factor in item.get("factors") or []:
                if factor.get("id") == "F07":
                    gsd = factor.get("sensor_gsd_m", item.get("sensor_gsd_m"))
                    try:
                        gsd = float(gsd)
                    except (TypeError, ValueError):
                        gsd = None
                    if gsd is None or gsd > 1.0:
                        result["errors"].append(
                            f"{event_id}: F07 在 sensor_gsd_m={gsd} > 1.0 时不应填写"
                        )
    return result


def check_multisource_events() -> dict:
    path = ROOT / "data" / "yantai_evidence" / "events_multisource.json"
    payload = multisource.read_json(path, {})
    display = payload.get("display") or []
    errors = []
    for event in display:
        for key in ("observation_status", "activity_status",
                    "compliance_status", "disposition_status"):
            if not event.get(key):
                errors.append(f"{event.get('id')}: 缺少四态字段 {key}")
        if "违法概率" in str(event.get("score_label") or ""):
            errors.append(f"{event.get('id')}: score_label 出现违法概率")
        if str(event.get("compliance_status") or "").startswith("违法"):
            errors.append(f"{event.get('id')}: compliance_status 直接给出违法结论")
    return {"path": str(path), "exists": path.exists(), "events": len(display),
            "errors": errors}


def scan_sltd() -> list[str]:
    hits = []
    for base in BASES.values():
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if "sltd" in path.name.lower():
                hits.append(str(path))
    return hits


def main() -> int:
    parser = argparse.ArgumentParser(description="三平台接入验收自检")
    parser.add_argument("--allow-planned", action="store_true",
                        help="只有 planned 计划时仍继续检查 manifest")
    parser.add_argument("--out", type=Path,
                        default=ROOT / "data" / "yantai_multisource" / "acceptance.json")
    args = parser.parse_args()

    report = {
        "as_of": date.today().isoformat(),
        "allow_planned": args.allow_planned,
        "platforms": {name: check_platform(name, args.allow_planned)
                      for name in BASES},
        "multisource_events": check_multisource_events(),
        "sltd_hits": scan_sltd(),
        "note": "离线自检；不证明 GEE/CDSE/gscloud 已完成真实拉数。",
    }
    failures = []
    for name, item in report["platforms"].items():
        if item["status"] == "failed" or (item["status"] == "missing" and not args.allow_planned):
            failures.append(name)
    if report["multisource_events"]["errors"]:
        failures.append("multisource_events")
    if report["sltd_hits"]:
        failures.append("sltd")
    report["result"] = "pass" if not failures else "fail"
    report["failures"] = failures
    multisource.write_json(args.out, report)
    print(f"验收结果：{report['result']}；报告 {args.out}")
    for name, item in report["platforms"].items():
        print(f"  {name}: {item['status']} run={item['checked_run']} errors={len(item['errors'])}")
    if report["sltd_hits"]:
        print(f"  sltd 命中 {len(report['sltd_hits'])} 个文件")
    return 0 if report["result"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())