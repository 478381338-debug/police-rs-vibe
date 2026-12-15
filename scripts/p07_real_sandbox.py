#!/usr/bin/env python3
"""在 Blender 5.3 内构建精修版 P07 采石群实景三维沙盘（100% 真实遥感数据驱动）。

输入：
  out/p07_3d/pbr/core_terrain_meta.json   平滑核心区 Copernicus GLO-30 DEM
  out/p07_3d/pbr/T_Terrain_*.jpg/png      核心区 4K 校色正射 + 2K 法线 + 2K ORM
  out/p07_3d/pbr/T_Wall_* / T_Roof_* / T_Strata_* / T_Water_Normal.png
  out/p07_3d/buildings_extracted.geojson  真实提取建筑轮廓
  out/p07_3d/pbr/water_extracted.geojson  Sentinel-2 + 0.5m 融合真实水体
  out/p07_3d/pbr/trees_extracted.json     0.5m 影像提取真实林木冠层
  data/yantai_rs/p07_2023b/patches.geojson 真实变化检测图斑

输出：
  out/p07_3d/p07_real.blend               完整可编辑 Blender 5.3 工程（贴图已打包）
  out/p07_3d/p07_real.glb                 WebGL PBR 实景沙盘模型
  web/assets/p07/p07_real.glb             同步至前端静态资产
  web/assets/p07/buildings_extracted.geojson 同步建筑台账
  out/p07_3d/render_real_*.png            Cycles GPU 多视角精修成图（--render 时）

用法：
  blender -b --factory-startup --python-exit-code 1 -P scripts/p07_real_sandbox.py -- [--render] [--preview] [--annotate]
"""
from __future__ import annotations

import json
import math
import shutil
import sys
from pathlib import Path

import bmesh
import bpy
import numpy as np
from mathutils import Euler, Matrix, Vector
from mathutils.geometry import tessellate_polygon

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "out" / "p07_3d"
PBR = DATA / "pbr"
WEB_P07 = ROOT / "web" / "assets" / "p07"

ARGS = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else []
DO_RENDER = "--render" in ARGS
PREVIEW = "--preview" in ARGS
ANNOTATE = "--annotate" in ARGS or True  # 默认将真实预警图斑作为可显隐图层编入模型

# ---------------------------------------------------------------- 读取核心真实地形数据
tmeta = json.loads((PBR / "core_terrain_meta.json").read_text(encoding="utf-8"))
grid_m = np.asarray(tmeta["grid_m"], dtype=np.float64)
gh, gw = grid_m.shape
e0, n0, e1, n1 = tmeta["core_utm_bounds"]
cx, cy = tmeta["full_utm_center"]
IW, IS, IE, IN = tmeta["full_imagery_wgs84"]
Z_EXAG = float(tmeta["z_exag"])
G_MIN = float(tmeta["global_dem_min"])

elev_c = (grid_m - G_MIN) * Z_EXAG + G_MIN
# 将沙盘居中至原点附近（核心区中心为局部坐标 0, 0），便于 OrbitControls 旋转与灯光聚焦
core_cx = (e0 + e1) / 2.0
core_cy = (n0 + n1) / 2.0
core_w = e1 - e0
core_h = n1 - n0
elev_offset = float(elev_c.min())
elev_rel = elev_c - elev_offset  # 地形最低点落于 z = 0

print(
    f"[blender53] 核心地形 {gw}x{gh} ({core_w/1000:.2f}x{core_h/1000:.2f} km), "
    f"高差 {elev_rel.min():.1f}..{elev_rel.max():.1f} m (Z_EXAG={Z_EXAG})"
)

# ---------------------------------------------------------------- 坐标换算（与 p07_prepare_pbr_assets.py 严格一致）
A_ELL = 6378137.0
E2_ELL = 6.69437999014e-3
K0_UTM = 0.9996
LON0_UTM = math.radians(123.0)


def lonlat_to_utm(lon, lat):
    """WGS84 -> UTM 51N（向量化精确正向投影）。"""
    lon_r = np.radians(np.asarray(lon, dtype=np.float64))
    lat_r = np.radians(np.asarray(lat, dtype=np.float64))
    ep2 = E2_ELL / (1.0 - E2_ELL)
    sin_lat = np.sin(lat_r)
    cos_lat = np.cos(lat_r)
    tan_lat = np.tan(lat_r)
    n1 = A_ELL / np.sqrt(1.0 - E2_ELL * sin_lat * sin_lat)
    t1 = tan_lat * tan_lat
    c1 = ep2 * cos_lat * cos_lat
    a1 = cos_lat * (lon_r - LON0_UTM)
    m = A_ELL * (
        (1.0 - E2_ELL / 4.0 - 3.0 * E2_ELL**2 / 64.0 - 5.0 * E2_ELL**3 / 256.0) * lat_r
        - (3.0 * E2_ELL / 8.0 + 3.0 * E2_ELL**2 / 32.0 + 45.0 * E2_ELL**3 / 1024.0) * np.sin(2.0 * lat_r)
        + (15.0 * E2_ELL**2 / 256.0 + 45.0 * E2_ELL**3 / 1024.0) * np.sin(4.0 * lat_r)
        - (35.0 * E2_ELL**3 / 3072.0) * np.sin(6.0 * lat_r)
    )
    easting = 500000.0 + K0_UTM * n1 * (
        a1
        + (1.0 - t1 + c1) * a1**3 / 6.0
        + (5.0 - 18.0 * t1 + t1**2 + 72.0 * c1 - 58.0 * ep2) * a1**5 / 120.0
    )
    northing = K0_UTM * (
        m
        + n1
        * tan_lat
        * (
            a1**2 / 2.0
            + (5.0 - t1 + 9.0 * c1 + 4.0 * c1**2) * a1**4 / 24.0
            + (61.0 - 58.0 * t1 + t1**2 + 600.0 * c1 - 330.0 * ep2) * a1**6 / 720.0
        )
    )
    return easting, northing


def lonlat_to_scene(lon, lat):
    """WGS84 -> 沙盘局部米制坐标（核心区中心为 (0, 0)）。"""
    ex, ny = lonlat_to_utm(lon, lat)
    return ex - core_cx, ny - core_cy


def sample_z(x: float, y: float) -> float:
    """在平滑核心高程网格上双线性采样（返回相对高程 z >= 0）。"""
    fx = (x + core_w / 2.0) / core_w * (gw - 1)
    fy = (core_h / 2.0 - y) / core_h * (gh - 1)
    fx = max(0.0, min(gw - 1.0001, fx))
    fy = max(0.0, min(gh - 1.0001, fy))
    i, j = int(fx), int(fy)
    tx, ty = fx - i, fy - j
    return float(
        elev_rel[j, i] * (1.0 - tx) * (1.0 - ty)
        + elev_rel[j, i + 1] * tx * (1.0 - ty)
        + elev_rel[j + 1, i] * (1.0 - tx) * ty
        + elev_rel[j + 1, i + 1] * tx * ty
    )


# ---------------------------------------------------------------- 场景与集合初始化
bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.unit_settings.system = "METRIC"
scene.unit_settings.scale_length = 1.0


def make_collection(name: str):
    col = bpy.data.collections.new(name)
    scene.collection.children.link(col)
    return col


col_terrain = make_collection("01_Terrain")
col_plinth = make_collection("02_Plinth")
col_water = make_collection("03_Water")
col_buildings = make_collection("04_Buildings")
col_trees = make_collection("05_Vegetation")
col_warning = make_collection("06_WarningOverlay")
col_lights = make_collection("07_Lighting_Cameras")


def link_obj(ob, col):
    col.objects.link(ob)
    return ob


