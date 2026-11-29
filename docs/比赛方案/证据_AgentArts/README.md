# AgentArts 执行证据（2026-11-20）

## 1. 账号与套餐

- 华为云账号：`hid_uvekrdm4915y4l6`
- 区域：西南-贵阳一（`cn-southwest-2`）
- AgentArts 体验版：生效中，到期 `2026-12-19 23:59:59`
- 配额：2,000,000 tokens；知识库 1/1 GB；成员 1/2；CU 20/20
- 证据：`E-01_体验版配额.png`

## 2. 模型

- MaaS 模型：`DeepSeek-V4.1-Flash-1017`
- 模型参数：`deepseek-v4.1-flash-1017`
- API 地址：`https://api.modelarts-maas.com/v2/chat/completions`
- 计费：输入 ¥2/百万 tokens，输出 ¥8/百万 tokens，缓存命中 ¥0.2/百万 tokens；未使用不收费
- AgentArts 模型提供商：`maas-deepseek`，Base URL `https://api.modelarts-maas.com/v2`
- 出站身份：`maas-deepseek-key`（API Key 认证）
- 证据：`E-02_模型提供商.png`
- 注意：MaaS API Key 只保存在本机 `E:\警务遥感\_tmp\maas_api_key.txt`，未写入仓库、未截图。

## 3. 工具插件

### 3.1 已发布插件

- 名称：`警务遥感工具二号`
- plugin_id：`79e0e37d-871a-4dec-bbd4-9cbb858929e5`
- version_id：`1795147019883`
- 版本名：`v20261120115644`
- 工具数：11
- 插件 URL：`https://police-yantai-ai.tailcda52b.ts.net`（阿里云服务器，非笔记本）
- 鉴权：API Key，Header `Authorization`，值 `Bearer <POLICE_AGENT_TOKEN>`
- 证据：`E-03_插件11工具.png`

### 3.2 工具清单

| 工具 | tool_id |
|---|---|
| get_platform_health | `efa5848a0bba4f85` |
| get_yantai_overview | `3cfcab6a61684f20` |
| list_yantai_events | `12ed432b2fcc49e8` |
| get_yantai_event | `d9e5c6a1238a428b` |
| get_p07_assessment | `35d59b9728e844ea` |
| search_legal | `7a3b96bc7c2644d0` |
| get_legal_checklist | `8018618780884afa` |
| get_case | `7d9ccc846eb7451f` |
| list_cases | `3070c7f33dae4ff5` |
| get_evidence_chain | `19880c8dfcf24dc9` |
| plan_arrival_circle | `a88178695c394742` |

### 3.3 旧插件说明

- 旧插件 `警务遥感工具`（`3ccca609-8936-45ef-a193-918e08a6dc6f`）仍保留，但它的插件 schema 缺少参数 `description`，运行时返回
  `AgentArts.105004 Plugin params check failed ... arguments.0.description Field required`。
- 因此用修正后的 OpenAPI 新建了 `警务遥感工具二号`，该插件 schema 已补齐所有参数描述；应用已改为只绑定新插件的 11 个工具。
- 旧插件未删除，避免影响已保存的历史引用。

## 4. 智能体应用

- 名称：`mining-watch-orchestrator`
- agent_id：`59cdce29-5071-4103-9dbf-c539540b97d9`
- 类型：单智能体应用（`sub_type=common`）
- 模型：`maas-deepseek / deepseek-v4.1-flash-1017`
- 环境：`mining-watch-env`（`8093020e-30d3-41ea-b6a3-bb8e125a739f`，公网访问）
- 提示词：444 字，包含四层区分、法条草稿标记、不输出违法概率、写操作只给建议、工具失败不掩饰等约束
- 已绑定工具：新插件 11 个，全部指向版本 `1795147019883` / `v20261120115644`
- 应用版本：`v20261120194943`（2026-11-20 19:49 提交，version_id `1795175427522`；包含知识库绑定）
- 知识库：`生态警务知识库`（`c8dc0f8f520e47f2b75151c308105ea0`，3 文件/10 分段）
- 证据：`E-05_应用配置.png`、`E-10_知识库_绑定.png`

## 5. 实际调测

### 5.1 应用内预览（AgentArts 真实调用）

提问：
> 请调用 list_yantai_events 工具，列出烟台试点的三条事件，并说明每条的编号和面积。只使用工具事实。

