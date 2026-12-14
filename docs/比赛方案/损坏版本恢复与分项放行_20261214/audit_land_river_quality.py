"""D：陆地质量字段与河道环境追溯审计（2026-12-14）。

在项目根运行：
  .venv/Scripts/python.exe -B docs/比赛方案/损坏版本恢复与分项放行_20261214/audit_land_river_quality.py

只读既有证据：
  outputs/.../20261213-云端验证/B6/traceability-after-cache.json（32 陆地 / 95 河道）
  data/yantai_releases/<release>/events_snapshot.json（成像日、时间窗）
不发起 GEE/CDSE 导出，不调用付费模型，不写任何生产目录。
输出 D/land_quality.csv、river_trace.csv、coverage.json、field_diff.md。
"""
from __future__ import annotations

import csv
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TRACE = (ROOT / "outputs" / "比赛方案" / "优化验收" / "20261213-云端验证"
         / "B6" / "traceability-after-cache.json")
RELEASES = ROOT / "data" / "yantai_releases"


def _candidate_id() -> str:
    bases = sorted((ROOT / "outputs" / "比赛方案" / "优化验收").glob("recovery-*"),
                   key=lambda p: p.stat().st_mtime)
    return bases[-1].name.split("recovery-", 1)[1] if bases else "unfrozen"


def _events_of(release: str) -> dict[str, dict]:
    path = RELEASES / release / "events_snapshot.json"
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {str(item.get("id")): item for item in data.get("items") or []}


