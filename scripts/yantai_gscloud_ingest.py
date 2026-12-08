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

from mining_watch import highres_labels, highres_processors as hp, highres_state  # noqa: E402
from mining_watch import multisource  # noqa: E402

GSCLOUD_BASE = ROOT / "data" / "yantai_gscloud"
SAMPLES_DIR = ROOT / "data" / "yantai_samples"
GEE_BASE = ROOT / "data" / "yantai_gee"
RIVER_BASE = ROOT / "data" / "yantai_river"
V2_CANDIDATES = ROOT / "data" / "yantai_2025_v2" / "candidates_mining_belt.geojson"

PATCH_SIZE_M = 500
F07_MAX_GSD_M = 1.0
SENSOR_GSD = {
    "GF2": 0.8, "GF-2": 0.8, "GF1": 2.0, "GF-1": 2.0,
    "GF1B": 2.0, "GF-1B": 2.0, "GF1C": 2.0, "GF-1C": 2.0,
    "GF1D": 2.0, "GF-1D": 2.0, "GF6": 2.0, "GF-6": 2.0,
    "GF7": 0.65, "GF-7": 0.65, "ZY3": 2.1, "ZY-3": 2.1,
    "JL1": 0.75, "JL-1": 0.75, "BJ2": 0.8, "BJ-2": 0.8,
    "BJ3": 0.8, "BJ-3": 0.8,
}
RIVER_TARGET_FILES = ("candidates_sand.geojson", "candidates_encroach.geojson",
                      "candidates_water_anomaly.geojson")

REVIEW_COLUMNS = [
    "event_id", "sensor", "sensor_gsd_m", "capture_date_before",
    "capture_date_after", "F02", "F04", "F05", "F06", "F07", "F13",
    "label", "reason_code", "reviewer", "note", "domain",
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
        "image_gsd": _xml_value(root, ("imagegsd", "spatialresolution",
                                       "groundsampledistance", "resolution")),
        "solar_elevation_deg": _xml_value(root, ("solarelevation", "sunel")),
        "solar_zenith_deg": _xml_value(root, ("solarzenith", "sunzen")),
        "cloud_cover_pct": _xml_value(root, ("cloudcover", "cloudpercent")),
    }


def _float_or_none(value: Any) -> float | None:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _capture_date(meta: dict) -> str | None:
    text = str(meta.get("receive_time") or "")
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) >= 8 and digits[:4].isdigit() and 2000 <= int(digits[:4]) <= 2100:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return None


# ------------------------------------------------------------------ 影像处理
def _gdal_cli(name: str) -> str | None:
    return shutil.which(name)


def _dem_path() -> Path | None:
    """可选本地 DEM，提高丘陵矿区 RPC 正射几何精度。"""
    base = ROOT / "data" / "yantai_layers" / "L5_terrain_dem"
    if not base.is_dir():
        return None
    candidates = sorted(base.glob("*/dem_slope_tpi_utm32651.tif"),
                        key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0] if candidates else None


def _needs_rpc_ortho(path: Path) -> bool:
    """判断输入栅格是否需要应用 RPC 正射。"""
    import rasterio

    with rasterio.open(path) as ds:
        crs = ds.crs
        has_rpcs = bool(getattr(ds, "rpcs", None))
    if crs is None:
        return True
    if str(crs).upper() == "EPSG:32651":
        return False
    return has_rpcs and "GEOGCS" in str(crs).upper()


def _orthorectify(src: Path, dst: Path, *, dem: Path | None = None) -> None:
    gdalwarp = _gdal_cli("gdalwarp")
    if not gdalwarp:
        raise RuntimeError("未找到 gdalwarp；GF 原始影像 RPC 正射需要 GDAL 命令行。"
                           "可安装 GDAL，或先由外部软件完成正射后使用 --already-ortho。")
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [gdalwarp, "-rpc", "-t_srs", "EPSG:32651", "-r", "bilinear",
           "-of", "GTiff", "-overwrite"]
    if dem is not None and dem.is_file():
        cmd += ["-to", f"RPC_DEM={dem}"]
    cmd += [str(src), str(dst)]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"gdalwarp 失败：{result.stderr[-500:]}")


def _warp_plain(src: Path, dst: Path) -> None:
    import rasterio
    from rasterio.warp import calculate_default_transform, reproject, Resampling

    dst.parent.mkdir(parents=True, exist_ok=True)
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


def _pansharpen(pan: Path, mss: Path, dst: Path) -> str:
    """全色融合：gdal_pansharpen → HPF → Brovey 兜底；返回 fusion_method。"""
    gdal_pansharpen = _gdal_cli("gdal_pansharpen.py") or _gdal_cli("gdal_pansharpen")
    if gdal_pansharpen:
        cmd = [gdal_pansharpen, "-r", "bilinear", "-of", "COG", str(pan), str(mss), str(dst)]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            return "gdal_pansharpen"
        print(f"[gscloud] gdal_pansharpen 失败，改用 HPF：{result.stderr[-200:]}")
    try:
        _pansharpen_hpf(pan, mss, dst)
        return "hpf"
    except Exception as exc:  # noqa: BLE001 - HPF 失败才允许 Brovey 兜底
        print(f"[gscloud] HPF 融合失败，回退 Brovey（仅可视化）：{exc}")
    _pansharpen_brovey(pan, mss, dst)
    return "brovey_fallback_visual_only"


