# 方案二：CodeArts 驱动的生态警务云化应用（华为 ICT 赛题 1 · 备选）

> **编号说明**：本文件是「方案二」，对应**华为 ICT 大赛 2026–2027 赛题 1（基于华为云产品打造 AI 创新应用）**，是备选方案。主方案是赛题 2（AgentArts），见同目录 `方案一_赛题2_AgentArts.md`。两份文件里的「方案一/方案二」是内部编号，不是赛题编号。
>
> **一句话**：不把存量平台包装成“CodeArts 从零生成”，而是坦白“存量领域底座 + CodeArts 完成云化改造与新增模块”，用**真实迁移、真实流水线、真实部署**证明华为云产品在需求理解、代码生成、构建、修复、上线各环节的价值。
>
> 适用平台：`E:\警务遥感`（警务遥感 · 生态安全与灾害风险一张图）
> 版本：v1.0（2026-11-17）
> 赛道：华为 ICT 大赛 2026–2027 · 赛题 1 · 中国区
> 状态：备选方案；仅在 AgentArts 无法接外部 MCP/OpenAPI，或团队更擅长传统云化交付时启用。

---

## 0. 先给结论

### 0.1 什么情况下选方案二

| 条件 | 说明 |
|---|---|
| AgentArts 第一周验证失败 | 不能接外部 MCP/OpenAPI，或不能稳定调用平台工具 |
| 团队没有 Agent 经验 | 但有后端/运维/数据库经验，能在一周内完成 RDS 迁移 |
| 评委更看重“云原生 + 开发过程” | 赛题 1 的评分点更偏工程交付 |
| 时间只剩 2 周 | 不做多 Agent/知识库，只做云化 + 流水线 + Demo |

### 0.2 为什么它是备选，不是首选

1. **存量代码对“开发过程”评审是减分项**。赛题 1 强调 CodeArts 在需求理解、代码生成、项目构建、问题修复、部署上线中的价值；平台已经写完，评委很容易问“这些代码是 CodeArts 生成的吗”。必须用“新增云化模块 + 真实流水线”来回答，而不是把存量代码说成新产出。
2. **赛题 1 最挤**。大量队伍会选“AI 应用 + 云部署”，同质化严重；赛题 2 的“可信智能体 + 真实行业闭环”差异更大。
3. **迁移成本真实存在**。`app/case_store.py` 是原生 SQLite SQL，`rowid`、`BEGIN IMMEDIATE`、`AUTOINCREMENT`、`?` 占位符、`sqlite3.Row` 都要改；不是换个连接字符串就能上 RDS。
4. **赛题 2 有全球总决赛**；赛题 1 也有，但竞争更激烈，差异化更难。

### 0.3 如果选方案二，最小可交付

- **云化**：ECS/CCE + RDS for PostgreSQL + Redis + OBS + ELB/HTTPS；平台在华为云跑通。
- **CodeArts**：Repo + Pipeline + CodeCheck + TestPlan + Deploy；至少 3 次可展示的“需求→生成→修复→部署”闭环。
- **新增模块**（用 CodeArts 完成，作为“新代码”证据）：
  1. DB 适配层与 SQLite→RDS 迁移工具；
  2. Redis 限流/缓存/锁；
  3. OBS 报告/导出/备份；
  4. 健康检查/就绪检查/优雅停机；
  5. 迁移与证据链回归测试。
- **Demo**：3–5 分钟，展示“云上案件闭环 + 证据链 + 移动核查 + CodeArts 流水线”。
- **材料**：开源仓库、部署文档、CodeArts 过程截图/日志、视频、分享帖（如赛题要求）。

---

## 1. 赛题要求 → 平台资产对照

| 赛题 1 要求 | 平台已有 | 需要补 | 证据 |
|---|---|---|---|
| 基于华为云产品打造 AI 创新应用 | 有遥感变化检测、风险评分、案件闭环；无华为云部署 | 华为云 ECS/CCE + RDS + Redis + OBS；可选 MaaS | 部署截图、公网地址 |
| 云上部署 + 可视化 Demo | 本地/Docker 可跑；有 Web/PWA | 云上环境、HTTPS、域名、演示数据 | 录屏、架构图 |
| 必须使用 CodeArts 代码智能体 | 无 CodeArts 记录 | CodeArts Repo/Pipeline/Agent/CodeCheck/TestPlan/Deploy | 提交记录、流水线日志、截图 |
| 基于已有智能体和 Skills 关联 RDS、Redis 等 | 无 | 用 CodeArts/华为云控制台开通 RDS/Redis/OBS，并接入 | 开通记录、连接配置（脱敏） |
| 基于已有智能体和 Skills 在华为云快速部署 | 无 | ECS/CCE 部署脚本/清单 | 发布记录、健康检查 |
| 体现需求理解/代码生成/构建/修复/上线价值 | 无 | 3 个“小需求→生成→测试→修复→上线”案例 | diff、PR、流水线、截图 |
| 开源到 Gitee/GitHub | 未初始化/无 LICENSE | 仓库、README、部署指导、使用文档、许可证、Demo | 仓库链接 |
| 中国/全球总决赛 | — | 先过中国区 | 报名/提交 |

### 1.1 赛题 1 的评分逻辑（按页面原文拆解）

- **应用价值**：是不是真应用，有没有真实场景/数据/用户。
- **华为云产品使用深度**：不是只买一台 ECS，而是 RDS/Redis/OBS/CodeArts/MaaS 等组合。
- **开发过程**：CodeArts 是否真的参与需求、生成、构建、修复、部署。
- **工程质量**：能构建、能测试、能部署、能回滚。
- **Demo/文档**：评委能不能看懂、能不能复现。
- **开源**：源码、依赖、部署指导、使用文档、许可证、截图/视频。

> 这套评分对“存量平台”是双刃剑：领域深度是优势，开发过程是短板。方案二的全部设计都围绕“把短板补成证据”。

---

## 2. 平台现状与可复用资产

### 2.1 业务与数据

| 资产 | 事实 | 出处 |
|---|---|---|
| 历史异常 | 53 个异常聚成 31 个高发点，四级优先级 | `README.md:114` |
| 风险格网 | 180 个 0.2° 格网；6 类自然因子 × 人口暴露 × 14 天峰值 | `README.md:490` |
| P07 试点 | 真实 Sentinel-2 10 m 两期 2023-11-02→2026-11-11；43 个规则候选/24.0 ha；仅 2 条进事件队列 | `README.md:130`、`docs/技术方案.md:176-184` |
| 最大簇 | 11.67 ha；目视更像农田/温室清表 | `docs/技术方案.md:179-184` |
| 烟台事件 | 3 条硬编码：农田清表负样本、大面积清表、观测缺口 | `app/yantai_api.py:477-660` |
| 2025 模型卡（原版） | 68 个候选/75.56 ha；无独立标签，不能算 precision/recall/F1 | `docs/烟台2025试点模型卡.md:46-59` |
| 案件闭环 | 四角色、建案/派单/证据/复核/归档/审计/PDF/二维码 | `app/case_store.py`、`app/case_api.py` |
| 证据链 | 每份证据 SHA-256 + 案件级 HMAC-SHA256 链 + 深度校验 | `app/case_store.py:885-998`、`:1608-1685` |
| 移动核查 | 到场码、GPS、拍照、客户端 SHA-256、IndexedDB 离线队列 | `app/mobile_api.py` |
| 到达圈 | OSRM 36 方位、吸附校验、直线降级 | `app/arrival.py:277` |
| 无人机航线 | 往复/环绕、DEM 跟随、KML/CSV | `app/drone.py:121` |
| 法条 | 17 条草稿，`draft_requires_legal_review` | `data/legal/knowledge_base.json` |
| 6G 演示 | 指标为仿真，影像是真实 Sentinel-2 | `docs/技术方案.md` |

