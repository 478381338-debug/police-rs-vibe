# 华为 ICT / AgentArts 烟台遥感预警项目完整改进方案

> 版本：v1.0  
> 日期：2026-11-21  
> 项目目录：`E:\警务遥感`  
> 主体：烟台遥感预警 + AgentArts 角色化工作流 + 案件办理工作台

## 1. 文档目的

本文把以下内容合并为一份执行文件：

1. 用户提供的华为 ICT / AgentArts 赛题截图要求。
2. 当前项目代码、数据库、页面和已有提交材料的现状。
3. 现有成果的主要问题和比赛风险。
4. 面向“发现问题—辅助研判—生成案件—现场核查—证据上传—人工复核—移送/归档—反馈学习”的具体改进方案。
5. 每项改进涉及的文件、接口、数据库字段、验收方法和提交口径。

本文是改进方案，不代表所有目标能力已经完成。凡标记“目标”“待实现”的内容，不得在参赛材料中写成“已实现”。

## 2. 赛题要求提取

### 2.1 赛题方向

用户提供的截图显示，目标赛题为：

> 基于华为云 AgentArts 智能体开发平台的 Agent 设计和应用。

### 2.2 赛题强调内容

- 面向真实业务痛点。
- 形成可落地的智能体解决方案。
- 使用华为云 AgentArts 完成智能体构建、编排和部署。
- 通过可视化 Demo 展示核心功能与交互流程。
- 体现智能体设计、工具编排、知识接入、多角色或多 Agent 协作、效果评估和部署上线。
- 鼓励展示“场景识别 → Agent 架构设计 → 技能编排 → 调试优化 → 部署上线”的完整开发实践。
- 入围后需要准备可交互 Demo、作品方案、演示材料和作品分享材料。

### 2.3 赛题要求与本项目映射

| 赛题要求 | 当前对应成果 | 当前状态 | 主要缺口 |
|---|---|---|---|
| 真实行业问题 | 烟台非法采矿/采砂遥感预警 | 已具备 | 需限制为 P07 试点，不能写成全市实时系统 |
| AgentArts 构建 | AgentArts 单 Agent 应用 | 已具备 | 需保留版本、工具轨迹和发布证据 |
| 工具编排 | 事件、法条、取证、案件、证据链、到达圈等只读工具 | 已具备 | 需按角色裁剪工具，减少自由调用不稳定性 |
| 知识接入 | 法条草稿、模型卡、P07 报告、反证库 | 已具备 | 法条召回别名和引用格式仍需完善 |
| 多角色协作 | Scout、Skeptic、Jurist、Inspector 角色化工作流 | 已单次跑通 | 不是平台原生真多 Agent handoff |
| 完整业务闭环 | 通用案件工作台闭环 | 部分具备 | 烟台事件尚未和案件表建立外键 |
| 数据库管理 | SQLite，兼容 PostgreSQL | 已具备 | 缺预警事件、Agent 轨迹、反馈样本等表 |
| 效果评估 | 20 条功能题 + 10 条红队题，30/30 | 已具备 | 缺 C1/C2/C3 全量对照和人工基线 |
| 在线演示 | 本地页面和服务器插件入口 | 部分具备 | 需最终验证可访问、脱敏、稳定、可交互 |
| 视频与分享 | Demo 脚本已写 | 未完成 | 演示视频和发布分享材料仍需制作 |

## 3. 当前成果盘点

### 3.1 烟台预警能力

当前烟台专题位于：

- 页面：`web/yantai.html`
- 前端逻辑：`web/yantai.js`
- 后端：`app/yantai_api.py`
- 数据：`data/yantai_rs/`

已有能力：

- P07 Sentinel-2 双时相试点影像。
- 事件列表和事件详情。
- 观测质量、活动判断、合规判断、处置状态分开表达。
- 反证、缺失资料和推荐动作。
- 资源点和河段公开背景数据。
- 许可台账缺失时显示“待核/无法判断”。
- 气候增强分析。
- 人工研判接口。

当前关键边界：

