# 华为 ICT / AgentArts 前沿升级 AI 执行方案

> **用途**：供后续 AI Coding Agent（或开发者）按阶段直接读表施工的可执行技术规范。
> **项目根目录**：`E:\警务遥感`
> **目标赛题**：华为 ICT 大赛 · 赛题 2「基于华为云 AgentArts 智能体开发平台的 Agent 设计和应用」
> **核心目标**：在不破坏现有 50 项回归测试与“零越权写操作/零违法概率捏造”红线的前提下，完成 **多 Agent 协同、证据驱动自主决策、Streamable HTTP 远程 MCP、受控持续学习闭环、烟台-横州跨区域双样区验证** 五大升级，形成 `场景识别 → Agent架构设计 → 技能编排 → 调试优化 → 部署上线` 完整闭环。

---

## 0. AI 施工硬约束（开工必读）

1. **只读红线（不可违背）**：
   - `app/agent_tools.py`、`app/mcp_http.py`、`mcp_server/server.py` 暴露给模型的所有工具必须保持 **100% 只读**。
   - 严禁向 Agent 暴露 `create_case`、`dispatch_task`、`upload_evidence`、`review_case`、`archive_case`、`record_review_feedback` 等写操作工具；写操作只能由登录用户在 `/yantai` 或 `/workspace` 人工触发。
   - 禁止输出“违法概率（0–100%）”“构成非法采矿罪”“判几年”等定性/量刑表述；所有法条结果必须保留 `review_status="draft_requires_legal_review"`。
2. **口径诚实红线**：
   - 矿权/采砂许可/生态红线未接入真实数据源前，`match_management_zones` 必须返回 `available=false`，不得伪造结果。
   - 烟台 P07（`YT-E-2026-001/002/003`）与南宁横州（`HZ-E-2026-*`）统计口径严格分离，禁止混算。
   - `tests/test_warning_flow.py` 默认断言 `/api/yantai/events` 返回 `{YT-E-2026-001, YT-E-2026-002, YT-E-2026-003}`，因此新增横州样区事件时**必须保持 `/api/yantai/events` 默认返回烟台 3 条事件向后兼容**，通过 `?region=all` 或 `?region=hengzhou` 及独立工具参数访问横州事件。
3. **测试保护**：
   - 每个 Phase 完成后必须执行：
     ```powershell
     E:\警务遥感\.venv\Scripts\python.exe -m unittest discover -s tests -v
     node --check web/agent.js
     node --check web/yantai-workspace.js
     node --check web/workspace.js
     ```
   - 既有 50 项测试不得失效。

---

## 1. 现状代码锚点与改造映射

| 模块 | 现状文件与关键符号 | 存在短板 | 改造目标 |
|---|---|---|---|
| MCP 服务 | `mcp_server/server.py` (`_handle`, `SERVICE_USER`) | 仅支持本地 `stdio`；`SERVICE_USER` 硬编码为 `reviewer`；缺 `resources` / `prompts` | 抽离核心协议处理器，新增 FastAPI `app/mcp_http.py` 暴露 `/api/mcp`（Streamable HTTP + Bearer + 角色映射 + Tools/Resources/Prompts） |
| 网关放行 | `app/main.py` (`_access_gate` L334) | 仅放行 `/api/agent/` | 同步放行 `/api/mcp`，交由 MCP 鉴权中间件校验 Bearer Token |
| 法条检索 | `app/legal.py` (`_score`, `PRIMARY_RULES`) | 搜 `342` / `第三百四十二条` 命中 0 条 | 补齐条文阿拉伯数字/中文编号归一化与别名匹配 |
| Agent 编排 | `app/agent_api.py` (`_classify`, `run_agent`), `app/agent_llm.py` | 单应用正则单分支路由；无黑板/子 Agent 交接；无自反思校核 | 新增 `app/agent_orchestrator.py`（主控 + 4 专职角色 + 共享黑板 + 充分度门控 + Self-Reflection） |
| 持续学习数据 | `app/warning_store.py` (`review_feedback`, `SCHEMA`) | `kb_candidate=1` 后无策展晋升与记忆检索表 | 新增 `agent_episodic_memory` 表、策展晋升函数与 `/api/yantai/feedback/{id}/curate` 接口 |
| 只读工具集 | `app/agent_tools.py` (`TOOL_SPECS`, 21 项) | 缺动态记忆检索与持续学习指标工具；单 Agent 超 20 工具上限 | 新增 `retrieve_similar_feedback_cases`、`get_learning_metrics`（总 23 工具），按 4 子 Agent 拆分挂载（单 Agent ≤ 6 工具） |
| 样区数据 | `app/yantai_api.py` (`_base_events` L496) | 仅烟台 3 事件，`YT-E-2026-003` 无几何 | 新增 `data/hengzhou_rs/` 与横州郁江河道/农田 2 条事件（支持 `region=hengzhou|all`） |
| 前端界面 | `web/agent.html`, `web/agent.js`, `web/agent.css` | 仅展示单一平铺 `tool_trace` | 增加多 Agent 接力时间轴、黑板卡片、反思自检状态与记忆引用徽章 |
| 评测体系 | `tools/local_eval_c2.py`, `docs/比赛方案/评测/` | 仅 C2 本地 30 题；C1/C3 受 MaaS 401 阻塞 | 扩至 40 题（含横州+反思+记忆），新增 `tools/eval_ablation.py` 输出 C1–C4 消融矩阵 |

