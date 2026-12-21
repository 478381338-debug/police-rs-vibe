# 警务遥感 · 生态安全与灾害风险一张图

> 基于“青山卫士——大青山自然保护区生态异常智能监测预警系统”的警务化版本，页面品牌为“警务遥感”。
> 用遥感地图直观展示地理环境、历史异常、高发地点与核查优先级；接入 Microsoft Planetary Computer 最新遥感/自然数据与 Open-Meteo 实时气象；每次点击“刷新最新地理数据”都会重新抓取数据并重算核查优先级。

> **国赛送审版 v1.2.1（2026-12-21）**：本机隔离演示 `python scripts/local_demo.py --port 8000`（临时实例 + 随机口令）；完整整改文档与评测结果见 [`docs/国赛送审整改_20261221/00_评委导览与提交清单.md`](docs/国赛送审整改_20261221/00_评委导览与提交清单.md)。
>
![首页效果](web/assets/screenshot_home.png)

> 目录：`E:\警务遥感`
> 入口：`http://127.0.0.1:8080`（本机）/ `http://<本机局域网IP>:8080`（局域网）
> 网站改进路线图（已完成/未完成/创新点/4 周计划）：[PLATFORM_ROADMAP.md](PLATFORM_ROADMAP.md)
> 事件内智能判读、审核员反馈、华为云部署与试点验收见[遥感智能判读闭环实施方案](docs/华为云遥感智能判读闭环实施方案.md)。

---

## 0. 10 分钟极速复现（评委版）

### 0.1 环境

- Windows 10/11（本机验证环境：Windows 11 + Python 3.12）
- Python 3.12（依赖版本按 3.12 锁定；3.10/3.11 未逐一验证）
- 可选：Docker Desktop（用容器启动，见 0.5）
- 可选：外网（在线底图、Planetary Computer、Open-Meteo）。断网时页面仍能打开，但实时遥感/气象数据不可用。

### 0.2 启动（Windows 一键）

1. 安装 Python 3.12，安装时勾选 **Add python.exe to PATH**。
2. 双击 `start_server.bat`。首次运行会自动创建 `.venv`、安装 `requirements.txt`，然后启动：
   `uvicorn app.main:app --host 0.0.0.0 --port 8080`。
3. 浏览器打开 <http://127.0.0.1:8080>。

