# 赛题1（CodeArts）完整执行方案

> 版本：v1.0 · 2026-11-19  
> 分支：`feature/huawei-cloud`  
> 定位：按本文执行赛题1；赛题2（AgentArts）已有工作保留为资产，不再新增投入。  
> 原则：存量平台 + CodeArts 云化改造；不冒充“从零生成”；不把阿里云预演环境写成华为云交付环境。

**关联文档**

- 赛道论证：`docs/比赛方案/方案二_赛题1_CodeArts.md`
- 实施设计：`docs/比赛方案/方案二_赛题1_CodeArts_实施设计.md`
- 已完成记录：`docs/比赛方案/方案二_赛题1_CodeArts_实施记录.md`
- 赛题2 方案：`docs/比赛方案/赛题2_AgentArts_执行方案.md`

---

## 0. 一页结论

| 项 | 结论 |
|---|---|
| 赛道 | 赛题1 · CodeArts 驱动的生态警务云化应用 |
| 叙事 | 真实遥感预警底座（案件闭环、证据链、烟台数据）+ CodeArts 完成云化改造与新增能力 |
| 当前阶段 | Phase 0–1 已完成：`app/db.py`、`app/cache.py`、`app/storage.py`、双后端、36 项测试全过 |
| 尚缺 | PG 初始化 SQL、迁移/校验脚本、LICENSE、华为云资源、CodeArts 过程证据、2 worker 云端验收、演示视频 |
| 关键日期 | 报名截止 **2026-11-30**；内部提交目标 **2026-12-14** |
| 当前联调入口 | 主：`http://47.95.141.225:8080`；备：`https://police-yantai-ai.tailcda52b.ts.net` |
| 最终交付入口 | **华为云 ECS + Nginx + TLS + 域名**；阿里云入口只做预演/联调，不算赛题1交付 |
| 最大风险 | 域名/TLS、华为云资源到位时间、CodeArts 证据真实性、PG 迁移与 2 worker 验收 |
| 今天必须做 | 报名、确认代金券、开通 VPC/ECS/RDS/Redis/OBS、建 CodeArts 项目、提交 Phase 0–1 基线 |

**当前入口决策（2026-11-19 实测）**

| 通道 | 地址 | 健康检查 | 工具调用 | 用途 |
|---|---|---|---|---|
| IP 直连 | `http://47.95.141.225:8080` | 0.07 s | 0.07–0.13 s | 预演、AgentArts 联调、快速验收 |
| Tailscale Funnel | `https://police-yantai-ai.tailcda52b.ts.net` | 8–16 s | 10–14 s | HTTPS 备用；仅在 HTTP 被拒时使用 |

> Funnel 已开通并签好证书，但跨境绕行导致延迟高。赛题1 最终仍必须用华为云 ECS + Nginx/TLS，不用 Funnel 交差。

---

## 1. 决策与定位

### 1.1 为什么现在做方案二

- 平台已有真实业务闭环：案件、任务、证据、复核、归档、移动端到场、烟台事件、11 个 Agent 工具。
- 云化改造是真实工作量：SQLite → RDS、进程内限流 → Redis、本地证据 → OBS、单 worker → 2 worker、健康检查、部署与回滚。
- 这些改造天然适合 CodeArts 的“需求 → 生成/修改 → 检查 → 测试 → 构建 → 部署”链路，能拿出可核验的过程证据。
- 赛题1 的评分点是“华为云和 CodeArts 在开发过程中起了什么作用”，不是“应用从零写得多大”。

### 1.2 唯一正确的叙事

**错误**：

> “这个平台是 CodeArts 从零生成的。”

**正确**：

> “平台是赛前已有的领域底座，有真实数据、案件闭环和证据链。本次比赛用 CodeArts 完成云化改造：数据库迁到 RDS PostgreSQL、限流/缓存/锁接 Redis、证据接 OBS、补测试、上华为云 ECS + Nginx/TLS。每个环节都有 CodeArts 的工作项、会话、diff、CodeCheck、流水线、测试和部署记录。”

### 1.3 不能出现的东西

- 把赛前写好的代码说成 CodeArts 生成。
- 只在本机跑，却写“华为云部署”。
- 开了 RDS/Redis 实例，代码仍连 SQLite。
- 把阿里云 IP/Funnel 写成华为云交付地址。
- 把规则评分说成“检测准确率”，把证据链说成“法定签章”。
- 把 6G 仿真说成实测。

---

## 2. 赛题1 评分逻辑与证据

| 评审会问 | 必须拿出的证据 | 本方案对应 |
|---|---|---|
| 需求理解、代码生成用了 CodeArts 吗 | 工作项 → 生成/修改文件 → 人工 review → 测试通过 | W1/W6/W7/W8 任务映射表 |
| 构建、问题修复环节呢 | 流水线失败 → 修复 → 成功；CodeCheck 问题清单 | 至少 1 次真实失败/修复 |
| 华为云服务真的用上了吗 | RDS/Redis/OBS 实例、监控、数据落库、连接串脱敏 | 资源截图 + `/api/health` |
| 部署上线是云上吗 | 华为云 ECS、Nginx、TLS、systemd、健康检查 | 公网 HTTPS + `systemctl status` |

**证据原则**：宁可少，不可假。每个工作包至少 1 条“任务—文件—测试—commit”闭环；截图带项目名和时间；日志脱敏。

---

## 3. 当前基线（2026-11-19）

### 3.1 Git 与代码

- 分支：`feature/huawei-cloud`
- 当前仅 1 次提交：`1c2d21b chore: initial import before Huawei Cloud migration`
- Phase 0–1 的改动大量处于未提交状态；**第一步必须按逻辑分组提交并打标签**，否则 CodeArts 导入后没有清晰的开发过程。
- 建议提交分组：
  1. `feat(db): 双后端连接层与 case_store 适配`
  2. `feat(cache): 共享缓存/限流/刷新状态`
  3. `feat(storage): 本地/OBS 证据存储`
  4. `feat(deploy): 华为云 systemd/Nginx/verify 脚本`
  5. `test: 双后端/缓存/存储/gate 测试`
  6. `docs: 赛题1 实施记录与执行方案`
- 标签：`v0.2-cloud-ready`（Phase 0–1 基线）

### 3.2 已完成（Phase 0–1）

