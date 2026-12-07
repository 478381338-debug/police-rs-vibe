"""地理空间数据云（gscloud.cn）高分复核摄取与样本沉淀。

设计边界（执行方案 §4）：
- 不爬取全市连续时序；只对 GEE/CDSE 候选 Top 15–30 生成定向采购/下载清单；
- GF-1/GF-2 只接受云量 <10%、带精确拍摄日期的成对景；
- 正射 + 全色融合后重投影 EPSG:32651，输出 8-bit RGB COG（可视化）与 16-bit
  融合结果（分析）；
- 每个疑点 500 m × 500 m 切片，图角烙印传感器、分辨率、拍摄日期；
- F07（机械/采砂船）仅在 sensor_gsd_m <= 1.0 时允许填写；否则保持 null；
- 高分确认的困难负样本写入 data/yantai_samples/verified_labels.csv。

无真实 GF 影像时，`--build-queue` 仍可生成采购清单、评审批次模板和空 manifest
（status=planned），不伪造切片或因子。

用法：
  .venv_mw\\Scripts\\python.exe scripts/yantai_gscloud_ingest.py \
      --build-queue --run-id gscloud-20261201-queue --top 20

  .venv_mw\\Scripts\\python.exe scripts/yantai_gscloud_ingest.py \
      --ingest-raw D:\\gf_downloads --run-id gscloud-20261201-hr \
      --review-csv data/yantai_gscloud/<run>/hr_review.csv
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import shutil
import subprocess
import sys
import tarfile
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from mining_watch import multisource  # noqa: E402

GSCLOUD_BASE = ROOT / "data" / "yantai_gscloud"
SAMPLES_DIR = ROOT / "data" / "yantai_samples"
GEE_BASE = ROOT / "data" / "yantai_gee"
V2_CANDIDATES = ROOT / "data" / "yantai_2025_v2" / "candidates_mining_belt.geojson"

REVIEW_COLUMNS = [
    "event_id", "sensor", "sensor_gsd_m", "capture_date_before", "capture_date_after",
    "F02", "F04", "F05", "F06", "F07", "F13",
    "label", "reason_code", "reviewer", "note",
]
LABEL_VALUES = {"confirmed", "excluded", "inconclusive", ""}
STRENGTHS = (0.0, 0.33, 0.67, 1.0)
FACTOR_IDS = ("F02", "F04", "F05", "F06", "F07", "F13")


# --------------------------------------------------------------------- 元数据
def _xml_value(root: ET.Element, keywords: tuple[str, ...]) -> str | None:
    for elem in root.iter():
        tag = str(elem.tag).split("}")[-1].lower()
        if any(k in tag for k in keywords) and elem.text and elem.text.strip():
            return elem.text.strip()
    return None


def parse_gf_metadata(xml_path: Path) -> dict:
    """从 GF XML 里解析精确成像时间、传感器、太阳高度角；解析不到写 null。"""
    try:
        root = ET.parse(xml_path).getroot()
    except (OSError, ET.ParseError) as exc:
        return {"error": f"XML 解析失败：{exc}", "xml": xml_path.name}
    return {
        "xml": xml_path.name,
        "scene_id": _xml_value(root, ("productid", "sceneid", "productname")),
        "receive_time": _xml_value(root, ("receivetime", "imagingdate", "acquisitiontime")),
        "sensor": _xml_value(root, ("sensorid", "instrument", "satelliteid")),
        "solar_elevation_deg": _xml_value(root, ("solarelevation", "sunel")),
        "solar_zenith_deg": _xml_value(root, ("solarzenith", "sunzen")),
        "cloud_cover_pct": _xml_value(root, ("cloudcover", "cloudpercent")),
    }


def _capture_date(meta: dict) -> str | None:
    text = str(meta.get("receive_time") or "")
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) >= 8 and digits[:4].isdigit() and 2000 <= int(digits[:4]) <= 2100:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return None


# ------------------------------------------------------------------ 影像处理
def _gdal_cli(name: str) -> str | None:
    return shutil.which(name)


def _orthorectify(src: Path, dst: Path) -> None:
    gdalwarp = _gdal_cli("gdalwarp")
    if not gdalwarp:
        raise RuntimeError("未找到 gdalwarp；GF 原始影像 RPC 正射需要 GDAL 命令行。"
                           "可安装 GDAL，或先由外部软件完成正射后使用 --already-ortho。")
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [gdalwarp, "-rpc", "-t_srs", "EPSG:32651", "-r", "bilinear",
           "-of", "GTiff", "-overwrite", str(src), str(dst)]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"gdalwarp 失败：{result.stderr[-500:]}")


def _warp_plain(src: Path, dst: Path) -> None:
    import rasterio
    from rasterio.warp import calculate_default_transform, reproject, Resampling

    with rasterio.open(src) as ds:
        if ds.crs is None:
            raise RuntimeError(f"{src.name} 缺少 CRS")
        if str(ds.crs).upper() == "EPSG:32651":
            if src.resolve() != dst.resolve():
                shutil.copyfile(src, dst)
            return
        transform, width, height = calculate_default_transform(
            ds.crs, "EPSG:32651", ds.width, ds.height, *ds.bounds
        )
        profile = ds.profile.copy()
        profile.update(crs="EPSG:32651", transform=transform, width=width, height=height,
                       driver="GTiff")
        for key in ("photometric", "compress"):
            profile.pop(key, None)
        with rasterio.open(dst, "w", **profile) as out:
            for index in range(1, ds.count + 1):
                reproject(source=rasterio.band(ds, index), destination=rasterio.band(out, index),
                          src_transform=ds.transform, src_crs=ds.crs, src_nodata=ds.nodata,
                          dst_transform=transform, dst_crs="EPSG:32651",
                          dst_nodata=ds.nodata, resampling=Resampling.bilinear)


def _pansharpen(pan: Path, mss: Path, dst: Path) -> None:
    """优先 gdal_pansharpen；缺失时用 Brovey 兜底（仅用于可视化）。"""
    gdal_pansharpen = _gdal_cli("gdal_pansharpen.py") or _gdal_cli("gdal_pansharpen")
    if gdal_pansharpen:
        cmd = [gdal_pansharpen, "-r", "bilinear", "-of", "COG", str(pan), str(mss), str(dst)]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            return
        print(f"[gscloud] gdal_pansharpen 失败，回退 Brovey：{result.stderr[-200:]}")
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.warp import reproject

    with rasterio.open(pan) as pan_ds:
        pan_arr = pan_ds.read(1).astype("float32")
        transform, crs = pan_ds.transform, pan_ds.crs
        height, width = pan_ds.height, pan_ds.width
        nodata = pan_ds.nodata
    with rasterio.open(mss) as mss_ds:
        bands = []
        for index in range(1, min(mss_ds.count, 4) + 1):
            out = np.zeros((height, width), dtype="float32")
            reproject(source=rasterio.band(mss_ds, index), destination=out,
                      src_transform=mss_ds.transform, src_crs=mss_ds.crs,
                      src_nodata=mss_ds.nodata, dst_transform=transform, dst_crs=crs,
                      dst_nodata=np.nan, resampling=Resampling.bilinear)
            bands.append(out)
        sum_bands = np.nansum(np.stack(bands), axis=0)
        fused = []
        for band in bands:
            ratio = np.divide(band, sum_bands, out=np.zeros_like(band), where=sum_bands > 0)
            fused.append(pan_arr * ratio)
        stack = np.stack(fused)
        stack = np.nan_to_num(stack, nan=0.0)
        stack = np.clip(stack / max(float(np.nanmax(stack)), 1.0) * 65535, 0, 65535).astype("uint16")
        profile = {
            "driver": "GTiff", "height": height, "width": width, "count": stack.shape[0],
            "dtype": "uint16", "crs": crs, "transform": transform,
            "compress": "deflate", "nodata": 0,
        }
        with rasterio.open(dst, "w", **profile) as out:
            out.write(stack)


def _rgb_cog(src: Path, dst: Path, bands: tuple[int, int, int] = (3, 2, 1)) -> None:
    import rasterio
    from rasterio.enums import Resampling

    with rasterio.open(src) as ds:
        count = ds.count
        selected = [b for b in bands if b <= count] or [1]
        data = ds.read(selected).astype("float32")
        arr = np.transpose(data, (1, 2, 0))
        valid = arr[np.isfinite(arr)]
        if valid.size:
            lo, hi = np.percentile(valid, (2, 98))
        else:
            lo, hi = 0, 1
        span = max(float(hi - lo), 1e-6)
        rgb = np.clip((arr - lo) / span * 255, 0, 255).astype("uint8")
        profile = {
            "driver": "COG", "height": ds.height, "width": ds.width, "count": 3,
            "dtype": "uint8", "crs": ds.crs, "transform": ds.transform,
            "photometric": "RGB", "compress": "deflate",
        }
        dst.parent.mkdir(parents=True, exist_ok=True)
        with rasterio.open(dst, "w", **profile) as out:
            out.write(np.transpose(rgb, (2, 0, 1)))


def _crop_center(src: Path, center: list[float], size_m: float, dst: Path) -> bool:
    import rasterio
    from rasterio.windows import from_bounds

    with rasterio.open(src) as ds:
        if ds.crs is None:
            return False
        x, y = _to_crs(center[0], center[1], "EPSG:4326", str(ds.crs))
        half = size_m / 2.0
        win = from_bounds(x - half, y - half, x + half, y + half, transform=ds.transform)
        win = win.round_offsets().round_lengths()
        if win.width <= 0 or win.height <= 0:
            return False
        data = ds.read([1, 2, 3], window=win) if ds.count >= 3 else ds.read(window=win)
        arr = np.transpose(data, (1, 2, 0)).astype("float32")
        valid = arr[np.isfinite(arr)]
        lo, hi = (np.percentile(valid, (2, 98)) if valid.size else (0, 1))
        arr = np.clip((arr - lo) / max(float(hi - lo), 1e-6) * 255, 0, 255).astype("uint8")
        from PIL import Image
        img = Image.fromarray(arr if arr.shape[2] == 3 else np.repeat(arr[:, :, :1], 3, axis=2))
        img.save(dst)
        return True


def _to_crs(x: float, y: float, src: str, dst: str) -> tuple[float, float]:
    from pyproj import Transformer
    return Transformer.from_crs(src, dst, always_xy=True).transform(x, y)


def _burn(img_path: Path, lines: list[str]) -> None:
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return
    img = Image.open(img_path).convert("RGB")
    draw = ImageDraw.Draw(img)
    text = " · ".join([x for x in lines if x])
    bbox = draw.textbbox((0, 0), text)
    draw.rectangle([0, 0, bbox[2] + 8, bbox[3] + 6], fill=(0, 0, 0))
    draw.text((4, 3), text, fill=(255, 255, 255))
    img.save(img_path)


def _side_by_side(before: Path, after: Path, dst: Path) -> None:
    from PIL import Image

    a = Image.open(before).convert("RGB")
    b = Image.open(after).convert("RGB")
    height = min(a.height, b.height)
    a = a.resize((int(a.width * height / a.height), height))
    b = b.resize((int(b.width * height / b.height), height))
    canvas = Image.new("RGB", (a.width + b.width, height), (0, 0, 0))
    canvas.paste(a, (0, 0))
    canvas.paste(b, (a.width, 0))
    canvas.save(dst)


def _estimate_shift(hr_rgb: Path, reference: Path) -> float | None:
    """把高分 RGB 降采样到参考影像网格，用相位相关估算配准偏移（像素）。"""
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.warp import reproject

    try:
        with rasterio.open(reference) as ref:
            target_shape = (ref.height, ref.width)
            ref_arr = ref.read(1).astype("float32")
            ref_transform, ref_crs = ref.transform, ref.crs
    except Exception:
        return None
    with rasterio.open(hr_rgb) as hr:
        gray = np.zeros(target_shape, dtype="float32")
        reproject(source=rasterio.band(hr, 1), destination=gray,
                  src_transform=hr.transform, src_crs=hr.crs,
                  dst_transform=ref_transform, dst_crs=ref_crs,
                  dst_nodata=np.nan, resampling=Resampling.bilinear)
    a = np.nan_to_num(ref_arr - np.nanmean(ref_arr))
    b = np.nan_to_num(gray - np.nanmean(gray))
    if a.std() < 1e-6 or b.std() < 1e-6:
        return None
    # 方案 §3.9：优先稳定区 ORB/AKAZE + RANSAC 亚像素配准；失败再退回 FFT。
    try:
        from mining_watch.highres_processors import orb_registration_error

        report = orb_registration_error(ref_arr, gray)
        if (report.get("error_px") is not None
                and report.get("inliers", 0) >= 8):
            return float(report["error_px"])
    except Exception:
        pass
    cross = np.fft.fft2(a) * np.conj(np.fft.fft2(b))
    corr = np.abs(np.fft.ifft2(cross / (np.abs(cross) + 1e-9)))
    peak = np.unravel_index(np.argmax(corr), corr.shape)
    dy = peak[0] if peak[0] <= corr.shape[0] // 2 else peak[0] - corr.shape[0]
    dx = peak[1] if peak[1] <= corr.shape[1] // 2 else peak[1] - corr.shape[1]
    return round(math.hypot(dx, dy), 2)


# ---------------------------------------------------------------- 采购与模板
def _load_candidates(path: Path | None = None) -> tuple[list[dict], str]:
    if path:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("features") or [], str(path)
    latest = multisource.latest_run(GEE_BASE)
    if latest:
        data = multisource.read_json(latest / "candidates_land.geojson", {})
        if data.get("features"):
            return data["features"], str(latest / "candidates_land.geojson")
    if V2_CANDIDATES.exists():
        data = json.loads(V2_CANDIDATES.read_text(encoding="utf-8"))
        return data.get("features") or [], str(V2_CANDIDATES)
    return [], "none"


def _looks_lonlat(value: Any) -> bool:
    try:
        x, y = float(value[0]), float(value[1])
    except (TypeError, ValueError, IndexError):
        return False
    return abs(x) <= 180 and abs(y) <= 90


def _feature_center(feature: dict) -> list[float] | None:
    """兼容 WGS84 与 EPSG:32651 候选；优先用显式 centroid_lonlat。"""
    props = feature.get("properties") or {}
    for key in ("center_lonlat", "centroid_lonlat"):
        value = props.get(key)
        if value and _looks_lonlat(value):
            return [round(float(value[0]), 6), round(float(value[1]), 6)]
    geometry = feature.get("geometry")
    if not geometry:
        return None
    first = geometry.get("coordinates")
    while isinstance(first, (list, tuple)) and first and isinstance(first[0], (list, tuple)):
        first = first[0]
    projected = isinstance(first, (list, tuple)) and len(first) >= 2 and abs(float(first[0])) > 180
    if projected:
        wgs = multisource.transform_geometry(geometry, "EPSG:32651", "EPSG:4326")
        return multisource.center_lonlat(wgs)
    return multisource.center_lonlat(geometry)


def _feature_area_m2(feature: dict) -> float | None:
    props = feature.get("properties") or {}
    try:
        area_ha = float(props.get("area_ha"))
        if area_ha > 0:
            return round(area_ha * 10000, 2)
    except (TypeError, ValueError):
        pass
    geometry = feature.get("geometry")
    if not geometry:
        return None
    first = geometry.get("coordinates")
    while isinstance(first, (list, tuple)) and first and isinstance(first[0], (list, tuple)):
        first = first[0]
    projected = isinstance(first, (list, tuple)) and len(first) >= 2 and abs(float(first[0])) > 180
    if projected:
        try:
            from shapely.geometry import shape
            return round(float(shape(geometry).area), 2)
        except Exception:
            return None
    return multisource.area_m2_utm32651(geometry)


def _score(feature: dict) -> float:
    props = feature.get("properties") or {}
    for key in ("evidence_score", "rule_score", "max_cusum"):
        try:
            value = float(props.get(key))
        except (TypeError, ValueError):
            continue
        return value
    try:
        return float(props.get("area_ha") or 0) * 10
    except (TypeError, ValueError):
        return 0.0


def _queue_items(features: list[dict], top: int,
                 review_target_date: str | None = None) -> list[dict]:
    ranked = sorted(features, key=_score, reverse=True)[:max(1, top)]
    target = review_target_date or (date.today() - timedelta(days=180)).isoformat()
    items = []
    for index, feature in enumerate(ranked, start=1):
        props = feature.get("properties") or {}
        area = _feature_area_m2(feature)
        center = _feature_center(feature)
        event_id = str(props.get("id") or props.get("event_id") or f"GFQ-{index:04d}")
        items.append({
            "event_id": event_id,
            "rank": index,
            "center_lonlat": center,
            "area_ha": props.get("area_ha") or (round(area / 10000, 4) if area else None),
            "area_m2_utm32651": area,
            "evidence_score": props.get("evidence_score"),
            "evidence_tier": props.get("evidence_tier"),
            "rule_score": props.get("rule_score"),
            "observed_at": props.get("observed_at") or props.get("last_alarm"),
            "review_target_date": target,
            "reason": props.get("layer_reason") or props.get("layer") or "候选排序靠前",
            "requests": [
                {"sensor": "GF-2 PMS", "resolution_m": 0.8, "products": ["before", "after"],
                 "cloud_cover_max_pct": 10, "status": "待申请/待下载"},
                {"sensor": "GF-1 PMS", "resolution_m": 2.0, "products": ["before", "after"],
                 "cloud_cover_max_pct": 10, "status": "备选"},
                {"sensor": "Landsat 5/7/8", "resolution_m": 30,
                 "products": ["2000-2020 每 3–5 年 1 景无云夏秋景"],
                 "purpose": "F13 历史老坑溯源", "status": "待检索"},
            ],
        })
    return items


def _write_review_template(path: Path, items: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=REVIEW_COLUMNS)
        writer.writeheader()
        for item in items:
            writer.writerow({
                "event_id": item["event_id"],
                "sensor": "",
                "sensor_gsd_m": "",
                "capture_date_before": "",
                "capture_date_after": "",
                "F02": "", "F04": "", "F05": "", "F06": "", "F07": "", "F13": "",
                "label": "",
                "reason_code": "",
                "reviewer": "",
                "note": "",
            })


LABEL_FIELDS = [
    "event_id", "sensor", "sensor_gsd_m", "capture_date", "label", "stratum",
    "reason_code", "reviewer", "note", "truth_source",
    "geomorph_history", "window_change", "compliance_status",
]


def _write_label_header(path: Path) -> None:
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(LABEL_FIELDS)


def _parse_strength(value: Any) -> float | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    for allowed in STRENGTHS:
        if abs(number - allowed) < 1e-9:
            return allowed
    return None


def apply_review(csv_path: Path, out_dir: Path) -> dict:
    """读取人工目视判读表，生成 hr_factors.json 与 verified_labels.csv。"""
    warnings: list[str] = []
    items: dict[str, dict] = {}
    labels: list[dict] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            event_id = (row.get("event_id") or "").strip()
            if not event_id:
                continue
            sensor = (row.get("sensor") or "").strip()
            try:
                gsd = float(row.get("sensor_gsd_m")) if row.get("sensor_gsd_m") else None
            except (TypeError, ValueError):
                gsd = None
            capture = (row.get("capture_date_after") or row.get("capture_date_before") or "").strip()
            reviewer = (row.get("reviewer") or "").strip()
            factors = []
            for fid in FACTOR_IDS:
                strength = _parse_strength(row.get(fid))
                if strength is None:
                    continue
                if fid == "F07" and (gsd is None or gsd > 1.0):
                    warnings.append(f"{event_id}: F07 需 sensor_gsd_m<=1.0，已跳过（当前 {gsd}）")
                    continue
                factors.append({
                    "id": fid,
                    "strength": strength,
                    "observed_at": capture or None,
                    "source": f"{sensor or '高分影像'}（{gsd if gsd is not None else '?'} m）",
                    "sensor_gsd_m": gsd,
                    "note": (row.get("note") or "").strip() or None,
                })
            if factors:
                items[event_id] = {
                    "sensor": sensor,
                    "sensor_gsd_m": gsd,
                    "capture_date": capture or None,
                    "reviewer": reviewer or None,
                    "factors": factors,
                    "quality": [],
                    "source": "地理空间数据云高分目视复核",
                }
            label = (row.get("label") or "").strip()
            if label not in LABEL_VALUES:
                warnings.append(f"{event_id}: label={label!r} 非法，已跳过样本行")
            elif label and reviewer and capture:
                labels.append({
                    "event_id": event_id,
                    "sensor": sensor,
                    "sensor_gsd_m": gsd,
                    "capture_date": capture,
                    "label": label,
                    "stratum": (row.get("stratum") or "highres_review").strip(),
                    "reason_code": (row.get("reason_code") or "").strip(),
                    "reviewer": reviewer,
                    "note": (row.get("note") or "").strip(),
                    "truth_source": "高分目视复核（非现场核查）",
                    "geomorph_history": "present" if label == "positive" else "absent",
                    "window_change": "change" if label == "positive" else "no_change",
                    "compliance_status": (row.get("compliance_status") or "unknown").strip(),
                })
            elif label:
                warnings.append(f"{event_id}: 样本缺 reviewer/capture_date，未写入 verified_labels")
    multisource.write_json(out_dir / "hr_factors.json", {
        "status": "reviewed" if items else "awaiting_review",
        "items": items,
        "warnings": warnings,
        "note": "F02/F04/F05/F06/F07/F13 仅来自高分目视复核；F07 需 <=1.0 m。",
        "generated_at": multisource.now_iso(),
    })
    labels_path = SAMPLES_DIR / "verified_labels.csv"
    _write_label_header(labels_path)
    if labels:
        with labels_path.open("a", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=LABEL_FIELDS, extrasaction="ignore")
            for row in labels:
                writer.writerow(row)
    return {"items": len(items), "labels": len(labels), "warnings": warnings}


# ------------------------------------------------------------------ 场景摄取
def _find_scenes(raw: Path) -> list[dict]:
    scenes = []
    for directory in sorted(p for p in raw.iterdir() if p.is_dir()):
        files = list(directory.glob("*.tif")) + list(directory.glob("*.tiff"))
        if not files:
            continue
        pan = next((f for f in files if "PAN" in f.name.upper()), None)
        mss = next((f for f in files if "MSS" in f.name.upper() or "PMS" in f.name.upper()), None)
        xmls = list(directory.glob("*.xml"))
        meta = parse_gf_metadata(xmls[0]) if xmls else {}
        meta["capture_date"] = _capture_date(meta)
        scenes.append({"dir": directory, "pan": pan, "mss": mss, "meta": meta})
    return scenes


def ingest_raw(raw: Path, out_dir: Path, *, already_ortho: bool,
               queue_path: Path | None, review_csv: Path | None,
               registration_reference: Path | None) -> dict:
    warnings: list[str] = []
    scenes = _find_scenes(raw)
    prepared = []
    for scene in scenes:
        pan, mss = scene["pan"], scene["mss"]
        if not pan and not mss:
            continue
        stem = scene["dir"].name
        pan_utm = out_dir / "ortho" / f"{stem}_PAN_utm32651.tif"
        mss_utm = out_dir / "ortho" / f"{stem}_MSS_utm32651.tif"
        try:
            if already_ortho:
                if pan:
                    _warp_plain(pan, pan_utm)
                if mss:
                    _warp_plain(mss, mss_utm)
            else:
                if pan:
                    _orthorectify(pan, pan_utm)
                if mss:
                    _orthorectify(mss, mss_utm)
        except RuntimeError as exc:
            warnings.append(f"{stem}: {exc}")
            continue
        fused = None
        if pan_utm.exists() and mss_utm.exists():
            fused = out_dir / "fused" / f"{stem}_pansharp_utm32651.tif"
            fused.parent.mkdir(parents=True, exist_ok=True)
            try:
                _pansharpen(pan_utm, mss_utm, fused)
            except Exception as exc:
                warnings.append(f"{stem}: 全色融合失败：{exc}")
                fused = None
        rgb = None
        if fused and fused.exists():
            rgb = out_dir / "rgb" / f"{stem}_rgb.tif"
            _rgb_cog(fused, rgb)
        scene["prepared"] = {"pan": pan_utm, "mss": mss_utm, "fused": fused, "rgb": rgb}
        prepared.append(scene)

    queue = []
    if queue_path and queue_path.exists():
        queue = json.loads(queue_path.read_text(encoding="utf-8")).get("items") or []
    patches = {}
    for item in queue:
        center = item.get("center_lonlat")
        if not center:
            continue
        before = _pick_scene(prepared, item, "before")
        after = _pick_scene(prepared, item, "after")
        event_dir = out_dir / "patches" / item["event_id"]
        event_dir.mkdir(parents=True, exist_ok=True)
        made = {}
        for role, scene in (("before", before), ("after", after)):
            if not scene or not scene.get("prepared", {}).get("rgb"):
                continue
            dst = event_dir / f"{role}_hr.png"
            if _crop_center(scene["prepared"]["rgb"], center, 500, dst):
                sensor = scene["meta"].get("sensor") or "GF"
                _burn(dst, [sensor, f"{_gsd(scene):.1f} m", scene["meta"].get("capture_date") or "日期未知"])
                made[role] = {
                    "path": str(dst),
                    "sensor": sensor,
                    "capture_date": scene["meta"].get("capture_date"),
                    "gsd_m": _gsd(scene),
                    "registration_error_px": None,
                }
        if "before" in made and "after" in made:
            side = event_dir / "side_by_side.png"
            _side_by_side(Path(made["before"]["path"]), Path(made["after"]["path"]), side)
            made["side_by_side"] = {"path": str(side)}
        if made and registration_reference:
            shift = _estimate_shift(Path(next(iter(made.values()))["path"]), registration_reference)
            if shift is not None:
                for value in made.values():
                    value["registration_error_px"] = shift
                if shift > 1.0:
                    warnings.append(f"{item['event_id']}: 配准误差 {shift} px > 1.0，标记 Q01")
                    item.setdefault("quality", []).append({
                        "id": "Q01", "strength": 1.0,
                        "note": f"高分与参考影像配准误差 {shift} px > 1.0",
                    })
        if made:
            multisource.write_json(event_dir / "meta.json", {
                "event_id": item["event_id"],
                "center_lonlat": center,
                "patches": made,
                "caveat": "切片仅用于人工目视复核；图角日期/传感器/分辨率必须保留。",
            })
            patches[item["event_id"]] = made

    review = None
    if review_csv and review_csv.exists():
        review = apply_review(review_csv, out_dir)
    else:
        multisource.write_json(out_dir / "hr_factors.json", {
            "status": "awaiting_review", "items": {},
            "note": "高分切片已生成但尚未人工判读；模板见 hr_review_template.csv。",
            "generated_at": multisource.now_iso(),
        })
        _write_label_header(SAMPLES_DIR / "verified_labels.csv")
    return {"scenes": len(prepared), "patches": len(patches),
            "warnings": warnings, "review": review or {}}


def _gsd(scene: dict) -> float | None:
    name = str((scene.get("pan") or scene.get("mss") or "")).upper()
    if "GF2" in name or "GF-2" in name:
        return 0.8
    if "GF1" in name or "GF-1" in name:
        return 2.0
    return None


def _pick_scene(scenes: list[dict], item: dict, role: str) -> dict | None:
    candidates = [s for s in scenes if s.get("prepared", {}).get("rgb")]
    if not candidates:
        return None
    target = str(item.get("review_target_date")
                 or item.get("observed_at") or "")
    if role == "before":
        earlier = [s for s in candidates if str(s["meta"].get("capture_date") or "") < target]
        return max(earlier, key=lambda s: str(s["meta"].get("capture_date") or ""), default=None)
    later = [s for s in candidates if str(s["meta"].get("capture_date") or "") >= target]
    return min(later, key=lambda s: str(s["meta"].get("capture_date") or ""), default=None)


# --------------------------------------------------------------------- 主流程
def _manifest(run_id: str, status: str, as_of: str, *, counts: dict,
              warnings: list[str], queue_path: Path | None, review_counts: dict) -> dict:
    return {
        "run_id": run_id,
        "platform": "gscloud",
        "status": status,
        "as_of": as_of,
        "crs": {"display": "EPSG:4326", "analysis": "EPSG:32651"},
        "scale_offset": {
            "optical": "GF 原始 DN 保留 16-bit；可视化为 2–98% 拉伸 8-bit",
            "note": "高分不套用 Sentinel-2 BOA_ADD_OFFSET",
        },
        "queue": str(queue_path) if queue_path else None,
        "counts": counts,
        "review_counts": review_counts,
        "limitations": [
            "高分影像受存档与公益申请限制，不承诺全市连续时序。",
            "F07 仅在 sensor_gsd_m <= 1.0 时有效；否则为 null。",
            "目视复核不是现场核查；labels 区分‘高分目视复核’与‘现场核查’。",
            "历史 Landsat 只用于 F13 老坑溯源，不替代无人机 DSM 算土方量。",
            "切片图角必须保留传感器、分辨率与拍摄日期，禁止无日期底图入证据链。",
        ],
        "warnings": warnings,
        "generated_at": multisource.now_iso(),
    }


# ------------------------------------------------------------------ Watch 模式
ARCHIVE_SUFFIXES = (".zip", ".tar", ".tar.gz", ".tgz")
WATCH_STATE = ".watch_state.json"


def _safe_extract(archive: Path, dest: Path) -> None:
    """解压 zip/tar，拒绝路径穿越。"""
    dest.mkdir(parents=True, exist_ok=True)
    if archive.suffix.lower() == ".zip":
        with zipfile.ZipFile(archive) as zf:
            for member in zf.infolist():
                target = (dest / member.filename).resolve()
                if not str(target).startswith(str(dest.resolve())):
                    raise RuntimeError(f"压缩包包含越界路径：{member.filename}")
            zf.extractall(dest)
        return
    with tarfile.open(archive) as tf:
        for member in tf.getmembers():
            target = (dest / member.name).resolve()
            if not str(target).startswith(str(dest.resolve())):
                raise RuntimeError(f"压缩包包含越界路径：{member.name}")
        tf.extractall(dest)


def _scene_root(path: Path) -> Path:
    """GF 压缩包常多一层目录；找到直接包含 tif 的那一层。"""
    if any(path.glob("*.tif")) or any(path.glob("*.tiff")):
        return path
    children = [p for p in path.iterdir() if p.is_dir()]
    if len(children) == 1:
        return _scene_root(children[0])
    return path


def _latest_queue() -> Path | None:
    candidates = sorted(GSCLOUD_BASE.glob("*/procurement_plan.json"),
                        key=lambda p: p.stat().st_mtime, reverse=True)
    for path in candidates:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if payload.get("items"):
            return path
    return None


def _watch_key(path: Path) -> str:
    stat = path.stat()
    return f"{path.name}:{stat.st_size}:{int(stat.st_mtime)}"


def watch_once(watch_dir: Path, *, queue_source: Path | None = None,
               already_ortho: bool = False, as_of: str | None = None,
               review_csv: Path | None = None,
               registration_reference: Path | None = None) -> dict:
    """扫描监听目录一次：新压缩包/目录 → 解压 → 正射融合切片 → manifest。

    已处理对象移入 `processed/`；状态写入 `.watch_state.json`，重复运行不重做。
    """
    if not watch_dir.is_dir():
        raise SystemExit(f"监听目录不存在：{watch_dir}")
    processed = watch_dir / "processed"
    extracted = watch_dir / "extracted"
    processed.mkdir(exist_ok=True)
    extracted.mkdir(exist_ok=True)
    state_path = watch_dir / WATCH_STATE
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}

    entries = []
    for path in sorted(watch_dir.iterdir()):
        if path.name in ("processed", "extracted") or path.name.startswith("."):
            continue
        if path.is_file() and path.name.lower().endswith(ARCHIVE_SUFFIXES):
            entries.append(path)
        elif path.is_dir() and any(path.rglob("*.tif")):
            entries.append(path)
    summary = {"checked": len(entries), "processed": [], "failed": [],
               "skipped": 0, "watch_dir": str(watch_dir)}
    for entry in entries:
        key = _watch_key(entry)
        if state.get(key):
            summary["skipped"] += 1
            continue
        stamp = datetime.now().astimezone()
        run_id = f"gscloud-watch-{stamp:%Y%m%d-%H%M%S}"
        directory = GSCLOUD_BASE / run_id
        directory.mkdir(parents=True, exist_ok=True)
        warnings: list[str] = []
        try:
            if entry.is_file():
                dest = extracted / f"{entry.stem}-{stamp:%H%M%S%f}"
                _safe_extract(entry, dest)
                raw = _scene_root(dest)
            else:
                raw = entry
            queue_path = None
            source = queue_source or _latest_queue()
            if source and Path(source).exists():
                queue_path = directory / "procurement_plan.json"
                shutil.copy2(source, queue_path)
            result = ingest_raw(
                raw, directory, already_ortho=already_ortho,
                queue_path=queue_path if queue_path and queue_path.exists() else None,
                review_csv=review_csv,
                registration_reference=registration_reference,
            )
            warnings.extend(result["warnings"])
            review_counts = result.get("review") or {}
            if review_counts.get("items"):
                status = "accepted"
            elif result["patches"]:
                status = "planned"
            else:
                status = "planned"
            manifest = _manifest(run_id, status, as_of or date.today().isoformat(),
                                 counts={"scenes": result["scenes"],
                                         "patches": result["patches"]},
                                 warnings=warnings,
                                 queue_path=queue_path, review_counts=review_counts)
            multisource.write_json(directory / "manifest.json", manifest)
            multisource.register_run(GSCLOUD_BASE, {
                "run_id": run_id, "platform": "gscloud", "status": status,
                "as_of": as_of or date.today().isoformat(),
                "counts": manifest["counts"], "directory": str(directory),
                "note": f"watch ingest: {entry.name}",
            })
            shutil.move(str(entry), str(processed / f"{run_id}-{entry.name}"))
            state[key] = {"run_id": run_id, "status": status,
                          "processed_at": stamp.isoformat(timespec="seconds")}
            summary["processed"].append({"name": entry.name, "run_id": run_id,
                                         "scenes": result["scenes"],
                                         "patches": result["patches"],
                                         "status": status, "warnings": warnings})
        except Exception as exc:  # noqa: BLE001
            state[key] = {"status": "failed", "error": str(exc)[:500],
                          "at": stamp.isoformat(timespec="seconds")}
            summary["failed"].append({"name": entry.name, "error": str(exc)[:500]})
        finally:
            multisource.write_json(state_path, state)
    return summary


def watch_loop(watch_dir: Path, *, interval: int = 60, **kwargs) -> int:
    print(f"监听 {watch_dir}，每 {interval}s 扫描一次；Ctrl+C 退出")
    while True:
        result = watch_once(watch_dir, **kwargs)
        for item in result["processed"]:
            print(f"  [ok] {item['name']} → {item['run_id']} "
                  f"scenes={item['scenes']} patches={item['patches']}")
        for item in result["failed"]:
            print(f"  [fail] {item['name']}：{item['error']}", file=sys.stderr)
        time.sleep(max(5, int(interval)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="地理空间数据云高分复核与样本摄取")
    parser.add_argument("--run-id", default=f"gscloud-{date.today():%Y%m%d}-queue")
    parser.add_argument("--as-of", default=date.today().isoformat())
    parser.add_argument("--build-queue", action="store_true")
    parser.add_argument("--candidates", type=Path)
    parser.add_argument("--top", type=int, default=20)
    parser.add_argument("--review-target-date",
                        help="before/after 分界日 YYYY-MM-DD；缺省今天减 180 天")
    parser.add_argument("--ingest-raw", type=Path)
    parser.add_argument("--already-ortho", action="store_true")
    parser.add_argument("--review-csv", type=Path)
    parser.add_argument("--registration-reference", type=Path)
    parser.add_argument("--watch", type=Path,
                        help="监听目录（如 data/inbox/gscloud）；新压缩包自动解压摄取")
    parser.add_argument("--watch-once", action="store_true",
                        help="只扫描一次后退出（定时任务用）")
    parser.add_argument("--watch-interval", type=int, default=60,
                        help="常驻监听扫描间隔秒数")
    parser.add_argument("--watch-queue", type=Path,
                        help="指定采购清单；留空自动取最新非空 procurement_plan.json")
    args = parser.parse_args(argv)

    if args.watch:
        kwargs = {
            "queue_source": args.watch_queue,
            "already_ortho": args.already_ortho,
            "as_of": args.as_of,
            "review_csv": args.review_csv,
            "registration_reference": args.registration_reference,
        }
        if args.watch_once:
            result = watch_once(args.watch, **kwargs)
            print(json.dumps(result, ensure_ascii=False, indent=1))
            return 0 if not result["failed"] else 1
        return watch_loop(args.watch, interval=args.watch_interval, **kwargs)

    if not multisource.run_id_ok(args.run_id):
        print(f"非法 run_id：{args.run_id}", file=sys.stderr)
        return 2
    if not (args.build_queue or args.ingest_raw):
        parser.error("至少指定 --build-queue、--ingest-raw 或 --watch")

    directory = GSCLOUD_BASE / args.run_id
    directory.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    status = "planned"
    counts: dict[str, Any] = {}
    review_counts: dict = {}
    queue_path = directory / "procurement_plan.json"

    if args.build_queue:
        features, source = _load_candidates(args.candidates)
        if not features:
            print("没有可用候选；先运行 GEE 导出/导入，或指定 --candidates", file=sys.stderr)
            return 2
        items = _queue_items(features, args.top, args.review_target_date)
        multisource.write_json(queue_path, {
            "run_id": args.run_id,
            "generated_at": multisource.now_iso(),
            "source": source,
            "top": len(items),
            "items": items,
            "note": "定向采购/下载清单；云量<10%；before/after 成对；拍摄日期必须精确。",
        })
        _write_review_template(directory / "hr_review_template.csv", items)
        _write_label_header(SAMPLES_DIR / "verified_labels.csv")
        counts["queue"] = len(items)
        print(f"采购清单 {len(items)} 项 → {queue_path}")

    if args.ingest_raw:
        if not args.ingest_raw.is_dir():
            print(f"原始高分目录不存在：{args.ingest_raw}", file=sys.stderr)
            return 2
        result = ingest_raw(
            args.ingest_raw, directory,
            already_ortho=args.already_ortho,
            queue_path=queue_path if queue_path.exists() else None,
            review_csv=args.review_csv,
            registration_reference=args.registration_reference,
        )
        warnings.extend(result["warnings"])
        counts.update({"scenes": result["scenes"], "patches": result["patches"]})
        review_counts = result.get("review") or {}
        if review_counts.get("items"):
            status = "accepted"
        elif result["patches"]:
            status = "planned"
        print(f"摄取 {result['scenes']} 景，切片 {result['patches']} 个；"
              f"复核因子 {review_counts.get('items', 0)} 个，样本 {review_counts.get('labels', 0)} 条")

    if not queue_path.exists():
        multisource.write_json(queue_path, {
            "run_id": args.run_id, "items": [],
            "note": "本次运行未生成采购清单。",
        })
    manifest = _manifest(args.run_id, status, args.as_of, counts=counts,
                         warnings=warnings, queue_path=queue_path if queue_path.exists() else None,
                         review_counts=review_counts)
    errors = multisource.validate_manifest(manifest, platform="gscloud")
    if errors:
        manifest["status"] = "failed"
        manifest["manifest_errors"] = errors
    multisource.write_json(directory / "manifest.json", manifest)
    multisource.register_run(GSCLOUD_BASE, {
        "run_id": args.run_id, "platform": "gscloud", "status": manifest["status"],
        "as_of": args.as_of, "counts": counts, "directory": str(directory),
    })
    print(f"写入 {directory} status={manifest['status']}")
    if warnings:
        print(f"  {len(warnings)} 条警告（见 manifest.warnings）")
    return 0 if manifest["status"] != "failed" else 1


def main_with_args(argv: list[str]) -> int:
    return main(argv)


if __name__ == "__main__":
    raise SystemExit(main())