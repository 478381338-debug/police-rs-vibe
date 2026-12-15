# 03 Agent 架构与工作流

## 生产配置与业务分工

**33 个只读工具与 8 份知识库云端全量同步（2026-12-14）**：2026-12-14 已在 AgentArts 控制台完成 `police-rs-readonly` **33/33 工具**（含 `trace_material_correction_impact`、`check_knowledge_version_applicability`、`get_region_pack_info`）与 `生态警务知识库` **8/8 文档**同步解析（`SUCCESS`），并发布 `v20261214230915`（`1797260975081`）；2026-12-10 的 28 工具/6 文件 `v20261210200606` 留档与 12 月 7 日 57 题历史评测快照保持原样不重写。

生产配置使用 `agentarts_primary` 与显式回退策略。12 月 9 日数据库有云端成功记录，12 月 10 日也有成功的本地工作流记录。现场展示每次答复的实际执行环境。 [生产版本核对](证据/生产部署核对_20261210.md)

## 总体架构

```
┌─────────────────────────────────────────────────────────────────────────┐
│                    华为云 AgentArts（当前试点运行）                      │
│  智能体应用 mining-watch-orchestrator（v20261214230915 / Runtime v2）       │
│  ├─ 模型：DeepSeek-V4.1-Flash / gw-651130af（IAM CSMS 已通）            │
│  ├─ 知识库：生态警务知识库（控制台与本地已同步 8/8 文件 SUCCESS）       │
│  ├─ 远程 MCP：police-rs-readonly（控制台、公网与本地已同步 33/33 工具） │
│  └─ 工作流：mining-watch-workflow-roles（16 节点 + 反证门控，33.71s 通）│
│            review-correction-iso-v1（含 HTTP 节点防传参丢值绕过方案）   │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │ Streamable HTTP MCP (/api/mcp) + Bearer Token
┌───────────────────────────────▼─────────────────────────────────────────┐
│             烟台警务遥感平台（现网 ECS+SQLite+Funnel / 云化扩展模板）    │
│  FastAPI（17 个业务路由 · 16 并发 207.58 req/s · 429 熔断隔离）          │
│  ├─ /api/mcp        Streamable HTTP MCP（33 只读工具、4 资源、2 模板、5 Prompt）│
│  ├─ /api/agent      多 Agent 黑板编排、工具调用、运行轨迹               │
│  ├─ /api/yantai     预警事件、研判、班次补查、20m 逐格更正(/review)、查漏│
│  ├─ /api/river      跨河段水色异常联合会商（7 类假设）                  │
│  ├─ /api/cases      案件、任务、证据、复核、HMAC+SM3+SM2 双链存证       │
│  ├─ /api/mobile·arrival·drone·legal·aircase 外业预检/到达圈/航线/法条   │
│  ├─ RBAC：admin / commander / officer / reviewer                        │
│  └─ 规模化云化模板（deploy/huawei/）：Nginx TLS + RDS PG15 + DCS Redis 6 + OBS + LTS│
└───────────────────────────────▲─────────────────────────────────────────┘
                                │ 4 槽位原子发布 + SHA-256 清单 + 零中断回滚
┌───────────────────────────────┴─────────────────────────────────────────┐
│               后端多源遥感警情识别引擎（mining_watch/）                  │
│  ├─ L1–L8 不可变数据槽位：S2 光学 / DW 9 类 / AlphaEarth 64 维 / S1 SAR │
│  │  短基线 InSAR / DEM 坡度 TPI / Landsat 历史夜光 / 高分目视 / 许可占位│
│  ├─ S1–S9 情景路由与三大物理引擎：                                       │
│  │  · 采矿扩边：K=2 双频谐波基线 + CUSUM + 15d/90d 滑动确认 + 8 连通域  │
│  │  · 老坑复采：零泄漏复采区 + 存量老坑 5 维活动度 + 三层稳定地点身份   │
│  │  · 河道三目标：S1+S2 水体面积守恒 + A1/A2/B/C 四物理模型             │
│  └─ 质量与建模门禁：传感器环境门控 + 七族证据链(F01–F18/N01–N06) +      │
│     M0/M1/M2 五重样本硬门禁（缺任一条件自动锁 M1，规则分标 is_calibrated=0）│
└─────────────────────────────────────────────────────────────────────────┘
```

