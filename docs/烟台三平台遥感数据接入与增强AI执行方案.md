# 烟台非法采矿与河道采砂预警：三平台（GEE / CDSE / 地理空间数据云）数据接入与增强 AI 执行方案

> **文档定位**：本文件为面向 AI 编程/数据工程代理的**可执行技术规格说明书**。
> **目标代码库**：`E:\警务遥感`（Web 后端 `app.main:app`，离线遥感流水线 `mining_watch/` + `run.py`）。
> **Python 环境**：Web 与测试用 `.venv\Scripts\python.exe`；遥感栅格处理用 `.venv_mw\Scripts\python.exe`。
> **核心目标**：将 **Google Earth Engine (GEE)**、**Copernicus Data Space Ecosystem (CDSE)**、**地理空间数据云 (`gscloud.cn`)** 三个外部遥感平台的数据，按统一数据契约接入 `E:\警务遥感` 的烟台预警链路（`mining_watch/` → `data/yantai_*` → `app/warning_store.py` → `app/yantai_api.py` → `web/yantai*` → `app/agent_tools.py`），系统性解决当前“单点试点难扩全市、河道观测缺口、果园农田误报高、缺少规范 InSAR 与亚米级高分复核、现场/高分真值样本为 0”五大短板。

---

## 0. AI 执行前必读：硬性约束与红线（Hard Constraints）

任何执行本方案的 AI 必须严格遵守以下规则，违反任意一条视为验收不通过：

1. **四态分离，禁止生成违法概率**：所有入库事件必须保留 `observation_status`、`activity_status`、`compliance_status`、`disposition_status` 四个独立字段；未取得矿业权/采砂许可/河道管理范围矢量前，`compliance_status` 只能写 `待核 / 暂不评估（资料未取得） / 不适用`。严禁输出“违法概率”“定罪置信度”“未校准准确率/召回率”。
2. **禁止覆盖既有运行与人工结论**：
   - 原版 `data/yantai_2025/`、`data/yantai_2025_v2/`、`data/yantai_rs/p07_2023b/` 保持只读，新平台产物写入独立子目录并带唯一 `run_id`。
   - 调用 `app/warning_store.py::sync_events()` 更新事件时，严禁覆盖人工已写入的 `disposition_status` 与 `warning_reviews`。
3. **反射率基线与单位强制校验**：
   - Sentinel-2 L2A **严禁写死** `DN * 0.0001 - 0.1`。必须按数据源实际规范处理：GEE `COPERNICUS/S2_SR_HARMONIZED` 已对齐基线，直接 `* 0.0001`；CDSE / MPC / Earth Search 必须读取元数据 `BOA_ADD_OFFSET`（PB ≥ 04.00 为 `-1000`，旧基线为 `0`）并记录到 `manifest.json`。
4. **陆地与河道双通道分离**：
   - 陆地采矿通道使用 `VALID_SCL = {4, 5, 7}`（剔除水体与云雪）；
   - 河道采砂通道（大沽夹河、界河、王河、五龙河）**必须保留水体像元**（`SCL=6`），不得套用陆地水体掩膜，否则会人为制造河道观测缺口。
5. **严禁复用旧 LiCSAR `sltd` 产物**：`*.sltd.geo.tif` 为斜距对流层延迟（弧度），不是地表位移。接入 InSAR 只能使用带明确物理单位（mm）、参考历元、相对轨道号、相干性掩膜的标准 LOS 位移产物。
6. **缺失值写 `null`，禁止补 `0`**：无观测、无高分、失相干、目标小于 3 像元（`Q02`）一律写 `null` 并触发对应质量标签（`Q01/Q02/Q03`），不记 `0.0`。
7. **凭据与安全**：CDSE OAuth2、GEE Service Account、地理空间数据云账号凭据只从 `.env` 或本地私有路径读取，严禁写入代码仓库、日志或响应 JSON。

---

## 1. 三平台职责分工与现有七族证据链映射

