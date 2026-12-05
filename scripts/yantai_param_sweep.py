"""Phase 4 参数网格：单参数逐组重跑，输出候选数/面积/物理门禁汇总。

每次只变一组参数，避免组合爆炸；默认 harmonic 模式、最大图斑不截断。
注意：每组都会重新检索并读取影像，网络开销大，建议先用 --limit-combos 试跑。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_param_sweep.py \
      --date 2025-01-10 --aois A_control,laizhou,mining_belt \
      --param bsi_abs --values 0.05,0.10,0.15,0.20 \
      --out data/yantai_stage2/sweep/2025-01-10
"""
from __future__ import annotations

import argparse
import itertools
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PARAM_NAMES = {"bsi_abs", "delta_bsi", "ndvi_drop", "z", "min_mad", "z_clip",
               "scene_debias", "trend_mode", "trend_end", "cusum_k", "cusum_h",
               "confirm_scenes", "min_span_days", "strong_z", "max_patches"}


def _parse_values(name: str, values: list[str]) -> list:
    out = []
    for value in values:
        if name in ("confirm_scenes", "min_span_days", "max_patches"):
            out.append(int(value))
        elif name == "strong_z" and str(value).lower() in ("none", "off"):
            out.append("none")
        elif name in ("scene_debias", "trend_mode", "trend_end"):
            out.append(str(value))
        else:
            out.append(float(value))
    return out


def _load_candidates(directory: Path) -> list[dict]:
    path = directory / "candidates.geojson"
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for feature in data.get("features") or []:
        props = dict(feature.get("properties") or {})
        props["_geometry"] = feature.get("geometry")
        out.append(props)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 4 参数网格")
    parser.add_argument("--date", required=True)
    parser.add_argument("--mode", choices=["same-date", "harmonic"], default="harmonic")
    parser.add_argument("--aois", default="A_control,laizhou,mining_belt")
    parser.add_argument("--param", action="append", default=[],
                        help="参数名，可重复；每个参数给一组 --values")
    parser.add_argument("--values", action="append", default=[],
                        help="与 --param 一一对应的逗号分隔值")
    parser.add_argument("--warmup-days", type=int, default=0)
    parser.add_argument("--warmup-scenes", type=int, default=0)
    parser.add_argument("--limit-combos", type=int, default=0)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    if len(args.param) != len(args.values):
        raise SystemExit("--param 与 --values 数量必须一致")
    axes = []
    names = []
    for name, raw in zip(args.param, args.values):
        if name not in PARAM_NAMES:
            raise SystemExit(f"未知参数 {name}")
        names.append(name)
        axes.append(_parse_values(name, [part.strip() for part in raw.split(",")
                                         if part.strip()]))
    combos = list(itertools.product(*axes))
    if args.limit_combos > 0:
        combos = combos[:args.limit_combos]

    from scripts.yantai_stage2_ab import _run_mode
    from scripts.yantai_stage2_eval import _sanity, _summarize

    args.out.mkdir(parents=True, exist_ok=True)
    rows = []
    for index, combo in enumerate(combos, 1):
        overrides = {name: value for name, value in zip(names, combo)}
        overrides.setdefault("max_patches", 0)
        tag = "_".join(f"{name}-{value}" for name, value in overrides.items())
        run_root = args.out / tag
        print(f"[sweep] {index}/{len(combos)} {overrides}", flush=True)
        try:
            summary = _run_mode(
                args.mode, args.date,
                [part.strip() for part in args.aois.split(",") if part.strip()],
                run_root, keep_state=False,
                warmup_days=args.warmup_days,
                warmup_scenes=args.warmup_scenes,
                overrides=overrides)
        except Exception as exc:  # noqa: BLE001
            rows.append({"overrides": overrides, "error": str(exc)})
            continue
        items = _load_candidates(run_root / args.mode)
        summary_row = _summarize(items)
        sanity = _sanity(items, tag)
        rows.append({
            "overrides": overrides,
            "directory": summary.get("directory"),
            "candidates": summary.get("candidates"),
            "mining_count": summary_row["mining_count"],
            "mining_area_ha": summary_row["mining_area_ha"],
            "net_mine_count": summary_row["net_mine_count"],
            "net_mine_area_ha": summary_row["net_mine_area_ha"],
            "a_control_count": summary_row["a_control_count"],
            "a_control_area_ha": summary_row["a_control_area_ha"],
            "physical_violations": sanity["violations"],
            "max_abs_delta_bsi": sanity["max_abs_delta_bsi"],
        })
    report = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "date": args.date,
        "mode": args.mode,
        "aois": args.aois,
        "axes": dict(zip(names, [[str(v) for v in axis] for axis in axes])),
        "rows": rows,
    }
    (args.out / "summary.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())