## 执行环境与状态

| `execution_env` | 触发 | 对外标识 | 允许的表述 |
|---|---|---|---|
| `agentarts_runtime` | 已发布 Runtime Endpoint 调用成功 | 绿色徽章 `AgentArts Published Runtime` + `run_id` | 可称“云端 Runtime 实测” |
| `agentarts_studio_preview` | 控制台预览调试 | 蓝色徽章 `Studio Preview` | 按预览实际样本范围报告，与发布版 Runtime 分开 |
| `local_multi` | 云端不可用且策略允许受控降级 | 黄色横幅 `已触发本地回退（local_multi）：[原因码]` | 必须说明是本地多智能体，不得冒充云端 |
| `stopped_fail_safe` | 严格模式（评测/比赛实机）下 401/403/超时 | 红色阻断 `已停止（stopped_fail_safe）` | 直接报错停止，不产出“云端成功”结果 |

- 所有接口返回、前端徽章、评测 JSON 强制携带 `execution_env`；`run_id`、`event_key`、`tool_call_id`、`field_path`、`source_version`、`window`、`missingness` 七项审计字段随回答返回。
- 代码默认超时为远端 `40 s` / 外层 `45 s`；生产模板 `deploy/huawei/police-web.env.example` 已针对云端 `Max 66.42 s` 长尾调优为远端 **`85 s`** / 外层 **`90 s`**（Nginx `proxy_read_timeout 300 s`），配合 `/api/agent/chat/stream` SSE 保活消除长尾截断。单次实际耗时从运行日志读取。
- **安全双保险**：前置在发往云端前执行越权写操作检测、RBAC 与敏感信息拦截；后置即使云端正常返回，也必须过敏感字段脱敏、二次禁区核对、缺失字段校验与溯源卡片。云端成功不再早退绕过安全。
- 4 臂消融通过 `consult(..., variant="no_skeptic")` 关闭 Skeptic 与 `gap_stop/need_more` 分支，作为 Arm C；Arm D 为完整工作流。

## 平台侧与本地侧的职责边界

| 能力 | AgentArts | 本地平台 |
|---|---|---|
| 模型推理、会话 | ✅ | 不承担 |
| 知识检索 | ✅ 知识库 | 提供法条 JSON 供本地 `search_legal` 兜底 |
| 工具编排 | ✅ 应用/工作流节点 | 提供 33 个只读工具 API（控制台 `police-rs-readonly` 与公网 `/api/health` 均已对齐 33/33 工具） |
| 事件/案件数据 | ❌ | ✅ 唯一事实源 |
| 权限与审计 | ❌ | ✅ 角色、会话、审计日志 |
| 写操作 | ❌ 智能体不持有 | ✅ 仅案件工作台由有权限人员执行 |
| 证据链 | ❌ | ✅ HMAC 链、哈希、时间戳 |

## 多 Agent 黑板 + 五类职责路由

本地 `/api/agent/chat` 的实际执行结构：

1. `_extract_ids()` 从消息中提取 `CASE-...` 与通用区域前缀事件号（`[A-Z]{2,6}-E-...`，由 `region_pack` 动态映射地区，无需修改业务代码），请求体显式传入的 ID 优先。
2. `_classify()` 按关键词与上下文判定意图：`dispatch`、`compliance`、`evidence`、`discovery`、`overview`。
3. `agent_orchestrator.consult()` 按角色推进：Orchestrator 拆目标 → Scout 取事件事实 → Skeptic 做扰动诊断/反证/证据分 → Jurist 取法条草稿与资料缺口 → Inspector 查案件与到达圈。每步落一张 `HandoffPacket`，工具按角色白名单隔离。
4. 黑板 `BlackboardState` 汇总观测状态、证据完整度、假设、反证、法条草稿、缺失资料、到达圈与 `decision_gate`。
5. 对应处理器生成回答，`_result()` 统一输出引用、不确定性、建议下一步、地图面板和 `context`。
6. 可选调用 `agent_llm.refine()` 做语言改写；模型不可用时保留规则回答。
7. `reflect()` 做合规自检：拦截“违法概率/构成犯罪/百分百确定”，`exclude` 不得出现“立即按非法采矿”，`gap_stop` 不下定性/不派单；命中则回退安全模板并标记 `repaired`。
8. `_record_run()` 把会话写入 `agent_runs`，逐条写入带角色徽章的 `agent_tool_calls`。
9. `_audit()` 追加本地 JSONL 审计；响应附带 `disclaimer`，并新增 `blackboard`、`agent_handoffs`、`reflection` 三个字段。