| 模块 | 文件 | 现状 |
|---|---|---|
| DB 双后端 | `app/db.py`（185 行） | `sqlite`/`postgres`；`translate_sql`、`postgres_schema`、`pg_advisory_xact_lock(7212026)`、`insert_id` |
| 缓存/限流 | `app/cache.py`（244 行） | 内存/Redis；计数、JSON、锁、健康检查；Redis 故障回退内存 |
| 证据存储 | `app/storage.py`（208 行） | local/OBS；`materialize()`；SHA-256 深校验 |
| 业务适配 | `app/case_store.py`、`app/case_api.py`、`app/mobile_api.py` | 连接、事务、证据读写走新层；`arrival_tokens` 显式 `id` |
| 安全/状态 | `app/security.py`、`app/main.py`、`app/agent_tools.py` | 共享限流、刷新状态、工具缓存 |
| 健康检查 | `app/main.py:780`、`:807` | `/api/health` 与 `/api/health/ready`，返回 db/storage/cache/refresh |
| 依赖 | `requirements.txt` | `psycopg[binary,pool]==3.3.9`、`redis==8.1.0`、`esdk-obs-python==3.26.6` |
| 部署 | `deploy/huawei/` | `nginx.conf`、`police-web.service`（2 workers）、`police-web.env.example`、`verify.sh`、`README.md` |
| 测试 | `tests/` | **36 项全部通过**（2026-11-19 实测） |

测试命令：

```bash
./.venv/Scripts/python.exe -m unittest discover -s tests -q
# 期望：Ran 36 tests ... OK
```

### 3.3 尚缺（Phase 2–4）

| # | 缺口 | 影响 | 优先级 |
|---|---|---|---|
| 1 | `migrations/001_init.sql` 不存在 | 空库无法在 PG 初始化 | P0 |
| 2 | `tools/migrate_to_pg.py` 不存在 | 无法把 SQLite 数据搬到 RDS | P0 |
| 3 | `tools/verify_parity.py` 不存在 | 迁移无法量化验收 | P0 |
| 4 | `app/rate_limit.py` 不存在 | 设计稿与实现有差异；当前限流已在 `app/security.py` + `app/cache.py`，**不阻塞** | P1（可选重构） |
| 5 | `LICENSE` 不存在 | 开源提交不合规 | P0 |
| 6 | 华为云资源未开通 | 无法宣称“华为云部署” | P0 |
| 7 | CodeArts 项目/仓库/流水线未建 | 赛题1 核心证据缺失 | P0 |
| 8 | 云端 2 worker 未验收 | 多副本限流/刷新状态未证明 | P0 |
| 9 | 域名/TLS 未定 | 无法交付 HTTPS | P0 |
| 10 | 演示视频/截图/材料 | 提交不完整 | P0 |
| 11 | 6G 案件证据链 `valid=false` | 演示“完好链”会翻车 | P0（数据体检） |

### 3.4 当前运行环境（阿里云预演）

- 服务器：Ubuntu 24.04，`/opt/police`，`police-web.service`，`uvicorn --workers 1`（**尚未切 2 worker**）。
- 公网：`http://47.95.141.225:8080`，`/api/health` 200。
- HTTPS 备用：`https://police-yantai-ai.tailcda52b.ts.net`，Funnel 已开通；延迟 8–16 s。
- 11 个 Agent 工具全部可调通；`list_yantai_events` 返回 3 条烟台事件。
- 证据链：`CASE-5E5AC4F7C2`、`CASE-DD0CCBFD86` 为 `valid=true`；`CASE-4F7BB8B9A8`（6G）为 `valid=false`（链头记录 7 条、实际 6 条）。

> 这个环境只做预演和 AgentArts 联调。赛题1 的“华为云服务使用证据”必须在华为云上重新采集。

### 3.5 数据体检（迁移前必做）

1. 对全部案件跑 `evidence_chain_report(deep=True)`，记录 `valid/count/stored_count/note`。
2. 查清 6G 案件缺失的第 7 条证据：删除、迁移遗漏、还是旧链头。
3. 能修则补齐并用审计记录说明；不能修则演示只用两个 `valid=true` 案件，材料中明确说明 6G 案件用于“链头发现删除”的反向演示。
4. 迁移后要求至少 3 个案件 `valid=true`；否则不算通过。

---

## 4. 目标架构（华为云）

```
                    公网 443（Nginx + 华为云 SSL 证书）
                              │
                    ┌─────────▼──────────┐
                    │  ECS  Ubuntu 22.04 │
                    │  uvicorn × 2       │
                    │  /opt/police       │
                    └───┬───────┬────────┘
                        │       │
        ┌───────────────▼──┐  ┌─▼──────────────┐
        │ RDS PostgreSQL 15│  │ DCS Redis 6    │
        │ 业务库 police     │  │ 限流/会话/缓存  │
        └──────────────────┘  └────────────────┘
                        │
        ┌───────────────▼──────────────────┐
        │ OBS 私有桶  evidence/{case_id}/…  │
        └──────────────────────────────────┘
                        │
        ┌───────────────▼──────────────────┐
        │ MaaS（可选，默认关闭）             │
        └──────────────────────────────────┘
```

### 4.1 资源清单

| 资源 | 最低可用 | 建议 | 用途 |
|---|---|---|---|
| ECS | 2 vCPU / 4 GB / 40 GB | 4 vCPU / 8 GB / 50+100 GB | 应用、Nginx |
| RDS PostgreSQL 15 | 1 vCPU / 2 GB / 20 GB | 2 vCPU / 4 GB / 50 GB | 业务库 |
| DCS Redis 6 | 1 GB 单机 | 1 GB 主备 | 限流/会话/缓存 |
| OBS | 私有桶 + 版本控制 | + 服务端加密 | 证据 |
| EIP | 5 Mbps | 10 Mbps | 公网 |
| SSL | 单域名 DV | — | 443 |
| MaaS | 不买 | 按量，默认关闭 | 可选 |

> 规格和价格以华为云控制台为准；先领代金券，未确认预算前不建付费资源。

### 4.2 网络与安全组

- 区域：华北-北京四（`cn-north-4`），离烟台近，ECS 与 RDS/Redis 同 VPC。
- ECS 与 RDS/Redis 同 VPC、同子网，走内网。
- 安全组入方向：
  - 22：只允许你的固定出口 IP（不要 `0.0.0.0/0`）。
  - 80：允许 `0.0.0.0/0`（仅用于跳转/证书）。
  - 443：允许 `0.0.0.0/0`。
  - 8080：**不开放公网**，只监听 `127.0.0.1`。
- RDS/Redis：不开放公网，白名单只加 ECS 内网 IP。
- OBS：私有桶；ECS 绑定 IAM 委托，避免在服务器放 AK/SK。

### 4.3 进程模型

- `uvicorn app.main:app --host 127.0.0.1 --port 8080 --workers 2`，systemd 托管。
- Nginx 反代 `127.0.0.1:8080`，TLS 终止在 Nginx。
- 2 worker 是 Redis 限流的真实理由：进程内限流会各算各的，必须外置。

---

## 5. 技术实施