def main() -> int:
    if not TRACE.is_file():
        raise SystemExit(f"缺少追溯证据：{TRACE}")
    trace = json.loads(TRACE.read_text(encoding="utf-8"))
    release = str(trace.get("release") or "")
    events = _events_of(release)
    evidence = (ROOT / "outputs" / "比赛方案" / "优化验收"
                / f"recovery-{_candidate_id()}" / "D")
    evidence.mkdir(parents=True, exist_ok=True)

    # ---------------- D1 陆地有效比例 ----------------
    land_rows = []
    land_items = (trace.get("land") or {}).get("items") or []
    for item in land_items:
        event = events.get(str(item.get("event_id"))) or {}
        land_rows.append({
            "event_id": item.get("event_id"),
            "run_id": release,
            "observed_at": event.get("observed_at") or "",
            "valid_ratio": "" if item.get("valid_ratio") is None else item["valid_ratio"],
            "source": item.get("resolution") or "",
            "valid_dates_count": "" if item.get("valid_dates_count") is None
            else item["valid_dates_count"],
            "valid_frac": "" if item.get("valid_frac") is None else item["valid_frac"],
            "denominator": "" if item.get("valid_frac_denominator") is None
            else item["valid_frac_denominator"],
            "status": item.get("valid_dates_count_status") or "",
            "reason": item.get("reason") or "",
            "value_state": ("实测" if item.get("valid_ratio") is not None
                            else "无数据（有原因）"),
        })
    land_present = sum(1 for item in land_items
                       if item.get("valid_ratio") is not None)
    with (evidence / "land_quality.csv").open("w", encoding="utf-8-sig",
                                              newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(land_rows[0]) if land_rows else
                                ["event_id"])
        writer.writeheader()
        writer.writerows(land_rows)

    # 逐阶段字段对照：以源码实际读写的波段/字段为准。
    field_diff = [
        "# 陆地有效比例逐阶段字段对照",
        "",
        f"审计批次：`{release}`；陆地事件 {len(land_items)} 条，实值 {land_present} 条。",
        "",
        "| 阶段 | 文件 | 产出字段 | 有效比例相关字段 | 结论 |",
        "|---|---|---|---|---|",
        "| GEE 导出 | `scripts/gee/export_land_rolling.py` | 栅格波段 `valid_dates_count`、"
        "`target_scene_count` | 有（分母=目标景总数） | 当前脚本已带两波段 |",
        "| 栅格转候选 | `scripts/gee_land_raster_to_candidates.py` | `valid_dates_count`、"
        "`valid_frac`、`valid_frac_denominator`、`valid_frac_status` | 有；旧 9 波段导出"
        "写 `missing_valid_dates_band_legacy_export` | 缺波段时显式缺失，不补 0 |",
        "| 多源合并 | `scripts/yantai_merge_multisource.py::_valid_ratio_of` | "
        "`valid_ratio`/`valid_ratio_source`/`valid_ratio_reason` | 只认生产者字段；"
        "整景云量不参与 | 缺失保留原因 |",
        "| 本批证据 | `traceability-after-cache.json` | 同上 + `resolution` | "
        "32/32 `explicit_missing_reason` | **首次丢失发生在 GEE 导出环节**：本批使用"
        "旧版 9 波段栅格，未回传逐景有效计数 |",
        "",
        "## 需要的授权导出清单（未自动发起）",
        "",
        "1. 同 AOI、同时间窗的 `valid_dates_count` 与 `target_scene_count` 两波段"
        "（20 m，EPSG 由导出端声明）；",
        "2. 逐景 `system:index` 与成像日，供 region 有效像元口径复核；",
        "3. 若改用地表掩膜，需给出掩膜版本与生成日期。",
        "",
        "## 规则确认",
        "",
        "- 分母 = 目标范围内按既定规则可参与分析的像元（WorldCover 陆地像元）；",
        "- 分子 = 其中当期有效像元；实测 0 与无数据必须区分；",
        "- 单位只转换一次；数据不足禁止产生确定判读。",
    ]
    (evidence / "field_diff.md").write_text("\n".join(field_diff) + "\n",
                                            encoding="utf-8")

    # ---------------- D2 河道环境追溯 ----------------
    river = trace.get("river") or {}
    river_items = river.get("items") or []
    river_rows = []
    for item in river_items:
        event = events.get(str(item.get("event_id"))) or {}
        observed = str(event.get("observed_at") or "")
        window_end = str(event.get("window_end") or "")
        future = bool(observed and window_end and observed > window_end)
        water_level = "有实值" if item.get("water_level_available") else \
            ("缺测（有原因）" if item.get("water_level_reason") else "无法关联")
        rain = "有实值" if item.get("rain_available") else "缺测（有原因）"
        discharge = "有实值" if item.get("discharge_available") else "缺测（有原因）"
        river_rows.append({
            "event_id": item.get("event_id"),
            "aoi": item.get("aoi") or "",
            "segment_id": item.get("segment_id") or "",
            "observed_at": observed,
            "window_end": window_end,
            "future_observation": future,
            "valid_ratio": "" if item.get("valid_ratio") is None else item["valid_ratio"],
            "rain_state": rain,
            "rain_7d_mm": "" if item.get("rain_7d_mm") is None else item["rain_7d_mm"],
            "rain_unit": "mm/7d",
            "discharge_state": discharge,
            "discharge_m3s": "" if item.get("discharge_m3s") is None
            else item["discharge_m3s"],
            "discharge_unit": "m3/s",
            "discharge_percentile": "" if item.get("discharge_percentile") is None
            else item["discharge_percentile"],
            "discharge_source": item.get("discharge_source") or "",
            "water_level_state": water_level,
            "water_level_reason": item.get("water_level_reason") or "",
            "baseline_insufficient": item.get("baseline_insufficient"),
            "baseline_source": item.get("baseline_insufficient_source") or "",
            "baseline_window": (f"{event.get('window_start')}~{window_end}"
                                if event.get("window_start") else ""),
            "attribution": ("本批事件" if event else "无法关联到本批事件快照"),
        })
    with (evidence / "river_trace.csv").open("w", encoding="utf-8-sig",
                                             newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(river_rows[0]) if river_rows else
                                ["event_id"])
        writer.writeheader()
        writer.writerows(river_rows)

    def _counts(rows, key):
        return dict(Counter(row[key] for row in rows))

    coverage = {
        "release": release,
        "land": {
            "denominator": len(land_items),
            "value_present": land_present,
            "missing_with_reason": len(land_items) - land_present,
            "first_loss_stage": "gee_export_legacy_9_band",
            "coverage_claim": "不达标：有效比例实值 0/32",
        },
        "river": {
            "denominator": len(river_items),
            "water_level": _counts(river_rows, "water_level_state"),
            "rain": _counts(river_rows, "rain_state"),
            "discharge": _counts(river_rows, "discharge_state"),
            "unattributed": sum(1 for row in river_rows
                                if row["attribution"] != "本批事件"),
            "future_observations": sum(1 for row in river_rows
                                       if row["future_observation"]),
            "baseline_insufficient": dict(Counter(
                str(row["baseline_insufficient"]) for row in river_rows)),
            "water_level_claim": "不达标：水位实值 0/95",
        },
        "notes": [
            "新事件单列；不得靠删减分母提高覆盖率。",
            "只有缺失解释时仅通过诊断，不宣布业务覆盖达标。",
            "本审计不发起任何付费导出或外部抓取。",
        ],
        "four_side_diff": {
            "status": "blocked",
            "reason": ("需要一次同批全域候选（GEE/CDSE 授权导出 + 独立 run_id）"
                       "才能比对缓存计算、冻结包、临时库、API 四端；"
                       "本轮未获授权，不生成占位数据。"),
        },
    }
    (evidence / "coverage.json").write_text(
        json.dumps(coverage, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"land": coverage["land"], "river": {
        "water_level": coverage["river"]["water_level"],
        "rain": coverage["river"]["rain"],
        "discharge": coverage["river"]["discharge"],
        "unattributed": coverage["river"]["unattributed"],
        "future": coverage["river"]["future_observations"]},
        "evidence": str(evidence.relative_to(ROOT))}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
