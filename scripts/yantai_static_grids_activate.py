"""合并 L2/L5 分 AOI GeoTIFF 并写入图层槽位（WP-2.4 收尾）。

GEE 导出的是 8 个 AOI 的分幅 GeoTIFF；平台槽位契约要求单文件全区栅格
（`load_grid` 按 bbox 开窗读取）。本脚本：
  1. 合并 `L2_dw_crops_prob_*.tif` → `dw_crops_prob.tif`（3 波段）；
  2. 合并 `L5_dem_slope_tpi_*.tif` → `dem_slope_tpi_utm32651.tif`（2 波段）；
  3. 复用现有槽位的 JSON（dw_lulc_summary / terrain_stats），调用
     `app.yantai_layers.write_version` 过 Pre-Gate 并原子激活。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_static_grids_activate.py \
    --inbox data/yantai_layers/static_inbox
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import date
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _merge(paths: list[Path], out_path: Path) -> dict:
    import rasterio
    from rasterio.merge import merge

    datasets = [rasterio.open(path) for path in paths]
    try:
        crs = datasets[0].crs
        if any(ds.crs != crs for ds in datasets):
            raise SystemExit("分幅栅格 CRS 不一致，拒绝合并")
        data, transform = merge(datasets, nodata=np.nan, dtype="float32")
        profile = {
            "driver": "GTiff", "height": data.shape[1], "width": data.shape[2],
            "count": data.shape[0], "dtype": "float32", "crs": crs,
            "transform": transform, "nodata": np.nan, "compress": "deflate",
        }
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with rasterio.open(out_path, "w", **profile) as ds:
            ds.write(data.astype("float32"))
            ds.update_tags(merged_from=",".join(p.name for p in paths))
        return {"path": str(out_path), "shape": list(data.shape),
                "crs": str(crs), "sources": len(paths)}
    finally:
        for ds in datasets:
            ds.close()


def _active_json(slot_id: str, filename: str) -> Path:
    from mining_watch import layer_features

    layers = layer_features.active_layers(refresh=True)
    info = layers.get(slot_id)
    if not info:
        raise SystemExit(f"槽位 {slot_id} 没有 active 版本，无法复用 {filename}")
    path = Path(info["dir"]) / filename
    if not path.is_file():
        raise SystemExit(f"槽位 {slot_id} 缺少 {filename}")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="合并 L2/L5 静态栅格并入槽")
    parser.add_argument("--inbox", type=Path,
                        default=ROOT / "data" / "yantai_layers" / "static_inbox")
    parser.add_argument("--work", type=Path,
                        default=ROOT / "data" / "yantai_layers" / "static_merged")
    parser.add_argument("--no-activate", action="store_true")
    args = parser.parse_args()

    l2_files = sorted(args.inbox.glob("L2_dw_crops_prob_*.tif"))
    l5_files = sorted(args.inbox.glob("L5_dem_slope_tpi_*.tif"))
    if not l2_files or not l5_files:
        raise SystemExit(f"inbox 缺少分幅栅格：L2={len(l2_files)} L5={len(l5_files)}")
    l2_merged = _merge(l2_files, args.work / "dw_crops_prob.tif")
    l5_merged = _merge(l5_files, args.work / "dem_slope_tpi_utm32651.tif")
    print("[merge] L2", json.dumps(l2_merged, ensure_ascii=False))
    print("[merge] L5", json.dumps(l5_merged, ensure_ascii=False))

    if args.no_activate:
        return 0
    from app import yantai_layers

    l2_json = _active_json("L2_dynamic_lulc", "dw_lulc_summary.json")
    l5_json = _active_json("L5_terrain_dem", "terrain_stats.json")
    manifest = {
        "source": "gee",
        "data_date": date.today().isoformat(),
        "limitations": [
            "L2 为 Dynamic World 2022–2024 生长季概率中位数，不是逐年动态分类。",
            "L5 由 GLO-30 DEM 派生，slope/TPI 仅在 20 m 网格上有效。",
        ],
    }
    l2 = yantai_layers.write_version(
        "L2_dynamic_lulc",
        {"dw_crops_prob.tif": args.work / "dw_crops_prob.tif",
         "dw_lulc_summary.json": l2_json},
        manifest=manifest, source="gee", data_date=date.today().isoformat())
    l5 = yantai_layers.write_version(
        "L5_terrain_dem",
        {"dem_slope_tpi_utm32651.tif": args.work / "dem_slope_tpi_utm32651.tif",
         "terrain_stats.json": l5_json},
        manifest=manifest, source="gee", data_date=date.today().isoformat())
    print(json.dumps({"L2": l2, "L5": l5}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())