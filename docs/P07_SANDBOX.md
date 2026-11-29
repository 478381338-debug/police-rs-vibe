# P07 采石群动态三维沙盘

入口：`http://127.0.0.1:8080/yantai/p07`（烟台预警页 header 的“P07 动态沙盘”，以及事件详情“地质结构三维”块内的“动态沙盘”）。主站 header 同时提供“P07 动态沙盘”和“P07 实景沙盘”两个入口。

## 数据分层

| 图层 | 来源 | 含义 |
|---|---|---|
| 地形 / 影像 | `web/assets/terrain/p07_site.json`、`/assets/basemap/p07_site_sat.jpg` | 512×512 DEM（AWS Terrarium z15）与正射底图，实时生成 three.js 地形块 |
| 采动候选 | `data/yantai_2025/candidates_mining_belt.geojson` | 2025 全年 CUSUM 时序候选，红橙色；`priority=true` 为优先复核 |
| 变化图斑 | `data/yantai_rs/p07_2023b/patches.geojson` 或 `data/yantai_rs/p07_runs/<run>/patches.geojson` | Sentinel-2 双时相 dBSI/dNDVI 变化，青色/琥珀色；图斑定性为“农田清表/裸化、待复核”，不是采动结论 |
| 识别运行 | `data/yantai_rs/p07_runs/<run>/` | 每次“重新识别”生成的 patches、before/after/overlay/diff 与 `run.json` |

页面首次打开选择最新一次完整运行；运行列表可回看历史。识别失败或 0 图斑的运行会保留在列表中，便于追溯。

## 接口

- `GET /api/yantai/p07/sandbox?run=<run_id>`：地形、影像、变化图斑、采动候选、统计、运行列表、当前识别任务。
- `POST /api/yantai/p07/detect`：后台启动识别脚本；body 可传 `now_item`（默认 `latest`）、`base_item`、`dbsi`、`dndvi`、`min_bsi`、`dl`。同一时间只允许一个任务，忙时返回 409。
- `GET /api/yantai/p07/detect/{job_id}`：任务状态与日志尾部。
- `GET /api/yantai/p07/run/{run_id}/{kind}`：运行影像，`kind` 为 `before.png`、`after.png`、`overlay.png`、`diff_bsi.png`。

## 识别脚本

`scripts/yantai_change_detect.py`：

- `--now-item latest` 通过 STAC 自动取云量 <40% 的最新 Sentinel-2 L2A 景；也可传完整产品 ID。
- 默认基线 `S2B_MSIL2A_20231102T024849_R132_T51STB_20231102T061854`（2023-11-02）。
- 规则：`dBSI > 0.12`、`dNDVI < -0.10`、亮度增量 `> 0.02`、SCL 云/水掩膜、3×3 去噪、最小图斑 1000 m²。
- `--min-bsi` 默认 0：只约束“变化量”，不再要求当前 BSI 高于 0.25（该约束会把大量已恢复农田排除，导致 0 图斑）。
- 输出 `patches.geojson`、`summary.json`（含 `condition_counts`）、`analysis.npz`、四张 PNG；有 `run.json` 时自动补运行状态。
- Planetary Computer 的 SAS 签名接口约 10 次/分钟，脚本对 429 做退避重试并按波段限速。

手动重跑：

```bash
.venv/Scripts/python.exe -u scripts/yantai_change_detect.py \
  --bbox 120.185,37.125,120.245,37.175 \
  --out data/yantai_rs/p07_runs/manual_$(date +%Y%m%d_%H%M%S) \
  --now-item latest
```

## 三维渲染

`web/yantai-geo3d.js` 的 `eventSpec` 在 `event.sandbox` 时固定使用 `p07_site` 地形，并接受 `event.patches`、`event.imagery`、`showAllPatches`、`hideSites`、`focus_point`、`focus_zoom`。页面通过 `window.YTGeo3D.mount(stage, event)` 重建场景；切换候选点或图斑时重新挂载以更新镜头和标注，而不是加载预渲染图片。

注意：`yantai.html` 中 `yantai-geo3d.js`、`yantai-workspace.js` 带版本查询串，修改脚本后必须同步 bump 版本，否则浏览器会继续使用旧缓存。
## 实景三维沙盘（Blender + 真实建筑）

入口：`http://127.0.0.1:8080/yantai/p07/real`（动态沙盘 header 的“实景沙盘”，以及烟台预警页 header 的“P07 实景沙盘”）。

- 建筑不是程序化生成：`scripts/p07_buildings_extract.py` 从 0.45 m Esri 正射影像提取真实屋顶/轮廓，融合红蓝屋顶颜色连通域、边缘轮廓和 YOLO 建筑分割，按聚落 AOI、形状、密度和连通簇过滤；每个 footprint 带 `roof_rgb`、`height_m`、`kind`、`source`。
- 当前成果：729 栋建筑，建筑基底约 12.1 万 m²；核心区 `[120.205,37.135,120.245,37.165]`（约 3.7×3.5 km），地形为 Copernicus GLO-30，影像为 Esri World Imagery z18。
- `scripts/p07_real_sandbox.py` 在 Blender 内把 DEM 裁到核心区，生成地形块/侧壁/影像贴图；住宅与公共建筑按真实朝向建双坡屋顶，长排屋按约 11 m 切成多个坡屋顶单元，工业厂房为平顶；屋顶颜色取自影像，墙体分白/米/灰三组。
- 输出：
  - `out/p07_3d/p07_real.blend`（贴图已 pack）
  - `out/p07_3d/p07_real.glb`（three.js 网页模型）
  - `out/p07_3d/render_real_hero.png`（3840×2160）
  - `out/p07_3d/render_real_closeup.png`、`render_real_grid.png`（2560×1440）
- 接口：`GET /api/yantai/p07/real` 返回建筑数量、面积、来源统计、AOI 与模型地址；`GET /api/yantai/p07/real.glb` 返回 GLB。
- 页面使用本地 three.js + GLTFLoader + OrbitControls，提供区域总览、主村、新网格、采石场四个视角，支持建筑/地形开关和自动旋转。
- GLB 内嵌纹理会以 `blob:` URL 加载，CSP 的 `connect-src` 必须包含 `blob:`（`app/security.py`），否则纹理会全部丢失。