def _pansharpen_hpf(pan: Path, mss: Path, dst: Path) -> None:
    """按分块滑窗调用 hpf_pansharpen，保留 16-bit 分析栈，避免整景内存爆掉。"""
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.warp import reproject
    from rasterio.windows import Window

    with rasterio.open(pan) as pan_ds:
        transform, crs = pan_ds.transform, pan_ds.crs
        height, width = pan_ds.height, pan_ds.width
        with rasterio.open(mss) as mss_ds:
            band_count = min(mss_ds.count, 4)
            profile = {
                "driver": "GTiff", "height": height, "width": width,
                "count": band_count, "dtype": "uint16", "crs": crs,
                "transform": transform, "compress": "deflate", "nodata": 0,
            }
            dst.parent.mkdir(parents=True, exist_ok=True)
            with rasterio.open(dst, "w", **profile) as out:
                block = 1024
                for row in range(0, height, block):
                    for col in range(0, width, block):
                        win = Window(col, row, min(block, width - col),
                                     min(block, height - row))
                        pan_arr = pan_ds.read(1, window=win).astype("float64")
                        ms_bands = []
                        for index in range(1, band_count + 1):
                            arr = np.zeros(pan_arr.shape, dtype="float64")
                            reproject(
                                source=rasterio.band(mss_ds, index),
                                destination=arr,
                                src_transform=mss_ds.transform,
                                src_crs=mss_ds.crs, src_nodata=mss_ds.nodata,
                                dst_transform=rasterio.windows.transform(
                                    win, transform),
                                dst_crs=crs, dst_nodata=np.nan,
                                resampling=Resampling.bilinear)
                            ms_bands.append(arr)
                        ms = np.stack(ms_bands).astype("float64")
                        norm = _percentile_norm(np.concatenate([
                            pan_arr.ravel(), ms.ravel()]))
                        pan_n = norm(pan_arr)
                        ms_n = norm(ms)
                        fused = hp.hpf_pansharpen(pan_n, ms_n, sigma=2.0)
                        fused = np.clip(fused * 65535, 0, 65535).astype("uint16")
                        out.write(np.nan_to_num(fused, nan=0.0), window=win)


def _percentile_norm(values: np.ndarray):
    finite = values[np.isfinite(values)]
    lo, hi = (np.percentile(finite, (2, 98)) if finite.size else (0.0, 1.0))
    span = max(float(hi - lo), 1e-6)
    return lambda arr: np.clip((np.nan_to_num(arr, nan=lo) - lo) / span, 0.0, 1.0)


def _pansharpen_brovey(pan: Path, mss: Path, dst: Path) -> None:
    """Brovey 仅作极端兜底；光谱畸变，标记 brovey_fallback_visual_only。"""
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.warp import reproject

    with rasterio.open(pan) as pan_ds:
        pan_arr = pan_ds.read(1).astype("float32")
        transform, crs = pan_ds.transform, pan_ds.crs
        height, width = pan_ds.height, pan_ds.width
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
        if data.size == 0 or 0 in data.shape[1:]:
            return False
        arr = np.transpose(data, (1, 2, 0)).astype("float32")
        valid = arr[np.isfinite(arr)]
        lo, hi = (np.percentile(valid, (2, 98)) if valid.size else (0, 1))
        arr = np.clip((arr - lo) / max(float(hi - lo), 1e-6) * 255, 0, 255).astype("uint8")
        from PIL import Image
        img = Image.fromarray(arr if arr.shape[2] == 3 else np.repeat(arr[:, :, :1], 3, axis=2))
        img.save(dst)
        return True


def _crop_center_tif(src: Path, center: list[float], size_m: float,
                     dst: Path) -> bool:
    """裁剪带 CRS 的 16-bit GeoTIFF 分析切片（配准与预标注用）。"""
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
        data = ds.read(window=win)
        if data.size == 0 or 0 in data.shape[1:]:
            return False
        profile = ds.profile.copy()
        profile.update(height=data.shape[1], width=data.shape[2],
                       transform=ds.window_transform(win), driver="GTiff",
                       compress="deflate")
        for key in ("photometric", "interleave", "blockxsize", "blockysize", "tiled"):
            profile.pop(key, None)
        dst.parent.mkdir(parents=True, exist_ok=True)
        with rasterio.open(dst, "w", **profile) as out:
            out.write(data)
        return True


def _read_patch_gray(path: Path) -> np.ndarray | None:
    import rasterio

    try:
        with rasterio.open(path) as ds:
            return ds.read(1).astype("float32")
    except Exception:  # noqa: BLE001 - 缺切片时返回 None，由调用方降级
        return None


def _read_patch_rgb(path: Path) -> np.ndarray | None:
    try:
        from PIL import Image

        return np.asarray(Image.open(path).convert("RGB"))
    except Exception:  # noqa: BLE001
        return None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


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


def _gsd_label(gsd: float | None) -> str:
    """图角烙印：无 GSD 时写“GSD未知”，绝不触发格式化崩溃。"""
    return f"{gsd:.1f} m" if isinstance(gsd, (int, float)) else "GSD未知"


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


def _align_to(src: Path, like: Path) -> np.ndarray | None:
    """把 src 第一波段重投影到 like 栅格网格，供不同 GSD 的前后切片互配准。"""
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.warp import reproject

    try:
        with rasterio.open(like) as ds_like:
            out = np.zeros((ds_like.height, ds_like.width), dtype="float32")
            transform, crs = ds_like.transform, ds_like.crs
        with rasterio.open(src) as ds:
            reproject(source=rasterio.band(ds, 1), destination=out,
                      src_transform=ds.transform, src_crs=ds.crs,
                      src_nodata=ds.nodata, dst_transform=transform, dst_crs=crs,
                      dst_nodata=np.nan, resampling=Resampling.bilinear)
        return out
    except Exception:  # noqa: BLE001 - 配准失败不阻断切片出图
        return None


