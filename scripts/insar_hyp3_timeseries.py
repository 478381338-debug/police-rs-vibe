"""HyP3 多期 unw_phase/coherence → 相干加权 LOS 速率（mm/yr）。

不跑相位解缠：HyP3 已给出解缠相位（弧度）；本脚本按
`d = -phase * λ / (4π)` 转单期 LOS mm，再对相邻期次做加权线性回归：

    v = Σ(w_k * t_k * d_k) / Σ(w_k * t_k^2)

w_k 为相干性（<0.35 置 0），t_k 为相对链首的日历天差；输出 mm/yr。
跨大间隔（默认 >30 天）自动分链，避免把 2026-11 与 2025-12 硬拟成一条。

用法：
  .venv\\Scripts\\python.exe scripts/insar_hyp3_timeseries.py \
      --src data/yantai_hyp3/20261204 --out data/yantai_hyp3/velocity
  # 指定链（按 JSON 中的 chain 序号）
  ... --chain 1
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

S1_WAVELENGTH_M = 0.05546576
DATE_RE = re.compile(r"(\d{4})(\d{2})(\d{2})T\d{6}_(\d{4})(\d{2})(\d{2})T")


def _parse_pair(name: str) -> tuple[datetime, datetime] | None:
    match = DATE_RE.search(name)
    if not match:
        return None
    first = datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    second = datetime(int(match.group(4)), int(match.group(5)), int(match.group(6)))
    return first, second


def _discover(src: Path) -> list[dict]:
    products = []
    for phase_path in sorted(src.rglob("*_unw_phase.tif")):
        prefix = phase_path.name.replace("_unw_phase.tif", "")
        corr_path = phase_path.with_name(f"{prefix}_corr.tif")
        if not corr_path.is_file():
            continue
        dates = _parse_pair(prefix)
        if not dates:
            continue
        products.append({
            "prefix": prefix,
            "phase": phase_path,
            "corr": corr_path,
            "reference": dates[0],
            "secondary": dates[1],
            "days": (dates[1] - dates[0]).days,
        })
    products.sort(key=lambda item: (item["reference"], item["secondary"]))
    return products


def _grid_key(path: Path) -> tuple:
    import rasterio

    with rasterio.open(path) as ds:
        return (tuple(ds.transform)[:6], ds.width, ds.height, str(ds.crs))


def _read_aligned(phase: Path, corr: Path, reference) -> tuple[np.ndarray, np.ndarray]:
    """读取相位/相干并重投影到参考网格（首个产品）。"""
    import rasterio
    from rasterio.warp import Resampling, reproject

    with rasterio.open(reference) as ref:
        ref_transform, ref_crs = ref.transform, ref.crs
        shape = (ref.height, ref.width)

    def warp(path: Path) -> np.ndarray:
        with rasterio.open(path) as ds:
            data = ds.read(1).astype("float32")
            if ds.nodata is not None:
                data[data == ds.nodata] = np.nan
            if (ds.transform == ref_transform and ds.crs == ref_crs
                    and (ds.height, ds.width) == shape):
                return data
            out = np.full(shape, np.nan, dtype="float32")
            reproject(
                source=data, destination=out,
                src_transform=ds.transform, src_crs=ds.crs,
                src_nodata=np.nan, dst_transform=ref_transform, dst_crs=ref_crs,
                dst_nodata=np.nan, resampling=Resampling.bilinear)
            return out

    return warp(phase), warp(corr)


def _grid_compatible(a: tuple, b: tuple) -> bool:
    """同 CRS、同像元大小即可同链；HyP3 会按 DEM 覆盖裁剪出不同外框，
    `_read_aligned` 会统一重投影到链首网格。"""
    ta, _, _, ca = a
    tb, _, _, cb = b
    if ca != cb:
        return False
    return (abs(abs(ta[0]) - abs(tb[0])) <= 1e-6
            and abs(abs(ta[4]) - abs(tb[4])) <= 1e-6)


def _group_chains(products: list[dict], max_gap_days: int) -> list[dict]:
    chains: list[dict] = []
    for product in products:
        key = _grid_key(product["phase"])
        if chains:
            last = chains[-1]
            gap = (product["reference"] - last["end"]).days
            if gap <= max_gap_days and _grid_compatible(key, last["grid_key"]):
                last["products"].append(product)
                last["end"] = max(last["end"], product["secondary"])
                continue
        chains.append({
            "grid_key": key,
            "start": product["reference"],
            "end": product["secondary"],
            "products": [product],
        })
    return [chain for chain in chains if chain["products"]]


def _velocity(chain: dict, min_coherence: float, wavelength_m: float,
              detrend: bool = False, robust: bool = False) -> dict:
    import rasterio

    reference_path = chain["products"][0]["phase"]
    with rasterio.open(reference_path) as ds:
        profile = ds.profile.copy()
        shape = (ds.height, ds.width)
        transform, crs = ds.transform, ds.crs

    numerator = np.zeros(shape, dtype="float64")
    denominator = np.zeros(shape, dtype="float64")
    coherence_sum = np.zeros(shape, dtype="float64")
    coherence_count = np.zeros(shape, dtype="int32")
    valid_count = np.zeros(shape, dtype="int32")
    used = []
    slopes: list[tuple[np.ndarray, np.ndarray]] = []
    for product in chain["products"]:
        phase, corr = _read_aligned(product["phase"], product["corr"], reference_path)
        disp_mm = -phase * wavelength_m * 1000.0 / (4.0 * np.pi)
        weight = np.where(np.isfinite(corr) & (corr >= min_coherence), corr, 0.0)
        weight = weight.astype("float64")
        # 相邻期次是增量：Δd = v * Δt，用该对自身的间隔天数，而非链首累计天数。
        t_days = product["days"]
        finite = np.isfinite(disp_mm) & (weight > 0)
        numerator[finite] += weight[finite] * t_days * disp_mm[finite]
        denominator[finite] += weight[finite] * t_days * t_days
        valid_count[finite] += 1
        if robust:
            slopes.append((disp_mm / float(t_days), weight.copy()))
        ok_coh = np.isfinite(corr)
        coherence_sum[ok_coh] += corr[ok_coh]
        coherence_count[ok_coh] += 1
        used.append({
            "prefix": product["prefix"],
            "reference": product["reference"].date().isoformat(),
            "secondary": product["secondary"].date().isoformat(),
            "days": product["days"],
        })

    velocity = np.full(shape, np.nan, dtype="float32")
    if robust and slopes:
        # 逐像元加权中位数斜率：对单对解缠/大气粗差远比最小二乘稳健。
        stack = np.stack([item[0] for item in slopes]).astype("float64")
        weights = np.stack([item[1] for item in slopes]).astype("float64")
        weights[~np.isfinite(stack)] = 0.0
        stack = np.where(np.isfinite(stack), stack, 0.0)
        order = np.argsort(stack, axis=0)
        sorted_slopes = np.take_along_axis(stack, order, axis=0)
        sorted_weights = np.take_along_axis(weights, order, axis=0)
        cumulative = np.cumsum(sorted_weights, axis=0)
        total = cumulative[-1]
        half = total / 2.0
        index = np.argmax(cumulative >= half[None, :, :], axis=0)
        median_slope = np.take_along_axis(
            sorted_slopes, index[None, :, :], axis=0)[0]
        ok = total > 0
        velocity[ok] = (median_slope[ok] * 365.25).astype("float32")
        velocity[(weights > 0).sum(axis=0) < 2] = np.nan
    else:
        ok = denominator > 0
        velocity[ok] = (numerator[ok] / denominator[ok] * 365.25).astype("float32")
        # 少于 2 个有效增量的像元不写速率（无法约束斜率）。
        velocity[valid_count < 2] = np.nan
    coherence = np.full(shape, np.nan, dtype="float32")
    coh_ok = coherence_count > 0
    coherence[coh_ok] = (coherence_sum[coh_ok] / coherence_count[coh_ok]).astype("float32")

    profile.update(dtype="float32", nodata=np.nan, count=1, driver="GTiff")
    for key in ("photometric", "compress"):
        profile.pop(key, None)
    output_dir = Path(chain["out_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)
    tag = f"{chain['start']:%Y%m%d}_{chain['end']:%Y%m%d}"
    vel_path = output_dir / f"los_vel_mm_yr_{tag}.tif"
    coh_path = output_dir / f"coherence_mean_{tag}.tif"
    raw_path = None
    trend_info = None
    if detrend:
        valid = np.isfinite(velocity)
        residual = velocity
        if valid.sum() > 10:
            yy, xx = np.mgrid[0:shape[0], 0:shape[1]]
            design = np.column_stack([
                np.ones(int(valid.sum())), xx[valid].astype("float64"),
                yy[valid].astype("float64")])
            coef, *_ = np.linalg.lstsq(
                design, velocity[valid].astype("float64"), rcond=None)
            trend = (coef[0] + coef[1] * xx + coef[2] * yy).astype("float32")
            residual = np.where(valid, velocity - trend, np.nan).astype("float32")
            trend_info = {
                "a": round(float(coef[0]), 4),
                "bx_mm_yr_per_px": round(float(coef[1]), 6),
                "cy_mm_yr_per_px": round(float(coef[2]), 6),
            }
        raw_path = output_dir / f"los_vel_mm_yr_{tag}_raw.tif"
        with rasterio.open(raw_path, "w", **profile) as dst:
            dst.write(velocity, 1)
        velocity = residual
    with rasterio.open(vel_path, "w", **profile) as dst:
        dst.write(velocity, 1)
    with rasterio.open(coh_path, "w", **profile) as dst:
        dst.write(coherence, 1)

    finite = velocity[np.isfinite(velocity)]
    return {
        "start": chain["start"].date().isoformat(),
        "end": chain["end"].date().isoformat(),
        "pairs": used,
        "valid_pixels": int(finite.size),
        "vel_median_mm_yr": round(float(np.median(finite)), 3) if finite.size else None,
        "vel_p05_mm_yr": round(float(np.percentile(finite, 5)), 3) if finite.size else None,
        "vel_p95_mm_yr": round(float(np.percentile(finite, 95)), 3) if finite.size else None,
        "detrended": detrend,
        "trend": trend_info,
        "raw_tif": str(raw_path) if raw_path else None,
        "velocity_tif": str(vel_path),
        "coherence_tif": str(coh_path),
        "min_coherence": min_coherence,
        "wavelength_m": wavelength_m,
        "caveat": "单轨 LOS 速率，非垂直沉降；相干<阈值的像元为 NaN，不补 0。",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="HyP3 多期相干加权 LOS 速率")
    parser.add_argument("--src", type=Path, required=True)
    parser.add_argument("--out", type=Path,
                        default=ROOT / "data" / "yantai_hyp3" / "velocity")
    parser.add_argument("--min-coherence", type=float, default=0.35)
    parser.add_argument("--max-gap-days", type=int, default=30)
    parser.add_argument("--wavelength-m", type=float, default=S1_WAVELENGTH_M)
    parser.add_argument("--chain", type=int, default=None,
                        help="只处理指定链（1-based）；缺省处理全部")
    parser.add_argument("--detrend", action="store_true",
                        help="拟合全区线性面并输出去趋势残差（D1 建议开启）")
    parser.add_argument("--robust", action="store_true",
                        help="逐像元加权中位数斜率，抑制单对解缠/大气粗差")
    args = parser.parse_args()

    products = _discover(args.src)
    if not products:
        raise SystemExit(f"{args.src} 下没有成对的 *_unw_phase.tif / *_corr.tif")
    chains = _group_chains(products, args.max_gap_days)
    print(f"[insar] 产品 {len(products)} 对，分链 {len(chains)} 条")
    reports = []
    for index, chain in enumerate(chains, start=1):
        if args.chain and index != args.chain:
            continue
        chain["out_dir"] = str(args.out)
        report = _velocity(chain, args.min_coherence, args.wavelength_m,
                           detrend=args.detrend, robust=args.robust)
        report["chain"] = index
        reports.append(report)
        print(f"[insar] chain {index}: {report['start']}..{report['end']} "
              f"pairs={len(report['pairs'])} valid={report['valid_pixels']} "
              f"vel_median={report['vel_median_mm_yr']} mm/yr")
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "timeseries_manifest.json").write_text(
        json.dumps({"products": len(products), "chains": reports},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    if len(reports) > 1:
        # 最长链的速率作为默认入槽产品，其余链保留独立文件。
        longest = max(reports, key=lambda item: len(item["pairs"]))
        import shutil

        shutil.copyfile(longest["velocity_tif"], args.out / "los_vel_mm_yr.tif")
        shutil.copyfile(longest["coherence_tif"], args.out / "coherence.tif")
        print(f"[insar] 默认入槽链 {longest['chain']} -> {args.out}/los_vel_mm_yr.tif")
    elif reports:
        import shutil

        shutil.copyfile(reports[0]["velocity_tif"], args.out / "los_vel_mm_yr.tif")
        shutil.copyfile(reports[0]["coherence_tif"], args.out / "coherence.tif")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())