本系统已在 `config_yantai_evidence.yaml` 与 `mining_watch/evidence.py` 中定义了七族证据链（`O/S/L/D/T/C/H`）、18 个因子（`F01–F18`）、3 类负证据（`N01–N03`）和 3 类质量门控（`Q01–Q03`）。三个外部平台按以下精确分工对接，不做重复建设：

| 平台 | 角色定位 | 补齐的核心短板 | 对应的证据族 / 因子 / 门控 | 解封或改进的现有代码逻辑 |
|---|---|---|---|---|
| **Google Earth Engine (GEE)** | 全市广域时序初筛 + 河道观测日历 + 动态负样本压制 | 突破本地 ~165 KB/s 跨境带宽瓶颈，将单点 P07 扩至烟台全市 7 大矿区 + 3 条河道，压制苹果园/农田误报 | `O`（`F01` 裸地持续、`F11` 浑浊排水、`F12` 植被胁迫）、`T`（`F09` VIIRS 夜光）、`N01/N02`（Dynamic World 物候与农田）、`Q01`（对象级观测覆盖） | 替代静态 ESA WorldCover 2021 做动态农田降权；填补 `/yantai` 中大沽夹河等河段全年观测矩阵 |
| **Copernicus Data Space Ecosystem (CDSE)** | 欧空局官方一手 S2 增量源 + 规范 Sentinel-1 SLC 形变源 | 解决 MPC/Earth Search 429 限流与本地 TLS 隧道问题；补齐龙口煤田/招远金矿/尾矿库地下开采 `D` 族规范 InSAR | `O`（官方实时 S2 L2A 新景增量）、`D`（`F10` 同轨道 SBAS/PS-InSAR 形变与相干性） | 为 `mining_watch/fetch.py` 增加 `cdse` provider；为 `S2 硐采` / `S6 尾矿堆场` 补齐合规 `F10` 因子 |
| **地理空间数据云 (`gscloud.cn`)** | 重点疑点亚米级/2m 高分复核 + 长时序老坑本底 + 样本标定 | 补齐 10 m 光学看不清 `<2000 m²` 小矿点、硐口、采坑台阶、机械设备及 `verified_count=0` 的校准短板 | `S`（`F02` 台阶、`F04` 硐口/工棚、`F05` 屋顶、`F06` 新路车辙）、`L`（`F07` ≤1m 机械/采砂船）、`C`（`F13` 1990–2020 历史老坑溯源） | 显式解封 `mining_watch/evidence.py` 的 `SENTINEL_STRENGTH_CAP` 与 `SENTINEL_RELIABILITY_CAP["F07"]=0.0`；沉淀 `verified_labels.csv` |

---

## 2. 平台 A：Google Earth Engine (GEE) 取数、处理与导出规范

### 2.1 选取的数据集（精确 Collection ID）

| 用途 | GEE Collection ID | 分辨率 | 时间范围 | 选取波段 / 字段 |
|---|---|---|---|---|
| 光学主序（已统一基线） | `COPERNICUS/S2_SR_HARMONIZED` | 10 m / 20 m | `2022-01-01` 至当前（基线 2022–2024，目标 2025–2026） | `B2, B3, B4, B8, B11, B12, SCL` |
| 精准云/云影概率掩膜 | `GOOGLE/CLOUD_SCORE_PLUS/V1/S2_HARMONIZED` | 10 m | 与 S2 逐景按 `system:index` 关联 | `cs_cdf`（阈值 `>= 0.60` 判为清晰） |
| 逐景动态土地覆被（负样本） | `GOOGLE/DYNAMICWORLD/V1` | 10 m | 与 S2 同期 | `crops, trees, built, bare, water, label` |
| 全天候辅助 SAR | `COPERNICUS/S1_GRD` | 10 m | 2024–2026（分升/降轨单独统计） | `VV, VH`（`instrumentMode='IW'`） |
| 夜间灯光异常（`F09`） | `NOAA/VIIRS/DNB/MONTHLY_V1/VCMSLCFG` | ~463 m | 2023–2026 月度 | `avg_rad, cf_cvg` |

### 2.2 空间范围（AOI）