# ---------------------------------------------------------------- glTF PBR 材质工具
def ensure_gltf_ao_group():
    """创建 Blender glTF 2.0 导出器识别的 'glTF Settings' 节点组，用于输出 occlusionTexture。"""
    if "glTF Settings" in bpy.data.node_groups:
        return bpy.data.node_groups["glTF Settings"]
    ng = bpy.data.node_groups.new("glTF Settings", "ShaderNodeTree")
    ng.interface.new_socket(name="Occlusion", in_out="INPUT", socket_type="NodeSocketFloat")
    return ng


GLTF_AO_GROUP = ensure_gltf_ao_group()
_IMG_CACHE: dict[tuple[str, str], bpy.types.Image] = {}


def load_img(path: Path, colorspace: str = "sRGB") -> bpy.types.Image:
    key = (str(path), colorspace)
    if key in _IMG_CACHE:
        return _IMG_CACHE[key]
    img = bpy.data.images.load(str(path), check_existing=False)
    img.colorspace_settings.name = colorspace
    _IMG_CACHE[key] = img
    return img


def make_pbr_mat(
    name: str,
    base_color=(0.8, 0.8, 0.8),
    roughness=0.8,
    metallic=0.0,
    specular=0.5,
    albedo_path: Path | None = None,
    tint_color=None,
    normal_path: Path | None = None,
    normal_strength: float = 1.0,
    orm_path: Path | None = None,
    emission_color=None,
    emission_strength: float = 0.0,
    uv_scale=(1.0, 1.0),
    ior: float = 1.5,
    alpha: float = 1.0,
):
    mat = bpy.data.materials.new(name)
    nt = mat.node_tree
    bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
    bsdf.inputs["Base Color"].default_value = (*base_color, 1.0)
    bsdf.inputs["Roughness"].default_value = roughness
    bsdf.inputs["Metallic"].default_value = metallic
    bsdf.inputs["Specular IOR Level"].default_value = specular
    bsdf.inputs["IOR"].default_value = ior
    if alpha < 0.999:
        bsdf.inputs["Alpha"].default_value = alpha
        mat.surface_render_method = "BLENDED"

    mapping = None
    if uv_scale != (1.0, 1.0):
        tc = nt.nodes.new("ShaderNodeTexCoord")
        tc.location = (-920, 0)
        mapping = nt.nodes.new("ShaderNodeMapping")
        mapping.location = (-720, 0)
        mapping.inputs["Scale"].default_value = (uv_scale[0], uv_scale[1], 1.0)
        nt.links.new(tc.outputs["UV"], mapping.inputs["Vector"])

    def connect_uv(tex_node):
        if mapping is not None:
            nt.links.new(mapping.outputs["Vector"], tex_node.inputs["Vector"])

    if albedo_path and albedo_path.exists():
        tex = nt.nodes.new("ShaderNodeTexImage")
        tex.location = (-460, 260)
        tex.image = load_img(albedo_path, "sRGB")
        connect_uv(tex)
        if tint_color is not None:
            # 用 Mix Multiply 将物理色偏与通用立面纹理相乘（Cycles 与 glTF 均支持纯色或直接连）
            # 注意：glTF 仅导出简单 BaseColor 贴图，若需稳定导出不同墙色，优先在贴图上或拆分材质；
            # 这里仅在无贴图时使用纯色，有贴图时直连并在立面贴图生成对应颜色
            nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
        else:
            nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])

    if orm_path and orm_path.exists():
        orm_tex = nt.nodes.new("ShaderNodeTexImage")
        orm_tex.location = (-460, -40)
        orm_tex.image = load_img(orm_path, "Non-Color")
        connect_uv(orm_tex)
        sep = nt.nodes.new("ShaderNodeSeparateColor")
        sep.location = (-200, -40)
        nt.links.new(orm_tex.outputs["Color"], sep.inputs["Color"])
        nt.links.new(sep.outputs["Green"], bsdf.inputs["Roughness"])
        if metallic > 0.0:
            bsdf.inputs["Metallic"].default_value = metallic
        else:
            nt.links.new(sep.outputs["Blue"], bsdf.inputs["Metallic"])
        # 接入 glTF Settings Occlusion 节点，确保 glTF 导出 occlusionTexture
        ao_node = nt.nodes.new("ShaderNodeGroup")
        ao_node.node_tree = GLTF_AO_GROUP
        ao_node.location = (60, -240)
        nt.links.new(sep.outputs["Red"], ao_node.inputs["Occlusion"])

    if normal_path and normal_path.exists():
        ntex = nt.nodes.new("ShaderNodeTexImage")
        ntex.location = (-460, -340)
        ntex.image = load_img(normal_path, "Non-Color")
        connect_uv(ntex)
        nmap = nt.nodes.new("ShaderNodeNormalMap")
        nmap.location = (-180, -340)
        nmap.space = "TANGENT"
        nmap.inputs["Strength"].default_value = normal_strength
        nt.links.new(ntex.outputs["Color"], nmap.inputs["Color"])
        nt.links.new(nmap.outputs["Normal"], bsdf.inputs["Normal"])

    if emission_color is not None and emission_strength > 0:
        bsdf.inputs["Emission Color"].default_value = (*emission_color, 1.0)
        bsdf.inputs["Emission Strength"].default_value = emission_strength

    return mat


wall_white_img = PBR / "T_Wall_White.jpg"
wall_beige_img = PBR / "T_Wall_Beige.jpg"
wall_warm_img = PBR / "T_Wall_Warm.jpg"

# ---------------------------------------------------------------- 1. 地形曲面（平滑 DEM + 4K 紧裁正射 + 法线 + ORM）
xs_l = np.linspace(-core_w / 2.0, core_w / 2.0, gw, dtype=np.float64)
ys_l = np.linspace(core_h / 2.0, -core_h / 2.0, gh, dtype=np.float64)  # 行 0 在北
lx_grid, ly_grid = np.meshgrid(xs_l, ys_l)
u_grid = np.linspace(0.0, 1.0, gw, dtype=np.float64)
v_grid = np.linspace(1.0, 0.0, gh, dtype=np.float64)  # 图像顶部(行0/北)对应 v=1
uu_grid, vv_grid = np.meshgrid(u_grid, v_grid)

verts_t = np.column_stack([lx_grid.ravel(), ly_grid.ravel(), elev_rel.ravel()])
uvs_t = np.column_stack([uu_grid.ravel(), vv_grid.ravel()])

# 向量化构建地形面索引
jj, ii = np.meshgrid(np.arange(gh - 1), np.arange(gw - 1), indexing="ij")
a_idx = (jj * gw + ii).ravel()
faces_t = np.column_stack([a_idx, a_idx + gw, a_idx + gw + 1, a_idx + 1]).tolist()

terrain_mesh = bpy.data.meshes.new("Terrain_Surface_Mesh")
terrain_mesh.from_pydata(verts_t.tolist(), [], faces_t)
terrain_mesh.validate()
terrain_mesh.update()

uv_layer = terrain_mesh.uv_layers.new(name="UVMap")
loop_vidx = np.empty(len(terrain_mesh.loops), dtype=np.int32)
terrain_mesh.loops.foreach_get("vertex_index", loop_vidx)
loop_uv = np.empty(len(terrain_mesh.loops) * 2, dtype=np.float32)
loop_uv[0::2] = uvs_t[loop_vidx, 0]
loop_uv[1::2] = uvs_t[loop_vidx, 1]
uv_layer.data.foreach_set("uv", loop_uv)
terrain_mesh.shade_smooth()