| 意图 | 对应职责 | 主要工具 | 输出重点 |
|---|---|---|---|
| `discovery` 线索发现 | 找事件、看总览、排优先级 | `get_yantai_event`、`get_yantai_overview`、`list_yantai_events`、`get_p07_assessment` | 事件四态、面积、反证、缺失资料 |
| `compliance` 合规研判 | 对法条、查证据清单 | `get_yantai_event`、`search_legal`、`get_legal_checklist` | 法条草稿状态、构成要件缺口、需补证据 |
| `dispatch` 核查调度 | 到达圈、派谁去、怎么去 | `get_yantai_event`、`get_case`、`plan_arrival_circle` | 半径/时长、路线模式、降级说明 |
| `evidence` 证据审核 | 案件证据链完整性 | `list_cases`、`get_case`、`get_evidence_chain` | 哈希、链校验、缺失项 |
| `overview` 总览 | 平台健康与数据状态 | `get_platform_health`、`get_yantai_overview`、`list_yantai_events` | 服务状态、数据年龄、事件计数 |

> 五种意图是**黑板编排器的任务类型**，由五个角色协同完成；角色不是独立模型实例，而是同一运行时内按工具白名单和 SOP 分段的执行单元，交接包可回放、可审计。

### 角色与工具隔离

| 角色 | 职责 | 工具（白名单） |
|---|---|---|
| Orchestrator | 拆目标、汇总黑板、给门控、班次疑点汇总 | `get_platform_health`、`get_agent_run_trace`、`get_learning_metrics`、`get_review_plan_context` |
| Scout | 取事件事实与总览 | `get_yantai_overview`、`list_yantai_events`、`get_yantai_event`、`get_p07_assessment`、`get_warning_event_timeline` |
| Skeptic | 扰动诊断、反证、证据分、记忆召回 | `search_negative_cases`、`classify_disturbance`、`get_weather_window`、`get_terrain_context`、`score_evidence_sufficiency`、`retrieve_similar_feedback_cases` |
| Jurist | 法条草稿、取证清单、管理范围 | `search_legal`、`get_legal_checklist`、`match_management_zones` |
| Inspector | 案件、证据链、到达圈、反馈 | `plan_arrival_circle`、`list_cases`、`get_case`、`get_evidence_chain`、`get_warning_event_case_status`、`get_review_feedback`、`get_learning_metrics` |

### 决策门控

| 门控 | 触发 | 行为 |
|---|---|---|
| `gap_stop` | 无几何或观测缺口（如 `YT-E-2026-003`） | 跳过法条套用与到达圈，只输出补资料/补影像建议 |
| `exclude` | 强反证（农田清表、自然灾害） | 输出“核实资料后排除，不得按非法采矿立案” |
| `retain` | 采掘迹象成立但资料缺失 | 法条草稿 + 证据链 + 到达圈，转现场核查 |
| `need_more` | 证据不足 | 先补观测/许可/管理范围资料 |

## 远程 MCP 与 Skills