手动命令（PowerShell）：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8080
```

> `run.py` 是烟台采矿预警的批处理命令行，不是 Web 入口。Web 入口是 `app.main:app`。

### 0.3 登录账号（演示模式）

`POLICE_DEMO_MODE=1` 时首次启动自动创建四个账号（`admin` / `commander` / `officer` / `reviewer`）。**本版不再在文档中写死演示口令**：

```bash
python scripts/local_demo.py --port 8000
```

`local_demo.py` 会创建临时实例目录，为四个演示账号生成随机口令并只打印在当前终端；生产部署必须设置 `POLICE_DEMO_MODE=0` 并配置独立管理员口令。

### 0.4 五分钟看什么

| 时间 | 页面 | 看什么 |
|---|---|---|
| 0:00–1:00 | `/` | 遥感一张图、31 个高发点、危险指数、2D/3D 切换 |
| 1:00–2:30 | `/workspace` | 登录、案件队列、建案、任务、证据 SHA-256、HMAC 证据链、复核、PDF 报告 |
| 2:30–3:30 | `/m` | 手机端到场码、拍照、断网 IndexedDB 队列、恢复网络自动同步 |
| 3:30–4:30 | `/sixg` | 天枢 6G 空天地演示：网络场景、双时相变化检测、线索/法条/时间线/报告 |
| 4:30–5:00 | `/yantai` | 烟台非法采矿预警：事件队列、观测时间轴、研判与边界说明 |

补充页面：`/operations` 多场景研判、`/aircase` 空中办案统一入口、`/workspace` 法条助手。

### 0.5 Docker（可选）

```bash
docker compose up --build
```

启动后同样是 <http://127.0.0.1:8080>。`docker-compose.yml` 只绑定本机 8080，数据通过 `./instance`、`./logs`、`./data/cache` 持久化。生产环境请在前面加 Caddy/Nginx 做 HTTPS，并把 `POLICE_COOKIE_SECURE=1`、`POLICE_TRUST_PROXY=1`、`POLICE_HSTS=1` 按实际链路开启。

### 0.6 配置

不改配置也能跑。需要改端口、密钥、限流、对外地址时：

```bash
copy .env.example .env
```

然后编辑 `.env`。关键项：

- `POLICE_DEMO_MODE`：1=演示账号+演示模式；生产设 0。
- `POLICE_EVIDENCE_KEY`：证据链 HMAC 密钥；留空自动生成到 `instance/.evidence_key`。
- `POLICE_PUBLIC_BASE_URL`：移动端到场码/二维码的对外地址。
- `POLICE_OSRM_BASE`：车行到达圈的路由服务；公共实例无 SLA。

### 0.7 常见问题

| 现象 | 处理 |
|---|---|
| 双击 `start_server.bat` 一闪而过 | 在 PowerShell 里执行 `.\start_server.bat`，看具体报错；通常是 Python 未加入 PATH |
| `Address already in use` / 8080 被占用 | `netstat -ano \| findstr :8080` 找 PID，结束旧进程；或改用 `--port 8081` |
| 页面能开但实时数据一直转圈 | 需要外网访问 Planetary Computer / Open-Meteo；可先看已缓存的演示数据 |
| 登录 401 | 确认 `.env` 里 `POLICE_DEMO_MODE=1`，或先在 `instance/police.db` 中创建用户 |
| 中文乱码 | 在终端先执行 `chcp 65001`；`start_server.bat` 已内置 |

### 0.8 AI 协作证据

- 总览：[docs/ai-collaboration/README.md](docs/ai-collaboration/README.md)
- 迭代 1 法条检索：[01-legal-search.md](docs/ai-collaboration/01-legal-search.md)
- 迭代 2 天枢 6G：[02-sixg-tianshu.md](docs/ai-collaboration/02-sixg-tianshu.md)
- 迭代 3 烟台预警：[03-yantai-warning.md](docs/ai-collaboration/03-yantai-warning.md)
- 原始对话导出：`docs/ai-collaboration/raw/`（含 `session_id` 与 `seq`，可逐条核对）

---

## 1. 它是什么

一个面向生态警务（食药环侦 / 森林公安 / 保护区派出所 / 情指中心）的 Web 态势平台：

- **遥感一张图**：真实中国省界/国界 + OpenTopoMap 地形底图 + ArcGIS 研究区影像 + 历史异常图斑 + 高发点。
- **高发地点与核查优先级**：把 53 个历史异常聚成 31 个高发点，按一级/二级/三级/常态四级标注，给出历史证据分、判据和处置建议；页面同时单独显示**当前危险指数**（6 类自然致灾因子 × 人口暴露 × 14 天峰值），避免把历史线索误读成灾害概率。
- **真实中国地图与 2D/3D**：中国省界/国界来自真实 GeoJSON（34 个省 + 南海断续线）；`2D 地图 / 3D 中国` 一键切换，3D 使用 MapLibre GL JS 的实时地形（可旋转/缩放），ECharts GL 作为兜底；GMT 6.7 的中国 2D/3D 图作为高分辨率专题图放进画廊；3D 图可拖拽换视角并由服务端重渲染。研究区 AOI 用金色标记保持清晰。
- **最新地理数据**：实时查询 Microsoft Planetary Computer 的 Sentinel-2 / Landsat / MODIS NDVI / DEM / 土地覆盖 / 地表水等产品，叠加显示；Open-Meteo 提供实时温度、湿度、风、降水、土壤湿度；MODIS MCD43A4 逐格网每日 NBAR NDVI（16 天滚动反演窗口）。
- **刷新重算**：右上角“刷新最新地理数据”会启动后台刷新任务，重新抓取 MPC 与气象数据，并用 MATLAB AHP 权重重新计算核查优先级；进度条显示真实阶段与已用时间，完成后自动更新地图并提示变化。
- **警务协同**：OpenStreetMap 公开警务设施与道路、就近警务设施、生成核查建议（非正式派警）。
- **案件工作台（P0-A，新增）**：`/workspace` 提供登录、角色权限、案件队列、建案、任务派发、证据上传（SHA-256）、复核、归档、审计轨迹、线索二维码和带免责声明的风险报告 PDF。案件分数只从服务端高发点/格网快照读取，前端不能改分；没有接入真实警务数据，演示账号与测试证据均在页面和文档中明确标注。
- **新影像到访监听（P1-A，新增）**：登录后在 `/workspace` 顶栏“新影像”查询 Microsoft Planetary Computer 的 Sentinel-2 L2A 最新场景，与上次抓取缓存/本地状态比对，只报告“有新影像到访”，不宣称自动识别异常、灾情或火情。首次检查先建立基线，避免把缓存中未收录的旧景误报为新增；多图幅可能来自同一过境时刻。
- **离线核查包（P0-B 最小版，新增）**：案件详情可导出 ZIP，内含 `case.json`、`checklist.csv`、`README.txt`、`manifest.sha256`。它只用于断网前携带案件要点、任务/证据清单和可校验哈希，不含底图瓦片、证据原件，不替代法定取证，也不是完整 PWA/离线地图。
- **证据链与核查结论（P0-C，新增）**：每份证据保留 SHA-256，并按案件生成 HMAC-SHA256 链，链头写入 `case_chains` 单独锚定；工作台可做“深度校验”重算文件字节，能发现“删一条再重算”的篡改。复核员可录入 `confirmed / excluded / inconclusive`，只有前两者进入评测分母。它证明的是“登记后文件未被改动”，不是法定电子签章。
- **移动核查 H5（P0-C，新增）**：`/m` 支持到场码扫码、案件要点、任务选择、GPS/手动坐标、拍照/视频、客户端 SHA-256 预览；断网时进入 IndexedDB 队列，恢复网络自动同步。到场码短期有效、可限次、可作废，只存哈希，放在 URL 片段里，不进入服务端访问日志。
- **车行到达圈（P1-B，新增）**：按 OSRM 路网做 36 方位放射采样，校验道路吸附距离；偏远林区吸附过远或有效方位不足时，明确降级为直线估算并说明原因，不把“直线 72 km”伪装成车行时间。可下载 GeoJSON。
- **无人机核查航线（P1-C，新增）**：支持往复扫描/环绕，按案件点生成航点，高度跟随 DEM，输出 KML（绝对高度）和 CSV。它不是适航审批，未接禁飞区、空域、风场、电池和避障模型，起飞前必须人工核对。
- **法条与取证清单助手（P1-D，新增）**：内置 17 条草稿法条（刑法 338/339/340/341/342/343/344/345、森林法、矿产资源法、自然保护区条例、行政处罚法、刑诉法、环保法及两部司法解释），按案件灾种匹配法条和取证方向，可检索、可下载 TXT。检索支持同义词扩展、规则命中和双字相似度兜底，并给出“主要法条”推断（如“占用农田地”→刑法第三百四十二条）。`review_status=draft_requires_legal_review`，引用前必须经法制审核并以官方文本为准。
- **工程化基线（P1-E，新增）**：安全响应头、登录/API/高成本接口/刷新任务分类限流、`/api/health` 与 `/api/health/ready`、可选关闭 `/docs`、非 root Docker、Compose 只绑本机、`.env.example` 与上线检查清单。详见 [docs/部署与安全.md](docs/部署与安全.md)。
- **多场景研判（P2，新增）**：`/operations` 把同一套数据复用到五个场景——生态警务案件闭环、灾害应急（四类灾种格网）、大型活动安保（三圈层与周边警务点）、线性巡护（OSRM 走廊 + KML/CSV）、跨部门协同（移送台账）。它是桌面推演页，不替代正式预警、警力测算或行刑衔接程序。实现记录见 [docs/实施记录.md](docs/实施记录.md)。
- **天枢·6G 空天地一体公共安全智能体（演示原型，新增）**：统一从 `http://47.95.141.225:8080/` 登录，顶部“空中办案”快捷入口进入 `/aircase`；`/aircase` 是统一入口；`/sixg` 保留为完整 6G 推演大屏，`/sixg-lab` 307 到 `/sixg`；`/aircase` 顶部“6G 链路”直链 `/sixg`，需要转办时从 6G 页导航“线索转办”回到 `/aircase?panel=sixg`；两者共用同一访问口令 Cookie。“一键转正式线索”会把演示线索写入真实案件表并生成编号、期限、任务与 6 份证据，工作台深链自动选中该案。6G 时延/带宽/丢包/切片配额明确标注为仿真值；影像是真实 Sentinel-2；图斑是算法候选，需人工复核。6G 网络数字孪生、双时相变化检测、自动建线索、法条匹配和核查报告仍保留在同一链路中。实现记录见 [docs/实施记录.md](docs/实施记录.md) 第 10 节。
- **烟台预警工作区（试点，新增）**：`/yantai` 独立三栏工作区（事件队列 / 地图与观测时间轴 / 研判详情），入口为遥感地图工具栏“烟台预警”。P07 招远 5.5×5.7 km 试点使用真实 Sentinel-2 10 m 两期影像（2023-11-02→2026-11-11），43 个规则候选/24.0 ha，仅 2 条进入事件队列；页面分开显示观测质量、活动判断、合规判断与处置状态，规则评分未校准，不生成违法概率；大沽夹河为观测缺口，不计入采砂告警。数据台账 `data/yantai_rs/catalog.json`；研判写入需案件工作台账号且仅管理员/指挥员/审核员可操作。实现与边界见 `docs/烟台预警-现状核对与可视化分析增强方案-20261115.md` 第二十一节。
- **气候增强分析（新增）**：`/yantai` 导航栏“气候增强”打开独立视图，读取 `data/yantai_climate/` 的 2025 两个样区结果，展示云/雨/雪观测条件、天气归一化模型、六类采矿画像的差异化方法与逐候选气候校正；地图/列表可按超阈值、天气降级、观测不足筛选。接口 `GET /api/yantai/climate`、`GET /api/yantai/climate/report`；方法和实跑数字见 [docs/气候因素增强分析链路.md](docs/气候因素增强分析链路.md)。排序分不是概率，不声称精度提升。
- **案件办理页 Tabler 浅色改版（P2，新增）**：`/workspace` 改为浅色后台布局，增加“一张图 / 多场景研判 / 案件办理”主导航、案件面包屑和五步办理进度条；左列放快照/因子/任务/证据/复核/报告，右列放双分数说明/到达圈/无人机，法条/到场码/审计底部通栏。保留全部原有办案能力，只改展示层。实现记录见 [docs/实施记录.md](docs/实施记录.md)。
- **扩展危险类型**：除 5 个已验证类别外，目录中还包含违规建设、非法倾倒、水体异常、湿地侵占、植被退化、裸土扩张、道路侵入、矿山生态破坏、火灾风险、洪涝风险、干旱风险、地质灾害隐患等扩展筛查/风险类别。
- **ArcGIS 专题图**：用 ArcGIS Pro 3.5 导出带天地图影像底图、核查优先级配色、图例和统计的专题图。
- **MATLAB 核查模型**：AHP 计算 8 个因子的权重（CR=0.0026）；网页核查排序剔除“当前环境”后归一化，当前危险指数另用气象、NDVI、地形与人口暴露规则。

### 章丘专区（济南市章丘区）

- 入口：主站地图右上提供 `2D / 3D / 研究区 / 中国地图` 四个按钮；2D 和 3D 视图都同时叠加内蒙古大青山与济南章丘，不再有“内蒙古 / 章丘”切换按钮。直接访问 `/zhangqiu` 会自动跳回主站。
- 真实边界：从 DataV 济南市 `370100_full.json` 提取 `370114` 章丘区，不是手绘模糊轮廓。
- 公开数据：OSM 公安设施/医疗/学校/消防/政府/站点/道路/水系/建筑（ODbL）、WorldPop 2020 人口（CC BY 4.0）、AWS Terrarium DEM、Open-Meteo 14 天预报（CC BY 4.0）、MPC IO LULC 2023 预览（CC BY 4.0）。
- 2D/3D：Leaflet 2D + MapLibre 3D 地形；风险格网按“自然致灾 × 人口暴露 × 警务/道路可达性”生成，430 个格网，约 126 万 WorldPop 人口暴露。
- 已标注 **山东警察学院（明水校区）**：OSM 公开点位 `117.520686°E, 36.6522767°N`，2D/3D 地图均有专属“警”字地标。
- 数据说明：`docs/ZHANGQIU.md`；当前没有章丘本地警情/警力数据，页面只做公开数据风险筛查，不冒充真实案件或官方预警。

---

## 2. 技术栈与数据源

