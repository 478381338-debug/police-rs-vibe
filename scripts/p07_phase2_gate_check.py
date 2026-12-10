#!/usr/bin/env python
"""P07 二期资料门禁检查器（Gate 1–3）。

二期不由工程排期驱动，而由外部资料准入驱动。本脚本把方案中的准入条件
变成可执行检查：资料齐备且通过时返回 ok=true，否则列出 blockers。

用法示例：
  python scripts/p07_phase2_gate_check.py gate1 \
      --dom dom_5cm.tif --dtm dtm_20cm.tif --meta gate1_meta.json --out gate1.json
  python scripts/p07_phase2_gate_check.py gate2 \
      --dtm-before 2025_dtm.tif --dtm-after 2026_dtm.tif --out gate2.json
  python scripts/p07_phase2_gate_check.py gate3 \
      --geology geology.geojson --boreholes boreholes.csv --out gate3.json

meta JSON 至少包含：
  {"acquired_date": "2026-11-01", "vertical_datum": "1985 国家高程基准",
   "horizontal_crs": "CGCS2000", "accuracy_report": "检查点报告.pdf"}

钻孔 CSV 至少包含列：hole_id, lon, lat, elevation_m, depth_m, lithology。
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import rasterio
from rasterio.warp import transform_bounds

ROOT = Path(__file__).resolve().parents[1]
P07_BBOX = [120.185, 37.125, 120.245, 37.175]


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _read_json(path: Path | None) -> dict:
    if not path:
        return {}
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _resolution_m(src) -> float | None:
    """返回像元地面尺寸（米）；地理坐标系按纬度近似换算。"""
    if src.crs is None:
        return None
    if src.crs.is_projected:
        return float(abs(src.transform.a))
    lat = (src.bounds.top + src.bounds.bottom) / 2.0
    return float(abs(src.transform.a) * 111320.0 * math.cos(math.radians(lat)))


def _result(gate: str, checks: list[dict]) -> dict:
    blockers = [item for item in checks if item["status"] == "fail"]
    warnings = [item for item in checks if item["status"] == "warn"]
    return {
        "gate": gate,
        "ok": not blockers,
        "generated_at": _now(),
        "checks": checks,
        "blockers": blockers,
        "warnings": warnings,
    }


def gate1(dom: Path, dtm: Path, meta_path: Path | None, aoi_bbox: list[float],
          pointcloud: Path | None) -> dict:
    checks = []
    meta = _read_json(meta_path)
    for key in ("acquired_date", "vertical_datum", "horizontal_crs", "accuracy_report"):
        checks.append({
            "id": f"meta.{key}", "status": "pass" if meta.get(key) else "fail",
            "detail": meta.get(key) or "缺失", "requirement": "必须登记",
        })
    datasets = {}
    for role, path, limit in (("dom", dom, 0.10), ("dtm", dtm, 0.50)):
        if not path or not Path(path).is_file():
            checks.append({"id": role, "status": "fail", "detail": "文件不存在",
                           "requirement": f"GSD ≤ {limit} m"})
            continue
        try:
            src = rasterio.open(path)
        except Exception as exc:  # noqa: BLE001
            checks.append({"id": role, "status": "fail", "detail": f"无法打开：{exc}",
                           "requirement": "可读 GeoTIFF"})
            continue
        datasets[role] = src
        res = _resolution_m(src)
        checks.append({
            "id": f"{role}.resolution", "status": "pass" if res and res <= limit else "fail",
            "detail": f"{res:.3f} m" if res else "无 CRS/分辨率",
            "requirement": f"≤ {limit} m",
        })
        checks.append({
            "id": f"{role}.crs",
            "status": "pass" if src.crs and (src.crs.is_projected or role == "dom") else "warn",
            "detail": str(src.crs), "requirement": "建议投影坐标系（DTM 必须米制）",
        })
        if aoi_bbox and src.crs:
            try:
                b = transform_bounds("EPSG:4326", src.crs, *aoi_bbox)
                inside = (src.bounds.left <= b[0] and src.bounds.bottom <= b[1]
                          and src.bounds.right >= b[2] and src.bounds.top >= b[3])
                checks.append({"id": f"{role}.coverage",
                               "status": "pass" if inside else "fail",
                               "detail": f"影像 {tuple(round(v, 1) for v in src.bounds)}",
                               "requirement": "覆盖 P07 AOI"})
            except Exception as exc:  # noqa: BLE001
                checks.append({"id": f"{role}.coverage", "status": "warn",
                               "detail": f"覆盖检查失败：{exc}", "requirement": "覆盖 P07 AOI"})
    if pointcloud:
        ok = pointcloud.is_file() and pointcloud.stat().st_size > 0
        checks.append({"id": "pointcloud", "status": "pass" if ok else "fail",
                       "detail": f"{pointcloud.name} {pointcloud.stat().st_size if ok else 0} B",
                       "requirement": "陡壁/台阶补测点云或倾斜模型（可选）"})
    for src in datasets.values():
        src.close()
    return _result("gate1", checks)


def _grid_key(src) -> tuple:
    return (str(src.crs), round(float(src.transform.a), 4),
            round(float(src.transform.e), 4), tuple(round(v, 2) for v in src.bounds))


def gate2(dtm_before: Path, dtm_after: Path, aoi_bbox: list[float]) -> dict:
    checks = []
    if not dtm_before.is_file() or not dtm_after.is_file():
        return _result("gate2", [{"id": "inputs", "status": "fail",
                                  "detail": "两期 DTM 缺一", "requirement": "两期同口径裸地 DTM"}])
    with rasterio.open(dtm_before) as a, rasterio.open(dtm_after) as b:
        checks.append({"id": "crs", "status": "pass" if str(a.crs) == str(b.crs) else "fail",
                       "detail": f"{a.crs} vs {b.crs}", "requirement": "水平基准一致"})
        ra, rb = _resolution_m(a), _resolution_m(b)
        same_res = ra and rb and abs(ra - rb) / max(ra, rb) <= 0.01
        checks.append({"id": "resolution", "status": "pass" if same_res else "fail",
                       "detail": f"{ra:.3f} / {rb:.3f} m", "requirement": "分辨率一致（±1%）"})
        checks.append({"id": "grid", "status": "pass" if _grid_key(a) == _grid_key(b) else "fail",
                       "detail": f"{_grid_key(a)} vs {_grid_key(b)}",
                       "requirement": "同一格网原点与范围"})
        try:
            bbox = transform_bounds("EPSG:4326", a.crs, *aoi_bbox)
            win_a = rasterio.windows.from_bounds(*bbox, a.transform).round_offsets().round_lengths()
            win_b = rasterio.windows.from_bounds(*bbox, b.transform).round_offsets().round_lengths()
            za = a.read(1, window=win_a).astype("float64")
            zb = b.read(1, window=win_b).astype("float64")
            na, nb = a.nodata, b.nodata
            if za.shape != zb.shape:
                checks.append({"id": "overlap", "status": "fail",
                               "detail": f"{za.shape} vs {zb.shape}", "requirement": "重叠区可比较"})
            else:
                valid = np.isfinite(za) & np.isfinite(zb)
                if na is not None:
                    valid &= za != na
                if nb is not None:
                    valid &= zb != nb
                ratio = float(valid.mean()) if valid.size else 0.0
                if not valid.size or not math.isfinite(ratio):
                    checks.append({"id": "overlap", "status": "fail",
                                   "detail": "AOI 不在栅格覆盖内",
                                   "requirement": "≥ 80%"})
                    ratio = 0.0
                else:
                    checks.append({"id": "overlap", "status": "pass" if ratio >= 0.8 else "fail",
                                   "detail": f"共同有效 {ratio:.1%}", "requirement": "≥ 80%"})
                if valid.sum() > 100:
                    dz = (zb - za)[valid]
                    sigma = 1.4826 * float(np.median(np.abs(dz - np.median(dz))))
                    min_lod = 1.96 * math.sqrt(2.0) * sigma
                    checks.append({"id": "min_lod", "status": "pass" if sigma > 0 else "warn",
                                   "detail": f"σ={sigma:.3f} m, minLoD={min_lod:.3f} m",
                                   "requirement": "报告 σ 与 minLoD，禁止只报裸体积"})
        except Exception as exc:  # noqa: BLE001
            checks.append({"id": "overlap", "status": "fail",
                           "detail": f"重叠计算失败：{exc}", "requirement": "重叠区可比较"})
    return _result("gate2", checks)


def gate3(geology: Path | None, boreholes: Path | None, profile: Path | None) -> dict:
    checks = []
    if geology:
        ok = geology.is_file() and geology.stat().st_size > 0
        checks.append({"id": "geology", "status": "pass" if ok else "fail",
                       "detail": geology.name if ok else "缺失",
                       "requirement": "注明比例尺/版本/图例的地质图"})
    else:
        checks.append({"id": "geology", "status": "fail", "detail": "未提供",
                       "requirement": "地质图"})
    if boreholes and Path(boreholes).is_file():
        required = {"hole_id", "lon", "lat", "elevation_m", "depth_m", "lithology"}
        with Path(boreholes).open("r", encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        columns = set(rows[0].keys()) if rows else set()
        missing = required - columns
        checks.append({"id": "boreholes.columns", "status": "pass" if not missing else "fail",
                       "detail": "缺 " + ",".join(sorted(missing)) if missing else "字段齐全",
                       "requirement": "六字段齐全"})
        checks.append({"id": "boreholes.count",
                       "status": "pass" if len(rows) >= 3 else "fail",
                       "detail": f"{len(rows)} 孔", "requirement": "≥ 3 孔"})
        bad = [r for r in rows if not r.get("hole_id") or not r.get("lithology")]
        checks.append({"id": "boreholes.content",
                       "status": "pass" if rows and not bad else "fail",
                       "detail": f"{len(bad)} 行缺孔号/岩性",
                       "requirement": "每孔有编号与岩性描述"})
    else:
        checks.append({"id": "boreholes", "status": "fail", "detail": "未提供",
                       "requirement": "钻孔台账 CSV"})
    if profile:
        ok = Path(profile).is_file() and Path(profile).stat().st_size > 0
        checks.append({"id": "profile", "status": "pass" if ok else "fail",
                       "detail": Path(profile).name if ok else "缺失",
                       "requirement": "二维地质剖面（起止断面线/层界/产状）"})
    else:
        checks.append({"id": "profile", "status": "warn", "detail": "未提供",
                       "requirement": "二维地质剖面（可选，但三维构面需要）"})
    return _result("gate3", checks)


def main() -> None:
    parser = argparse.ArgumentParser(description="P07 二期资料门禁检查")
    sub = parser.add_subparsers(dest="gate", required=True)

    g1 = sub.add_parser("gate1", help="矿坑实景与实测建筑资料准入")
    g1.add_argument("--dom", type=Path, required=True)
    g1.add_argument("--dtm", type=Path, required=True)
    g1.add_argument("--pointcloud", type=Path)
    g1.add_argument("--meta", type=Path)
    g1.add_argument("--aoi-bbox", type=float, nargs=4, default=P07_BBOX)
    g1.add_argument("--out", type=Path)

    g2 = sub.add_parser("gate2", help="双期挖填方资料准入")
    g2.add_argument("--dtm-before", type=Path, required=True)
    g2.add_argument("--dtm-after", type=Path, required=True)
    g2.add_argument("--aoi-bbox", type=float, nargs=4, default=P07_BBOX)
    g2.add_argument("--out", type=Path)

    g3 = sub.add_parser("gate3", help="地下地质剖面资料准入")
    g3.add_argument("--geology", type=Path)
    g3.add_argument("--boreholes", type=Path)
    g3.add_argument("--profile", type=Path)
    g3.add_argument("--out", type=Path)

    args = parser.parse_args()
    if args.gate == "gate1":
        result = gate1(args.dom, args.dtm, args.meta, args.aoi_bbox, args.pointcloud)
    elif args.gate == "gate2":
        result = gate2(args.dtm_before, args.dtm_after, args.aoi_bbox)
    else:
        result = gate3(args.geology, args.boreholes, args.profile)
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload, encoding="utf-8")
    print(payload)
    if not result["ok"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()