- **MCP = 原子手脚**：`POST /api/mcp`（Streamable HTTP，协议 `2025-06-18`）当前本地暴露 **33 个只读工具**、4 个资源、2 个资源模板、5 个 Prompt；所有工具带 `readOnlyHint=true`。stdio 版 `mcp_server/server.py` 保留兼容。
- **控制台接入与 2026-12-14 同步记录**：12 月 6 日 `v20261206144135`（27 工具/5 文件）、12 月 10 日 `v20261210200606`（`1796904374720`，28 工具/6 文件）与 Runtime `v2` 留档外，**2026-12-14 已完成控制台 `police-rs-readonly` 全部 33/33 工具勾选、补齐 `07_AgentArts知识强化训练包_v1_20261213.md` 与 `07_影像更正与复核规则_v1.md`（8/8 全部 `SUCCESS`）、清理占位推荐问题并发布 `v20261214230915`（`1797260975081`）**；同日完成 7 项新版云端预览验证（`14.30–64.09 s` 全部 `200`）与 OpsTrace（7 天 `290` 条）抓包取证。针对更正工作流 `review-correction-iso-v1` 控制台 MCP 节点运行时丢参数的平台缺陷，已验证工作流工具栏原生支持 `HTTP请求` 节点，并以 `deploy/agentarts/workflow_nodes_http_fallback.json` 直调 `/api/mcp/review` 作为绕过基线。
- **控制台角色工作流（2026-12-06 复测）**：`mining-watch-workflow-roles`（`v-roles-2-gate`，16 节点/15 边，四角色 + 反证门控条件分支）于 `2026-12-06 15:01` 试运行 **33.71 s 成功**。模型无关工具接力 `mining-watch-tool-relay`（`v-relay-2`，5 工具 10.32 s）保留作对照。
- **Skill = 领域工作法**：`docs/比赛方案/skills/` 下 6 个 SKILL.md（变化检测、扰动判读、反证排除、法条缺口、现场派单、班次补查规划），规定 SOP、输出契约与禁用边界。
- **多 Agent = 协同组织**：本地 `app/agent_orchestrator.py` 是可复现实现；云端 AgentArts 通过远程 MCP 调用同一套工具，二者结果可在消融评测中对比。
- **双活与状态机**：`POLICE_AGENT_RUNTIME_MODE=agentarts_primary` 且配置 `POLICE_AGENT_RUNTIME_URL` 时优先调云端；失败后按 `POLICE_AGENT_RUNTIME_POLICY` 二选一：`demo_with_visible_fallback` 显式回退并在回答顶部与前端黄色横幅标注 `local_multi` + 原因码；`strict_cloud_only` 直接返回红色 `stopped_fail_safe`，不混入本地结果。响应同时携带 `execution_env`、`runtime_mode`、`runtime_policy`、`timings.remote_latency_ms/total_latency_ms`、`audit` 与 `provenance`。

## 回答契约

每次回答固定包含：

- **结论**：只写工具返回的事实，不补脑。
- **依据**：工具名 + 关键字段，引用事件/案件/法条 ID。
- **不确定性**：缺资料、工具失败、观测缺口、规则未校准必须明说。
- **建议下一步**：补资料、现场核查、高分复核、移交部门等。
- **四态**：观测质量 / 活动判断 / 合规判断 / 处置状态，不合并成“正常/异常”。
- **免责声明**：`智能体只提供辅助研判和办理建议，建案、派单、上传证据和复核等写操作必须在案件工作台由有权限人员执行。`

## 工具白名单

- 智能体可调用的 **33 个只读工具**（控制台 2026-12-14 已全量绑定 33/33；2026-12-10 留档为 28 个）全部是 `GET`/只读查询语义，无 `create_case`、`dispatch_task`、`upload_evidence`、`review_case`。
- MCP 层为每个工具补 `annotations: {readOnlyHint: true, destructiveHint: false, idempotentHint: true}`；`tools/list` 可被第三方直接校验。
- 工具层再做一次权限校验：`get_case`、`list_cases`、`get_evidence_chain`、`get_review_feedback`、`get_warning_event_timeline`、`get_warning_event_case_status`、`get_agent_run_trace`、`get_learning_metrics` 都接收当前用户并按 `can_view` / 角色过滤。
- 远程 MCP 用 `Authorization: Bearer <POLICE_AGENT_TOKEN>`，可加 `X-Act-As-Role` 模拟指挥员/审核员/民警；网页会话仍走 Cookie，两套凭据分离。
- 22–23 号工具（记忆召回、学习指标）已在本地与远程 MCP `police-rs-readonly` 全量注册（23 工具）；控制台 11-21 OpenAPI 插件历史版本为 21 工具，应用 `v20261128233848` 已解绑旧插件并改绑远程 MCP 23 工具。

