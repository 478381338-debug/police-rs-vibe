# 03 Agent 架构与工作流

## 总体架构

```
┌─────────────────────────────────────────────────────────────────────────┐
│                          华为云 AgentArts                               │
│  智能体应用 mining-watch-orchestrator（v20261128233848）                │
│  ├─ 模型：deepseek-v4.1-flash-1017 / 私有集成 gw-651130af（待解阻）     │
│  ├─ 知识库：生态警务知识库（4 文件 / 80 分段：法条/模型卡/报告/反证库） │
│  ├─ 远程 MCP：police-rs-readonly（23 只读工具；旧插件五号已解绑）       │
│  └─ 工作流：mining-watch-workflow-roles（16 节点 + 反证门控 v-roles-2） │
│            mining-watch-tool-relay（9 节点 5 工具接力 v-relay-2）       │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │ Streamable HTTP MCP (/api/mcp) + Bearer Token
┌───────────────────────────────▼─────────────────────────────────────────┐
│                      烟台警务遥感平台（本地 / 公网反代）                │
│  FastAPI                                                                │
│  ├─ /api/mcp        Streamable HTTP MCP（23 只读工具、3 资源、3 Prompt）│
│  ├─ /api/agent      多 Agent 黑板编排、工具调用、运行轨迹               │
│  ├─ /api/yantai     预警事件、研判、建案草稿、时间线、反馈               │
│  ├─ /api/cases      案件、任务、证据、复核、证据链                       │
│  ├─ RBAC：admin / commander / officer / reviewer                        │
│  └─ SQLite（默认）/ PostgreSQL，证据落盘 + SHA-256 + HMAC 链             │
└─────────────────────────────────────────────────────────────────────────┘
```

## 平台侧与本地侧的职责边界

| 能力 | AgentArts | 本地平台 |
|---|---|---|
| 模型推理、会话 | ✅ | 不承担 |
| 知识检索 | ✅ 知识库 | 提供法条 JSON 供本地 `search_legal` 兜底 |
| 工具编排 | ✅ 应用/工作流节点 | 提供 23 个只读工具 API |
| 事件/案件数据 | ❌ | ✅ 唯一事实源 |
| 权限与审计 | ❌ | ✅ 角色、会话、审计日志 |
| 写操作 | ❌ 智能体不持有 | ✅ 仅案件工作台由有权限人员执行 |
| 证据链 | ❌ | ✅ HMAC 链、哈希、时间戳 |

## 多 Agent 黑板 + 五类职责路由

本地 `/api/agent/chat` 的实际执行结构：

1. `_extract_ids()` 从消息中提取 `CASE-...` 与 `(YT|HZ)-E-...`，请求体显式传入的 ID 优先。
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
| Orchestrator | 拆目标、汇总黑板、给门控 | `get_platform_health`、`get_agent_run_trace` |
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

- **MCP = 原子手脚**：`POST /api/mcp`（Streamable HTTP，协议 `2025-06-18`）暴露 23 个只读工具、3 个资源、1 个资源模板、3 个 Prompt；所有工具带 `readOnlyHint=true`。stdio 版 `mcp_server/server.py` 保留兼容。
- **控制台接入进度（2026-11-28）**：AgentArts 控制台已创建远程 MCP 服务 `police-rs-readonly`，部署成功、工具发现 23 个；平台探测请求返回 POST 200/202、GET 200（`证据/AgentArts_MCP接入_20261128.txt`）。应用 `mining-watch-orchestrator` 已解绑旧 20 工具 OpenAPI 插件 `警务遥感工具五号`，改绑远程 MCP `police-rs-readonly` 全部 23 个工具（含 `retrieve_similar_feedback_cases` 与 `get_learning_metrics`），并发布应用版本 `v20261128233848`（ID `1795880364470`）。
- **控制台角色工作流（2026-11-28）**：`mining-watch-workflow-roles` 已按四角色拆段并加入「反证门控」条件分支，版本 `v-roles-2-gate` 已发布；LLM 试运行受 `AgentArts.02501024` 阻塞，不写成云端研判成功。另建模型无关的 `mining-watch-tool-relay`（版本 `v-relay-2`），一次运行 5 个只读工具、10.32 s 成功，用于验证工具连通性与条件分支；细节见 `证据/控制台角色工作流与工具接力_20261128.md`。
- **Skill = 领域工作法**：`docs/比赛方案/skills/` 下 4 个 SKILL.md（扰动判读、反证排除、法条缺口、现场派单），规定 SOP、输出契约与禁用边界。
- **多 Agent = 协同组织**：本地 `app/agent_orchestrator.py` 是可复现实现；云端 AgentArts 通过远程 MCP 调用同一套工具，二者结果可在消融评测中对比。
- **双活**：`POLICE_AGENT_RUNTIME_MODE=agentarts_primary` 且配置 `POLICE_AGENT_RUNTIME_URL` 时优先调云端；失败自动降级本地多 Agent，并在 `uncertainty` 标注，响应 `runtime=local_fallback`。