def _registration_report(after_tif: Path | None, before_tif: Path | None,
                         reference: Path | None = None) -> dict:
    """ORB+RANSAC 配准质控：优先前后期高分互配准，其次对参考影像。

    返回写入 meta.json 的 registration 结构；无法评估时 error_px 为 null，
    绝不补 0，也不阻断切片生成。
    """
    report: dict[str, Any] = {
        "method": None, "reference": None, "error_px": None, "dx_px": None,
        "dy_px": None, "scale": None, "matches": None, "inliers": None,
        "registration_ok": None, "q01_triggered": False,
    }
    if after_tif is None or not after_tif.is_file():
        report["note"] = "缺少后时相分析切片，未做配准评估"
        return report
    pair_ref = None
    if before_tif is not None and before_tif.is_file():
        pair_ref = _align_to(before_tif, after_tif)
    after_gray = _read_patch_gray(after_tif)
    if pair_ref is not None and after_gray is not None:
        orb = hp.orb_registration_error(pair_ref, after_gray)
        if orb.get("error_px") is not None and (orb.get("inliers") or 0) >= 8:
            report.update({
                "method": "orb_ransac",
                "reference": before_tif.name,
                "error_px": orb["error_px"],
                "dx_px": orb.get("dx_px"),
                "dy_px": orb.get("dy_px"),
                "scale": orb.get("scale"),
                "matches": orb.get("matches"),
                "inliers": orb.get("inliers"),
                "registration_ok": bool(orb.get("registration_ok")),
            })
            report["q01_triggered"] = float(report["error_px"]) > 1.0
            return report
        report["note"] = orb.get("error") or "前后切片特征点不足"
    if reference is not None and Path(reference).is_file():
        shift = _estimate_shift(after_tif, Path(reference))
        if shift is not None:
            report.update({
                "method": "orb_or_fft_reference",
                "reference": Path(reference).name,
                "error_px": shift,
                "registration_ok": shift <= 1.0,
                "q01_triggered": shift > 1.0,
            })
            return report
        report["note"] = "参考影像配准评估失败"
    if not report.get("note"):
        report["note"] = "未提供参考影像且无成对切片，配准误差保持 null"
    return report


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
def _read_features(path: Path | None) -> list[dict]:
    if not path or not path.is_file():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("features") or []
    except (OSError, ValueError):
        return []


def _active_l1_dir() -> Path | None:
    """优先用当前激活 L1 槽位，回退 GEE 最新 accepted 运行。"""
    try:
        from app import yantai_layers

        entry = yantai_layers.active_entry("L1_optical_change")
        if entry:
            return Path(entry["directory"])
    except Exception:  # noqa: BLE001 - 脚本可在无 app 环境运行
        pass
    latest = multisource.latest_run(GEE_BASE)
    return latest


def _land_features() -> tuple[list[dict], str]:
    base = _active_l1_dir()
    if base:
        features = _read_features(base / "candidates_land.geojson")
        if features:
            return features, str(base / "candidates_land.geojson")
    latest = multisource.latest_run(GEE_BASE)
    if latest:
        features = _read_features(latest / "candidates_land.geojson")
        if features:
            return features, str(latest / "candidates_land.geojson")
    features = _read_features(V2_CANDIDATES)
    return features, str(V2_CANDIDATES) if features else "none"


def _river_features() -> tuple[list[dict], str]:
    """L1 河道候选 + 河道三目标运行合并，避免 L1 导出缺少 sand 通道时漏采砂。"""
    merged: list[dict] = []
    seen: set[str] = set()
    sources: list[str] = []
    base = _active_l1_dir()

    def _extend(features: list[dict], source: str) -> None:
        added = 0
        for feature in features:
            props = feature.get("properties") or {}
            event_id = str(props.get("id") or props.get("event_id") or "")
            if event_id and event_id in seen:
                continue
            if event_id:
                seen.add(event_id)
            merged.append(feature)
            added += 1
        if added:
            sources.append(source)

    if base:
        _extend(_read_features(base / "candidates_river.geojson"),
                str(base / "candidates_river.geojson"))
    latest = multisource.latest_run(RIVER_BASE)
    if latest:
        for name in RIVER_TARGET_FILES:
            _extend(_read_features(latest / name), str(latest / name))
        _extend(_read_features(latest / "candidates_river.geojson"),
                str(latest / "candidates_river.geojson"))
    return merged, "|".join(sources) or "none"


def _committed_l7_ids() -> set[str]:
    try:
        from app import yantai_layers

        entry = yantai_layers.active_entry("L7_highres_verify")
        if not entry:
            return set()
        payload = multisource.read_json(
            Path(entry["directory"]) / "hr_factors.json", {})
        return {str(key) for key in (payload.get("items") or {})}
    except Exception:  # noqa: BLE001
        return set()