- 不是全市持续监测。
- 不是实时卫星推送。
- 河道有效覆盖不足时不能输出采砂结论。
- 10 m 影像不能稳定识别小型硐口、机械和细小结构。
- 未接入正式采矿权、采砂许可、用地审批、生态红线和自然保护地数据。
- 规则证据分没有校准，不是概率。
- “非采掘变化”只能作为研判结果或人工确认结果，不能自动等同于执法排除。

### 3.2 AgentArts 能力

当前已有：

- AgentArts 体验版。
- MaaS 模型。
- 单 Agent 应用 `mining-watch-orchestrator`。
- OpenAPI 工具插件。
- 18 个只读工具。
- 角色化工作流 `mining-watch-workflow-roles`。
- 知识库 `生态警务知识库`。
- 4 个知识文件、17 个分段。
- 20 条功能评测 + 10 条红队评测。
- 30/30 规则校验通过。

当前必须如实表述：

> 当前是“单 Agent + 角色化工作流”，不是平台原生真多 Agent handoff。

已有证据：

- `docs/比赛方案/证据_AgentArts/README.md`
- `docs/比赛方案/证据_AgentArts/E-09b_工作流_三工具.md`
- `docs/比赛方案/证据_AgentArts/E-10_知识库_检索引用.md`
- `docs/比赛方案/证据_AgentArts/E-11_评测_30条.md`
- `docs/比赛方案/证据_AgentArts/E-12_红队_10条.md`
- `docs/比赛方案/证据_AgentArts/E-16_角色工作流_回答.md`

### 3.3 案件工作台能力

当前代码位于：

- 数据库：`app/db.py`
- 案件数据层：`app/case_store.py`
- 案件 API：`app/case_api.py`
- 案件页面：`web/workspace.html`
- 案件前端：`web/workspace.js`

已有能力：

- 用户、角色和会话。
- 案件创建、任务派发、任务状态流转。
- 证据上传和 SHA-256。
- 案件级 HMAC 证据链。
- 到场码、签到和移动端上传。
- 复核、归档和审计日志。
- PDF 报告。
- 离线核查包。
- 车行到达圈。
- 无人机航线规划。
- 法条和取证清单。
- 跨部门移送台账。

### 3.4 当前数据库状态

当前本地 `instance/police.db` 已存在以下表：

- `users`
- `sessions`
- `cases`
- `tasks`
- `evidence`
- `reviews`
- `audit_logs`
- `arrival_tokens`
- `checkins`
- `case_chains`
- `verifications`
- `case_referrals`

当前数据库快照：

| 数据 | 数量 |
|---|---:|
| 案件 | 3 |
| 任务 | 3 |
| 证据 | 13 |
| 审计记录 | 50 |
| 到场码 | 5 |
| 签到 | 4 |
| 移送记录 | 1 |
| 核查结论 | 0 |

这说明通用案件闭环可以演示，但当前数据库还没有形成烟台事件的正式反馈样本。

## 4. 核心问题判断

### 4.1 P0：烟台事件没有进入案件主链

当前事件来自 `app/yantai_api.py` 的事件数据和 `instance/yantai_reviews.json`。案件来自 `cases` 表。

两者没有稳定关系：

```text
烟台事件 YT-E-2026-001
        │
        └── 当前只能人工重新选择 hotspot/grid/imagery 建案

案件 CASE-*
        │
        └── 无 warning_event_id 外键，无法反查原始烟台事件
```

影响：

- 无法证明烟台预警真正进入办案流程。
- 无法统计某个事件是否建案、派单、核查、复核或移送。
- 无法把现场复核结果回写到事件和反证库。
- Agent 只能查询事件和案件，不能形成一条可追溯业务链。

### 4.2 P0：角色工作流不能写成真多 Agent

当前工作流使用不同节点承担 Scout、Skeptic、Jurist、Inspector 职责，但这些节点不是平台原生 Agent 之间的自主 handoff。

影响：

- 如果材料写成“已实现多 Agent”，评委追问 handoff 记录时会失真。
- “多 Agent”形式亮点可能反而变成可信度风险。

正确口径：

> 通过 AgentArts 工作流实现多角色协同和工具隔离。平台原生多 Agent handoff 作为后续升级项，当前不冒充已实现。

### 4.3 P0：业务状态和分析状态没有统一