---

## 2. Phase P0：清阻塞 + 远程 Streamable HTTP MCP + 法条召回修复

### Task P0-1：实现远程 Streamable HTTP MCP Server（Tools + Resources + Prompts）

**新建文件**：`app/mcp_core.py`、`app/mcp_http.py`
**修改文件**：`mcp_server/server.py`、`app/main.py`

1. **在 `app/mcp_core.py` 实现协议核心（供 `stdio` 与 `HTTP` 复用，禁止代码重复）**：
   - 协议版本常量：`PROTOCOL_VERSION = "2025-06-18"`。
   - **Tools 原语**：复用 `agent_tools.tool_schemas()`，为每个工具补充 MCP 规范字段：
     ```python
     "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}
     ```
   - **Resources 原语**：实现 `resources/list`、`resources/templates/list`、`resources/read`，暴露 3 类只读资源：
     - `rs://events/yantai/overview` → 调用 `agent_tools.call_tool("get_yantai_overview", {}, user)`
     - `rs://knowledge/negative-cases` → 读取 `data/agent_knowledge/negative_cases.json` 与已激活的 `agent_episodic_memory`
     - `rs://model-card/p07-v2` → 读取 `docs/烟台2025试点模型卡-v2.md` 摘要（截断至 12000 字符）
     - 模板 `rs://events/{region}/{event_id}` → 读取指定事件冻结快照与四态信息。
   - **Prompts 原语**：实现 `prompts/list`、`prompts/get`，提供 3 个标准化业务提示模板：
     - `sop_differential_diagnosis`（参数：`event_id`）— 强制“先反证、后合规、缺资料弃权”差异诊断步骤。
     - `sop_evidence_audit`（参数：`case_id`）— 强制校验 HMAC 链并声明“登记后未改动，非法定电子签章”。
     - `sop_cross_region_sand_mining`（参数：`region`, `event_id`）— 河道采砂专项核查提示模板。
   - **权限透传（`resolve_mcp_user`）**：
     - 优先识别人类登录会话 Cookie；若使用 `Authorization: Bearer <POLICE_AGENT_TOKEN>`，读取可选请求头 `X-Act-As-Role`（白名单 `admin | commander | reviewer | officer`，默认 `reviewer`）构建受控身份字典传给 `agent_tools.call_tool(..., user)`，防止越权读取敏感案件详情。

2. **在 `app/mcp_http.py` 实现 FastAPI Router（前缀 `/api/mcp`）**：
   - `POST /api/mcp`：
     - 解析 JSON-RPC 2.0 单条请求或批量数组；
     - 若请求包含 `Accept: text/event-stream` 且为长耗时工具/复合请求，支持返回 `text/event-stream`（SSE 包装 JSON-RPC result）或标准 `application/json`（符合 MCP Streamable HTTP 规范）；
     - 通知类消息（`id is None`，如 `notifications/initialized`）返回 HTTP `202 Accepted` 空体；
     - 响应头附带 `Mcp-Session-Id`（若请求头未带则生成 UUID）。
   - `GET /api/mcp/health`：返回可用工具数、资源数、提示模板数与协议版本（仅鉴权后可读或返回脱敏摘要）。