### 2.2 技术栈与入口

- FastAPI + Uvicorn（Python 3.12）；原生 HTML/CSS/JS；Leaflet 1.9.4、ECharts 5.5、ECharts GL 2.0、MapLibre GL JS 4.7.1、globe.gl 2.46.2（`/vendor` 本地）。
- 页面：`/`、`/workspace`、`/operations`、`/sixg`、`/yantai`、`/aircase`、`/m`、`/sw.js`、`/mobile.webmanifest`；`/zhangqiu` 307→`/`；`/sixg-lab` 307→`/sixg`。
- 静态：`/static`→`web/`；`/assets`、`/vendor`、`/demo`、`/data/*`。
- 认证：站点 gate Cookie `police_gate`；案件会话 `police_session`（PBKDF2-SHA256 260000 轮，12h）；角色 admin/commander/officer/reviewer；无 CSRF token，靠 SameSite=Lax。
- 中间件顺序：CORS → GZip(min 1024) → RateLimit → SecurityHeaders → gate。
- 数据库：SQLite `instance/police.db`；证据目录 `instance/evidence/`；审计 `audit_logs`。
- 部署：Dockerfile（python:3.12-slim，非 root `appuser` uid 10001，8080）+ docker-compose；健康检查 `/api/health/ready`。

### 2.3 可复用页面/组件

| 复用 | 位置 |
|---|---|
| 顶栏/导航 | `web/workspace.html:51-73` |
| 工作台皮肤 | `workspace.css` + `light-theme.css`，外层 `id="app-view"` |
| 按钮/弹窗/提示 | `.btn`、`.modal`、`.toast`、`.section`、`.kv-grid`、`.empty-state`、`.item-card`、`.inline-form`、`.status-pill` |
| API 封装 | `web/workspace.js:111-130` 的 `api()` |
| 地图 | `/vendor` Leaflet/MapLibre；`/api/tile/*` 同源代理 |
| 移动端 | `web/sw.js`、`web/mobile.js`（只服务 `/m`） |

> 方案二不需要新做前端页面；主要改后端/部署/数据层，前端只做少量状态提示（云上/健康检查）。

---

## 3. 差距清单（按“比赛影响”排序）

| # | 缺口 | 影响 | 优先级 |
|---|---|---|---|
| 1 | 没有 CodeArts 使用记录 | 赛题 1 核心评分项缺失 | P0 |
| 2 | SQLite 单机，不是 RDS | 不能宣称“华为云数据库” | P0 |
| 3 | 没有 Redis | 不能宣称“Redis 缓存/限流” | P0 |
| 4 | 没有 OBS | 报告/导出/备份无对象存储 | P1 |
| 5 | 没有云上 HTTPS/域名/ELB | Demo 只能是 IP:端口 | P0 |
| 6 | 没有 K8s/CCE 清单 | 只能 ECS + Docker | P1 |
| 7 | 没有 CI/CD | 不能展示“构建/部署”过程 | P0 |
| 8 | 没有迁移脚本/迁移测试 | RDS 迁移不可复现 | P0 |
| 9 | `rowid`/`BEGIN IMMEDIATE`/`AUTOINCREMENT`/`?` 等 SQLite 方言 | 换库直接报错 | P0 |
| 10 | 鉴权/限流有已知 bug | 安全评审扣分 | P0 |
| 11 | 无案件/证据/权限自动化测试 | 核心卖点无测试证据 | P0 |
| 12 | 无 LICENSE/数据许可 | 开源提交不合规 | P0 |
| 13 | Docker Compose 绑定 `8080:8080`，未透传 gate 环境变量 | 安全口径不一致 | P0 |
| 14 | 无性能/备份恢复演练 | 云上可靠性无证据 | P1 |
| 15 | 无 MaaS/智能体（赛题 1 可选） | 不影响主线，但少一个“AI”亮点 | P2 |

---

## 4. 目标架构（华为云）

### 4.1 逻辑架构

```text
Internet
  │
  ▼
ELB（443/TLS）+ WAF（可选）
  │
  ├─ /            → 平台服务（ECS 或 CCE）
  ├─ /workspace   → 平台服务
  ├─ /yantai      → 平台服务
  ├─ /m           → 平台服务
  └─ /api/*       → 平台服务
        │
        ├─ RDS for PostgreSQL（案件/证据/审计/会话）
        ├─ Redis（限流/缓存/锁/可选会话）
        ├─ OBS（报告/导出/备份/Demo 资产）
        ├─ MaaS（可选：报告摘要/问答，不碰事实）
        └─ 外部数据源（MPC STAC、Open-Meteo、OSRM）
```

### 4.2 组件选型

| 组件 | 产品 | 用途 | P0/P1 |
|---|---|---|---|
| 计算 | ECS（4c8g）或 CCE | FastAPI + 静态页面 | P0 ECS；P1 CCE |
| 数据库 | RDS for PostgreSQL 15+ | 替代 SQLite | P0 |
| 缓存 | Redis 5.0+ | 限流/缓存/锁 | P0 |
| 对象存储 | OBS 私有桶 | 报告/导出/备份/Demo | P1 |
| 入口 | ELB + EIP + DNS + TLS | HTTPS | P0 |
| 防护 | WAF（可选） | SQLi/XSS/CC | P1 |
| 日志 | LTS | 应用/访问日志 | P1 |
| 监控 | CES + APM | 指标/链路/告警 | P1 |
| 密钥 | KMS/DEW | 证据密钥/DB 密码 | P0 |
| 研发 | CodeArts（Repo/Pipeline/CodeCheck/TestPlan/Deploy） | 开发过程 | P0 |
| AI 开发 | AI 开发者空间 / CodeArts 代码智能体 | 代码生成/修复 | P0 |
| 模型 | MaaS（可选） | 报告摘要/问答 | P2 |

> **为什么选 PostgreSQL 而不是 MySQL**：平台 SQL 里 `ON CONFLICT ... DO UPDATE`、`RETURNING`、部分索引/唯一约束更贴近 PG；MySQL 需要改 `ON DUPLICATE KEY UPDATE`，且 `RETURNING` 不支持。除非团队更熟 MySQL，否则选 PG。

### 4.3 网络

```text
VPC 10.0.0.0/16
├─ 公有子网 10.0.1.0/24：ELB、NAT
├─ 私有子网 10.0.2.0/24：ECS/CCE、MCP（如需要）
├─ 私有子网 10.0.3.0/24：RDS、Redis
└─ OBS VPC Endpoint
```

- 安全组：ELB 只开 443；ECS 只接受 ELB/跳板机 8080；RDS 只接受 ECS 5432；Redis 只接受 ECS 6379。
- NAT 出网只开必要域名：MPC STAC、Open-Meteo、OSRM；避免 0.0.0.0/0。
- RDS/Redis 不开公网；OBS 私有桶 + 临时签名 URL。

---

## 5. CodeArts 使用方案（核心）

### 5.1 先定叙事：不装“从零生成”

**错误叙事**：
> “这个平台是 CodeArts 从零生成的。”

评委一看提交历史/代码风格就会怀疑；而且对“存量平台”不诚实。

**正确叙事**：
> “平台是已有的领域底座（真实数据、案件闭环、证据链）。这次比赛用 CodeArts 完成**云化改造**：数据库从 SQLite 迁到 RDS、加 Redis、接 OBS、补测试、上 CCE/ECS。下面每个环节都有 CodeArts 的提交、流水线、CodeCheck、测试和部署记录。”

这样既承认存量，又把“开发过程”变成可验证的证据。

### 5.2 CodeArts 工具链