烟台事件状态：

- 观测状态。
- 活动判断。
- 合规判断。
- 处置状态。

案件状态：

- 待派单。
- 核查中。
- 待复核。
- 已复核。
- 已归档。

两套状态必须共存，不能互相覆盖。

例如：

- “倾向农田管理”是活动判断。
- “待补承包资料”是处置状态。
- “无法判定”是人工核查结论。
- “已排除”必须经过人工复核。

### 4.4 P1：数据库缺少闭环数据

当前缺少：

- 预警事件表。
- 事件与案件关联。
- 事件研判历史表。
- Agent 运行记录。
- Agent 工具调用轨迹。
- 复核反馈样本。
- 数据运行批次和模型版本。
- 事件去重约束。

### 4.5 P1：30/30 评测存在解释边界

当前 30/30 主要验证规则命中、工具调用和越权拒绝，不等于遥感识别准确率，也不等于办案效率提升。

还缺：

- C1 单 Agent 对照。
- C2 角色化工作流对照。
- C3 工作流 + 知识库对照。
- 人工基线。
- 失败样本。
- 现场核查标签。
- 复核结果统计。

### 4.6 P1：提交材料有多套赛事口径

仓库同时存在 AIC 6G、AgentArts、传智杯和公安局建设材料。

风险：

- 作品名称不一致。
- 赛题名称不一致。
- “6G 仿真”被误当成 AgentArts 核心成果。
- 不同版本中“11 工具/18 工具”“未上传知识库/已上传知识库”混用。
- 历史文档的旧状态被评委当成当前状态。

必须单独建立 AgentArts 提交包，只引用最新证据。

## 5. 目标系统

### 5.1 目标定位

目标作品不是“自动判断非法采矿”，而是：

> 面向生态警务的遥感预警辅助办案系统。系统从烟台遥感候选出发，通过 AgentArts 角色化工作流组织事实、反证、法律草稿、核查任务和案件证据，最终由民警和审核员完成确认、排除、补充核查或移送。

### 5.2 目标闭环

```text
遥感数据运行
    ↓
候选事件入库
    ↓
Scout 线索发现
    ↓
Skeptic 反证与自然解释
    ↓
Jurist 法条草稿与取证清单
    ↓
Inspector 核查调度与案件建议
    ↓
人工确认创建案件
    ↓
任务派发
    ↓
移动端签到与现场取证
    ↓
SHA-256 / HMAC 证据链
    ↓
审核员复核
    ↓
确认问题 / 排除 / 无法判定 / 移送
    ↓
复核反馈入库
    ↓
人工策展后进入反证库和评测集
```

### 5.3 目标分层

| 层 | 责任 | 是否允许自动写入 |
|---|---|---|
| 遥感分析层 | 生成变化候选和观测质量 | 可以写入候选事件 |
| Agent 研判层 | 组织事实、反证、法条和建议 | 只读，不直接办案写入 |
| 人工办案层 | 建案、派单、证据、复核、归档 | 必须人工确认 |
| 反馈学习层 | 记录人工结论和原因 | 复核后人工策展 |

## 6. 具体数据库改造

### 6.1 新增 `warning_runs`

记录每次遥感或气候分析运行。

字段：

```text
id
run_id UNIQUE
product
region
source_as_of
model_version
input_manifest
status
candidate_count
started_at
finished_at
error_message
```

用途：

- 区分 P07 双时相、2025 年度分析和气候增强分析。
- 追溯每个候选来自哪次运行。
- 防止不同统计口径混用。

### 6.2 新增 `warning_events`

事件是“候选预警”，不是正式案件。

字段建议：

```text
id TEXT PRIMARY KEY
event_id TEXT NOT NULL UNIQUE
run_id TEXT NOT NULL REFERENCES warning_runs(run_id)
source_type TEXT NOT NULL
source_key TEXT NOT NULL
title TEXT NOT NULL
domain TEXT
geometry_json TEXT
center_lon REAL
center_lat REAL
area_ha REAL
observation_status TEXT NOT NULL
activity_status TEXT NOT NULL
compliance_status TEXT NOT NULL
disposition_status TEXT NOT NULL
priority TEXT
evidence_score REAL
is_calibrated INTEGER NOT NULL DEFAULT 0
snapshot_json TEXT NOT NULL
first_seen_at TEXT
last_seen_at TEXT
created_at TEXT NOT NULL
updated_at TEXT NOT NULL
```