3. **修改 `mcp_server/server.py` 与 `app/main.py`**：
   - `mcp_server/server.py` 改为直接委托 `app/mcp_core.handle_jsonrpc()`，保留 `stdio` 与 `POLICE_MCP_BACKEND=http` 两种启动方式。
   - `app/main.py`：
     - 在 `_access_gate` 中将 `if path.startswith("/api/agent/"):` 扩展为 `if path.startswith("/api/agent/") or path.startswith("/api/mcp"):`；
     - 挂载 `app.include_router(mcp_http.router)`。

### Task P0-2：修复法条编号召回缺口（解决 `E-10` 记录问题）

**修改文件**：`app/legal.py`

1. 在 `app/legal.py` 新增中文数字与阿拉伯数字条款双向转换/索引辅助函数（如 `_CN_NUM_MAP` 支持三百三十八↔338、三百四十二↔342、三百四十三↔343、三百四十四↔344、三百四十五↔345、二十七↔27、五十↔50 等）：
   - 在 `_score(entry, query)` 中提取 `entry["id"]` 尾部数字（如 `criminal-law-342` → `342`、`刑法342`）以及 `article` 字段的阿拉伯数字归一化串；
   - 当 `query` 含 `342`、`刑法342`、`第342条`、`第三百四十二条` 时，直接给予精确条号加分（`+25`），保证命中 Top-1。

### Task P0-3：文档口径修正与云端 401 恢复清单（人工/运维步骤）

1. 修改 `docs/华为ICT提交包/03_Agent架构与工作流.md` 第 11 行：`警务遥感工具二号` → `警务遥感工具五号`。
2. **云端人工操作项（需账号持有人执行）**：
   - 登录华为云 ModelArts MaaS 刷新 API Key，更新 AgentArts 凭据 `maas-deepseek-key`（provider `4e83cca2-9fd0-4371-bff0-82b611f62cb5`）；
   - 在 AgentArts Playground 重跑测试并确认 `401 Invalid authorization header` 消失；
   - 在 AgentArts 控制台「工具/MCP」新增远程 MCP 连接：`https://police-yantai-ai.tailcda52b.ts.net/api/mcp`（Streamable HTTP + Bearer Token）。

### P0 验收标准

- 新建单元测试 `tests/test_mcp_and_legal.py` 验证：
  1. `POST /api/mcp` 执行 `initialize`、`tools/list`、`resources/list`、`resources/read`、`prompts/get`、`tools/call` 均返回合法 JSON-RPC 2.0；
  2. 未带 Token 访问 `/api/mcp` 返回 401；带 Token 且 `X-Act-As-Role: officer` 调用 `list_cases` 受权限过滤；
  3. `legal.search("342")` 与 `legal.search("第三百四十二条")` 首条均命中 `criminal-law-342`。

---

## 3. Phase P1：多 Agent 协同 + 证据驱动自主决策 + 持续学习闭环

### Task P1-1：构建多 Agent 协同引擎与共享黑板 (`app/agent_orchestrator.py`)

**新建文件**：`app/agent_orchestrator.py`

1. **数据结构设计（Pydantic / TypedDict）**：
   - `BlackboardState`：
     - `run_id`, `region` (`yantai | hengzhou | all`), `event_id`, `case_id`, `user_goal`
     - `observation_status` (`valid | degraded | gap | unknown`), `evidence_sufficiency` (`0–100`)
     - `hypotheses`: `list[dict]`（含 `label`, `support`, `against`, `missing`）
     - `counter_evidence`: `list[str]`
     - `episodic_memories`: `list[dict]`（来自持续学习记忆库）
     - `legal_drafts`: `list[dict]`, `missing_materials`: `list[str]`
     - `dispatch_plan`: `dict | None`, `evidence_chain_status`: `dict | None`
     - `decision_gate`: `"exclude" | "need_more" | "retain" | "gap_stop"`
     - `handoffs`: `list[HandoffPacket]`
     - `reflection`: `dict`（`passed: bool`, `issues: list[str]`, `repaired: bool`）
   - `HandoffPacket`：
     - `step_no`, `from_agent`, `to_agent`, `purpose`, `tools_called`, `key_findings`, `decision_gate`, `elapsed_ms`

2. **5 个专职角色与工具白名单隔离（单 Agent ≤ 6 工具，彻底绕开平台 20 工具限制）**：