terrain_obj = link_obj(bpy.data.objects.new("Terrain_Surface", terrain_mesh), col_terrain)
mat_terrain = make_pbr_mat(
    "M_Terrain_Orthophoto",
    albedo_path=PBR / "T_Terrain_Albedo.jpg",
    normal_path=PBR / "T_Terrain_Normal.png",
    normal_strength=0.65,
    orm_path=PBR / "T_Terrain_ORM.png",
    specular=0.35,
)
# 边缘不重复
for n in mat_terrain.node_tree.nodes:
    if n.type == "TEX_IMAGE":
        n.extension = "EXTEND"
terrain_obj.data.materials.append(mat_terrain)

# ---------------------------------------------------------------- 2. 沙盘地质剖面侧壁 + 展馆级建筑底座
base_z = -175.0
perimeter = []
for i in range(gw):
    perimeter.append(i)  # 北边 西->东
for j in range(1, gh):
    perimeter.append(j * gw + (gw - 1))  # 东边 北->南
for i in range(gw - 2, -1, -1):
    perimeter.append((gh - 1) * gw + i)  # 南边 东->西
for j in range(gh - 2, 0, -1):
    perimeter.append(j * gw)  # 西边 南->北

side_verts, side_faces, side_uvs_per_face = [], [], []
cum_dist = 0.0
perim_pts = [verts_t[pid] for pid in perimeter]
perim_u = [0.0]
for k in range(len(perim_pts)):
    p0 = perim_pts[k]
    p1 = perim_pts[(k + 1) % len(perim_pts)]
    cum_dist += math.hypot(p1[0] - p0[0], p1[1] - p0[1])
    perim_u.append(cum_dist / 1600.0)  # 每 1600m 平铺一次 2048px 地质剖面

for k in range(len(perim_pts)):
    p0 = perim_pts[k]
    p1 = perim_pts[(k + 1) % len(perim_pts)]
    u0, u1 = perim_u[k], perim_u[k + 1]
    idx = len(side_verts)
    side_verts += [
        (float(p0[0]), float(p0[1]), float(p0[2])),
        (float(p1[0]), float(p1[1]), float(p1[2])),
        (float(p1[0]), float(p1[1]), base_z),
        (float(p0[0]), float(p0[1]), base_z),
    ]
    # 外法线朝外（按顺时针绕圈，顶边 p0->p1 向右，底边向下，则 (p0_top, p0_bot, p1_bot, p1_top) 法线朝外）
    side_faces.append((idx, idx + 3, idx + 2, idx + 1))
    side_uvs_per_face.append([(u0, 1.0), (u0, 0.0), (u1, 0.0), (u1, 1.0)])

skirt_mesh = bpy.data.meshes.new("Terrain_Skirt_Mesh")
skirt_mesh.from_pydata(side_verts, [], side_faces)
skirt_mesh.validate()
skirt_mesh.update()
uv_s = skirt_mesh.uv_layers.new(name="UVMap")
for fi, poly in enumerate(skirt_mesh.polygons):
    fuv = side_uvs_per_face[fi]
    for k, li in enumerate(poly.loop_indices):
        uv_s.data[li].uv = fuv[k]

skirt_obj = link_obj(bpy.data.objects.new("Terrain_Skirt", skirt_mesh), col_plinth)
mat_strata = make_pbr_mat(
    "M_Terrain_Strata",
    albedo_path=PBR / "T_Strata_Albedo.jpg",
    normal_path=PBR / "T_Strata_Normal.png",
    normal_strength=0.85,
    roughness=0.88,
    specular=0.22,
)
skirt_obj.data.materials.append(mat_strata)

# 展馆级阶梯斜切建筑沙盘底座（深岩板灰 + 细金属基准线）
def build_beveled_box_mesh(name: str, sx: float, sy: float, z0: float, z1: float, bevel_w: float = 12.0):
    bm = bmesh.new()
    bmesh.ops.create_cube(bm, size=1.0)
    for v in bm.verts:
        v.co.x *= sx
        v.co.y *= sy
        v.co.z = z0 if v.co.z < 0 else z1
    bmesh.ops.bevel(
        bm,
        geom=list(bm.edges),
        offset=bevel_w,
        segments=2,
        affect="EDGES",
        clamp_overlap=True,
    )
    bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    me.update()
    return me


plinth_upper = build_beveled_box_mesh(
    "Plinth_Upper_Mesh", core_w + 90.0, core_h + 90.0, base_z - 42.0, base_z + 2.0, bevel_w=8.0
)
plinth_lower = build_beveled_box_mesh(
    "Plinth_Lower_Mesh", core_w + 150.0, core_h + 150.0, base_z - 96.0, base_z - 40.0, bevel_w=12.0
)
# 合并上下双阶底座
bm_p = bmesh.new()
bm_p.from_mesh(plinth_upper)
bm_p.from_mesh(plinth_lower)
plinth_mesh = bpy.data.meshes.new("Plinth_Base_Mesh")
bm_p.to_mesh(plinth_mesh)
bm_p.free()
bpy.data.meshes.remove(plinth_upper)
bpy.data.meshes.remove(plinth_lower)

plinth_obj = link_obj(bpy.data.objects.new("Plinth_Base", plinth_mesh), col_plinth)
mat_plinth = make_pbr_mat(
    "M_Plinth_Slate",
    base_color=(0.065, 0.082, 0.105),  # 深青灰阳极氧化石材/金属感
    roughness=0.44,
    metallic=0.28,
    specular=0.5,
)
plinth_obj.data.materials.append(mat_plinth)

# 底座精密基准镶边线（克制高雅的青铜-青色细边）
trim_mesh = build_beveled_box_mesh(
    "Plinth_Trim_Mesh", core_w + 96.0, core_h + 96.0, base_z - 8.0, base_z - 1.5, bevel_w=1.8
)
trim_obj = link_obj(bpy.data.objects.new("Plinth_Trim", trim_mesh), col_plinth)
mat_trim = make_pbr_mat(
    "M_Plinth_Trim",
    base_color=(0.12, 0.48, 0.52),
    roughness=0.30,
    metallic=0.65,
    specular=0.55,
    emission_color=(0.10, 0.55, 0.62),
    emission_strength=0.35,
)
trim_obj.data.materials.append(mat_trim)

