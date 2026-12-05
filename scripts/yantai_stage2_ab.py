"""Stage 2 A/B：同一目标日、同一 AOI，对比 same_date 与 harmonic 基线。

直接调用 `app.yantai_nrt._analyze_aoi`，绕过增量监听状态，不写正式发布包；
结果落到 data/yantai_stage2/<date>/<mode>/，再交给 yantai_stage2_eval.py。

支持多景预热（验证 confirm_scenes≥2 与 min_span_days≥15 的跨景 CUSUM）：
  # 显式日期序列（最后一景为目标日）
  ... --date-seq 2024-12-05,2024-12-20,2025-01-03,2025-01-10
  # 或自动选目标日前 45 天云量最低的 4 景
  ... --warmup-days 45 --warmup-scenes 4

用法：
  .venv\\Scripts\\python.exe scripts/yantai_stage2_ab.py --date 2025-01-10
  ... --mode same-date --bsi-abs 0.10 --max-patches 0
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_AOIS = ("zhaoyuan", "laizhou", "longkou", "penglai", "qixia",
                "A_control", "mining_belt",
                "penglai_core")


def _discover_warmup_dates(aoi, target: date, days: int, n: int,
                           cfg) -> list[str]:
    """目标日前 N 天里按日期去重，选云量最低的 n 个晴空日，按时间升序。"""
    if n <= 0:
        return []
    from app import yantai_nrt

    start = target - timedelta(days=max(days, 1))
    end = target - timedelta(days=1)
    try:
        items, _, _ = yantai_nrt._search_items(
            list(aoi.bbox), start.isoformat(), end.isoformat(), max_cloud=40.0)
    except Exception as exc:  # noqa: BLE001
        print(f"[warmup] {aoi.key}: 检索失败 {exc}", flush=True)
        return []
    best: dict[str, float] = {}
    for item in items:
        props = item.get("properties") or {}
        day = str(props.get("datetime") or "")[:10]
        if not day:
            continue
        cloud = float(props.get("eo:cloud_cover") or 100.0)
        best[day] = min(best.get(day, 100.0), cloud)
    chosen = sorted(best, key=lambda d: (best[d], d))[:n]
    return sorted(chosen)


def _apply_overrides(cfg, args) -> dict:
    """把命令行参数叠加到 cfg（阈值/谐波/CUSUM），返回本次覆盖记录。"""
    def _get(name):
        return getattr(args, name, None)

    applied: dict = {}
    for attr, value in (("delta_bsi", _get("delta_bsi")),
                        ("ndvi_drop", _get("ndvi_drop")),
                        ("bsi_abs", _get("bsi_abs")),
                        ("z", _get("z"))):
        if value is not None:
            setattr(cfg.thresholds, attr, float(value))
            applied[f"thresholds.{attr}"] = float(value)
    harmonic = dict(getattr(cfg, "harmonic", None) or {})
    mapping = {
        "min_mad": _get("min_mad"),
        "shrink_alpha": _get("shrink_alpha"),
        "max_mad_percentile": _get("max_mad_percentile"),
        "z_clip": _get("z_clip"),
        "scene_debias": _get("scene_debias"),
        "trend_mode": _get("trend_mode"),
        "trend_end": _get("trend_end"),
        "cusum_k": _get("cusum_k"),
        "cusum_h": _get("cusum_h"),
        "confirm_scenes": _get("confirm_scenes"),
        "min_span_days": _get("min_span_days"),
    }
    for key, value in mapping.items():
        if value is not None:
            harmonic[key] = value
            applied[f"harmonic.{key}"] = value
    strong = _get("strong_z")
    if strong is not None:
        value = None if str(strong).lower() in ("none", "off") else float(strong)
        harmonic["strong_z"] = value
        applied["harmonic.strong_z"] = value
    if _get("allow_single_scene_strong"):
        harmonic["allow_single_scene_strong"] = True
        applied["harmonic.allow_single_scene_strong"] = True
    if _get("scene_debias_gates") is not None:
        enabled = str(_get("scene_debias_gates")).lower() in (
            "on", "1", "true", "yes")
        harmonic["scene_debias_gates"] = enabled
        applied["harmonic.scene_debias_gates"] = enabled
    if _get("require_confirm"):
        harmonic["require_confirm"] = True
        applied["harmonic.require_confirm"] = True
    cfg.harmonic = harmonic
    nrt = dict(getattr(cfg, "nrt", None) or {})
    if _get("remining_zone") is not None:
        enabled = str(_get("remining_zone")).lower() in ("on", "1", "true", "yes")
        nrt["remining_zone"] = enabled
        applied["nrt.remining_zone"] = enabled
    if _get("remining_require_terrain") is not None:
        required = str(_get("remining_require_terrain")).lower() in (
            "on", "1", "true", "yes")
        nrt["remining_require_terrain"] = required
        applied["nrt.remining_require_terrain"] = required
    if _get("s7_min_area") is not None:
        nrt["s7_min_area_m2"] = float(_get("s7_min_area"))
        applied["nrt.s7_min_area_m2"] = float(_get("s7_min_area"))
    cfg.nrt = nrt
    max_patches = _get("max_patches")
    if max_patches is not None:
        os.environ["POLICE_YANTAI_MAX_PATCHES"] = str(max_patches)
        applied["nrt.max_patches_per_aoi"] = max_patches
    return applied


def _run_mode(mode: str, date: str, aois: list[str], out_root: Path,
              keep_state: bool = False, warmup_days: int = 0,
              warmup_scenes: int = 0, date_seq: list[str] | None = None,
              overrides: dict | None = None) -> dict:
    os.environ["POLICE_YANTAI_INCLUDE_CONTROL"] = "1"
    if mode == "same-date":
        os.environ["POLICE_YANTAI_DISABLE_HARMONIC"] = "1"
    else:
        os.environ.pop("POLICE_YANTAI_DISABLE_HARMONIC", None)

    from app import yantai_nrt
    from mining_watch.settings import load_config

    cfg = load_config()
    _apply_overrides(cfg, argparse.Namespace(**(overrides or {})))
    selected = [cfg.aois[key] for key in aois if key in cfg.aois]
    missing = sorted(set(aois) - {aoi.key for aoi in selected})
    if missing:
        raise SystemExit(f"配置缺少 AOI：{','.join(missing)}")

    if mode != "same-date" and not keep_state:
        # 评测 A/B 必须从零 CUSUM 开始，否则会带入上一目标日的确认像元。
        state_dir = yantai_nrt.CUSUM_STATE_DIR
        removed = []
        for aoi in selected:
            for path in state_dir.glob(f"{aoi.key}_cusum_state.npz"):
                path.unlink(missing_ok=True)
                removed.append(path.name)
        if removed:
            print(f"[{mode}] 已重置 CUSUM 状态：{', '.join(removed)}", flush=True)

    yantai_nrt._ensure_transport()
    target_day = datetime.strptime(date, "%Y-%m-%d").date()
    explicit_seq = [part.strip() for part in (date_seq or []) if part.strip()]
    if explicit_seq:
        if explicit_seq[-1] != date:
            explicit_seq.append(date)
        explicit_seq = explicit_seq[:-1]

    candidates: list[dict] = []
    events: list[dict] = []
    observations: list[dict] = []
    diags: list[dict] = []
    for aoi in selected:
        warmup = list(explicit_seq)
        if not warmup and mode != "same-date" and warmup_scenes > 0:
            warmup = _discover_warmup_dates(
                aoi, target_day, warmup_days or 45, warmup_scenes, cfg)
        for warm_date in warmup:
            try:
                yantai_nrt._analyze_aoi(aoi, warm_date, cfg)
                print(f"[{mode}] {aoi.key}: warmup {warm_date} 完成", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[{mode}] {aoi.key}: warmup {warm_date} 失败 {exc}",
                      flush=True)
        aoi_candidates, aoi_obs, aoi_events, diag = yantai_nrt._analyze_aoi(
            aoi, date, cfg)
        diag["warmup_dates"] = warmup
        candidates.extend(aoi_candidates)
        observations.extend(aoi_obs)
        events.extend(aoi_events)
        diags.append(diag)
        print(f"[{mode}] {aoi.key}: candidates={len(aoi_candidates)} "
              f"detector={diag.get('detector')} status={diag.get('status')} "
              f"warmup={len(warmup)}", flush=True)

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
    parser.add_argument("--keep-state", action="store_true",
                        help="保留 CUSUM 状态（默认评测前重置，保证 A/B 公平）")
    # 多景预热
    parser.add_argument("--date-seq", default="",
                        help="逗号分隔日期序列，最后一景为目标日")
    parser.add_argument("--warmup-days", type=int, default=45)
    parser.add_argument("--warmup-scenes", type=int, default=0)
    # 参数网格
    parser.add_argument("--bsi-abs", type=float, default=None)
    parser.add_argument("--delta-bsi", type=float, default=None)
    parser.add_argument("--ndvi-drop", type=float, default=None)
    parser.add_argument("--z", type=float, default=None)
    parser.add_argument("--min-mad", type=float, default=None)
    parser.add_argument("--shrink-alpha", type=float, default=None)
    parser.add_argument("--max-mad-percentile", type=float, default=None)
    parser.add_argument("--remining-zone", default=None, choices=["on", "off"])
    parser.add_argument("--remining-require-terrain", default=None,
                        choices=["on", "off"])
    parser.add_argument("--s7-min-area", type=float, default=None,
                        help="S7 轨最小图斑面积 m²（默认 5000）")
    parser.add_argument("--z-clip", type=float, default=None)
    parser.add_argument("--scene-debias", default=None,
                        choices=["off", "global_median", "stratified_lc_median"])
    parser.add_argument("--scene-debias-gates", default=None,
                        choices=["on", "off"],
                        help="是否把整景偏移也扣到 delta/ndvi 门控（默认 off）")
    parser.add_argument("--trend-mode", default=None,
                        choices=["raw", "clamp", "zero"])
    parser.add_argument("--trend-end", default=None)
    parser.add_argument("--cusum-k", type=float, default=None)
    parser.add_argument("--cusum-h", type=float, default=None)
    parser.add_argument("--confirm-scenes", type=int, default=None)
    parser.add_argument("--min-span-days", type=int, default=None)
    parser.add_argument("--strong-z", default=None,
                        help="数值或 none；none 关闭单景硬穿")
    parser.add_argument("--allow-single-scene-strong", action="store_true")
    parser.add_argument("--require-confirm", action="store_true")
    parser.add_argument("--max-patches", type=int, default=None,
                        help="每 AOI 图斑上限；0 表示不截断")
    args = parser.parse_args()

    aois = [part.strip() for part in args.aois.split(",") if part.strip()]
    out_root = args.out / args.date
    modes = ["same-date", "harmonic"] if args.mode == "both" else [args.mode]
    date_seq = [part.strip() for part in args.date_seq.split(",") if part.strip()]
    overrides = {
        "delta_bsi": args.delta_bsi, "ndvi_drop": args.ndvi_drop,
        "bsi_abs": args.bsi_abs, "z": args.z, "min_mad": args.min_mad,
        "shrink_alpha": args.shrink_alpha,
        "max_mad_percentile": args.max_mad_percentile,
        "remining_zone": args.remining_zone,
        "remining_require_terrain": args.remining_require_terrain,
        "s7_min_area": args.s7_min_area,
        "z_clip": args.z_clip, "scene_debias": args.scene_debias,
        "scene_debias_gates": args.scene_debias_gates,
        "trend_mode": args.trend_mode, "trend_end": args.trend_end,
        "cusum_k": args.cusum_k, "cusum_h": args.cusum_h,
        "confirm_scenes": args.confirm_scenes,
        "min_span_days": args.min_span_days, "strong_z": args.strong_z,
        "allow_single_scene_strong": (True if args.allow_single_scene_strong else None),
        "require_confirm": (True if args.require_confirm else None),
        "max_patches": args.max_patches,
    }
    summary = {"date": args.date, "aois": aois, "runs": {},
               "overrides": {k: v for k, v in overrides.items() if v is not None}}
    for mode in modes:
        summary["runs"][mode] = _run_mode(
            mode, args.date, aois, out_root, keep_state=args.keep_state,
            warmup_days=args.warmup_days, warmup_scenes=args.warmup_scenes,
            date_seq=date_seq, overrides=overrides)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("下一步：python scripts/yantai_stage2_eval.py "
          f"--baseline-run {out_root}/same-date --harmonic-run {out_root}/harmonic "
          f"--out {out_root}/report --date {args.date}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())