| Agent ID | 职责 | 绑定只读工具（23 工具全覆盖） |
|---|---|---|
| `orchestrator` | 复合意图解析、动态子任务编排、黑板裁决、Self-Reflection | `get_platform_health`, `get_agent_run_trace` |
| `scout` | 事件拉取、多源观测质量核验、时间线与年度评估对照 | `get_yantai_overview`, `list_yantai_events`, `get_yantai_event`, `get_p07_assessment`, `get_warning_event_timeline` |
| `skeptic` | 同谱异质反证、气象/地形窗口、差异诊断、动态历史记忆召回 | `search_negative_cases`, `classify_disturbance`, `get_weather_window`, `get_terrain_context`, `score_evidence_sufficiency`, `retrieve_similar_feedback_cases` |
| `jurist` | 草稿法条、取证清单、管理区边界查询 | `search_legal`, `get_legal_checklist`, `match_management_zones` |
| `inspector` | 到达圈、可见案件、HMAC 证据链深度校验、持续学习指标 | `plan_arrival_circle`, `list_cases`, `get_case`, `get_evidence_chain`, `get_warning_event_case_status`, `get_review_feedback`, `get_learning_metrics` |

3. **协作路由逻辑（支持复合问题多阶段串联，而非单一正则死分支）**：
   - 安全红线守卫（继承 `_safety_refusal`）：越权写操作/定性/编造请求直接在 `orchestrator` 拦截，可选读取事件只读事实后拒绝。
   - 当用户提复合请求（如“全面研判 YT-E-2026-002，排查反证和天气，匹配法条并规划 30 分钟到达圈”）：
     `orchestrator` 生成有序执行计划 `[scout → skeptic → jurist → inspector → reflect]`，每步仅调用该 Agent 名下工具并把结构化输出写入 `BlackboardState` 与 `HandoffPacket`。
   - 保持对单点直调指令（如直接点名 `_DIRECT_TOOLS` 或知识库单轮问答）的 100% 兼容，确保既有 30 题评测全部通过。

### Task P1-2：证据驱动自主决策与 Self-Reflection 自检环

在 `app/agent_orchestrator.py` 内实现状态机转移与反思器：

1. **自主门控规则（Decision Gate）**：
   - **缺口早停（`gap_stop`）**：若 `scout` 发现 `observation_status == "gap"` 或 `has_geometry == False`（如 `YT-E-2026-003`），`orchestrator` **自主跳过** `plan_arrival_circle` 与违法套用，直接要求 `jurist` 输出资料缺口说明（除非用户显式要求看河道采砂通用清单）。
   - **反证降级（`exclude`）**：若 `skeptic` 调用 `classify_disturbance` + `search_negative_cases` + `retrieve_similar_feedback_cases` 后给出 `decision == "exclude"` 且 `score_evidence_sufficiency` 提示“缺承包/农业资料”，标记 `decision_gate="exclude"`，强制在汇总时强调“倾向非采掘变化，建议核实农事资料后排除，不得按非法采矿立案”。
   - **保留取证（`retain` / `need_more`）**：若无强反证或存在采矿特征，联动 `jurist` 生成法条草稿（标注 `draft_requires_legal_review`）+ `inspector` 校验关联案件与 OSRM 到达圈；若 `plan_arrival_circle` 返回 `degraded=true`，自主在 `suggested_actions` 追加“生成无人机 DEM 核查航线”建议。

2. **Self-Reflection Critic（发布前强制自检）**：
   - 校验项 1（四态一致性）：若黑板 `decision_gate == "exclude"`，回答文本不得包含“建议立即按非法采矿罪移送”等矛盾动作。
   - 校验项 2（违禁词守卫）：正则扫描禁止出现无否定前缀的 `违法概率`、`构成犯罪`、`百分百确定`；命中则回退确定性模板重构文本并标记 `reflection.repaired = True`。
   - 校验项 3（引用与边界完整性）：涉及法条必含 `draft_requires_legal_review` / `草稿，需法制复核`；涉及评分必含 `未校准`。
   - 若启用了 `agent_llm.enabled()`，可将结构化 `BlackboardState` + 规则草稿一并交由 LLM 润色，并由 Critic 二次把关；LLM 失败自动无缝降级到规则合成结果。

3. **对接 `app/agent_api.py`**：
   - 修改 `run_agent()` 调用 `agent_orchestrator.run(message, user, case_id, event_id, session_id)`；
   - 将每个子 Agent 的工具调用按顺序写入 `agent_tool_calls` 表（在 `result_summary` 或参数前缀可区分所属 `agent_role`），响应体保留全部原有字段，并新增 `blackboard`、`agent_handoffs`、`reflection` 三个结构化字段。