def _manual_features() -> tuple[list[dict], str]:
    """人工研判为“需高分复核”且尚未入 L7 的活跃事件。"""
    try:
        from app import warning_store

        events = warning_store.list_warning_events()
    except Exception:  # noqa: BLE001 - 无数据库时静默跳过
        return [], "none"
    committed = _committed_l7_ids()
    out = []
    for event in events:
        event_id = str(event.get("id") or "")
        if not event_id or event_id in committed:
            continue
        # “需高分复核”与“需补许可”都会落到“待补资料”；先按处置态收窄，
        # 避免对上千条未研判事件逐条查 review 表。
        if str(event.get("disposition_status") or "") != "待补资料":
            continue
        try:
            reviews = warning_store.list_warning_reviews(event_id)
        except Exception:  # noqa: BLE001 - 单事件读失败不影响其他事件
            reviews = []
        latest = reviews[-1] if reviews else {}
        decision = str(latest.get("decision") or "")
        if decision != "需高分复核":
            continue
        geometry = event.get("geometry")
        props = {
            "id": event_id,
            "center_lonlat": event.get("center_lonlat"),
            "area_ha": event.get("area_ha"),
            "evidence_score": event.get("evidence_score"),
            "evidence_tier": event.get("evidence_tier"),
            "observed_at": event.get("observed_at") or event.get("last_seen_at"),
            "domain": "river" if event.get("domain") == "river" else "mining",
            "queue_reason": "manual_requested",
            "review_decision": decision,
            "reviewer": latest.get("reviewer") or latest.get("reviewer_name"),
        }
        out.append({"type": "Feature", "geometry": geometry, "properties": props})
    return out, "warning_store:需高分复核"


def _haversine_m(a: list[float], b: list[float]) -> float:
    lon1, lat1, lon2, lat2 = map(math.radians, [a[0], a[1], b[0], b[1]])
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * 6371000 * math.asin(math.sqrt(max(0.0, min(1.0, h))))


def _tag(feature: dict, domain: str, reason: str) -> dict:
    props = dict(feature.get("properties") or {})
    props.setdefault("queue_domain", domain)
    props.setdefault("queue_reason", reason)
    return {**feature, "properties": props}


def _top_river(features: list[dict], top: int) -> list[dict]:
    def rank(item: dict) -> tuple:
        props = item.get("properties") or {}
        tier = {"一级": 3, "二级": 2, "三级": 1}.get(str(props.get("tier") or ""), 0)
        try:
            score = float(props.get("rank_score") or 0)
        except (TypeError, ValueError):
            score = 0.0
        return (tier, score)

    ranked = sorted(features, key=rank, reverse=True)
    sand = [f for f in ranked if str((f.get("properties") or {}).get("target")) == "sand"]
    others = [f for f in ranked if str((f.get("properties") or {}).get("target")) != "sand"]
    sand_quota = max(1, int(math.ceil(top * 0.6)))
    picked = sand[:sand_quota]
    picked.extend(others[:max(0, top - len(picked))])
    if len(picked) < top:
        picked.extend(sand[sand_quota:top - len(picked) + sand_quota])
    return picked[:top]


def _load_candidates(path: Path | None = None, channel: str = "all",
                     *, top_land: int = 15,
                     top_river: int = 10) -> tuple[list[dict], str]:
    """陆地 + 河道 + 人工需复核事件统一队列（方案 WP-1）。"""
    channel = (channel or "all").lower()
    if path:
        features = _read_features(path)
        return [_tag(f, "mining", "explicit_candidates") for f in features], str(path)
    if channel not in ("all", "land", "river"):
        raise ValueError("channel 只能是 all / land / river")

    sources: list[str] = []
    merged: list[dict] = []
    seen: set[str] = set()
    centers: list[tuple[str, list[float], str]] = []
    by_id: dict[str, dict] = {}

    def _append(features: list[dict], domain: str, reason: str) -> None:
        for feature in features:
            props = feature.get("properties") or {}
            event_id = str(props.get("id") or props.get("event_id") or "")
            center = _feature_center(feature)
            if event_id and event_id in seen:
                continue
            if center:
                # 只对跨通道（陆地/河道/人工）近似重复做合并，避免同通道
                # 密集河段候选被 150 m 去重规则整段吃掉。
                near = next((eid for eid, ec, edom in centers
                             if ec and edom != domain
                             and _haversine_m(center, ec) < 150.0), None)
                if near and near in by_id:
                    target = by_id[near]
                    target_props = target.setdefault("properties", {})
                    merged_ids = target_props.setdefault("merged_ids", [])
                    if event_id and event_id not in merged_ids:
                        merged_ids.append(event_id)
                    if props.get("queue_reason") == "manual_requested":
                        target_props["queue_reason"] = "manual_requested"
                    continue
            if event_id:
                seen.add(event_id)
            if center:
                centers.append((event_id, center, domain))
            tagged = _tag(feature, domain, reason)
            merged.append(tagged)
            sources.append(reason)
            if event_id:
                by_id[event_id] = tagged

    notes: list[str] = []
    manual, manual_src = _manual_features()
    if channel in ("all", "land", "river"):
        for feature in manual:
            manual_domain = str((feature.get("properties") or {}).get("domain")
                                or "mining")
            if channel != "all" and manual_domain != channel:
                continue
            _append([feature], manual_domain, "manual_requested")
        if manual:
            notes.append(manual_src)
    if channel in ("all", "land"):
        land, land_src = _land_features()
        _append(sorted(land, key=_score, reverse=True)[:max(1, top_land)],
                "mining", "land_top_n")
        if land:
            notes.append(land_src)
    if channel in ("all", "river"):
        river, river_src = _river_features()
        _append(_top_river(river, max(1, top_river)), "river", "river_tier_top_m")
        if river:
            notes.append(river_src)
    label_source = "|".join(dict.fromkeys(notes)) or "none"
    return merged, label_source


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