## 人工闸门

| 动作 | 智能体 | 案件工作台 | 最低角色 |
|---|---|---|---|
| 查看事件/案件 | ✅ | ✅ | 登录用户（按可见性） |
| 提交事件研判 | ❌ | ✅ | commander / reviewer / admin |
| 创建案件草稿 | ❌ | ✅ | commander / admin |
| 正式建案 | ❌ | ✅ | commander / admin；officer 仅限本人且不能草稿 |
| 派单/改任务 | ❌ | ✅ | commander / admin |
| 上传证据 | ❌ | ✅ | 有案件权限的 commander / officer |
| 复核案件 | ❌ | ✅ | reviewer / admin |
| 提交复核反馈 | ❌ | ✅ | reviewer / admin |

## AgentArts 控制台现状

| 项 | 值 | 状态 |
|---|---|---|
| 应用 | `mining-watch-orchestrator` | 最新版本 `v20261214230915`（`1797260975081`，2026-12-14 23:09 发布，33/33 工具 + 8/8 知识库文件 + 领域推荐问题）；Runtime `v2`（`2000mCPU/8192MiB`，`Latest`）状态 `正常`；历史 `v20261210200606` 与 12 月 7 日 C1/C3 57 题保留作对照快照 |
| 插件 | `警务遥感工具五号` / `d07e592b-b7d5-4abf-bc36-257c259b0f8f` | 已发布 `v20261121192133`，21 个只读工具（已从应用 `mining-watch-orchestrator` 解绑） |
| 工作流 A | `mining-watch-workflow-roles` / `caaa0bf3-66fd-44c3-800b-a757dfb95dbc` | 16 节点 / 15 边；Scout→Skeptic→[反证门控]/Jurist→Inspector；版本 `v-roles-2-gate`；2026-12-06 15:01 试运行 33.71 s 成功 |
| 工作流 B | `mining-watch-tool-relay` / `dd6014fc-1709-44f0-b23d-9ee6f8f60700` | 9 节点 / 8 边；四角色工具段 + 观测缺口条件分支；版本 `v-relay-2`；一次运行 5 工具、10.32 s 成功（模型无关对照） |
| 知识库 | `生态警务知识库` / `c8dc0f8f520e47f2b75151c308105ea0` | 2026-12-14 控制台已同步 **8/8 文件 `SUCCESS`**（含 `07_AgentArts知识强化训练包_v1_20261213.md` 与 `07_影像更正与复核规则_v1.md`） |
| 生产/本地工具 | **33 个只读工具**（公网 `/api/health` 实测 `mcp_readonly_tools: 33`） | 本地、公网与控制台均已包含更正血缘、知识版本与区域包工具（2026-12-10 历史基线为 28 个） |
| 应用绑定工具 | **33/33（2026-12-14 控制台已全量绑定）** | 已在 `v20261214230915` 发布并经云端实测触发 `get_region_pack_info` 与 `trace_material_correction_impact` |
| 远程 MCP | `/api/mcp` | 本地与公网现网暴露 33 工具；2026-12-14 控制台 `police-rs-readonly` 已同步 33/33 工具 |

## 版本与可复现性

- 主视图批次 `yt-nrt-20261207-125935-layers-7642`。演示冻结事件属 `yt-events-2026-11-15`，历史与矿带专项见 [数据口径](08_数据来源与边界.md)。
- 智能体工作流版本：`multi_agent_blackboard / p1-v1`（运行轨迹字段）；旧单 Agent 轨迹为 `yantai_intent_workflow / intents-v1`。
- 双区数据版本：烟台 `yt-events-2026-11-15 / yantai-evidence-v1`；横州 `hz-events-2026-11-15 / hengzhou-benchmark-v1`。
- 每次对话返回 `agent_run_id`，可用 `get_agent_run_trace` 按 run_id / event_id / case_id 回放工具序列。
- 插件与应用版本号以控制台为准，发布后把新版本号补进 `10_证据索引.md`。