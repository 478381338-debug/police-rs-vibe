"""在 Blender 内构建 P07 采石群三维地形 + 影像 + 建筑白模。

用法：
  blender -b --factory-startup --python scripts/p07_3d_blender.py -- [--render]

输入 out/p07_3d/：dem_grid.json、imagery.jpg、imagery_meta.json、buildings.geojson
输出 out/p07_3d/：p07_quarry.blend、render_hero.png、render_closeup.png
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import bpy
import numpy as np
from mathutils import Vector
from mathutils.geometry import tessellate_polygon

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "out" / "p07_3d"

ARGS = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
DO_RENDER = "--render" in ARGS
PREVIEW = "--preview" in ARGS
ANNOTATE = "--annotate" in ARGS

# ---------------------------------------------------------------- 读取数据
meta = json.loads((DATA / "dem_grid.json").read_text(encoding="utf-8"))
grid = np.asarray(meta["grid"], dtype=np.float64)
gh, gw = grid.shape
w, s, e, n = meta["utm_bounds"]
W, H = e - w, n - s
cx, cy = (w + e) / 2, (s + n) / 2

img_meta = json.loads((DATA / "imagery_meta.json").read_text(encoding="utf-8"))
IW, IS, IE, IN = img_meta["aoi_wgs84"]

print(f"[blender] DEM {gw}x{gh}  {W/1000:.1f}x{H/1000:.1f} km  高程 {grid.min():.0f}-{grid.max():.0f} m")

# ---------------------------------------------------------------- 坐标换算
A = 6378137.0
E2 = 6.69437999014e-3
K0 = 0.9996
LON0 = math.radians(123.0)  # UTM 51N 中央经线


def utm_to_lonlat(x: np.ndarray, y: np.ndarray):
    """UTM 51N -> WGS84 经纬度（度），数组向量化。"""
    x = x - 500000.0
    m = y / K0
    mu = m / (A * (1 - E2 / 4 - 3 * E2**2 / 64 - 5 * E2**3 / 256))
    e1 = (1 - math.sqrt(1 - E2)) / (1 + math.sqrt(1 - E2))
    phi1 = (mu + (3 * e1 / 2 - 27 * e1**3 / 32) * np.sin(2 * mu)
            + (21 * e1**2 / 16 - 55 * e1**4 / 32) * np.sin(4 * mu)
            + (151 * e1**3 / 96) * np.sin(6 * mu)
            + (1097 * e1**4 / 512) * np.sin(8 * mu))
    ep2 = E2 / (1 - E2)
    c1 = ep2 * np.cos(phi1) ** 2
    t1 = np.tan(phi1) ** 2
    n1 = A / np.sqrt(1 - E2 * np.sin(phi1) ** 2)
    r1 = A * (1 - E2) / (1 - E2 * np.sin(phi1) ** 2) ** 1.5
    d = x / (n1 * K0)
    lat = phi1 - (n1 * np.tan(phi1) / r1) * (
        d**2 / 2 - (5 + 3 * t1 + 10 * c1 - 4 * c1**2 - 9 * ep2) * d**4 / 24
        + (61 + 90 * t1 + 298 * c1 + 45 * t1**2 - 252 * ep2 - 3 * c1**2) * d**6 / 720)
    lon = LON0 + (d - (1 + 2 * t1 + c1) * d**3 / 6
                  + (5 - 2 * c1 + 28 * t1 - 3 * c1**2 + 8 * ep2 + 24 * t1**2) * d**5 / 120) / np.cos(phi1)
    return np.degrees(lon), np.degrees(lat)


def lonlat_to_local(lon, lat):
    """WGS84 -> 场景局部米制坐标（以 AOI 中心为原点，x 东、y 北）。"""
    lon = np.asarray(lon, dtype=np.float64)
    lat = np.asarray(lat, dtype=np.float64)
    x = (lon - (IW + IE) / 2) * 111320.0 * math.cos(math.radians((IS + IN) / 2))
    y = (lat - (IS + IN) / 2) * 110574.0
    return x, y


def merc_v(lat_deg: np.ndarray) -> np.ndarray:
    """Web Mercator 的 y（弧度化），用于影像 UV 的纵向映射。"""
    lat = np.radians(lat_deg)
    return np.log(np.tan(math.pi / 4 + lat / 2))


# ---------------------------------------------------------------- 场景初始化
bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.unit_settings.system = "METRIC"

xs = np.linspace(w, e, gw)
ys = np.linspace(n, s, gh)  # 行 0 在北
eastings = np.repeat(xs[None, :], gh, axis=0)
northings = np.repeat(ys[:, None], gw, axis=1)
lons, lats = utm_to_lonlat(eastings, northings)

# 影像 UV：经度线性、纬度按墨卡托
u = (lons - IW) / (IE - IW)
mv, mv_s, mv_n = merc_v(lats), merc_v(np.array([IS]))[0], merc_v(np.array([IN]))[0]
v = (mv - mv_n) / (mv_s - mv_n)

Z_EXAG = 1.6  # 垂直方向放大，使 30m DEM 的采石台阶与沟谷在成图中可读
elev = (grid - grid.min()) * Z_EXAG + grid.min()

# 只保留核心区地形块（两个村庄、新网格、水库和采石场），避免整块 5.5km 地形把房子压成小点
CORE_LON0, CORE_LAT0, CORE_LON1, CORE_LAT1 = 120.205, 37.135, 120.245, 37.165
ccx0, ccy0 = lonlat_to_local(np.array([CORE_LON0]), np.array([CORE_LAT0]))
ccx1, ccy1 = lonlat_to_local(np.array([CORE_LON1]), np.array([CORE_LAT1]))
ci0 = max(0, int((float(ccx0[0]) + W / 2) / W * (gw - 1)) - 2)
ci1 = min(gw, int((float(ccx1[0]) + W / 2) / W * (gw - 1)) + 3)
cj0 = max(0, int((H / 2 - float(ccy1[0])) / H * (gh - 1)) - 2)
cj1 = min(gh, int((H / 2 - float(ccy0[0])) / H * (gh - 1)) + 3)
grid_c = grid[cj0:cj1, ci0:ci1]
east_c = eastings[cj0:cj1, ci0:ci1]
north_c = northings[cj0:cj1, ci0:ci1]
lons_c, lats_c = utm_to_lonlat(east_c, north_c)
u_c = (lons_c - IW) / (IE - IW)
mv_c = merc_v(lats_c)
v_c = (mv_c - mv_n) / (mv_s - mv_n)
lx_c = east_c - cx
ly_c = north_c - cy
elev_c = (grid_c - grid.min()) * Z_EXAG + grid.min()
ghc, gwc = grid_c.shape
base_z = elev_c.min() - 260.0
print(f"[blender] 核心地形块 {gwc}x{ghc}  {gwc*30/1000:.1f}x{ghc*30/1000:.1f} km")


def sample_z(x: float, y: float) -> float:
    """在放大后的地形网格上做双线性采样，供建筑基底和相机目标使用。"""
    fx = (x + W / 2) / W * (gw - 1)
    fy = (H / 2 - y) / H * (gh - 1)
    fx = max(0.0, min(gw - 1.001, fx))
    fy = max(0.0, min(gh - 1.001, fy))
    i, j = int(fx), int(fy)
    tx, ty = fx - i, fy - j
    return float(
        elev[j, i] * (1 - tx) * (1 - ty)
        + elev[j, i + 1] * tx * (1 - ty)
        + elev[j + 1, i] * (1 - tx) * ty
        + elev[j + 1, i + 1] * tx * ty
    )


verts = np.column_stack([lx_c.ravel(), ly_c.ravel(), elev_c.ravel()]).astype(np.float64)
uvs = np.column_stack([u_c.ravel(), v_c.ravel()]).astype(np.float64)
faces = []
for j in range(ghc - 1):
    for i in range(gwc - 1):
        a = j * gwc + i
        faces.append((a, a + gwc, a + gwc + 1, a + 1))

mesh = bpy.data.meshes.new("terrain_mesh")
mesh.from_pydata(verts.tolist(), [], faces)
mesh.validate()
mesh.update()

# UV layer
uv_layer = mesh.uv_layers.new(name="UVMap")
loops = mesh.loops
for poly in mesh.polygons:
    for li in poly.loop_indices:
        vi = loops[li].vertex_index
        uv_layer.data[li].uv = (uvs[vi, 0], uvs[vi, 1])
mesh.shade_smooth()

terrain = bpy.data.objects.new("P07_地形", mesh)
scene.collection.objects.link(terrain)

# 侧面裙边 + 底面，形成“地形块”
side_verts, side_faces = [], []
perimeter = []
for i in range(gwc):
    perimeter.append(i)                       # 北边 左->右
for j in range(1, ghc):
    perimeter.append(j * gwc + (gwc - 1))     # 东边 上->下
for i in range(gwc - 2, -1, -1):
    perimeter.append((ghc - 1) * gwc + i)     # 南边 右->左
for j in range(ghc - 2, 0, -1):
    perimeter.append(j * gwc)                 # 西边 下->上

top_idx, bot_idx = [], []
for pid in perimeter:
    top_idx.append(len(side_verts))
    side_verts.append(tuple(verts[pid]))
    bot_idx.append(len(side_verts))
    side_verts.append((verts[pid][0], verts[pid][1], base_z))
for k in range(len(perimeter)):
    p = (k + 1) % len(perimeter)
    side_faces.append((top_idx[k], top_idx[p], bot_idx[p], bot_idx[k]))
# 底面
center_bottom = len(side_verts)
side_verts.append((0.0, 0.0, base_z))
for k in range(len(perimeter)):
    p = (k + 1) % len(perimeter)
    side_faces.append((center_bottom, bot_idx[k], bot_idx[p]))

skirt_mesh = bpy.data.meshes.new("terrain_skirt")
skirt_mesh.from_pydata(side_verts, [], side_faces)
skirt_mesh.validate()
skirt = bpy.data.objects.new("P07_地形侧壁", skirt_mesh)
scene.collection.objects.link(skirt)

# ---------------------------------------------------------------- 材质
def principled(name, color, rough=0.8, spec=0.2):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    bsdf = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    bsdf.inputs["Base Color"].default_value = (*color, 1.0)
    bsdf.inputs["Roughness"].default_value = rough
    bsdf.inputs["Specular IOR Level"].default_value = spec
    return mat


terrain_mat = principled("P07_影像贴图", (0.8, 0.8, 0.8), rough=0.95, spec=0.08)
nt = terrain_mat.node_tree
tex = nt.nodes.new("ShaderNodeTexImage")
tex.location = (-420, 220)
img = bpy.data.images.load(str(DATA / "imagery.jpg"), check_existing=True)
img.colorspace_settings.name = "sRGB"
tex.image = img
tex.extension = "EXTEND"
bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])

side_mat = principled("P07_岩土侧壁", (0.36, 0.33, 0.29), rough=0.95, spec=0.05)
terrain.data.materials.append(terrain_mat)
skirt.data.materials.append(side_mat)

white_mat = principled("P07_建筑白模", (0.86, 0.86, 0.85), rough=0.55, spec=0.35)
gray_mat = principled("P07_工业灰", (0.62, 0.63, 0.64), rough=0.6, spec=0.3)
roof_mat = principled("P07_屋顶灰", (0.55, 0.56, 0.57), rough=0.75, spec=0.2)

# ---------------------------------------------------------------- 建筑（真实轮廓 + 坡屋顶）
bdata = json.loads((DATA / "buildings_extracted.geojson").read_text(encoding="utf-8"))

WALL_COLORS = {
    "wall_white": (0.88, 0.86, 0.82),
    "wall_beige": (0.80, 0.74, 0.64),
    "wall_gray": (0.64, 0.65, 0.64),
}
ROOF_COLORS = {
    "roof_red": (0.42, 0.13, 0.08),
    "roof_orange": (0.58, 0.27, 0.12),
    "roof_brown": (0.38, 0.26, 0.17),
    "roof_blue": (0.16, 0.26, 0.34),
    "roof_gray": (0.40, 0.41, 0.42),
    "roof_white": (0.70, 0.70, 0.67),
}
wall_geo = {}
roof_geo = {}


def store(geo, key, vs, fs):
    V, F = geo.setdefault(key, ([], []))
    off = len(V)
    V.extend(vs)
    F.extend(tuple(i + off for i in f) for f in fs)


def roof_bucket(rgb):
    r, g, b = [max(0.0, min(1.0, v / 255.0)) for v in rgb]
    if b > r * 1.06 and b > g * 1.02:
        return "roof_blue"
    if r > g * 1.13 and g > b * 1.04:
        return "roof_red"
    if r > g * 1.04 and g > b * 1.02:
        return "roof_orange"
    if max(r, g, b) - min(r, g, b) < 0.07:
        return "roof_white" if (r + g + b) / 3 > 0.55 else "roof_gray"
    return "roof_brown"


def add_prism(cx, cy, u, v, w, d, z0, ze, rh, flat, wall_key, roof_key, split=1):
    """以矩形中心/轴向画墙体与屋顶；split 用于把长排屋切成多个坡屋顶单元。"""
    def P(a, b, z):
        return (cx + u[0] * a + v[0] * b, cy + u[1] * a + v[1] * b, z)

    # 墙体：底面向下 1.2m，避免坡地悬空
    bc = [P(-w / 2, -d / 2, z0), P(w / 2, -d / 2, z0), P(w / 2, d / 2, z0), P(-w / 2, d / 2, z0)]
    tc = [P(-w / 2, -d / 2, ze), P(w / 2, -d / 2, ze), P(w / 2, d / 2, ze), P(-w / 2, d / 2, ze)]
    vs = [P(-w / 2, -d / 2, z0 - 1.2), P(w / 2, -d / 2, z0 - 1.2),
          P(w / 2, d / 2, z0 - 1.2), P(-w / 2, d / 2, z0 - 1.2)] + bc + tc
    fs = []
    for i in range(4):
        j = (i + 1) % 4
        fs.append((4 + i, 4 + j, 8 + j, 8 + i))
    fs.append((3, 2, 1, 0))
    store(wall_geo, wall_key, vs, fs)

    if flat:
        rv = [P(-w / 2, -d / 2, ze + 0.08), P(w / 2, -d / 2, ze + 0.08),
              P(w / 2, d / 2, ze + 0.08), P(-w / 2, d / 2, ze + 0.08)]
        store(roof_geo, roof_key, rv, [(0, 1, 2, 3)])
        return

    ov = 0.35
    n = max(1, int(split))
    seg = w / n
    rv, rf = [], []
    for k in range(n):
        a0 = -w / 2 + k * seg - (ov if k == 0 else 0.02)
        a1 = -w / 2 + (k + 1) * seg + (ov if k == n - 1 else 0.02)
        for side in (-1, 1):
            e0 = P(a0, side * (d / 2 + ov), ze)
            e1 = P(a1, side * (d / 2 + ov), ze)
            r0 = P(a0, 0, ze + rh)
            r1 = P(a1, 0, ze + rh)
            base = len(rv)
            rv += [e0, e1, r1, r0]
            rf.append((base, base + 1, base + 2, base + 3))
        # 两端山墙
        for a in (a0, a1):
            base = len(rv)
            rv += [P(a, -(d / 2 + ov), ze), P(a, (d / 2 + ov), ze), P(a, 0, ze + rh)]
            rf.append((base, base + 1, base + 2))
    store(roof_geo, roof_key, rv, rf)


for feat in bdata.get("features", []):
    geom = feat.get("geometry") or {}
    if geom.get("type") != "Polygon":
        continue
    ring = geom["coordinates"][0]
    if len(ring) < 4:
        continue
    props = feat.get("properties") or {}
    lons_r = np.array([p[0] for p in ring], dtype=np.float64)
    lats_r = np.array([p[1] for p in ring], dtype=np.float64)
    bx, by = lonlat_to_local(lons_r, lats_r)
    pts = np.column_stack([bx, by])
    if len(pts) > 1 and np.allclose(pts[0], pts[-1]):
        pts = pts[:-1]
    if len(pts) < 4:
        continue
    c = pts.mean(axis=0)
    q = pts - c
    cov = q.T @ q / max(1, len(q))
    theta = 0.5 * math.atan2(2 * cov[0, 1], cov[0, 0] - cov[1, 1])
    u = np.array([math.cos(theta), math.sin(theta)])
    v = np.array([-u[1], u[0]])
    pu, pv = q @ u, q @ v
    w, d = float(pu.max() - pu.min()), float(pv.max() - pv.min())
    if w < 2.2 or d < 2.2:
        continue
    if d > w:
        u, v, w, d = v, u, d, w
    center = c + u * float((pu.max() + pu.min()) / 2) + v * float((pv.max() + pv.min()) / 2)
    if abs(center[0]) > W / 2 + 300 or abs(center[1]) > H / 2 + 300:
        continue
    zs = [sample_z(float(center[0] + u[0] * sx * w / 2 + v[0] * sy * d / 2),
                   float(center[1] + u[1] * sx * w / 2 + v[1] * sy * d / 2))
          for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
    z0 = max(zs) + 0.25
    area = w * d
    h = float(props.get("height_m") or 5.0)
    kind = props.get("kind") or "residential"
    flat = kind == "industrial"
    if flat:
        ze = z0 + max(3.2, h)
        rh = 0.0
        wall_key = "wall_gray"
    else:
        rh = min(2.0, max(0.9, d * 0.20))
        ze = z0 + max(2.7, h - rh)
        wall_key = "wall_beige" if kind == "public" else "wall_white"
    roof_key = roof_bucket(props.get("roof_rgb") or [170, 150, 130])
    splits = 1
    if kind == "residential" and w > 18:
        splits = max(1, min(14, int(round(w / 11.0))))
    add_prism(center[0], center[1], u, v, w, d, z0, ze, rh, flat, wall_key, roof_key, splits)

print(f"[blender] 建筑: {len(bdata.get('features', []))} 个轮廓，墙体材质组 {len(wall_geo)}，屋顶材质组 {len(roof_geo)}")

for key, (V, F) in wall_geo.items():
    mat = principled(key, WALL_COLORS[key], rough=0.78, spec=0.18)
    me = bpy.data.meshes.new(key)
    me.from_pydata(V, [], F)
    me.validate(); me.update()
    ob = bpy.data.objects.new("建筑_" + key, me)
    scene.collection.objects.link(ob)
    ob.data.materials.append(mat)

for key, (V, F) in roof_geo.items():
    rough = 0.55 if key in ("roof_blue", "roof_white") else 0.82
    mat = principled(key, ROOF_COLORS[key], rough=rough, spec=0.25)
    me = bpy.data.meshes.new(key)
    me.from_pydata(V, [], F)
    me.validate(); me.update()
    ob = bpy.data.objects.new("屋顶_" + key, me)
    scene.collection.objects.link(ob)
    ob.data.materials.append(mat)

# ---------------------------------------------------------------- 预警图斑标注
if ANNOTATE:
    def add_rings(path, width=12.0, lift=6.0):
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        verts, faces = [], []
        for ft in d.get("features", []):
            g = ft.get("geometry") or {}
            if g.get("type") == "Polygon":
                rings = [g["coordinates"][0]]
            elif g.get("type") == "MultiPolygon":
                rings = [poly[0] for poly in g["coordinates"]]
            else:
                continue
            for ring in rings:
                if len(ring) < 3:
                    continue
                x, y = lonlat_to_local(np.array([p[0] for p in ring]),
                                       np.array([p[1] for p in ring]))
                for i in range(len(ring) - 1):
                    x0, y0, x1, y1 = float(x[i]), float(y[i]), float(x[i + 1]), float(y[i + 1])
                    dx, dy = x1 - x0, y1 - y0
                    L = math.hypot(dx, dy)
                    if L < 1e-6:
                        continue
                    nx, ny = -dy / L * width / 2, dx / L * width / 2
                    z0, z1 = sample_z(x0, y0) + lift, sample_z(x1, y1) + lift
                    k = len(verts)
                    verts += [(x0 + nx, y0 + ny, z0), (x0 - nx, y0 - ny, z0),
                              (x1 - nx, y1 - ny, z1), (x1 + nx, y1 + ny, z1)]
                    faces.append((k, k + 1, k + 2, k + 3))
        if not faces:
            return 0
        me = bpy.data.meshes.new("annotation_mesh")
        me.from_pydata(verts, [], faces)
        me.validate()
        ob = bpy.data.objects.new("P07_预警标注", me)
        scene.collection.objects.link(ob)
        mat = bpy.data.materials.new("P07_标注红")
        mat.use_nodes = True
        bs = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
        bs.inputs["Base Color"].default_value = (0.9, 0.12, 0.04, 1.0)
        bs.inputs["Emission Color"].default_value = (1.0, 0.16, 0.04, 1.0)
        bs.inputs["Emission Strength"].default_value = 3.0
        ob.data.materials.append(mat)
        return len(faces)

    n_patch = add_rings(ROOT / "data" / "yantai_rs" / "p07_2023b" / "patches.geojson",
                        width=9.0, lift=8.0)
    print(f"[blender] 预警图斑标注: {n_patch} 段")

# ---------------------------------------------------------------- 灯光与相机
world = bpy.data.worlds.new("P07_天空")
scene.world = world
world.use_nodes = True
bg = next(n for n in world.node_tree.nodes if n.type == "BACKGROUND")
bg.inputs["Color"].default_value = (0.62, 0.68, 0.74, 1.0)
bg.inputs["Strength"].default_value = 0.70

sun_data = bpy.data.lights.new("P07_太阳", type="SUN")
sun_data.energy = 5.6
sun_data.angle = math.radians(0.8)
sun_data.color = (1.0, 0.96, 0.90)
sun = bpy.data.objects.new("P07_太阳", sun_data)
scene.collection.objects.link(sun)
sun.rotation_euler = (math.radians(62), 0.0, math.radians(135))

cam_data = bpy.data.cameras.new("P07_相机")
cam_data.lens = 40
cam_data.clip_start = 5.0
cam_data.clip_end = 60000.0
cam = bpy.data.objects.new("P07_相机", cam_data)
scene.collection.objects.link(cam)
scene.camera = cam

# 主镜头对准主村—南村—新网格—采石场这一片核心区，从东南向西北俯视
tlon, tlat = 120.2145, 37.1555
tx, ty = lonlat_to_local(np.array([tlon]), np.array([tlat]))
tx, ty = float(tx[0]), float(ty[0])
cam_data.lens = 40
target = Vector((tx, ty, sample_z(tx, ty) + 70))
cam.location = Vector((tx + 900, ty - 1500, sample_z(tx, ty) + 900))
direction = target - cam.location
cam.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()

# ---------------------------------------------------------------- 渲染设置
scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"
scene.cycles.samples = 24 if PREVIEW else 64
scene.cycles.use_adaptive_sampling = True
scene.cycles.adaptive_threshold = 0.015
scene.cycles.use_denoising = True
scene.cycles.denoiser = "OPENIMAGEDENOISE"
scene.cycles.denoising_input_passes = "RGB"
scene.cycles.max_bounces = 6
scene.cycles.diffuse_bounces = 2
scene.cycles.glossy_bounces = 2
scene.cycles.transmission_bounces = 2
scene.cycles.volume_bounces = 0
scene.render.use_persistent_data = True
if PREVIEW:
    scene.render.resolution_x = 1280
    scene.render.resolution_y = 720
else:
    scene.render.resolution_x = 3840
    scene.render.resolution_y = 2160
scene.render.resolution_percentage = 100
scene.render.image_settings.file_format = "PNG"
scene.render.film_transparent = False
scene.view_settings.view_transform = "AgX"
scene.view_settings.exposure = 0.1
try:
    scene.view_settings.look = "AgX - Medium High Contrast"
except Exception:
    pass
scene.render.image_settings.color_mode = "RGB"

blend_name = "p07_real.blend"
try:
    bpy.ops.file.pack_all()
except Exception as exc:
    print(f"[blender] 贴图打包跳过: {exc}")
bpy.ops.wm.save_as_mainfile(filepath=str(DATA / blend_name))
print(f"[blender] 场景已保存 {blend_name}")

# 导出网页可用的 GLB（含地形、侧壁和全部建筑）
glb_path = DATA / "p07_real.glb"
try:
    bpy.ops.export_scene.gltf(
        filepath=str(glb_path),
        export_format="GLB",
        export_apply=True,
        export_yup=True,
        export_image_format="AUTO",
        use_selection=False,
    )
    print(f"[blender] GLB 已导出 {glb_path.name} {glb_path.stat().st_size/1048576:.1f} MB")
except Exception as exc:
    print(f"[blender] GLB 导出失败: {exc}")

if DO_RENDER:
    if "--closeup-only" not in ARGS:
        hero = "render_real_hero.png"
        if PREVIEW:
            hero = "preview_" + hero
        scene.render.filepath = str(DATA / hero)
        bpy.ops.render.render(write_still=True)
        print(f"[blender] 渲染完成 {hero}")

    # 村庄特写：主村中心，低空斜视看屋顶和街巷
    qlon, qlat = 120.2128, 37.1576
    qx, qy = lonlat_to_local(np.array([qlon]), np.array([qlat]))
    qx, qy = float(qx[0]), float(qy[0])
    cam_data.lens = 50
    cam.location = Vector((qx + 430, qy - 760, sample_z(qx, qy) + 470))
    d2 = Vector((qx + 30, qy + 60, sample_z(qx, qy) + 25)) - cam.location
    cam.rotation_euler = d2.to_track_quat("-Z", "Y").to_euler()
    scene.render.resolution_x = 2560
    scene.render.resolution_y = 1440
    scene.render.filepath = str(DATA / (("preview_" if PREVIEW else "") + "render_real_closeup.png"))
    bpy.ops.render.render(write_still=True)
    print(f"[blender] 渲染完成 {Path(scene.render.filepath).name}")

    # 新网格小区特写：成排两层小楼
    glon, glat = 120.2232, 37.1524
    gx, gy = lonlat_to_local(np.array([glon]), np.array([glat]))
    gx, gy = float(gx[0]), float(gy[0])
    cam_data.lens = 50
    cam.location = Vector((gx + 380, gy - 700, sample_z(gx, gy) + 470))
    d3 = Vector((gx, gy + 30, sample_z(gx, gy) + 25)) - cam.location
    cam.rotation_euler = d3.to_track_quat("-Z", "Y").to_euler()
    scene.render.resolution_x = 2560
    scene.render.resolution_y = 1440
    scene.render.filepath = str(DATA / (("preview_" if PREVIEW else "") + "render_real_grid.png"))
    bpy.ops.render.render(write_still=True)
    print(f"[blender] 渲染完成 {Path(scene.render.filepath).name}")