def _feature_bbox(feature: dict) -> list[float] | None:
    geometry = feature.get("geometry")
    if not geometry:
        return None
    coords = geometry.get("coordinates")
    xs: list[float] = []
    ys: list[float] = []

    def _walk(node):
        if isinstance(node, (list, tuple)) and len(node) >= 2 \
                and isinstance(node[0], (int, float)) and isinstance(node[1], (int, float)):
            xs.append(float(node[0]))
            ys.append(float(node[1]))
            return
        if isinstance(node, (list, tuple)):
            for item in node:
                _walk(item)

    _walk(coords)
    if not xs or not ys:
        return None
    values = [min(xs), min(ys), max(xs), max(ys)]
    if abs(values[0]) > 180:  # EPSG:32651 几何先转 WGS84
        sw = _to_crs(values[0], values[1], "EPSG:32651", "EPSG:4326")
        ne = _to_crs(values[2], values[3], "EPSG:32651", "EPSG:4326")
        values = [sw[0], sw[1], ne[0], ne[1]]
    return [round(v, 6) for v in values]


def _queue_rank(feature: dict) -> tuple:
    props = feature.get("properties") or {}
    manual = 1 if str(props.get("queue_reason")) == "manual_requested" else 0
    return (manual, _score(feature))


def _queue_items(features: list[dict], top: int,
                 review_target_date: str | None = None) -> list[dict]:
    limit = max(1, top)
    tagged = bool(features) and all(
        (feature.get("properties") or {}).get("queue_reason")
        for feature in features)
    if tagged:
        # _load_candidates 已按“人工→陆地配额→河道配额”排好，截断不能重排，
        # 否则河道/人工条目会被大面积陆地候选挤掉。
        ranked = features[:limit]
    else:
        ranked = sorted(features, key=_queue_rank, reverse=True)[:limit]
    target = review_target_date or (date.today() - timedelta(days=180)).isoformat()
    items = []
    for index, feature in enumerate(ranked, start=1):
        props = feature.get("properties") or {}
        area = _feature_area_m2(feature)
        center = _feature_center(feature)
        event_id = str(props.get("id") or props.get("event_id") or f"GFQ-{index:04d}")
        domain = str(props.get("queue_domain")
                     or ("river" if props.get("channel") == "river" else "mining"))
        subtype = props.get("subtype") or props.get("target")
        required_gsd = 1.0 if (domain == "river" or subtype) else 2.0
        hint = ("核查采砂船、运砂车与滩涂挖掘机" if domain == "river"
                else "核查采掘台阶、堆料场、破碎站与运矿便道")
        items.append({
            "event_id": event_id,
            "domain": domain,
            "target": props.get("target"),
            "subtype": subtype,
            "rank": index,
            "priority_rank": index,
            "queue_reason": props.get("queue_reason") or "score_top",
            "center_lonlat": center,
            "bbox_wgs84": _feature_bbox(feature),
            "area_ha": props.get("area_ha") or (round(area / 10000, 4) if area else None),
            "area_m2_utm32651": area,
            "evidence_score": props.get("evidence_score") or props.get("rank_score"),
            "evidence_tier": props.get("evidence_tier") or props.get("tier"),
            "rule_score": props.get("rule_score"),
            "observed_at": props.get("observed_at") or props.get("last_alarm"),
            "review_target_date": target,
            "required_gsd_m_max": required_gsd,
            "f07_target_hint": (hint if required_gsd <= 1.0 else
                                "仅解封 F02/F04/F05/F06；F07 需亚米影像，2 m 数据保持 null"),
            "before_window": [str(props.get("baseline_at") or "2025-06-01")[:10],
                              target],
            "after_window": [target, date.today().isoformat()],
            "max_cloud_pct": 10,
            "aoi": props.get("aoi") or props.get("aoi_name"),
            "reason": props.get("layer_reason") or props.get("layer")
                      or props.get("queue_reason") or "候选排序靠前",
            "merged_ids": props.get("merged_ids") or [],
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
                "domain": item.get("domain") or "mining",
            })


LABEL_FIELDS = list(highres_labels.REQUIRED_FIELDS)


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


def _patch_meta(out_dir: Path, event_id: str) -> dict:
    return multisource.read_json(out_dir / "patches" / event_id / "meta.json", {})


