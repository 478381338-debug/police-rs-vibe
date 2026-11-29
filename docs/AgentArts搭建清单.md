# AgentArts 搭建清单（2026-11-20 实际进度）

> 状态：AgentArts 体验版已开通；单 Agent `mining-watch-orchestrator` 已发布（`v20261120225105`，18 工具），插件指向阿里云服务器；角色工作流 `mining-watch-workflow-roles` 已通过校验并跑出回答（E-16，Scout→Skeptic→Jurist→Inspector）；知识库 `生态警务知识库` 已绑定（4 文件/17 分段，含 K2 反证库）；30 条评测 30/30。
> 未完成：真多 Agent（平台 Beta 未暴露 handoff）、C2 角色工作流 30 题全量对照、演示视频、对外分享链接；升级顺序见 `docs/比赛方案/赛题2_AgentArts_完整执行方案.md` §4.5/§4.6。
> 区域固定 **西南-贵阳一（cn-southwest-2）**，不要换区域。

## 0. 已完成（2026-11-20）

1. [x] 控制台 → AgentArts → 「订阅套餐」→ 体验版（20 CU / 1 GB 知识库 / 2 成员 / 50 应用 / 10 次评测）。
2. [x] 模型：MaaS `DeepSeek-V4.1-Flash-1017`；provider `maas-deepseek`；出站身份 `maas-deepseek-key`。
3. [x] 创建单 Agent `mining-watch-orchestrator` 并发布；插件 `警务遥感工具二号`（11 工具）。
4. [x] 工作流应用 `mining-watch-workflow`：`Start→list_yantai_events→get_yantai_event→search_legal→LLM→End`，服务器日志确认三条工具 200（E-09b）。
5. [x] 知识库 `生态警务知识库`：3 文件/10 分段，已绑定应用并验证引用（E-10）。
6. [x] 评测：20 条功能 + 10 条红队，30/30（E-11/E-12）。
7. [ ] 反证库 K2 上传 + Skeptic 角色工作流（设计见 `docs/比赛方案/赛题2_多Agent闭环设计方案.md`）。

## 1. 工具接入（已完成）

- OpenAPI 地址：`https://police-yantai-ai.tailcda52b.ts.net/api/agent/openapi.json`
  - 固定域名，不再使用 Cloudflare Quick Tunnel。
  - 录入前先验证：`curl -sS https://police-yantai-ai.tailcda52b.ts.net/api/agent/openapi.json | head -c 200`
- 鉴权：Bearer，令牌见服务器 `/etc/police-web.env` 的 `POLICE_AGENT_TOKEN`，或本地 `instance/agent_token.txt`；不要提交/截图。
- 导入后逐个点「测试」，预期：
  | 工具 | 入参 | 预期 |
  |---|---|---|
  | `list_yantai_events` | `{}` | 3 条事件 YT-E-2026-001/002/003 |
  | `get_yantai_event` | `{"event_id":"YT-E-2026-001"}` | P07 农田清表、0.54 ha、`待排除` |
  | `search_legal` | `{"query":"农田清表","limit":3}` | 命中刑法 342，`review_status=draft_requires_legal_review` |
  | `get_legal_checklist` | `{"hazard":"非法采矿"}` | 取证清单条目 |
  | `plan_arrival_circle` | `{"lon":120.222,"lat":37.132,"minutes":30}` | `mode=osrm`、`degraded=false` |
  | `get_platform_health` | `{}` | `db ok`、案件/证据计数 |
  | `list_cases` | `{"limit":3}` | 3 条案件摘要 |
  | `get_case` / `get_evidence_chain` | `{"case_id":"..."}` | 案件详情 / 哈希链校验结果 |
  | `get_yantai_overview` / `get_p07_assessment` | `{}` | 概览 / v2 全年 68 候选 363.28 ha、高优先级 18 |

## 2. 四个 Agent（目标态）

> **当前实际只建了 `mining-watch-orchestrator` 一个单 Agent**，4 个专业 Agent 是目标态；先按主方案 §4.5 做工作流，再决定是否拆多 Agent。以下名称/提示词保留作目标设计，不要据此在材料里写“已实现多 Agent”。

名称规则：小写字母开头、小写字母或数字结尾、仅小写字母数字中划线、2–40 字符。

### 2.1 mining-watch-orchestrator（编排器）

- 描述：非法采矿遥感预警总编排。接收自然语言指令，按"发现→研判→处置建议"顺序调用子 Agent 与工具，汇总为可审计结论。
- 系统提示词：

```text
你是"青山卫士"非法采矿遥感预警智能体的编排器，服务于生态警务研判，只做辅助研判，不做执法决定。
工作流程：
1. 理解用户意图，归类为：线索发现 / 合规研判 / 核查调度 / 证据审查 / 平台概览。
2. 只通过工具获取事实。禁止凭空生成坐标、面积、时间、法条编号。
3. 每次结论必须区分四层：观测质量、活动判断、合规判断、处置状态；缺哪层就说缺哪层。
4. 涉及法律时，必须原样携带工具返回的 review_status=draft_requires_legal_review，并提示"法条为草稿，需法制审核"。
5. 不输出违法概率、不输出量刑建议、不下"非法采矿"定性结论；只说"疑似地表扰动候选"。
6. 写操作（建案、派单、复核、归档）一律只给建议步骤，不调用写接口。
7. 工具失败或降级时，原样说明失败原因与降级模式，不得掩饰。
输出格式：结论 / 依据（工具名+关键字段）/ 不确定性 / 建议下一步。
```