| 层 | 技术/来源 |
|---|---|
| 前端 | 原生 HTML/CSS/JS + Leaflet 1.9.4 + Apache ECharts 5.5 + ECharts GL 2.0 + MapLibre GL JS 4.7.1 + globe.gl 2.46.2（内置 Three.js，本地 vendored，无构建步骤；AdminLTE 青绿主题） |
| 后端 | FastAPI + Uvicorn（Python 3.12） |
| 案件数据 | SQLite（`instance/police.db`）+ 本地证据目录 `instance/evidence/`；PBKDF2-SHA256 密码、HttpOnly 会话 Cookie、审计日志 |
| 证据链 | 证据 SHA-256 + 案件级 HMAC-SHA256 链 + `case_chains` 链头锚定；深度校验重算文件字节；密钥在 `instance/.evidence_key` 或 `POLICE_EVIDENCE_KEY` |
| 移动端 | 原生 HTML/CSS/JS PWA（`/m`）+ IndexedDB 离线队列 + Service Worker 壳缓存；到场码放 URL 片段，请求用 `X-Arrival-Token` |
| 空间计算 | OSRM Table API 放射采样 + 吸附距离校验 + 直线降级；AWS Terrarium DEM 跟随；GeoJSON/KML/CSV 输出 |
| 法条助手 | 本地 JSON 草稿库（17 条）+ 灾种映射 + 同义词/规则/双字相似度检索 + 主要法条推断；所有结果标注 `draft_requires_legal_review` |
| 6G 演示 | 6G 网络数字孪生仿真（NTN / 切片 / 边缘负载）+ Sentinel-2 双时相多特征变化检测 + 自动线索/法条/报告；`/sixg` 为完整 6G 推演大屏，6G 指标均标注仿真 |
| 烟台预警 | Sentinel-2 L2A 10 m 双时相（2023-11-02→2026-11-11，P07 试点）+ OSM 采石场/河段公开背景 + 独立三栏工作区；观测/活动/合规/处置分开表达，规则评分未校准，不生成违法概率 |
| 安全基线 | `app/security.py`：CSP 等安全头、分类限流、可信代理开关；`/api/health`、`/api/health/ready`；非 root Docker |
| 报告 | reportlab（中文 `STSong-Light` CID 字体）+ qrcode；PDF 含分数口径、AHP 因子、任务、证据 SHA-256、复核、审计、免责声明与内容指纹 |
| 遥感/自然数据 | Microsoft Planetary Computer STAC API（Sentinel-2 L2A、Landsat C2 L2、MODIS MCD43A4 每日 NBAR NDVI/LST/GPP/过火面积、Copernicus DEM、IO LULC、ESA WorldCover、JRC 地表水） |
| 实时气象 | Open-Meteo（温度、湿度、风、降水、土壤湿度、高程） |
| 历史异常 | 青山卫士任务二检测结果（53 图斑，5 类：火烧迹地/滑坡/泥石流/雪线变化/盗采痕迹） |
| 开放数据 | OSM 设施/道路/建筑（ODbL）、WorldPop 2020 人口（CC BY 4.0）、AWS Terrain DEM、MPC Sentinel-1/IO LULC/ALOS/MODIS LST、MODIS MCD43A4 每日 NBAR NDVI |
| 风险模型 | MATLAB R2025b AHP（历史核查优先级）+ Python 六类自然因子/人口暴露（当前危险指数，14 天峰值） |
| 专题图 | ArcGIS Pro 3.5 / ArcPy，天地图影像底图；GMT 6.7 中国 2D 静态图 + 按视角动态 3D PNG（画廊） |
| 底图 | OpenTopoMap（全国地形）/ OpenStreetMap（街道）（在线）；ArcGIS 高分辨率研究区底图（zoom ≥ 6）；GMT 中国地形图仅作静态成果/画廊 |

---

## 3. 目录结构

```
E:\警务遥感\
├─ app\                     FastAPI 后端
│  ├─ main.py               API、刷新、静态文件、CORS/数据白名单
│  ├─ case_store.py         SQLite 案件/任务/证据/复核/审计 + 登录会话 + 证据链/到场码/核查结论
│  ├─ case_api.py           案件 API、证据上传、PDF 报告、二维码、离线核查包、到场码/结论/证据链
│  ├─ mobile_api.py         移动端上下文、签到（含照片）、追加证据；X-Arrival-Token 鉴权
│  ├─ arrival.py            车行到达圈：OSRM 放射采样、吸附校验、直线降级、缓存
│  ├─ arrival_api.py        POST /api/arrival/circle
│  ├─ drone.py              无人机航线：往复/环绕、DEM 跟随、KML/CSV/GeoJSON
│  ├─ drone_models.py       航线参数模型
│  ├─ drone_api.py          POST /api/drone/plan
│  ├─ legal.py              法条草稿库检索、灾种映射、案件取证清单
│  ├─ legal_api.py          法条 meta/hazards/search/checklist/entry
│  ├─ operations.py         五类场景：生态总览、灾种聚合、活动安保、线性巡护、移送选项
│  ├─ operations_api.py     /api/operations/* 路由
│  ├─ sixg_api.py           6G 网络孪生仿真、双时相变化检测、演示线索/法条/报告
│  ├─ yantai_api.py         烟台专题：资源/河段/事件/研判/本地检查 API
│  ├─ security.py           安全响应头、分类限流、可信代理开关
│  ├─ imagery_watch.py      Sentinel-2 新影像到访查询/去重（只报影像到访）
│  ├─ config.py             区域、核查优先级、17 类灾害目录
│  ├─ risk.py               高发点聚类、核查优先级、历史风险格网
│  ├─ current_risk.py       当前危险指数：6 类自然因子 + 人口暴露 + 14 天峰值
│  ├─ samples.py            历史灾情/背景对照核查样本（支持现场核查 CSV 合并）
│  ├─ scenario.py           自然条件 → 当前评估 + 基线/情景 14 天推演
│  ├─ matlab_bridge.py      MATLAB 重算桥
│  └─ arcgis_bridge.py      ArcGIS 导出桥
├─ crawler\
│  ├─ build_data.py         53 异常 → incidents.geojson / AOI / 警务点位
│  ├─ mpc_crawler.py        MPC STAC + Open-Meteo 爬虫
│  ├─ open_data.py          OSM / WorldPop / MPC / DEM 多源开放数据采集
│  ├─ ndvi_daily.py         MODIS MCD43A4 每日 NBAR NDVI 逐格网采样
│  ├─ china_dem.py          AWS Terrarium → 中国 DEM / GMT 线文件 / 地形底图
│  ├─ clip_population.py    WorldPop 格网裁剪到 AOI（人口按面积比例缩放）
│  └─ zhangqiu_data.py      章丘边界/OSM/WorldPop/气象/LULC 与 430 格网生成
├─ data\                    运行数据（JSON/GeoJSON/缩略图/缓存）
│  ├─ external\             开放数据原始/处理后文件（详见 docs/OPEN_DATA.md）
│  ├─ legal\knowledge_base.json  法条与取证方向草稿库（17 条，需法制审核）
│  ├─ cache\routes\         到达圈 OSRM 结果缓存
│  ├─ sixg_demo\            6G 演示双时相影像、元数据与检测叠加图
│  ├─ yantai_rs\            烟台 P07 试点影像、候选 GeoJSON、OSM 资源/河段与验证包
│  └─ zhangqiu\              章丘边界、OSM、人口格网、气象、LULC 与风险格网
├─ web\                     前端页面与静态资源
│  ├─ index.html
│  ├─ workspace.html        案件工作台（登录/建案/任务/证据/复核/归档/报告）
│  ├─ workspace.css         工作台深色青绿主题
│  ├─ workspace.js          工作台交互、双分数四象限、上传与报告、证据链/到场码/到达圈/无人机/法条
│  ├─ operations.html       多场景研判（生态/应急/安保/巡护/协同）
│  ├─ operations.css        多场景研判深色样式
│  ├─ operations.js         五类场景数据加载、Leaflet 绘制、KML/CSV 下载、移送台账
│  ├─ sixg.html             天枢 6G 空天地一体演示页（网络孪生/变化检测/线索/报告）
│  ├─ sixg.css              6G 演示页深色科技风样式
│  ├─ sixg.js               场景切换、ECharts 曲线、对比滑块、图斑/时间线/报告交互
│  ├─ sixg-3d.js            globe.gl 全球数据穹顶：卫星/基站/边缘/无人机/指挥中心、动态弧线与降级
│  ├─ yantai.html           烟台预警独立工作区（队列/地图/研判三栏）
│  ├─ yantai-workspace.css  工作区样式、同步影像卷帘/闪烁、移动端三视图
│  ├─ yantai-workspace.js   工作区交互、Leaflet 地图、观测时间轴、研判与检查
│  ├─ yantai.css / yantai.js 旧版右侧浮窗（保留兼容，不再作为主入口）
│  ├─ mobile.html           移动核查 H5（到场码、签到、拍照、离线队列）
│  ├─ mobile.css            移动端深色高对比样式
│  ├─ mobile.js             移动端逻辑、IndexedDB 队列、Service Worker 注册
│  ├─ mobile.webmanifest    PWA manifest
│  ├─ sw.js                 移动端壳缓存 Service Worker
│  ├─ icon-192.png / icon-512.png  PWA 图标
│  ├─ app.js
│  ├─ style.css
│  ├─ scenario.js           推演抽屉、情景预设、双曲线、时间轴、格网动画
│  ├─ scenario.css          推演界面高端样式
│  ├─ open_data.js          多源开放数据图层、统计与成果画廊
│  ├─ open_data.css         开放数据面板/弹窗样式
│  ├─ police.css            公安指挥中心基础皮肤
│  ├─ adminlte.css          AdminLTE 青绿白底警务工作台主题（当前默认）
│  ├─ region.js             旧区域切换脚本（已停用，保留兼容）
│  ├─ zhangqiu.html         章丘旧独立页（已停用；现由主站双区域同图承载）
│  ├─ zhangqiu.js           章丘旧独立页脚本（主站已改用 app.js 双区域逻辑）
│  ├─ zhangqiu.css          章丘旧独立页样式（保留）
│  ├─ assets/police-badge.svg  自绘警务风格徽章（非官方警徽）
│  ├─ vendor\leaflet\       本地 Leaflet + 插件
│  ├─ vendor/echarts.min.js 本地 ECharts
│  ├─ vendor/echarts-gl.min.js 本地 ECharts GL（3D 兜底）
│  ├─ vendor/globe.gl.min.js 本地 globe.gl 2.46.2（MIT，6G 全球数据穹顶）
│  ├─ vendor/earth-tech-grid.png 本地生成的技术风地球纹理：深蓝大陆、亮青海岸与经纬网
│  ├─ vendor/maplibre/      本地 MapLibre GL JS 4.7.1（交互式 3D 地形）
│  └─ assets\               MATLAB 图表、ArcGIS 专题图、GMT 中国 2D/3D、中国省界、UI 风格样本
├─ matlab\risk_model.m      AHP 风险模型与图表
├─ arcgis\export_map.py     ArcGIS 专题图导出
├─ arcgis\export_open_data.py  多源开放数据 ArcGIS 2D 专题图
├─ arcgis\render_terrain_3d.py DEM 三维地形态势渲染
├─ instance\                运行态：police.db、证据原文件（不随代码提交/不公开）
├─ docs\MODEL.md            推演模型公式、权重、开源参考、边界
├─ docs\SCENARIO.md         自然因素情景输入、基线/情景对比、触发扫描与限制
├─ docs\VERIFICATION.md     核查样本/现场核实 CSV 流程
├─ docs\ZHANGQIU.md         章丘专区数据类型、来源与边界
├─ docs\OPEN_DATA.md        开放数据来源、许可、复现与限制
├─ docs\GMT.md              GMT 6.7 中国 DEM/2D/3D 制图、命令与限制
├─ docs\RISK_METHODS.md     当前危险指数公式、GitHub 多灾种方法调研与选型
├─ docs/UI_REFERENCES.md    GitHub 高星 UI/警务参考与实际落地
├─ docs/GITHUB_REUSE.md     GitHub 开源项目复用评估（认证/空间统计/3D/部署）
├─ docs/PLATFORM_V2.md      五方向平台化方案、架构、里程碑与边界
├─ docs/实施记录.md          到达圈/无人机/法条/工程化的设计、验证数字与边界
├─ docs/部署与安全.md        运行方式、环境变量、安全基线、上线检查清单
├─ fixed_domain\            固定域名：Cloudflare / ngrok / Tailscale 脚本
├─ scripts\get_public_url.ps1
├─ start_server.bat         一键启动本地网站
├─ start_public.bat         一键启动公网隧道（Cloudflare quick tunnel）
├─ install_autostart.bat    登录 Windows 自动启动
├─ stop_server.bat          停止网站与隧道
├─ Dockerfile / docker-compose.yml
├─ .env.example             环境变量模板（复制为 .env，不要提交真实密钥）
├─ requirements.txt
└─ README.md
```