| 环节 | CodeArts 能力 | 本项目的具体用法 | 证据 |
|---|---|---|---|
| 需求 | 项目/工作项 | 把“SQLite→RDS”“Redis 限流”“OBS 报告”“健康检查”拆成 4 个需求/任务 | 工作项截图、验收标准 |
| 代码 | Repo | 导入/镜像仓库；分支 `main`/`feat/rds`/`feat/redis`/`feat/obs` | 提交记录、分支、PR |
| 生成 | 代码智能体 | 让 Agent 生成 DB 适配层、迁移脚本、测试用例、K8s 清单；人工 review | 对话截图、diff、review 评论 |
| 检查 | CodeCheck | 跑静态检查；修复高危/中危 | 检查报告、修复前后对比 |
| 测试 | TestPlan | 迁移测试、证据链回归、鉴权测试 | 测试用例/报告 |
| 构建 | Pipeline/Build | 构建 Docker 镜像；跑单测；产出制品 | 流水线日志、镜像 tag |
| 部署 | Deploy/CCE/ECS | 部署到华为云；健康检查；回滚 | 发布记录、截图 |
| 运维 | CES/LTS | 指标/日志/告警 | 监控截图 |

> 具体菜单名/按钮以实际 CodeArts 控制台为准；材料里写“能力”而不是编造 UI 路径。

### 5.3 三个“可展示的开发闭环”

#### 闭环 A：SQLite → RDS 适配层

**需求**：把 `app/case_store.py` 的 SQLite 连接替换为可配置的 DB-API 连接，支持 SQLite（本地）和 PostgreSQL（云上）。

**CodeArts 过程**：
1. 建工作项：验收标准 = 本地 SQLite 测试全过 + 云上 PG 测试全过 + 迁移脚本可重复执行。
2. 让代码智能体生成 `app/db.py` 草案：连接池、`dict_row`、事务上下文、占位符适配。
3. 人工 review：指出 `rowid`、`BEGIN IMMEDIATE`、`?` 占位符、`lastrowid` 不能直接换。
4. 让 Agent 生成 `tools/migrate_sqlite_to_rds.py` 和 `tests/test_db_migration.py`。
5. CodeCheck 报 `SQL injection`/`resource leak` 等问题；修复。
6. Pipeline 跑单测；失败；修 2 轮；通过。
7. 部署到云上；健康检查通过。

**证据**：工作项、Agent 对话、diff、CodeCheck 报告、流水线失败/成功日志、云上健康检查截图。

#### 闭环 B：Redis 限流/缓存/锁

**需求**：把进程内限流替换为 Redis 计数器；加 overview/legal 缓存；加 refresh/export 分布式锁；Redis 故障时降级到内存。

**CodeArts 过程**：
1. 建工作项：验收标准 = 多副本下限流一致；Redis down 不影响主流程；限流命中返回 429。
2. Agent 生成 `app/redis_client.py`、`app/rate_limit.py`、测试。
3. 人工 review：key 设计、TTL、`SET NX PX`、异常降级。
4. CodeCheck/测试；修复。
5. 部署 2 副本；压测；截图。

**证据**：2 副本限流命中、Redis 监控、压测报告。

#### 闭环 C：OBS 报告/导出/备份

**需求**：案件 PDF/GeoJSON/KML 导出写 OBS；提供临时签名 URL；每日备份 SQLite/证据清单到 OBS。

**CodeArts 过程**：
1. 建工作项：验收标准 = 导出可下载；URL 过期；备份可恢复。
2. Agent 生成 `app/obs_client.py`、`tools/backup_to_obs.py`、测试（用 mock）。
3. 人工 review：桶权限、生命周期、KMS、不要把证据原文公开。
4. 部署；跑一次导出/备份/恢复；截图。

**证据**：OBS 桶/对象、签名 URL、恢复记录。

> 如果时间不够，闭环 C 可以放 P1；闭环 A/B 必须有。

### 5.4 CodeArts 材料目录

```text
docs/比赛材料/codearts/
├─ README.md                 # 过程说明、时间线、截图索引
├─ 01-需求工作项.png
├─ 02-代码智能体对话.png
├─ 03-代码diff.png
├─ 04-CodeCheck报告.png
├─ 05-流水线失败.png
├─ 06-流水线成功.png
├─ 07-部署记录.png
├─ 08-健康检查.png
├─ 09-测试报告.png
└─ logs/
   ├─ pipeline-build.log
   ├─ pipeline-test.log
   └─ deploy.log
```

> 截图要带时间/项目名；日志要脱敏（不含密码/token/公网 IP 可保留但不要含密钥）。

### 5.5 代码智能体使用边界

- **可以让 Agent 生成**：DB 适配层、迁移脚本、测试用例、K8s YAML、Dockerfile 优化、日志/健康检查、文档草稿。
- **必须人工 review**：SQL 方言、事务边界、证据链逻辑、鉴权、限流、密钥处理、数据迁移。
- **不要让 Agent 改**：`case_store.py` 的证据链核心（除非有测试覆盖）、`app/security.py` 的 CSP/限流（先理解再改）、`data/legal/knowledge_base.json`（法条内容）。
- **记录**：每个 Agent 任务的目的、输入、输出、人工修改点、测试结果。

---

## 6. 数据层迁移：SQLite → RDS

### 6.1 迁移总览

```text
SQLite (instance/police.db)
  │  1. 盘点 schema/数据/方言
  │  2. 建 RDS PG
  │  3. 跑 DDL
  │  4. 按 FK 顺序迁数据
  │  5. 修 sequence/rowid/upsert
  │  6. 切连接串
  │  7. 双跑对比
  │  8. 回归测试
  ▼
RDS for PostgreSQL
```

### 6.2 必须先盘点的 SQLite 方言

| 方言 | 位置 | 迁移动作 |
|---|---|---|
| `INTEGER PRIMARY KEY AUTOINCREMENT` | `app/case_store.py:119,208` | PG `BIGINT GENERATED BY DEFAULT AS IDENTITY`；MySQL `BIGINT AUTO_INCREMENT` |
| `PRAGMA foreign_keys=ON` | `:90` | 删除；PG 默认有 FK；MySQL 用 InnoDB |
| `BEGIN IMMEDIATE` | `:107` | PG `BEGIN`；MySQL `START TRANSACTION`；或用驱动的事务上下文 |
| `rowid` | `:1389,1403,1408,1434` | **最硬**：PG 无 rowid；给 `arrival_tokens` 加显式 `id`，改查询 |
| `ON CONFLICT ... DO UPDATE` | `:939-941,1563-1566` | PG 兼容；MySQL 改 `ON DUPLICATE KEY UPDATE` |
| `?` 占位符 | 全文 | psycopg `%s`；MySQL `%s` |
| `sqlite3.Row` | `:89` | psycopg `dict_row` / `RealDictCursor` |
| `sqlite3.IntegrityError` | `:435` | DB-API `IntegrityError`；PG `UniqueViolation` |
| `cur.lastrowid` | `:437` | PG `INSERT ... RETURNING id` |
| `executescript` | `:316` | 迁移工具逐条执行，或 psycopg `execute` 多语句 |
| `connect(timeout=15)` | `:88` | 连接池 + `connect_timeout` |
| 布尔 INTEGER | `active/revoked/backfilled` | PG `BOOLEAN` 或保留 `SMALLINT`；代码统一 |
| 时间 TEXT ISO | `now_iso()` | 建议 PG `TIMESTAMPTZ`；或保留 TEXT，避免重写比较 |
| `LIKE ?` / `LIMIT ? OFFSET ?` / `COALESCE` | 多处 | 可移植；注意 `ILIKE` 仅 PG |

> 先用命令盘点，不要凭记忆：
> ```bash
> grep -nE "rowid|AUTOINCREMENT|PRAGMA|BEGIN IMMEDIATE|ON CONFLICT|lastrowid|executescript|sqlite3|\\?" app/case_store.py
> ```

### 6.3 表迁移顺序（按外键）