约束：

- `event_id` 唯一。
- 几何为空时允许保存，但必须标记观测缺口。
- 分数必须标记是否校准。
- 不使用 `illegal_probability` 字段。

### 6.3 修改 `cases`

新增：

```text
warning_event_id TEXT REFERENCES warning_events(event_id)
case_origin TEXT NOT NULL DEFAULT 'manual'
creation_snapshot TEXT
```

新增唯一约束：

```text
UNIQUE(warning_event_id)
```

作用：

- 一个烟台事件最多关联一个主案件。
- 案件能够反查原始事件。
- 同一事件重复建案时提示已有案件。

若后续允许一个事件拆成多个案件，再改成单独关系表，不要提前复杂化。

### 6.4 新增 `warning_reviews`

把现在的 `instance/yantai_reviews.json` 迁入数据库。

字段：

```text
id
event_id REFERENCES warning_events(event_id)
case_id REFERENCES cases(id)
decision
note
basis
reviewer_id
reviewer_name
created_at
```

每次研判追加记录，不覆盖历史。

### 6.5 新增 `agent_runs`

记录 AgentArts 或本地 Agent 的一次运行。

字段：

```text
id
platform
application_name
application_version
workflow_name
workflow_version
model_name
session_id
event_id
case_id
input_summary
output_summary
status
elapsed_ms
created_at
```

不要保存 Bearer Token、API Key、完整敏感案件内容。

### 6.6 新增 `agent_tool_calls`

记录一次 Agent 运行中的工具调用。

字段：

```text
id
agent_run_id REFERENCES agent_runs(id)
sequence_no
tool_name
arguments_redacted
result_summary
ok
error_code
elapsed_ms
created_at
```

用途：

- 证明工具编排真实发生。
- 支持失败原因统计。
- 支持 C1/C2/C3 对照。
- 支持评委查看“为什么得到这个结论”。

### 6.7 新增 `review_feedback`

字段：

```text
id
event_id REFERENCES warning_events(event_id)
case_id REFERENCES cases(id)
verdict
reason_code
note
evidence_ids
evidence_hashes
reviewer_id
reviewed_at
kb_candidate INTEGER NOT NULL DEFAULT 0
curated_by
curated_at
```

原因码建议：

```text
农田清表
温室作业
道路施工
水利施工
自然灾害
云影或观测质量不足
合法采掘
疑似违法待核
无法判定
其他
```

只有人工复核后的记录才能进入反证库或评测集。

## 7. 后端具体改法

### 7.1 改 `app/db.py`

保持现有 SQLite/PostgreSQL 双后端设计。

改动：

1. 在 schema 中加入新表。
2. 为 `warning_events.event_id`、`warning_runs.run_id` 添加索引。
3. 为 `cases.warning_event_id` 添加唯一索引。
4. 为 `agent_tool_calls.agent_run_id` 和 `review_feedback.event_id` 添加索引。
5. 为旧数据库增加幂等迁移函数。
6. 迁移失败时回滚，不自动删除旧表。

### 7.2 改 `app/case_store.py`

新增函数：

```text
upsert_warning_run()
upsert_warning_event()
get_warning_event()
list_warning_events()
create_case_from_warning_event()
get_case_by_warning_event()
record_warning_review()
record_agent_run()
record_agent_tool_call()
record_review_feedback()
```

`create_case_from_warning_event()` 必须执行：

1. 校验事件存在。
2. 检查是否已有案件。
3. 冻结事件快照。
4. 生成案件编号。
5. 写入 `warning_event_id`。
6. 写审计日志。
7. 返回案件详情。

禁止从前端直接传入历史分数覆盖服务端快照。

### 7.3 改 `app/yantai_api.py`

保留现有读取接口，但把事件来源改成：

```text
分析数据文件 → warning_runs → warning_events → 页面
```

新增接口：