### 5.1 数据层：SQLite → RDS PostgreSQL

#### 5.1.1 三个“不迁移”的决定

| 项 | 决定 | 理由 |
|---|---|---|
| 时间 | 仍用 TEXT 存 ISO 字符串 | `now_iso()` 全库统一格式，字符串比较依赖它；改 `timestamptz` 要重写所有比较和序列化 |
| 布尔 | 仍用 INTEGER 0/1 | `active/revoked/backfilled` 不改；PG 用 `INTEGER` 不用 `BOOLEAN` |
| JSON | 仍用 TEXT | `data_snapshot/detail/evidence_ids` 避免两套序列化 |

先保证行为一致，再谈类型优雅。

#### 5.1.2 迁移硬点

| # | 位置 | 现状 | PG 改法 | 验证 |
|---|---|---|---|---|
| 1 | `app/case_store.py:90` | `PRAGMA foreign_keys=ON` | PG 默认强制外键，删除该语句 | 插入孤儿 task 应失败 |
| 2 | `:107` | `BEGIN IMMEDIATE` | `BEGIN` + `pg_advisory_xact_lock(7212026)` | 并发建案不丢号 |
| 3 | `:119`、`:208` | `INTEGER PRIMARY KEY AUTOINCREMENT` | `BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY` | 插入后 id 递增 |
| 4 | `:316` | `conn.executescript(SCHEMA)` | PG 执行 `migrations/001_init.sql` | 空库可初始化 |
| 5 | `:435` | `except sqlite3.IntegrityError` | 捕获 `psycopg.errors.UniqueViolation`（23505），封装 `db.is_unique_violation()` | 重复用户名报“用户名已存在” |
| 6 | `:437` | `cur.lastrowid` | `db.insert_id()`：SQLite `lastrowid`，PG `RETURNING id` | 新建用户返回正确 id |
| 7 | `:939-941`、`:1563-1566` | `ON CONFLICT … DO UPDATE` | 原样保留（PG 支持） | 重复写入不报错且更新 |
| 8 | `:1389` | `SELECT rowid AS id, …` | 新增显式 `id`，查询改 `SELECT id, …` | 到场码列表 id 稳定 |
| 9 | `:1403` | `WHERE rowid=?`（作废） | `WHERE id=?` | 作废后兑换失败 |
| 10 | `:1408` | `SELECT rowid AS id, * …` | 显式列名，避免 `id` 重复 | 兑换返回单一 id |
| 11 | `:1434` | 扣次数 `WHERE token_hash=?` | 保留；作废判断用 `WHERE id=? AND revoked=0 AND (max_uses=0 OR uses<max_uses)` | 并发兑换不超用 |
| 12 | 全文 | `?` 占位符 | `db.Conn.execute` 内部转 `%s`（跳过字符串字面量） | 全量单测 + 冒烟 |

> `rowid` 是唯一必须改表结构的点。`arrival_tokens` 保留 `token_hash` 主键，新增 `id BIGINT GENERATED BY DEFAULT AS IDENTITY UNIQUE`，四个查询改用它；不要删主键换 id，避免动已有外键。

#### 5.1.3 新增文件

**`migrations/001_init.sql`**

- 由现有 `SCHEMA` 改写，包含：
  - `BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY`
  - `arrival_tokens.id`
  - 所有索引、唯一约束、外键
- 表顺序按外键：`users → cases → tasks → evidence → reviews → audit_logs → arrival_tokens → checkins → case_chains → verifications → case_referrals → sessions`。
- 版本表：`schema_migrations(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)`。

**`tools/migrate_to_pg.py`**

1. 连接 SQLite 与 PG。
2. 执行 `migrations/001_init.sql`。
3. 按外键顺序搬 12 张表；每表 `SELECT *` → `INSERT … ON CONFLICT DO NOTHING`；记录行数。
4. 单事务或逐表事务 + 失败清理。
5. 支持 `--dry-run` 与 `--only <table>`。

**`tools/verify_parity.py`**

- 12 张表行数一致。
- `users.username`、`cases.case_no` 集合一致。
- `evidence (case_id, sha256)` 集合一致。
- `case_chains (case_id, head, count)` 一致。
- 抽 3 个案件跑 `evidence_chain_report(deep=True)`，要求 `valid=true`。
- 输出 JSON 报告，失败退出码非 0。

#### 5.1.4 验收

```bash
# 本地 SQLite 全量测试
./.venv/Scripts/python.exe -m unittest discover -s tests -q

# PG 适配（DSN 用环境变量，不写死）
POLICE_DB_BACKEND=postgres \
POLICE_PG_DSN='postgresql://police_app:***@<rds-internal>:5432/police' \
./.venv/Scripts/python.exe -m unittest discover -s tests -q

# 迁移与校验
python -m tools.migrate_to_pg --sqlite instance/police.db --dsn "$POLICE_PG_DSN"
python -m tools.verify_parity --sqlite instance/police.db --dsn "$POLICE_PG_DSN"
```

通过标准：12 表行数/集合一致；3 个案件深校验 `valid=true`；`arrival_tokens` 兑换/作废/超次三条路径正确。

### 5.2 Redis

#### 5.2.1 实际实现与设计差异

- 设计稿写 `app/rate_limit.py`、`app/redis_client.py`；**实际代码**是 `app/cache.py` + `app/security.py` 的共享计数器。
- 本文以实际代码为准：**不新增 `app/rate_limit.py`**，避免为了对齐设计稿而重构已工作的代码。
- 如果 CodeArts 工作包需要一个“从零生成”的模块，可以把 `app/rate_limit.py` 作为 P1 可选重构；它不是赛题1 的必要条件。

#### 5.2.2 三个真实用途

| 用途 | 现状问题 | Redis 方案 | Key / TTL |
|---|---|---|---|
| 跨副本限流 | 进程内 `deque`，多 worker 各算各的 | 共享计数器/滑动窗口 | `rl:{bucket}:{ip}`，60s/300s |
| 刷新状态 | 两个 worker 看到不同状态 | `cache.get_json/set_json` | `refresh:state` |
| 工具/到达圈缓存 | 进程内/文件缓存不共享 | `cache.get/set`，Redis 优先，内存/文件回退 | `tool:...`、`arrv:...` |

#### 5.2.3 降级契约

- Redis 连接失败：记一次告警，切进程内实现，**请求不失败**。
- 每 30 秒重试；恢复后自动切回。
- 缓存值统一 JSON，不用 pickle。

#### 5.2.4 验收

- 起 2 个 worker，登录接口连打 12 次，第 11 次起 429（跨 worker 生效）。
- 停 Redis，重复请求仍 429，日志有降级记录。
- `/api/agent/chat` 连打两次同一问题，第二次 `tool_trace` 的 `elapsed_ms` 明显下降且结果一致。