```text
1. users
2. sessions
3. cases
4. tasks
5. evidence
6. reviews
7. audit_logs
8. arrival_tokens
9. checkins
10. case_chains
11. verifications
12. case_referrals
```

- 先迁主表，再迁子表；或先禁用 FK，迁完再启用（PG `SET session_replication_role = replica` 需权限，不推荐）。
- 每张表迁完立即 `COUNT(*)` 对比；关键表抽样对比 `id/created_at/sha256`。
- 迁移脚本要幂等：`TRUNCATE` + 重跑，或 `ON CONFLICT DO NOTHING`；不要半途而废。

### 6.4 `rowid` 改造（最硬）

**现状**：`app/case_store.py` 有 4 处 `rowid`，用于到场码列表/作废/兑换。SQLite 的 `rowid` 是隐式主键；PostgreSQL 没有。

**改造**：
1. `arrival_tokens` 现有主键是 `token_hash`；新增显式 `id BIGINT GENERATED BY DEFAULT AS IDENTITY`（唯一），把 `rowid AS id` 改为 `id`。也可以改成 `id` 主键 + `token_hash UNIQUE`，二选一，迁移脚本统一。
2. 所有 `SELECT rowid, ...` → `SELECT id, ...`；注意 `SELECT rowid AS id, *` 改成 `SELECT id, *` 会出现重复列，改成显式列清单，或 `SELECT *` 后直接读 `id`。
3. 所有 `WHERE rowid = ?` → `WHERE id = ?`。
4. 如果 API 返回了 `rowid` 字段，改成 `id`；前端若用到，改字段名。
5. 迁移时按 `created_at`/`token_hash` 生成 `id`；迁完 `setval` 到 max(id)。
6. `token_hash` 保持主键；加索引 `(case_id, revoked)`、`(expires_at)`；不要再加 `UNIQUE(token)`，实际列名是 `token_hash`。

**验收**：
- 到场码列表/作废/兑换三条路径在 PG 上全过；
- 并发兑换同一 token 只成功一次（`UPDATE ... WHERE id=? AND revoked=0 AND (max_uses=0 OR uses<max_uses)` + 行数判断）；
- 旧 SQLite 数据迁后 token 不丢。

### 6.5 `BEGIN IMMEDIATE` 改造

**现状**：`write_conn()` 用 `BEGIN IMMEDIATE` 抢写锁。

**改造**：
- PG：`BEGIN` 即可；需要行锁时用 `SELECT ... FOR UPDATE`。
- 关键写路径：
  - 建案/派单/证据登记/复核/归档：单事务，失败回滚。
  - 证据链追加：`SELECT ... FOR UPDATE` 锁 `case_chains` 行，再追加，避免并发断链。
  - 到场码兑换：`UPDATE arrival_tokens SET uses=uses+1 WHERE id=? AND revoked=0 AND (max_uses=0 OR uses<max_uses)`，检查 rowcount。
- 连接池：`psycopg_pool.ConnectionPool(min_size=2, max_size=10)`；每个请求一个连接；事务结束归还。

### 6.6 `lastrowid` / `RETURNING`

- SQLite：`cur.lastrowid`。
- PG：`INSERT INTO cases (...) VALUES (...) RETURNING id`；`cur.fetchone()["id"]`。
- MySQL：`cursor.lastrowid` 可用；或 `SELECT LAST_INSERT_ID()`。
- 统一封装 `insert_returning_id(conn, sql, params)`，按驱动分支。

### 6.7 `ON CONFLICT` 改造

- PG：
  ```sql
  INSERT INTO case_chains (case_id, head, count, updated_at)
  VALUES (%s, %s, %s, %s)
  ON CONFLICT (case_id) DO UPDATE
  SET head = EXCLUDED.head, count = EXCLUDED.count, updated_at = EXCLUDED.updated_at;
  ```
- MySQL：
  ```sql
  INSERT INTO case_chains (case_id, head, count, updated_at)
  VALUES (%s, %s, %s, %s)
  ON DUPLICATE KEY UPDATE
    head = VALUES(head), count = VALUES(count), updated_at = VALUES(updated_at);
  ```
- 前提：`case_chains.case_id` 有唯一约束；否则 `ON CONFLICT` 不生效。

### 6.8 时间/布尔

- **时间**：平台用 Python `now_iso()` 写 TEXT ISO，字符串比较可移植。建议 P0 **保留 TEXT**，减少改动；P1 再迁 `TIMESTAMPTZ`。
- 如果迁 `TIMESTAMPTZ`：所有 `expires_at < ?`、`created_at >= ?` 比较要改成 `timestamptz` 参数；前端展示要统一时区。
- **布尔**：SQLite 用 INTEGER 0/1；PG 用 `BOOLEAN` 更清晰，但代码里 `if row["active"]` 都可用；如果保留 `SMALLINT`，注意 `WHERE active = 1` 在 PG 也合法（`SMALLINT` 比较）。建议 P0 保留 `SMALLINT`，P1 再改 `BOOLEAN`。

### 6.9 迁移脚本

```text
tools/
├─ migrate_sqlite_to_rds.py   # 读 SQLite，写 PG；支持 --dry-run/--truncate/--batch
├─ verify_migration.py        # 表计数/抽样/证据链对比
└─ backup_sqlite.py           # 迁移前备份 db + evidence 清单
```

**`migrate_sqlite_to_rds.py` 要点**：
- 读 `POLICE_DB_PATH`（SQLite）；写 `POLICE_DB_URL`（PG）。
- 按 §6.3 顺序迁；每表 `batched`（500–1000 行）。
- 保留原始 `id`；迁完 `setval`。
- `--dry-run` 只打印计数；`--truncate` 先清空目标表；`--batch` 可调。
- 失败回滚整表事务；记录失败行到 `migration_errors.jsonl`。
- 不迁 `sqlite_sequence`；不迁 `PRAGMA`。

**`verify_migration.py` 要点**：
- 每表 `COUNT(*)` 对比；主键集合对比；抽样 20 行字段对比。
- 证据链：对每个案件重算 HMAC，对比 `case_chains.head/count`。
- 输出 `migration_report.json`：通过/失败/差异。

### 6.10 切换与回滚

1. 维护窗口：停写/停服务；备份 `police.db` + `instance/evidence/`。
2. 跑迁移；跑验证。
3. 设 `POLICE_DB_URL=postgresql://...`；启动新版本；健康检查。
4. 冒烟：登录、建案、派单、上传证据、复核、归档、证据链、移动到场。
5. 双跑：只读对比 1–2 天；写仍走新库。
6. 回滚：改回 `POLICE_DB_PATH` + 旧镜像；保留旧库只读。

### 6.11 证据文件怎么办

- **P0**：证据文件仍在 `instance/evidence/`（本地卷/云盘）；数据库只存哈希/路径。不要为了“云化”把证据原文搬 OBS 后破坏哈希链。
- **P1**：证据原文写 OBS，数据库存 `bucket/key/version_id/etag/sha256`；读取时校验 SHA-256；本地保留清单。OBS 版本化/WORM 只作为“防篡改”增强，不宣称“司法存证”。
- **备份**：每日 `police.db` dump + 证据清单 + `case_chains` 导出到 OBS；保留 30 天；每月恢复演练。

---

## 7. Redis 接入

### 7.1 用途

| 用途 | Key 设计 | TTL | 降级 |
|---|---|---|---|
| 限流 | `rl:{bucket}:{ip}:{window}` | 窗口长度 | Redis down → 内存限流 |
| 缓存 | `cache:overview`、`cache:legal:{hash}`、`cache:hotspots` | 30 s–5 min | 直接查库 |
| 锁 | `lock:refresh`、`lock:export:{case_id}` | 30–120 s | 本地锁（单副本） |
| 会话（可选） | `sess:{session_id}` | 12 h | 回 DB `sessions` |
| 幂等 | `idem:{request_id}` | 10 min | 不降级，返回 409 |