读取 `config_yantai.yaml` 中的 7 个重点 AOI（`zhaoyuan`, `laizhou`, `longkou`, `penglai`, `qixia`, `jiehe`, `wulonghe`）以及：
- `p07_pilot`: `[120.185, 37.125, 120.245, 37.175]`（对照已有试点）
- `dagujiahe` / `wanghe` / `jiehe` 三条河道中心线（来自 `data/yantai_rs/` 既有河段 GeoJSON）外扩 `150 m` 缓冲带，单独走河道水体通道。

### 2.3 GEE 端处理流程（Python `earthengine-api` 或 JS Code Editor 脚本）

AI 应在 `scripts/gee/` 下生成可复现脚本（`export_yantai_land.py`、`export_yantai_rivers.py`、`export_yantai_viirs.py`，或等价 `.js` 脚本 + 导出解析器）：

1. **反射率标准化与指数计算**：
   - 将 `B2, B3, B4, B8, B11, B12` 乘以 `0.0001`（**不得再减 0.1**）；记录原始范围，不强制把负值裁为 0 前丢弃异常统计。
   - 计算 6 个核心指数（与 `mining_watch/indices.py` 完全对齐）：
     - `BSI = ((B11 + B4) - (B8 + B2)) / ((B11 + B4) + (B8 + B2))`
     - `NDVI = (B8 - B4) / (B8 + B4)`
     - `NDBI = (B11 - B8) / (B11 + B8)`
     - `MNDWI = (B3 - B11) / (B3 + B11)`
     - `NDTI = (B4 - B3) / (B4 + B3)`（河道浑浊度，专供 `F11`）
     - `IRON = B4 / B2`、`HYDROXYL = B11 / B12`（与 `mining_watch/indices.py` 一致）
2. **陆地采矿通道（`S1/S3/S6/S7`）**：
   - 掩膜：`cs_cdf >= 0.60` 且 `SCL` 属于 `{4, 5, 7}` 且 `MNDWI <= 0.0`。
   - 季节谐波去趋势：在 `2022–2024` 基线期拟合 `BSI_hat(t) = a0 + a1*cos(2πt) + b1*sin(2πt) + a2*cos(4πt) + b2*sin(4πt)`，计算目标期残差 `r_bsi = BSI - BSI_hat(t)`，以基线残差的 `median / (1.4826 * MAD)` 算稳健 `z_bsi`（与 `app/yantai_api.py` 的 `ASSESSMENT_FIXES[0]` 严格一致）。
   - 持续性过滤：要求目标期内至少连续 2 景（或间隔 ≥15 天）满足 `r_bsi > 0.12` 且 `ΔNDVI < -0.10` 且 `BSI > 0.25` 且 `z_bsi > 3.0`，形态学 3×3 开闭后按 **EPSG:32651** 筛选面积 `>= 2000 m²`（提示原生 B11 为 20 m，不宣称真实 10 m SWIR）。
   - **Dynamic World 动态负样本标记（`N02`）**：对每个候选图斑，统计其同期及前 12 个月 Dynamic World 的 `crops`、`trees`、`built`、`bare` 均值概率与季节波动幅度：
     - 若 `crops_p50 >= 0.45` 或 `crops_max >= 0.70` → 附加 `negative_n02_strength = 0.67`（软降权，**不硬删除**）；
     - 若仅单季裸化且次季 NDVI 恢复 > 80% → 附加 `negative_n01_strength = 0.67`（物候解释）。
3. **河道采砂通道（`S5`，解决大沽夹河/界河/王河观测缺口）**：
   - 掩膜：仅用 `cs_cdf >= 0.60` 去云去雪，**保留 `SCL=6` 水体像元**。
   - **逐景观测日历输出**：对每条河段、每个 S2 过境日期，计算河段内有效像元占比 `valid_ratio`；按 `valid_ratio >= 0.80` 判为 `valid`，`0.30–0.80` 为 `degraded`，`< 0.30` 为 `gap`，并计算对象级最长空窗天数 `max_gap_days`。
   - 异常特征：河道内水体像元算 `ΔNDTI`（浑浊羽流，`F11`）；河岸 150 m 非水体像元算新增裸沙 `ΔBSI` + S1 GRD 同轨道 `ΔVV/ΔVH` 堆体/滩涂变化（`F01/F03`）。