### 5.3 OBS

#### 5.3.1 桶与路径

- 桶：`police-evidence-<账号ID后6位>`，**私有**，开服务端加密，开版本控制。
- Key：`evidence/{case_id}/{sha256前16}_{安全文件名}`，与本地命名一致。
- 大文件分片上传；单文件上限沿用 `POLICE_MAX_EVIDENCE_MB`。

#### 5.3.2 不变式

**证据链 HMAC 载荷不包含存储路径**，只包含 `id/filename/sha256/size/task_id/captured_at/lon/lat/note/created_at` 与前一环。换存储后端不影响链的有效性；这一点要在答辩时主动说明。

#### 5.3.3 写入与读取

- 写入：
  1. 本地流式计算 SHA-256（不整文件进内存）。
  2. 先写 OBS（`put_object` + metadata `sha256`），成功后写 DB。
  3. `stored_path = obs://bucket/key`。
  4. 本地 `instance/evidence/` 保留写缓存，失败不阻塞主流程。
- 读取：
  - `stored_path` 以 `obs://` 开头 → 服务端 `get_object` 流式返回，不公开桶。
  - 本地路径 → 现有逻辑。
  - 下载前用 DB `sha256` 与对象 metadata 比对，不一致返回 409 并写审计。
- 深校验：优先本地缓存，缺失从 OBS 拉流重算。

#### 5.3.4 对账

- `tools/verify_evidence_store.py`：遍历 DB 证据，检查 OBS 对象存在、大小/哈希一致，输出缺失清单。
- OBS 生命周期：证据对象不自动过期；版本保留 30 天。

### 5.4 应用层

| 项 | 要求 |
|---|---|
| 环境变量 | `POLICE_DB_BACKEND`、`POLICE_PG_DSN`、`POLICE_REDIS_URL`、`POLICE_OBS_BUCKET`、`POLICE_OBS_ENDPOINT`、`POLICE_STORAGE_BACKEND` |
| 健康检查 | `/api/health` 返回 db/storage/cache/refresh；`/api/health/ready` 非 ok 返回 503 |
| 优雅停机 | 处理 SIGTERM，关闭连接池/Redis |
| 日志 | 结构化；不打印 token/密码/DSN 明文 |
| 安全 | HTTPS/HSTS/Cookie Secure；CSP 无外部 CDN；参数化 SQL；上传类型/大小校验 |
| 测试 | 迁移/案件/证据/鉴权/限流/法条/移动端；SQLite 全绿 + PG 全绿 |

### 5.5 数据体检

- 迁移前跑全量 `evidence_chain_report(deep=True)`。
- 6G 案件 `CASE-4F7BB8B9A8` 当前 `valid=false`（`stored_count=7`，实际 6）。
- 演示用 `CASE-5E5AC4F7C2`（近杀虎口村）或 `CASE-DD0CCBFD86`（HS-026）作为完好链；6G 案件只用于“链头发现删除”的反向演示。
- 迁移后至少 3 个案件 `valid=true`，否则不算通过。

---

## 6. CodeArts 实施方案

### 6.1 原则

只把**真实由 CodeArts 完成**的工作算进材料。

- 赛前资产：遥感指数、AHP、6G 演示、烟台数据、前端页面、已有的 `app/db.py`/`app/cache.py`/`app/storage.py` 初版。
- CodeArts 负责：PG 初始化 SQL、迁移/校验脚本、测试补齐、云端部署、问题修复、流水线。
- 已完成的模块不补造“生成记录”；用 CodeArts 做 **review + 补测试 + 修复 + 部署**，产生真实的新 diff。

### 6.2 工作包

| 工作包 | 输入 | 产出 | 性质 | 人工把关 |
|---|---|---|---|---|
| W1 PG DDL | 12 张表字段/外键；保留 TEXT 时间/INTEGER 布尔 | `migrations/001_init.sql` | **新代码** | identity、唯一约束、索引 |
| W2 DB 适配 review | 现有 `app/db.py` 与 `case_store.py` | review 意见、补测试、修复 diff | 改造 | `?` 转义、连接池关闭、rowid |
| W3 case_store 迁移 | 12 个硬点 | `app/case_store.py` diff | 改造 | 逐条对照硬点表 |
| W4 Redis 验收/修复 | 现有 `app/cache.py`/`security.py` | 2 worker 验收脚本、修复 diff | 改造 | 降级、限流、刷新状态 |
| W5 OBS 验收/修复 | 现有 `app/storage.py` | 上传/下载/深校验脚本、修复 diff | 改造 | 大文件、中文名、哈希 |
| W6 迁移与校验脚本 | 表顺序、parity 规则 | `tools/migrate_to_pg.py`、`tools/verify_parity.py` | **新代码** | 真实数据跑一遍 |
| W7 测试 | W2–W6 | `tests/test_pg_migration.py` 等 | **新代码** | 边界、降级、异常 |
| W8 部署 | systemd/Nginx/env | `deploy/huawei/` 云端实跑 | 改造 | ECS 上验证 |

### 6.3 三个可展示闭环（从 11/19 开始，真实发生）

**闭环 A：SQLite → RDS**

1. 建工作项：验收标准 = 本地 SQLite 全绿 + PG 全绿 + 迁移可重复。
2. 让 CodeArts 生成 `migrations/001_init.sql` 与 `tools/migrate_to_pg.py` 草案。
3. 人工 review：rowid、`BEGIN IMMEDIATE`、`?`、`lastrowid`、`ON CONFLICT`。
4. CodeCheck 报问题 → 修复。
5. 流水线跑单测：失败 → 修 2 轮 → 通过。
6. 迁移副本 → `verify_parity` → 部署 → `/api/health/ready` 200。

**闭环 B：Redis + 2 worker**

1. 建工作项：验收标准 = 2 worker 下限流一致；Redis down 不阻断；429 正确。
2. 让 CodeArts 生成/补 `tests/test_gate_cache.py` 的多 worker 验收脚本。
3. 人工 review：key、TTL、降级、重试。
4. 在 ECS 起 2 worker；压测；截图。
5. 停 Redis 演练；记录降级日志。

**闭环 C：OBS + 云端证据**

1. 建工作项：验收标准 = 上传可下载、哈希一致、删对象深校验报缺失。
2. 让 CodeArts 生成 `tools/verify_evidence_store.py` 与 OBS 备份/恢复脚本。
3. 人工 review：桶权限、IAM 委托、签名 URL、生命周期。
4. 云端跑一次上传/下载/深校验/恢复；截图。

### 6.4 首日必须核实