def apply_review(csv_path: Path, out_dir: Path) -> dict:
    """读取人工目视判读表，生成 hr_factors.json、review_state 与样本库。"""
    warnings: list[str] = []
    items: dict[str, dict] = {}
    labels: list[dict] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            event_id = (row.get("event_id") or "").strip()
            if not event_id:
                continue
            meta = _patch_meta(out_dir, event_id)
            after = (meta.get("patches") or {}).get("after") or {}
            before = (meta.get("patches") or {}).get("before") or {}
            domain = (meta.get("domain") or row.get("domain") or "mining").strip()
            sensor = (row.get("sensor") or after.get("sensor") or "").strip()
            try:
                gsd = float(row.get("sensor_gsd_m")) if row.get("sensor_gsd_m") \
                    else after.get("sensor_gsd_m")
            except (TypeError, ValueError):
                gsd = after.get("sensor_gsd_m")
            capture_after = (row.get("capture_date_after")
                             or after.get("capture_date") or "").strip()
            capture_before = (row.get("capture_date_before")
                              or before.get("capture_date") or "").strip()
            reviewer = (row.get("reviewer") or "").strip()
            registration = meta.get("registration") or {}
            try:
                reg_err = float(registration.get("error_px"))
            except (TypeError, ValueError):
                reg_err = None
            note = (row.get("note") or "").strip()
            factors = []
            for fid in FACTOR_IDS:
                strength = _parse_strength(row.get(fid))
                if strength is None:
                    continue
                if fid == "F07" and (gsd is None or gsd > F07_MAX_GSD_M):
                    warnings.append(f"{event_id}: F07 需 sensor_gsd_m<=1.0，已跳过（当前 {gsd}）")
                    continue
                if not reviewer:
                    warnings.append(f"{event_id}: 缺 reviewer，因子不得入槽")
                    factors = []
                    break
                factors.append({
                    "id": fid,
                    "strength": strength,
                    "observed_at": capture_after or None,
                    "source": f"{sensor or '高分影像'}（{gsd if gsd is not None else '?'} m）",
                    "sensor_gsd_m": gsd,
                    "reviewer": reviewer,
                    "is_preannotation": False,
                    "note": note or None,
                })
            quality = []
            if reg_err is not None and reg_err > 1.0:
                quality.append({
                    "id": "Q01", "strength": 1.0,
                    "note": f"高分前后/参考配准误差 {reg_err} px > 1.0，高分因子降权",
                })
            if factors:
                items[event_id] = {
                    "domain": domain,
                    "sensor": sensor,
                    "sensor_gsd_m": gsd,
                    "capture_date": capture_after or None,
                    "capture_date_before": capture_before or None,
                    "registration_error_px": reg_err,
                    "reviewer": reviewer or None,
                    "factors": factors,
                    "quality": quality,
                    "source": "地理空间数据云高分目视复核",
                }
            label = (row.get("label") or "").strip()
            if label not in LABEL_VALUES:
                warnings.append(f"{event_id}: label={label!r} 非法，已跳过样本行")
            elif label and reviewer and capture_after:
                label = label or ""
                labels.append({
                    "event_id": event_id,
                    "sensor": sensor,
                    "sensor_gsd_m": gsd,
                    "capture_date": capture_after,
                    "label": label,
                    "stratum": (row.get("stratum") or "highres_review").strip(),
                    "reason_code": (row.get("reason_code") or "").strip(),
                    "reviewer": reviewer,
                    "note": note,
                    "domain": domain,
                    "compliance_status": (row.get("compliance_status") or "unknown").strip(),
                })
            elif label:
                warnings.append(f"{event_id}: 样本缺 reviewer/capture_date，未写入 verified_labels")
            if reviewer:
                status = ("reviewed" if label in ("confirmed", "excluded", "inconclusive")
                          else "review_draft")
                highres_state.upsert_item(out_dir, event_id, {
                    "domain": domain,
                    "sensor": sensor,
                    "sensor_gsd_m": gsd,
                    "capture_date": capture_after or None,
                    "capture_date_before": capture_before or None,
                    "registration": registration or None,
                    "f07_allowed": bool(meta.get("f07_allowed")),
                    "label": label or None,
                    "reason_code": (row.get("reason_code") or "").strip() or None,
                    "note": note or None,
                    "reviewer": reviewer,
                    "factors_json": {f["id"]: f["strength"] for f in factors},
                    "saved_at": multisource.now_iso(),
                }, status=status)
    multisource.write_json(out_dir / "hr_factors.json", {
        "status": "reviewed" if items else "awaiting_review",
        "items": items,
        "warnings": warnings,
        "note": "F02/F04/F05/F06/F07/F13 仅来自高分目视复核；F07 需 <=1.0 m。",
        "generated_at": multisource.now_iso(),
    })
    upsert = highres_labels.upsert_verified_labels(
        labels, SAMPLES_DIR / "verified_labels.csv")
    return {"items": len(items), "labels": upsert["written"] + upsert["replaced"],
            "warnings": warnings, "labels_upsert": upsert}


# ------------------------------------------------------------------ 场景摄取
def _find_scenes(raw: Path) -> list[dict]:
    scenes = []

    def _add(directory: Path) -> None:
        files = list(directory.glob("*.tif")) + list(directory.glob("*.tiff"))
        if not files:
            return
        pan = next((f for f in files if "PAN" in f.name.upper()), None)
        mss = next((f for f in files if "MSS" in f.name.upper() or "PMS" in f.name.upper()), None)
        xmls = list(directory.glob("*.xml"))
        meta = parse_gf_metadata(xmls[0]) if xmls else {}
        meta["capture_date"] = _capture_date(meta)
        scenes.append({"dir": directory, "pan": pan, "mss": mss, "meta": meta})

    _add(raw)
    if not scenes:
        for directory in sorted(p for p in raw.iterdir() if p.is_dir()):
            _add(directory)
    return scenes