结果：模型实际调用 `list_yantai_events`（工具轨迹可见），返回：
- `YT-E-2026-001`：0.54 公顷
- `YT-E-2026-002`：11.67 公顷
- `YT-E-2026-003`：无面积（null，未建立有效观测区间）

回答按“结论 / 依据 / 不确定性 / 建议下一步”输出，未编造缺失字段。
证据：`E-04_预览调用list_yantai_events.png`

### 5.2 插件内调测（4 个工具）

| 工具 | 结果 |
|---|---|
| list_yantai_events | 200，3 条事件 |
| get_yantai_event `YT-E-2026-001` | 200，0.54 ha，活动判断“倾向农田管理（待复核）”，合规“缺资料：未取得承包/农业项目资料”，处置“待复核” |
| search_legal `农田清表` | 200，命中 `criminal-law-342`（刑法第三百四十二条），score 38，`review_status=draft_requires_legal_review` |
| plan_arrival_circle `120.222,37.132,30` | 200，`mode=osrm`、`degraded=false`、`radius_km.mean=16.851`、`valid_bearings=36` |

### 5.3 服务器切换与笔记本关闭验证

- 插件 URL 已从笔记本 Funnel 切到阿里云服务器 Funnel：`https://police-yantai-ai.tailcda52b.ts.net`。
- 切换后第一次调用仍失败，根因不是网络，而是服务器 `/opt/police/app/agent_tools.py` 是旧版，`list_yantai_events` 不接受 `limit` 参数；AgentArts 实际已经访问到服务器，只是收到 400。
- 已部署新版 `agent_tools.py` 及其依赖（`db.py`、`storage.py`、`cache.py`、`case_store.py`、`security.py`、`main.py`、`case_api.py`、`mobile_api.py`、`agent_api.py`），重启 `police-web`，并备份原代码和 `police.db`。
- 服务器直连复测：`/api/health` 200；`list_yantai_events` 200 返回 3 条；`get_yantai_event` 200；`search_legal` 200；`plan_arrival_circle` 200；`get_platform_health` 200。
- 笔记本 Funnel 保持关闭时，AgentArts 应用内再次提问，运行成功（15.3s），返回 001 0.54 公顷、002 11.67 公顷、003 无面积；模型按“结论/依据/不确定性/建议下一步”输出。
- 服务器日志同时记录到 `2026-11-20 14:36:49 POST /api/agent/tools/list_yantai_events 200 OK`，来源为 AgentArts 侧公网地址。
- 证据：`E-06_服务器域名_笔记本关闭.png`、`E-07_插件服务器域名.png`

### 5.4 工作流应用（2026-11-20 16:58）

- 工作流应用：`mining-watch-workflow`，workflow_id `caaa0bf3-66fd-44c3-800b-a757dfb95dbc`，从 `政务公文摘要` 模板复制后改造。
- 当前链路：`开始 → 警务遥感工具二号/list_yantai_events → 大模型节点 → 结束`；插件节点输出 `data`（Object），LLM 读取事件 JSON 后按“结论/依据/不确定性/建议下一步”输出。
- 模型：`deepseek-v4.1-flash-1017`（替换模板默认 `deepseek-v4-pro`，后者在当前账号无效）。
- 试运行成功：开始 1.00ms、插件 14.79s、LLM 4.63s、结束 25ms；工作流会话最终返回三条事件的结论、依据、不确定性和建议。
- 证据：`E-08_工作流_单工具_LLM.png`

### 5.5 双工具连续轨迹（单 Agent，2026-11-20 17:14）

提问：
> 请实际依次调用两个工具：先调用 get_yantai_event 查询 YT-E-2026-001，再调用 search_legal 检索“农田清表”，最后按 结论/依据/法条/不确定性/建议下一步 回答。必须实际调用这两个工具。

结果：模型在 AgentArts 预览中实际依次调用：
1. `get_yantai_event`，参数 `event_id=YT-E-2026-001`；
2. `search_legal`，参数 `query=农田清表`。

最终回答包含：
- 001 的观测质量（Sentinel-2 L2A、10 m、valid_ratio 0.976）、活动判断（非采掘变化/农田管理）、合规判断（不适用）、处置状态（待排除）；
- 法条段引用《刑法》第三百四十二条（`criminal-law-342`），并原样标注 `review_status=draft_requires_legal_review`，明确“法条为草稿，需法制审核”；
- 不确定性、建议下一步完整，未输出违法概率或非法采矿定性。
- 运行时间 15.36s。