1. CodeArts 能否创建项目/仓库并导入现有 Git 仓库（决定“改造”叙事是否成立）。
2. 代码智能体能否读取仓库上下文并产出可用的 diff。
3. CodeArts Snap/Skills 的配额、区域、实名状态是否可用。
4. 能否创建工作项、CodeCheck、TestPlan、Pipeline、Deploy。
5. 会话/任务能否导出 PDF/长图，截图是否带项目名和时间。

任一项不可用：立即记录，改用本地 git + 脚本 + 截图，不阻塞主线；在材料中如实说明。

### 6.5 过程证据矩阵

| 日期 | CodeArts 任务/会话 | 需求一句话 | 生成/修改文件 | 人工修改点 | 测试结果 | commit |
|---|---|---|---|---|---|---|
| 11-19 |  |  |  |  |  |  |
| 11-20 |  |  |  |  |  |  |
| 11-21 |  |  |  |  |  |  |

要求：每个工作包至少 1 条；截图包含任务描述、生成结果、测试输出三段；commit 与文件一一对应。

### 6.6 材料目录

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

### 6.7 代码智能体边界

- 可以让 Agent 生成：DDL、迁移脚本、测试、部署脚本、日志/健康检查、文档草稿。
- 必须人工 review：SQL 方言、事务边界、证据链、鉴权、限流、密钥、数据迁移。
- 不要让 Agent 改：`case_store.py` 的证据链核心（除非有测试覆盖）、`app/security.py` 的 CSP/限流（先理解再改）、`data/legal/knowledge_base.json`。

---

## 7. 华为云部署手册

### 7.1 控制台顺序

1. **账号与预算**：实名认证、领取代金券、确认按需计费；未确认前不建付费资源。
2. **VPC/子网**：`cn-north-4`，ECS 与 RDS/Redis 同 VPC。
3. **RDS PostgreSQL 15**：建库 `police`、用户 `police_app`；白名单只加 ECS 内网 IP。
4. **DCS Redis 6**：1 GB；记录内网地址/密码。
5. **OBS**：私有桶、版本控制、服务端加密；给 ECS 绑定 IAM 委托（最小权限）。
6. **ECS**：Ubuntu 22.04；2c4g 起；40 GB 系统盘；EIP 5 Mbps。
7. **安全组**：22 限来源 IP；80/443 开放；8080 不开放。
8. **SSL 证书**：单域名 DV；Nginx 证书路径 `/etc/nginx/ssl/`。
9. **CodeArts**：项目、Repo、Pipeline、CodeCheck、TestPlan、Deploy。

### 7.2 域名/TLS 决策（11/21 前必须定）

| 方案 | 成本 | 前提 | 风险 |
|---|---|---|---|
| A. 自有域名 + 华为云 SSL | 域名+证书 | 域名已备案（大陆 80/443） | 备案时间不可控 |
| B. `sslip.io` + Let's Encrypt | 免费 | 开 80/443；ACME 可达 | 大陆备案/端口限制；证书续期 |
| C. 华为云香港 ECS + 域名/Let's Encrypt | 中 | 无备案 | 延迟；比赛叙事弱 |
| D. 仅 EIP + HTTP | 0 | AgentArts/评审接受 HTTP | 安全评审扣分；不推荐 |
| E. 阿里云 IP/Funnel 预演 | 0 | 已有 | **不是华为云，不能作为赛题1最终交付** |

**建议**：优先 A；没有域名就 B（11/21 前试通 80/443 与 ACME）；C 作为兜底；D 只用于内部联调；E 只做预演。

### 7.3 ECS 初始化

```bash
# 以实际用户/路径为准
sudo apt update
sudo apt install -y python3.12 python3.12-venv nginx
sudo mkdir -p /opt/police /etc/nginx/ssl
sudo chown -R $USER:$USER /opt/police

# 代码放到 /opt/police，创建虚拟环境
cd /opt/police
python3.12 -m venv venv
./venv/bin/pip install -r requirements.txt
```

### 7.4 环境文件

`/etc/police-web.env`（`chmod 600`，不进 Git）：

```text
POLICE_DB_BACKEND=postgres
POLICE_PG_DSN=postgresql://police_app:***@<rds-internal>:5432/police
POLICE_REDIS_URL=redis://:<password>@<dcs-internal>:6379/0
POLICE_OBS_BUCKET=police-evidence-xxxxxx
POLICE_OBS_ENDPOINT=obs.cn-north-4.myhuaweicloud.com
POLICE_STORAGE_BACKEND=obs
POLICE_EVIDENCE_KEY=<现有证据链密钥>
POLICE_AGENT_TOKEN=<服务令牌>
POLICE_DEMO_MODE=0
```

### 7.5 迁移与启动

```bash
cd /opt/police
set -a; . /etc/police-web.env; set +a

python -m tools.migrate_to_pg --sqlite instance/police.db --dsn "$POLICE_PG_DSN"
python -m tools.verify_parity --sqlite instance/police.db --dsn "$POLICE_PG_DSN"

sudo systemctl daemon-reload
sudo systemctl enable --now police-web
sudo systemctl status police-web
curl -fsS http://127.0.0.1:8080/api/health/ready
```

### 7.6 systemd（2 workers）

参考 `deploy/huawei/police-web.service`，确认：

- `ExecStart=... uvicorn app.main:app --host 127.0.0.1 --port 8080 --workers 2`
- `EnvironmentFile=/etc/police-web.env`
- `Restart=always`
- `User=police`（不要 root）
- `WorkingDirectory=/opt/police`

### 7.7 Nginx 与 TLS

参考 `deploy/huawei/nginx.conf`，确认：

- 80 → 443 跳转。
- 443 `ssl_certificate`/`ssl_certificate_key` 指向真实证书。
- `proxy_pass http://127.0.0.1:8080`。
- `client_max_body_size` 不小于 `POLICE_MAX_EVIDENCE_MB`。
- 传递 `X-Forwarded-For`/`X-Forwarded-Proto`。
- HSTS、安全头按现有 CSP 配置。
- `nginx -t` 通过后 reload。

```bash
sudo nginx -t
sudo systemctl reload nginx
curl -I https://<domain>/
curl -fsS https://<domain>/api/health/ready
```

### 7.8 回滚

- 代码：保留上一个 commit/tag，`git checkout <tag>` + 重启。
- 镜像（如果后续用 Docker/SWR）：保留上一个 tag，`docker compose up -d`。
- 数据库：迁移前 `pg_dump` 备份；失败按备份恢复。
- 证据：OBS 版本控制保留 30 天。

### 7.9 成本控制

- 先领代金券；ECS/RDS/Redis 按需开，验收后释放不需要的实例。
- 不用 CCE/MaaS 也能完成 P0；CCE 是 P1 加分，不是必需。
- OBS 只存演示证据；开生命周期，避免长期堆积。
- 保留每日费用截图，作为“成本可控”的材料。

