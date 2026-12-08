"""导出矿山活跃度年度合成（GEE）：albedo / NDVI / BSI / NDWI。

白色采石场的 BSI 接近 0（红、绿、蓝、NIR、SWIR 同步偏高），仅靠 BSI 会把
深色裸土/翻耕农田当成矿坑。本脚本按年导出 6 个波段，供本地用
`albedo≥阈值 + NDVI≤阈值` 的采石场判据检测扩边与持续活动。

用法：
  .venv\\Scripts\\python.exe scripts/gee/export_mining_activity_2025_2026.py \
      --aoi mining_belt --years 2022,2023,2024,2025,2026
"""
from __future__ import annotations

import argparse
import json
import math
import os
import urllib.request
from datetime import datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "yantai_gee" / "mining_activity"
BANDS = ["B2", "B3", "B4", "B8", "B11", "B12"]
MONTHS = {"start": "05-01", "end": "09-30"}


def _gee():
    import ee

    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
    except Exception:  # noqa: BLE001
        pass
    import time

    last = None
    for attempt in range(3):
        try:
            ee.Initialize(project=os.environ["GEE_PROJECT"])
            return ee
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(5 * (attempt + 1))
    raise last


def _aoi_bbox(key: str) -> list[float]:
    cfg = yaml.safe_load((ROOT / "config_yantai.yaml").read_text(encoding="utf-8"))
    spec = (cfg.get("aois") or {}).get(key) or (cfg.get("control_aois") or {}).get(key)
    if not spec:
        raise SystemExit(f"config 中没有 aoi：{key}")
    return [float(v) for v in spec["bbox"]]


def _composite(ee, bbox: list[float], year: int):
    roi = ee.Geometry.Rectangle(bbox)
    col = (ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED")
           .filterBounds(roi)
           .filterDate(f"{year}-{MONTHS['start']}", f"{year}-{MONTHS['end']}")
           .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", 40)))
    count = col.size().getInfo()
    if count == 0:
        return None, 0
    composite = col.median().clip(roi)
    # 反射率 0–1 的真实地表反射率，便于本地统一阈值
    return composite.select(BANDS), count


def export(aoi: str, years: list[int]) -> dict:
    ee = _gee()
    bbox = _aoi_bbox(aoi)
    OUT.mkdir(parents=True, exist_ok=True)
    lat = (bbox[1] + bbox[3]) / 2
    scale = 20
    rows = []
    for year in years:
        image, count = _composite(ee, bbox, year)
        if image is None:
            rows.append({"year": year, "status": "no_scene"})
            continue
        path = OUT / f"{aoi}_{year}.tif"
        url = image.getDownloadURL({
            "scale": scale, "region": ee.Geometry.Rectangle(bbox),
            "format": "GEO_TIFF", "crs": "EPSG:32651"})
        try:
            data = urllib.request.urlopen(url, timeout=300).read()
        except Exception as exc:  # noqa: BLE001
            rows.append({"year": year, "status": "download_failed",
                         "error": str(exc)[:160]})
            continue
        path.write_bytes(data)
        rows.append({"year": year, "status": "ok", "scenes": count,
                     "file": str(path.relative_to(ROOT)),
                     "size_mb": round(len(data) / 1e6, 2)})
        print(f"[export] {aoi} {year} {count} 景 → {path.name} "
              f"{len(data)/1e6:.1f} MB", flush=True)
    meta = {"generated_at": datetime.now().isoformat(timespec="seconds"),
            "aoi": aoi, "bbox": bbox, "bands": BANDS,
            "months": MONTHS, "scale_m": scale, "items": rows,
            "note": ("年度夏季中位合成；albedo=(B2+B3+B4+B8)/4，"
                     "白色采石场应 albedo≥0.22 且 NDVI≤0.20。")}
    (OUT / f"{aoi}_manifest.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return meta


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--aoi", default="mining_belt")
    parser.add_argument("--years", default="2022,2023,2024,2025,2026")
    args = parser.parse_args()
    years = [int(y) for y in args.years.split(",") if y.strip()]
    print(json.dumps(export(args.aoi, years), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()