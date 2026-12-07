"""陆地候选口径审计：闭运算前后面积/斑块数对比 + 指定超大斑块归因。

对应《方案2》第 2 步与第四节：切换前保留旧 GeoJSON，量化
`3×3 binary_closing` 对斑块数与面积的影响，并专项核查
`GEE-L-longkou-00020` 是否为闭运算把多个碎斑连成的大斑。

用法：
  .venv\\Scripts\\python.exe scripts/audit_land_recompute.py \
      --old data/yantai_layers/L1_optical_change/<v>/candidates_land.geojson \
      --recompute outputs/方案2_陆地重算_20261206 \
      --src data/yantai_gee/inbox/20261203 \
      --out outputs/方案2_陆地重算_20261206
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import land_thresholds  # noqa: E402

THR = land_thresholds.load()
LEGACY = ["alarm_scenes", "span_days", "r_bsi", "d_ndvi", "BSI",
          "NDVI", "MNDWI", "NDTI", "IRON"]


def _mask(data: np.ndarray) -> np.ndarray:
    alarm, span, r_bsi, d_ndvi, bsi, _ndvi, mndwi = data[:7]
    valid = (np.isfinite(alarm) & np.isfinite(span) & np.isfinite(r_bsi)
             & np.isfinite(d_ndvi) & np.isfinite(bsi) & np.isfinite(mndwi))
    return (valid & (alarm >= THR["alarm_min"]) & (span >= THR["span_min_days"])
            & (r_bsi >= THR["r_bsi_min"]) & (d_ndvi <= THR["d_ndvi_max"])
            & (bsi >= THR["bsi_min"]) & (mndwi <= THR["land_mndwi_max"]))


def _components(mask: np.ndarray, min_pixels: int, min_area_m2: float,
                px_area: float) -> list[int]:
    from scipy import ndimage as ndi

    lab, n = ndi.label(mask, structure=np.ones((3, 3), dtype=int))
    counts = np.bincount(lab.ravel(), minlength=n + 1)
    return [int(counts[cid]) for cid in range(1, n + 1)
            if counts[cid] >= min_pixels and counts[cid] * px_area >= min_area_m2]


def _audit_patch(geom: dict, raster_path: Path, target_id: str) -> dict:
    """把旧斑块几何投影回栅格，统计它覆盖的生掩膜连通域。"""
    import rasterio
    from pyproj import Transformer
    from rasterio.features import geometry_mask
    from scipy import ndimage as ndi
    from shapely.geometry import mapping, shape
    from shapely.ops import transform as shp_transform

    to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True).transform
    geometry = mapping(shp_transform(to_utm, shape(geom)))
    with rasterio.open(raster_path) as ds:
        data = ds.read().astype("float64")
        transform = ds.transform
        px_area = abs(float(transform.a) * float(transform.e))
    raw = _mask(data)
    closed = ndi.binary_closing(raw, structure=np.ones((3, 3), dtype=bool))
    inside = geometry_mask([geometry], out_shape=raw.shape, transform=transform,
                           invert=True, all_touched=False)
    result = {"id": target_id, "raster": raster_path.name,
              "polygon_pixels": int(inside.sum()),
              "polygon_area_ha": round(float(inside.sum()) * px_area / 10000, 4)}
    for name, mask in (("raw", raw), ("closed", closed)):
        lab, _n = ndi.label(mask, structure=np.ones((3, 3), dtype=int))
        labels = lab[inside & mask]
        unique, counts = np.unique(labels, return_counts=True)
        result[f"{name}_components"] = [
            {"label": int(label), "pixels": int(count),
             "area_ha": round(int(count) * px_area / 10000, 4)}
            for label, count in zip(unique, counts) if label != 0]
        result[f"{name}_pixels_inside"] = int((inside & mask).sum())
        result[f"{name}_area_ha"] = round(
            float((inside & mask).sum()) * px_area / 10000, 4)
    return result


def _plot(summary: dict, out_png: Path) -> str | None:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as exc:  # noqa: BLE001 - 缺 matplotlib 时报告仍可用
        return f"未出图：{exc}"
    labels = ["旧激活版本", "同栅格·闭运算", "同栅格·无闭运算"]
    keys = ["old_active", "same_raster_closed", "same_raster_raw"]
    counts = [summary[key]["count"] for key in keys]
    areas = [summary[key]["total_ha"] for key in keys]
    maxes = [summary[key]["max_ha"] for key in keys]
    fig, axes = plt.subplots(1, 3, figsize=(11, 3.6))
    for ax, values, title, unit in zip(
            axes, (counts, areas, maxes),
            ("斑块数", "总面积", "单斑最大面积"), ("个", "ha", "ha")):
        bars = ax.bar(labels, values, color=["#8c8c8c", "#d9822b", "#2f6f9f"])
        ax.set_title(f"{title}（{unit}）")
        ax.tick_params(axis="x", labelrotation=15)
        for bar, value in zip(bars, values):
            ax.text(bar.get_x() + bar.get_width() / 2, bar.get_height(),
                    f"{value:.2f}" if isinstance(value, float) else str(value),
                    ha="center", va="bottom", fontsize=8)
    fig.suptitle("陆地候选：闭运算口径对比（同一批 20 m 栅格）")
    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=160)
    plt.close(fig)
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="陆地候选闭运算口径审计")
    parser.add_argument("--old", type=Path, required=True)
    parser.add_argument("--recompute", type=Path, required=True)
    parser.add_argument("--src", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--patch-id", default="GEE-L-longkou-00020")
    args = parser.parse_args(argv)

    import rasterio

    old = json.loads(args.old.read_text(encoding="utf-8"))
    old_features = old.get("features") or []
    old_total = sum(float(f["properties"].get("area_ha") or 0) for f in old_features)
    old_max = max(old_features, key=lambda f: float(f["properties"].get("area_ha") or 0))
    new_features = []
    for path in sorted(args.recompute.glob("candidates_land_*.geojson")):
        new_features += json.loads(path.read_text(encoding="utf-8")).get("features") or []

    closed_counts: list[int] = []
    closed_areas: list[float] = []
    raw_counts: list[int] = []
    raw_areas: list[float] = []
    closed_max = 0.0
    raw_max = 0.0
    for path in sorted(args.src.glob("*land_raster_*.tif")):
        with rasterio.open(path) as ds:
            data = ds.read().astype("float64")
            px_area = abs(float(ds.transform.a) * float(ds.transform.e))
        base = _mask(data)
        from scipy import ndimage as ndi
        closed = ndi.binary_closing(base, structure=np.ones((3, 3), dtype=bool))
        closed_px = _components(closed, THR["min_pixels"], 3000.0, px_area)
        raw_px = _components(base, THR["min_pixels"], THR["min_area_m2"], px_area)
        closed_counts.append(len(closed_px))
        closed_areas.append(sum(closed_px) * px_area / 10000)
        raw_counts.append(len(raw_px))
        raw_areas.append(sum(raw_px) * px_area / 10000)
        if closed_px:
            closed_max = max(closed_max, max(closed_px) * px_area / 10000)
        if raw_px:
            raw_max = max(raw_max, max(raw_px) * px_area / 10000)

    new_total = sum(float(f["properties"].get("area_ha") or 0) for f in new_features)
    new_max = max(new_features, key=lambda f: float(f["properties"].get("area_ha") or 0))
    summary = {
        "generated_at": "2026-12-06",
        "threshold_config": THR["version"],
        "min_pixels": THR["min_pixels"],
        "min_area_m2": THR["min_area_m2"],
        "old_active": {
            "count": len(old_features),
            "total_ha": round(old_total, 2),
            "max_id": old_max["properties"]["id"],
            "max_ha": round(float(old_max["properties"]["area_ha"]), 2),
        },
        "same_raster_closed": {
            "count": sum(closed_counts),
            "total_ha": round(sum(closed_areas), 2),
            "max_ha": round(closed_max, 2),
        },
        "same_raster_raw": {
            "count": sum(raw_counts),
            "total_ha": round(sum(raw_areas), 2),
            "max_ha": round(raw_max, 2),
        },
        "new_recompute": {
            "count": len(new_features),
            "total_ha": round(new_total, 2),
            "max_id": new_max["properties"]["id"],
            "max_ha": round(float(new_max["properties"]["area_ha"]), 2),
            "valid_dates_count_status": sorted({
                str((f["properties"].get("valid_dates_count_status")))
                for f in new_features}),
        },
    }
    # 同栅格闭运算的最大单斑（逐 AOI 找最大值）。
    max_closed = 0.0
    for path in sorted(args.src.glob("*land_raster_*.tif")):
        with rasterio.open(path) as ds:
            data = ds.read().astype("float64")
            px_area = abs(float(ds.transform.a) * float(ds.transform.e))
        from scipy import ndimage as ndi
        closed = ndi.binary_closing(_mask(data), structure=np.ones((3, 3), dtype=bool))
        px = _components(closed, THR["min_pixels"], 3000.0, px_area)
        if px:
            max_closed = max(max_closed, max(px) * px_area / 10000)
    summary["same_raster_closed"]["max_ha"] = round(max_closed, 2)

    patch = next((f for f in old_features
                  if f["properties"].get("id") == args.patch_id), None)
    patch_audit = None
    if patch:
        stem = f"*land_raster_{patch['properties']['aoi']}.tif"
        rasters = sorted(args.src.glob(stem))
        if rasters:
            patch_audit = _audit_patch(patch["geometry"], rasters[0], args.patch_id)
            patch_audit["old_area_ha"] = round(float(
                patch["properties"]["area_ha"]), 2)
    summary["patch_audit"] = patch_audit
    summary["closing_effect"] = {
        "area_gain_ha": round(sum(closed_areas) - sum(raw_areas), 2),
        "area_gain_pct": (round((sum(closed_areas) / sum(raw_areas) - 1) * 100, 2)
                          if sum(raw_areas) else None),
        "patch_count_delta": sum(closed_counts) - sum(raw_counts),
    }

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "land_recompute_audit_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    plot_error = _plot(summary, args.out / "land_recompute_compare.png")
    lines = [
        "# 陆地候选口径重算审计（方案2 第 2 步）",
        "",
        f"- 权威阈值：`config_land_thresholds.json` v{THR['version']}；"
        f"`MIN_PIXELS={THR['min_pixels']}`，`MIN_AREA_M2={THR['min_area_m2']:.0f}`"
        f"（= {THR['min_pixels']} × {THR['pixel_size_m']}² m²）",
        f"- 闭运算：`{THR['closing_kernel']}`（null = 矢量化前不做闭运算）",
        "",
        "## 斑块数与面积",
        "",
        "| 口径 | 斑块数 | 总面积 ha | 单斑最大 ha |",
        "|---|---:|---:|---:|",
        f"| 旧激活版本（历史 GEE 导出） | {summary['old_active']['count']} | "
        f"{summary['old_active']['total_ha']} | "
        f"{summary['old_active']['max_ha']}（{summary['old_active']['max_id']}） |",
        f"| 同批栅格·3×3 闭运算 | {summary['same_raster_closed']['count']} | "
        f"{summary['same_raster_closed']['total_ha']} | "
        f"{summary['same_raster_closed']['max_ha']} |",
        f"| 同批栅格·无闭运算（新口径） | {summary['same_raster_raw']['count']} | "
        f"{summary['same_raster_raw']['total_ha']} | "
        f"{summary['same_raster_raw']['max_ha']} |",
        "",
        f"闭运算影响：面积 {summary['closing_effect']['area_gain_ha']:+.2f} ha"
        f"（{summary['closing_effect']['area_gain_pct']:+.2f}%），"
        f"斑块数 {summary['closing_effect']['patch_count_delta']:+d}。",
        "",
        "## 新口径重算产物",
        "",
        f"- `outputs/方案2_陆地重算_20261206/candidates_land_<aoi>.geojson`："
        f"{summary['new_recompute']['count']} 个斑块，{summary['new_recompute']['total_ha']} ha；"
        f"单斑最大 {summary['new_recompute']['max_ha']} ha"
        f"（{summary['new_recompute']['max_id']}）。",
        f"- `valid_dates_count` 状态：{', '.join(summary['new_recompute']['valid_dates_count_status'])}"
        "（旧 9 波段栅格无该波段，按缺口标记，不用 alarm_scenes 顶替）。",
    ]
    if patch_audit:
        raw_parts = "、".join(
            f"{item['area_ha']} ha/{item['pixels']} px"
            for item in patch_audit["raw_components"])
        closed_parts = "、".join(
            f"{item['area_ha']} ha/{item['pixels']} px"
            for item in patch_audit["closed_components"])
        lines += [
            "",
            f"## 专项核查 `{args.patch_id}`",
            "",
            f"- 旧面积 {patch_audit['old_area_ha']} ha；几何覆盖 "
            f"{patch_audit['polygon_pixels']} 个 20 m 像元。",
            f"- 原始掩膜在该几何内 {len(patch_audit['raw_components'])} 个连通域、"
            f"{patch_audit['raw_area_ha']} ha（{raw_parts}）。",
            f"- 闭运算后在该几何内 {len(patch_audit['closed_components'])} 个连通域、"
            f"{patch_audit['closed_area_ha']} ha（{closed_parts}）。",
        ]
        if len(patch_audit["raw_components"]) > 1:
            small = sum(1 for item in patch_audit["raw_components"]
                        if item["pixels"] < THR["min_pixels"])
            lines.append(
                f"- 结论：闭运算把 1 个主斑块与 {small} 个低于 {THR['min_pixels']} px "
                f"的碎斑连成一个大斑，面积由 {patch_audit['raw_area_ha']} ha 虚增到 "
                f"{patch_audit['closed_area_ha']} ha；新口径不再合并，"
                f"低于 {THR['min_pixels']} px 的碎斑直接剔除。")
    if plot_error:
        lines += ["", f"- 对比图未生成：{plot_error}"]
    else:
        lines += ["", "对比图：`land_recompute_compare.png`（同批栅格三口径）。"]
    (args.out / "land_recompute_report.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())