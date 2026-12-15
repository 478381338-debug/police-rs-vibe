#!/usr/bin/env python3
"""为 P07 实景三维沙盘生成真实遥感派生图层与 PBR 纹理套装。

全部地物严格基于真实数据（绝不虚构）：
  - DEM：Copernicus GLO-30 (out/p07_3d/dem_grid.json)
  - 正射影像：Esri World Imagery z18 无损图 (out/p07_3d/imagery.png)
  - 土地覆盖/水体先验：三期 Sentinel-2 SCL (data/yantai_rs/terrain/p07/v20261210_02/scl_*.cog.tif)
  - 建筑轮廓：out/p07_3d/buildings_extracted.geojson

输出目录：out/p07_3d/pbr/
  core_terrain_meta.json   核心区高分辨率平滑 DEM 网格与坐标参数
  water_extracted.geojson  Sentinel-2 + 0.5m 影像融合的真实水体多边形
  trees_extracted.json     0.5m 影像提取的真实林木/果园冠层点位
  T_Terrain_Albedo.jpg     4096x4096 紧裁核心区 + 去雾校色正射底图
  T_Terrain_Normal.png     2048x2048 地形微起伏 + 岩壁肌理法线贴图 (OpenGL Y+)
  T_Terrain_ORM.png        2048x2048 glTF 标准 ORM (R=天空可见度AO+建筑接触阴影, G=地表粗糙度, B=0)
  T_Wall_Res_*.jpg/png     住宅外立面微肌理 + 窗带/层线 PBR 贴图
  T_Wall_Ind_*.jpg/png     工业厂房波纹彩钢/混凝土立面 PBR 贴图
  T_Roof_Tile_Normal.png   红/橙/褐瓦屋顶波纹瓦法线
  T_Roof_Metal_Normal.png  彩钢瓦压型板法线
  T_Strata_Albedo.jpg      胶东花岗岩地质剖面侧壁贴图
  T_Strata_Normal.png      地质剖面岩层法线
  T_Water_Normal.png       水体微风波纹法线
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import cv2
import numpy as np
import rasterio
from PIL import Image
from rasterio.crs import CRS
from rasterio.transform import from_bounds
from rasterio.warp import Resampling, reproject

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "out" / "p07_3d"
PBR = DATA / "pbr"
PBR.mkdir(parents=True, exist_ok=True)

# 核心区范围（与前端 API 保持一致）
CORE_LON0, CORE_LAT0, CORE_LON1, CORE_LAT1 = 120.205, 37.135, 120.245, 37.165
Z_EXAG = 1.80

# UTM 51N 参数
A = 6378137.0
E2 = 6.69437999014e-3
K0 = 0.9996
LON0 = math.radians(123.0)


def utm_to_lonlat(x: np.ndarray, y: np.ndarray):
    x = x - 500000.0
    m = y / K0
    mu = m / (A * (1 - E2 / 4 - 3 * E2**2 / 64 - 5 * E2**3 / 256))
    e1 = (1 - math.sqrt(1 - E2)) / (1 + math.sqrt(1 - E2))
    phi1 = (
        mu
        + (3 * e1 / 2 - 27 * e1**3 / 32) * np.sin(2 * mu)
        + (21 * e1**2 / 16 - 55 * e1**4 / 32) * np.sin(4 * mu)
        + (151 * e1**3 / 96) * np.sin(6 * mu)
        + (1097 * e1**4 / 512) * np.sin(8 * mu)
    )
    ep2 = E2 / (1 - E2)
    c1 = ep2 * np.cos(phi1) ** 2
    t1 = np.tan(phi1) ** 2
    n1 = A / np.sqrt(1 - E2 * np.sin(phi1) ** 2)
    r1 = A * (1 - E2) / (1 - E2 * np.sin(phi1) ** 2) ** 1.5
    d = x / (n1 * K0)
    lat = phi1 - (n1 * np.tan(phi1) / r1) * (
        d**2 / 2
        - (5 + 3 * t1 + 10 * c1 - 4 * c1**2 - 9 * ep2) * d**4 / 24
        + (61 + 90 * t1 + 298 * c1 + 45 * t1**2 - 252 * ep2 - 3 * c1**2) * d**6 / 720
    )
    lon = LON0 + (
        d
        - (1 + 2 * t1 + c1) * d**3 / 6
        + (5 - 2 * c1 + 28 * t1 - 3 * c1**2 + 8 * ep2 + 24 * t1**2) * d**5 / 120
    ) / np.cos(phi1)
    return np.degrees(lon), np.degrees(lat)


def merc_y(lat_deg):
    lat = np.radians(lat_deg)
    return np.log(np.tan(math.pi / 4 + lat / 2))


def inv_merc_y(y):
    return np.degrees(2.0 * np.arctan(np.exp(y)) - math.pi / 2)


def height_to_normal_opengl(h: np.ndarray, strength: float = 1.0) -> np.ndarray:
    """单通道高度图 -> OpenGL 切线空间法线贴图 (uint8 RGB, Y+向上)。"""
    gx = cv2.Sobel(h.astype(np.float32), cv2.CV_32F, 1, 0, ksize=3) * strength
    gy = cv2.Sobel(h.astype(np.float32), cv2.CV_32F, 0, 1, ksize=3) * strength
    # 图像坐标系 y 向下，OpenGL 纹理 V 向上，故 ny = +gy
    nx = -gx
    ny = gy
    nz = np.ones_like(nx, dtype=np.float32)
    norm = np.sqrt(nx * nx + ny * ny + nz * nz) + 1e-8
    nx /= norm
    ny /= norm
    nz /= norm
    out = np.empty((*h.shape, 3), dtype=np.uint8)
    out[:, :, 0] = np.clip((nx * 0.5 + 0.5) * 255.0, 0, 255).astype(np.uint8)
    out[:, :, 1] = np.clip((ny * 0.5 + 0.5) * 255.0, 0, 255).astype(np.uint8)
    out[:, :, 2] = np.clip((nz * 0.5 + 0.5) * 255.0, 0, 255).astype(np.uint8)
    return out


def compute_sky_view_ao(elev_m: np.ndarray, cell_m: float, radius_px: int = 10) -> np.ndarray:
    """基于真实 DEM 的多方向地平仰角 Sky-View Factor 环境光遮蔽 (0.45..1.0)。"""
    h, w = elev_m.shape
    z = elev_m.astype(np.float32)
    occ = np.zeros((h, w), dtype=np.float32)
    angles = np.linspace(0, 2 * math.pi, 16, endpoint=False)
    radii = [1, 2, 4, 7, radius_px]
    for ang in angles:
        dx = math.cos(ang)
        dy = math.sin(ang)
        max_slope = np.zeros((h, w), dtype=np.float32)
        for r in radii:
            sx = int(round(dx * r))
            sy = int(round(dy * r))
            if sx == 0 and sy == 0:
                continue
            shifted = np.roll(np.roll(z, -sy, axis=0), -sx, axis=1)
            dist = math.hypot(sx, sy) * cell_m
            slope = (shifted - z) / max(1.0, dist)
            max_slope = np.maximum(max_slope, slope)
        # 地平角对应的遮蔽量 sin(atan(slope))
        occ += max_slope / np.sqrt(1.0 + max_slope * max_slope)
    occ /= len(angles)
    # 适度增强沟谷/采坑的立体感，保留自然不过黑
    ao = np.clip(1.0 - occ * 1.45, 0.42, 1.0)
    # 边缘平滑防 roll 伪影
    ao[:radius_px, :] = np.maximum(ao[:radius_px, :], 0.85)
    ao[-radius_px:, :] = np.maximum(ao[-radius_px:, :], 0.85)
    ao[:, :radius_px] = np.maximum(ao[:, :radius_px], 0.85)
    ao[:, -radius_px:] = np.maximum(ao[:, -radius_px:], 0.85)
    return cv2.GaussianBlur(ao, (5, 5), 0)


def prepare_terrain_and_imagery():
    meta = json.loads((DATA / "dem_grid.json").read_text(encoding="utf-8"))
    grid = np.asarray(meta["grid"], dtype=np.float64)
    gh, gw = grid.shape
    w, s, e, n = meta["utm_bounds"]
    W, H = e - w, n - s
    cx, cy = (w + e) / 2.0, (s + n) / 2.0

    img_meta = json.loads((DATA / "imagery_meta.json").read_text(encoding="utf-8"))
    IW, IS, IE, IN = img_meta["aoi_wgs84"]

    xs = np.linspace(w, e, gw)
    ys = np.linspace(n, s, gh)  # 行 0 在北
    eastings = np.repeat(xs[None, :], gh, axis=0)
    northings = np.repeat(ys[:, None], gw, axis=1)

    def lonlat_to_local(lon, lat):
        x = (lon - (IW + IE) / 2) * 111320.0 * math.cos(math.radians((IS + IN) / 2))
        y = (lat - (IS + IN) / 2) * 110574.0
        return x, y

    ccx0, ccy0 = lonlat_to_local(CORE_LON0, CORE_LAT0)
    ccx1, ccy1 = lonlat_to_local(CORE_LON1, CORE_LAT1)
    ci0 = max(0, int((ccx0 + W / 2) / W * (gw - 1)) - 2)
    ci1 = min(gw, int((ccx1 + W / 2) / W * (gw - 1)) + 3)
    cj0 = max(0, int((H / 2 - ccy1) / H * (gh - 1)) - 2)
    cj1 = min(gh, int((H / 2 - ccy0) / H * (gh - 1)) + 3)

    grid_c = grid[cj0:cj1, ci0:ci1]
    e0, e1 = float(xs[ci0]), float(xs[ci1 - 1])
    n1, n0 = float(ys[cj0]), float(ys[cj1 - 1])  # n1 北, n0 南

    # 将 30m DEM 双三次平滑上采样到 ~14m 网格（约 260x220，曲面丝滑无锯齿且 WebGL 轻量）
    sub_w = int(round((e1 - e0) / 14.0)) + 1
    sub_h = int(round((n1 - n0) / 14.0)) + 1
    grid_hi = cv2.resize(grid_c.astype(np.float32), (sub_w, sub_h), interpolation=cv2.INTER_CUBIC).astype(np.float64)
    # 轻微高斯平滑去除 30m 采样阶梯，同时保留采坑和山脊高程
    grid_hi = cv2.GaussianBlur(grid_hi.astype(np.float32), (3, 3), 0.7).astype(np.float64)

    g_min = float(grid.min())
    elev_hi = (grid_hi - g_min) * Z_EXAG + g_min

    # 保存核心高分地形元数据
    core_meta = {
        "aoi_wgs84": [CORE_LON0, CORE_LAT0, CORE_LON1, CORE_LAT1],
        "full_utm_center": [cx, cy],
        "full_imagery_wgs84": [IW, IS, IE, IN],
        "core_utm_bounds": [e0, n0, e1, n1],
        "width": sub_w,
        "height": sub_h,
        "global_dem_min": g_min,
        "z_exag": Z_EXAG,
        "elev_min": float(elev_hi.min()),
        "elev_max": float(elev_hi.max()),
        "grid_m": np.round(grid_hi, 2).tolist(),
    }
    (PBR / "core_terrain_meta.json").write_text(json.dumps(core_meta), encoding="utf-8")
    print(f"[pbr] 核心平滑 DEM: {sub_w}x{sub_h} ({(e1-e0):.0f}x{(n1-n0):.0f} m), 高程 {grid_hi.min():.1f}-{grid_hi.max():.1f} m (Z_EXAG={Z_EXAG})")

    # ---------------------------------------------------------------- 精确重采样 4096x4096 核心区正射底图
    # 地形 UV (u=0..1 从西到东, v=0..1 从南到北 -> 图像行 0 为北即 v=1)
    src_img_path = DATA / "imagery.png" if (DATA / "imagery.png").exists() else DATA / "imagery.jpg"
    print(f"[pbr] 读取无损正射底图: {src_img_path.name} …")
    im_full = np.asarray(Image.open(src_img_path).convert("RGB"))
    ih, iw = im_full.shape[:2]
    mv_n, mv_s = float(merc_y(IN)), float(merc_y(IS))

    TEX_SZ = 4096
    txs = np.linspace(e0, e1, TEX_SZ, dtype=np.float64)
    tys = np.linspace(n1, n0, TEX_SZ, dtype=np.float64)  # 行 0 在北
    te, tn = np.meshgrid(txs, tys)
    tlon, tlat = utm_to_lonlat(te, tn)
    map_x = ((tlon - IW) / (IE - IW) * (iw - 1)).astype(np.float32)
    map_y = ((mv_n - merc_y(tlat)) / (mv_n - mv_s) * (ih - 1)).astype(np.float32)
    core_rgb = cv2.remap(im_full, map_x, map_y, interpolation=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
    del im_full, te, tn

    # 真实三期 Sentinel-2 SCL 投影到 2048x2048 网格，用于水体确认与地表粗糙度先验
    PBR_SZ = 2048
    scl_water = np.zeros((PBR_SZ, PBR_SZ), dtype=np.uint8)
    scl_veg = np.zeros((PBR_SZ, PBR_SZ), dtype=np.uint8)
    dst_tf = from_bounds(e0, n0, e1, n1, PBR_SZ, PBR_SZ)
    for dt in ("20231102", "20251121", "20261111"):
        p = ROOT / "data" / "yantai_rs" / "terrain" / "p07" / "v20261210_02" / f"scl_{dt}.cog.tif"
        if not p.exists():
            continue
        with rasterio.open(p) as src:
            arr = np.zeros((PBR_SZ, PBR_SZ), dtype=np.uint8)
            reproject(
                source=rasterio.band(src, 1),
                destination=arr,
                src_transform=src.transform,
                src_crs=src.crs,
                dst_transform=dst_tf,
                dst_crs=CRS.from_epsg(32651),
                resampling=Resampling.nearest,
            )
            scl_water += (arr == 6).astype(np.uint8)
            scl_veg += (arr == 4).astype(np.uint8)

    rgb2k = cv2.resize(core_rgb, (PBR_SZ, PBR_SZ), interpolation=cv2.INTER_AREA)
    hsv2k = cv2.cvtColor(rgb2k, cv2.COLOR_RGB2HSV)
    gray2k = cv2.cvtColor(rgb2k, cv2.COLOR_RGB2GRAY).astype(np.float32)

    # ---------------------------------------------------------------- 1) 真实水体提取（SCL 区域门控 + 0.5m 高清影像丝滑岸线，无 10m 锯齿）
    scl_seed = cv2.dilate((scl_water >= 1).astype(np.uint8), np.ones((21, 21), np.uint8), iterations=1)
    r2, g2, b2 = rgb2k[:, :, 0].astype(np.float32), rgb2k[:, :, 1].astype(np.float32), rgb2k[:, :, 2].astype(np.float32)
    lap2 = cv2.GaussianBlur(np.abs(cv2.Laplacian(gray2k, cv2.CV_32F)), (9, 9), 0)
    # 先对 2K 影像做轻微双边滤波，再基于真实光学反射率分割光滑水体
    rgb_smooth = cv2.GaussianBlur(rgb2k, (5, 5), 1.2)
    hsv_s = cv2.cvtColor(rgb_smooth, cv2.COLOR_RGB2HSV)
    rs, gs, bs = rgb_smooth[:, :, 0].astype(np.float32), rgb_smooth[:, :, 1].astype(np.float32), rgb_smooth[:, :, 2].astype(np.float32)
    rgb_water_cand = (
        (hsv_s[:, :, 2] < 126)
        & (lap2 < 11.0)
        & (gs >= rs * 0.88)
        & ((bs >= rs * 0.70) | (hsv_s[:, :, 2] < 80))
    ).astype(np.uint8)
    # 仅保留与 Sentinel-2 实测水体区域重叠的 0.5m 光滑水体连通域（杜绝 10m 方块锯齿）
    n_rc, lab_rc = cv2.connectedComponents(rgb_water_cand, 8)
    water_mask = np.zeros_like(rgb_water_cand)
    overlap_labels = np.unique(lab_rc[(rgb_water_cand > 0) & (scl_seed > 0)])
    for lbl in overlap_labels:
        if lbl > 0:
            water_mask[lab_rc == lbl] = 1
    # 高斯平滑掩膜二值化，得到自然圆润岸线
    water_mask = cv2.morphologyEx(water_mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)), iterations=1)
    water_mask = cv2.morphologyEx(water_mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)), iterations=1)
    water_mask = (cv2.GaussianBlur(water_mask.astype(np.float32), (9, 9), 2.2) >= 0.48).astype(np.uint8)

    def chaikin_smooth(pts: np.ndarray, iters: int = 2) -> np.ndarray:
        """闭合多边形 Chaikin 切角平滑，彻底消除像素折线感。"""
        p = pts.astype(np.float64)
        for _ in range(iters):
            q0 = 0.75 * p + 0.25 * np.roll(p, -1, axis=0)
            q1 = 0.25 * p + 0.75 * np.roll(p, -1, axis=0)
            out = np.empty((len(p) * 2, 2), dtype=np.float64)
            out[0::2] = q0
            out[1::2] = q1
            p = out
        return p

    # 过滤掉过小噪声斑块（< 380 m²）
    px_m_x = (e1 - e0) / PBR_SZ
    px_m_y = (n1 - n0) / PBR_SZ
    px_area = px_m_x * px_m_y
    n_cc, lab_w, st_w, _ = cv2.connectedComponentsWithStats(water_mask, 8)
    clean_water = np.zeros_like(water_mask)
    water_features = []
    elev2k = cv2.resize(elev_hi.astype(np.float32), (PBR_SZ, PBR_SZ), interpolation=cv2.INTER_CUBIC)
    for i in range(1, n_cc):
        area_m2 = float(st_w[i, cv2.CC_STAT_AREA]) * px_area
        if area_m2 < 380.0:
            continue
        comp = (lab_w == i).astype(np.uint8)
        clean_water |= comp
        cnts, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not cnts:
            continue
        cnt = max(cnts, key=cv2.contourArea)
        eps = max(1.8, 0.003 * cv2.arcLength(cnt, True))
        approx = cv2.approxPolyDP(cnt, eps, True)
        if len(approx) < 4:
            continue
        pts_px = chaikin_smooth(approx.reshape(-1, 2), iters=2)
        ux = e0 + (pts_px[:, 0] / (PBR_SZ - 1)) * (e1 - e0)
        uy = n1 - (pts_px[:, 1] / (PBR_SZ - 1)) * (n1 - n0)
        lons_w, lats_w = utm_to_lonlat(ux, uy)
        ring = [[round(float(lo), 7), round(float(la), 7)] for lo, la in zip(lons_w, lats_w)]
        ring.append(ring[0])
        z_med = float(np.percentile(elev2k[comp > 0], 30))
        water_features.append({
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [ring]},
            "properties": {
                "id": f"W{len(water_features)+1:03d}",
                "area_m2": round(area_m2, 1),
                "elev_exag_m": round(z_med, 2),
                "source": "Sentinel2_SCL+Esri_0.5m",
            },
        })
    (PBR / "water_extracted.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "features": water_features}, ensure_ascii=False),
        encoding="utf-8",
    )
    # 在真实水体内部轻微下切 DEM 水盆（-2.4m 高斯过渡），使水面自然嵌入岸线不悬浮
    w_dem = cv2.resize(clean_water.astype(np.float32), (sub_w, sub_h), interpolation=cv2.INTER_AREA)
    w_dem = cv2.GaussianBlur(w_dem, (5, 5), 1.0)
    grid_hi = grid_hi - (w_dem * (2.4 / Z_EXAG))
    elev_hi = (grid_hi - g_min) * Z_EXAG + g_min
    core_meta["grid_m"] = np.round(grid_hi, 2).tolist()
    core_meta["elev_min"] = float(elev_hi.min())
    core_meta["elev_max"] = float(elev_hi.max())
    (PBR / "core_terrain_meta.json").write_text(json.dumps(core_meta), encoding="utf-8")
    print(f"[pbr] 真实水体: {len(water_features)} 处，总面积 {sum(f['properties']['area_m2'] for f in water_features)/1e4:.2f} ha（已平滑岸线并下切水盆）")

    # ---------------------------------------------------------------- 2) 建筑占地掩膜（用于排斥林木 + 烘焙地面接触阴影 AO）
    bdata = json.loads((DATA / "buildings_extracted.geojson").read_text(encoding="utf-8"))
    bld_mask = np.zeros((PBR_SZ, PBR_SZ), dtype=np.uint8)
    for feat in bdata.get("features", []):
        g = feat.get("geometry") or {}
        if g.get("type") != "Polygon":
            continue
        ring = g["coordinates"][0]
        lons_r = np.array([p[0] for p in ring], dtype=np.float64)
        lats_r = np.array([p[1] for p in ring], dtype=np.float64)
        # 近似转换到核心 UTM 像素
        # 先转局部米，再映射回 UTM
        bx = (lons_r - (IW + IE) / 2) * 111320.0 * math.cos(math.radians((IS + IN) / 2)) + cx
        by = (lats_r - (IS + IN) / 2) * 110574.0 + cy
        px = np.round((bx - e0) / (e1 - e0) * (PBR_SZ - 1)).astype(np.int32)
        py = np.round((n1 - by) / (n1 - n0) * (PBR_SZ - 1)).astype(np.int32)
        poly = np.column_stack([px, py])
        cv2.fillPoly(bld_mask, [poly], 255)

    # ---------------------------------------------------------------- 3) 真实林木/果园冠层提取（Esri 0.5m 深绿冠层 + 纹理滤波）
    exg = 2.0 * g2 - r2 - b2
    # 深绿林木/防风林/果园冠层：偏绿、较暗（区别于浅绿嫩田）、有一定局部冠层纹理
    local_std = cv2.GaussianBlur(gray2k * gray2k, (9, 9), 0) - cv2.GaussianBlur(gray2k, (9, 9), 0) ** 2
    local_std = np.sqrt(np.maximum(0.0, local_std))
    canopy = (
        (exg > 13.0)
        & (g2 > r2 * 1.05)
        & (g2 > b2 * 1.14)
        & (hsv2k[:, :, 2] >= 22)
        & (hsv2k[:, :, 2] <= 106)
        & (hsv2k[:, :, 1] >= 38)
        & (local_std >= 7.8)
    ).astype(np.uint8)
    # 剔除建筑（外扩 5m）、水体（外扩 6m）与极边缘
    excl = cv2.dilate((bld_mask > 0).astype(np.uint8), np.ones((7, 7), np.uint8), iterations=1)
    excl |= cv2.dilate(clean_water, np.ones((9, 9), np.uint8), iterations=1)
    canopy[excl > 0] = 0
    canopy[:16, :] = canopy[-16:, :] = canopy[:, :16] = canopy[:, -16:] = 0
    canopy = cv2.morphologyEx(canopy, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8), iterations=1)

    # 距离变换 + 网格非极大采样，得到不重叠的真实树木点位
    dist_map = cv2.distanceTransform(canopy, cv2.DIST_L2, 3)
    # 采样步长约 9px (~15m) -> 约 1800~2600 棵树，密度自然、体量轻快
    stride = 8
    rng = np.random.default_rng(20261215)
    trees = []
    occupied = np.zeros((PBR_SZ // 4 + 1, PBR_SZ // 4 + 1), dtype=np.uint8)
    cand_coords = []
    for py in range(stride, PBR_SZ - stride, stride):
        for px in range(stride, PBR_SZ - stride, stride):
            patch = dist_map[py - 3 : py + 4, px - 3 : px + 4]
            mval = float(patch.max())
            if mval < 1.8:
                continue
            iy, ix = np.unravel_index(int(np.argmax(patch)), patch.shape)
            cy_p = py - 3 + iy
            cx_p = px - 3 + ix
            cand_coords.append((mval, cx_p, cy_p))
    # 优先大冠层，上限 2200 棵
    cand_coords.sort(key=lambda t: -t[0])
    for mval, cx_p, cy_p in cand_coords:
        if len(trees) >= 2200:
            break
        ox, oy = cx_p // 4, cy_p // 4
        if occupied[oy, ox]:
            continue
        # 标记周边 1 格防重叠
        occupied[max(0, oy - 1) : oy + 2, max(0, ox - 1) : ox + 2] = 1
        ux = e0 + (cx_p / (PBR_SZ - 1)) * (e1 - e0)
        uy = n1 - (cy_p / (PBR_SZ - 1)) * (n1 - n0)
        lo, la = utm_to_lonlat(np.array([ux]), np.array([uy]))
        # 按实际冠层半径映射更自然写实的树木尺度 (半径 2.4~5.0m, 树高 4.2~9.2m)
        rad = float(np.clip(mval * px_m_x * 0.72, 2.4, 5.0))
        jit = float(rng.uniform(0.84, 1.18))
        h_m = float(np.clip(rad * 1.55 * jit, 4.2, 9.2))
        rgb_px = rgb2k[max(0, cy_p - 2) : cy_p + 3, max(0, cx_p - 2) : cx_p + 3].mean(axis=(0, 1))
        lum = float(rgb_px.mean())
        kind = "pine" if lum < 64 else ("orchard" if rgb_px[0] > rgb_px[2] * 1.30 else "broadleaf")
        trees.append({
            "lon": round(float(lo[0]), 7),
            "lat": round(float(la[0]), 7),
            "utm_x": round(float(ux), 2),
            "utm_y": round(float(uy), 2),
            "radius_m": round(rad * jit, 2),
            "height_m": round(h_m, 2),
            "kind": kind,
            "rot": round(float(rng.uniform(0, 2 * math.pi)), 3),
        })
    (PBR / "trees_extracted.json").write_text(json.dumps({"count": len(trees), "trees": trees}), encoding="utf-8")
    kind_cnt = {}
    for t in trees:
        kind_cnt[t["kind"]] = kind_cnt.get(t["kind"], 0) + 1
    print(f"[pbr] 真实林木冠层: {len(trees)} 棵 ({kind_cnt})")

    # ---------------------------------------------------------------- 4) 地形 PBR 贴图套装（Albedo + Normal + ORM）
    # 4a. Albedo 校色：自然电影级物理反照率（压实过亮泛白薄雾，保留厚重农田与岩土层次）
    lab = cv2.cvtColor(core_rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
    L = lab[:, :, 0]
    p2, p99 = np.percentile(L, 1.0), np.percentile(L, 99.4)
    L_norm = np.clip((L - p2) / max(1.0, p99 - p2), 0.0, 1.0)
    # 物理反照率压缩（避免漫反射白斑过曝），中暗部沉稳、高光柔和收敛
    L_cal = np.power(L_norm, 1.24) * 204.0 + 10.0
    lab[:, :, 0] = np.clip(L_cal, 0, 255)
    # 提升自然色彩饱满度（+20%），让胶东绿野、红瓦村落与灰白采石岩壁区分清晰
    lab[:, :, 1] = np.clip((lab[:, :, 1] - 128.0) * 1.20 + 128.0, 0, 255)
    lab[:, :, 2] = np.clip((lab[:, :, 2] - 128.0) * 1.20 + 128.0, 0, 255)
    albedo = cv2.cvtColor(lab.astype(np.uint8), cv2.COLOR_LAB2RGB)

    # 轻微锐化（Unsharp Mask）提升 0.5m 道路/采坑台阶清晰度
    blur_a = cv2.GaussianBlur(albedo, (0, 0), 1.1)
    albedo = cv2.addWeighted(albedo, 1.16, blur_a, -0.16, 0)

    # 在水体区域微微加深通透深青蓝底色
    w4k = cv2.resize(clean_water, (TEX_SZ, TEX_SZ), interpolation=cv2.INTER_LINEAR)
    w4k_f = cv2.GaussianBlur(w4k.astype(np.float32), (11, 11), 0)[:, :, None]
    water_tint = np.array([20.0, 48.0, 62.0], dtype=np.float32)
    albedo = np.clip(albedo.astype(np.float32) * (1.0 - 0.50 * w4k_f) + water_tint * (0.50 * w4k_f), 0, 255).astype(np.uint8)

    # 建筑底脚轻微柔和接触阴影烘焙到 Albedo
    bld_ao_2k = cv2.GaussianBlur((bld_mask > 0).astype(np.float32), (15, 15), 4.0)
    bld_ao_4k = cv2.resize(bld_ao_2k, (TEX_SZ, TEX_SZ), interpolation=cv2.INTER_LINEAR)[:, :, None]
    albedo = np.clip(albedo.astype(np.float32) * (1.0 - 0.16 * bld_ao_4k), 0, 255).astype(np.uint8)

    Image.fromarray(albedo).save(PBR / "T_Terrain_Albedo.jpg", quality=82, optimize=True)
    print(f"[pbr] T_Terrain_Albedo.jpg ({(PBR / 'T_Terrain_Albedo.jpg').stat().st_size / 1e6:.2f} MB)")

    # 4b. Normal Map (1024x1024 OpenGL Y+，体积轻量且无高频噪点闪烁)
    gray_f = gray2k / 255.0
    hp = gray_f - cv2.GaussianBlur(gray_f, (0, 0), 3.0)
    bare_rock = np.clip((gray_f - 0.35) * 2.2, 0.0, 1.0) * np.clip((15.0 - exg) / 25.0, 0.25, 1.0)
    relief_weight = (0.50 + 1.25 * bare_rock) * (1.0 - cv2.GaussianBlur(clean_water.astype(np.float32), (9, 9), 0))
    micro_h = hp * relief_weight
    normal_rgb = height_to_normal_opengl(micro_h, strength=1.75)
    Image.fromarray(normal_rgb).resize((1024, 1024), Image.LANCZOS).save(PBR / "T_Terrain_Normal.png", optimize=True)
    print(f"[pbr] T_Terrain_Normal.png ({(PBR / 'T_Terrain_Normal.png').stat().st_size / 1e6:.2f} MB)")

    # 4c. ORM Map (1024x1024 glTF 标准: R=AO, G=Roughness, B=Metallic=0)
    elev512 = cv2.resize(elev_hi.astype(np.float32), (512, 512), interpolation=cv2.INTER_CUBIC)
    svf_ao = compute_sky_view_ao(elev512, cell_m=(e1 - e0) / 512.0, radius_px=12)
    ao2k = cv2.resize(svf_ao, (PBR_SZ, PBR_SZ), interpolation=cv2.INTER_CUBIC)
    canopy_ao = cv2.GaussianBlur(canopy.astype(np.float32), (13, 13), 3.0)
    ao2k = np.clip(ao2k * (1.0 - 0.36 * bld_ao_2k) * (1.0 - 0.16 * canopy_ao), 0.34, 1.0)

    rough = np.full((PBR_SZ, PBR_SZ), 0.91, dtype=np.float32)
    paved = ((hsv2k[:, :, 1] < 38) & (hsv2k[:, :, 2] > 145)).astype(np.float32)
    paved = cv2.GaussianBlur(paved, (5, 5), 0)
    rough = rough * (1.0 - 0.28 * paved) + 0.65 * (0.28 * paved)
    rough = rough - 0.08 * bare_rock
    w_soft = cv2.GaussianBlur(clean_water.astype(np.float32), (5, 5), 0)
    rough = rough * (1.0 - w_soft) + 0.10 * w_soft
    rough = np.clip(rough, 0.08, 0.97)

    orm = np.zeros((PBR_SZ, PBR_SZ, 3), dtype=np.uint8)
    orm[:, :, 0] = np.clip(ao2k * 255.0, 0, 255).astype(np.uint8)
    orm[:, :, 1] = np.clip(rough * 255.0, 0, 255).astype(np.uint8)
    orm[:, :, 2] = 0
    Image.fromarray(orm).resize((1024, 1024), Image.LANCZOS).save(PBR / "T_Terrain_ORM.png", optimize=True)
    print(f"[pbr] T_Terrain_ORM.png ({(PBR / 'T_Terrain_ORM.png').stat().st_size / 1e6:.2f} MB)")


def generate_architectural_textures():
    """程序化烘焙高质量可无缝平铺的建筑立面、屋顶瓦、地质剖面与水面法线贴图。"""
    rng = np.random.default_rng(42)

    # -------------------------------- 1. 住宅立面 PBR（1024x1024，映射到 12m宽 x 6m高 两层立面）
    S = 1024
    # 微粒灰泥基底（温暖柔和的建筑米灰，非刺眼纯白）
    noise1 = cv2.GaussianBlur(rng.normal(0, 1, (S, S)).astype(np.float32), (0, 0), 1.5)
    noise2 = cv2.GaussianBlur(rng.normal(0, 1, (S, S)).astype(np.float32), (0, 0), 9.0)
    plaster = 214.0 + noise1 * 5.0 + noise2 * 6.5

    wall_alb = np.stack([plaster, plaster * 0.985, plaster * 0.955], axis=-1)
    wall_h = np.full((S, S), 0.55, dtype=np.float32) + noise1 * 0.015
    wall_rough = np.full((S, S), 0.84, dtype=np.float32) + noise2 * 0.04
    wall_ao = np.ones((S, S), dtype=np.float32)

    # 底部石材/水泥勒脚（底 14% 高度，图像底部 y=S*0.86..S）
    plinth_y = int(S * 0.85)
    wall_alb[plinth_y:, :, :] *= np.array([0.62, 0.63, 0.65], dtype=np.float32)
    wall_h[plinth_y:, :] += 0.05
    wall_rough[plinth_y:, :] = 0.90
    # 勒脚顶部渐变接触阴影 + 底部接地微暗
    for y in range(plinth_y, S):
        t = (y - plinth_y) / max(1, S - plinth_y)
        wall_ao[y, :] *= (0.94 - 0.24 * t)
    # 檐口上方阴影（顶 8%）
    eave_y = int(S * 0.09)
    for y in range(0, eave_y):
        t = 1.0 - y / max(1, eave_y)
        wall_ao[y, :] *= (1.0 - 0.32 * t)
    # 细微层间腰线（中间 y=S*0.48）
    band_y = int(S * 0.48)
    wall_alb[band_y - 6 : band_y + 6, :, :] *= 0.90
    wall_h[band_y - 6 : band_y + 6, :] += 0.04

    # 规整暗玻璃窗户带（2 层 × 4 列）
    cols = 4
    col_w = S // cols
    for row_y0, row_y1 in ((int(S * 0.17), int(S * 0.39)), (int(S * 0.56), int(S * 0.77))):
        for c in range(cols):
            wx0 = c * col_w + int(col_w * 0.24)
            wx1 = c * col_w + int(col_w * 0.76)
            # 窗框外圈（浅灰铝框）
            wall_alb[row_y0 - 6 : row_y1 + 6, wx0 - 6 : wx1 + 6, :] = [148, 152, 158]
            wall_h[row_y0 - 6 : row_y1 + 6, wx0 - 6 : wx1 + 6] = 0.48
            # 窗台底托（微凸）
            wall_alb[row_y1 + 4 : row_y1 + 14, wx0 - 10 : wx1 + 10, :] = [176, 174, 170]
            wall_h[row_y1 + 4 : row_y1 + 14, wx0 - 10 : wx1 + 10] = 0.68
            # 深蓝灰玻璃凹陷（含微妙天空上下渐变）
            gh_w = row_y1 - row_y0
            grad = np.linspace(0.0, 1.0, gh_w, dtype=np.float32)[:, None, None]
            glass = np.array([42.0, 56.0, 72.0]) * (1.0 - grad) + np.array([22.0, 30.0, 42.0]) * grad
            wall_alb[row_y0:row_y1, wx0:wx1, :] = glass
            wall_h[row_y0:row_y1, wx0:wx1] = 0.18
            wall_rough[row_y0:row_y1, wx0:wx1] = 0.14
            wall_ao[row_y0:row_y1, wx0:wx1] = 0.72
            # 中梃竖框
            mid_x = (wx0 + wx1) // 2
            wall_alb[row_y0:row_y1, mid_x - 3 : mid_x + 3, :] = [138, 142, 148]
            wall_rough[row_y0:row_y1, mid_x - 3 : mid_x + 3] = 0.45

    wall_alb = np.clip(wall_alb, 0, 255).astype(np.uint8)
    Image.fromarray(wall_alb).save(PBR / "T_Wall_Res_Albedo.jpg", quality=92)
    # 生成三种真实暖白/暖米/沙岩色温立面，保证 glTF 直接导出纯贴图无节点丢失
    im_f = wall_alb.astype(np.float32)
    lum_w = im_f.mean(axis=2, keepdims=True)
    is_w = np.clip((lum_w - 110.0) / 50.0, 0.0, 1.0)
    for fname, mult in (
        ("T_Wall_White.jpg", (1.02, 1.00, 0.96)),
        ("T_Wall_Beige.jpg", (0.98, 0.91, 0.80)),
        ("T_Wall_Warm.jpg", (0.94, 0.89, 0.83)),
    ):
        m = np.array(mult, dtype=np.float32)[None, None, :]
        out_w = im_f * (1.0 - is_w) + (im_f * m) * is_w
        Image.fromarray(np.clip(out_w, 0, 255).astype(np.uint8)).save(PBR / fname, quality=91)
    Image.fromarray(height_to_normal_opengl(wall_h, strength=2.6)).save(PBR / "T_Wall_Res_Normal.png", optimize=True)
    orm_w = np.zeros((S, S, 3), dtype=np.uint8)
    orm_w[:, :, 0] = np.clip(wall_ao * 255, 0, 255).astype(np.uint8)
    orm_w[:, :, 1] = np.clip(wall_rough * 255, 0, 255).astype(np.uint8)
    Image.fromarray(orm_w).save(PBR / "T_Wall_Res_ORM.png", optimize=True)

    # -------------------------------- 2. 工业厂房压型彩钢/混凝土立面 (512x512)
    S2 = 512
    xs_r = np.linspace(0, 2 * math.pi * 32, S2, dtype=np.float32)
    rib = (np.sin(xs_r) * 0.5 + 0.5)[None, :].repeat(S2, axis=0)
    ind_alb = np.zeros((S2, S2, 3), dtype=np.float32)
    ind_alb[:, :, 0] = 164 + rib * 14
    ind_alb[:, :, 1] = 170 + rib * 14
    ind_alb[:, :, 2] = 178 + rib * 14
    ind_h = 0.5 + rib * 0.18
    ind_rough = np.full((S2, S2), 0.58, dtype=np.float32)
    ind_ao = np.ones((S2, S2), dtype=np.float32)
    # 高窗条带（上 22%..36%）
    ind_alb[int(S2 * 0.22) : int(S2 * 0.35), :, :] = [48, 60, 74]
    ind_h[int(S2 * 0.22) : int(S2 * 0.35), :] = 0.22
    ind_rough[int(S2 * 0.22) : int(S2 * 0.35), :] = 0.18
    # 底部混凝土墙裙（下 24%）
    ind_alb[int(S2 * 0.76) :, :, :] = [126, 128, 129]
    ind_h[int(S2 * 0.76) :, :] = 0.58
    ind_rough[int(S2 * 0.76) :, :] = 0.88
    for y in range(int(S2 * 0.76), S2):
        ind_ao[y, :] = 0.92 - 0.26 * (y - S2 * 0.76) / (S2 * 0.24)
    Image.fromarray(np.clip(ind_alb, 0, 255).astype(np.uint8)).save(PBR / "T_Wall_Ind_Albedo.jpg", quality=92)
    Image.fromarray(height_to_normal_opengl(ind_h, strength=2.2)).save(PBR / "T_Wall_Ind_Normal.png", optimize=True)
    orm_i = np.zeros((S2, S2, 3), dtype=np.uint8)
    orm_i[:, :, 0] = np.clip(ind_ao * 255, 0, 255).astype(np.uint8)
    orm_i[:, :, 1] = np.clip(ind_rough * 255, 0, 255).astype(np.uint8)
    Image.fromarray(orm_i).save(PBR / "T_Wall_Ind_ORM.png", optimize=True)

    # -------------------------------- 3. 屋顶瓦片 & 彩钢压型板法线 (512x512)
    u_tile = np.linspace(0, 2 * math.pi * 24, S2, dtype=np.float32)
    v_tile = np.linspace(0, 2 * math.pi * 14, S2, dtype=np.float32)
    tile_rib = (np.sin(u_tile)[None, :] * 0.5 + 0.5)
    tile_lap = ((v_tile % (2 * math.pi)) / (2 * math.pi))[:, None]
    tile_noise = cv2.GaussianBlur(rng.normal(0, 0.04, (S2, S2)).astype(np.float32), (0, 0), 1.2)
    tile_h = tile_rib * 0.65 + tile_lap * 0.35 + tile_noise
    Image.fromarray(height_to_normal_opengl(tile_h, strength=2.4)).save(PBR / "T_Roof_Tile_Normal.png", optimize=True)

    metal_h = (np.sin(np.linspace(0, 2 * math.pi * 30, S2, dtype=np.float32))[None, :] * 0.5 + 0.5).repeat(S2, axis=0)
    Image.fromarray(height_to_normal_opengl(metal_h, strength=2.0)).save(PBR / "T_Roof_Metal_Normal.png", optimize=True)

    # -------------------------------- 4. 沙盘地质剖面侧壁 PBR（2048x512，水平无缝平铺）
    SW, SH = 2048, 512
    # 水平波浪扰动（周期无缝）
    x_ang = np.linspace(0, 2 * math.pi, SW, endpoint=False, dtype=np.float32)
    wave1 = 10.0 * np.sin(x_ang * 3.0) + 6.0 * np.cos(x_ang * 7.0 + 0.8) + 3.0 * np.sin(x_ang * 17.0)
    wave2 = 14.0 * np.sin(x_ang * 2.0 + 1.4) + 7.0 * np.sin(x_ang * 9.0)
    yy = np.arange(SH, dtype=np.float32)[:, None]

    # 精细岩层噪点
    gn1 = cv2.GaussianBlur(rng.normal(0, 1, (SH, SW)).astype(np.float32), (0, 0), 1.6)
    gn2 = cv2.GaussianBlur(rng.normal(0, 1, (SH, SW)).astype(np.float32), (0, 0), 6.0)

    # 四层胶东花岗岩区地质剖面：表土(0..10%) -> 残坡积棕土(10..28%) -> 风化花岗岩(28..62%) -> 深灰基岩(62..100%)
    y_norm = (yy + wave1[None, :] * 0.35) / SH
    y_norm2 = (yy + wave2[None, :] * 0.55) / SH
    strata = np.zeros((SH, SW, 3), dtype=np.float32)
    c_top = np.array([76.0, 68.0, 56.0])
    c_reg = np.array([108.0, 92.0, 74.0])
    c_gra = np.array([86.0, 82.0, 78.0])
    c_bed = np.array([48.0, 52.0, 58.0])

    t1 = np.clip((y_norm - 0.06) / 0.06, 0.0, 1.0)[:, :, None]
    t2 = np.clip((y_norm2 - 0.24) / 0.09, 0.0, 1.0)[:, :, None]
    t3 = np.clip((y_norm2 - 0.58) / 0.12, 0.0, 1.0)[:, :, None]
    strata = c_top * (1 - t1) + c_reg * t1
    strata = strata * (1 - t2) + c_gra * t2
    strata = strata * (1 - t3) + c_bed * t3

    # 水平沉积细条纹 + 岩粒纹理
    band = np.sin(y_norm2 * 95.0) * 4.0 + gn1 * 6.5 + gn2 * 5.0
    strata += band[:, :, None]
    # 底部柔和暗角压重感
    bot_fade = np.clip(1.0 - np.maximum(0.0, (yy / SH - 0.72) / 0.28) * 0.35, 0.65, 1.0)
    strata *= bot_fade[:, :, None]

    # 建筑沙盘微标尺细线（高程等距刻度线，克制微弱）
    for frac in (0.33, 0.66):
        ly = int(SH * frac)
        strata[ly : ly + 2, :, :] = strata[ly : ly + 2, :, :] * 0.78 + np.array([110, 128, 138]) * 0.22

    Image.fromarray(np.clip(strata, 0, 255).astype(np.uint8)).save(PBR / "T_Strata_Albedo.jpg", quality=92)
    strata_h = 0.5 + band * 0.015 + (t2[:, :, 0] * 0.06)
    Image.fromarray(height_to_normal_opengl(strata_h, strength=1.8)).save(PBR / "T_Strata_Normal.png", optimize=True)

    # -------------------------------- 5. 水体微风波纹法线 (512x512 无缝)
    wx = np.linspace(0, 2 * math.pi, S2, endpoint=False, dtype=np.float32)
    wy = np.linspace(0, 2 * math.pi, S2, endpoint=False, dtype=np.float32)
    WX, WY = np.meshgrid(wx, wy)
    wh = (
        0.35 * np.sin(WX * 6 + WY * 4)
        + 0.25 * np.sin(WX * 13 - WY * 9 + 1.2)
        + 0.18 * np.cos(WX * 21 + WY * 17 + 0.5)
        + 0.12 * np.sin(WX * 31 - WY * 25 + 2.3)
    )
    Image.fromarray(height_to_normal_opengl(wh, strength=0.35)).save(PBR / "T_Water_Normal.png", optimize=True)
    print("[pbr] 建筑立面/瓦片/地质剖面/水面波纹 PBR 贴图生成完成")


if __name__ == "__main__":
    prepare_terrain_and_imagery()
    generate_architectural_textures()
    print("[pbr] 全部真实图层与 PBR 贴图准备就绪 ->", PBR)