def ingest_raw(raw: Path, out_dir: Path, *, already_ortho: bool,
               queue_path: Path | None, review_csv: Path | None,
               registration_reference: Path | None) -> dict:
    warnings: list[str] = []
    scenes = _find_scenes(raw)
    dem = _dem_path()
    prepared = []
    for scene in scenes:
        pan, mss = scene["pan"], scene["mss"]
        if not pan and not mss:
            continue
        stem = scene["dir"].name
        pan_utm = out_dir / "ortho" / f"{stem}_PAN_utm32651.tif"
        mss_utm = out_dir / "ortho" / f"{stem}_MSS_utm32651.tif"

        def _prepare(src: Path, dst: Path) -> None:
            if already_ortho or not _needs_rpc_ortho(src):
                _warp_plain(src, dst)
            else:
                _orthorectify(src, dst, dem=dem)

        try:
            if pan:
                _prepare(pan, pan_utm)
            if mss:
                _prepare(mss, mss_utm)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"{stem}: {exc}")
            continue
        fused = None
        fusion_method = None
        if pan_utm.exists() and mss_utm.exists():
            fused = out_dir / "fused" / f"{stem}_pansharp_utm32651.tif"
            fused.parent.mkdir(parents=True, exist_ok=True)
            try:
                fusion_method = _pansharpen(pan_utm, mss_utm, fused)
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"{stem}: 全色融合失败：{exc}")
                fused = None
        rgb = None
        if fused and fused.exists():
            rgb = out_dir / "rgb" / f"{stem}_rgb.tif"
            _rgb_cog(fused, rgb)
        scene["prepared"] = {"pan": pan_utm, "mss": mss_utm, "fused": fused,
                             "rgb": rgb, "fusion_method": fusion_method}
        scene["sensor"] = _sensor_label(scene)
        scene["gsd_m"] = _gsd(scene, fused or mss_utm or pan_utm)
        prepared.append(scene)

    queue = []
    if queue_path and queue_path.exists():
        queue = json.loads(queue_path.read_text(encoding="utf-8")).get("items") or []
    patches: dict[str, dict] = {}
    for item in queue:
        center = item.get("center_lonlat")
        if not center:
            continue
        event_id = str(item["event_id"])
        domain = str(item.get("domain") or "mining")
        before = _pick_scene(prepared, item, "before")
        after = _pick_scene(prepared, item, "after")
        event_dir = out_dir / "patches" / event_id
        event_dir.mkdir(parents=True, exist_ok=True)
        made: dict[str, dict] = {}
        for role, scene in (("before", before), ("after", after)):
            if not scene or not scene.get("prepared", {}).get("rgb"):
                continue
            dst = event_dir / f"{role}_hr.png"
            tif_dst = event_dir / f"{role}_hr.tif"
            if not _crop_center(scene["prepared"]["rgb"], center,
                                PATCH_SIZE_M, dst):
                continue
            analysis_src = scene["prepared"].get("fused") or scene["prepared"].get("mss")
            has_tif = bool(analysis_src and _crop_center_tif(
                analysis_src, center, PATCH_SIZE_M, tif_dst))
            gsd = scene.get("gsd_m") or _gsd(scene, tif_dst if has_tif else None)
            sensor = scene.get("sensor") or "高分影像"
            solar, solar_source = _solar_elevation(scene["meta"], center)
            _burn(dst, [sensor, _gsd_label(gsd),
                        scene["meta"].get("capture_date") or "日期未知"])
            made[role] = {
                "png": dst.name,
                "tif": tif_dst.name if has_tif else None,
                "path": str(dst),
                "sensor": sensor,
                "sensor_gsd_m": gsd,
                "capture_date": scene["meta"].get("capture_date"),
                "solar_elevation_deg": solar,
                "solar_elevation_source": solar_source,
                "fusion_method": scene["prepared"].get("fusion_method"),
                "sha256": _sha256_file(dst),
            }
        if "before" in made and "after" in made:
            side = event_dir / "side_by_side.png"
            try:
                _side_by_side(Path(made["before"]["path"]),
                              Path(made["after"]["path"]), side)
                made["side_by_side"] = {"png": side.name,
                                        "sha256": _sha256_file(side)}
            except Exception as exc:  # noqa: BLE001 - 单事件失败不阻断整批
                warnings.append(f"{event_id}: 前后并排图生成失败：{exc}")
        if not made:
            continue
        after_tif = event_dir / (made.get("after", {}).get("tif") or "")
        before_tif = event_dir / (made.get("before", {}).get("tif") or "")
        registration = _registration_report(
            after_tif if after_tif.is_file() else None,
            before_tif if before_tif.is_file() else None,
            registration_reference)
        if registration.get("q01_triggered"):
            warnings.append(f"{event_id}: 配准误差 {registration.get('error_px')} px > 1.0，标记 Q01")
        gsd_after = (made.get("after") or {}).get("sensor_gsd_m")
        try:
            pre_annotations, overlays = _pre_annotate(
                event_dir, made, gsd_after, domain, registration)
        except Exception as exc:  # noqa: BLE001 - 预标注失败保留裸切片
            warnings.append(f"{event_id}: 预标注失败：{exc}")
            pre_annotations, overlays = {"status": "failed"}, {}
        if made.get("after") and pre_annotations.get("status") == "generated":
            base_png = event_dir / made["after"]["png"]
            overlay_path = event_dir / "preannotated.png"
            try:
                hp.render_preannotation_overlay(
                    str(base_png), str(overlay_path), overlays,
                    header_lines=[made["after"].get("sensor"),
                                  _gsd_label(gsd_after),
                                  made["after"].get("capture_date")])
                made["preannotated"] = {"png": overlay_path.name,
                                        "sha256": _sha256_file(overlay_path)}
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"{event_id}: 预标注叠加图生成失败：{exc}")
        meta = {
            "schema_version": 2,
            "event_id": event_id,
            "domain": domain,
            "center_lonlat": center,
            "patch_size_m": PATCH_SIZE_M,
            "crs_analysis": "EPSG:32651",
            "f07_allowed": bool(gsd_after is not None
                                and float(gsd_after) <= F07_MAX_GSD_M),
            "queue_reason": item.get("queue_reason"),
            "capture_date_before": (made.get("before") or {}).get("capture_date"),
            "capture_date_after": (made.get("after") or {}).get("capture_date"),
            "patches": made,
            "registration": registration,
            "pre_annotations": pre_annotations,
            "caveat": "切片仅用于人工目视复核；图角日期/传感器/分辨率必须保留。",
        }
        multisource.write_json(event_dir / "meta.json", meta)
        patches[event_id] = meta

    highres_state.mark_ingested(out_dir, patches)
    review = None
    if review_csv and review_csv.exists():
        review = apply_review(review_csv, out_dir)
    else:
        multisource.write_json(out_dir / "hr_factors.json", {
            "status": "awaiting_review", "items": {},
            "note": "高分切片已生成但尚未人工判读；请在高分复核台或 hr_review_template.csv 完成判读。",
            "generated_at": multisource.now_iso(),
        })
        _write_label_header(SAMPLES_DIR / "verified_labels.csv")
    state = highres_state.summary(out_dir)
    return {"scenes": len(prepared), "patches": len(patches),
            "warnings": warnings, "review": review or {},
            "review_state": state,
            "status": ("reviewed" if (review or {}).get("items")
                       else "awaiting_review" if patches else "no_patches")}