### 7.2 代码位置

```text
app/
├─ redis_client.py      # 连接池、ping、get/set/incr/expire、lock
├─ rate_limit.py        # Redis + 内存双后端
└─ cache.py             # 简单 TTL 缓存装饰器
```

### 7.3 限流

- 现有 `app/security.py:112-124` 是进程内 `_allow()`；多副本会各算各的。
- 改成 `rate_limit.allow(key, limit, window)`：
  - Redis `INCR` + `EXPIRE`（首次设置）；返回 `count <= limit`；
  - Redis 异常 → 内存 `_allow()`；记录 `degraded=true`；
  - 429 仍返回 `{"detail": "请求过于频繁，请稍后再试"}` + `Retry-After`。
- 修复 `app/security.py:50` 的昂贵桶匹配：把 `/arrival-circle`、`/drone-plan` 改成 `/api/arrival/circle`、`/api/drone/plan`；或直接用 `path.endswith("/arrival/circle")`。
- 新增 `/api/agent/*` 桶（如果方案一也在同一平台）：60/min。

### 7.4 缓存

- `GET /api/yantai/overview`、`/api/yantai/events`、`/api/hotspots`、`/api/legal/search` 可缓存 30 s–5 min。
- **不要缓存**：案件详情、证据链、复核列表、审计日志、移动端个人任务。
- 缓存 key 带版本：`cache:v1:overview`；发版时 `INCR` 版本或清空。
- 返回头 `X-Cache: hit/miss`，方便演示。

### 7.5 锁

- `POST /api/imagery/watch/refresh`、`POST /api/export/arcgis`、`POST /api/yantai/check` 这类重任务用 `SET lock:xxx <token> NX PX 120000`。
- 拿不到锁返回 409 `{"detail": "任务正在执行，请稍后再试"}`。
- 释放锁用 Lua 比对 token，避免误删别人的锁。

### 7.6 验收

- 2 副本下，100 次并发请求同一 IP，429 次数符合 300/min/副本总额（或按全局 300/min，取决于设计）。
- Redis 停掉后，主流程仍可用（降级日志可见）。
- 缓存命中率/锁等待时间在监控里可见。

---

## 8. OBS 接入

### 8.1 用途

| 用途 | 路径 | 说明 |
|---|---|---|
| 报告 | `reports/{case_id}/{report_id}.pdf` | 案件 PDF |
| 导出 | `exports/{case_id}/{ts}.geojson` / `.kml` / `.csv` | 到达圈/航线/图斑 |
| 备份 | `backups/{date}/police.db.gz`、`evidence_manifest.json` | 每日 |
| Demo | `demo/{video,screenshots}/` | 提交材料 |
| 证据（P1） | `evidence/{case_id}/{sha256}` | 可选；保留本地清单 |

### 8.2 代码位置

```text
app/obs_client.py      # 连接、put_object、sign_url、exists、list
tools/backup_to_obs.py # 备份 db/清单
tools/restore_from_obs.py
```

### 8.3 配置

```env
POLICE_OBS_ENDPOINT=https://obs.cn-north-4.myhuaweicloud.com
POLICE_OBS_BUCKET=eco-police-demo
POLICE_OBS_AK=...
POLICE_OBS_SK=...
POLICE_OBS_REGION=cn-north-4
```

- AK/SK 用 KMS/环境变量，不入库、不进 Git。
- 桶私有；只给应用账号 `PutObject/GetObject/ListBucket`；不给 `DeleteBucket`。
- 生命周期：`reports/` 90 天；`backups/` 30 天；`demo/` 长期。
- 服务端加密 SSE-KMS；版本化开启（可选）。

### 8.4 签名 URL

- 下载报告/导出：后端生成 5 分钟签名 URL，前端 `window.location` 打开。
- 不要在前端放 AK/SK；不要公开桶。
- 签名 URL 不写日志（或只记 object key）。

### 8.5 备份/恢复

- 每日 `pg_dump` + `evidence_manifest.json`（文件名/SHA-256/大小/案件 ID）+ `case_chains` 导出。
- 备份文件 gzip 后传 OBS；保留 30 天。
- 每月恢复演练：下载备份 → 起临时 PG → 导入 → 跑 `verify_migration.py` → 记录 RTO/RPO。

### 8.6 边界

- OBS 不是“司法存证”；版本化/WORM 只防误删/篡改，不替代鉴定。
- 证据原文上 OBS 后，读取必须校验 SHA-256；校验失败要告警。
- 不要把 `police.db` 当 live DB 放 OBS；SQLite 文件锁在对象存储上不可用。

---

## 9. 应用层改造

### 9.1 配置

新增/统一：

```env
# 数据库
POLICE_DB_URL=postgresql://user:pass@rds-host:5432/police
POLICE_DB_POOL_MIN=2
POLICE_DB_POOL_MAX=10
POLICE_DB_CONNECT_TIMEOUT=10

# Redis
POLICE_REDIS_URL=redis://:pass@redis-host:6379/0
POLICE_REDIS_TIMEOUT=2
POLICE_RATE_BACKEND=redis|memory

# OBS
POLICE_OBS_ENDPOINT=...
POLICE_OBS_BUCKET=...
POLICE_OBS_AK=...
POLICE_OBS_SK=...
POLICE_OBS_REGION=...

# 运行
POLICE_INSTANCE_DIR=/data/instance
POLICE_EVIDENCE_DIR=/data/evidence
POLICE_PUBLIC_BASE_URL=https://demo.example.com
POLICE_COOKIE_SECURE=1
POLICE_TRUST_PROXY=1
POLICE_HSTS=1
POLICE_DISABLE_DOCS=1
```

- 保留 `POLICE_DB_PATH` 作为 SQLite 本地开发回退；生产设 `POLICE_DB_URL` 优先。
- 配置校验：启动时打印“db=postgres/redis=ok/obs=ok”（不打印密码）。
- 缺关键配置时 fail fast，不要静默降级到 SQLite（除 `POLICE_DEMO_MODE=1`）。

### 9.2 DB 适配层

```text
app/db.py
├─ get_pool() / close_pool()
├─ read_conn() / write_conn()   # 兼容现有调用
├─ is_postgres() / is_sqlite()
├─ placeholder()                # ? → %s
└─ insert_returning_id()
```

- `case_store.py` 尽量只改连接/占位符/rowid/事务，不改业务 SQL 结构。
- `read_conn()`/`write_conn()` 保持上下文管理器语义；内部从 SQLite 连接换成池连接。
- `row_factory` 统一 `dict_row`；现有代码用 `row["col"]` 的不用改。
- `IntegrityError` 统一捕获 DB-API 基类。
- `BEGIN IMMEDIATE` → `conn.transaction()` 或 `BEGIN`。

### 9.3 健康检查/就绪检查

- `/api/health`：进程存活；不查 DB。
- `/api/health/ready`：DB `SELECT 1`、Redis `PING`、OBS `head_bucket`（可选）；任一失败返回 503。
- 返回：
  ```json
  {
    "status": "ok",
    "db": "ok",
    "redis": "ok",
    "obs": "ok",
    "version": "2026.11.17",
    "uptime_s": 123
  }
  ```
- ELB/CCE 用 readiness；不要用 `/api/health` 做就绪。

### 9.4 优雅停机

- Uvicorn `--timeout-graceful-shutdown 20`。
- 关闭连接池、Redis、OBS 客户端；等待在途请求。
- CCE `terminationGracePeriodSeconds: 30`。

### 9.5 日志/审计

- 结构化日志：`ts, level, request_id, user_id, method, path, status, elapsed_ms`。
- 审计：现有 `audit_logs` 保留；新增“配置变更/迁移/备份”审计。
- 不记录密码/token/证据内容；只记 ID/哈希/状态。
- LTS 采集；保留 30 天。