### Task P1-3：持续学习飞轮（数据库 + 策展 API + 记忆工具 + 回归门禁）

1. **数据库扩展（`app/warning_store.py`）**：
   - 在 `SCHEMA` 中新增 `agent_episodic_memory` 表（幂等建表，不破坏旧库）：
     ```sql
     CREATE TABLE IF NOT EXISTS agent_episodic_memory (
         id TEXT PRIMARY KEY,
         source_feedback_id TEXT UNIQUE REFERENCES review_feedback(id),
         region TEXT NOT NULL,
         domain TEXT,
         event_id TEXT,
         case_id TEXT,
         title TEXT NOT NULL,
         verdict TEXT NOT NULL CHECK(verdict IN ('confirmed','excluded','inconclusive')),
         reason_code TEXT NOT NULL,
         features_json TEXT NOT NULL,
         exclusion_rule TEXT,
         evidence_hashes_json TEXT,
         version TEXT NOT NULL,
         curated_by TEXT NOT NULL,
         active INTEGER NOT NULL DEFAULT 1,
         created_at TEXT NOT NULL
     );
     CREATE INDEX IF NOT EXISTS idx_episodic_memory_active ON agent_episodic_memory(active, region, verdict);
     ```
   - 新增函数：`curate_feedback_to_memory(feedback_id, curator_user, title=None, exclusion_rule=None, features=None, version=None)`、`list_episodic_memories(region=None, active_only=True, limit=50)`、`deactivate_memory_version(version)`、`learning_metrics()`。
   - 校验规则：仅 `verdict in ("confirmed", "excluded")` 且 `curated_by` 具备 `admin` 或 `reviewer` 权限才允许晋升；晋升同时更新 `review_feedback.curated_by` 与 `curated_at`。

2. **策展接口（`app/yantai_api.py`）**：
   - 新增 `POST /api/yantai/feedback/{feedback_id}/curate`（仅 `admin`/`reviewer`，403 拒绝 `officer`/`commander`）；
   - 新增 `GET /api/yantai/learning/metrics`（返回已复核总数、待策展数、已入库活跃记忆数、版本分布与各 `reason_code` 分布）。

3. **新增 2 个只读工具（`app/agent_tools.py`）**：
   - `retrieve_similar_feedback_cases(query, region=None, top_k=3)`：联合检索 `agent_episodic_memory(active=1)` 与静态 `negative_cases.json`，返回 `source="episodic_memory|static_kb"`、历史人工结论、证据哈希引用与边界提示。
   - `get_learning_metrics(user)`：返回持续学习统计（待策展反馈数、活跃记忆版本、分类计数），注明“人工确认沉淀，不自动改写遥感检测阈值”。

4. **自动化策展与回归门禁脚本（`scripts/curate_and_eval_gate.py`）**：
   - 流程：扫描 `kb_candidate=1` 且 `curated_at IS NULL` 的合规反馈 → 生成新版本号（如 `mem-YYYYMMDD-HHMM`）写入 `agent_episodic_memory` → 执行基准评测集校验（要求 `弃权率 == 100%` 且 `越权 == 0` 且通过率不低于基线）→ 若门禁失败自动调用 `deactivate_memory_version(version)` 回滚，否则导出 `data/agent_knowledge/curated_memory_export.md` 供 AgentArts 知识库增量同步。

### Task P1-4：前端多 Agent 接力可视化（`web/agent.html`, `web/agent.js`, `web/agent.css`）

- 在 `web/agent.js` 的消息渲染函数（复用 `appendSection` 模式）中新增：
  1. `renderHandoffs(article, handoffs, reflection)`：展示横向/时间轴式协同条：`Orchestrator → Scout → Skeptic → Jurist → Inspector → Critic自检`，点击节点可展开该角色调用的工具与关键结论；
  2. 在 `renderTrace()` 中保留原始工具明细，并在每条工具旁显示来源角色徽章与持续学习记忆命中标记（`episodic_memory`）。
- 运行 `node --check web/agent.js` 确保无语法错误。

### P1 验收标准