---

## 8. 逐日计划与门禁

### 8.1 总览

| 阶段 | 日期 | 目标 | 门禁 |
|---|---|---|---|
| P0 开通与基线 | 11/19–11/20 | 报名、资源、CodeArts、Phase 0–1 提交 | G0：资源可用、仓库干净 |
| P1 数据迁移 | 11/21–11/24 | PG DDL、迁移脚本、parity、case_store 回归 | G1：12 表一致、3 案 valid |
| P2 Redis/OBS | 11/25–11/27 | 2 worker 限流、OBS 证据、降级 | G2：云端核心链路通过 |
| P3 部署与验收 | 11/28–12/3 | ECS/Nginx/TLS、性能/安全、CodeArts 证据 | G3：公网 HTTPS + 验收清单 |
| P4 材料与提交 | 12/4–12/14 | 视频、文档、开源、证据包 | G4/G5：材料完整、提交 |

### 8.2 逐日表

| 日期 | 星期 | 任务 | 产出 | 验证 |
|---|---|---|---|---|
| 11/19 | 四 | 报名；确认代金券；建 VPC/ECS/RDS/Redis/OBS；建 CodeArts 项目；提交 Phase 0–1 基线 | 资源截图、CodeArts 项目、`v0.2-cloud-ready` | 控制台可见；`git status` 干净 |
| 11/20 | 五 | RDS 建库/用户/白名单；写 `migrations/001_init.sql`；CodeArts W1 | 空库可初始化 | `psql` 建表成功 |
| 11/21 | 六 | 写 `tools/migrate_to_pg.py`；迁移副本；域名/TLS 决策 | 迁移脚本、首次 parity | 行数一致 |
| 11/22 | 日 | `tools/verify_parity.py`；修 PG 方言；CodeArts W6 | parity 报告 | 12 表一致 |
| 11/23 | 一 | `case_store.py` PG 回归；rowid 三条路径；CodeArts W3 | 测试全绿 | 36+ 测试通过 |
| 11/24 | 二 | ECS 初始化；部署预演；2 worker 本地验收 | ECS 可跑、限流测试 | 429 跨 worker |
| 11/25 | 三 | Redis 云端接入；OBS 桶/IAM；上传/下载 | 云端 Redis/OBS 可用 | `/api/health` 全 ok |
| 11/26 | 四 | **G2 门禁**：华为云核心链路 + CodeArts 三闭环 | 公网 HTTPS、证据链 valid | 见 8.3 |
| 11/27 | 五 | OBS 深校验/对账；移动端；修复 | 证据链深校验 | 删对象报缺失 |
| 11/28 | 六 | 性能/安全验收；50 并发；CSP/TLS | 压测报告 | p95 达标 |
| 11/29 | 日 | CodeArts 证据包；截图；日志脱敏 | 证据目录 01–09 | 可复现 |
| 11/30 | 一 | **报名截止**；提交报名；缓冲 | 报名截图 | 截止前完成 |
| 12/1 | 二 | Demo 脚本；录屏环境；备份数据 | 脚本初稿 | 5 分钟内 |
| 12/2 | 三 | 录第一版视频；补截图 | 视频 v1 | 可播放 |
| 12/3 | 四 | 修演示问题；再录 | 视频 v2 | 无敏感信息 |
| 12/4 | 五 | README/部署/迁移/使用文档 | 文档包 | 按文档可复现 |
| 12/5 | 六 | LICENSE/数据许可/匿名化 | 合规文件 | `git grep` 无密钥 |
| 12/6 | 日 | 开源仓库整理；依赖锁 | 仓库可克隆 | 全新环境可跑 |
| 12/7 | 一 | 材料总审；缺口清单 | 缺口清单 | 逐项销号 |
| 12/8 | 二 | 补缺口；CodeArts 证据补录 | 完整证据包 | 评审四问可答 |
| 12/9 | 三 | 视频终版；字幕；封面 | 视频终版 | 3–5 分钟 |
| 12/10 | 四 | PPT/架构图/演示账号 | 提交包 v1 | 可演示 |
| 12/11 | 五 | 全链路彩排；断网/降级演练 | 彩排记录 | 无阻塞 |
| 12/12 | 六 | 修复；备份；材料校验 | 提交包 v2 | 清单全勾 |
| 12/13 | 日 | 最终自查；提交预演 | 提交包终版 | 无遗漏 |
| 12/14 | 一 | **提交** | 提交确认 | 完成 |

### 8.3 门禁标准

**G0（11/19）**

- [ ] 比赛报名已提交（或明确截止前提交计划）
- [ ] 华为云代金券/预算已确认
- [ ] VPC/ECS/RDS/Redis/OBS 已创建或已排期
- [ ] CodeArts 项目/仓库可访问
- [ ] Phase 0–1 已提交，`v0.2-cloud-ready` 标签存在

**G1（11/24）**

- [ ] `migrations/001_init.sql` 空库可执行
- [ ] `migrate_to_pg` 可重复执行
- [ ] `verify_parity` 12 表一致
- [ ] 3 个案件 `deep=True` 为 `valid=true`
- [ ] SQLite + PG 测试全绿

**G2（11/26）**

- [ ] 华为云 ECS 公网 HTTPS 可访问
- [ ] `/api/health/ready` 返回 200
- [ ] 2 worker 下限流跨进程生效
- [ ] OBS 上传/下载/深校验通过
- [ ] CodeArts 至少 3 个工作项、1 次失败→修复→成功
- [ ] 若未通过：砍 OBS/CCE 等 P1，保 P0；仍不可用则评估回退赛题2

**G3（11/30）**

- [ ] 报名已提交
- [ ] 核心验收清单通过
- [ ] 演示账号可用
- [ ] 证据包 01–09 完成

**G4（12/7）**

- [ ] 视频初版
- [ ] 文档/README/部署/迁移
- [ ] LICENSE/匿名化
- [ ] 开源仓库可克隆

**G5（12/14）**

- [ ] 提交材料全部上传
- [ ] 视频可播放
- [ ] 证据包完整
- [ ] 提交确认截图

---

## 9. 验收清单

### 9.1 数据

- [ ] 12 张表行数一致
- [ ] `evidence (case_id, sha256)` 集合一致
- [ ] `case_chains (case_id, head, count)` 一致
- [ ] 3 个案件 `evidence_chain_report(deep=True)` 为 `valid=true`
- [ ] `arrival_tokens` 兑换/作废/超次三条路径正确

### 9.2 功能

