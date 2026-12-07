"""方案2 第 1–2 步落地脚本：旧陆地候选打标 + 快照字段补全 + 重发布。

做四件事（全部走 `yantai_layers.write_version/activate` 与不可变发布）：
  1. 备份当前 L1 `candidates_land.geojson` 到
     `outputs/方案2_陆地重算_20261206/`（切换前留证，供前后对比）。
  2. 给 29 条旧陆地候选写入
     `degradation.code=degraded_threshold_mismatch_pending_recompute`，
     并把用 `alarm_scenes` 顶替的 `valid_dates_count` 置 null（原值留在
     `valid_dates_count_as_exported`），不再让错误数值继续冒充有效观测数。
  3. 修复 `river_observations.json` 的成像日期：GEE 导出的
     `2026-12-337` 等坏值按 `scene_id` 前 8 位回写；原始值保留 `date_raw`。
  4. 重新分析并发布，使 329 条事件带 `window_start/baseline_at/baseline_end/
     baseline_mode/images(status=gap|ok, scene_ids)` 与 `data_quality_tags`。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_mark_land_degraded.py
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config, yantai_layer_pipeline, yantai_layers  # noqa: E402
from mining_watch import land_thresholds, multisource  # noqa: E402

THR = land_thresholds.load()
BACKUP_DIR = ROOT / "outputs" / "方案2_陆地重算_20261206"
DEGRADATION_CODE = "degraded_threshold_mismatch_pending_recompute"


def _active_dir(slot: str) -> Path:
    entry = yantai_layers.active_entry(slot)
    if not entry:
        raise RuntimeError(f"{slot} 未激活")
    return Path(entry.get("directory") or entry["dir"])


def _degradation_block(count: int, area_ha: float) -> dict:
    return {
        "code": DEGRADATION_CODE,
        "label": "口径待重算退化样本",
        "affected_count": count,
        "area_basis": (
            f"{area_ha:.2f} ha 为 3×3 闭运算 + R_BSI≥{THR['r_bsi_min']:g}/"
            f"BSI≥{THR['bsi_min']:g} 口径产物；同批 20 m 栅格闭运算使面积"
            "虚增 35.85%（见 outputs/方案2_陆地重算_20261206/"
            "land_recompute_report.md）。"),
        "reason": (
            "本批由历史 GEE 导出与旧矢量化链路产生："
            f"执行阈值为 r_bsi≥{THR['r_bsi_min']:g}、BSI≥{THR['bsi_min']:g}、"
            f"alarm≥{THR['alarm_min']:g} 景、span≥{THR['span_min_days']:g} 天，"
            "与文档旧口径 0.12/0.25/2 景/2000 m² 不一致；矢量化前做了 3×3 "
            "闭运算；valid_dates_count 直接用 alarm_scenes 赋值。"),
        "pending_action": (
            "用带 valid_dates_count 波段的 GEE 陆地栅格按 "
            f"{THR['profile']}（MIN_PIXELS={THR['min_pixels']} → "
            f"{THR['min_area_m2']:.0f} m²，无闭运算）重算后替换。"),
        "backup": "outputs/方案2_陆地重算_20261206/candidates_land_before_degrade.geojson",
        "marked_at": date.today().isoformat(),
    }


def _mark_land(backup_dir: Path) -> dict:
    land_path = _active_dir("L1_optical_change") / "candidates_land.geojson"
    land = json.loads(land_path.read_text(encoding="utf-8"))
    features = land.get("features") or []
    backup_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(land_path, backup_dir / "candidates_land_before_degrade.geojson")
    total_ha = sum(float((f.get("properties") or {}).get("area_ha") or 0)
                   for f in features)
    block = _degradation_block(len(features), total_ha)
    changed = 0
    for feature in features:
        props = feature.setdefault("properties", {})
        props["degradation"] = dict(block)
        tags = list(props.get("data_quality_tags") or [])
        if DEGRADATION_CODE not in tags:
            tags.append(DEGRADATION_CODE)
        props["data_quality_tags"] = tags
        old_value = props.get("valid_dates_count")
        props["valid_dates_count_as_exported"] = old_value
        props["valid_dates_count"] = None
        props["valid_dates_count_status"] = (
            "not_available_legacy_9band_alarm_substituted")
        props["valid_dates_count_note"] = (
            "旧版 9 波段栅格没有 valid_dates_count 波段，历史值等于斑块内最大"
            " alarm_scenes，不是有效观测景数；本轮置 null 并标记缺口，"
            "待带该波段的导出重算后再填。")
        changed += 1
    marked_path = backup_dir / "candidates_land_marked_degraded.geojson"
    marked_path.write_text(json.dumps(land, ensure_ascii=False, allow_nan=False),
                           encoding="utf-8")
    return {"land": land, "features": len(features), "changed": changed,
            "total_ha": round(total_ha, 2), "degradation": block,
            "marked_path": str(marked_path)}


def _repair_observations() -> dict:
    path = _active_dir("L1_optical_change") / "river_observations.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    normalized = multisource.normalize_river_observation(payload)
    repaired = 0
    for segment in normalized.get("segments") or []:
        for obs in segment.get("observations") or []:
            if obs.get("date_source") == "scene_id":
                repaired += 1
    normalized["date_repair"] = {
        "repaired_count": repaired,
        "rule": "date 取 scene_id 前 8 位真实成像日期；坏值保留 date_raw",
        "repaired_at": date.today().isoformat(),
    }
    return {"normalized": normalized, "repaired": repaired,
            "segments": len(normalized.get("segments") or [])}


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="旧陆地候选打标 + 快照字段补全")
    parser.add_argument("--write-l1", action="store_true",
                        help="把打标后的陆地候选写成新 L1 版本并激活（默认只写 audit 文件）")
    parser.add_argument("--publish", action="store_true",
                        help="写 L1 后重算并发布事件（需同时给 --write-l1）")
    args = parser.parse_args()
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    active = yantai_layers.active_entry("L1_optical_change")
    if not active:
        raise SystemExit("L1_optical_change 未激活")
    source_dir = Path(active.get("directory") or active["dir"])
    manifest = dict(active.get("manifest") or {})
    land_result = _mark_land(BACKUP_DIR)
    if not args.write_l1:
        print(json.dumps({
            "land_marked": land_result["features"],
            "land_total_ha": land_result["total_ha"],
            "marked_file": land_result["marked_path"],
            "l1_written": False,
            "note": "默认只写 audit 文件；加 --write-l1 才切换 L1，避免与并行河道修复互相覆盖。",
        }, ensure_ascii=False, indent=2))
        return 0
    obs_result = _repair_observations()

    with tempfile.TemporaryDirectory(dir=ROOT / ".tmp") as td:
        tmp = Path(td)
        land_out = tmp / "candidates_land.geojson"
        land_out.write_text(json.dumps(land_result["land"], ensure_ascii=False,
                                       allow_nan=False), encoding="utf-8")
        river_out = tmp / "candidates_river.geojson"
        shutil.copyfile(source_dir / "candidates_river.geojson", river_out)
        obs_out = tmp / "river_observations.json"
        obs_out.write_text(json.dumps(obs_result["normalized"], ensure_ascii=False),
                           encoding="utf-8")
        new_manifest = {
            **manifest,
            "data_date": str(manifest.get("data_date") or "2026-12-03")[:10],
            "derived_from": manifest.get("derived_from") or source_dir.name,
            "degradation_note": (
                f"{land_result['features']} 条陆地候选标记为 {DEGRADATION_CODE}；"
                "valid_dates_count 置 null（原 alarm 顶替值移入 "
                "valid_dates_count_as_exported）。"),
            "date_repair_note": (
                f"河道逐景观测修复 {obs_result['repaired']} 条成像日期"
                "（按 scene_id 回写，date_raw 保留原值）。"),
            "limitations": list(dict.fromkeys(
                (manifest.get("limitations") or []) + [
                    "旧陆地候选为口径待重算退化样本，valid_dates_count 不可用。",
                    "河道观测日期以 scene_id 成像时间为准。",
                ])),
        }
        info = yantai_layers.write_version(
            "L1_optical_change",
            {
                "candidates_land.geojson": land_out,
                "candidates_river.geojson": river_out,
                "river_observations.json": obs_out,
            },
            manifest=new_manifest,
            source=manifest.get("source") or "gee",
            data_date=new_manifest["data_date"],
        )
        yantai_layers.activate("L1_optical_change", info["version"])

    result = {}
    if args.publish:
        result = yantai_layer_pipeline._reanalyze(
            ["L1_optical_change"],
            actor="admin",
            trigger="plan2-degrade-and-snapshot-fields",
            job_id=None,
        )
    summary = {
        "l1_version": info["version"],
        "land_marked": land_result["features"],
        "land_total_ha": land_result["total_ha"],
        "observations_repaired": obs_result["repaired"],
        "release_run_id": result.get("run_id"),
        "release_events": result.get("events"),
        "release_ok": (result.get("release") or {}).get("ok"),
        "published": bool(args.publish),
    }
    (BACKUP_DIR / "degrade_publish_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())