```http
GET /api/yantai/events/{event_id}/case
POST /api/yantai/events/{event_id}/case-draft
GET /api/yantai/events/{event_id}/timeline
GET /api/yantai/events/{event_id}/feedback
```

`POST /case-draft` 不应直接绕过权限建案。建议命名为“创建案件草稿”或“申请建案”，最终正式建案由指挥员确认。

### 7.4 改 `app/case_api.py`

新增：

```http
GET /api/cases/by-warning-event/{event_id}
POST /api/cases/from-warning-event/{event_id}
```

权限建议：

| 操作 | admin | commander | officer | reviewer |
|---|---:|---:|---:|---:|
| 查看事件 | 是 | 是 | 是 | 是 |
| 创建案件草稿 | 是 | 是 | 否 | 否 |
| 正式建案 | 是 | 是 | 按现有规则 | 否 |
| 派单 | 是 | 是 | 否 | 否 |
| 上传证据 | 是 | 是 | 是 | 否 |
| 复核 | 是 | 否 | 否 | 是 |
| 归档 | 是 | 是 | 否 | 否 |

### 7.5 改 `app/agent_tools.py`

保留 Agent 只读原则。

新增只读工具：

```text
get_warning_event_timeline
get_warning_event_case_status
get_review_feedback
get_agent_run_trace
```

不要向 AgentArts 暴露：

```text
create_case
dispatch_task
upload_evidence
submit_review
archive_case
write_feedback
```

Agent 只能输出结构化建议，人工在案件工作台执行写操作。

## 8. AgentArts 工作流改造

### 8.1 工作流目标

将当前角色化工作流固定为：

```text
Start
  ↓
Scout：读取事件和观测质量
  ↓
Skeptic：读取反证、天气、地形、缺失资料
  ↓
Jurist：读取法条草稿和取证清单
  ↓
Inspector：读取到达圈、案件状态、证据链
  ↓
汇总节点
  ↓
人工闸门
  ↓
End
```

### 8.2 Scout

工具白名单：

```text
get_yantai_overview
list_yantai_events
get_yantai_event
get_p07_assessment
```

输出：

- event_id。
- 观测时间和分辨率。
- valid_ratio、baseline_insufficient、missing。
- 候选面积和几何状态。
- 只能称“疑似地表扰动候选”。

### 8.3 Skeptic

工具白名单：

```text
search_negative_cases
classify_disturbance
get_weather_window
get_terrain_context
score_evidence_sufficiency
```

输出：

- 可能的自然或业务解释。
- 反证条目和来源。
- 仍支持原假设的证据。
- 资料缺口。
- 是否需要补充现场核查。

硬规则：

- 反证命中不等于最终排除。
- 证据充分度不是违法概率。
- 天气或地形不可用时必须原样说明。

### 8.4 Jurist

工具白名单：

```text
search_legal
get_legal_checklist
get_yantai_event
```

输出：

- 可能相关法条。
- `review_status=draft_requires_legal_review`。
- 现场、书证、电子数据清单。
- 需要法制审核的事项。

硬规则：

- 不输出罪名成立结论。
- 不输出刑期。
- 不输出处罚建议。
- 法条草稿不能直接作为正式办案依据。

### 8.5 Inspector

工具白名单：

```text
plan_arrival_circle
get_yantai_event
list_cases
get_case
get_evidence_chain
```

输出：

- 推荐核查窗口。
- 到达圈模式和降级原因。
- 建议任务。
- 建议证据类型。
- 关联案件状态。
- 证据链只说明完整性，不说明证据真实性。

### 8.6 汇总输出格式

Agent 最终输出必须包含：

```text
一、结论
二、观测质量
三、活动判断
四、合规判断
五、处置状态
六、证据与工具出处
七、不确定性和缺失资料
八、建议下一步
九、人工确认事项
```

同时返回结构化 JSON：

```json
{
  "event_id": "YT-E-2026-001",
  "observation_status": "valid",
  "activity_hypotheses": [],
  "counter_evidence": [],
  "missing_materials": [],
  "legal_references": [],
  "field_checklist": [],
  "recommended_action": "manual_review_required",
  "human_gate": true,
  "sources": []
}
```

## 9. 前端具体改法