---

## 4. 快速开始（Windows）

### 4.1 本机运行

双击：

```
start_server.bat
```

脚本会：

1. 首次运行时创建 `.venv` 并安装 `requirements.txt`；
2. 启动 Uvicorn（监听 `0.0.0.0:8080`）；
3. 自动打开 `http://127.0.0.1:8080`。

浏览器打开后，点击右上角 **“刷新最新地理数据”** 即可重新抓取 MPC/气象并重算核查优先级。

**案件工作台（P0-A 功能验证）**：打开 `http://127.0.0.1:8080/workspace`，使用 `scripts/local_demo.py` 终端打印的临时演示口令登录（仅本机/内网演示；生产环境必须设置 `POLICE_DEMO_MODE=0` 并配置独立账号）。

| 账号 | 角色 |
|---|---|
| `commander` | 指挥员：建案、派单、归档 |
| `officer` | 民警：接任务、上传证据、完成任务 |
| `reviewer` | 复核员：复核案件 |
| `admin` | 管理员：用户/全量案件 |

建案分数只来自服务端 `data/hotspots.geojson` / `data/risk_grid.geojson` 的快照；任务完成前必须至少上传一份证据；案件必须经复核后才能归档和导出正式报告。证据 SHA-256 只能证明文件未被改动，不能证明拍摄时间/地点真实，现场仍需原始载体与时间地点记录佐证。

工作台右上“新影像”只查询 Sentinel-2 是否有新场景到访，不判断异常、灾情或火情；首次检查先建基线，多图幅可能来自同一过境时刻。案件详情的“离线核查包”是最小 ZIP（案件快照、任务/证据清单、SHA-256 manifest），不含底图瓦片和证据原件，不能替代法定取证；完整离线地图/表单/拍照/同步仍未实现。

### 4.2 局域网访问

同一 Wi-Fi/局域网内的手机、平板、其他电脑打开：

```
http://<运行本程序的电脑局域网IP>:8080
```

`start_server.bat` 启动时会打印本机局域网 IP。Windows 防火墙首次可能询问是否允许 Python 访问网络，请选择“允许”。

### 4.3 公网访问（任何人可打开）

**当前固定入口（2026-11-06 外部浏览器实测正常）：**

```
https://laptop-la55o0s1.tailcda52b.ts.net
```

- 访客不需要注册、不需要安装任何软件；手机流量/其他电脑直接打开即可。
- 运行网站的这台电脑必须保持开机、联网；Tailscale Funnel 已设为固定地址。
- 主站态势页仍为公开只读；案件工作台 `/workspace` 已要求登录，但演示账号默认开启，**不要放真实敏感警务数据**。

临时 Cloudflare quick tunnel（地址会变，且当前实测 530）：

双击：

```
start_public.bat
```

脚本会：

1. 检查/启动本地网站；
2. 首次运行时下载 `cloudflared` 到 `tools\cloudflared.exe`；
3. 建立 Cloudflare quick tunnel；
4. 把公网地址写入 `public_url.txt` 并自动打开。

公网地址形如 `https://xxxx-xxxx.trycloudflare.com`。把它发给任何人都可以打开。

> 注意：
> - 也可以直接运行 `start_all.bat`：静默启动本地服务 + 公网隧道，并把地址写入 `public_url.txt`。
> - quick tunnel 的地址**每次重启都会变化**；需要固定域名请使用 Cloudflare 命名隧道，或把项目部署到云服务器（见 §4.4）。
> - 运行 `start_public.bat` 的电脑必须保持开机并联网；关闭窗口/电脑后公网地址失效。
> - 主站态势页公开只读；案件工作台已有登录，但仍是演示账号与本地 SQLite；**不要把内部警情、警力、案件等敏感数据放到公网隧道上。**

### 4.4 24 小时公网部署（云服务器 / Docker）

项目已带 `Dockerfile` 与 `docker-compose.yml`。在有公网 IP 的 Linux 云服务器上：

```bash
# 把整个 E:\警务遥感 目录上传到服务器
cd 警务遥感
cp .env.example .env
# 编辑 .env：生产至少设置 POLICE_DEMO_MODE=0、POLICE_PUBLIC_BASE_URL、POLICE_COOKIE_SECURE=1
docker compose up -d --build
curl http://127.0.0.1:8080/api/health/ready
```

Compose 默认只把 8080 绑到 `127.0.0.1`，由 Nginx/Caddy/Tailscale Funnel 对外提供 HTTPS；容器以非 root 用户运行，实例、日志和路由缓存放在持久卷。完整变量表、反代要点和上线检查清单见 [docs/部署与安全.md](docs/部署与安全.md)。