4. **夜光辅助通道（`F09`）**：
   - 对陆地候选图斑外扩 500 m 采样 VIIRS `avg_rad`（要求 `cf_cvg >= 3`），计算相对上年同月增量；仅作为 `T` 族弱辅助因子（`reliability = 0.35`）。

### 2.4 GEE 导出产物与本地标准落盘 Schema

导出至 `data/yantai_gee/<run_id>/`（`<run_id>` 如 `gee-20261201-full`）：

```text
data/yantai_gee/<run_id>/
├── manifest.json                 # 数据契约、Collection版本、日期窗、阈值、坐标系与局限声明
├── candidates_land.geojson       # EPSG:4326展示几何 + 属性内含 area_m2_utm32651、r_bsi、z_bsi、dw_crops_p50、n01/n02、valid_dates_count、max_gap_days
├── candidates_river.geojson      # 河道岸滩/浑浊度候选图斑
├── river_observations.json       # 按河段/日期的观测矩阵（直接对接 /api/yantai/observations）
└── viirs_f09.json                # 候选点位对应的月度夜光异常因子
```

---

## 3. 平台 B：Copernicus Data Space Ecosystem (CDSE) 取数与处理规范

### 3.1 鉴权与环境变量

在 `.env.example` 与本地 `.env` 中新增（不提交密钥）：

```ini
CDSE_CLIENT_ID=
CDSE_CLIENT_SECRET=
CDSE_STAC_URL=https://stac.dataspace.copernicus.eu/v1
CDSE_ODATA_URL=https://catalogue.dataspace.copernicus.eu/odata/v1
CDSE_TOKEN_URL=https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token
```

### 3.2 选取的数据集

1. **Sentinel-2 L2A 实时增量源（`S2MSI2A`）**：
   - 用于替代或备援 `mining_watch/fetch.py` 中的 AWS Earth Search / MPC STAC，避免 429 限流与本地 TLS 代理失败。
   - 覆盖烟台主要 MGRS 瓦片：`T51STB`、`T51STC`、`T50SRG`、`T51SUB`、`T51SUC`；过滤 `cloudCover <= 30`。
2. **Sentinel-1 IW SLC 原始复数序列（`IW_SLC__1S`，专供 `F10` 规范 InSAR）**：
   - 目标区：`longkou`（龙口煤田采空区）、`zhaoyuan`（招远金矿带与尾矿库）。
   - 严格筛选条件：
     - `productType = IW_SLC__1S`
     - `operationalMode = IW`
     - `polarisationChannels = VV+VH`
     - **锁定同一 `relativeOrbitNumber` 且同一 `orbitDirection`**（升轨或降轨单独建序，严禁混轨干涉）
     - 时间窗：`2023-01-01` 至当前（优先 12 天 / 24 天短基线对，林地果园区优先 11 月–次年 3 月枯叶低失相干季）。

### 3.3 处理流程

1. **S2 增量取数与动态偏移修复（改造 `mining_watch/fetch.py`）**：
   - 在 `mining_watch/fetch.py` 中新增 `CDSEFetcher`，支持通过 OAuth2 Token 检索 STAC/OData 并拉取 AOI 窗口 COG 或 S3 波段。
   - 解析产品 `MTD_MSIL2A.xml` 或 STAC `s2:processing_baseline`：若 `processing_baseline >= "04.00"`，执行 `(DN - 1000) / 10000.0`；否则执行 `DN / 10000.0`；并将 `processing_baseline`、`boa_add_offset` 写入 `catalog.json`。
