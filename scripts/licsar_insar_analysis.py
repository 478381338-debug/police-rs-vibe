"""【已停用】LiCSAR sltd 分析脚本。

红线：LiCSAR 的 `*.sltd.geo.tif` 是斜距对流层延迟（弧度），不是地表
位移；不得作为 F10 形变证据，也不得与 mm 级 LOS 产品混用。

规范替代：
  scripts/yantai_cdse_insar_ingest.py
  —— 只接受 CDSE S1 IW SLC 同轨 SBAS/PSI 的 mm / mm/yr 产品，带相干性
     掩膜、参考历元与轨道元数据；sltd 一律拒绝。

保留本文件只为记录历史方法；`main()` 会直接退出。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path

import numpy as np
import rasterio
from rasterio.windows import from_bounds

BASE = "https://gws-access.jasmin.ac.uk/public/nceo_geohazards/LiCSAR_products.public"
DEFAULT_FRAME = "076D_05217_140715"
DEFAULT_DATES = "20161005,20171024,20181019,20191014,20201020,20211015"
DEFAULT_AOI = "120.185,37.125,120.245,37.175"


def path_dir(frame: str) -> str:
    # 帧 ID 前三位是 path 号，目录名不带前导零（003 -> 3，171 -> 171）
    return str(int(frame[:3]))


def download(frame: str, date: str, out_dir: Path) -> Path:
    import requests

    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / f"{date}.sltd.geo.tif"
    if dst.exists() and dst.stat().st_size > 1_000_000:
        return dst
    url = f"{BASE}/{path_dir(frame)}/{frame}/epochs/{date}/{date}.sltd.geo.tif"
    print("download", url)
    with requests.get(url, stream=True, timeout=120) as r:
        r.raise_for_status()
        tmp = dst.with_suffix(".part")
        with tmp.open("wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 20):
                if chunk:
                    f.write(chunk)
        tmp.replace(dst)
    return dst


def read_aoi(path: Path, aoi: tuple[float, float, float, float]):
    with rasterio.open(path) as src:
        w = from_bounds(*aoi, src.transform)
        return src.read(1, window=w, masked=True)


def main() -> None:
    raise SystemExit(
        "已停用：LiCSAR sltd 是斜距对流层延迟（弧度），不是地表位移，"
        "不能作为 F10 证据。请使用 scripts/yantai_cdse_insar_ingest.py "
        "接入 CDSE S1 IW SLC 的 mm 级 LOS/SBAS 产品。"
    )
    ap = argparse.ArgumentParser()  # pragma: no cover
    ap.add_argument("--frame", default=DEFAULT_FRAME)
    ap.add_argument("--dates", default=DEFAULT_DATES)
    ap.add_argument("--aoi", default=DEFAULT_AOI, help="minx,miny,maxx,maxy (WGS84)")
    ap.add_argument("--out", default="data/yantai_insar/076D")
    ap.add_argument("--no-plot", action="store_true")
    args = ap.parse_args()

    aoi = tuple(float(x) for x in args.aoi.split(","))
    dates = [d.strip() for d in args.dates.split(",") if d.strip()]
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    rows = []
    first = last = None
    for date in dates:
        p = download(args.frame, date, out_dir)
        a = read_aoi(p, aoi)
        v = a.compressed()
        row = {
            "date": date,
            "mean_mm": float(v.mean()),
            "median_mm": float(np.median(v)),
            "std_mm": float(v.std()),
            "min_mm": float(v.min()),
            "max_mm": float(v.max()),
            "n_valid": int(v.size),
        }
        rows.append(row)
        print(date, "mean %.2f mm  std %.2f  n=%d" % (row["mean_mm"], row["std_mm"], row["n_valid"]))
        if first is None:
            first, first_date = a, date
        last, last_date = a, date

    diff = last - first
    v = diff.compressed()
    summary = {
        "frame": args.frame,
        "aoi": aoi,
        "dates": dates,
        "time_series": rows,
        "difference": {
            "first": first_date,
            "last": last_date,
            "mean_mm": float(v.mean()),
            "std_mm": float(v.std()),
            "min_mm": float(v.min()),
            "max_mm": float(v.max()),
            "p05_mm": float(np.percentile(v, 5)),
            "p95_mm": float(np.percentile(v, 95)),
        },
    }
    (out_dir / "insar_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary["difference"], ensure_ascii=False, indent=2))

    if not args.no_plot:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        xs = [dt.datetime.strptime(r["date"], "%Y%m%d") for r in rows]
        ys = [r["mean_mm"] for r in rows]
        es = [r["std_mm"] for r in rows]
        fig, ax = plt.subplots(figsize=(8, 4))
        ax.errorbar(xs, ys, yerr=es, fmt="o-", capsize=3)
        ax.set_ylabel("LOS displacement (mm)")
        ax.set_title(f"LiCSAR {args.frame} AOI mean LOS")
        ax.grid(alpha=0.3)
        fig.autofmt_xdate()
        fig.tight_layout()
        fig.savefig(out_dir / "insar_timeseries.png", dpi=150)

        fig, ax = plt.subplots(figsize=(6, 5))
        im = ax.imshow(diff, cmap="RdBu_r", vmin=-40, vmax=40)
        ax.set_title(f"LOS diff {first_date} -> {last_date} (mm)")
        fig.colorbar(im, ax=ax, label="mm")
        fig.tight_layout()
        fig.savefig(out_dir / "insar_diff.png", dpi=150)
        print("saved", out_dir / "insar_timeseries.png", out_dir / "insar_diff.png")


if __name__ == "__main__":
    main()