### 9.6 限流/安全头

- 修复昂贵桶；Redis 后端；`/api/agent/*` 桶（如果同平台）。
- CSP 不变：无外部 CDN；`/vendor`；同源 `/api`。
- Gate/会话 Cookie：云上必须 `POLICE_COOKIE_SECURE=1`；HTTPS 终止在 ELB，`POLICE_TRUST_PROXY=1`。
- 关闭 `/docs`（`POLICE_DISABLE_DOCS=1`），除非演示需要。

### 9.7 测试

| 测试 | 内容 | 工具 |
|---|---|---|
| 迁移 | 表计数/主键/抽样/证据链 | `tests/test_db_migration.py` |
| 案件 | 建案→派单→证据→复核→归档 | `tests/test_case_flow.py` |
| 证据链 | 追加/校验/篡改检测/断链 | `tests/test_evidence_chain.py` |
| 鉴权 | 未登录/角色/越权 | `tests/test_auth.py` |
| 限流 | 单副本/多副本/Redis down | `tests/test_rate_limit.py` |
| 法条 | 检索/清单/草稿标记 | `tests/test_legal.py` |
| 移动 | 到场码/兑换/重复兑换 | `tests/test_arrival_tokens.py` |
| 健康 | ready 成功/失败 | `tests/test_health.py` |
| E2E | 登录→建案→证据→PDF | Playwright（可选） |

> 现有测试只有 `tests/test_climate.py`、`tests/test_yantai_climate_api.py`，共 17 个 unittest；新增测试要能被 `python -m unittest discover -s tests -v` 发现。

---

## 10. 华为云部署

### 10.1 ECS + Docker（P0，最稳）

```text
ELB(443) → ECS(8080) → RDS/Redis/OBS
```

步骤：
1. 创建 VPC/子网/安全组。
2. 创建 RDS for PostgreSQL、Redis；记录内网地址。
3. 创建 OBS 桶；配置 AK/SK（子账号，最小权限）。
4. 创建 ECS（Ubuntu 22.04/openEuler，4c8g，50G 系统盘 + 100G 数据盘）；挂载 `/data`。
5. 安装 Docker + Compose；拉代码。
6. 配 `.env`；`docker compose up -d --build`。
7. 健康检查 `/api/health/ready`；冒烟。
8. ELB 绑 ECS:8080；申请/上传证书；HTTPS 443。
9. DNS 解析；WAF 可选。
10. LTS/CES 采集；告警。

### 10.2 CCE（P1，加分）

```text
ELB(443) → CCE Ingress → Deployment(2 replicas) → RDS/Redis/OBS
```

- `deploy/k8s/`：
  - `namespace.yaml`
  - `configmap.yaml`（非密钥配置）
  - `secret.yaml`（用 KMS/Secret 管理，不提交明文）
  - `deployment.yaml`（2 副本，readiness/liveness，resources）
  - `service.yaml`
  - `ingress.yaml`（TLS）
  - `hpa.yaml`（P2）
- 证据/实例目录用 PVC（云硬盘）或 OBS（证据 P1）。
- 滚动更新 `maxSurge=1, maxUnavailable=0`；回滚 `kubectl rollout undo`。

### 10.3 Docker Compose 修正

- 文档说“只绑 127.0.0.1”，实际 `8080:8080`；二选一：
  - 云上：`127.0.0.1:8080:8080` + ELB/Nginx 反代；
  - 或保留 `8080:8080`，但安全组只允许 ELB。
- 透传 gate 环境变量：
  ```yaml
  env_file:
    - .env
  ```
- 加 `restart: unless-stopped`；加 `healthcheck`；加 `read_only`/`tmpfs`（可选）。

### 10.4 CodeArts 流水线

```text
CodeArts Pipeline
├─ 阶段 1：代码检查
│  ├─ checkout
│  ├─ CodeCheck（Python）
│  └─ 单元测试（unittest/pytest）
├─ 阶段 2：构建
│  ├─ docker build -t eco-police:$COMMIT
│  └─ 推送 SWR（华为云容器镜像服务）
├─ 阶段 3：部署
│  ├─ ECS：ssh + docker compose pull/up
│  └─ CCE：kubectl set image / helm upgrade
└─ 阶段 4：验证
   ├─ curl /api/health/ready
   └─ 冒烟脚本
```

- 流水线失败要保留日志（这是“问题修复”的证据）。
- 镜像 tag 用 `$COMMIT_SHA` 或 `$BUILD_NUMBER`，可回滚。
- 密钥用 CodeArts 凭据/参数仓库，不写 YAML。

### 10.5 成本控制

- ECS 4c8g + RDS 2c4g + Redis 1G + OBS 按量；先领代金券。
- 不用 CCE 时，ECS + Docker 足够 Demo。
- MaaS 可选，先不买；如果要用，只做“报告摘要”，并设 token 上限。
- 备份保留 30 天；Demo 资产压缩。

---

## 11. Demo 脚本（3–5 分钟）

| 时间 | 画面 | 说明 |
|---|---|---|
| 0:00–0:30 | 首页/卫星图/31 高发点 | 痛点：候选多、误报多、核查闭环难；字幕“真实 Sentinel-2，不是演示数据” |
| 0:30–1:00 | 架构图 | 华为云：ELB + ECS/CCE + RDS + Redis + OBS + CodeArts；一句话“存量底座 + CodeArts 云化改造” |
| 1:00–1:40 | CodeArts Repo/Pipeline | 分支、提交、PR、流水线失败→修复→成功；CodeCheck 报告 |
| 1:40–2:40 | `/workspace` | 登录→建案→派单→上传证据→SHA-256→复核→归档→PDF/二维码 |
| 2:40–3:20 | 证据链 | 深校验 valid；篡改一个文件→invalid；说明“只证明登记后未改动” |
| 3:20–3:50 | `/yantai` | 3 条事件：两条负样本、一条观测缺口；不夸大 |
| 3:50–4:20 | `/m` | 到场码→GPS→拍照→离线队列→回传 |
| 4:20–4:50 | 运维 | `/api/health/ready`、RDS/Redis 监控、OBS 备份/恢复 |
| 4:50–5:00 | 收尾 | 开源仓库、部署文档、CodeArts 证据目录 |

**演示禁忌**：
- 不演示 `/api/refresh/start`（慢、打外部源）；
- 不演示自动归档/自动复核；
- 不说“检测准确率”；
- 不把 6G 仿真说成实测；
- 不把存量代码说成“CodeArts 从零生成”。

---

## 12. 评测与验收

### 12.1 功能验收

- [ ] 登录/角色/越权拦截
- [ ] 建案→派单→任务接收→证据上传→复核→归档
- [ ] 证据 SHA-256/链校验/篡改检测/断链提示
- [ ] 移动端到场码/兑换/GPS/离线队列
- [ ] 到达圈/无人机航线（降级提示）
- [ ] 法条检索/清单/草稿标记
- [ ] 烟台 3 条事件/复核
- [ ] PDF/二维码/审计

### 12.2 性能/可靠性

| 项 | 目标 | 方法 |
|---|---|---|
| 首页 P95 | ≤ 2 s | 50 并发 |
| `/api/hotspots` P95 | ≤ 500 ms | 100 并发，缓存命中 |
| 建案/证据 P95 | ≤ 1 s | 50 并发 |
| 证据链深校验 | ≤ 2 s/10 文件 | 10 文件案件 |
| 错误率 | ≤ 1% | 压测 |
| 恢复 | RTO ≤ 30 min，RPO ≤ 24 h | 备份恢复演练 |

### 12.3 安全验收