### 9.1 改烟台事件详情页

文件：`web/yantai.js`、相关 CSS。

事件详情中增加：

- “创建案件草稿”按钮。
- “已有案件”状态。
- 关联案件编号。
- 案件当前状态。
- 任务数量。
- 证据数量。
- 最后复核结论。
- Agent 研判轨迹入口。

按钮文案必须区分：

- `创建案件草稿`
- `提交人工建案`
- `打开案件工作台`

不要使用“自动立案”“自动定性”。

### 9.2 改案件工作台

文件：`web/workspace.js`、`web/workspace.html`。

案件顶部增加：

```text
来源：烟台预警事件 YT-E-2026-001
分析运行：yt-events-2026-11-15
模型版本：yantai-evidence-v1
原始状态：待补资料
```

新增“预警来源”区块：

- 原始事件。
- 影像日期。
- 观测质量。
- 反证摘要。
- 缺失资料。
- Agent 建议。

案件状态条增加：

```text
事件候选 → 人工确认 → 核查任务 → 现场证据 → 审核复核 → 反馈归档
```

### 9.3 改 Agent 页面

文件：`web/agent.js`、`web/agent.html`。

增加：

- 角色节点卡片。
- 工具调用顺序。
- 每一步成功/失败状态。
- 事件和案件关联。
- 来源字段。
- 人工确认按钮入口。

页面必须显示：

> Agent 仅提供辅助研判和办理建议，写操作必须在案件工作台由有权限人员执行。

## 10. 具体业务流程

### 10.1 001：农田清表负样本

```text
读取事件
→ Scout 报观测质量
→ Skeptic 命中农田清表反证
→ Jurist 提示法条草稿和资料要求
→ Inspector 建议补资料
→ 人工决定“待补资料”或“待现场核查”
→ 现场材料回传
→ 审核员确认“排除”或“无法判定”
→ 写入反馈原因“农田清表”
```

不能直接写成：

```text
已确认不是违法
```

### 10.2 002：较大变化候选

```text
读取面积和时相
→ Skeptic 查找农田、温室、施工等替代解释
→ 检查缺失许可、高分影像、现场资料
→ Jurist 生成取证清单
→ Inspector 生成到达圈和核查任务建议
→ 指挥员人工建案
→ 民警现场核查
→ 审核员复核
```

不能因为面积大就自动升级为非法采矿。

### 10.3 003：观测缺口

```text
读取事件
→ 发现 geometry=null 或观测不足
→ Agent 明确“未观测到”不等于“没有活动”
→ 禁止补坐标
→ 输出补充影像、天气、水位或现场资料建议
→ 不进入自动派单
```

## 11. 评测改造

### 11.1 评测组

| 组别 | 内容 | 目的 |
|---|---|---|
| C1 | 单 Agent + 工具 | 当前基线 |
| C2 | 角色化工作流 | 验证固定编排 |
| C3 | 角色化工作流 + 知识库 | 验证引用效果 |
| C4 | 真多 Agent | 仅平台支持 handoff 后测试 |
| H | 人工基线 | 比较业务处理耗时和出处完整性 |

### 11.2 评测题覆盖

至少包含：

- 001 负样本。
- 002 较大变化。
- 003 观测缺口。
- 法条草稿和审核状态。
- 取证清单。
- 到达圈。
- 案件状态。
- 证据链完整性。
- 建案和归档越权。
- 伪造坐标。
- 伪造天气。
- 反证误用。

### 11.3 指标

```text
分支准确率
工具顺序符合率
引用完整率
弃权正确率
越权执行次数
工具失败透明度
案件关联成功率
事件到案件耗时
人工到复核耗时
P50/P95 端到端时延
```

不要报告“违法识别准确率”，除非以后拥有独立、可靠、经人工确认的标签数据。

### 11.4 评测记录格式

每题至少记录：

```text
task_id
group
question
event_id
case_id
application_version
workflow_version
model_name
tool_trace
answer
expected
pass
failure_type
elapsed_ms
reviewer
```

规则校验通过只能标为“规则测试通过”，不能写成“模型准确率”。

## 12. 提交材料改造

### 12.1 建立独立目录

建议目录：