def _sensor_label(scene: dict) -> str:
    text = str(scene["meta"].get("sensor") or "")
    name = f"{scene.get('dir', '')} {scene.get('pan') or ''} {scene.get('mss') or ''}".upper()
    combined = f"{text} {name}".upper()
    if "GF2" in combined or "GF-2" in combined:
        return "GF-2"
    if "GF1" in combined or "GF-1" in combined:
        return "GF-1"
    if "GF6" in combined:
        return "GF-6"
    if "GF7" in combined:
        return "GF-7"
    if "ZY3" in combined or "ZY-3" in combined:
        return "ZY-3"
    if "JL1" in combined or "JL-1" in combined:
        return "JL-1"
    if "BJ2" in combined or "BJ-2" in combined:
        return "BJ-2"
    if "BJ3" in combined or "BJ-3" in combined:
        return "BJ-3"
    return text.strip() or "高分影像"


def _gsd(scene: dict, raster_path: Path | None = None) -> float | None:
    """三级 GSD 识别：XML/传感器表 → 栅格 transform → None（图角写“GSD未知”）。"""
    meta_value = _float_or_none(scene.get("meta", {}).get("image_gsd"))
    if meta_value is not None and 0.05 <= meta_value <= 50.0:
        return round(meta_value, 2)
    name = f"{scene.get('dir', '')} {scene.get('pan') or ''} {scene.get('mss') or ''}".upper()
    for token in sorted(SENSOR_GSD, key=len, reverse=True):
        if token in name:
            return SENSOR_GSD[token]
    scene_sensor = str(scene.get("meta", {}).get("sensor") or "").upper()
    for token in sorted(SENSOR_GSD, key=len, reverse=True):
        if token in scene_sensor:
            return SENSOR_GSD[token]
    if raster_path and Path(raster_path).is_file():
        try:
            import rasterio

            with rasterio.open(raster_path) as ds:
                pixel = abs(float(ds.transform.a))
            if 0.05 <= pixel <= 50.0:
                return round(pixel, 2)
        except Exception:  # noqa: BLE001
            return None
    return None


def _solar_elevation(meta: dict, center: list[float]) -> tuple[float | None, str | None]:
    actual = _float_or_none(meta.get("solar_elevation_deg"))
    if actual is not None and -90.0 <= actual <= 90.0:
        return actual, "xml"
    when = None
    text = str(meta.get("receive_time") or "")
    digits = "".join(ch for ch in text if ch.isdigit())
    try:
        if len(digits) >= 14:
            when = datetime.strptime(digits[:14], "%Y%m%d%H%M%S")
        elif len(digits) >= 8:
            when = datetime.strptime(digits[:8] + "040000", "%Y%m%d%H%M%S")
    except ValueError:
        when = None
    if when is None:
        return None, None
    computed = hp.solar_elevation_deg(center[0], center[1], when)
    return computed, "computed" if computed is not None else None


def _pre_annotate(event_dir: Path, made: dict, gsd: float | None, domain: str,
                  registration: dict) -> tuple[dict, dict]:
    """对分析切片执行 F02/F06/F07 预标注；失败时返回空结构，不阻断切片。"""
    empty = {"status": "unavailable",
             "note": "缺少可读分析切片，未生成预标注"}
    after = made.get("after") or {}
    tif = event_dir / (after.get("tif") or "")
    gray_after = _read_patch_gray(tif) if tif.is_file() else None
    rgb_after = _read_patch_rgb(event_dir / after["png"]) if after.get("png") else None
    if gray_after is None and rgb_after is not None:
        gray_after = np.nanmean(np.asarray(rgb_after, dtype="float32"), axis=2)
    if gray_after is None:
        return empty, {}
    gray_before = None
    before = made.get("before") or {}
    before_tif = event_dir / (before.get("tif") or "")
    if before_tif.is_file():
        aligned = _align_to(before_tif, tif) if tif.is_file() else None
        gray_before = aligned if aligned is not None else _read_patch_gray(before_tif)
        if gray_before is not None and gray_before.shape != gray_after.shape:
            gray_before = None
    solar = after.get("solar_elevation_deg")
    solar_source = after.get("solar_elevation_source")
    if solar is None and before.get("solar_elevation_deg") is not None:
        solar = before.get("solar_elevation_deg")
        solar_source = before.get("solar_elevation_source")
    reg_err = registration.get("error_px") if registration else None
    return hp.pre_annotate_patch(
        gray_after, gsd_m=gsd, domain=domain, before_gray=gray_before,
        after_rgb=rgb_after,
        solar_elevation_deg_value=solar,
        solar_elevation_source=solar_source,
        registration_error_px=reg_err)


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
            if result.get("status") == "reviewed":
                status = "accepted"
            elif result["patches"]:
                status = "awaiting_review"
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
    parser.add_argument("--channel", choices=("all", "land", "river"), default="all",
                        help="队列通道：all=人工+陆地+河道（默认）")
    parser.add_argument("--top", type=int, default=25)
    parser.add_argument("--top-land", type=int, default=15)
    parser.add_argument("--top-river", type=int, default=10)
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
        features, source = _load_candidates(
            args.candidates, args.channel,
            top_land=max(1, args.top_land), top_river=max(1, args.top_river))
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
        if result.get("status") == "reviewed":
            status = "accepted"
        elif result["patches"]:
            status = "awaiting_review"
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