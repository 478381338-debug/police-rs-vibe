"""样本阶段门禁 CLI：读取 verified_labels.csv，输出 M0/M1/M2、M2 硬门禁与双基线。

用法：
  python scripts/yantai_model_gate.py
  python scripts/yantai_model_gate.py --features data/yantai_samples/features_m1.csv \
      --model centroid
  python scripts/yantai_model_gate.py --features ... --cv leave_one_group  # 旧口径对照
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import model_stage  # noqa: E402

DEFAULT_LABELS = ROOT / "data" / "yantai_samples" / "verified_labels.csv"
# 2026-12-06 生成时 42 条（14/28）旧 10 折实测值，仅作偏差披露；方案 1 隔离 5 条
# 河道负样本后 live 为 37 条，旧 10 折对照为 0.8434/0.7587（8/10 单类折）。
LEGACY_REFERENCE_42_PRE_QUARANTINE = {
    "centroid": {"pr_auc": 0.8204, "p_at_20": 0.55, "r_at_20": 0.7857, "folds": 10,
                 "single_class_folds": 8},
    "logistic": {"pr_auc": 0.7556, "p_at_20": 0.55, "r_at_20": 0.7857, "folds": 10,
                 "single_class_folds": 8},
}

# B8 第一阶段的三组物理变化特征；缺列的组跳过并披露覆盖率，不补 0。
FEATURE_GROUPS = {
    "g1_change": ["bsi_b0", "bsi_amp", "bsi_rmad",
                  "ndvi_b0", "ndvi_amp", "ndvi_rmad"],
    "g2_context": ["area_ha", "slope_deg", "tpi_m", "geomorph_present"],
    "g3_regreen_sensor": ["dw_crops_prob", "wc_is_bare_or_built",
                          "wc_is_cropland"],
}


def _group_matrix(table, name: str) -> dict:
    import numpy as np

    wanted = FEATURE_GROUPS[name]
    selected = [col for col in wanted if col in table.feature_cols]
    missing = [col for col in wanted if col not in table.feature_cols]
    columns = [table.x[:, table.feature_cols.index(col)] for col in selected]
    if "geomorph_present" in wanted and "geomorph_present" not in selected:
        values = np.array([
            1.0 if str((row or {}).get("geomorph_history") or "").strip()
            and str((row or {}).get("geomorph_history")).strip().lower()
            not in {"unknown", "none", "missing", "nan"} else 0.0
            for row in table.raw_rows], dtype="float64")
        columns.append(values)
        selected = selected + ["geomorph_present"]
    if not columns:
        return {"status": "skipped", "reason": "缺少该组全部特征列",
                "selected": [], "missing": missing}
    x = np.stack(columns, axis=1)
    missing_rate = {col: round(float(np.mean(~np.isfinite(x[:, index]))), 4)
                    for index, col in enumerate(selected)}
    return {"status": "ok", "x": x, "selected": selected, "missing": missing,
            "missing_rate": missing_rate}


def _evaluate_groups(table, model: str, cv: str, known_site) -> dict:
    results = {}
    for name in FEATURE_GROUPS:
        prepared = _group_matrix(table, name)
        if prepared["status"] != "ok":
            results[name] = {"status": "skipped",
                            "reason": prepared["reason"],
                            "missing": prepared["missing"]}
            continue
        evaluation = model_stage.evaluate_m1(
            prepared["x"], table.y, table.groups, model=model,
            known_site=known_site, cv=cv)
        results[name] = {
            "status": "ok",
            "features": prepared["selected"],
            "missing_features": prepared["missing"],
            "coverage": round(len(prepared["selected"])
                              / max(len(FEATURE_GROUPS[name]), 1), 4),
            "missing_rate": prepared["missing_rate"],
            "independent_sensor": name == "g3_regreen_sensor"
            and "dw_crops_prob" in prepared["selected"],
            "evaluation": evaluation,
        }
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="遥感预警模型样本阶段门禁")
    parser.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    parser.add_argument("--features", type=Path, default=None,
                        help="可选 CSV：含 window_change/label、aoi、known_site 与数值特征列")
    parser.add_argument("--model", choices=["centroid", "logistic"],
                        default="centroid")
    parser.add_argument("--cv", choices=["stratified", "leave_one_group"],
                        default="stratified", help="stratified=分层空间折分（默认）；"
                                                  "leave_one_group=旧 10 折对照口径")
    parser.add_argument("--feature-groups", action="store_true",
                        help="额外比较 g1 变化/g2 上下文/g3 复绿与传感器三组特征")
    args = parser.parse_args(argv)

    report = model_stage.stage_report(args.labels)
    if args.features is not None:
        counts = model_stage.read_verified_counts(args.labels)
        stage = counts.stage
        if stage == model_stage.M0:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            print("\nM0：拒绝训练监督模型；请先完成高分/现场复核入库。",
                  file=sys.stderr)
            return 2
        table = model_stage.load_feature_table(args.features)
        if table.x.size == 0:
            print(f"特征表为空或无数值列：{args.features}", file=sys.stderr)
            return 2
        result = model_stage.evaluate_m1(
            table.x, table.y, table.groups, model=args.model,
            known_site=table.known_site, cv=args.cv)
        result["features"] = table.feature_cols
        result["dropped_proxy_features"] = table.dropped_proxy
        result["excluded_metadata"] = table.excluded_metadata
        result["suspect_features"] = table.suspect_features
        result["known_site_definition"] = "stratum == known_site_ref"
        result["legacy_10fold_42samples_pre_quarantine"] = \
            LEGACY_REFERENCE_42_PRE_QUARANTINE[args.model]
        result["target_key"] = table.target_key
        result["excluded_unknown_samples"] = int(table.unknown_excluded)
        result["shadow_only"] = True
        result["publish_threshold_unchanged"] = True
        result["notes"] = table.notes
        if args.feature_groups:
            result["feature_group_comparison"] = _evaluate_groups(
                table, args.model, args.cv, table.known_site)
            result["feature_group_scope"] = (
                "同一候选集与同一空间折；缺列的组跳过，不把未观测反证当 0；"
                "新模型仅输出影子排序，不修改正式发布门槛。")
        report["m1_evaluation"] = result
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())