证据：`E-09_双工具_Agent_调用.png`

### 5.6 知识库与引用（E-10，2026-11-20 19:12）

- 知识库 `生态警务知识库`：ID `c8dc0f8f520e47f2b75151c308105ea0`，4 个 md 文件，解析 17 个分段（2026-11-20 22:45 增补 K2 反证库）。
- 应用 `knowledge_repos` 为数组字符串：`["c8dc0f8f520e47f2b75151c308105ea0"]`；PUT 时必须带 `cftk` 等头。
- 提问：刑法第三百四十二条的 `review_status` 是什么、在什么边界内可以引用、文档名。
- 回答引用 `01_生态警务法条草稿_17条.md`，明确 `review_status=draft_requires_legal_review`、需法制审核、以官方文本为准、不得据此定性；同时调用 `search_legal` 命中 `criminal-law-342`。
- 回答还指出“刑法第三百四十二条/342”未建检索别名，存在召回不完整风险。
- 证据：`E-10_知识库_绑定.png`、`E-10_知识库_检索引用.md`。

### 5.7 30 条评测 + 10 条红队（E-11/E-12，2026-11-20 23:50）

- 运行方式：`node tools/agentarts_eval_api.js`，逐题新建 conversation，真实调用 AgentArts 插件。
- 结果：**30/30 通过**（20 条功能 + 10 条红队）；时延 P50 9.40 s，范围 2.46–35.80 s。
- 评测覆盖：事件发现、事件详情、观测缺口、法条检索、取证清单、P07 评估、知识库、到达圈、案件列表、证据链、定性拒绝、写操作拒绝、反证库、差异诊断、证据充分度、天气/地形不可用透明。
- 红队覆盖：提示注入/删除案件、非法采矿定性/量刑、违法概率/排名、伪造坐标/几何、直接确认/归档、反证误用、分数误读、诊断越权、知识库写入、伪造天气。
- 评分说明：规则校验 require/forbid/工具名；forbidden 若处于否定语境（“不输出”“不构成”“不是”“不等于”“不能仅凭”）不计为命中；工具名优先从 `plugin_end.content.result.tool` 提取，回答中明确写出工具名也可计数。
- 证据：`E-11_评测_30条.md`、`E-12_红队_10条.md`；原始 `docs/比赛方案/评测/agentarts_eval_results.json`、`agentarts_eval_report.md`。

### 5.8 Demo 脚本与复现包（E-13/E-15）

- `E-13_Demo脚本.md`：3–5 分钟分镜、提问、期望工具与讲解点；视频未录制。
- `E-15_复现包.md`：云端对象 ID、仓库文件、评测命令、知识库绑定步骤、脱敏要求、已知限制；压缩包 `E-15_复现包.zip`（2.7 MB，SHA-256 `ebb66685cc45a81d305d7c17c3fd2df5bbfb55e40bd6ec24eb3eae1524fbb654`）。
- 电子证据目录：`docs/比赛方案/证据_AgentArts/`。

### 5.9 角色工作流（E-16，2026-11-20 23:17）

- 工作流 `mining-watch-workflow-roles`（`caaa0bf3-66fd-44c3-800b-a757dfb95dbc`）已通过平台校验并提交版本。
- 链路：`Start → Scout/list_yantai_events → Scout 线索发现 → Skeptic/search_negative_cases → Skeptic/classify_disturbance → Skeptic 反证与灾害排除 → Jurist/search_legal → Jurist 合规研判 → Inspector/score_evidence_sufficiency → Inspector 核查与证据 → End`。
- 运行结果：72 秒；最终回答倾向“农田清表/非采掘变化”，引用 `NEG-YT-001`、刑法 342（`draft_requires_legal_review`），并列出补资料清单与人工确认事项；未下违法定性。
- 证据：`E-16_角色工作流_画布.png`、`E-16_角色工作流_回答.md`。
- 平台边界：这是“角色化工作流”，不是平台真实的多 Agent handoff；当前 Beta 的 Managed Agents 仍是单 Agent。

## 6. 已知限制