- [ ] 登录/角色/越权拦截
- [ ] 建案 → 派单 → 任务接收 → 上传证据 → 复核 → 归档
- [ ] 证据 SHA-256/链校验/篡改检测/断链提示
- [ ] 移动端到场码/兑换/GPS/离线队列
- [ ] 到达圈/无人机航线（降级提示）
- [ ] 法条检索/清单/草稿标记
- [ ] 烟台 3 条事件/复核
- [ ] PDF/二维码/审计

### 9.3 性能与安全

| 项 | 目标 | 方法 |
|---|---|---|
| 首页 P95 | ≤ 2 s | 50 并发 |
| `/api/hotspots` P95 | ≤ 500 ms | 100 并发，缓存命中 |
| 建案/证据 P95 | ≤ 1 s | 50 并发 |
| 证据链深校验 | ≤ 2 s/10 文件 | 10 文件案件 |
| 错误率 | ≤ 1% | 压测 |
| 恢复 | RTO ≤ 30 min，RPO ≤ 24 h | 备份恢复演练 |

- [ ] HTTPS/HSTS/Cookie Secure
- [ ] CSP 无外部 CDN
- [ ] 登录/API/昂贵接口限流生效
- [ ] SQL 注入/ XSS/路径穿越防护
- [ ] 密钥不入库/不进 Git
- [ ] 审计日志完整

### 9.4 CodeArts 过程

- [ ] 至少 3 个工作项（RDS/Redis/OBS/健康检查）
- [ ] 至少 3 个 PR/合并记录
- [ ] 至少 1 次流水线失败 → 修复 → 成功
- [ ] CodeCheck 问题清单 + 修复记录
- [ ] TestPlan 用例/报告
- [ ] 部署记录 + 健康检查截图
- [ ] 代码智能体对话/生成 diff（脱敏）

### 9.5 命令级自查

```bash
# 1) 测试
./.venv/Scripts/python.exe -m unittest discover -s tests -q

# 2) 云上健康
curl -fsS https://<domain>/api/health/ready | python -m json.tool

# 3) 2 worker 限流（路径按实际登录接口替换）
for i in $(seq 1 12); do
  curl -s -o /dev/null -w "%{http_code}\n" -X POST https://<domain>/api/login \
    -H 'Content-Type: application/json' -d '{"username":"demo","password":"***"}'
done
# 期望：第 11 次起 429

# 4) 证据链深校验（用工具/管理端接口；案件用两个 valid 案例）
# 期望：CASE-5E5AC4F7C2 / CASE-DD0CCBFD86 -> valid=true

# 5) SQLite 残留
git grep -n "sqlite3\." -- '*.py'
# 期望：只命中 app/db.py、app/case_store.py

# 6) 服务状态
sudo systemctl status police-web
sudo nginx -t
```

---

## 10. Demo 脚本（3–5 分钟）

| 时间 | 画面 | 说明 |
|---|---|---|
| 0:00–0:30 | 首页/卫星图/31 高发点 | 痛点：候选多、误报多、核查闭环难；字幕“真实 Sentinel-2，不是演示数据” |
| 0:30–1:00 | 架构图 | 华为云：ECS + Nginx/TLS + RDS + Redis + OBS + CodeArts；一句话“存量底座 + CodeArts 云化改造” |
| 1:00–1:40 | CodeArts Repo/Pipeline | 分支、提交、PR、流水线失败→修复→成功；CodeCheck 报告 |
| 1:40–2:40 | `/workspace` | 登录→建案→派单→上传证据→SHA-256→复核→归档→PDF/二维码 |
| 2:40–3:20 | 证据链 | 深校验 valid；篡改一个文件→invalid；说明“只证明登记后未改动” |
| 3:20–3:50 | `/yantai` | 3 条事件：两条负样本、一条观测缺口；不夸大 |
| 3:50–4:20 | `/m` | 到场码→GPS→拍照→离线队列→回传 |
| 4:20–4:50 | 运维 | `/api/health/ready`、RDS/Redis 监控、OBS 备份/恢复 |
| 4:50–5:00 | 收尾 | 开源仓库、部署文档、CodeArts 证据目录 |

**演示禁忌**

- 不演示 `/api/refresh/start`（慢、打外部源）。
- 不演示自动归档/自动复核。
- 不说“检测准确率”。
- 不把 6G 仿真说成实测。
- 不把存量代码说成“CodeArts 从零生成”。
- 不把阿里云预演地址说成华为云交付地址。

**演示数据**

- 完好证据链：`CASE-5E5AC4F7C2`、`CASE-DD0CCBFD86`。
- 6G 案件 `CASE-4F7BB8B9A8` 只用于“链头发现删除”的反向演示，不宣称完好。

---

## 11. 证据归档

| 编号 | 证据 | 形式 | 备注 |
|---|---|---|---|
| E-01 | 比赛报名确认 | 截图/邮件 | 11/30 前 |
| E-02 | Git 分支/提交/tag | 截图 + `git log` | `v0.2-cloud-ready` |
| E-03 | CodeArts 工作项 | 截图 | 至少 3 个 |
| E-04 | 代码智能体会话 | 截图/导出 | 脱敏 |
| E-05 | 代码 diff / PR | 截图/链接 | 任务对应 |
| E-06 | CodeCheck 报告 | PDF/截图 | 问题+修复 |
| E-07 | 流水线失败日志 | 截图/日志 | 真实失败 |
| E-08 | 流水线成功日志 | 截图/日志 | 修复后 |
| E-09 | 测试报告 | 截图/JSON | SQLite+PG |
| E-10 | ECS/RDS/Redis/OBS 实例 | 截图 | 连接串脱敏 |
| E-11 | HTTPS/健康检查 | 截图 + `curl` | `/api/health/ready` |
| E-12 | 2 worker 限流 | 截图/日志 | 429 |
| E-13 | 证据链 deep 校验 | 截图/JSON | 3 案 valid |
| E-14 | 演示视频 | MP4 | 3–5 分钟 |
| E-15 | 开源仓库/LICENSE | 链接/截图 | 可克隆 |

**命名**：`E-03_CodeArts工作项_20261120.png`；截图带项目名、时间；日志去掉密码/token/DSN。

---

## 12. 提交材料清单

- [ ] 比赛报名确认
- [ ] 开源仓库（Gitee 优先）：源码、依赖锁、README、LICENSE、数据许可
- [ ] 部署文档：华为云资源、环境变量、迁移、Nginx/TLS、回滚
- [ ] 迁移文档：SQLite→RDS、rowid、parity、回滚
- [ ] 使用文档：账号、角色、案件闭环、移动端、证据链
- [ ] CodeArts 证据包：工作项、会话、diff、CodeCheck、流水线、测试、部署
- [ ] 华为云资源截图：ECS/RDS/Redis/OBS/监控（脱敏）
- [ ] 3–5 分钟演示视频
- [ ] 演示账号（只读）
- [ ] 架构图/PPT
- [ ] 数据许可与隐私说明
- [ ] 提交确认截图