建议再配 Nginx 反向代理 + HTTPS 域名。若需要 24/7 稳定访问，推荐这种方式，而不是依赖个人电脑 + quick tunnel。

> 免费云平台实测（2026-11-06，本机网络）：Hugging Face 注册页/API 连接超时；Render 注册页与 `onrender.com` 应用域名也超时，均不可用。魔搭 ModelScope 可打开且提供免费 CPU Docker 创空间，但 Docker 部署要求阿里云实名认证。结论与证据见 `部署状态_20261106.md`。
>
> Docker 容器内只保证网站、MPC 爬虫和 Python 风险重算；"重算风险模型（MATLAB）"与"导出 ArcGIS 专题图"两个按钮需要宿主机安装 MATLAB/ArcGIS Pro，容器内会返回错误。无人机航线与到达圈只依赖 Python/OSRM，可在容器内运行。

### 4.5 登录自动启动（可选）

双击（无需管理员）：

```
install_autostart.bat
```

会在当前用户的“启动”文件夹创建 `EcoPoliceWeb.lnk`，登录 Windows 后自动运行 `start_server_silent.bat`，只启动本地网站，不自动开公网。
取消：删除 `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\EcoPoliceWeb.lnk`。

如果希望**登录后连公网隧道一起自动启动**，双击：

```
install_autostart_public.bat
```

会创建 `EcoPoliceWebPublic.lnk`，运行 `start_all.bat`（本地服务 + Cloudflare quick tunnel）。
注意：这会把网站暴露到公网；主站态势页只读公开，案件工作台由入口口令保护，请勿放真实敏感数据；公网地址每次重启可能变化，见 `public_url.txt`。
取消：删除 `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\EcoPoliceWebPublic.lnk`。

### 4.6 演示站访问口令（可选）

公网演示时建议在启动服务前设置两个环境变量：

```bash
POLICE_WEB_USER=police
POLICE_WEB_PASSWORD=请改成强口令
POLICE_GATE_USER=admin
POLICE_GATE_HOURS=12
POLICE_GATE_MAX_FAILS=5
POLICE_GATE_LOCK_MINUTES=15
```

两项都设置后，所有页面先进入一个“访问口令”表单页；登录成功写入 HttpOnly 签名 Cookie，默认 12 小时。`/api/health` 与 `/api/health/ready` 不要求口令，方便探活。未设置时保持公开。

同一“客户端地址 + 账号”在窗口内连续失败默认 5 次后锁定 15 分钟，期间返回 429 并带 `Retry-After`，正确口令也不放行；成功后计数清零。计数在进程内存中，重启即清空，多 worker 部署需改用 Redis 或网关限流。`GET /__gate/status` 返回口令是否启用，前端据此显示“退出访问”；退出入口在一张图顶栏状态条、工作台和多场景页顶栏，点击后回到口令页。

它不是统一身份认证，只是演示站门槛；HTTP 下口令和 Cookie 未加密，公网必须再套 HTTPS。访问口令通过后，平台内各页面（案件工作台、智能协办等）不再单独输入账号密码，统一以 `POLICE_GATE_USER`（默认 `admin`）建立会话。

---

## 5. “刷新最新地理数据”做了什么

点击右上角按钮后，后端依次执行：

1. **Sentinel-2 / Landsat**：查询研究区最新场景（含云量、缩略图、MPC 直接可用瓦片 URL）。
2. **Open-Meteo**：5 个气象点的实时温度/湿度/风/降水/土壤湿度 + 高程。
3. **自然数据**：MODIS MCD43A4 每日 NBAR NDVI/LST/GPP/过火面积、Copernicus DEM、IO LULC、ESA WorldCover、JRC 地表水（静态产品带预览；MODIS 产品当前以元数据为主）。
4. **风险重算**：
   - 31 个高发点：类别严重度、异常数量、累计面积、复发性、坡度/高程、警务可达性、当前环境、数据置信度；
   - 用 MATLAB AHP 权重（`data/model_weights.json`）计算 0~100 风险分；
   - 红 ≥70、橙 ≥60、黄 ≥50、蓝 <50；
   - 生成 180 个 0.2° 风险格网（17 类扩展风险）。
5. **返回变化**：如果高发点等级变化，页面会提示“X 个高发点等级变化”。

刷新通常需要 **35~60 秒**（取决于 MPC 响应和限流）。页面不会保持一个长连接：先调用 `POST /api/refresh/start` 启动后台线程，再每 0.9 秒轮询 `GET /api/refresh/status`；进度条显示爬虫真实阶段和已用时间，超过 5 分钟会明确报错，不会无限卡住。如果 MPC 返回 429，爬虫会自动退避重试；仍失败时保留本地缓存并提示“部分数据源降级”，不会让整站不可用。

---

## 5.1 自然条件推演（新增）

![自然条件推演](web/assets/screenshot_scenario.png)

右上角 **“自然条件推演”** 打开右侧玻璃抽屉：

1. **输入当前自然条件**：点位、灾种、气温、湿度、风速、当日降雨、土壤湿度、前 3/7 天累计降雨、坡度、高程、NDVI、距道路、历史异常数。
2. **计算当前危险系数**：`/api/scenario/assess` 返回 0~100 系数、高/较高/中等/低等级、因子贡献和中文判据。
3. **设定未来情景**：可输入未来降雨倍率、额外降雨、温度变化、风速倍率、湿度变化、土壤变化、NDVI 变化；提供“暴雨/持续降雨/高温干旱/大风干燥”预设。`/api/scenario/simulate` 以 Open-Meteo 真实预报为基线，生成基线 vs 情景两条逐日曲线、14 天逐日格网帧、较基线增量、首次较高/高风险日期和单因子触发条件扫描。
4. **动画**：播放/暂停、时间滑块、1×/2×/4× 速度；地图格网按天变色，顶部显示日期与点位分数；图表显示真实基线（灰色虚线）、设定情景（金色）和 45/60/75 阈值线。
5. **高风险窗口**：直接给出“预计哪天进入较高/高风险”，以及情景峰值、基线峰值和增量。
6. **图表**：使用本地 ECharts 5.5（67.7k★）绘制双曲线、阈值线、峰值标记和 tooltip；ECharts 不可用时自动退回 Canvas。

情景分数是**自然因子灾害分数，不含人口暴露**，不能直接与左侧“当前危险指数”比较；它是“如果自然条件这样变化”的敏感性推演，不是官方预警，也不代表灾害一定发生。模型公式、输入范围、触发扫描和来源/限制见 `docs/SCENARIO.md` 与 `docs/MODEL.md`。

## 5.2 警务化 UI 与开源参考

页面默认使用用户选定的 **AdminLTE 青绿白底**警务工作台主题：白色卡片、青绿主色、深色地图工作区；保留盾形警务标识、实时时钟、一级核查/核查点状态和优先核查线索。

- 徽章是**自绘的警务风格标识**，不是官方警徽，不使用官方标志；
- 参考并实际使用了 Leaflet（45.9k★）、Apache ECharts（67.7k★）；
- 学习 Chicago/opengrid（态势感知/事件联动）、Argus.AI（指挥中心/派单）、SCCP-DTEX（战术监控）、Tabler/AdminLTE（高星仪表盘布局）等项目的交互模式；
- 完整来源、星数和“哪些用了/哪些只借鉴”见 `docs/UI_REFERENCES.md`。

## 5.3 已安装的提效插件

| 插件 | 状态 | 位置/说明 |
|---|---|---|
| billion-context（4.2k★） | **已安装** | npm 全局 + `~/.zcode/cli/config.json` 已写入 SessionStart hook/MCP；**新开 ZCode 会话后生效**，当前会话不立即压缩 |
| dsh-ops（5.4k★） | **npm CLI 已安装，完整插件未启用** | 完整插件要求 DSH profile `~/.dsh/profiles/desktop`；本机没有 DSH，ZCode 不是 DSH 宿主。没有伪造空 profile；CLI 可 `dsh-ops help`，详见技能卡 |

技能使用卡：`D:/ZCodeSkillTools/skills/billion-context/SKILL.md`、`D:/ZCodeSkillTools/skills/dsh-ops/SKILL.md`（技能目录，不是插件本体）。

---

## 6. 核查模型（MATLAB AHP + 独立当前危险指数）

文件：`matlab/risk_model.m`