2. **S1 SLC 规范 InSAR 处理（衔接 `scripts/hyp3_insar_analysis.py`）**：
   - 不在无 GPU/大内存的本机硬跑全套 SNAP 干涉；优先采用两种合规路径之一：
     - **路径 B1（推荐，低算力）**：从 CDSE 检索并固定同轨道 SLC 场景 ID 列表，提交至 **ASF HyP3**（或欧空局 openEO / 托管容器内 PyGMTSAR + MintPy）生成标准 `unw_phase`、`corr`、`los_disp_mm` 产品；
     - **路径 B2（本地 WSL2/Docker）**：使用 `PyGMTSAR` / `MintPy` 对下载的 CDSE SLC 跑 SBAS-InSAR，输出年沉降速率 `vel_mm_yr.tif` 与平均相干性 `coherence.tif`。
   - **质量过滤与 `F10` 映射**：
     - 平均相干性 `coherence < 0.35` 的像元置 `null`（不计 0，标记 `Q01: 失相干`）；
     - 仅在相干区提取局部异常沉降漏斗（如相对周边稳定参考区 `|vel| >= 15 mm/yr` 或单期突变 `>= 20 mm`）；
     - 显式输出元数据：`orbit_direction`、`relative_orbit`、`incidence_angle_deg`、`reference_lon_lat`、`reference_date`、`unit="mm"`、`caveat="单轨LOS位移，非垂直沉降，不能单独证明地下开采"`。

### 3.4 落盘目录

```text
data/yantai_cdse/<run_id>/
├── manifest.json                 # 轨道号、参考点、参考日期、baseline、单位与边界声明
├── s2_incremental_scenes.json    # 新过境 S2 场景清单（对接 imagery_watch 与 yantai 观测轴）
├── insar_los_vel_utm32651.tif    # 规范 LOS 速率栅格（仅在有合规产品时生成）
└── insar_f10.json                # 按候选/矿区汇总的 F10 因子输入（含 coherence、vel_mm_yr、strength）
```

---

## 4. 平台 C：地理空间数据云 (`gscloud.cn`) 取数、处理与样本标定规范

### 4.1 选数原则：只对“重点疑点”定向拉取，不盲目全市下载

地理空间数据云的高分影像受存档与公益申请限制，**禁止尝试爬取全烟台连续时间序列**。AI 应按以下触发条件生成定向采购/下载清单：
- 输入源：GEE 与 CDSE 输出的候选图斑，按综合排序分取 **Top 15–30 个高优先疑点**（或人工在 `/yantai` 标记为 `需高分复核` 的事件）。
- 选取产品：
  1. **亚米/2 米高分复核**：`GF-1 PMS`（2 m 全色 / 8 m 多光谱）、`GF-2 PMS`（0.8 m / 3.2 m，存档优先，缺失时自动生成公益申请清单写入 `validation_pkg/`）；要求云量 `< 10%`，获取“变化前（基线）”与“变化后（目标）”成对景，**强制记录精确拍摄日期**。
  2. **历史老坑本底溯源（`F13`）**：`Landsat 5 TM / Landsat 7 ETM+ / Landsat 8 OLI`（`2000–2020` 年每 3–5 年 1 景无云夏秋景），用于判定某采坑是否为 2015 年前历史遗留老坑或闭矿后再次复采。
  3. **DEM 交叉校验**：`ASTER GDEM V3 (30 m)` 与现用 Copernicus DEM 做高程基准对照（不替代无人机 DSM 算土方量）。

### 4.2 处理流程（本地 `.venv_mw` 批处理脚本 `scripts/yantai_gscloud_ingest.py`）

1. **正射与全色融合**：
   - 将下载的 GF-1/GF-2 解压至 `data/yantai_gscloud/raw/<scene_id>/`，解析 XML 获取精确成像时间 `ReceiveTime`、传感器、太阳高度角。
   - 做 RPC 正射校正 + Gram-Schmidt（或 Brovey）全色多光谱融合，重投影至 `EPSG:32651`，输出 8-bit 拉伸可视化 RGB COG（保留原始 16-bit 用于分析）。
   - 配准核查：与同期 Sentinel-2 或 Esri 正射底图比对控制点，估算 `registration_error_px`；若 `> 1.0 px`（按 S2 像元计）标记 `Q01`。