- [ ] HTTPS/HSTS/Cookie Secure
- [ ] CSP 无外部 CDN
- [ ] 登录限流/API 限流/昂贵接口限流生效
- [ ] SQL 注入（参数化）/XSS（转义）/路径穿越（证据文件名）
- [ ] 文件上传类型/大小/病毒扫描（可选）
- [ ] 密钥不入库/不进 Git
- [ ] 审计日志完整

### 12.4 CodeArts 过程验收

- [ ] 至少 3 个工作项（RDS/Redis/OBS/健康检查）
- [ ] 至少 3 个 PR/合并记录
- [ ] 至少 1 次流水线失败 → 修复 → 成功
- [ ] CodeCheck 问题清单 + 修复记录
- [ ] TestPlan 用例/报告
- [ ] 部署记录 + 健康检查截图
- [ ] 代码智能体对话/生成 diff（脱敏）

---

## 13. 需要补充 / 优化的地方（重点）

### 13.1 P0（不做会影响比赛）

| # | 事项 | 具体改动 | 验收 |
|---|---|---|---|
| 1 | DB 适配层 | 新增 `app/db.py`；`case_store.py` 改连接/占位符/rowid/事务 | SQLite + PG 测试全过 |
| 2 | RDS 迁移脚本 | `tools/migrate_sqlite_to_rds.py`、`tools/verify_migration.py` | 可重复迁移；报告通过 |
| 3 | `rowid` 改造 | `arrival_tokens` 加 `id`；改 4 处查询；API 字段同步 | 到场码三条路径 PG 通过 |
| 4 | `BEGIN IMMEDIATE` | 改 `BEGIN`/事务上下文；证据链追加加行锁 | 并发测试通过 |
| 5 | 占位符/返回主键 | `?`→`%s`；`lastrowid`→`RETURNING` | 全量测试通过 |
| 6 | Redis | `app/redis_client.py`、`app/rate_limit.py`；限流/缓存/锁 | 2 副本限流一致；Redis down 降级 |
| 7 | 修复限流 bug | `app/security.py:50` 匹配真实路径 | 30/min 生效 |
| 8 | 健康/就绪 | `/api/health/ready` 查 DB/Redis/OBS | 503/200 正确 |
| 9 | 云上部署 | ECS + Docker + ELB + HTTPS + RDS/Redis | 公网可访问；健康检查通过 |
| 10 | CodeArts | Repo/Pipeline/CodeCheck/TestPlan/Deploy；3 个闭环 | 证据目录完整 |
| 11 | 测试 | 迁移/案件/证据/鉴权/限流/法条/移动 | `unittest discover` 全过 |
| 12 | LICENSE/数据许可 | 根目录 `LICENSE`；`docs/数据许可.md` | 开源合规 |
| 13 | Compose 修正 | 绑定/环境变量/健康检查 | 与文档一致 |
| 14 | 演示材料 | 视频/截图/架构图/部署文档 | 3–5 分钟可播 |

### 13.2 P1（拿高分）

| # | 事项 | 具体改动 |
|---|---|---|
| 1 | OBS | `app/obs_client.py`；报告/导出/备份；签名 URL |
| 2 | CCE | `deploy/k8s/`；2 副本；滚动更新/回滚 |
| 3 | 监控 | LTS/CES/APM；告警规则 |
| 4 | 压测 | Locust/k6；报告；瓶颈优化 |
| 5 | 备份恢复 | 每日备份；每月演练；RTO/RPO 记录 |
| 6 | WAF | SQLi/XSS/CC 规则；误报调优 |
| 7 | 安全扫描 | CodeCheck/依赖漏洞/镜像扫描 |
| 8 | 文档 | README/部署/使用/故障处理/迁移手册 |
| 9 | 开源整理 | 目录/依赖/示例数据/许可证 |
| 10 | 分享帖 | 华为云开发者社区文章 |

### 13.3 P2（可选）

- MaaS 报告摘要（不碰事实，引用原文）；
- 多副本会话一致性；
- 读写分离/只读副本；
- 多 AZ/容灾；
- 自动扩缩容；
- 证据 OBS 版本化/WORM（仍不宣称司法存证）。

### 13.4 口径统一（答辩前必须做）

| 冲突 | 现状 | 建议 |
|---|---|---|
| P07 尺度 | README `5.5×5.7 km`；AIC 技术方案 `5.3×5.6 km` | 选一个，全文统一，加“约” |
| Docker 绑定 | 文档说只绑 `127.0.0.1`，Compose 实际 `8080:8080` | 改 Compose 或改文档 |
| Docker gate 变量 | `.env.example` 有，Compose 没透传 | 加 `env_file` |
| 6G 路由 | README 与模块说明不一致 | 实测后统一 |
| 样本口径 | 83 个核查样本/0 verified；3 例案件验证样本 | 不能合并说“83 个已验证” |
| 烟台三套结果 | P07 43/24.0 ha；2025 模型卡 68/75.56 ha；v2 全年接口 68/363.28 ha | 明确方法/时段，不混写 |
| 准确率 | 模型卡明确不能算 precision/recall/F1 | 不宣称准确率 |

---

## 14. 提交材料清单

### 14.1 开源仓库

- [ ] 源码（平台 + 迁移脚本 + 部署清单）
- [ ] 依赖（`requirements.txt`，版本锁定）
- [ ] 部署指导（ECS/CCE + RDS/Redis/OBS + CodeArts）
- [ ] 使用文档（启动、账号、演示路径）
- [ ] 许可证（`LICENSE`）
- [ ] Demo 截图/视频（3–5 分钟，≤300 MB）
- [ ] 架构图、数据流图、ER 图
- [ ] 迁移手册/回滚手册
- [ ] 测试报告/压测报告
- [ ] CodeArts 过程材料（`docs/比赛材料/codearts/`）

### 14.2 CodeArts 过程材料

- [ ] 工作项/需求/验收标准
- [ ] Repo 提交/分支/PR
- [ ] 代码智能体对话/生成 diff/人工修改
- [ ] CodeCheck 报告/修复
- [ ] 流水线失败/成功日志
- [ ] TestPlan 用例/报告
- [ ] 部署记录/健康检查
- [ ] 监控/告警截图（可选）

### 14.3 分享帖/视频

- 分享帖结构：场景 → 存量底座 → 云化改造 → CodeArts 过程 → 华为云架构 → Demo → 边界 → 仓库。
- 视频按 §11；开头 15 秒出现“真实数据 + 华为云 + CodeArts 证据”。

### 14.4 评审自查

- [ ] 是否真的用了 CodeArts（不是只把代码放上去）？
- [ ] 是否有失败→修复→成功的记录？
- [ ] 是否真的用了 RDS/Redis/OBS（不是只买 ECS）？
- [ ] 是否有迁移脚本/测试/回滚？
- [ ] 是否有公网 Demo/健康检查/监控？
- [ ] 是否开源/有 LICENSE/部署文档？
- [ ] 是否诚实（存量平台/负样本/边界）？

---

## 15. 风险与应对

| 风险 | 概率 | 影响 | 应对 |
|---|---|---|---|
| RDS 迁移改坏 SQL | 高 | 高 | 迁移脚本 + 全量测试 + 双跑对比 + 回滚 |
| `rowid` 隐藏依赖 | 高 | 高 | 先 grep；加显式 `id`；改 API/前端；并发测试 |
| MySQL/PG 方言差异 | 中 | 中 | 选 PG；避免 MySQL 特有语法；CI 双库（可选） |
| CodeArts 配额/网络 | 中 | 中 | 提前开通；本地脚本兜底；保留日志 |
| 评委质疑存量代码 | 高 | 中 | 透明叙事；新增模块/diff/流水线；不冒充从零生成 |
| 时间不够 | 高 | 高 | P0 只做 RDS/Redis/健康/部署/3 个闭环；OBS/CCE 放 P1 |
| 云上成本 | 中 | 中 | 代金券；ECS 单机；按需开 RDS/Redis |
| 安全评审 | 中 | 中 | HTTPS/Cookie Secure/CSP/限流/参数化/审计 |
| 演示环境不稳定 | 中 | 高 | 预录视频 + 本地备份；健康检查；回滚镜像 |
| 6G 分散注意力 | 中 | 低 | 不做主线；只作为可选子场景 |

