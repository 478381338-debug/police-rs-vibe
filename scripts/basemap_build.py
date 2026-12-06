"""Build a self-hosted true-color basemap from CDSE Sentinel-2 L2A.

Usage:
  .venv_mw\\Scripts\\python.exe scripts\\basemap_build.py --aoi zhaoyuan --zoom 10-14
  .venv_mw\\Scripts\\python.exe scripts\\basemap_build.py --all --zoom 10-14

Output:
  data/basemap_tiles/<YYYYMMDD>/{z}/{x}/{y}.png
  data/basemap_tiles/<YYYYMMDD>/manifest.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import math
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np
import rasterio
from PIL import Image
from rasterio.enums import Resampling
from rasterio.io import MemoryFile
from rasterio.transform import from_bounds
from rasterio.warp import reproject

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

EVALSCRIPT = """//VERSION=3
function setup() {
  return { input: ["B02", "B03", "B04"], output: { bands: 3, sampleType: "UINT8" } };
}
function evaluatePixel(s) {
  const g = 4.0;
  return [Math.min(255, 255 * g * s.B04), Math.min(255, 255 * g * s.B03), Math.min(255, 255 * g * s.B02)];
}
"""

MERC_R = 20037508.342789244


def load_env() -> dict[str, str]:
    env = {}
    path = ROOT / ".env"
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def token(env: dict[str, str]) -> str:
    data = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": env["CDSE_CLIENT_ID"],
        "client_secret": env["CDSE_CLIENT_SECRET"],
    }).encode()
    req = urllib.request.Request(env["CDSE_TOKEN_URL"], data=data)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["access_token"]


def fetch_true_color(env: dict[str, str], tok: str, bbox: list[float], width: int, height: int,
                     days: int) -> bytes:
    today = dt.date.today()
    body = {
        "input": {
            "bounds": {"bbox": bbox, "properties": {"crs": "http://www.opengis.net/def/crs/EPSG/0/4326"}},
            "data": [{
                "type": "sentinel-2-l2a",
                "dataFilter": {
                    "timeRange": {"from": f"{today - dt.timedelta(days=days)}T00:00:00Z",
                                  "to": f"{today}T23:59:59Z"},
                    "maxCloudCoverage": 25,
                    "mosaickingOrder": "leastCC",
                },
            }],
        },
        "output": {"width": width, "height": height,
                   "responses": [{"identifier": "default", "format": {"type": "image/tiff"}}]},
        "evalscript": EVALSCRIPT,
    }
    req = urllib.request.Request(
        env["CDSE_PROCESS_URL"],
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=180) as r:
        return r.read()


def to_mercator(geotiff: bytes) -> tuple[np.ndarray, rasterio.Affine, tuple[float, float, float, float]]:
    with MemoryFile(geotiff) as mem, mem.open() as src:
        data = src.read()
        src_bounds = src.bounds
        src_crs = src.crs
    lon0, lat0, lon1, lat1 = src_bounds
    # 目标范围：墨卡托
    def my(lat: float) -> float:
        return math.log(math.tan((90 + lat) * math.pi / 360)) * MERC_R / math.pi

    left, right = lon0 * MERC_R / 180, lon1 * MERC_R / 180
    bottom, top = my(lat0), my(lat1)
    res = (right - left) / data.shape[2]
    transform = from_bounds(left, bottom, right, top, data.shape[2], data.shape[1])
    dst = np.zeros((3, data.shape[1], data.shape[2]), dtype="uint8")
    reproject(
        source=data, destination=dst,
        src_transform=src.transform, src_crs=src_crs,
        dst_transform=transform, dst_crs="EPSG:3857",
        resampling=Resampling.bilinear,
    )
    # 转 RGBA（PNG 带 alpha）
    rgba = np.dstack([np.transpose(dst, (1, 2, 0)), np.full(dst.shape[1:], 255, dtype="uint8")])
    return rgba, transform, (left, bottom, right, top)


def tile_range(bounds, z: int, clamp=True) -> tuple[int, int, int, int]:
    left, bottom, right, top = bounds

    def xy(x: float, y: float) -> tuple[int, int]:
        n = 2 ** z
        tx = int((x + MERC_R) / (2 * MERC_R) * n)
        ty = int((MERC_R - y) / (2 * MERC_R) * n)
        return max(0, min(n - 1, tx)) if clamp else tx, max(0, min(n - 1, ty)) if clamp else ty

    x0, y0 = xy(left, top)
    x1, y1 = xy(right, bottom)
    return x0, y0, x1, y1


def tile_bounds(x: int, y: int, z: int) -> tuple[float, float, float, float]:
    size = 2 * MERC_R / (2 ** z)
    left = -MERC_R + x * size
    top = MERC_R - y * size
    return left, top - size, left + size, top


def write_tiles(rgba: np.ndarray, transform, bounds, out_dir: Path, zmin: int, zmax: int) -> int:
    """把墨卡托像素数组切成 XYZ 瓦片。"""
    h, w = rgba.shape[:2]
    done = 0
    for z in range(zmin, zmax + 1):
        zdir = out_dir / str(z)
        x0, y0, x1, y1 = tile_range(bounds, z)
        for tx in range(x0, x1 + 1):
            for ty in range(y0, y1 + 1):
                l, b, r, t = tile_bounds(tx, ty, z)
                # 像素窗口（按 transform 计算）
                px0 = int(round((l - transform.c) / transform.a))
                px1 = int(round((r - transform.c) / transform.a))
                py0 = int(round((t - transform.f) / transform.e))
                py1 = int(round((b - transform.f) / transform.e))
                px0, px1 = max(0, px0), min(w, px1)
                py0, py1 = max(0, py0), min(h, py1)
                if px1 - px0 < 2 or py1 - py0 < 2:
                    continue
                img = Image.fromarray(rgba[py0:py1, px0:px1]).resize((256, 256), Image.BILINEAR)
                d = zdir / str(tx)
                d.mkdir(parents=True, exist_ok=True)
                img.save(d / f"{ty}.png", optimize=True)
                done += 1
    return done


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--aoi", help="AOI key from config_yantai.yaml")
    ap.add_argument("--all", action="store_true", help="build every AOI")
    ap.add_argument("--zoom", default="10-14")
    ap.add_argument("--days", type=int, default=45, help="time window in days")
    ap.add_argument("--out", default="", help="output root (default data/basemap_tiles/<date>)")
    args = ap.parse_args()

    import yaml
    cfg = yaml.safe_load((ROOT / "config_yantai.yaml").read_text(encoding="utf-8"))
    aois = cfg["aois"]
    names = list(aois) if args.all else [args.aoi]
    if not names or names == [None]:
        ap.error("--aoi or --all is required")
    zmin, zmax = (int(x) for x in args.zoom.split("-"))

    env = load_env()
    tok = token(env)
    date_tag = dt.date.today().strftime("%Y%m%d")
    out_root = Path(args.out) if args.out else ROOT / "data" / "basemap_tiles" / date_tag
    total = 0
    built = []
    for key in names:
        bbox = aois[key]["bbox"]
        lon_span = (bbox[2] - bbox[0]) * 111320 * math.cos(math.radians((bbox[1] + bbox[3]) / 2))
        lat_span = (bbox[3] - bbox[1]) * 111320
        width = max(256, int(lon_span / 10))
        height = max(256, int(lat_span / 10))
        # CDSE Process API 单次输出上限 2500px，超了会 400；等比压到上限内（分辨率略降）。
        if max(width, height) > 2500:
            scale = 2500 / max(width, height)
            width, height = max(256, int(width * scale)), max(256, int(height * scale))
        print(f"[{key}] bbox={bbox} size={width}x{height}", flush=True)
        try:
            raw = fetch_true_color(env, tok, bbox, width, height, args.days)
            print(f"[{key}] geotiff {len(raw)} bytes", flush=True)
            rgba, transform, bounds = to_mercator(raw)
            n = write_tiles(rgba, transform, bounds, out_root, zmin, zmax)
        except Exception as e:  # 单个 AOI 失败不影响其余区域
            print(f"[warn] {key} 失败: {type(e).__name__} {str(e)[:120]}", flush=True)
            built.append({"key": key, "name": aois[key]["name"], "bbox": bbox, "tiles": 0,
                          "error": f"{type(e).__name__}: {str(e)[:200]}"})
            continue
        total += n
        built.append({"key": key, "name": aois[key]["name"], "bbox": bbox, "tiles": n})
        print(f"[{key}] tiles={n}", flush=True)

    manifest = {
        "built_at": dt.datetime.now().isoformat(timespec="seconds"),
        "source": "sentinel-2-l2a (CDSE Process API)",
        "days": args.days,
        "zoom": [zmin, zmax],
        "aois": built,
        "tiles": total,
        "attribution": "Sentinel-2 L2A © Copernicus / ESA (processed via CDSE)",
    }
    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"DONE tiles={total} out={out_root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())