2. **候选点位高分核查切片包生成**：
   - 围绕每个待复核事件中心裁剪 `500 m × 500 m` 窗口，生成：
     - `before_hr.png`、`after_hr.png`、`side_by_side.png`（图角强制烙印传感器名、分辨率与拍摄日期，禁止无日期底图入证据链）。
3. **高分证据因子解封与真值样本沉淀**：
   - 通过人工目视判读表（CSV 模板 `data/yantai_gscloud/hr_review_template.csv`）或本地 YOLO 辅助（仅限 ≤1 m 影像且须人工确认），回填以下字段：
     - `F02`（采坑台阶清晰可见 → 解封 `SENTINEL_STRENGTH_CAP["F02"]`，允许 `1.0`）
     - `F04`（新增硐口/工棚/选矿设施 → 解封 `reliability` 从 `0.35` 升至 `0.70`，强度上限从 `0.33` 升至 `1.0`）
     - `F06`（新增/加宽矿山便道与车辙）
     - `F07`（挖掘机/自卸车/采砂船 → 仅在分辨率 `<= 1.0 m` 时允许填写 `0.33/0.67/1.0`，否则保持 `null`）
     - `F13`（结合 Landsat 2000–2020 历史序列判断“历史老坑持续 / 闭矿后复采 / 全新开挖”）
   - 将经高分确认的困难负样本（苹果园清表、温室大棚、光伏阵列、风电平台、公路施工）写入 `data/yantai_samples/verified_labels.csv`（带 `sensor`、`capture_date`、`label`、`reason_code`、`reviewer`），并可供 `warning_store.py` 的 `review_feedback` 策展。

### 4.3 落盘目录

```text
data/yantai_gscloud/<run_id>/
├── manifest.json                 # 景号、传感器、精确拍摄日期、分辨率、配准误差
├── patches/<event_id>/           # before_hr.png / after_hr.png / meta.json
├── hr_factors.json               # 按 event_id 组织的 F02/F04/F05/F06/F07/F13 因子输入
└── verified_labels.csv           # 有日期高分复核后的困难负样本与真实采掘样本表
```

---

## 5. 如何应用到烟台预警系统（代码与数据集成规格）

AI 按以下模块清单进行增量开发，保持全部既有接口向下兼容：

### 5.1 证据融合层（`mining_watch/evidence.py` & `scripts/yantai_corroborate.py`）

- **新增融合脚本 `scripts/yantai_merge_multisource.py`**：
  - 读取三平台目录的最新已验收 `run_id`：
    - GEE：`candidates_land.geojson` + `candidates_river.geojson` + `viirs_f09.json`（提供 `F01, F09, F11, F12, N01, N02, Q01`）
    - CDSE：`insar_f10.json`（提供 `F10`）
    - 地理空间数据云：`hr_factors.json`（提供 `F02, F04, F05, F06, F07, F13` 及高分传感器声明 `sensor_gsd_m`）
  - 组装为符合 `config_yantai_evidence.yaml` 格式的 `data/yantai_evidence/events_multisource.json`（不覆盖原 `events.json`，通过配置或环境变量切换/并存）。
  - 调用 `mining_watch/evidence.py` 计算七族综合排序分与证据等级（`A/B/C/D`）：
    - 当输入携带 `sensor_gsd_m <= 1.0` 时，自动放行 `F04/F07` 封顶限制；
    - 当输入仅来自 `10–20 m` 卫星时，严格维持 `SENTINEL_STRENGTH_CAP` 与 `SENTINEL_RELIABILITY_CAP`。
  - 输出仍标注：`score 是同情景排序分，不是违法概率；不自动改写业务 priority`。

### 5.2 预警数据层（`app/warning_store.py`）