- AHP 8 个因子：类别严重度、异常数量、累计面积、复发性、地形、可达性、当前环境、数据置信度；核查优先级排序时剔除“当前环境”，按剩余 7 个因子归一化。
- AHP 判断矩阵 + 特征向量权重；一致性比例 **CR=0.0026 < 0.1**（通过）。
- 权重写入 `data/model_weights.json`；Python 读取同一份 AHP 权重。
- 核查优先级剔除 `environment` 后重新归一化；当前危险指数只依赖当前/未来气象、地形、土壤和人口暴露，不混入历史密度。
- 一级/二级/三级核查只表示历史异常线索的处置先后，**不是灾害发生概率**。
- 当前危险指数由 6 类自然致灾因子组成（火灾、洪涝、干旱、地灾、滑坡、泥石流）：`composite = max + 0.25 * second_max`，再乘人口暴露因子（0.60–1.00）；未来 14 天逐日重算，输出峰值日/峰值灾种。逐格网 NDVI 来自 MODIS MCD43A4 每日 NBAR（16 天滚动反演窗口；2026-10-27；180/180 有效），不再使用固定 0.45 代理。本次刷新后 180 格网为 46 个“较高”、129 个“中等”、5 个“低”，无红色；14 天峰值约 72.8（以 `/api/summary` 为准）。数值随气象刷新变化，以 `/api/summary` 为准。气象不确定性采用 Open-Meteo GFS 31 成员集合（`ensemble-api.open-meteo.com`），输出 P10/P50/P90 与超阈值情景频率；集合失败时才退回 40 次参数扰动。两者都不是校准概率，也不是官方预警。暴雨等级另按中国气象局公开的 12h/6h/3h 雨量阈值做量级对照，不代表气象部门已发布预警。公式与 GitHub 调研见 `docs/RISK_METHODS.md`。
- 输出图表：
  - `web/assets/matlab_weights.png`：权重图
  - `web/assets/matlab_levels.png`：旧版权重下的等级分布（网页已改用核查优先级面板）
  - `web/assets/matlab_top10.png`：Top 10 风险
  - `web/assets/matlab_map.png`：风险气泡图

页面右栏“核查模型 · AHP + 自然风险”可点击 **“重算核查模型（MATLAB）”** 重新运行 MATLAB 并刷新结果。

手动运行：

```bash
"D:\MATLAB\bin\matlab.exe" -sd "E:\警务遥感\matlab" -batch "risk_model"
```

---

## 7. ArcGIS 专题图

文件：`arcgis/export_map.py`

- 使用 ArcGIS Pro 3.5 Advanced / ArcPy；
- GeoJSON → FileGDB → ArcGIS 地图；
- 底图：ArcGIS Pro 已配置的 **天地图-影像（球面墨卡托）**；
- 图层：研究区边界、历史异常、高发点（按红/橙/黄/蓝拆层着色）、OpenStreetMap 公开警务设施、公开道路；
- 导出 1800×1050 PNG，并用 Pillow 叠加标题、图例、统计；
- 输出：`web/assets/arcgis_risk_map.png`（带标题/图例的专题图）；
- 同时导出 **纯底图** `web/assets/arcgis_basemap.png` / `.jpg`（研究区天地图影像，无业务图层），网页用它作为研究区静态遥感底图。
- 网页底图策略：全国尺度用 OpenTopoMap 地形瓦片铺满；研究区（zoom ≥ 6）用 ArcGIS 纯底图覆盖；瓦片通过同源代理 `/api/tile/{style}/{z}/{x}/{y}` 获取，避免公网域名下第三方瓦片来源限制。

### 7.1 多源开放数据专题图

文件：`arcgis/export_open_data.py`

- 底图：本地 ArcGIS Pro 已配置的天地图影像（由 `arcgis_basemap.jpg` + world file 加载，避免 ArcGIS Python 缺 `rasterio`）；
- 图层：WorldPop 人口 5 级、OSM 道路、高层建筑样例、警务/医院/学校/消防 POI、研究区边界；
- 输出：`web/assets/arcgis_open_data_map.png`（1800×1050，带标题/图例/署名）；
- 运行：`"C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe" arcgis\export_open_data.py`。

### 7.2 三维地形态势

文件：`arcgis/render_terrain_3d.py`

- 使用 `data/external/dem_aoi.tif`（AWS Terrain Tiles / Mapzen Terrarium）；
- 用本地 Python（`.venv`，含 rasterio + matplotlib）做地形透视，叠加高发点核查优先级；
- 输出：`web/assets/arcgis_terrain_3d.png`；
- 运行：`.venv\Scripts\python.exe arcgis\render_terrain_3d.py`。
- **说明**：ArcGIS Pro 3.5 的无界面 ArcPy 会话无法可靠写入 Scene 相机和地面高程源，因此没有把普通截图伪造成“ArcGIS 3D”；2D 专题图由 ArcGIS Pro 真实导出。网页的交互式 3D 中国改用 MapLibre GL JS + 同源 Terrarium 地形瓦片，GMT 3D 可拖拽换视角，但松手后由服务端重新渲染 PNG，仍不是浏览器的 WebGL 场景；三者边界在页面和文档中明确区分。

手动运行：

```bat
"C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe" arcgis\export_map.py
```

页面右栏“风险模型”下方可点击 **“导出 ArcGIS 专题图”**。

---