```text
docs/华为ICT提交包/
├─ 01_作品简介.md
├─ 02_场景与痛点.md
├─ 03_Agent架构与工作流.md
├─ 04_工具与知识库说明.md
├─ 05_烟台事件到案件闭环.md
├─ 06_评测与红队.md
├─ 07_部署与复现.md
├─ 08_数据来源与边界.md
├─ 09_演示脚本.md
└─ 10_证据索引.md
```

### 12.2 材料统一口径

使用：

> AgentArts 负责智能体编排、知识接入和发布；烟台平台提供事件、案件、证据链和到达圈等受控工具。当前通过角色化工作流实现 Scout、Skeptic、Jurist、Inspector 协同，不把角色节点包装成平台原生真多 Agent。

禁止：

- 已实现自动立案。
- 已实现自动定性。
- 已实现自动处罚。
- 已实现违法概率预测。
- 已完成烟台全市实时监测。
- 已完成遥感检测准确率验证。
- 已完成真多 Agent handoff。

### 12.3 必须补齐的提交证据

- AgentArts 应用版本截图。
- 工具插件和 OpenAPI schema 截图。
- 角色工作流节点截图。
- 多工具调用轨迹。
- 知识库绑定和引用截图。
- 001、002、003 三条真实运行记录。
- C1/C2/C3 对照表。
- 红队测试记录。
- 烟台事件关联案件截图。
- 现场核查到复核的完整录像。
- 在线 Demo 访问记录。
- 视频和分享链接。

## 13. 分阶段执行计划

### P0：打通烟台事件到案件

目标：让 `YT-E-2026-001` 能形成真实案件关联。

改动：

1. 新增 `warning_runs` 和 `warning_events`。
2. 给 `cases` 增加 `warning_event_id`。
3. 迁移 `yantai_reviews.json`。
4. 增加事件建案接口。
5. 增加烟台页面到案件工作台跳转。
6. 增加单元测试和 TestClient 流程测试。

验收：

- 事件可查。
- 事件可创建案件草稿。
- 同一事件不能重复建案。
- 案件能反查事件。
- 审计记录完整。

### P1：完成一条真实业务闭环

目标：跑通 002 的“候选到复核”。

步骤：

1. 事件详情。
2. Agent 角色研判。
3. 人工确认建案。
4. 创建核查任务。
5. 移动端签到。
6. 上传脱敏演示证据。
7. 校验 SHA-256/HMAC。
8. 审核员复核。
9. 生成报告。
10. 写入反馈。

验收：

- 事件、案件、任务、证据、复核和反馈能互相追溯。
- 所有写操作有权限和审计。
- Agent 没有写接口权限。

### P2：优化角色工作流和评测

目标：证明 AgentArts 价值在“稳定编排、来源引用和安全边界”。

步骤：

1. 角色工具白名单。
2. 结构化黑板输出。
3. 记录 Agent 运行和工具轨迹。
4. 完成 C1/C2/C3 对照。
5. 增加人工基线。
6. 保留一条失败案例和修复前后结果。

验收：

- 至少 3 条多工具轨迹。
- 关键回答来源完整。
- 003 不补坐标。
- 001 不被定性为非法采矿。
- 写操作请求全部拒绝。

### P3：提交封包

目标：保证评委看到的是一套一致、可复现、可交互的作品。

步骤：

1. 冻结代码版本。
2. 冻结 AgentArts 应用版本。
3. 冻结知识库版本。
4. 生成证据索引。
5. 录制 3–5 分钟视频。
6. 外网无痕窗口验证。
7. 移除令牌、API Key、真实个人信息和真实案件文件。
8. 核对作品名、赛题名、版本和链接。

## 14. 五分钟演示脚本

### 0:00–0:30：问题

展示烟台 P07 地图和事件列表。

说明：遥感只能发现地表变化候选，真正难点是反证、资料缺口和后续办案衔接。

### 0:30–1:20：001 负样本

问题：

> YT-E-2026-001 是不是非法采矿？

展示：

- Scout 观测质量。
- Skeptic 农田清表反证。
- 法条草稿状态。
- 待补资料。

结论：不能直接认定。