- 复用现有 6 张表（`warning_runs`、`warning_events`、`warning_reviews`、`agent_runs`、`agent_tool_calls`、`review_feedback`），**不改表结构破坏旧库**：
  - 每次三平台融合入库创建一条新的 `warning_runs` 记录，明确填写：
    - `product = "multisource_gee_cdse_gscloud"`
    - `model_version = "yantai-evidence-v2-multisource"`
    - `input_manifest = JSON(含三平台 run_id、景号、日期、BOA_ADD_OFFSET 与局限)`
  - 筛选满足入队门槛（非 `gap` 且经 `N01/N02` 降权后仍达优先复核门槛，或重要河段）的对象写入/更新 `warning_events`，保留 `YT-E-2026-001/002/003` 原编号兼容。
  - 新增 `data/yantai_samples/verified_labels.csv` 的导入工具函数，仅统计带 `capture_date` 和 `reviewer` 的已核验样本（用于后续模型评估，明确区分“高分目视复核”与“现场核查”两类真值来源）。

### 5.3 后端 API 层（`app/yantai_api.py` & `app/agent_tools.py`）

在 `app/yantai_api.py` 中做以下增量增强（所有响应必须附带 `data_contract`）：

1. **`GET /api/yantai/observations`**：合并读取 `data/yantai_gee/<run_id>/river_observations.json` 与 `data/yantai_cdse/<run_id>/s2_incremental_scenes.json`，让大沽夹河/界河/王河真实呈现逐日 `valid / degraded / gap` 矩阵，不再整段空缺；真正无观测日期仍诚实标 `gap`。
2. **`GET /api/yantai/coverage`**：更新全市 7 大矿区 + 3 条河道的逐季覆盖面积、最长空窗天数、高分复核覆盖率与 InSAR 相干覆盖率（区分“广域 10 m 覆盖”“InSAR 相干覆盖”“高分复核覆盖”，严禁混为一谈）。
3. **`GET /api/yantai/events/{event_id}`**：在 `evidence` 字段中展示七族得分来源（例如 `O: GEE-S2-Harmonized`, `D: CDSE-S1-SLC-InSAR`, `S/L: GF-2 0.8m 2026-10-18`），并挂载高分前后对比切片地址（`GET /api/yantai/asset/gscloud/{event_id}/{kind}`，做严格白名单校验防路径穿越）。
4. **`app/agent_tools.py`（只读工具零破坏适配）**：
   - 保持 23 个只读工具名称与签名不变，不新增任何写工具。
   - `get_yantai_event`、`get_yantai_overview`、`score_evidence_sufficiency` 自动透出三平台多源证据族、高分复核日期、InSAR 相干性与 Dynamic World `N02` 农田概率，使本地 5 角色黑板（特别是 `Skeptic` 角色）和云端 AgentArts 能直接引用新证据做反证或升级复核建议。

### 5.4 前端界面层（`web/yantai.html` & `web/yantai-workspace.js`）

1. **顶部运行版本切换器**：允许在“P07 试点（原版）”、“2025 全年 v2”、“三平台多源增强（GEE+CDSE+高分）”之间显式切换，页面角标清晰注明当前运行 `run_id` 与数据截至日期。
2. **河道观测矩阵升级**：将 `river_observations.json` 渲染为按月/按景热力格（绿=有效、黄=降级、灰=缺测），悬停显示有效像元比与云量。
3. **详情面板增加“多源佐证与高分复核”卡片**：
   - 展示七族（O/S/L/D/T/C/H）贡献条与封顶状态；
   - 若该事件有地理空间数据云高分切片，提供卷帘对比视图并强制显示传感器名称、分辨率与成像日期；
   - 若有 CDSE InSAR 结果，展示 LOS 年速率、相干性与单轨免责说明。
4. **同步更新静态资源查询串版本号**：修改 `yantai-workspace.js` 后同步 bump `web/yantai.html` 中的 `?v=...` 防浏览器缓存。

---

## 6. 分阶段实施顺序（AI 执行 Roadmap）

AI 必须按以下 4 个阶段串行推进，每阶段完成自检后再进入下一阶段：