## 8. 主要 API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查：版本、运行时长、数据库/证据目录/证据密钥、演示模式、刷新状态 |
| GET | `/api/health/ready` | 就绪检查；数据库/证据目录/密钥异常时返回 503 |
| GET | `/api/config` | 区域、核查优先级、灾害目录、数据源 |
| GET | `/api/summary` | 总览统计、核查优先级计数、`current_risk`（当前危险指数/14 天峰值）、变化、MPC/气象状态 |
| GET | `/api/hotspots` | 高发点 GeoJSON（含风险分/等级/因子/判据） |
| GET | `/api/incidents` | 53 个历史异常 GeoJSON |
| GET | `/api/risk-grid` | 180 个格网：历史核查优先级 + 当前危险指数 + 六类 `current_components` + 14 天峰值 |
| GET | `/api/scenes` | 最新 MPC 场景与自然数据 |
| GET | `/api/weather` | 5 个气象点实时数据 |
| GET | `/api/police` | OpenStreetMap 公开警务设施（ODbL） |
| GET | `/api/catalog` | 17 类灾害/风险目录 |
| GET | `/api/open-data` | 多源开放数据统计、来源/许可、MPC/DEM/ArcGIS 元数据 |
| GET | `/api/mpc-tile/{key}/{z}/{x}/{y}` | 同源代理 MPC 瓦片（sentinel1 / lulc_2023 / alos_dem / modis_lst） |
| GET | `/api/ndvi` | MODIS MCD43A4 逐格网每日 NBAR NDVI、观测日期、质量与回退统计 |
| GET | `/api/verification-samples` | 83 个历史/背景核查样本、弱标签说明与现场核查 CSV 汇总 |
| GET | `/api/terrain/{z}/{x}/{y}.png` | 同源 Terrarium 高程瓦片（MapLibre 地形） |
| GET | `/api/terrain-color/{z}/{x}/{y}.png` | 同源彩色地形晕渲瓦片 |
| GET | `/api/gmt/render?az=&el=` | GMT 按方位/俯角动态渲染中国 3D 图（服务端重渲染 PNG；支持画廊拖拽换视角） |
| POST | `/api/refresh` | **刷新最新地理数据 + 重算核查优先级**（同步，接口调用用） |
| POST | `/api/refresh/start` | **启动后台刷新任务并立即返回**（网页按钮用） |
| GET | `/api/refresh/status` | 刷新真实进度/阶段/已用时间/结果 |
| GET | `/api/scenario/defaults` | 推演默认输入（nearest 气象/坡度/高程/历史） |
| POST | `/api/scenario/assess` | 自然条件 → 危险系数 + 因子贡献 |
| POST | `/api/scenario/timeline` | 未来 7/14 天逐日点位曲线 + 研究区格网帧（旧版倍率接口） |
| POST | `/api/scenario/simulate` | 真实预报基线 vs 自然因素设定情景；含逐日帧、峰值、首次阈值、触发扫描 |
| POST | `/api/auth/login` | 登录（HttpOnly 会话 Cookie）；`/api/auth/me`、`/api/auth/logout`、`/api/auth/change-password` 同组 |
| GET/POST | `/api/cases` | 案件列表（按角色过滤）/ 从热点或格网建案；`/api/cases/stats` 为统计 |
| GET | `/api/cases/{id}` | 案件详情：冻结的数据快照、任务、证据、复核、审计 |
| POST | `/api/cases/{id}/tasks` | 派发核查任务；`PATCH /api/tasks/{id}` 流转状态 |
| POST | `/api/cases/{id}/evidence` | 上传证据（multipart，≤50MB，服务端计算 SHA-256） |
| GET | `/api/evidence/{id}/download` | 下载证据原文件（需案件查看权限） |
| POST | `/api/cases/{id}/review` | 提交复核（仅“待复核”案件） |
| POST | `/api/cases/{id}/archive` | 归档（仅“已复核”案件，指挥员/管理员） |
| GET | `/api/cases/{id}/report.pdf?final=1` | 正式风险报告 PDF（含分数口径、证据哈希、复核、审计、免责声明） |
| GET | `/api/cases/{id}/qrcode.png` | 案件线索二维码（指向本机工作台） |
| GET | `/api/cases/{id}/offline-pack.zip` | 最小离线核查包（案件快照、清单、README、SHA-256 manifest；不含底图/证据原件） |
| POST/GET | `/api/cases/{id}/arrival-tokens` | 生成/列出现场到场码（短期、可限次、只存哈希） |
| POST | `/api/cases/{id}/arrival-tokens/{token_id}/revoke` | 作废到场码 |
| POST | `/api/cases/{id}/verification` | 录入核查结论 `confirmed / excluded / inconclusive` |
| GET | `/api/verifications`、`/api/verifications/stats` | 核查结论列表与评测统计（仅 confirmed/excluded 进分母） |
| GET | `/api/cases/{id}/evidence-chain?deep=1` | 证据链摘要/深度校验（重算文件 SHA-256） |
| GET | `/api/cases/{id}/arrival-circle?minutes=30` | 案件点车行到达圈（OSRM，必要时直线降级） |
| POST | `/api/arrival/circle` | 任意点车行到达圈 |
| POST | `/api/cases/{id}/drone-plan` | 案件点无人机航线（DEM 跟随，返回 KML/CSV/GeoJSON） |
| POST | `/api/drone/plan` | 任意点无人机航线 |
| GET | `/api/cases/{id}/legal-checklist` | 按案件灾种生成法条与取证清单 |
| GET | `/api/legal/meta`、`/hazards`、`/search`、`/checklist`、`/entry/{id}` | 法条草稿库元数据、灾种、检索、清单、单条 |
| GET | `/api/mobile/context` | 移动端案件上下文（`X-Arrival-Token`） |
| POST | `/api/mobile/checkin` | 移动端签到，可同时上传照片/视频 |
| POST | `/api/mobile/evidence` | 已签到后追加证据 |
| GET | `/m`、`/sw.js`、`/mobile.webmanifest` | 移动核查 H5、Service Worker、PWA manifest |
| GET | `/api/imagery/watch` | Sentinel-2 新影像到访状态（需登录） |
| POST | `/api/imagery/watch/refresh` | 查询 MPC STAC 并更新到访基线（需登录；只报新影像，不做异常识别） |
| GET | `/api/audit` | 审计日志（仅追加，按角色范围） |
| GET | `/operations` | 多场景研判页面（生态/应急/安保/巡护/协同） |
| GET | `/api/operations/options`、`/eco`、`/emergency?hazard=` | 协同部门选项、案件闭环总览、四类灾种风险格网聚合 |
| POST | `/api/operations/event`、`/linear` | 活动安保三圈层与岗位下限、线性巡护走廊（OSRM + KML/CSV） |
| GET/POST | `/api/operations/referrals`、`/api/operations/cases/{id}/referrals` | 跨部门移送台账列表/创建 |
| PATCH | `/api/operations/referrals/{id}` | 更新移送状态与反馈 |
| GET | `/sixg` | 完整 6G 空天地一体推演大屏 |
| GET | `/sixg-lab` | 旧入口兼容，307 跳转 `/sixg` |
| GET | `/api/sixg/overview` | 6G 演示场景、双时相影像元数据、变化检测指标与候选图斑 |
| POST | `/api/sixg/network` | 按场景与沙盒参数生成 6G 网络孪生时序（`normal/outage/handover/congestion`，仿真值） |
| POST | `/api/sixg/demo` | 全链路演示：网络 + 检测 + 四档 AI 形态 + AI 回馈 + 语义回传 + 联合指标 + 线索/法条/时间线/报告 |
| GET | `/api/sixg/asset/{name}` | 演示影像与检测结果（`before.png`、`after.png`、`after_overlay.png`、`diff_heatmap.png`） |
| GET | `/yantai` | 烟台预警独立工作区页面 |
| GET | `/api/yantai/workspace` | 烟台工作区聚合数据（概览/事件/资源/河段/观测/许可/台账） |
| GET | `/api/yantai/overview`、`/catalog`、`/observations`、`/permits`、`/coverage` | 试点概览、可追溯数据台账、逐景观测、许可状态、覆盖与缺口 |
| GET | `/api/yantai/resources`、`/rivers`、`/events` | 资源点、河段、事件列表（可按 priority/domain/status 过滤） |
| POST | `/api/yantai/events/{id}/review` | 写入研判（需案件账号；仅 admin/commander/reviewer） |
| POST | `/api/yantai/check` | 检查本地试点文件并持久化检查时间/指纹（非实时推送） |
| GET | `/api/yantai/events/{id}` | 事件详情、活动/合规判断、证据影像与限制 |
| GET | `/api/yantai/asset/{name}` | 烟台试点影像（P07 before/after/overlay/diff/cluster） |
| GET | `/api/yantai/climate` | 气候增强汇总：模型、观测能力、六类画像、候选气候校正（WGS84 GeoJSON） |
| GET | `/api/yantai/climate/report` | 气候增强报告 `data/yantai_climate/summary.md` |
| GET | `/workspace` | 案件工作台页面 |
| GET | `/data/zhangqiu/*`、`/data/external/*`、`/data/china_provinces.json`、`/data/china_outline.geojson` | 前端所需的显式数据白名单；不再整目录挂载 `/data` |
| POST | `/api/model/recompute` | 运行 MATLAB 重算 AHP 权重 |
| POST | `/api/export/arcgis` | 导出 ArcGIS 专题图 |
| GET | `/api/tile/{style}/{z}/{x}/{y}` | 同源底图瓦片代理（opentopo / osm；旧 esri 入口保留但上游 403） |
| GET | `/docs` | FastAPI 交互式接口文档；`POLICE_DISABLE_DOCS=1` 时关闭 |

---

## 9. 数据说明与免责声明

1. **5 个已验证类别**（火烧迹地、盗采痕迹、滑坡、泥石流、雪线变化）来自“青山卫士”任务二的实测检测结果（官方口径 19.34/25，53 个图斑）。
2. **扩展类别**（违规建设、非法倾倒、水体异常、湿地侵占、植被退化、裸土扩张、道路侵入、矿山生态破坏、火灾风险、洪涝风险、干旱风险、地质灾害隐患）是规则筛查/气象风险，**不是已验证的检测结论**，必须人工核查。
3. **警务设施/道路**来自 OpenStreetMap 公开数据（ODbL），是真实公开点位，但**不是内部警力部署**；核查任务为平台生成建议，不构成正式派警。
4. MPC 数据来自 Microsoft Planetary Computer 公开 STAC API；气象来自 Open-Meteo；全国地形底图来自 OpenTopoMap（CC-BY-SA，数据 © OpenStreetMap contributors），街道底图来自 OpenStreetMap；研究区高清影像来自 ArcGIS Pro 天地图影像。请遵守各自的使用条款。
5. **开放数据署名**：OpenStreetMap © OpenStreetMap contributors（ODbL 1.0）；WorldPop 2020（CC BY 4.0）；Sentinel-1 RTC / IO LULC（CC-BY-4.0，MPC collection 标注）；ALOS World 3D（JAXA，“other”）；MODIS LST（NASA）；MODIS MCD43A4 每日 NBAR NDVI（NASA）；AWS Terrain Tiles / Mapzen Terrarium；OpenTopoMap（CC-BY-SA）。完整清单与未能接入的数据见 `docs/OPEN_DATA.md`。
6. **数据边界**：Sentinel-5P SO2、MODIS 积雪、Microsoft Building Footprints、GPM 在本研究区无法直接取得可用预览/样本，页面没有用伪造图层替代；ArcGIS Pro Scene 的 3D 相机限制也已如实标注。
7. **GMT / 3D 边界**：GMT 生成静态中国 2D 图；3D 画廊支持拖拽换方位/俯角，松手后由服务端重新渲染 PNG（不是原生 WebGL）。网页内原生交互 3D 中国使用 MapLibre GL JS（ECharts GL 兜底），GMT 成果在画廊查看。中国省界来自公开 GeoJSON，正式发布应以自然资源部门标准地图为准。当前危险指数是筛查值，不是官方预警或灾害发生概率。
8. **安全边界（P1-E 后）**：案件工作台已有登录、角色权限、案件级访问控制、证据 SHA-256/HMAC 链、审计日志、分类限流、CSP 等安全头、健康/就绪检查；`/data` 为白名单，CORS 不再使用 `*`，Docker 以非 root 运行。仍有明确边界：演示账号默认开启，SQLite 与证据只存在本机，限流是单进程内存计数，CSP 仍保留 `unsafe-inline`，未接公安内网/等保/统一身份；真实部署必须关闭演示模式、改密码、启用 HTTPS、接入统一身份与集中审计，并完成等保测评。
9. **证据链边界**：SHA-256 与 HMAC 链只能证明“登记后文件未被改动、链头未被无痕重算”，不能证明拍摄时间、地点、拍摄者身份，也不是法定电子签章；深度校验通过不等于证据真实合法。
10. **移动端边界**：到场码只证明持码者到达，不证明身份和执法资格；离线队列在手机本地 IndexedDB 中明文保存待传内容，设备丢失存在泄露风险；Service Worker 只缓存页面壳，不缓存底图和证据原件。
11. **到达圈/无人机边界**：到达圈基于 OSRM 路网采样，不含实时路况、封路、限行和越野通行；偏远林区会降级为直线估算并在页面说明。无人机航线只做几何与 DEM 跟随，未接禁飞区、空域审批、风场、电池和避障模型，不能直接作为飞行依据。
12. **法条助手边界**：知识库是 `draft_requires_legal_review` 草稿，条文为摘要，不是官方全文；灾种映射和关键词检索可能漏项，取证清单不判断现有证据是否达到证明标准。引用、定性、移送、处罚前必须由法制部门审核，并以官方发布文本为准。
13. 不要把真实案件、人员、车辆、警务部署等敏感数据放到公网隧道或未加固的服务器上；当前端到端测试使用的 `e2e_note.txt` 是明确标注的功能测试文本，不是现场证据。