---

## 13. 风险与应对

| 风险 | 概率 | 影响 | 应对 | 截止 |
|---|---|---|---|---|
| 域名/TLS 来不及 | 高 | 高 | 11/21 定方案；优先自有域名；备选 sslip.io+LE；香港 ECS 兜底 | 11/21 |
| 华为云资源/代金券未到位 | 中 | 高 | 11/19 确认；先开最低规格；按需释放；阿里云只做预演 | 11/20 |
| CodeArts 配额/不可用 | 中 | 高 | 首日核实；本地 git+脚本兜底；如实记录 | 11/19 |
| PG 方言遗漏 | 中 | 高 | parity + 全量单测 + `git grep` | 11/24 |
| rowid 改造引入到场码 bug | 中 | 高 | 显式 id + 三条路径单测 + 并发兑换 | 11/23 |
| 2 worker 限流不一致 | 中 | 高 | Redis 共享计数 + 12 次连打验收 | 11/26 |
| 6G 案件证据链 invalid | 高 | 中 | 数据体检；演示用两个 valid 案件；6G 只做反向演示 | 11/20 |
| CodeArts 证据被质疑“事后补” | 中 | 高 | 任务-提交映射 + 时间戳连续 + 当场可复现 | 全程 |
| 存量代码与“生成”叙事冲突 | 高 | 中 | 主动披露赛前资产；只主张改造部分 | 全程 |
| 演示环境不稳定 | 中 | 高 | 预录视频 + 本地备份 + 健康检查 + 回滚 | 12/10 |
| 云成本超预算 | 中 | 中 | 代金券；最低规格；按需释放；不买 CCE/MaaS | 全程 |
| 安全评审扣分 | 中 | 中 | HTTPS/HSTS/CSP/限流/参数化/审计 | 11/30 |

---

## 14. 边界与口径

- 不宣称“从零生成”；只主张 CodeArts 完成云化改造与新增能力。
- 不把阿里云 IP/Funnel 写成华为云交付地址；最终证据必须在华为云采集。
- 不宣称“检测准确率”；规则评分只用于排序。
- 不宣称“法定签章”；证据链只证明登记后未改动。
- 不把 6G 仿真说成实测。
- 不做 K8s/CCE 主线；CCE 只在时间允许时作为 P1 加分。
- 不使用真实敏感数据；演示数据/账号/口令全部替换。
- 不把密钥写入仓库、文档、截图。

---

## 15. 今天（11/19）就要做

1. [ ] 完成比赛报名（赛题1），保存确认截图；若需提案，用本文第 0/1 节。
2. [ ] 确认华为云代金券/预算；未确认前不建付费资源。
3. [ ] 创建 VPC/子网/安全组；规划 ECS/RDS/Redis/OBS。
4. [ ] 创建 RDS PostgreSQL 15、DCS Redis 6、OBS 私有桶；记录内网地址。
5. [ ] 创建 CodeArts 项目/仓库，导入 `feature/huawei-cloud`。
6. [ ] 按 3.1 分组提交 Phase 0–1，打 `v0.2-cloud-ready` 标签。
7. [ ] 建 CodeArts 工作项 W1（PG DDL）并让智能体生成 `migrations/001_init.sql` 草案。
8. [ ] 人工 review DDL：identity、唯一约束、索引、外键顺序。
9. [ ] 写 `tools/migrate_to_pg.py` 骨架；先跑 `--dry-run`。
10. [ ] 记录第一条 CodeArts 证据（任务+生成+review+测试+commit）。

**今天的唯一硬指标**：CodeArts 里跑通第一条真实任务（W1 PG DDL），并留下“任务—文件—review—测试—commit”五段证据。没有这条，后面的 CodeArts 叙事都是空的。

---

## 附录 A：环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `POLICE_DB_BACKEND` | `sqlite` | `postgres` 时启用 RDS |
| `POLICE_PG_DSN` | 空 | PG 连接串 |
| `POLICE_REDIS_URL` | 空 | 空则内存降级 |
| `POLICE_OBS_BUCKET` / `POLICE_OBS_ENDPOINT` | 空 | 空则本地证据 |
| `POLICE_STORAGE_BACKEND` | `local` | `obs` 时写对象存储 |
| `POLICE_EVIDENCE_KEY` | 现有 | 证据链 HMAC 密钥 |
| `POLICE_AGENT_TOKEN` | 现有 | Agent 服务令牌 |
| `POLICE_DEMO_MODE` | `1` | 演示必须 `0` |

## 附录 B：PG DDL 示例

```sql
CREATE TABLE users (
  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  username TEXT NOT NULL UNIQUE,
  display_name TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('admin','commander','officer','reviewer')),
  password_hash TEXT NOT NULL,
  salt TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);

CREATE TABLE arrival_tokens (
  token_hash TEXT PRIMARY KEY,
  id BIGINT GENERATED BY DEFAULT AS IDENTITY UNIQUE NOT NULL,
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
CREATE INDEX idx_arrival_case ON arrival_tokens(case_id);
CREATE INDEX idx_arrival_expires ON arrival_tokens(expires_at);

CREATE TABLE case_chains (
  case_id TEXT PRIMARY KEY REFERENCES cases(id) ON DELETE CASCADE,
  head TEXT NOT NULL,
  count INTEGER NOT NULL,
  updated_at TEXT NOT NULL,
  sealed_at TEXT,
  backfilled INTEGER NOT NULL DEFAULT 0
);
```

## 附录 C：CodeArts 任务-提交映射模板

```text
任务ID | 日期 | 需求描述 | 生成/修改文件 | 人工修改摘要 | 测试命令/结果 | commit
T-001  | 11-19 | 生成 PG DDL | migrations/001_init.sql | 补 identity、索引 | 空库初始化通过 | a1b2c3d
T-002  | 11-21 | 迁移脚本 | tools/migrate_to_pg.py | 补外键顺序、dry-run | 副本迁移通过 | d4e5f6a
T-003  | 11-22 | parity 校验 | tools/verify_parity.py | 补链头校验 | 12 表一致 | 7g8h9i
```

## 附录 D：关联文档

- `docs/比赛方案/方案二_赛题1_CodeArts.md`
- `docs/比赛方案/方案二_赛题1_CodeArts_实施设计.md`
- `docs/比赛方案/方案二_赛题1_CodeArts_实施记录.md`
- `docs/比赛方案/赛题2_AgentArts_执行方案.md`
- `deploy/huawei/README.md`
- `deploy/huawei/nginx.conf`
- `deploy/huawei/police-web.service`