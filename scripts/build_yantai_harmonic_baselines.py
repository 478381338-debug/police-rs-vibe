"""生成 7 个 AOI 的 K=2 谐波基线参数包（BSI/NDVI）。

输入（按优先级自动探测，也可显式指定）：
  1) `--series-dir`：`<aoi>/<index>/*.tif`，文件名含 YYYYMMDD 或 YYYY-MM-DD；
     每个 tif 为单波段时间序列切片。
  2) `--stack-dir`：`<aoi>/<date>.tif`，单文件多波段（默认 band1=BSI、band2=NDVI）。

输出：
  data/yantai_harmonic/harmonic_baseline_<aoi>_<bsi|ndvi>.tif
  data/yantai_harmonic/manifest.json（含 SHA-256、日期范围、网格）

没有真实长时序输入时脚本只报告 skipped，不生成伪造参数包。

用法：
  .venv\\Scripts\\python.exe scripts/build_yantai_harmonic_baselines.py --dry-run
  .venv\\Scripts\\python.exe scripts/build_yantai_harmonic_baselines.py --series-dir data/yantai_harmonic/series
  # GEE 直接导出的参数包：补 origin 标签、校验并生成 manifest
  .venv\\Scripts\\python.exe scripts/build_yantai_harmonic_baselines.py --verify-existing
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import harmonic_baseline  # noqa: E402

DEFAULT_SERIES = ROOT / "data" / "yantai_harmonic" / "series"
FALLBACK_SERIES = ROOT / "data" / "yantai_2025_v2" / "harmonic_series"
OUT_DIR = ROOT / "data" / "yantai_harmonic"
DATE_RE = re.compile(r"(\d{4})[-_]?(\d{2})[-_]?(\d{2})")
INDEXES = ("bsi", "ndvi")


def _date_of(path: Path) -> str | None:
    match = DATE_RE.search(path.stem)
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)),
                    int(match.group(3))).isoformat()
    except ValueError:
        return None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _list_aois(series_dir: Path) -> list[str]:
    if not series_dir.is_dir():
        return []
    return sorted(p.name for p in series_dir.iterdir() if p.is_dir())


def _read_raster(path: Path, band: int = 1):
    import rasterio

    with rasterio.open(path) as ds:
        arr = ds.read(band).astype("float32")
        return arr, ds.transform, str(ds.crs), (ds.height, ds.width)


def _align(arr: np.ndarray, src_transform, src_crs,
           ref_transform, ref_crs, shape) -> np.ndarray:
    if arr.shape == shape:
        return arr
    from rasterio.enums import Resampling
    from rasterio.warp import reproject

    dst = np.full(shape, np.nan, dtype="float32")
    reproject(source=arr, destination=dst,
              src_transform=src_transform, src_crs=src_crs,
              dst_transform=ref_transform, dst_crs=ref_crs,
              src_nodata=np.nan, dst_nodata=np.nan,
              resampling=Resampling.bilinear)
    return dst


def _series_from_index_dir(directory: Path, index: str) -> dict[str, Path]:
    folder = directory / index
    if not folder.is_dir():
        return {}
    out: dict[str, Path] = {}
    for path in sorted(folder.glob("*.tif")) + sorted(folder.glob("*.tiff")):
        day = _date_of(path)
        if day:
            out[day] = path
    return out


def _series_from_stack_dir(directory: Path) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for path in sorted(directory.glob("*.tif")) + sorted(directory.glob("*.tiff")):
        day = _date_of(path)
        if day:
            out[day] = path
    return out


def _fit_aoi(aoi: str, directory: Path, *, stack_mode: bool,
             bsi_band: int, ndvi_band: int, min_obs: int,
             out_dir: Path) -> dict:
    series: dict[str, np.ndarray] = {}
    reference = None
    origin = None
    if stack_mode:
        paths = _series_from_stack_dir(directory)
        if len(paths) < min_obs:
            return {"aoi": aoi, "status": "skipped",
                    "reason": f"多波段切片仅 {len(paths)} 期 < {min_obs}"}
        for day, path in sorted(paths.items()):
            bsi, transform, crs, shape = _read_raster(path, bsi_band)
            ndvi, _, _, _ = _read_raster(path, ndvi_band)
            if reference is None:
                reference = (transform, crs, shape)
            series[day] = {
                "bsi": _align(bsi, transform, crs, *reference),
                "ndvi": _align(ndvi, transform, crs, *reference),
            }
            origin = origin or day
    else:
        per_index = {index: _series_from_index_dir(directory, index)
                     for index in INDEXES}
        common = set(per_index["bsi"]) & set(per_index["ndvi"])
        if len(common) < min_obs:
            return {"aoi": aoi, "status": "skipped",
                    "reason": f"BSI/NDVI 共同期次仅 {len(common)} 期 < {min_obs}"}
        for day in sorted(common):
            bsi, transform, crs, shape = _read_raster(per_index["bsi"][day])
            ndvi, _, _, _ = _read_raster(per_index["ndvi"][day])
            if reference is None:
                reference = (transform, crs, shape)
            series[day] = {
                "bsi": _align(bsi, transform, crs, *reference),
                "ndvi": _align(ndvi, transform, crs, *reference),
            }
            origin = origin or day
    dates = sorted(series)
    transform, crs, shape = reference
    origin_date = date.fromisoformat(origin)
    written = []
    for index in INDEXES:
        cube = np.stack([series[day][index] for day in dates])
        fit = harmonic_baseline.fit_harmonic(
            cube, dates, origin=origin_date, min_obs=min_obs)
        out_path = out_dir / f"harmonic_baseline_{aoi}_{index}.tif"
        harmonic_baseline.write_parameter_pack(
            out_path, fit, crs=crs, transform=transform)
        valid_ratio = float(np.mean(np.isfinite(fit.resid_median)))
        written.append({
            "index": index,
            "path": str(out_path),
            "sha256": _sha256(out_path),
            "valid_ratio": round(valid_ratio, 4),
        })
    return {
        "aoi": aoi,
        "status": "ok",
        "origin": origin,
        "date_start": dates[0],
        "date_end": dates[-1],
        "scenes": len(dates),
        "crs": crs,
        "shape": list(shape),
        "packs": written,
    }


def _verify_existing(out_dir: Path, origin: str) -> dict:
    """校验已下载的 GEE 参数包：补 origin 标签、查 8 波段/CRS、写 SHA-256。"""
    import rasterio

    files = sorted(out_dir.glob("harmonic_baseline_*.tif"))
    results: list[dict] = []
    by_aoi: dict[str, dict[str, dict]] = {}
    for path in files:
        match = re.fullmatch(r"harmonic_baseline_(.+)_(bsi|ndvi)\.tif", path.name)
        if not match:
            continue
        aoi, index = match.group(1), match.group(2)
        errors: list[str] = []
        warnings: list[str] = []
        try:
            with rasterio.open(path, "r+") as ds:
                # 兼容：7=5项(无趋势)+median+mad；8=6项+median+mad；
                # 9=6项(新版 b1 槽位写 0)+median+mad+n_obs。
                if ds.count not in (7, 8, 9):
                    errors.append(f"波段数 {ds.count} 不受支持（应为 7/8/9）")
                elif ds.count != 9:
                    warnings.append(
                        f"{ds.count} 波段：非 9 波段 5 项稳健包（b1=0+n_obs），"
                        "需在 WP-3 重导统一")
                crs_text = str(ds.crs or "")
                if "32651" not in crs_text:
                    warnings.append(f"CRS={crs_text or '缺失'}，期望 EPSG:32651")
                tags = ds.tags() or {}
                if tags.get("origin") != origin:
                    if tags.get("origin"):
                        warnings.append(
                            f"origin={tags.get('origin')} 与 {origin} 不一致")
                    else:
                        ds.update_tags(
                            origin=origin,
                            terms=json.dumps(list(harmonic_baseline.TERM_NAMES)),
                            model="K2-Huber-harmonic")
                median_band = 5 if ds.count == 7 else 6
                data = ds.read(median_band + 1)
                valid_ratio = round(float(np.mean(np.isfinite(data))), 4)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
            valid_ratio = None
        entry = {
            "path": str(path),
            "sha256": _sha256(path),
            "valid_ratio": valid_ratio,
            "errors": errors,
            "warnings": warnings,
        }
        results.append({"aoi": aoi, "index": index, **entry})
        by_aoi.setdefault(aoi, {})[index] = entry
    complete = [aoi for aoi, packs in by_aoi.items()
                if set(packs) == set(INDEXES)]
    return {
        "status": "ok" if complete else ("partial" if by_aoi else "no_pack"),
        "mode": "verify_existing",
        "out_dir": str(out_dir),
        "origin": origin,
        "aois_total": len(by_aoi),
        "aois_complete": len(complete),
        "complete_aois": sorted(complete),
        "packs": results,
        "generated_at": date.today().isoformat(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建烟台谐波基线参数包")
    parser.add_argument("--series-dir", type=Path, default=None)
    parser.add_argument("--stack-dir", type=Path, default=None,
                        help="<aoi>/<date>.tif 多波段目录（band1=BSI，band2=NDVI）")
    parser.add_argument("--out", type=Path, default=OUT_DIR)
    parser.add_argument("--aoi", default="", help="只处理指定 AOI key")
    parser.add_argument("--bsi-band", type=int, default=1)
    parser.add_argument("--ndvi-band", type=int, default=2)
    parser.add_argument("--min-obs", type=int, default=6)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verify-existing", action="store_true",
                        help="校验 data/yantai_harmonic/ 下已下载的 GEE 参数包")
    parser.add_argument("--origin", default="2022-01-01",
                        help="谐波拟合原点（GEE 脚本 ORIGIN 必须一致）")
    args = parser.parse_args(argv)

    if args.verify_existing:
        summary = _verify_existing(Path(args.out), args.origin)
        if summary["status"] != "no_pack":
            Path(args.out).mkdir(parents=True, exist_ok=True)
            manifest_path = Path(args.out) / "manifest.json"
            manifest_path.write_text(
                json.dumps(summary, ensure_ascii=False, indent=1),
                encoding="utf-8")
            summary["manifest"] = str(manifest_path)
        print(json.dumps(summary, ensure_ascii=False, indent=1))
        return 0 if summary["status"] == "ok" else 1

    source = args.stack_dir or args.series_dir
    if source is None:
        for candidate in (DEFAULT_SERIES, FALLBACK_SERIES):
            if candidate.is_dir() and any(candidate.iterdir()):
                source = candidate
                break
    if source is None or not source.is_dir():
        print(json.dumps({
            "status": "no_series",
            "searched": [str(DEFAULT_SERIES), str(FALLBACK_SERIES)],
            "note": "未找到真实长时序切片；不生成伪造参数包。",
        }, ensure_ascii=False, indent=1))
        return 2
    stack_mode = args.stack_dir is not None
    aois = [args.aoi] if args.aoi else _list_aois(source)
    if args.aoi:
        aois = [name for name in aois if (source / name).is_dir()]
    if not aois:
        print(json.dumps({"status": "no_aoi", "source": str(source)},
                         ensure_ascii=False, indent=1))
        return 2

    results = []
    temp_dir = None
    if args.dry_run:
        import tempfile

        temp_dir = tempfile.TemporaryDirectory(prefix="yantai-harmonic-dry-")
        out_dir = Path(temp_dir.name)
    else:
        out_dir = args.out
    try:
        for aoi in aois:
            directory = source / aoi
            result = _fit_aoi(aoi, directory, stack_mode=stack_mode,
                              bsi_band=args.bsi_band, ndvi_band=args.ndvi_band,
                              min_obs=max(3, args.min_obs), out_dir=out_dir)
            results.append(result)
            print(json.dumps(result, ensure_ascii=False), file=sys.stderr)
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()
    ok = [item for item in results if item.get("status") == "ok"]
    summary = {
        "status": "ok" if ok else "no_pack",
        "source": str(source),
        "mode": "stack" if stack_mode else "index_dirs",
        "dry_run": bool(args.dry_run),
        "aois_total": len(results),
        "aois_built": len(ok),
        "results": results,
        "generated_at": date.today().isoformat(),
    }
    if ok and not args.dry_run:
        args.out.mkdir(parents=True, exist_ok=True)
        manifest_path = args.out / "manifest.json"
        manifest_path.write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                 encoding="utf-8")
        summary["manifest"] = str(manifest_path)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())