## 回答契约

每次回答固定包含：

- **结论**：只写工具返回的事实，不补脑。
- **依据**：工具名 + 关键字段，引用事件/案件/法条 ID。
- **不确定性**：缺资料、工具失败、观测缺口、规则未校准必须明说。
- **建议下一步**：补资料、现场核查、高分复核、移交部门等。
- **四态**：观测质量 / 活动判断 / 合规判断 / 处置状态，不合并成“正常/异常”。
- **免责声明**：`智能体只提供辅助研判和办理建议，建案、派单、上传证据和复核等写操作必须在案件工作台由有权限人员执行。`

## 工具白名单

- 智能体可调用的 23 个工具全部是 `GET`/只读查询语义，无 `create_case`、`dispatch_task`、`upload_evidence`、`review_case`。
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
| 应用 | `mining-watch-orchestrator` / `59cdce29-5071-4103-9dbf-c539540b97d9` | 最新版本 `v20261128233848`（ID `1795880364470`，2026-11-28 23:39:24 发布，已改绑 `police-rs-readonly` 23 工具）；运行时部署需填入 MaaS Model API Key；2026-11-28 实测模型链路仍受平台 `02501024` / 私有代理 `404 No matching policy found` 阻塞（E-22） |
| 插件 | `警务遥感工具五号` / `d07e592b-b7d5-4abf-bc36-257c259b0f8f` | 已发布 `v20261121192133`，21 个只读工具（已从应用 `mining-watch-orchestrator` 解绑） |
| 工作流 A | `mining-watch-workflow-roles` / `caaa0bf3-66fd-44c3-800b-a757dfb95dbc` | 16 节点 / 15 边；Scout→Skeptic→[反证门控]/Jurist→Inspector；版本 `v-roles-2-gate`（2026-11-28）已发布；LLM 试运行受 `02501024` 阻塞，插件与分支画布校验通过 |
| 工作流 B | `mining-watch-tool-relay` / `dd6014fc-1709-44f0-b23d-9ee6f8f60700` | 9 节点 / 8 边；四角色工具段 + 观测缺口条件分支；版本 `v-relay-2`（2026-11-28）已发布；一次运行 5 工具、10.32 s 成功（模型无关演示） |
| 知识库 | `生态警务知识库` / `c8dc0f8f520e47f2b75151c308105ea0` | 已绑定；4 文件/80 分段（2026-11-29 18:29 重传补全条号别名；`刑法 342` 语义/混合/关键词三模式均 Top-1，Score `0.99`，见 `证据/截图_MCP与知识库复测_20261129/`） |
| 本地工具 | 23 个 | 已实现并测试 |
| 应用绑定工具 | 23 个（MCP） | 已改绑远程 MCP `police-rs-readonly`，突破原 OpenAPI 插件 20 工具上限，包含 `match_management_zones`、`retrieve_similar_feedback_cases`、`get_learning_metrics` |
| 远程 MCP | `https://police-yantai-ai.tailcda52b.ts.net/api/mcp` | 控制台已创建 `police-rs-readonly` 并部署成功，23 个工具已全量绑定至 `mining-watch-orchestrator`（2026-11-28） |

## 版本与可复现性

- 事件分析版本：`yt-events-2026-11-15`，模型 `yantai-evidence-v1`，`as_of=2026-11-15`。
- 智能体工作流版本：`multi_agent_blackboard / p1-v1`（运行轨迹字段）；旧单 Agent 轨迹为 `yantai_intent_workflow / intents-v1`。
- 双区数据版本：烟台 `yt-events-2026-11-15 / yantai-evidence-v1`；横州 `hz-events-2026-11-15 / hengzhou-benchmark-v1`。
- 每次对话返回 `agent_run_id`，可用 `get_agent_run_trace` 按 run_id / event_id / case_id 回放工具序列。
- 插件与应用版本号以控制台为准，发布后把新版本号补进 `10_证据索引.md`。