# ---------------------------------------------------------------- 3. 真实水体（Sentinel-2 + 0.5m 融合水库与矿坑积水）
wpath = PBR / "water_extracted.geojson"
if wpath.exists():
    wdata = json.loads(wpath.read_text(encoding="utf-8"))
    wv, wf, wuv = [], [], []
    for feat in wdata.get("features", []):
        g = feat.get("geometry") or {}
        if g.get("type") != "Polygon":
            continue
        ring = g["coordinates"][0]
        if len(ring) < 4:
            continue
        lons_w = np.array([p[0] for p in ring[:-1]], dtype=np.float64)
        lats_w = np.array([p[1] for p in ring[:-1]], dtype=np.float64)
        wx, wy = lonlat_to_scene(lons_w, lats_w)
        pts2d = [Vector((float(x), float(y), 0.0)) for x, y in zip(wx, wy)]
        tris = tessellate_polygon([pts2d])
        if not tris:
            continue
        # 采样水体岸线内部高程，水面稳稳嵌入已下切的水盆中（零悬浮穿帮）
        zs_w = [sample_z(float(x), float(y)) for x, y in zip(wx, wy)]
        zw = float(np.percentile(zs_w, 40)) + 0.55
        off = len(wv)
        for x, y in zip(wx, wy):
            wv.append((float(x), float(y), zw))
            wuv.append((float(x) / 36.0, float(y) / 36.0))
        for t in tris:
            v0, v1, v2 = Vector(wv[off + t[0]]), Vector(wv[off + t[1]]), Vector(wv[off + t[2]])
            area2 = (v1 - v0).cross(v2 - v0)
            if area2.length < 1e-3:
                continue
            if area2.z < 0:
                wf.append((off + t[0], off + t[2], off + t[1]))
            else:
                wf.append((off + t[0], off + t[1], off + t[2]))
    if wf:
        wmesh = bpy.data.meshes.new("Water_Surface_Mesh")
        wmesh.from_pydata(wv, [], wf)
        # 用 bmesh 清理退化面/孤立点并统一外法线朝 +Z
        bm_w = bmesh.new()
        bm_w.from_mesh(wmesh)
        bmesh.ops.remove_doubles(bm_w, verts=list(bm_w.verts), dist=0.05)
        bmesh.ops.dissolve_degenerate(bm_w, dist=0.05, edges=list(bm_w.edges))
        loose_v = [v for v in bm_w.verts if not v.link_faces]
        if loose_v:
            bmesh.ops.delete(bm_w, geom=loose_v, context="VERTS")
        for f in bm_w.faces:
            if f.normal.z < 0:
                f.normal_flip()
        bm_w.to_mesh(wmesh)
        bm_w.free()
        wmesh.validate()
        wmesh.update()
        uv_w = wmesh.uv_layers.new(name="UVMap")
        for poly in wmesh.polygons:
            for li in poly.loop_indices:
                vco = wmesh.vertices[wmesh.loops[li].vertex_index].co
                uv_w.data[li].uv = (vco.x / 36.0, vco.y / 36.0)
        wmesh.shade_smooth()
        wobj = link_obj(bpy.data.objects.new("Water_Surface", wmesh), col_water)
        mat_water = make_pbr_mat(
            "M_Water_Physical",
            base_color=(0.024, 0.095, 0.125),
            roughness=0.09,
            metallic=0.05,
            specular=0.65,
            ior=1.333,
            normal_path=PBR / "T_Water_Normal.png",
            normal_strength=0.38,
        )
        wobj.data.materials.append(mat_water)
        print(f"[blender53] 真实水体: {len(wdata.get('features', []))} 处, {len(wmesh.polygons)} 面")

# ---------------------------------------------------------------- 4. 精修建筑群（修复山墙材质 + 立面贴图 + 屋檐厚度 + 屋脊 + 厂房天窗）
bdata = json.loads((DATA / "buildings_extracted.geojson").read_text(encoding="utf-8"))

wall_geo: dict[str, tuple[list, list, list]] = {}
roof_geo: dict[str, tuple[list, list, list]] = {}
trim_geo: tuple[list, list, list] = ([], [], [])  # 屋脊/檐口压条/厂房天窗


def store_uv(geo_dict, key, vs, fs, fuvs):
    V, F, U = geo_dict.setdefault(key, ([], [], []))
    off = len(V)
    V.extend(vs)
    F.extend(tuple(i + off for i in f) for f in fs)
    U.extend(fuvs)


def store_trim(vs, fs):
    V, F, U = trim_geo
    off = len(V)
    V.extend(vs)
    F.extend(tuple(i + off for i in f) for f in fs)
    U.extend([[(0.0, 0.0)] * len(f) for f in fs])


def roof_bucket(rgb):
    r, g, b = [max(0.0, min(1.0, v / 255.0)) for v in rgb]
    if b > r * 1.05 and b > g * 1.01:
        return "roof_blue"
    if r > g * 1.13 and g > b * 1.03:
        return "roof_red"
    if r > g * 1.03 and g > b * 1.02:
        return "roof_orange"
    if max(r, g, b) - min(r, g, b) < 0.07:
        return "roof_white" if (r + g + b) / 3 > 0.56 else "roof_gray"
    return "roof_brown"


