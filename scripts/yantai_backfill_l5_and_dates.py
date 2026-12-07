"""一次性/可重复的烟台多源槽位口径修复与坡度回填脚本。

执行内容（全部走不可变版本库 write_version/activate，保持 SHA-256 完整）：
  1. 修复 L1_optical_change 未来日期：基于含 29 陆地 + 300 河道候选的 GEE 版本
     `20261204-151018-gee-ae65`，将 `observed_at` 的导出窗上界 `2026-12-31`
     修正为实际导出批次截止日 `2026-12-03`（`export_tag=20261203`）。
  2. 回填 L5_terrain_dem 29 个陆地候选的真实 `slope_deg`（与 `slope_p90`、`tpi_raster_m`），
     直接从当前激活槽位（或 static_merged）的 `dem_slope_tpi_utm32651.tif` 逐多边形提取中位数。
  3. 清理空壳 L6_history_night（仅当 `viirs_f09.json` 的 `items` 为空且 `data_date` 为未来日期时停用）。
  4. 调用 `yantai_layer_pipeline.reanalyze` 发布新不可变版本，刷新 `LATEST.json`。
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from datetime import date
from pathlib import Path

import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.mask import mask as rio_mask
from shapely.geometry import mapping, shape
from shapely.ops import transform as shp_transform

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config, yantai_layer_pipeline, yantai_layers  # noqa: E402

L1_SOURCE = config.DATA / "yantai_layers" / "L1_optical_change" / "20261204-151018-gee-ae65"
MERGED_DEM = config.DATA / "yantai_layers" / "static_merged" / "dem_slope_tpi_utm32651.tif"
L5_FALLBACK_STATS = config.DATA / "yantai_layers" / "L5_terrain_dem" / "20261205-105318-gee-fbda" / "terrain_stats.json"


def _fix_l1_dates(export_date: str = "2026-12-03") -> dict:
    if not L1_SOURCE.is_dir():
        raise FileNotFoundError(f"缺少源 L1 目录：{L1_SOURCE}")
    with tempfile.TemporaryDirectory(dir=ROOT / ".tmp") as td:
        tmp = Path(td)
        land = json.loads((L1_SOURCE / "candidates_land.geojson").read_text(encoding="utf-8"))
        fixed_count = 0
        for feat in land.get("features") or []:
            props = feat.setdefault("properties", {})
            original = str(props.get("observed_at") or "")[:10]
            if original > date.today().isoformat():
                # 保留原始导出窗上界，不再把日期钳位当作真实观测日期。
                props.setdefault("observed_at_original", original)
                props.setdefault("window_end_original", props.get("window_end") or original)
                props["observed_at"] = export_date
                props["observed_at_clamped"] = True
                props.setdefault("window_start", "2022-01-01")
                props.setdefault("window_end", export_date)
                props.setdefault("baseline_at", props.get("window_start") or "2022-01-01")
                props.setdefault("date_clamp_reason",
                                 "GEE 导出窗上界不是成像日期，按 export_tag 截止日回写并保留原值")
                fixed_count += 1
        land_out = tmp / "candidates_land.geojson"
        land_out.write_text(json.dumps(land, ensure_ascii=False), encoding="utf-8")

        river_out = tmp / "candidates_river.geojson"
        shutil.copy2(L1_SOURCE / "candidates_river.geojson", river_out)
        obs_out = tmp / "river_observations.json"
        shutil.copy2(L1_SOURCE / "river_observations.json", obs_out)

        src_manifest = json.loads((L1_SOURCE / "manifest.json").read_text(encoding="utf-8"))
        manifest = {
            "source": "gee",
            "data_date": export_date,
            "crs": src_manifest.get("crs") or {"display": "EPSG:4326", "analysis": "EPSG:32651"},
            "scale_offset": src_manifest.get("scale_offset") or "S2_SR_HARMONIZED：DN * 0.0001（不得再减 0.1）",
            "derived_from": L1_SOURCE.name,
            "date_fix_note": f"修正 {fixed_count} 条陆地候选的 observed_at（原 window 上界 2026-12-31 -> export_tag 截止日 {export_date}）",
            "limitations": [
                "GEE 导出只代表所给时间窗与 AOI，不等于连续监测。",
                "候选是变化线索，不是违法概率；缺失写 null，不补 0。",
            ],
        }
        info = yantai_layers.write_version(
            "L1_optical_change",
            {
                "candidates_land.geojson": land_out,
                "candidates_river.geojson": river_out,
                "river_observations.json": obs_out,
            },
            manifest=manifest,
            source="gee",
            data_date=export_date,
        )
        yantai_layers.activate("L1_optical_change", info["version"])
        return {"version": info["version"], "data_date": export_date, "fixed_land_dates": fixed_count,
                "land_count": len(land.get("features") or [])}


def _backfill_l5_slope() -> dict:
    active_l5 = yantai_layers.active_entry("L5_terrain_dem")
    l5_dir = Path(active_l5.get("directory") or active_l5["dir"]) if active_l5 else None
    dem_path = (l5_dir / "dem_slope_tpi_utm32651.tif") if (l5_dir and (l5_dir / "dem_slope_tpi_utm32651.tif").is_file()) else MERGED_DEM
    if not dem_path.is_file():
        raise FileNotFoundError(f"缺少 DEM 坡度/TPI 栅格：{dem_path}")

    stats_path = (l5_dir / "terrain_stats.json") if (l5_dir and (l5_dir / "terrain_stats.json").is_file()) else L5_FALLBACK_STATS
    ts = json.loads(stats_path.read_text(encoding="utf-8")) if stats_path.is_file() else {"items": {}}
    items = ts.setdefault("items", {})

    active_l1 = yantai_layers.active_entry("L1_optical_change")
    land_fc = json.loads((Path(active_l1.get("directory") or active_l1["dir"]) / "candidates_land.geojson").read_text(encoding="utf-8"))
    to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True).transform

    def _geom_utm(geometry: dict):
        """兼容两种 L1 来源：earth-search 直接给 EPSG:32651，GEE 导出给 WGS84。"""
        geom = shape(geometry)
        if geom.is_empty:
            return geom
        minx = float(geom.bounds[0])
        return geom if abs(minx) > 180 else shp_transform(to_utm, geom)

    filled = 0
    slopes: list[float] = []
    with rasterio.open(dem_path) as ds:
        for feat in land_fc.get("features") or []:
            cid = str((feat.get("properties") or {}).get("id") or "")
            if not cid or not feat.get("geometry"):
                continue
            geom_utm = _geom_utm(feat["geometry"])
            try:
                out, _ = rio_mask(ds, [mapping(geom_utm)], crop=True, all_touched=True)
            except ValueError:
                continue
            sl = out[0][np.isfinite(out[0])]
            tp = out[1][np.isfinite(out[1])] if out.shape[0] >= 2 else np.array([])
            if sl.size == 0:
                continue
            entry = items.setdefault(cid, {})
            s_med = round(float(np.median(sl)), 2)
            entry["slope_deg"] = s_med
            entry["slope_p90_deg"] = round(float(np.percentile(sl, 90)), 2)
            entry["slope_px_20m"] = int(sl.size)
            if entry.get("tpi") is None and tp.size > 0:
                entry["tpi"] = round(float(np.median(tp)), 3)
            slopes.append(s_med)
            filled += 1

    dem_src_tag = (active_l5 or {}).get("source") or "local"
    today = date.today().isoformat()
    ts["generated_at"] = today
    ts["slope_source"] = f"{dem_src_tag}:{dem_path.name} (20 m EPSG:32651 polygon median)"
    ts["note"] = "slope_deg 由 20 m EPSG:32651 坡度栅格逐候选多边形中位数回填；缺失保持 null 不补 0。"

    with tempfile.TemporaryDirectory(dir=ROOT / ".tmp") as td:
        tmp = Path(td)
        stats_out = tmp / "terrain_stats.json"
        stats_out.write_text(json.dumps(ts, ensure_ascii=False, indent=2), encoding="utf-8")
        manifest = {
            "source": dem_src_tag,
            "data_date": today,
            "crs": {"display": "EPSG:4326", "analysis": "EPSG:32651"},
            "scale_offset": "坡度单位度（°），TPI 单位米（m）",
            "slope_backfilled_count": filled,
            "limitations": [
                "slope_deg 为 20 m 栅格多边形中位数，不替代工程边坡测量。",
            ],
        }
        info = yantai_layers.write_version(
            "L5_terrain_dem",
            {
                "terrain_stats.json": stats_out,
                "dem_slope_tpi_utm32651.tif": dem_path,
            },
            manifest=manifest,
            source=dem_src_tag,
            data_date=today,
        )
        yantai_layers.activate("L5_terrain_dem", info["version"])
        return {
            "version": info["version"],
            "filled": filled,
            "min_slope_deg": min(slopes) if slopes else None,
            "max_slope_deg": max(slopes) if slopes else None,
        }


def _cleanup_empty_future_l6() -> dict:
    active_l6 = yantai_layers.active_entry("L6_history_night")
    if not active_l6:
        return {"action": "already_inactive"}
    d = Path(active_l6.get("directory") or active_l6["dir"])
    dd = str(active_l6.get("data_date") or "")[:10]
    vp = d / "viirs_f09.json"
    items = (json.loads(vp.read_text(encoding="utf-8")).get("items") or []) if vp.is_file() else []
    if len(items) == 0 and dd > date.today().isoformat():
        yantai_layers.deactivate_slot("L6_history_night", reason="empty_viirs_and_future_data_date_cleanup")
        return {"action": "deactivated", "prev_version": active_l6.get("version"), "prev_date": dd}
    return {"action": "kept", "items": len(items), "data_date": dd}


def main() -> int:
    (ROOT / ".tmp").mkdir(exist_ok=True)
    l1_res = _fix_l1_dates("2026-12-03")
    l5_res = _backfill_l5_slope()
    l6_res = _cleanup_empty_future_l6()
    re_res = yantai_layer_pipeline._reanalyze(
        ["L1_optical_change", "L2_dynamic_lulc", "L5_terrain_dem"],
        actor="admin",
        trigger="layers-backfill-date-slope",
        job_id=None,
    )
    print(json.dumps({
        "l1": l1_res,
        "l5": l5_res,
        "l6": l6_res,
        "reanalyze": {
            "run_id": re_res.get("run_id"),
            "ok": re_res.get("ok"),
            "source_as_of": re_res.get("source_as_of"),
            "event_count": re_res.get("event_count"),
        },
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