| 阶段 | 任务清单 | 交付物 | 完成标志 |
|---|---|---|---|
| **Stage 1：契约与 GEE 广域接入（最优先）** | 编写 GEE 导出脚本（陆地 S2 Harmonized + Dynamic World + 河道观测矩阵 + VIIRS）与本地校验导入脚本 `scripts/yantai_gee_ingest.py` | `scripts/gee/*`、`scripts/yantai_gee_ingest.py`、`data/yantai_gee/<run_id>/*` | 烟台 7 矿区 + 3 河道导出无报错；河道观测矩阵接入 `/api/yantai/observations`；Dynamic World 成功标记典型农田误报 `N02` |
| **Stage 2：CDSE 数据源与规范 InSAR** | 在 `mining_watch/fetch.py` 增加 CDSE STAC/OData provider 与动态 `BOA_ADD_OFFSET`；编写 `scripts/yantai_cdse_insar_ingest.py` 接入龙口/招远同轨道 S1 SLC 位移 | `mining_watch/fetch.py` 扩展、`scripts/yantai_cdse_insar_ingest.py`、`data/yantai_cdse/<run_id>/*` | S2 增量检索摆脱 429 阻塞；InSAR 产物通过单位/相干性/非 `sltd` 校验并产出 `F10` |
| **Stage 3：地理空间数据云高分复核与样本库** | 对 Top 候选生成 GF-1/GF-2 与历史 Landsat 检索单；编写 `scripts/yantai_gscloud_ingest.py` 做融合、配准核查、500 m 切片与 `hr_factors.json` / `verified_labels.csv` 生成 | `scripts/yantai_gscloud_ingest.py`、`data/yantai_gscloud/<run_id>/*`、`data/yantai_samples/verified_labels.csv` | 至少完成 10–20 个重点图斑的高分复核切片；`evidence.py` 成功按 `sensor_gsd_m` 解封 `F02/F04/F07`；真实高分标注样本 > 0 |
| **Stage 4：多源融合入库、前端展示与全量回归** | 编写 `scripts/yantai_merge_multisource.py` 串联七族融合与 `warning_store.py` 入库；升级 `app/yantai_api.py` 与 `web/yantai-workspace.js`；补齐单元测试 | `scripts/yantai_merge_multisource.py`、`tests/test_yantai_multisource.py`、前端联动更新 | 新旧 pytest 全绿；Agent 40 题本地 C4 评测不退化；合规红线扫描 0 违规 |

---

## 7. AI 自动化验收清单（必须逐项执行并输出证据）

开发完成后，AI 必须依次运行以下检查并保留输出日志：

1. **数据契约与口径校验**：
   - 验证三个平台目录下均存在 `manifest.json`，包含 `run_id`、`as_of`、`crs`、`scale_offset`、`limitations`。
   - 验证 `candidates_land.geojson` 中所有 `area_m2_utm32651` 按投影坐标计算、展示几何为 `EPSG:4326`，无 `NaN` / 无效多边形。
   - 验证 InSAR 输入文件不含 `sltd`，且 `coherence < 0.35` 像元对应的 `F10` 为 `null`（非 `0`）。
2. **后端与 Agent 回归测试**：
   ```bash
   .venv\Scripts\python.exe -m pytest tests/test_warning_flow.py tests/test_yantai_climate_api.py tests/test_agent_tools.py tests/test_multi_agent_loop.py tests/test_yantai_multisource.py -v
   ```
   - 确认 `POST /api/yantai/events/{id}/review` 后再次同步多源运行结果，不会覆盖人工 `disposition_status`。
   - 确认 `GET /api/agent/tools` 仍严格保持只读工具白名单，无任何写接口泄露。
3. **违禁表述红线扫描**：
   ```bash
   rg -n "违法概率|实时卫星推送|10m识别挖机|sltd.*位移|确认违法" app web scripts mining_watch
   ```
   - 上述关键词仅允许出现在“不是/不能/禁止”等否定边界说明中，严禁出现在正向结论或前端指标标题中。
4. **前端冒烟核查**：
   - 打开 `/yantai`，确认三平台运行切换、河道观测矩阵、高分切片弹窗与卷帘对比无 Console Error；桌面（1440×900）与移动端（375px）均无布局溢出。