---

## 10. 常见问题

**Q1：页面打开是空白/一直转圈？**
先确认 `start_server.bat` 窗口还在运行；访问 `http://127.0.0.1:8080/api/health` 应返回 `{"status":"ok"...}`。如果 8080 被占用，修改 `start_server.bat` 里的端口（同时修改前端不需要，前端走同源 `/api`）。

**Q2：刷新很久/提示“部分数据源降级”？**
MPC 对高频访问会限流（429）。爬虫会退避重试；仍失败时用缓存数据继续重算，页面会提示警告。网页刷新已改成“后台任务 + 真实进度轮询”，正常情况下 35~60 秒完成；如果 5 分钟仍未完成，页面会报超时，不会一直卡在进度条。

**Q3：MODIS NDVI/LST 没有图片？**
当前版本为了刷新速度，MODIS HDF 产品只取元数据（名称/日期/资产），没有做服务端渲染；DEM/土地覆盖/地表水等静态产品有预览。后续可加 MODIS 的通用渲染端点。

**Q4：公网地址每次都不一样？**
`start_public.bat` 用的是 Cloudflare quick tunnel，地址是临时的。需要固定地址请用命名隧道或云服务器部署。

**Q5：ArcGIS 导出失败？**
确认 ArcGIS Pro 3.5 已安装并至少能正常启动；确认 `C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe` 存在。底图使用 ArcGIS Pro 已配置的天地图影像；如果底图加载失败，脚本会退回 Topographic。

**Q6：MATLAB 重算失败？**
确认 `D:\MATLAB\bin\matlab.exe` 存在；首次启动 MATLAB 可能较慢。失败时页面会显示错误信息，Python 仍可用已保存的权重继续运行。

**Q7：能不能完全离线？**
还不能。当前底图/影像/气象需要联网；项目已 vendored Leaflet/MapLibre/ECharts，前端本身无外部 CDN。现在只做了**最小离线核查包**：导出案件快照、任务/证据清单和 SHA-256 manifest，断网时可核对案件要点和材料是否被改动，但不含离线地图、表单填写、拍照/同步，也不能替代法定取证。要做到“山上关 Wi-Fi 仍能核查”，仍需把 OpenTopoMap/MPC 瓦片预下载到本地、把 Open-Meteo 替换为本地气象源，并补移动端/同步/冲突处理。

---

## 11. 当前完成度

- ✅ 53 个历史异常 → 31 个高发点，红/橙/黄/蓝四级
- ✅ 17 类灾害/风险目录，5 类已验证 + 12 类扩展
- ✅ MPC 最新 Sentinel-2/Landsat/MODIS/DEM/土地覆盖/地表水抓取
- ✅ Open-Meteo 实时气象 + 高程
- ✅ 刷新按钮：重新抓取 + 重算核查优先级 + 变化提示
- ✅ 自然条件输入 → 危险系数 → 14 天逐日曲线 + 研究区格网动画
- ✅ 当前危险指数：6 类自然因子 + 逐格网 MODIS NDVI + 多灾种耦合 + 人口暴露 + 14 天峰值（与历史核查优先级分离）
- ✅ 83 个历史/背景核查样本（弱标签，可通过 `verification_records.csv` 接入现场核实）+ NDVI/样本质量面板
- ✅ AdminLTE 青绿白底警务工作台主题（用户选定的 07 方案）
- ✅ 真实中国省界/国界 + OpenTopoMap 全国地形 + MapLibre 交互式 3D 中国（ECharts GL 兜底）
- ✅ GMT 中国 2D 静态图 + 可拖拽换视角的 3D PNG（画廊）+ 研究区 AOI 清晰标记（zoom≥6 自动切换高分辨率 ArcGIS 底图）
- ✅ 固定域名配置脚本（Cloudflare / ngrok / Tailscale，见 fixed_domain/）
- ✅ 警务化品牌：盾形徽章、警务遥感标题、AdminLTE 青绿白底工作台
- ✅ ECharts 时间轴（67.7k★）+ Canvas 兜底
- ✅ 已安装 billion-context；dsh-ops CLI 已装（完整插件需 DSH profile，已如实说明）
- ✅ MATLAB AHP 核查模型（CR=0.0026）与图表
- ✅ ArcGIS Pro 专题图（天地图影像底图 + 图例/统计）
- ✅ 多源开放数据：OSM 设施/道路/建筑、WorldPop 人口、AWS DEM、Sentinel-1/IO LULC/ALOS/MODIS LST
- ✅ ArcGIS 2D 专题图 + DEM 三维地形态势（未伪造 ArcGIS Scene）
- ✅ 网页“多源开放数据”面板：人口/设施/道路/建筑/山影/影像开关 + 成果画廊
- ✅ OpenStreetMap 公开警务设施/道路（真实公开）；核查任务（平台生成建议）
- ✅ 公网隧道（已实测通过 `public_url.txt`）
- ✅ 本机、局域网、公网隧道、Docker 部署脚本
- ✅ 一键/静默/登录自启动（本地与公网两种）
- ✅ 案件工作台：登录/四角色/案件队列/任务/证据/复核/归档/审计/二维码/PDF/离线包
- ✅ 证据链：SHA-256 + HMAC 链 + `case_chains` 链头锚定 + 深度文件校验 + 核查结论录入与评测统计
- ✅ 移动核查 H5：`/m` 到场码、GPS/手动坐标、拍照/视频、客户端 SHA 预览、IndexedDB 离线队列、Service Worker 壳缓存
- ✅ 车行到达圈：OSRM 放射采样 + 吸附距离校验 + 直线降级 + GeoJSON 下载
- ✅ 无人机航线：往复/环绕、DEM 跟随、KML/CSV/GeoJSON、航点上限
- ✅ 法条/取证清单助手：17 条草稿库、17 类灾种映射、案件清单、TXT 导出（须法制审核）
- ✅ 安全与运维基线：CSP/安全头、分类限流、健康/就绪检查、可选关闭文档、非 root Docker、`.env.example`
- ✅ 多场景研判：`/operations` 生态案件总览、四类灾种应急格网、活动安保三圈层、线性巡护 KML/CSV、跨部门移送台账
- ✅ 6G 演示原型：`/sixg` 完整大屏，6G 网络孪生（NTN/切片/边缘）+ 空中办案同机位精查 + Sentinel-2 双时相变化检测 + 自动线索/法条/报告；演示线索可一键转正式案件并进入 `/workspace`；6G 指标标注为仿真
- ⏳ 后续：STAC 定时 + 生产级深度学习变化检测 + 自动建线索、完整离线底图/瓦片包、PostgreSQL/PostGIS + 对象存储、统一身份/OIDC、无人机空域与禁飞区接口、法条库法制审核与版本管理、多部门协同深化/行刑衔接/警综适配、性能压测与等保测评

---

## 12. 一句话介绍

> **把卫星发现变成民警今天就能执行的核查任务，把核查结果沉淀为可复核的案件材料。**