def add_refined_building(
    bcx, bcy, u, v, w, d, z0, ze, rh, kind, wall_key, roof_key, split=1
):
    """构建带建筑立面 UV、山墙归属墙体、双面厚度挑檐、屋脊梁及工业天窗的精修建筑。"""
    def P(a, b, z):
        return (float(bcx + u[0] * a + v[0] * b), float(bcy + u[1] * a + v[1] * b), float(z))

    # 保证局部坐标 (u, v, +Z) 为右手系，从而面法线全部精确朝外！
    cross_z = u[0] * v[1] - u[1] * v[0]
    if cross_z < 0:
        v = -v

    wall_h = max(2.2, ze - z0)
    z_bot = z0 - 2.8  # 深入山坡 2.8m，杜绝坡地悬空

    # ---- A. 墙体（四面外墙 + 正确世界尺度 UV）
    # 四角逆时针：(-w/2,-d/2) -> (+w/2,-d/2) -> (+w/2,+d/2) -> (-w/2,+d/2)
    corners = [(-w / 2, -d / 2), (w / 2, -d / 2), (w / 2, d / 2), (-w / 2, d / 2)]
    w_vs, w_fs, w_uvs = [], [], []
    tile_w = 11.0 if kind != "industrial" else 14.0
    v_bot = -(z0 - z_bot) / max(1.0, wall_h)  # 地下部分向下延展，地上 0..1 恰好对齐勒脚+窗带+檐口
    for i in range(4):
        j = (i + 1) % 4
        c0, c1 = corners[i], corners[j]
        seg_len = math.hypot(c1[0] - c0[0], c1[1] - c0[1])
        u_rep = max(0.5, round(seg_len / tile_w * 2.0) / 2.0)
        idx = len(w_vs)
        w_vs += [
            P(c0[0], c0[1], z_bot),
            P(c1[0], c1[1], z_bot),
            P(c1[0], c1[1], ze),
            P(c0[0], c0[1], ze),
        ]
        w_fs.append((idx, idx + 1, idx + 2, idx + 3))
        w_uvs.append([(0.0, v_bot), (u_rep, v_bot), (u_rep, 1.0), (0.0, 1.0)])

    # ---- B. 工业平顶/低坡厂房（女儿墙压顶 + 低坡双面彩钢顶 + 大厂房采光天窗）
    if kind == "industrial":
        store_uv(wall_geo, wall_key, w_vs, w_fs, w_uvs)
        ov = 0.35
        rh_ind = min(1.6, max(0.55, d * 0.08))
        thick = 0.24
        # 双坡低矮工业屋面（顶面 + 檐口封边）
        rv, rf, ruv = [], [], []
        u_len = (w + 2 * ov) / 6.0
        v_len = (d / 2 + ov) / 6.0
        for side in (-1, 1):
            a0, a1 = -(w / 2 + ov), (w / 2 + ov)
            e0 = P(a0, side * (d / 2 + ov), ze)
            e1 = P(a1, side * (d / 2 + ov), ze)
            r0 = P(a0, 0.0, ze + rh_ind)
            r1 = P(a1, 0.0, ze + rh_ind)
            idx = len(rv)
            if side == -1:
                rv += [e0, e1, r1, r0]
            else:
                rv += [e1, e0, r0, r1]
            rf.append((idx, idx + 1, idx + 2, idx + 3))
            ruv.append([(0.0, 0.0), (u_len, 0.0), (u_len, v_len), (0.0, v_len)])
            # 檐口垂直封边
            idx2 = len(rv)
            e0_b = P(a0, side * (d / 2 + ov), ze - thick)
            e1_b = P(a1, side * (d / 2 + ov), ze - thick)
            if side == -1:
                rv += [e0_b, e1_b, e1, e0]
            else:
                rv += [e1_b, e0_b, e0, e1]
            rf.append((idx2, idx2 + 1, idx2 + 2, idx2 + 3))
            ruv.append([(0.0, 0.0), (u_len, 0.0), (u_len, 0.1), (0.0, 0.1)])
        store_uv(roof_geo, roof_key, rv, rf, ruv)

        # 工业两端山墙（放入墙体材质组！）
        gv, gf, guv = [], [], []
        for s_end in (-1, 1):
            a_end = s_end * (w / 2)
            idx = len(gv)
            p_l = P(a_end, -d / 2, ze)
            p_r = P(a_end, d / 2, ze)
            p_t = P(a_end, 0.0, ze + rh_ind)
            if s_end == 1:
                gv += [p_l, p_r, p_t]
            else:
                gv += [p_r, p_l, p_t]
            gf.append((idx, idx + 1, idx + 2))
            guv.append([(0.0, 0.85), (1.0, 0.85), (0.5, 1.0)])
        store_uv(wall_geo, wall_key, gv, gf, guv)

        # 大型厂房增加屋脊采光气楼/通风器（提升剪影层次）
        if w * d > 320.0 and w > 18.0 and d > 9.0:
            mw, md, mh = w * 0.62, min(2.6, d * 0.22), 0.95
            mz0 = ze + rh_ind - 0.15
            mz1 = mz0 + mh
            tv = [
                P(-mw / 2, -md / 2, mz0), P(mw / 2, -md / 2, mz0),
                P(mw / 2, md / 2, mz0), P(-mw / 2, md / 2, mz0),
                P(-mw / 2, -md / 2, mz1), P(mw / 2, -md / 2, mz1),
                P(mw / 2, md / 2, mz1), P(-mw / 2, md / 2, mz1),
            ]
            tf = [
                (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7), (4, 5, 6, 7)
            ]
            store_trim(tv, tf)
        return

    # ---- C. 住宅与公共建筑坡屋顶（修复山墙归属墙体 + 双面挑檐厚度 + 屋脊压瓦）
    ov = 0.45
    thick = 0.22
    n_seg = max(1, int(split))
    seg = w / n_seg

    # 两端山墙属于墙体（修正原代码把山墙涂成屋顶红色的 bug！）
    for s_end in (-1, 1):
        a_end = s_end * (w / 2)
        idx = len(w_vs)
        p_l = P(a_end, -d / 2, ze)
        p_r = P(a_end, d / 2, ze)
        p_t = P(a_end, 0.0, ze + rh)
        if s_end == 1:
            w_vs += [p_l, p_r, p_t]
        else:
            w_vs += [p_r, p_l, p_t]
        w_fs.append((idx, idx + 1, idx + 2))
        # 山墙取墙体上部纯灰泥区域 UV，不出现半截窗户
        w_uvs.append([(0.0, 0.92), (1.0, 0.92), (0.5, 0.98)])
    store_uv(wall_geo, wall_key, w_vs, w_fs, w_uvs)

    rv, rf, ruv = [], [], []
    slope_len = math.hypot(d / 2 + ov, rh)
    v_rep = max(0.5, slope_len / 4.2)

    for k in range(n_seg):
        a0 = -w / 2 + k * seg - (ov if k == 0 else 0.0)
        a1 = -w / 2 + (k + 1) * seg + (ov if k == n_seg - 1 else 0.0)
        u_rep = max(0.5, (a1 - a0) / 4.2)
        # 稍微错开排屋微高差，消除长排屋的机械死板感
        dh_k = ((k % 2) * 0.14) if n_seg > 1 else 0.0
        z_eave = ze + dh_k
        z_ridge = ze + rh + dh_k

        for side in (-1, 1):
            e0 = P(a0, side * (d / 2 + ov), z_eave)
            e1 = P(a1, side * (d / 2 + ov), z_eave)
            r0 = P(a0, 0.0, z_ridge)
            r1 = P(a1, 0.0, z_ridge)
            # 屋顶上坡面
            idx = len(rv)
            if side == -1:
                rv += [e0, e1, r1, r0]
            else:
                rv += [e1, e0, r0, r1]
            rf.append((idx, idx + 1, idx + 2, idx + 3))
            ruv.append([(0.0, 0.0), (u_rep, 0.0), (u_rep, v_rep), (0.0, v_rep)])

            # 屋檐立面封边（厚度 thick，防止低角度看到纸片屋顶）
            e0_b = P(a0, side * (d / 2 + ov), z_eave - thick)
            e1_b = P(a1, side * (d / 2 + ov), z_eave - thick)
            idx2 = len(rv)
            if side == -1:
                rv += [e0_b, e1_b, e1, e0]
            else:
                rv += [e1_b, e0_b, e0, e1]
            rf.append((idx2, idx2 + 1, idx2 + 2, idx2 + 3))
            ruv.append([(0.0, 0.0), (u_rep, 0.0), (u_rep, 0.08), (0.0, 0.08)])

            # 屋檐底面（从低空仰视不穿帮）
            e0_in = P(a0, side * (d / 2), z_eave - thick)
            e1_in = P(a1, side * (d / 2), z_eave - thick)
            idx3 = len(rv)
            if side == -1:
                rv += [e0_in, e1_in, e1_b, e0_b]
            else:
                rv += [e1_in, e0_in, e0_b, e1_b]
            rf.append((idx3, idx3 + 1, idx3 + 2, idx3 + 3))
            ruv.append([(0.0, 0.0), (u_rep, 0.0), (u_rep, 0.1), (0.0, 0.1)])

        # 屋脊压瓦梁（屋顶脊线立体收口）
        rw_r, rh_r = 0.22, 0.18
        tv = [
            P(a0, -rw_r, z_ridge - 0.05), P(a1, -rw_r, z_ridge - 0.05),
            P(a1, rw_r, z_ridge - 0.05), P(a0, rw_r, z_ridge - 0.05),
            P(a0, 0.0, z_ridge + rh_r), P(a1, 0.0, z_ridge + rh_r),
        ]
        tf = [(0, 1, 5, 4), (2, 3, 4, 5), (3, 0, 4), (1, 2, 5)]
        store_trim(tv, tf)

    store_uv(roof_geo, roof_key, rv, rf, ruv)