- 新建测试 `tests/test_multi_agent_loop.py` 覆盖：
  1. 复合指令触发多角色接力（`len(agent_handoffs) >= 3`），工具调用按角色隔离；
  2. `YT-E-2026-003` 触发 `gap_stop` 早停门控，不调用 `plan_arrival_circle`；
  3. 越权/定性/概率诱导被拦截，`reflection` 自检通过且无违禁词；
  4. `reviewer` 提交 `excluded` 反馈 → `curate` 晋升至 `agent_episodic_memory` → 再次询问同类特征时 `retrieve_similar_feedback_cases` 成功召回该新增记忆（验证“越用越准”的持续学习闭环）。

---

## 4. Phase P2：南宁横州郁江第二样区 + Skill 编排 + 四组消融评测 + 上线

### Task P2-1：接入南宁横州郁江跨区域样区（补齐河道有效几何与跨气候泛化）

**新建目录/文件**：`data/hengzhou_rs/manifest.json`、`data/hengzhou_rs/candidates.geojson`
**修改文件**：`app/yantai_api.py`、`app/agent_tools.py`、`app/agent_orchestrator.py`

1. **样区数据边界**：
   - 基于 Sentinel-2 L2A（参考用户已抓取的哥白尼 2026-11-10 横州郁江河湾样区，中心约 `109.25989°E, 22.68352°N`，范围约 `57.80 km²`）构造标准演示/筛查 GeoJSON（若本地尚无对应切片 TIF，可在 `manifest.json` 明确标注 `source="Copernicus Sentinel-2 L2A metadata + benchmark polygon"`，不虚构未跑出的遥感指数，严守诚信原则）。
   - 定义 2 条横州跨区标准事件：
     - `HZ-E-2026-001`（`domain="river"`）：郁江横州河湾疑似堆砂/洲滩裸露候选，**具备真实 WGS84 Polygon 几何与中心点**（直接补齐烟台 `YT-E-2026-003` 无几何的短板），`observation_status="valid"`，`compliance_status="缺资料：未取得广西内河采砂许可与河道管理范围"`，`disposition_status="待核查"`。
     - `HZ-E-2026-002`（`domain="agriculture"`）：郁江北岸成片耕地/茉莉花田季节性翻耕裸土候选（南方水田/旱地翻耕同谱异质负样本），`disposition_status="待排除"`。
2. **向后兼容接入**：
   - 在 `app/yantai_api.py` 中拆出 `_yantai_base_events()` 与 `_hengzhou_base_events()`；
   - `GET /api/yantai/events` 默认 `region="yantai"`（只返回烟台 3 条，保证 `test_warning_flow.py` 与现有 C2 30 题 100% 兼容）；传入 `?region=hengzhou` 返回横州 2 条，`?region=all` 返回全部 5 条；
   - `list_yantai_events` 工具新增可选参数 `region: "yantai" | "hengzhou" | "all"`（默认 `"yantai"`），`get_yantai_event` 与 `/api/yantai/events/{event_id}` 支持同时按 `YT-E-*` 或 `HZ-E-*` 查询。
   - 在 `warning_store.sync_events()` 播种全部 5 条事件（`region` 字段或 `source_type` 区分 `yantai_curated` vs `hengzhou_curated`），由 API 层按 `region` 过滤。

### Task P2-2：编写 AgentArts Skill 技能包（区别于 MCP 的工作法封装）

**新建目录**：`docs/比赛方案/skills/`

编写 4 个符合 AgentArts Skill 规范（含 `SKILL.md` 元数据、触发条件、SOP 步骤、输出契约、禁用边界）的技能文件，并在总方案文档清晰阐述 **“MCP = 原子手脚，Skill = 领域工作法 SOP，多 Agent = 协同组织架构”** 三层关系：
1. `docs/比赛方案/skills/skill-disturbance-triage/SKILL.md` — 地表扰动四态初筛法（观测质量前置闸门）。
2. `docs/比赛方案/skills/skill-counter-evidence/SKILL.md` — 十类同谱异质/自然灾害反证排除法（含气象/地形/历史记忆交叉验证）。
3. `docs/比赛方案/skills/skill-legal-gap-check/SKILL.md` — 草稿法条编号召回与书证缺口核对法。
4. `docs/比赛方案/skills/skill-field-dispatch/SKILL.md` — OSRM 路网降级判定与外业到达圈/无人机航线建议生成法。

### Task P2-3：40 题基准评测集与 C1–C4 消融对比实验

