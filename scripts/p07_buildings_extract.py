"""从 P07 高清影像提取真实建筑轮廓，输出 Blender/网页可用的 GeoJSON。

思路不是凭空生成楼房：
1. 红/蓝屋顶在 0.45 m 影像上颜色稳定，先做颜色连通域 + 最小外接矩形；
2. 用 YOLOv8 建筑分割模型补灰白屋顶和厂房，低置信度结果必须与屋顶颜色重叠才保留；
3. 按面积、长宽比、实心度过滤，并合并跨瓦片重复框；
4. 高度按建筑面积和类型给出“估计层数”，屋顶颜色从影像采样；位置、轮廓、颜色来自真实影像。

用法：
  .venv/Scripts/python.exe scripts/p07_buildings_extract.py \
      --bbox 120.205 37.135 120.245 37.165 --out out/p07_3d/buildings_extracted.geojson
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
IMAGERY = ROOT / "out" / "p07_3d" / "imagery.jpg"
META = ROOT / "out" / "p07_3d" / "imagery_meta.json"
MODEL = ROOT / "_tmp" / "building_yolov8m.pt"

# 真实聚落范围（经纬度）：聚落外是农田/果园，不生成建筑
AOIS = [
    ("main_village", 120.2100, 37.1552, 120.2156, 37.1601),
    ("south_village", 120.2134, 37.1422, 120.2201, 37.1461),
    ("new_grid", 120.2210, 37.1509, 120.2256, 37.1537),
    ("east_grid", 120.2148, 37.1508, 120.2212, 37.1552),
    ("quarry_industry", 120.2344, 37.1411, 120.2388, 37.1440),
]


def merc_y(lat):
    lat = np.radians(lat)
    return np.log(np.tan(math.pi / 4 + lat / 2))


def inv_merc_y(y):
    return np.degrees(2 * np.arctan(np.exp(y)) - math.pi / 2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bbox", nargs=4, type=float, required=True,
                    metavar=("W", "S", "E", "N"))
    ap.add_argument("--out", default=str(ROOT / "out" / "p07_3d" / "buildings_extracted.geojson"))
    ap.add_argument("--preview", default=str(ROOT / "out" / "p07_3d" / "buildings_preview.jpg"))
    ap.add_argument("--conf", type=float, default=0.08)
    ap.add_argument("--tile", type=int, default=1024)
    ap.add_argument("--stride", type=int, default=768)
    ap.add_argument("--no-yolo", action="store_true")
    args = ap.parse_args()

    meta = json.loads(META.read_text(encoding="utf-8"))
    IW, IS, IE, IN = meta["aoi_wgs84"]
    iw, ih = meta["image_px"]
    W, S, E, N = args.bbox
    # 影像像素坐标：x 线性经度，y 线性墨卡托纬度
    x0 = int(round((W - IW) / (IE - IW) * iw))
    x1 = int(round((E - IW) / (IE - IW) * iw))
    my_n, my_s = merc_y(IN), merc_y(IS)
    y0 = int(round((my_n - merc_y(N)) / (my_n - my_s) * ih))
    y1 = int(round((my_n - merc_y(S)) / (my_n - my_s) * ih))
    x0, x1 = max(0, x0), min(iw, x1)
    y0, y1 = max(0, y0), min(ih, y1)
    print(f"[extract] bbox {args.bbox} -> px {x0},{y0} {x1},{y1} ({x1-x0}x{y1-y0})")

    im = Image.open(IMAGERY).convert("RGB").crop((x0, y0, x1, y1))
    Wpx, Hpx = im.size
    bgr = cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2BGR)
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    h, s, v = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    b, g, r = cv2.split(bgr)

    # 1) 红瓦 / 橙瓦 / 蓝色彩钢屋顶（覆盖胶东乡村红橙陶瓦与工业蓝顶）
    red = (((h < 22) | (h > 165)) & (s > 44) & (v > 48) & (r > g * 1.05)).astype(np.uint8)
    ochre_roof = ((h >= 10) & (h <= 26) & (s > 42) & (v > 85) & (r > g * 1.04) & (g > b * 1.08)).astype(np.uint8)
    blue = ((h > 90) & (h < 130) & (s > 45) & (v > 50) & (b > r * 1.06)).astype(np.uint8)
    roof_raw = (red | ochre_roof | blue) * 255
    roof = cv2.morphologyEx(roof_raw, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8), iterations=1)
    roof = cv2.morphologyEx(roof, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8), iterations=1)
    n, lab, stats, _ = cv2.connectedComponentsWithStats(roof, 8)

    def rect_of_component(i, relaxed=False):
        lx = int(stats[i, cv2.CC_STAT_LEFT])
        ly = int(stats[i, cv2.CC_STAT_TOP])
        lw = int(stats[i, cv2.CC_STAT_WIDTH])
        lh = int(stats[i, cv2.CC_STAT_HEIGHT])
        comp = (lab[ly : ly + lh, lx : lx + lw] == i).astype(np.uint8)
        cs, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not cs:
            return None
        c = max(cs, key=cv2.contourArea)
        ca = cv2.contourArea(c)
        (cx, cy), (rw, rh), ang = cv2.minAreaRect(c)
        cx += lx
        cy += ly
        if relaxed:
            if min(rw, rh) < 4 or max(rw, rh) > 260:
                return None
            if max(rw, rh) / max(1.0, min(rw, rh)) > 25:
                return None
            if ca / max(1.0, rw * rh) < 0.30:
                return None
        else:
            if min(rw, rh) < 6 or max(rw, rh) > 90:
                return None
            if max(rw, rh) / max(1.0, min(rw, rh)) > 4.0:
                return None
            if ca / max(1.0, rw * rh) < 0.58:
                return None
        return (cx, cy, rw, rh, ang, ca)

    roof_mask = roof > 0
    mpp = (E - W) * 111320 * math.cos(math.radians((S + N) / 2)) / Wpx
    ROW_AOIS = [a for a in AOIS if a[0] in ("new_grid", "east_grid")]

    def in_row_aoi(cx, cy):
        lon = W + (cx / Wpx) * (E - W)
        my = my_n + ((y0 + cy) / ih) * (my_s - my_n)
        lat = float(inv_merc_y(my))
        return any(w - 0.0008 <= lon <= e + 0.0008 and s - 0.0008 <= lat <= n + 0.0008
                   for _name, w, s, e, n in ROW_AOIS)

    # 2) 边缘轮廓矩形：成排房屋的屋面边界清晰，作为主提取器
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    gray = cv2.bilateralFilter(gray, 7, 60, 60)
    edges = cv2.Canny(gray, 45, 120)
    edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8), iterations=1)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    edge_rects = []
    for c in contours:
        ca = cv2.contourArea(c)
        (cx, cy), (rw, rh), ang = cv2.minAreaRect(c)
        relaxed = in_row_aoi(cx, cy)
        if relaxed:
            if ca < 100 or ca > 8000:
                continue
            if min(rw, rh) < 4 or max(rw, rh) > 260:
                continue
            if max(rw, rh) / max(1.0, min(rw, rh)) > 14:
                continue
            if ca / max(1.0, rw * rh) < 0.34:
                continue
        else:
            if ca < 60 or ca > 2500:
                continue
            if min(rw, rh) < 5 or max(rw, rh) > 90:
                continue
            if max(rw, rh) / max(1.0, min(rw, rh)) > 4.2:
                continue
            if ca / max(1.0, rw * rh) < 0.58:
                continue
        box = cv2.boxPoints(((cx, cy), (rw, rh), ang)).astype(np.int32)
        bx0 = max(0, int(box[:, 0].min()))
        by0 = max(0, int(box[:, 1].min()))
        bx1 = min(Wpx, int(box[:, 0].max()) + 1)
        by1 = min(Hpx, int(box[:, 1].max()) + 1)
        if bx1 <= bx0 or by1 <= by0:
            continue
        loc_box = box - np.array([bx0, by0], dtype=np.int32)
        m = np.zeros((by1 - by0, bx1 - bx0), np.uint8)
        cv2.fillPoly(m, [loc_box], 1)
        mask_bool = m > 0
        pix = bgr[by0:by1, bx0:bx1][mask_bool]
        if len(pix) < 15 or pix.mean() < (55 if relaxed else 62):
            continue
        frac = float((roof_mask[by0:by1, bx0:bx1] & mask_bool).sum()) / max(1, int(mask_bool.sum()))
        edge_rects.append(dict(cx=cx, cy=cy, w=rw, h=rh, ang=ang, src="row" if relaxed else "edge",
                               conf=1.0, roof_frac=frac))
    print(f"[extract] 边缘矩形 {len(edge_rects)}")

    roof_rects = []
    for i in range(1, n):
        area = int(stats[i, cv2.CC_STAT_AREA])
        scx = float(stats[i, cv2.CC_STAT_LEFT] + stats[i, cv2.CC_STAT_WIDTH] / 2)
        scy = float(stats[i, cv2.CC_STAT_TOP] + stats[i, cv2.CC_STAT_HEIGHT] / 2)
        relaxed = in_row_aoi(scx, scy)
        if relaxed:
            if area < 75 or area > 8000:
                continue
        elif area < 55 or area > 2000:
            continue
        rr = rect_of_component(i, relaxed)
        if rr:
            roof_rects.append((*rr, "row" if relaxed else "roof"))
    print(f"[extract] 屋顶颜色矩形 {len(roof_rects)}")

    # 2) YOLO 补灰白屋顶/厂房与规整排屋
    yolo_rects = []
    if not args.no_yolo and MODEL.exists():
        import torch
        from ultralytics import YOLO
        dev = 0 if torch.cuda.is_available() else "cpu"
        model = YOLO(str(MODEL))
        step, size = args.stride, args.tile
        for ty in range(0, Hpx, step):
            for tx in range(0, Wpx, step):
                crop = im.crop((tx, ty, min(tx + size, Wpx), min(ty + size, Hpx)))
                res = model.predict(crop, conf=args.conf, iou=0.4, imgsz=1024,
                                    max_det=1200, verbose=False, device=dev)[0]
                if res.masks is None:
                    continue
                for poly, box in zip(res.masks.xy, res.boxes):
                    if len(poly) < 3:
                        continue
                    p = np.asarray(poly, np.float32).reshape(-1, 2)
                    (cx, cy), (rw, rh), ang = cv2.minAreaRect(p)
                    if min(rw, rh) < 5 or max(rw, rh) > 130:
                        continue
                    if max(rw, rh) / max(1.0, min(rw, rh)) > 7.5:
                        continue
                    conf = float(box.conf[0])
                    yolo_rects.append((cx + tx, cy + ty, rw, rh, ang, rw * rh * conf,
                                       "yolo", conf))
        print(f"[extract] YOLO 原始矩形 {len(yolo_rects)} (device={dev})")

    # 3) 统一矩形，屋顶优先；低置信度 YOLO 只在屋顶颜色附近保留
    rects = []
    for cx, cy, rw, rh, ang, ca, src in roof_rects:
        rects.append(dict(cx=cx, cy=cy, w=rw, h=rh, ang=ang, src=src, conf=1.0, roof_frac=0.85))
    rects.extend(edge_rects)
    for item in yolo_rects:
        cx, cy, rw, rh, ang, ca, _src, conf = item
        if conf < 0.16:
            continue
        # 矩形内屋顶颜色占比（局部裁切提速 1000x）
        box = cv2.boxPoints(((cx, cy), (rw, rh), ang)).astype(np.int32)
        bx0 = max(0, int(box[:, 0].min()))
        by0 = max(0, int(box[:, 1].min()))
        bx1 = min(Wpx, int(box[:, 0].max()) + 1)
        by1 = min(Hpx, int(box[:, 1].max()) + 1)
        if bx1 <= bx0 or by1 <= by0:
            continue
        loc_box = box - np.array([bx0, by0], dtype=np.int32)
        m = np.zeros((by1 - by0, bx1 - bx0), np.uint8)
        cv2.fillPoly(m, [loc_box], 1)
        mask_bool = m > 0
        frac = float((roof_mask[by0:by1, bx0:bx1] & mask_bool).sum()) / max(1, int(mask_bool.sum()))
        if frac < 0.08 and conf < 0.42:
            continue
        rects.append(dict(cx=cx, cy=cy, w=rw, h=rh, ang=ang, src="yolo", conf=conf, roof_frac=frac))

    # 4) 去重：预计算 AABB + 空间网格索引，O(N) 去重
    for q in rects:
        box = cv2.boxPoints(((q["cx"], q["cy"]), (q["w"], q["h"]), q["ang"]))
        q["_aabb"] = (float(box[:, 0].min()), float(box[:, 1].min()),
                      float(box[:, 0].max()), float(box[:, 1].max()))

    def iou(a, b):
        ax0, ay0, ax1, ay1 = a["_aabb"]
        bx0, by0, bx1, by1 = b["_aabb"]
        if ax1 <= bx0 or bx1 <= ax0 or ay1 <= by0 or by1 <= ay0:
            return 0.0
        ix = min(ax1, bx1) - max(ax0, bx0)
        iy = min(ay1, by1) - max(ay0, by0)
        inter = ix * iy
        ua = (ax1 - ax0) * (ay1 - ay0) + (bx1 - bx0) * (by1 - by0) - inter
        return inter / max(1e-6, ua)

    prio = {"roof": 0, "row": 1, "edge": 2, "yolo": 3}
    rects.sort(key=lambda q: (prio.get(q["src"], 9), -q.get("conf", 0), -q["w"] * q["h"]))
    kept = []
    grid_buckets = {}
    BCELL = 128
    for q in rects:
        ax0, ay0, ax1, ay1 = q["_aabb"]
        c0, r0 = int(ax0 // BCELL), int(ay0 // BCELL)
        c1, r1 = int(ax1 // BCELL), int(ay1 // BCELL)
        dup = False
        for rr in range(r0, r1 + 1):
            for cc in range(c0, c1 + 1):
                for k in grid_buckets.get((cc, rr), ()):
                    if iou(q, k) > 0.42:
                        dup = True
                        break
                if dup:
                    break
            if dup:
                break
        if dup:
            continue
        kept.append(q)
        for rr in range(r0, r1 + 1):
            for cc in range(c0, c1 + 1):
                grid_buckets.setdefault((cc, rr), []).append(q)
    # 灰白屋顶的 YOLO 框必须靠近成片的红/蓝屋顶，孤立的裸地/大棚框丢弃
    support_pts = [(q["cx"], q["cy"]) for q in kept if q["src"] in ("roof", "edge")]
    filtered = []
    for q in kept:
        if q.get("roof_frac", 0) < 0.18 and q["src"] in ("yolo", "edge"):
            near = sum((q["cx"] - x) ** 2 + (q["cy"] - y) ** 2 < 55 * 55 for x, y in support_pts)
            if near < (2 if q["src"] == "edge" else 3):
                continue
        filtered.append(q)
    kept = filtered
    # 建筑密度：只保留成片候选，孤立误检（田块、树丛）丢弃
    cell = 80
    gw, gh = Wpx // cell + 1, Hpx // cell + 1
    cnt = np.zeros((gh, gw), np.int32)
    for q in kept:
        cx = min(gw - 1, max(0, int(q["cx"] // cell)))
        cy = min(gh - 1, max(0, int(q["cy"] // cell)))
        cnt[cy, cx] += 1
    dense = (cnt >= 2).astype(np.uint8)
    dense = cv2.dilate(dense, np.ones((3, 3), np.uint8), iterations=1)
    kept = [q for q in kept
            if dense[min(gh - 1, max(0, int(q["cy"] // cell))), min(gw - 1, max(0, int(q["cx"] // cell)))]]
    print(f"[extract] 去重/密度过滤后 {len(kept)}")
    # 聚落连通性：真实村庄是密集簇；剔除田野里的孤立误检
    parent = list(range(len(kept)))
    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a
    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
    for i, q in enumerate(kept):
        for j in range(i + 1, len(kept)):
            r = kept[j]
            if (q["cx"] - r["cx"]) ** 2 + (q["cy"] - r["cy"]) ** 2 < 70 * 70:
                union(i, j)
    groups = {}
    for i in range(len(kept)):
        groups.setdefault(find(i), []).append(i)
    keep_ids = set()
    for root, ids in groups.items():
        if len(ids) >= 8:
            keep_ids.update(ids)
            continue
        # 采石场厂房数量少，单独保留
        for i in ids:
            q = kept[i]
            lon = W + (q["cx"] / Wpx) * (E - W)
            my = my_n + ((y0 + q["cy"]) / ih) * (my_s - my_n)
            lat = float(inv_merc_y(my))
            if 120.2344 <= lon <= 120.2388 and 37.1411 <= lat <= 37.1440:
                keep_ids.add(i)
    kept = [q for i, q in enumerate(kept) if i in keep_ids]
    print(f"[extract] 聚落簇过滤后 {len(kept)}")

    # 5) 米制面积过滤 + 高度/屋顶颜色
    feats = []
    for q in kept:
        area_m2 = q["w"] * q["h"] * mpp * mpp
        amax = 2600 if q["src"] == "row" else 900
        if area_m2 < 40 or area_m2 > amax:
            continue
        lon = W + (q["cx"] / Wpx) * (E - W)
        my = my_n + ((y0 + q["cy"]) / ih) * (my_s - my_n)
        lat = float(inv_merc_y(my))
        if not any(w <= lon <= e and s <= lat <= n for _name, w, s, e, n in AOIS):
            continue
        box = cv2.boxPoints(((q["cx"], q["cy"]), (q["w"], q["h"]), q["ang"]))
        box[:, 0] = np.clip(box[:, 0], 0, Wpx - 1)
        box[:, 1] = np.clip(box[:, 1], 0, Hpx - 1)
        bx0 = max(0, int(box[:, 0].min()))
        by0 = max(0, int(box[:, 1].min()))
        bx1 = min(Wpx, int(box[:, 0].max()) + 1)
        by1 = min(Hpx, int(box[:, 1].max()) + 1)
        if bx1 <= bx0 or by1 <= by0:
            continue
        loc_box = box.astype(np.int32) - np.array([bx0, by0], dtype=np.int32)
        m = np.zeros((by1 - by0, bx1 - bx0), np.uint8)
        cv2.fillPoly(m, [loc_box], 1)
        pix = bgr[by0:by1, bx0:bx1][m > 0]
        if len(pix) < 20:
            continue
        # 取较亮的一半像素作为屋顶色，避免阴影
        lum = pix.mean(axis=1)
        pix2 = pix[lum >= np.percentile(lum, 55)]
        med = np.median(pix2, axis=0)[::-1]  # RGB
        # 面积/长边决定层数；并剔除村庄内无屋顶特征的大型空地/庭院误检
        long_side = max(q["w"], q["h"]) * mpp
        short_side = min(q["w"], q["h"]) * mpp
        aspect = long_side / max(1.0, short_side)
        in_quarry = 120.2344 <= lon <= 120.2388 and 37.1411 <= lat <= 37.1440
        rfrac = float(q.get("roof_frac", 0.0))
        # 剔除村庄内近方形大型土院/晒场误检
        if not in_quarry and area_m2 > 280 and aspect < 1.35 and rfrac < 0.38 and q.get("conf", 0) < 0.55:
            continue
        if not in_quarry and area_m2 > 480 and rfrac < 0.25 and q["src"] == "edge":
            continue
        if short_side < 3.0 or short_side > (26.0 if in_quarry else 18.0):
            continue
        if q["src"] == "row":
            if rfrac < 0.08:
                continue
            if long_side < 6.5 or long_side > 150:
                continue
            height = 5.4 if long_side > 24 else 4.6
            kind = "residential"
        elif in_quarry and (area_m2 > 220 or long_side > 22):
            height = 8.2 if area_m2 > 420 else 6.4
            kind = "industrial"
        elif area_m2 > 500 or (long_side > 45 and area_m2 > 260):
            height = 8.4
            kind = "industrial"
        elif area_m2 > 340:
            height = 7.0
            kind = "public"
        elif area_m2 > 170:
            height = 6.0
            kind = "residential"
        else:
            height = 4.6
            kind = "residential"
        if short_side < 4.5:
            height *= 0.85
        ca, sa = math.cos(math.radians(q["ang"])), math.sin(math.radians(q["ang"]))
        # 像素坐标转换后再转经纬度，保证与影像套合
        ring = []
        for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
            px = q["cx"] + sx * q["w"] / 2 * ca - sy * q["h"] / 2 * sa
            py = q["cy"] + sx * q["w"] / 2 * sa + sy * q["h"] / 2 * ca
            lo = W + (px / Wpx) * (E - W)
            yy = my_n + ((y0 + py) / ih) * (my_s - my_n)
            ring.append([round(lo, 7), round(float(inv_merc_y(yy)), 7)])
        ring.append(ring[0])
        feats.append({
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [ring]},
            "properties": {
                "id": f"B{len(feats)+1:05d}",
                "area_m2": round(area_m2, 1),
                "height_m": round(height, 1),
                "kind": kind,
                "source": q["src"],
                "conf": round(float(q.get("conf", 1)), 3),
                "roof_rgb": [int(x) for x in med],
                "center_lonlat": [round(lon, 7), round(lat, 7)],
                "pixel_rect": [round(q["cx"], 1), round(q["cy"], 1), round(q["w"], 1), round(q["h"], 1), round(q["ang"], 1)],
            },
        })

    out = {"type": "FeatureCollection", "features": feats}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    print(f"[extract] 输出 {len(feats)} 栋 -> {args.out}")

    # 预览：绿色框为保留建筑，红/蓝框为来源
    vis = bgr.copy()
    for f in feats:
        pr = f["properties"]["pixel_rect"]
        box = cv2.boxPoints(((pr[0], pr[1]), (pr[2], pr[3]), pr[4])).astype(np.int32)
        src = f["properties"]["source"]
        color = (60, 220, 60) if src == "roof" else ((255, 220, 40) if src == "row" else (255, 160, 40))
        cv2.drawContours(vis, [box], 0, color, 2)
    cv2.imwrite(args.preview, vis, [cv2.IMWRITE_JPEG_QUALITY, 90])
    print(f"[extract] 预览 -> {args.preview}")


if __name__ == "__main__":
    main()