---

## 16. 4 周计划

| 周 | 目标 | 交付 | 验收 |
|---|---|---|---|
| W1（11/17–11/23） | 报名 + 云资源 + DB 适配层 | 报名；VPC/RDS/Redis/ECS；`app/db.py`；迁移脚本；`rowid` 改造；`LICENSE` | 本地 SQLite 测试全过；PG 迁移成功 |
| W2（11/24–11/30） | Redis + 云上部署 + CodeArts | Redis 限流/缓存/锁；ECS+Docker+ELB+HTTPS；CodeArts Repo/Pipeline；3 个闭环 | 公网可访问；流水线成功；限流生效 |
| W3（12/1–12/7） | 测试 + OBS + 材料 | 案件/证据/鉴权/迁移测试；OBS 报告/备份；压测；CodeArts 证据目录 | 测试全过；备份恢复演练；视频初稿 |
| W4（12/8–12/14） | 打磨 + 视频 + 开源 | 视频；README/部署/使用/迁移文档；开源仓库；分享帖 | 提交清单全部勾选 |

> 报名截止 2026-11-30 是硬线；以上是内部里程碑。

---

## 17. 附录

### A. SQLite→RDS 迁移检查表

- [ ] 备份 `police.db` + `instance/evidence/`
- [ ] 盘点所有 `rowid`/`AUTOINCREMENT`/`PRAGMA`/`BEGIN IMMEDIATE`/`ON CONFLICT`/`lastrowid`/`?`
- [ ] 建 RDS PG；网络/安全组
- [ ] 跑 DDL；建索引/唯一约束
- [ ] 按 FK 顺序迁数据
- [ ] 修 sequence/identity
- [ ] 改 `rowid` 查询
- [ ] 改 `BEGIN IMMEDIATE`
- [ ] 改 `lastrowid` → `RETURNING`
- [ ] 改 `?` → `%s`
- [ ] 改 `sqlite3.Row` → `dict_row`
- [ ] 改 `IntegrityError` 捕获
- [ ] 证据链重算/对比
- [ ] 表计数/抽样对比
- [ ] 冒烟：登录/建案/派单/证据/复核/归档/移动
- [ ] 双跑 1–2 天
- [ ] 回滚演练

### B. 关键文件索引

| 用途 | 文件 |
|---|---|
| 主页/路由 | `app/main.py:453`、`:552-560` |
| 静态挂载 | `app/main.py:153-163` |
| 案件存储/证据链 | `app/case_store.py:86-107`、`:313`、`:885-998`、`:1204`、`:1533`、`:1608-1685` |
| 案件 API | `app/case_api.py` |
| 安全/CSP/限流 | `app/security.py:25-31`、`:50`、`:112-124` |
| 烟台 API | `app/yantai_api.py:477-660` |
| 法条 | `app/legal.py:345`、`:425` |
| 影像到访 | `app/imagery_watch.py:157-220` |
| 到达圈 | `app/arrival.py:277` |
| 无人机 | `app/drone.py:121` |
| Docker | `Dockerfile`、`docker-compose.yml` |
| 测试 | `tests/test_climate.py`、`tests/test_yantai_climate_api.py` |
| 模型卡 | `docs/烟台2025试点模型卡.md` |
| 技术方案 | `docs/技术方案.md` |

### C. 关键环境变量

```env
POLICE_DB_URL=postgresql://...
POLICE_DB_PATH=instance/police.db
POLICE_REDIS_URL=redis://...
POLICE_RATE_BACKEND=redis
POLICE_OBS_ENDPOINT=...
POLICE_OBS_BUCKET=...
POLICE_OBS_AK=...
POLICE_OBS_SK=...
POLICE_OBS_REGION=...
POLICE_PUBLIC_BASE_URL=https://...
POLICE_COOKIE_SECURE=1
POLICE_TRUST_PROXY=1
POLICE_HSTS=1
POLICE_DISABLE_DOCS=1
POLICE_EVIDENCE_KEY=...
POLICE_MAX_EVIDENCE_MB=25
POLICE_SESSION_HOURS=12
POLICE_OSRM_BASE=...
POLICE_DRONE_MAX_WAYPOINTS=800
```

### D. 迁移 SQL 示例（PG）

```sql
-- 到场码：保留 token_hash 主键，新增显式 id 替代 rowid
CREATE TABLE arrival_tokens (
  id BIGINT GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
  token_hash TEXT PRIMARY KEY,
  token_hint TEXT,
  case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
  created_by BIGINT NOT NULL REFERENCES users(id),
  created_by_name TEXT,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  max_uses INTEGER NOT NULL DEFAULT 0,
  uses INTEGER NOT NULL DEFAULT 0,
  revoked INTEGER NOT NULL DEFAULT 0,
  note TEXT
);
CREATE INDEX idx_arrival_tokens_case ON arrival_tokens(case_id, revoked);
CREATE INDEX idx_arrival_tokens_expires ON arrival_tokens(expires_at);

-- 证据链：case_id 唯一，支持 upsert
CREATE TABLE case_chains (
  case_id TEXT PRIMARY KEY REFERENCES cases(id) ON DELETE CASCADE,
  head TEXT NOT NULL,
  count INTEGER NOT NULL,
  updated_at TEXT NOT NULL,
  sealed_at TEXT,
  backfilled INTEGER NOT NULL DEFAULT 0
);

INSERT INTO case_chains (case_id, head, count, updated_at)
VALUES (%s, %s, %s, %s)
ON CONFLICT (case_id) DO UPDATE
SET head = EXCLUDED.head,
    count = EXCLUDED.count,
    updated_at = EXCLUDED.updated_at;
```

> 上面的 DDL 是“迁移时必须有的语义”示例；实际列以 `app/case_store.py` 的 `CREATE TABLE` 为准，逐列对照后再执行。

### E. CodeArts 过程记录模板

```text
工作项：RDS 迁移
目标：SQLite → PostgreSQL，功能不变
验收：
1. 本地 SQLite 单测全过
2. PG 单测全过
3. 迁移脚本可重复执行
4. 证据链校验通过

CodeArts 使用：
- 代码智能体：生成 app/db.py 草案、迁移脚本、测试
- 人工修改：rowid、BEGIN IMMEDIATE、? 占位符、错误处理
- CodeCheck：3 个问题 → 修复
- Pipeline：失败 2 次 → 修复 → 成功
- TestPlan：12 个用例全过
- Deploy：ECS 滚动更新，健康检查通过

证据：
- 截图：...
- 日志：...
- diff：...
```

### F. 参考口径

- P07：43 个候选/24.0 ha；最大簇 11.67 ha；YT-001 5.18 ha；YT-007 0.54 ha；仅 2 条进事件队列。
- 2025 模型卡（原版）：68 个候选/75.56 ha；高优先级 6 个；无独立标签，不能算 precision/recall/F1。
- v2 全年接口：68 个候选/363.28 ha；与模型卡不是同一轮，汇报时必须写清口径。
- 历史异常：53 个异常/31 个高发点；180 个 0.2° 格网。
- 法条：17 条草稿；`draft_requires_legal_review`。
- 6G：仿真，不是实测；不作为主线。
- 证据链：SHA-256 + HMAC；不是法定电子签章。

---

> **最后一句**：方案二能不能成立，不取决于“平台多完整”，而取决于“CodeArts 过程是否真实可查”。把失败、修复、回滚、迁移差异都留下来，比一条漂亮的成功流水线更有说服力。