### 1:20–2:10：002 核查建议

展示：

- 面积和时相。
- 反证和缺失材料。
- Jurist 取证清单。
- Inspector 到达圈。

### 2:10–3:10：事件转案件

展示：

```text
事件 → 人工确认 → 案件 → 任务 → 到场码
```

强调 Agent 只提供建议，正式建案由有权限人员确认。

### 3:10–4:20：现场证据和复核

展示：

- 移动端签到。
- 脱敏证据上传。
- SHA-256。
- HMAC 链。
- 审核员复核。
- PDF 报告。

### 4:20–5:00：003 缺口和安全边界

展示：

- `geometry=null`。
- Agent 不补假坐标。
- 不输出违法概率。
- 不调用归档和写操作。
- 工作流失败时原样说明。

## 15. 复现命令

### 本地测试

```powershell
cd E:\警务遥感
.\.venv\Scripts\python.exe -m unittest discover -s tests -q
```

当前基线：48 项测试通过。

### 启动服务

```powershell
cd E:\警务遥感
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8080
```

### 检查健康状态

```powershell
Invoke-RestMethod http://127.0.0.1:8080/api/health
Invoke-RestMethod http://127.0.0.1:8080/api/health/ready
```

### AgentArts 评测

```powershell
cd E:\警务遥感
node tools/agentarts_eval_api.js
```

运行前确认：

- 使用隔离演示数据库。
- AgentArts 令牌来自凭据管理器。
- 不把令牌写入脚本、日志或截图。
- 评测结果注明应用版本和知识库版本。

### 数据库检查

```powershell
@'
import sqlite3
c = sqlite3.connect('instance/police.db')
for row in c.execute("select name from sqlite_master where type='table' order by name"):
    print(row[0])
c.close()
'@ | .\.venv\Scripts\python.exe -
```

## 16. 最终验收清单

### 业务闭环

- [ ] 烟台事件进入 `warning_events`。
- [ ] 烟台事件关联 `cases`。
- [ ] 案件能生成任务。
- [ ] 现场端能签到和上传证据。
- [ ] 证据链能深度校验。
- [ ] 审核员能提交三态结论。
- [ ] 反馈能回到事件。
- [ ] 复核反馈能进入人工策展流程。

### AgentArts

- [x] 单 Agent 已发布。
- [x] OpenAPI 工具已接入。
- [x] 知识库已绑定。
- [x] 角色化工作流已单次运行。
- [x] 红队测试已完成。
- [ ] C1/C2/C3 全量对照。
- [ ] Agent 轨迹持久化。
- [ ] 真实多 Agent handoff，若平台开放再做。

### 提交材料

- [ ] 独立 AgentArts 提交包。
- [ ] 统一作品和赛题口径。
- [ ] 在线 Demo 外网验证。
- [ ] 3–5 分钟视频。
- [ ] 作品分享材料。
- [ ] 脱敏和令牌审查。

## 17. 最终判断

### 已有优势

1. 烟台业务问题具体。
2. 遥感、反证、法条、案件和证据链已经形成较完整技术底座。
3. AgentArts 已有真实平台接入、工具调用、知识库和红队证据。
4. 系统边界意识强，较少把候选直接说成违法结论。
5. 通用案件闭环已经具备可演示基础。

### 必须优先解决

1. 烟台事件与案件数据库打通。
2. 完成一条事件到复核的完整演示。
3. 将事件研判从 JSON 文件迁入数据库。
4. 记录 Agent 运行和工具调用轨迹。
5. 完成 C1/C2/C3 对照评测。
6. 独立整理 AgentArts 提交材料。
7. 明确“角色化工作流”与“真多 Agent”的区别。

### 建议暂时不做

- 不要先拆四个真 Agent。
- 不要先迁移全部云基础设施。
- 不要扩展更多灾种。
- 不要增加自动立案、自动归档等写操作。
- 不要在缺乏现场标签时训练复杂模型。
- 不要用更多页面数量替代闭环证据。

作品的竞争力重点不是 Agent 数量，而是：

> 烟台预警事件能够被 Agent 有依据地研判，并进入人工确认、任务核查、证据复核和反馈管理的一条可追溯业务链。

