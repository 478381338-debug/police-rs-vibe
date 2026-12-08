"""GEE 导出产物本地校验与标准化导入。

输入：从 GEE Drive 下载到同一目录的 GeoJSON（允许分片 `*-00000-0000*.geojson`）。
输出：`data/yantai_gee/<run_id>/` 下的标准契约文件：

    manifest.json
    candidates_land.geojson
    candidates_river.geojson
    river_observations.json
    viirs_f09.json

校验：
- manifest 必填键；展示几何 EPSG:4326；面积按 EPSG:32651 重算；
- 无 NaN/Inf、无空几何、无重复 id；
- 河道观测 valid_ratio 与 status 重算，缺测写 gap，不补 0；
- VIIRS 只接受 cf_cvg>=3，reliability 固定 0.35。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_gee_ingest.py \
      --src D:\\downloads\\gee-yantai --run-id gee-20261201-full
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import multisource  # noqa: E402

GEE_BASE = ROOT / "data" / "yantai_gee"
RIVER_STATUS = {"valid", "degraded", "gap"}


def _load_geojson(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(data, dict) and data.get("type") == "FeatureCollection":
        return [f for f in data.get("features") or [] if isinstance(f, dict)]
    if isinstance(data, dict) and data.get("type") == "Feature":
        return [data]
    if isinstance(data, list):
        return [f for f in data if isinstance(f, dict)]
    return []


def _classify(path: Path) -> str | None:
    name = path.name.lower()
    if "river_observ" in name or "calendar" in name:
        return "river_observations"
    if "candidates_river" in name or "river_candidates" in name:
        return "candidates_river"
    if "candidates_land" in name or "land_candidates" in name:
        return "candidates_land"
    if "viirs" in name:
        return "viirs"
    return None


def _collect(src: Path) -> dict[str, list[dict]]:
    buckets: dict[str, list[dict]] = {
        "candidates_land": [], "candidates_river": [],
        "river_observations": [], "viirs": [],
    }
    files = sorted(src.rglob("*.geojson")) + sorted(src.rglob("*.json"))
    seen: set[Path] = set()
    for path in files:
        if path in seen or path.name == "manifest.json":
            continue
        seen.add(path)
        kind = _classify(path)
        if not kind:
            continue
        buckets[kind].extend(_load_geojson(path))
    return buckets


def _coord_finite(value: Any) -> bool:
    if isinstance(value, (int, float)):
        return math.isfinite(float(value))
    if isinstance(value, (list, tuple)):
        return all(_coord_finite(v) for v in value)
    return True


def _looks_projected(geometry: dict) -> bool:
    def first(coord):
        while isinstance(coord, (list, tuple)) and coord and isinstance(coord[0], (list, tuple)):
            coord = coord[0]
        return coord

    point = first(geometry.get("coordinates"))
    if not isinstance(point, (list, tuple)) or len(point) < 2:
        return False
    return abs(float(point[0])) > 180 or abs(float(point[1])) > 90


def _to_wgs84(geometry: dict) -> dict:
    if not _looks_projected(geometry):
        return geometry
    from pyproj import Transformer
    from shapely.geometry import mapping, shape
    from shapely.ops import transform as shp_transform

    transformer = Transformer.from_crs("EPSG:32651", "EPSG:4326", always_xy=True)
    return mapping(shp_transform(transformer.transform, shape(geometry)))


def _normalize_features(features: list[dict], prefix: str, *,
                        channel: str, warnings: list[str]) -> list[dict]:
    out = []
    used: set[str] = set()
    for index, feature in enumerate(features):
        props = dict(feature.get("properties") or {})
        geometry = feature.get("geometry")
        if not geometry or not geometry.get("coordinates"):
            warnings.append(f"{prefix}: 第 {index} 个要素无几何，已跳过")
            continue
        geometry = _to_wgs84(geometry)
        if not _coord_finite(geometry.get("coordinates")):
            warnings.append(f"{prefix}: 第 {index} 个要素几何含 NaN/Inf，已跳过")
            continue
        fid = str(props.get("id") or "").strip()
        if not fid:
            fid = f"{prefix}-{index + 1:05d}"
        if fid in used:
            fid = f"{fid}-{index + 1}"
        used.add(fid)
        area = multisource.area_m2_utm32651(geometry)
        if area is None:
            warnings.append(f"{fid}: 面积重算失败（几何无效），已跳过")
            continue
        props["id"] = fid
        props["channel"] = channel
        props["platform"] = "gee"
        props["area_m2_utm32651"] = area
        props["area_ha"] = round(area / 10000.0, 4)
        props["center_lonlat"] = multisource.center_lonlat(geometry)
        props.setdefault("crs_display", "EPSG:4326")
        props.setdefault("crs_analysis", "EPSG:32651")
        out.append({"type": "Feature", "geometry": geometry, "properties": props})
    return out


def _normalize_river_rows(rows: list[dict], warnings: list[str]) -> dict:
    segments: dict[str, dict] = {}
    for index, row in enumerate(rows):
        props = dict(row.get("properties") or {})
        seg_id = props.get("segment_id") or props.get("id")
        if not seg_id:
            warnings.append(f"river_observations: 第 {index} 行缺 segment_id，已跳过")
            continue
        seg = segments.setdefault(str(seg_id), {
            "id": str(seg_id),
            "name": props.get("segment_name") or str(seg_id),
            "observations": [],
        })
        ratio = props.get("valid_ratio")
        try:
            ratio = None if ratio is None else round(float(ratio), 4)
        except (TypeError, ValueError):
            ratio = None
        status = props.get("status")
        if status not in RIVER_STATUS:
            status = multisource._obs_status(ratio)
        obs = {
            "date": str(props.get("date") or "")[:10] or None,
            "scene_id": props.get("scene_id"),
            "valid_ratio": ratio,
            "status": status,
            "cloud_pct": props.get("cloud_pct"),
        }
        if obs["date"]:
            seg["observations"].append(obs)
    normalized = multisource.normalize_river_observation({"segments": list(segments.values())})
    for seg in normalized.get("segments") or []:
        if seg.get("max_gap_days") is None and seg.get("valid_days"):
            warnings.append(f"{seg['id']}: 有效观测不足 2 期，最长空窗无法计算")
    return normalized


def _normalize_viirs(rows: list[dict], warnings: list[str]) -> dict:
    items = []
    for index, row in enumerate(rows):
        props = dict(row.get("properties") or {})
        if not props.get("event_id") and not props.get("month"):
            continue
        try:
            cf = float(props.get("cf_cvg"))
        except (TypeError, ValueError):
            cf = None
        if cf is not None and cf < 3:
            warnings.append(f"VIIRS {props.get('event_id') or index}: cf_cvg={cf} < 3，已剔除")
            continue
        items.append({
            "event_id": props.get("event_id"),
            "month": props.get("month"),
            "avg_rad": props.get("avg_rad"),
            "prev_avg_rad": props.get("prev_avg_rad"),
            "yoy_delta": props.get("yoy_delta"),
            "yoy_ratio": props.get("yoy_ratio"),
            "cf_cvg": cf,
            "L_core": props.get("L_core"),
            "L_ring": props.get("L_ring"),
            "L_net": props.get("L_net"),
            "f09_valid": props.get("f09_valid"),
            "f09_invalid_reason": (
                "urban_light_overflow"
                if (props.get("f09_valid") is False
                    and props.get("L_ring") is not None
                    and float(props.get("L_ring")) > 10.0)
                else ("cf_cvg<3" if (cf is not None and cf < 3) else None)),
            "reliability": 0.35,
            "valid": (cf is None or cf >= 3) and props.get("f09_valid") is not False,
        })
    return {"items": items, "reliability": 0.35,
            "note": "VIIRS ~463 m，仅作 T 族弱辅助；cf_cvg<3 已剔除，不补 0。"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GEE 导出产物本地校验与导入")
    parser.add_argument("--src", type=Path, required=True, help="GEE 下载目录")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--as-of", default=date.today().isoformat())
    parser.add_argument("--allow-partial", action="store_true",
                        help="缺少部分产物时仍登记 accepted（默认登记 failed）")
    args = parser.parse_args(argv)

    if not args.src.is_dir():
        print(f"源目录不存在：{args.src}", file=sys.stderr)
        return 2
    if not multisource.run_id_ok(args.run_id):
        print(f"非法 run_id：{args.run_id}", file=sys.stderr)
        return 2

    warnings: list[str] = []
    buckets = _collect(args.src)
    land = _normalize_features(buckets["candidates_land"], "GEE-L", channel="land", warnings=warnings)
    river = _normalize_features(buckets["candidates_river"], "GEE-R", channel="river", warnings=warnings)
    observations = _normalize_river_rows(buckets["river_observations"], warnings)
    viirs = _normalize_viirs(buckets["viirs"], warnings)

    errors = multisource.validate_candidates(land, platform="gee")
    errors += multisource.validate_candidates(river, platform="gee")
    for err in errors:
        warnings.append("契约错误：" + err)

    missing = []
    if not land:
        missing.append("candidates_land（0 个要素也允许，但文件必须存在）")
    if not river:
        missing.append("candidates_river")
    if not (observations.get("segments")):
        missing.append("river_observations")
    if not viirs.get("items"):
        missing.append("viirs_f09")
    status = "accepted" if not (missing or errors) or args.allow_partial else "failed"

    directory = GEE_BASE / args.run_id
    multisource.write_json(directory / "candidates_land.geojson", {
        "type": "FeatureCollection", "name": "candidates_land", "features": land,
    })
    multisource.write_json(directory / "candidates_river.geojson", {
        "type": "FeatureCollection", "name": "candidates_river", "features": river,
    })
    multisource.write_json(directory / "river_observations.json", observations)
    multisource.write_json(directory / "viirs_f09.json", viirs)
    manifest = {
        "run_id": args.run_id,
        "platform": "gee",
        "status": status,
        "as_of": args.as_of,
        "crs": {"display": "EPSG:4326", "analysis": "EPSG:32651"},
        "scale_offset": {
            "reflectance": "DN * 0.0001",
            "boa_add_offset": 0,
            "note": "COPERNICUS/S2_SR_HARMONIZED 已对齐基线，不再减 0.1",
        },
        "datasets": {
            "optical": "COPERNICUS/S2_SR_HARMONIZED",
            "cloud": "GOOGLE/CLOUD_SCORE_PLUS/V1/S2_HARMONIZED",
            "dynamic_world": "GOOGLE/DYNAMICWORLD/V1",
            "sar": "COPERNICUS/S1_GRD",
            "viirs": "NOAA/VIIRS/DNB/MONTHLY_V1/VCMSLCFG",
        },
        "counts": {
            "candidates_land": len(land),
            "candidates_river": len(river),
            "river_segments": len(observations.get("segments") or []),
            "viirs_items": len(viirs.get("items") or []),
            "aoi_count": len({(f.get("properties") or {}).get("aoi")
                              for f in land + river
                              if (f.get("properties") or {}).get("aoi")}),
        },
        "thresholds": {
            "cloud_score_cdf": 0.60,
            "land_scl": [4, 5, 7],
            "river_scl": [4, 5, 6, 7],
            "min_area_m2": 2000,
            "persistence_scenes": 2,
            "persistence_min_span_days": 15,
        },
        "limitations": [
            "10–20 m 光学：SWIR 原生 20 m，不宣称真实 10 m SWIR；<2000 m² 目标依赖高分复核。",
            "候选是初筛线索，不是违法概率或定罪依据。",
            "河道观测只表达 valid/degraded/gap，不表达是否存在采砂。",
            "Dynamic World 只做 N01/N02 软降权，不硬删除。",
            "SSH/CS+ 与谐波阈值未校准，跨区使用需重新评估。",
        ],
        "warnings": warnings,
        "missing": missing,
        "generated_at": multisource.now_iso(),
    }
    manifest_errors = multisource.validate_manifest(manifest, platform="gee")
    if manifest_errors:
        manifest["status"] = "failed"
        manifest["manifest_errors"] = manifest_errors
    multisource.write_json(directory / "manifest.json", manifest)
    multisource.register_run(GEE_BASE, {
        "run_id": args.run_id, "platform": "gee", "status": manifest["status"],
        "as_of": args.as_of, "counts": manifest["counts"],
        "directory": str(directory),
    })
    print(f"写入 {directory}")
    print(f"  status={manifest['status']} 陆地 {len(land)} / 河道 {len(river)} / "
          f"河段 {manifest['counts']['river_segments']} / VIIRS {manifest['counts']['viirs_items']}")
    if warnings:
        print(f"  {len(warnings)} 条警告（见 manifest.warnings）")
    return 0 if manifest["status"] == "accepted" else 1


def main_with_args(argv: list[str]) -> int:
    return main(argv)


if __name__ == "__main__":
    raise SystemExit(main())