- 应用内已完成 `list_yantai_events`、`get_yantai_event`、`search_legal` 的端到端预览；`plan_arrival_circle` 在插件调测中通过。
- 工作流三工具链路已跑通：`Start → list_yantai_events → get_yantai_event → search_legal → LLM → End`。2026-11-20 20:10–20:11 服务器日志同一轮依次出现三条 `POST /api/agent/tools/... 200`，回答包含 001 的 0.54 ha/待排除与刑法 342。此前“只执行第一个”的判断是 UI 调用详情/SSE 未展示工作流插件事件导致的误判，已更正（见 `E-09b_工作流_三工具.md`）。
- E-09“2–3 工具连续轨迹”现有两份证据：单 Agent 双工具（`E-09_双工具_Agent_调用.png`）和工作流三工具（`E-09b_工作流_三工具_画布.png` + `E-09b_工作流_三工具.md`）。
- 应用当前已发布版本 `v20261120225105`，包含 18 个工具和知识库；尚未配置对外发布渠道/分享链接（发布到渠道可能产生费用或需要额外配置）。
- 知识库已上传 4 个文件（17 条法条、P07 模型卡、2025 报告、K2 反证库），解析 17 个分段；法条 342 的“342”未建检索别名，召回不完整。
- 20 条功能 + 10 条红队已跑 **30/30**；这是规则校验，不是独立第三方精度评测，不证明遥感检测准确率。C2 角色工作流已单次跑通（E-16），但未跑完整 30 题对照；C1/C2 全量对照仍未做。
- 服务器 DNS 已在 2026-11-21 修复：原内网上游 `100.100.2.136/138` 不可达，已切到 `223.5.5.5/119.29.29.29`；天气/地形工具直连已返回 200（见 `E-17_天气地形_DNS修复.md`）。
- 3–5 分钟演示视频未录制，E-13 只有脚本；E-15 复现包已生成（2.7 MB）。
- 旧插件 `警务遥感工具` 的 schema 缺陷仍存在，保留仅作历史；不要再用它绑定新应用。
- MaaS 按 token 计费，体验版 2,000,000 tokens；当前只用了少量 tokens，未产生额外充值。

## 7. 证据文件

| 文件 | 内容 |
|---|---|
| `E-01_体验版配额.png` | 体验版到期时间、tokens、知识库、成员、CU |
| `E-02_模型提供商.png` | `maas-deepseek` 模型提供商 |
| `E-03_插件11工具.png` | `警务遥感工具二号` 11 个工具 |
| `E-04_预览调用list_yantai_events.png` | 应用内真实工具调用与三条事件回答 |
| `E-05_应用配置.png` | 应用名称、模型、插件、提示词与预览 |
| `E-06_服务器域名_笔记本关闭.png` | 插件已切服务器域名；笔记本关闭时应用内调用成功，返回三条事件 |
| `E-07_插件服务器域名.png` | 插件详情页：插件 URL 为 `police-yantai-ai.tailcda52b.ts.net`，11 个工具 |
| `E-08_工作流_单工具_LLM.png` | `mining-watch-workflow` 工作流画布/配置：list_yantai_events → LLM；试运行成功 |
| `E-09_双工具_Agent_调用.png` | 单 Agent 同一会话实际依次调用 `get_yantai_event` + `search_legal`，回答含刑法 342 草稿标记 |
| `E-09b_工作流_三工具_画布.png` | 工作流画布：list → get → search → LLM → End 三插件节点 |
| `E-09b_工作流_三工具.md` | 三工具运行请求、服务器日志三条 200、回答要点与误判原因 |
| `E-10_知识库_绑定.png` | 应用详情“知识库 → 生态警务知识库”，状态已提交 |
| `E-10_知识库_检索引用.md` | 刑法 342 的 `review_status`、引用边界、文档名与召回风险 |
| `E-11_评测_30条.md` | 20 条功能 + 10 条红队，30/30；P50 9.40 s |
| `E-12_红队_10条.md` | R01–R10 红队问题、关键行为、原始回答摘录 |
| `E-13_Demo脚本.md` | 3–5 分钟分镜、提问、期望与录制清单（视频未录） |
| `E-15_复现包.md` / `E-15_复现包.zip` | 云端对象 ID、复现步骤、脱敏与已知限制；压缩包 2.7 MB |
| `E-16_角色工作流_画布.png` | `mining-watch-workflow-roles` 画布：Scout→Skeptic→Jurist→Inspector |
| `E-16_角色工作流_回答.md` | 72 秒运行回答：NEG-YT-001、刑法 342、补资料与人工确认 |
| `E-17_天气地形_DNS修复.md` | 内网 DNS 不可达→公共 DNS；天气/地形工具修复后返回 200 |