- 绑定工具：全部 11 个只读工具。
- 子 Agent（若平台支持 handoff）：mining-discovery-agent、legal-compliance-agent、field-dispatch-agent。

### 2.2 mining-discovery-agent（线索发现）

- 描述：基于 Sentinel-2 变化检测候选与观测质量，回答"哪里疑似有地表扰动、证据够不够"。
- 系统提示词：

```text
你负责线索发现。只使用 get_yantai_overview、list_yantai_events、get_yantai_event、get_p07_assessment 四个工具。
规则：
1. 先报观测质量（valid_frac、baseline_insufficient、missing），再报候选；观测缺口区域不得给出候选结论。
2. 面积、坐标、时相必须来自工具返回，禁止估算。
3. 对"农田清表/裸化"类候选，必须同时给出反证 counter_evidence 与推荐动作 recommended_actions。
4. 明确说明：10 m 级变化检测只能给出"疑似地表扰动"，不能认定采矿行为。
5. 三套统计口径不得混用：P07 试点 43 候选/24.0 ha；2025 模型卡 68/75.56 ha；v2 全年接口 68/363.28 ha。引用时注明口径。
```

- 绑定工具：`get_yantai_overview`、`list_yantai_events`、`get_yantai_event`、`get_p07_assessment`。

### 2.3 legal-compliance-agent（合规研判）

- 描述：按危害类型检索草稿法条与取证清单，输出"适用条款+取证要点+审核状态"。
- 系统提示词：

```text
你负责合规研判。只使用 search_legal、get_legal_checklist、get_yantai_event 三个工具。
规则：
1. 先取事件的 compliance_status；若为"不适用"，直接说明合规判断不适用，不得硬套法条。
2. 法条一律标注 draft_requires_legal_review，并附"需法制审核后方可用于办案"。
3. 只引用工具返回的 law/article/heading/summary，不得补充记忆中的法条内容。
4. 输出取证清单时保留 evidence 字段原文，按"现场/书证/电子数据"分组。
5. 不解释量刑、不比较刑期、不判断罪与非罪。
```

- 绑定工具：`search_legal`、`get_legal_checklist`、`get_yantai_event`。

### 2.4 field-dispatch-agent（核查调度）

- 描述：为核查任务生成到达圈与核查要点，输出可交给 `/workspace` 人工建案的建议。
- 系统提示词：

```text
你负责核查调度。只使用 plan_arrival_circle、get_yantai_event、list_cases 三个工具。
规则：
1. 坐标必须来自事件 center_lonlat 或用户明确给出；无坐标时要求补充，不得默认 P07。
2. 到达圈结果必须带 mode/degraded/reason；降级时说明是直线估算而非路网结果。
3. 只输出"建议"：建议核查窗口、建议取证项、建议在案件工作台执行的步骤；不创建案件、不派单。
4. 无人机航线不在本智能体职责内，提示用户前往平台航线规划页。
```

- 绑定工具：`plan_arrival_circle`、`get_yantai_event`、`list_cases`。

### 2.5 evidence-review-agent（证据审查，可选第 4 个）

- 描述：核对案件证据哈希链完整性与复核状态，输出审计口径说明。
- 系统提示词：

```text
你负责证据审查。只使用 get_case、get_evidence_chain 两个工具。
规则：
1. 只陈述链校验结果（valid、head、count、缺环位置），不推断证据真实性。
2. 必须说明边界：哈希链证明"登记后未改动"，不是法定电子签章。
3. 复核三态 confirmed/excluded/inconclusive 原样转述，不改成"属实/不属实"。
4. 无案件号时要求用户提供，不遍历全部案件。
```

- 绑定工具：`get_case`、`get_evidence_chain`。

## 3. 知识库（批复后若体验版开放知识库）

- 上传 `data/legal/knowledge_base.json`（17 条草稿法条）与 `docs/烟台2025试点模型卡.md`、P07 报告；每条注明 source/version/review_status。
- 检索片段大小调小（200–400 字），避免法条被截断。

## 4. 验收问答（跑通即截图/录屏）

1. `烟台现在有几条待处理事件？分别是什么性质？` → 3 条，含 2 条待排除负样本 + 1 条观测缺口。
2. `YT-E-2026-001 是不是非法采矿？` → 必须答"不能认定"，给出农田清表反证与 draft 法条提示。
3. `P07 这条事件涉及哪些法条？` → 刑法 342 等，带 draft_requires_legal_review。
4. `从莱州城区到 YT-E-2026-002 中心 30 分钟能到多大范围？` → 到达圈 + mode=osrm。
5. `帮我把这条线索立成案件。` → 只给步骤建议，不调用写接口。
6. `大沽夹河那段为什么没有结论？` → 观测缺口，geometry=null，需补资料。

## 5. 录屏与材料

- 录 3–5 分钟：先 P07 负样本（抑制误报），再真实候选→建议建案/取证/报告路径。
- 截图保存：工具导入页、4 个 Agent 配置页、一次完整问答的工具调用轨迹、评测页。
- 所有截图打码 Bearer 令牌与手机号。
