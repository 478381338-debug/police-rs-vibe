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

lx = eastings - cx
ly = northings - cy
Z_EXAG = 1.6  # 垂直方向放大，使 30m DEM 的采石台阶与沟谷在成图中可读
elev = (grid - grid.min()) * Z_EXAG + grid.min()
base_z = elev.min() - 360.0

verts = np.column_stack([lx.ravel(), ly.ravel(), elev.ravel()]).astype(np.float64)
uvs = np.column_stack([u.ravel(), v.ravel()]).astype(np.float64)
faces = []
for j in range(gh - 1):
    for i in range(gw - 1):
        a = j * gw + i
        faces.append((a, a + gw, a + gw + 1, a + 1))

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
for i in range(gw):
    perimeter.append(i)                      # 北边 左->右
for j in range(1, gh):
    perimeter.append(j * gw + (gw - 1))      # 东边 上->下
for i in range(gw - 2, -1, -1):
    perimeter.append((gh - 1) * gw + i)      # 南边 右->左
for j in range(gh - 2, 0, -1):
    perimeter.append(j * gw)                 # 西边 下->上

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
    bsdf = mat.node_tree.nodes["Principled BSDF"]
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
bsdf = nt.nodes["Principled BSDF"]
nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])

side_mat = principled("P07_岩土侧壁", (0.36, 0.33, 0.29), rough=0.95, spec=0.05)
terrain.data.materials.append(terrain_mat)
skirt.data.materials.append(side_mat)

white_mat = principled("P07_建筑白模", (0.86, 0.86, 0.85), rough=0.55, spec=0.35)
gray_mat = principled("P07_工业灰", (0.62, 0.63, 0.64), rough=0.6, spec=0.3)
roof_mat = principled("P07_屋顶灰", (0.55, 0.56, 0.57), rough=0.75, spec=0.2)

# ---------------------------------------------------------------- 建筑
bdata = json.loads((DATA / "buildings.geojson").read_text(encoding="utf-8"))

def height_of(props: dict, area: float, oid: str) -> float:
    h = props.get("height")
    if h:
        try:
            return max(2.5, min(80.0, float(str(h).replace("m", "").strip())))
        except ValueError:
            pass
    lv = props.get("levels")
    if lv:
        try:
            return max(2.5, min(80.0, float(lv) * 3.1))
        except ValueError:
            pass
    btype = (props.get("building") or "").lower()
    if btype in {"industrial", "warehouse", "factory", "hangar"}:
        base = 9.0
    elif btype in {"school", "university", "hospital", "commercial", "retail"}:
        base = 12.0
    elif area < 60:
        base = 3.8
    elif area < 200:
        base = 5.2
    elif area < 800:
        base = 7.0
    else:
        base = 9.5
    jitter = (hash(oid) % 1000) / 1000.0
    return base + jitter * 2.6

def sample_z(x: float, y: float) -> float:
    i = int(round((x + W / 2) / W * (gw - 1)))
    j = int(round((H / 2 - y) / H * (gh - 1)))
    i = max(0, min(gw - 1, i))
    j = max(0, min(gh - 1, j))
    return float(elev[j, i])

count = 0
total_verts, total_faces = [], 0
for feat in bdata.get("features", []):
    geom = feat.get("geometry") or {}
    if geom.get("type") != "Polygon":
        continue
    ring = geom["coordinates"][0]
    if len(ring) < 4:
        continue
    lons_r = np.array([p[0] for p in ring])
    lats_r = np.array([p[1] for p in ring])
    bx, by = lonlat_to_local(lons_r, lats_r)
    if max(bx) < -W / 2 - 500 or min(bx) > W / 2 + 500:
        continue
    if max(by) < -H / 2 - 500 or min(by) > H / 2 + 500:
        continue

    pts = [Vector((float(x), float(y), 0.0)) for x, y in zip(bx, by)]
    tris = tessellate_polygon([pts])
    if not tris:
        continue
    # 面积（鞋带）
    area = abs(sum(bx[i] * by[(i + 1) % len(bx)] - bx[(i + 1) % len(bx)] * by[i]
                   for i in range(len(bx))) / 2.0)
    if area < 12:
        continue
    zs = [sample_z(float(x), float(y)) for x, y in zip(bx, by)]
    z0 = max(zs) + 0.35
    hgt = height_of(feat.get("properties") or {}, area, str(feat["properties"].get("id", count)))
    z1 = z0 + hgt
    bverts = [(float(x), float(y), z0) for x, y in zip(bx, by)]
    bverts += [(float(x), float(y), z1) for x, y in zip(bx, by)]
    m = len(bx)
    # 屋顶三角形 + 墙面 + 底面
    bfaces = [tuple(m + ti for ti in t) for t in tris]
    # 墙面
    for i in range(m):
        j = (i + 1) % m
        bfaces.append((i, j, m + j, m + i))
    # 底面
    bfaces.append(tuple(range(m - 1, -1, -1)))

    bm = bpy.data.meshes.new(f"bld_{count}")
    bm.from_pydata(bverts, [], bfaces)
    bm.validate()
    ob = bpy.data.objects.new(f"建筑_{count}", bm)
    scene.collection.objects.link(ob)
    btype = (feat.get("properties") or {}).get("building") or ""
    ob.data.materials.append(roof_mat if area > 900 or btype in {"industrial", "warehouse"} else white_mat)
    count += 1

print(f"[blender] 建筑白模: {count} 个")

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
        bs = mat.node_tree.nodes["Principled BSDF"]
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
bg = world.node_tree.nodes["Background"]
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

target = Vector((0.0, 0.0, (elev.min() + elev.max()) / 2 + 80))
cam.location = Vector((W * 0.90, -H * 0.90, H * 0.90))
direction = target - cam.location
cam.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()

# ---------------------------------------------------------------- 渲染设置
scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"
scene.cycles.samples = 24 if PREVIEW else 96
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

blend_name = "p07_quarry_annotated.blend" if ANNOTATE else "p07_quarry.blend"
bpy.ops.wm.save_as_mainfile(filepath=str(DATA / blend_name))
print(f"[blender] 场景已保存 {blend_name}")

if DO_RENDER:
    if "--closeup-only" not in ARGS:
        hero = ("render_annotated.png" if ANNOTATE else "render_hero.png")
        if PREVIEW:
            hero = "preview_" + hero
        scene.render.filepath = str(DATA / hero)
        bpy.ops.render.render(write_still=True)
        print(f"[blender] 渲染完成 {hero}")

    # 采矿区特写：中心移到 p07 采石群
    qlon, qlat = 120.238, 37.1415
    qx, qy = lonlat_to_local(np.array([qlon]), np.array([qlat]))
    qx, qy = float(qx[0]), float(qy[0])
    cam_data.lens = 45
    cam.location = Vector((qx + 600, qy - 1650, 760))
    d2 = Vector((qx - 250, qy + 250, sample_z(qx, qy) + 50)) - cam.location
    cam.rotation_euler = d2.to_track_quat("-Z", "Y").to_euler()
    scene.render.resolution_x = 1920
    scene.render.resolution_y = 1080
    scene.render.filepath = str(DATA / (("preview_" if PREVIEW else "") + ("render_closeup_annotated.png" if ANNOTATE else "render_closeup.png")))
    bpy.ops.render.render(write_still=True)
    print(f"[blender] 渲染完成 {Path(scene.render.filepath).name}")