b_built = 0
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
    bx, by = lonlat_to_scene(lons_r, lats_r)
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
    if w < 2.6 or d < 2.6:
        continue
    if d > w:
        u, v, w, d = v, u, d, w
    center = c + u * float((pu.max() + pu.min()) / 2) + v * float((pv.max() + pv.min()) / 2)
    if abs(center[0]) > core_w / 2.0 - 10.0 or abs(center[1]) > core_h / 2.0 - 10.0:
        continue
    zs = [
        sample_z(
            float(center[0] + u[0] * sx * w / 2 + v[0] * sy * d / 2),
            float(center[1] + u[1] * sx * w / 2 + v[1] * sy * d / 2),
        )
        for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))
    ]
    # 微小确定性错位（±0.04m），彻底杜绝相邻建筑共面 z-fighting
    bid_hash = abs(hash(props.get("id") or b_built))
    j_w = ((bid_hash % 17) - 8) * 0.008
    j_d = (((bid_hash // 17) % 17) - 8) * 0.008
    j_z = (((bid_hash // 289) % 15) - 7) * 0.012
    w = max(2.6, w + j_w)
    d = max(2.6, d + j_d)
    z0 = max(zs) + 0.15 + j_z
    h = float(props.get("height_m") or 4.8)
    kind = props.get("kind") or "residential"
    if kind == "industrial":
        ze = z0 + max(3.6, h)
        rh = 0.0
        wall_key = "wall_ind"
    else:
        rh = min(2.3, max(1.0, d * 0.22))
        ze = z0 + max(2.9, h - rh * 0.7)
        if kind == "public":
            wall_key = "wall_beige"
        else:
            wall_key = ("wall_white", "wall_warm", "wall_beige")[bid_hash % 3]
    roof_key = roof_bucket(props.get("roof_rgb") or [170, 145, 125])
    splits = 1
    if kind == "residential" and w > 19.0:
        splits = max(1, min(14, int(round(w / 12.0))))
    add_refined_building(center[0], center[1], u, v, w, d, z0, ze, rh, kind, wall_key, roof_key, splits)
    b_built += 1

print(f"[blender53] 精修建筑: {b_built} 栋")


def build_uv_mesh_obj(name: str, V, F, U, mat, col):
    me = bpy.data.meshes.new(name + "_Mesh")
    me.from_pydata(V, [], F)
    me.validate()
    me.update()
    uv = me.uv_layers.new(name="UVMap")
    for fi, poly in enumerate(me.polygons):
        fuv = U[fi]
        for k, li in enumerate(poly.loop_indices):
            uv.data[li].uv = fuv[k]
    ob = link_obj(bpy.data.objects.new(name, me), col)
    ob.data.materials.append(mat)
    return ob


WALL_MATS = {
    "wall_white": make_pbr_mat(
        "M_Wall_White",
        albedo_path=wall_white_img,
        normal_path=PBR / "T_Wall_Res_Normal.png",
        normal_strength=0.75,
        orm_path=PBR / "T_Wall_Res_ORM.png",
        specular=0.45,
    ),
    "wall_warm": make_pbr_mat(
        "M_Wall_Warm",
        albedo_path=wall_warm_img,
        normal_path=PBR / "T_Wall_Res_Normal.png",
        normal_strength=0.75,
        orm_path=PBR / "T_Wall_Res_ORM.png",
        specular=0.45,
    ),
    "wall_beige": make_pbr_mat(
        "M_Wall_Beige",
        albedo_path=wall_beige_img,
        normal_path=PBR / "T_Wall_Res_Normal.png",
        normal_strength=0.75,
        orm_path=PBR / "T_Wall_Res_ORM.png",
        specular=0.45,
    ),
    "wall_ind": make_pbr_mat(
        "M_Wall_Industrial",
        albedo_path=PBR / "T_Wall_Ind_Albedo.jpg",
        normal_path=PBR / "T_Wall_Ind_Normal.png",
        normal_strength=0.85,
        orm_path=PBR / "T_Wall_Ind_ORM.png",
        specular=0.5,
    ),
}

ROOF_SPECS = {
    "roof_red": ((0.38, 0.125, 0.082), 0.78, 0.0, "T_Roof_Tile_Normal.png", 0.75),
    "roof_orange": ((0.50, 0.225, 0.112), 0.78, 0.0, "T_Roof_Tile_Normal.png", 0.75),
    "roof_brown": ((0.27, 0.185, 0.132), 0.82, 0.0, "T_Roof_Tile_Normal.png", 0.70),
    "roof_blue": ((0.12, 0.23, 0.35), 0.46, 0.18, "T_Roof_Metal_Normal.png", 0.65),
    "roof_gray": ((0.33, 0.35, 0.37), 0.72, 0.06, "T_Roof_Metal_Normal.png", 0.55),
    "roof_white": ((0.56, 0.57, 0.55), 0.64, 0.05, "T_Roof_Metal_Normal.png", 0.50),
}

for key, (V, F, U) in wall_geo.items():
    build_uv_mesh_obj(f"Buildings_Wall_{key}", V, F, U, WALL_MATS[key], col_buildings)

for key, (V, F, U) in roof_geo.items():
    col_rgb, rough, met, nfile, nstr = ROOF_SPECS[key]
    rmat = make_pbr_mat(
        f"M_{key}",
        base_color=col_rgb,
        roughness=rough,
        metallic=met,
        normal_path=PBR / nfile,
        normal_strength=nstr,
        specular=0.45,
    )
    build_uv_mesh_obj(f"Buildings_Roof_{key}", V, F, U, rmat, col_buildings)

if trim_geo[1]:
    mat_rtrim = make_pbr_mat(
        "M_Roof_RidgeTrim",
        base_color=(0.22, 0.22, 0.23),
        roughness=0.68,
        metallic=0.10,
        specular=0.4,
    )
    me_trim = bpy.data.meshes.new("Buildings_Trim_Mesh")
    me_trim.from_pydata(trim_geo[0], [], trim_geo[1])
    me_trim.validate()
    me_trim.update()
    ob_trim = link_obj(bpy.data.objects.new("Buildings_Trim", me_trim), col_buildings)
    ob_trim.data.materials.append(mat_rtrim)

# ---------------------------------------------------------------- 5. 真实林木/果园冠层（低面精雕建筑沙盘树木）
tpath = PBR / "trees_extracted.json"
if tpath.exists():
    tdata = json.loads(tpath.read_text(encoding="utf-8"))
    trees = tdata.get("trees", [])
    bm_trunk = bmesh.new()
    bm_foliage = {"pine": bmesh.new(), "broadleaf": bmesh.new(), "orchard": bmesh.new()}

    # 预构基础树冠原型（极简面数，兼顾沙盘精致轮廓与 WebGL 60FPS）
    def add_cone(bm, center: Vector, radius: float, height: float, segs: int = 6, rot_z: float = 0.0):
        m = Matrix.Translation(center + Vector((0, 0, height * 0.5))) @ Euler((0, 0, rot_z), "XYZ").to_matrix().to_4x4()
        bmesh.ops.create_cone(
            bm, cap_ends=True, cap_tris=False, segments=segs, radius1=radius, radius2=0.05 * radius, depth=height, matrix=m
        )

    def add_crown_ico(bm, center: Vector, rx: float, ry: float, rz: float, rot_z: float = 0.0):
        m = (
            Matrix.Translation(center)
            @ Euler((0, 0, rot_z), "XYZ").to_matrix().to_4x4()
            @ Matrix.Diagonal((rx, ry, rz, 1.0))
        )
        bmesh.ops.create_icosphere(bm, subdivisions=1, radius=1.0, matrix=m)

    for t in trees:
        tx = float(t["utm_x"]) - core_cx
        ty = float(t["utm_y"]) - core_cy
        if abs(tx) > core_w / 2.0 - 15.0 or abs(ty) > core_h / 2.0 - 15.0:
            continue
        tz = sample_z(tx, ty) - 0.5
        rad = float(t["radius_m"])
        h_m = float(t["height_m"])
        kind = t["kind"]
        rot = float(t["rot"])

        # 树干（5 边形锥柱，深入地面 0.5m）
        tr_h = h_m * (0.38 if kind != "pine" else 0.30)
        add_cone(bm_trunk, Vector((tx, ty, tz)), rad * 0.14, tr_h, segs=5, rot_z=rot)

        bm_f = bm_foliage.get(kind, bm_foliage["broadleaf"])
        if kind == "pine":
            # 更自然丰满的三簇错落针叶冠（摆脱尖锐几何圆锥感）
            add_crown_ico(bm_f, Vector((tx, ty, tz + tr_h + rad * 0.45)), rad * 0.92, rad * 0.85, rad * 0.72, rot)
            add_crown_ico(bm_f, Vector((tx + math.cos(rot) * rad * 0.22, ty + math.sin(rot) * rad * 0.22, tz + tr_h + rad * 0.98)), rad * 0.68, rad * 0.64, rad * 0.68, rot + 0.8)
            add_crown_ico(bm_f, Vector((tx - math.cos(rot) * rad * 0.14, ty - math.sin(rot) * rad * 0.14, tz + tr_h + rad * 1.42)), rad * 0.42, rad * 0.40, rad * 0.52, rot + 1.6)
        elif kind == "orchard":
            add_crown_ico(bm_f, Vector((tx, ty, tz + tr_h + rad * 0.48)), rad * 1.05, rad * 0.96, rad * 0.70, rot)
        else:
            add_crown_ico(bm_f, Vector((tx, ty, tz + tr_h + rad * 0.55)), rad * 0.94, rad * 0.86, rad * 0.78, rot)
            ox, oy = math.cos(rot) * rad * 0.36, math.sin(rot) * rad * 0.36
            add_crown_ico(bm_f, Vector((tx + ox, ty + oy, tz + tr_h + rad * 0.36)), rad * 0.62, rad * 0.56, rad * 0.54, rot + 1.1)

    mat_trunk = make_pbr_mat("M_Tree_Bark", base_color=(0.14, 0.10, 0.075), roughness=0.92, specular=0.2)
    me_tr = bpy.data.meshes.new("Trees_Trunks_Mesh")
    bm_trunk.to_mesh(me_tr)
    bm_trunk.free()
    ob_tr = link_obj(bpy.data.objects.new("Trees_Trunks", me_tr), col_trees)
    ob_tr.data.materials.append(mat_trunk)

    FOLIAGE_COLORS = {
        "pine": ("Trees_Pine", "M_Foliage_Pine", (0.068, 0.128, 0.062), 0.88),
        "broadleaf": ("Trees_Broadleaf", "M_Foliage_Broadleaf", (0.112, 0.185, 0.082), 0.86),
        "orchard": ("Trees_Orchard", "M_Foliage_Orchard", (0.165, 0.215, 0.092), 0.86),
    }
    for k, bm_f in bm_foliage.items():
        if len(bm_f.verts) == 0:
            bm_f.free()
            continue
        oname, mname, col_rgb, rgh = FOLIAGE_COLORS[k]
        me_f = bpy.data.meshes.new(oname + "_Mesh")
        bm_f.to_mesh(me_f)
        bm_f.free()
        me_f.shade_smooth()
        ob_f = link_obj(bpy.data.objects.new(oname, me_f), col_trees)
        ob_f.data.materials.append(make_pbr_mat(mname, base_color=col_rgb, roughness=rgh, specular=0.25))
    print(f"[blender53] 真实林木冠层: {len(trees)} 棵已构建")

# ---------------------------------------------------------------- 6. 真实预警变化图斑（可切换战术高亮轮廓带）
patch_path = ROOT / "data" / "yantai_rs" / "p07_2023b" / "patches.geojson"
if ANNOTATE and patch_path.exists():
    pdata = json.loads(patch_path.read_text(encoding="utf-8"))
    pv, pf = [], []
    width_m = 5.5
    lift_m = 2.6
    n_core_patches = 0
    for ft in pdata.get("features", []):
        g = ft.get("geometry") or {}
        rings = []
        if g.get("type") == "Polygon":
            rings = [g["coordinates"][0]]
        elif g.get("type") == "MultiPolygon":
            rings = [poly[0] for poly in g["coordinates"]]
        inside_any = False
        for ring in rings:
            if len(ring) < 3:
                continue
            lons_p = np.array([p[0] for p in ring], dtype=np.float64)
            lats_p = np.array([p[1] for p in ring], dtype=np.float64)
            px, py = lonlat_to_scene(lons_p, lats_p)
            if (np.abs(px) <= core_w / 2.0 - 5.0).any() and (np.abs(py) <= core_h / 2.0 - 5.0).any():
                inside_any = True
            else:
                continue
            for i in range(len(ring) - 1):
                x0, y0, x1, y1 = float(px[i]), float(py[i]), float(px[i + 1]), float(py[i + 1])
                if abs(x0) > core_w / 2.0 - 4 or abs(y0) > core_h / 2.0 - 4:
                    continue
                if abs(x1) > core_w / 2.0 - 4 or abs(y1) > core_h / 2.0 - 4:
                    continue
                dx, dy = x1 - x0, y1 - y0
                L = math.hypot(dx, dy)
                if L < 1e-4:
                    continue
                nx, ny = -dy / L * width_m * 0.5, dx / L * width_m * 0.5
                # 交替微抬 0.03m，避免转角首尾段共面 z-fighting
                z_alt = 0.03 * (i % 2)
                z0 = sample_z(x0, y0) + lift_m + z_alt
                z1 = sample_z(x1, y1) + lift_m + z_alt
                k = len(pv)
                # 顶部亮带 + 微微向下立边，斜视时更清晰醒目
                pv += [
                    (x0 + nx, y0 + ny, z0),
                    (x0 - nx, y0 - ny, z0),
                    (x1 - nx, y1 - ny, z1),
                    (x1 + nx, y1 + ny, z1),
                    (x0 + nx, y0 + ny, z0 - 2.0),
                    (x1 + nx, y1 + ny, z1 - 2.0),
                ]
                pf.append((k, k + 1, k + 2, k + 3))
                pf.append((k, k + 3, k + 5, k + 4))
        if inside_any:
            n_core_patches += 1
    if pf:
        me_p = bpy.data.meshes.new("Warning_Patches_Mesh")
        me_p.from_pydata(pv, [], pf)
        me_p.validate()
        me_p.update()
        ob_p = link_obj(bpy.data.objects.new("Warning_Patches", me_p), col_warning)
        mat_warn = make_pbr_mat(
            "M_Warning_Patch",
            base_color=(0.95, 0.24, 0.08),
            roughness=0.35,
            emission_color=(1.0, 0.28, 0.06),
            emission_strength=2.2,
        )
        ob_p.data.materials.append(mat_warn)
        print(f"[blender53] 真实预警图斑标注: {n_core_patches} 处 ({len(pf)} 面)")

# ---------------------------------------------------------------- 7. 灯光与多机位相机（平衡摄影级布光，杜绝过曝）
world = bpy.data.worlds.new("P07_Sky_World")
scene.world = world
wnt = world.node_tree
wnt.nodes.clear()
w_out = wnt.nodes.new("ShaderNodeOutputWorld")
w_out.location = (300, 0)
w_bg = wnt.nodes.new("ShaderNodeBackground")
w_bg.location = (80, 0)
w_bg.inputs["Strength"].default_value = 0.22
w_sky = wnt.nodes.new("ShaderNodeTexSky")
w_sky.location = (-220, 0)
try:
    w_sky.sky_type = "NISHITA"
    w_sky.sun_disc = False  # 太阳由独立 Sun_Key 精准控制，避免双重高光过曝
    w_sky.sun_elevation = math.radians(24.0)
    w_sky.sun_rotation = math.radians(136.0)
    w_sky.air_density = 1.2
    w_sky.dust_density = 1.0
    w_sky.ozone_density = 1.4
except Exception:
    pass
wnt.links.new(w_sky.outputs["Color"], w_bg.inputs["Color"])
wnt.links.new(w_bg.outputs["Background"], w_out.inputs["Surface"])

# 主太阳光（黄金斜阳，26° 仰角拉出清晰山脊与建筑投影）
sun_data = bpy.data.lights.new("Sun_Key", type="SUN")
sun_data.energy = 3.1
sun_data.angle = math.radians(1.0)
sun_data.color = (1.0, 0.92, 0.82)
sun_obj = link_obj(bpy.data.objects.new("Sun_Key", sun_data), col_lights)
sun_obj.rotation_euler = (math.radians(64), 0.0, math.radians(136))

cam_data = bpy.data.cameras.new("Cam_Main")
cam_data.lens = 42
cam_data.clip_start = 2.0
cam_data.clip_end = 60000.0
cam_obj = link_obj(bpy.data.objects.new("Cam_Main", cam_data), col_lights)
scene.camera = cam_obj


def aim_camera(loc: Vector, target: Vector, lens: float = 42.0):
    cam_data.lens = lens
    cam_obj.location = loc
    direction = target - loc
    cam_obj.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()


# 默认主视角：东南向俯瞰全区展馆级沙盘（底座、水库、双村、采石场尽收眼底）
aim_camera(Vector((1480.0, -2550.0, 1420.0)), Vector((-80.0, 40.0, 20.0)), lens=40.0)

# ---------------------------------------------------------------- 8. Cycles RTX GPU 配置与色彩管理
scene.render.engine = "CYCLES"
gpu_enabled = False
try:
    cprefs = bpy.context.preferences.addons["cycles"].preferences
    for backend in ("OPTIX", "CUDA"):
        try:
            cprefs.compute_device_type = backend
            cprefs.get_devices()
            devs = [d for d in cprefs.devices if d.type == backend]
            if devs:
                for d in cprefs.devices:
                    d.use = d.type == backend
                scene.cycles.device = "GPU"
                gpu_enabled = True
                print(f"[blender53] Cycles GPU 已启用: {backend} ({[d.name for d in devs]})")
                break
        except Exception:
            continue
except Exception as exc:
    print(f"[blender53] Cycles GPU 检测跳过，回退 CPU: {exc}")
if not gpu_enabled:
    scene.cycles.device = "CPU"

scene.cycles.samples = 48 if PREVIEW else 128
scene.cycles.use_adaptive_sampling = True
scene.cycles.adaptive_threshold = 0.015
scene.cycles.use_denoising = True
scene.cycles.denoiser = "OPENIMAGEDENOISE"
scene.cycles.max_bounces = 6
scene.cycles.diffuse_bounces = 3
scene.cycles.glossy_bounces = 3
scene.cycles.transmission_bounces = 2
scene.cycles.volume_bounces = 0
scene.render.use_persistent_data = True
scene.render.image_settings.file_format = "PNG"
scene.render.image_settings.color_mode = "RGB"
scene.render.film_transparent = False
scene.view_settings.view_transform = "AgX"
scene.view_settings.exposure = -0.35
try:
    scene.view_settings.look = "AgX - Medium High Contrast"
except Exception:
    pass

# ---------------------------------------------------------------- 9. 打包并保存 .blend
try:
    bpy.ops.file.pack_all()
except Exception as exc:
    print(f"[blender53] 贴图打包警告: {exc}")

blend_path = DATA / "p07_real.blend"
bpy.ops.wm.save_as_mainfile(filepath=str(blend_path))
print(f"[blender53] 已保存工程: {blend_path} ({blend_path.stat().st_size/1048576:.1f} MB)")

# ---------------------------------------------------------------- 10. 导出 WebGL 优化 GLB（含全部真实图层，不含灯光相机）
# 导出前仅选中几何体，不导出灯光与相机（灯光由 Three.js 实时渲染器控制）
for ob in bpy.data.objects:
    ob.select_set(ob.type == "MESH")

glb_path = DATA / "p07_real.glb"
export_kwargs = dict(
    filepath=str(glb_path),
    export_format="GLB",
    use_selection=True,
    export_apply=True,
    export_yup=True,
    export_normals=True,
    export_tangents=False,
    export_texcoords=True,
    export_materials="EXPORT",
    export_image_format="AUTO",
    export_lights=False,
    export_cameras=False,
)
# 开启 Draco 压缩？先测试常规体积，若需要可在调用参数传 --draco
if "--draco" in ARGS:
    export_kwargs.update(
        export_draco_mesh_compression_enable=True,
        export_draco_mesh_compression_level=6,
        export_draco_position_quantization=14,
        export_draco_normal_quantization=10,
        export_draco_texcoord_quantization=12,
    )

bpy.ops.export_scene.gltf(**export_kwargs)
glb_mb = glb_path.stat().st_size / 1048576.0
print(f"[blender53] 已导出 GLB: {glb_path.name} ({glb_mb:.2f} MB)")

# 同步至前端静态资产目录 web/assets/p07/
WEB_P07.mkdir(parents=True, exist_ok=True)
shutil.copy2(glb_path, WEB_P07 / "p07_real.glb")
shutil.copy2(DATA / "buildings_extracted.geojson", WEB_P07 / "buildings_extracted.geojson")
print(f"[blender53] 已同步至 {WEB_P07}")

# 汇总几何体统计
total_tris = 0
for ob in bpy.data.objects:
    if ob.type == "MESH":
        me = ob.data
        me.calc_loop_triangles()
        total_tris += len(me.loop_triangles)
print(
    f"[blender53] 汇总: objects={sum(1 for o in bpy.data.objects if o.type=='MESH')}, "
    f"materials={len(bpy.data.materials)}, tris={total_tris:,}, glb={glb_mb:.2f} MB"
)

# ---------------------------------------------------------------- 11. Cycles GPU 多机位精修渲染
if DO_RENDER:
    # 渲染干净实景全貌与多特写（全貌默认保留图斑以便警务展示，可按需开关）
    res_hero = (1600, 900) if PREVIEW else (2560, 1440)
    res_close = (1440, 810) if PREVIEW else (2560, 1440)

    # 1) 全区沙盘展馆视角（完整框入地质剖面侧壁、双阶建筑底座、水库、聚落与采石场）
    scene.render.resolution_x, scene.render.resolution_y = res_hero
    aim_camera(Vector((2280.0, -3420.0, 1780.0)), Vector((0.0, -20.0, -45.0)), lens=38.0)
    out_hero = DATA / (("preview_" if PREVIEW else "") + "render_real_hero.png")
    scene.render.filepath = str(out_hero)
    bpy.ops.render.render(write_still=True)
    print(f"[blender53] 渲染完成: {out_hero.name}")

    # 2) 主村与东网格低空特写（检验屋顶、立面窗带、树冠细节）
    vx, vy = lonlat_to_scene(120.2140, 37.1562)
    vx, vy = float(vx), float(vy)
    vz = sample_z(vx, vy)
    scene.render.resolution_x, scene.render.resolution_y = res_close
    aim_camera(Vector((vx + 360.0, vy - 620.0, vz + 320.0)), Vector((vx + 20.0, vy + 20.0, vz + 12.0)), lens=52.0)
    out_close = DATA / (("preview_" if PREVIEW else "") + "render_real_closeup.png")
    scene.render.filepath = str(out_close)
    bpy.ops.render.render(write_still=True)
    print(f"[blender53] 渲染完成: {out_close.name}")

    # 3) P07 采石场核心 + 矿坑水体 + 预警图斑特写
    qx, qy = lonlat_to_scene(120.2355, 37.1430)
    qx, qy = float(qx), float(qy)
    qz = sample_z(qx, qy)
    aim_camera(Vector((qx - 520.0, qy - 780.0, qz + 440.0)), Vector((qx - 30.0, qy + 60.0, qz + 10.0)), lens=46.0)
    out_quarry = DATA / (("preview_" if PREVIEW else "") + "render_real_quarry.png")
    scene.render.filepath = str(out_quarry)
    bpy.ops.render.render(write_still=True)
    print(f"[blender53] 渲染完成: {out_quarry.name}")

    # 4) 中央水库与新网格村落全景
    gx, gy = lonlat_to_scene(120.2255, 37.1510)
    gx, gy = float(gx), float(gy)
    gz = sample_z(gx, gy)
    aim_camera(Vector((gx + 460.0, gy - 760.0, gz + 380.0)), Vector((gx, gy + 20.0, gz + 12.0)), lens=48.0)
    out_grid = DATA / (("preview_" if PREVIEW else "") + "render_real_grid.png")
    scene.render.filepath = str(out_grid)
    bpy.ops.render.render(write_still=True)
    print(f"[blender53] 渲染完成: {out_grid.name}")