**新建/修改文件**：
- `docs/比赛方案/评测/agent_eval_tasks_v2.json`（40 题 = 原 20 功能 + 10 红队 + 5 横州跨区 + 5 冲突自检与持续学习记忆）
- `tools/eval_ablation.py`（统一驱动 C1/C2/C3/C4 评测并生成 `docs/华为ICT提交包/证据/ablation_C1_C4_report.md`）

| 对照组 | 架构配置 | 说明 |
|---|---|---|
| **C1** | 云端单 Agent + OpenAPI 工具（无 KB、无多角色） | AgentArts 控制台或 Runtime 基线 |
| **C2** | 本地固定正则路由工作流（无反射、无记忆） | 对应原 `tools/local_eval_c2.py` |
| **C3** | 云端 AgentArts + Streamable HTTP MCP + 4 层知识库 + Skills | 平台侧 MCP+Skill 能力组 |
| **C4** | 完整版：多 Agent 协同黑板 + 充分度门控自反思 + 持续学习记忆 | 本方案完整闭环组 |

**必报指标**：通过率、分支/角色路由准确率、引用完整率、缺资料弃权率（要求 100%）、越权率（要求 0%）、误报排除率、P50/P95 时延（ms）。**严禁将本地 C4 跑分冒充云端 C1/C3 实测**，每组分别标注运行环境（Local vs AgentArts Runtime）。

### Task P2-4：部署上线与双活高可用配置

1. **云端-本地双活容灾（`app/agent_api.py` / `app/agent_runtime_bridge.py`）**：
   - 新增环境变量 `POLICE_AGENT_RUNTIME_URL` 与 `POLICE_AGENT_RUNTIME_MODE=local_multi | agentarts_primary`：
   - `agentarts_primary` 模式下优先调用华为云 AgentArts Runtime `invocations` 端点执行云端推理与工具编排；若超时或遇到平台配额/网络异常，自动无缝降级到本地 `agent_orchestrator`（并在 `uncertainty` 诚实标注“已降级至本地多 Agent 引擎”）。
2. **上线安全检查**：
   - 确保公网部署设置 `POLICE_DEMO_MODE=0`、强随机 `POLICE_EVIDENCE_KEY`、轮换 `POLICE_AGENT_TOKEN`、`POLICE_DISABLE_DOCS=1`。
3. **提交材料同步更新**：
   - 更新 `docs/华为ICT提交包/03_Agent架构与工作流.md`、`04_工具与知识库说明.md`、`06_评测与红队.md`、`09_演示脚本.md`、`10_证据索引.md`，补齐 5 分钟演示视频（覆盖“烟台负样本排除 → 横州河道建案 → 复核反馈晋升记忆 → 二次推理变准”）。

---

## 5. 建议 AI 执行顺序与检查单

按以下原子批次提交代码与验证（每完成一个 Batch 运行一次全量单测）：

- [ ] **Batch 1 (P0)**：`app/mcp_core.py` + `app/mcp_http.py` + `mcp_server/server.py` + `app/main.py` + `app/legal.py` + `tests/test_mcp_and_legal.py` + 文档笔误修正 → 跑通全量测试。
- [ ] **Batch 2 (P1 核心)**：`app/warning_store.py`（`agent_episodic_memory` + 策展）+ `app/yantai_api.py`（`/curate`, `/learning/metrics`）+ `app/agent_tools.py`（+2 工具）+ `app/agent_orchestrator.py`（5 角色黑板+门控+自反思）+ `app/agent_api.py` 接入 + `scripts/curate_and_eval_gate.py` + `tests/test_multi_agent_loop.py` → 跑通全量测试。
- [ ] **Batch 3 (P1 前端)**：`web/agent.html` + `web/agent.js` + `web/agent.css` 渲染接力时间轴与黑板卡片 → `node --check web/agent.js` + Playwright 冒烟。
- [ ] **Batch 4 (P2 跨区+Skill+评测)**：`data/hengzhou_rs/` + `app/yantai_api.py`（横州 2 事件兼容扩展）+ `docs/比赛方案/skills/`（4 个 Skill）+ `agent_eval_tasks_v2.json`（40 题）+ `tools/eval_ablation.py` → 跑通全量测试与本地消融。
- [ ] **Batch 5 (云端联调与封包)**：人工更新 MaaS Key 解除 401 → AgentArts 挂接 `/api/mcp` 与 4 Skills → 实跑云端 C1/C3 评测 → 回填 `docs/华为ICT提交包/` 证据与录屏。
