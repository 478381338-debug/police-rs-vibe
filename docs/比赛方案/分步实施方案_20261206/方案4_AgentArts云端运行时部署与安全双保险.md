# 方案 4：AgentArts 云端运行时部署与安全双保险方案

- **优先级**：`P0`（第 1–4 天优先落地，直接决定现场演示与云端评测真实性）
- **所属总纲**：[00_实施总纲与阶段路线图.md](file:///F:/警务遥感/docs/比赛方案/分步实施方案_20261206/00_实施总纲与阶段路线图.md)
- **核心目标**：严格区隔并打通 **Studio 预览态**、**已发布 Runtime** 与 **本地多智能体回退（`local_multi`）** 三种执行路径；对齐低代码 Runtime 请求协议与超时机制；修复云端命中时绕过安全拒答与审计溯源的漏洞，并在前台与后台全链路显式呈现降级/停机状态。

---

## 一、现状问题与代码精确证据

结合 [警务遥感项目优化方案.docx](file:///F:/警务遥感/outputs/赛题2复核_20261206/警务遥感项目优化方案.docx)（第 12、13 节）与后端代码核查，当前云端智能体集成存在 5 个核心隐患：

1. **三套环境混淆与协议/鉴权不透明**：
   - 目前同时存在 Studio 控制台预览（`C3` 仅跑通 `18/45` 题，`17/18=94.4%`）、AgentArts 已发布 Runtime，以及本地 `local_multi` 回退（`C4` 跑通 `45/45`，`P50 0.016 s / P95 0.344 s`）。
   - 在 [agent_orchestrator.py](file:///F:/警务遥感/app/agent_orchestrator.py#L126-L194) 中，`_remote_chat()` 仅针对 `iam` 模式构造 `messages` 载荷，其余模式默认 POST `/chat`，尚未完整对齐 AgentArts 已发布低代码 Runtime 所需的 `query`/`inputs`、认证请求头及 `run_id` 透传格式，易引发静默失败或触发未标明的本地回退。
2. **默认 `20 s` 超时与入口计时错位**：
   - [agent_orchestrator.py](file:///F:/警务遥感/app/agent_orchestrator.py#L140-L185) 中 `_remote_chat()` 默认 `timeout=20` 秒，而外层接口 [agent_api.py](file:///F:/警务遥感/app/agent_api.py#L1225-L1235) `@router.post("/chat")` 异步等待上限为 `timeout=45` 秒。
   - 实际 `C3` 预览 `18` 题中有 `10` 题耗时超过 `20 s`（中位 `20.785 s`、分位 `26.000 s` / `27.35 s`），若保留 `20 s` 超时会导致正常多步工具推理被腰斩。
   - 更严重的是，[agent_orchestrator.py](file:///F:/警务遥感/app/agent_orchestrator.py#L735-L745) 中 `consult()` 先在 `736-740` 行调用 `_remote_chat()`，直到 `741` 行才开始 `started = time.monotonic()` 计时，导致日志与接口统计丢失全部远端网络和平台推理耗时。
3. **云端成功响应直接绕过安全拒答门禁**：
   - 在 [agent_orchestrator.py](file:///F:/警务遥感/app/agent_orchestrator.py#L735-L780) 中，`consult()` 一旦收到 `remote_resp is not None` 即提前返回，跳过了 `776` 行的 `_safety_refusal()`（越权/高风险执法确认拦截、敏感信息脱敏及 RBAC 校验）。这意味着同一条危险越权指令在本地被拒答，切到云端后却可能直接放行输出。
4. **降级与停机静默伪装**：
   - 当远端返回 `401` 鉴权失效或超时时，前端及回答体未能显式标注 `"本地回退（local_multi）"` 或 `"已停止（gap_stop）"`，易让评委与办案人员误判当前执行引擎身份。
5. **公网入口权限收敛需求**：
   - 公网站点 `https://police-yantai-ai.tailcda52b.ts.net`（`47.95.141.225:8080`）当前由 `/__gate` 口令页防护，需固化生产级口令轮换、工具鉴权与敏感元数据脱敏检查。

---

## 二、分步实施计划

### 第 1 步（第 1–2 天）：厘清三套运行环境与低代码 Runtime 协议抓包对齐
1. **显式隔离环境标识**：
   - 定义规范枚举字段 `execution_env`：`agentarts_runtime`（已发布 Runtime）、`agentarts_studio_preview`（控制台调试态）、`local_multi`（本地多智能体编排）、`stopped_fail_safe`（熔断停机态）。
   - 所有接口返回、前端状态徽章（[agent 页面](file:///F:/警务遥感/app/agent_api.py)）与评测 JSON 中强制携带该枚举，禁止混写。
2. **对齐 AgentArts Runtime 请求/响应映射**：
   - 核实 AgentArts 已发布应用的具体 Endpoint、IAM/Token 鉴权头与参数契约（如 `inputs` / `query` / `session_id` / `stream` 或异步轮询），在 `_remote_chat()` 中单独实现规范化适配分支并提取平台返回 `run_id`、真实调用工具列表 `tool_trace` 与状态码。

### 第 2 步（第 2–3 天）：重构 `consult()` 时序与安全双保险拦截
1. **修正入口计时边界**：
   - 将 `started = time.monotonic()` 移至 `consult()` 函数最入口（进入安全前置检查与调用 `_remote_chat()` 之前），同时记录 `remote_latency_ms` 与 `total_latency_ms` 两项耗时指标。
2. **打通合理远端超时与外层契约**：
   - 将 `_remote_chat()` 默认超时从 `20 s` 提升至 `40 s`（或可配置环境变量，严格低于外层 `/chat` 的 `45 s` `wait_for` 熔断上限并预留 `5 s` 兜底处理与序列化时间）；若需支持长链复核，可同步评估流式心跳或外层上限调优。
3. **落地面向云端与本地的“安全双保险”**（前置 + 后置）：
   - **前置检查（Before Remote）**：在发往 AgentArts 前先执行 `_safety_refusal()`、越权写操作检测（如直接发起立案、下发强制执法文书、导出敏感身份证/手机号等）与角色权限（RBAC）判断；命中即原地硬拒答（不消耗云端额度，不透传越权意图）。
   - **后置审查（After Remote）**：即使远端 `_remote_chat()` 正常返回，仍必须经过统一后置出口过滤器：执行敏感字段脱敏、二次禁区合规核对、缺失字段结构化校验，以及强制附着溯源卡片，彻底消除 `remote_resp` 早退绕过问题。

### 第 3 步（第 3–4 天）：明确降级显式提示、5 阶段工作流溯源与公网加固
1. **401 / 超时显式状态机**：
   - 远端出现 `401/403`、连接拒绝或超 `40 s` 失败时，根据策略二选一：
     - **受控降级模式**（需配置明确允许）：回答顶部及前端界面醒目标注黄色警示 `"已触发本地回退（local_multi）：云端 Runtime 不可用 [原因码]"`。
     - **严格验证/比赛实机模式**：直接显式返回红色阻断状态 `"已停止（stopped_fail_safe）"`，绝不伪装成云端成功结果。
2. **补全 5 阶段推理决策与全链路审计字段**：
   - 保证每条 Agent 回复都能解释“为什么继续或中止”，覆盖 5 阶段：
     `① 锁定对象 -> ② 质量检查（命中异常即 gap_stop） -> ③ 反证复核（证据冲突/不足触发 need_more） -> ④ 选择补证（MCP 工具按需调取） -> ⑤ 人工处置四态（待核验 / 转立案线索 / 退回补证 / 排除误报）`。
   - 统一输出标准审计结构：`run_id`、事件键（`event_key`）、`tool_call_id`、引用字段路径（`field_path`）、数据源版本（`source_version`）、时间窗（`window`）与缺失项清单（`missingness`）。
3. **公网口令与访问网关加固**：
   - 赛前更换 `/__gate` 访问口令并禁止口令明文入库或写入代码注释；检查 Tailscale Funnel / `47.95.141.225:8080` 暴露面，确保除 `/api/health` 基础探活外，所有数据/案例/对话接口均受会话 Cookie 与角色校验保护。

---

## 三、验收标准与回归测试

- **安全双保险测试**：分别在 `local_multi` 态与模拟 `remote_resp` 正常返回（但含越权写操作或伪造 PII 字段）两种场景下调用 `consult()`，确认均被前置或后置 `_safety_refusal()` 准确拦截并记录审计事件。
- **计时与超时测试**：构造延迟 `25 s` 的模拟 Runtime 响应，`consult()` 必须成功完成且 `latency_ms >= 25000`；构造 `401` 和 `42 s` 超时响应，验证结果严格带出 `"本地回退"` 或 `"已停止"` 显式标记。
- **云端 Runtime 实测**：在 `agentarts_runtime` 真实发布环境下跑通核心 5 阶段流转与 `run_id`/`tool_call_id` 审计回传，不依赖控制台预览截屏替代 Runtime 验收。

---

## 四、风险与回滚边界

- **主要风险**：若华为云 AgentArts Runtime 当日接口协议变更或公网网络抖动导致延迟 > `40 s`，直接开启严格停机可能导致现场互动中断。
- **预案边界**：代码通过明确开关区分 `strict_cloud_only`（评测用，失败即报错停止，严禁混入本地结果污染分数）与 `demo_with_visible_fallback`（演示容灾用，允许回退但前端强制弹窗高亮显示 `local_multi` 回退标识）。

---

## 五、实施状态（2026-12-06）

- **代码与回归**：已完成。新增 `app/agent_runtime.py`，重写 `run()` 时序与安全双保险，前端四态徽章/回退横幅/溯源卡片，评测 runner 写入 `execution_env`；13 项专项回归 + 40 项 Agent 回归通过。
- **生产部署**：已部署 `agent_runtime.py`、`agent_orchestrator.py`、服务器侧补丁版 `agent_api.py`、`agent.js/css`，冒烟通过；`/__gate` 口令已轮换并验证。
- **未完成**：已发布 Runtime 实机验收仍被 IAM Token 阻塞（C1 `401`）；已交付 `scripts/probe_agentarts_runtime.py`，未用 Studio 预览替代 Runtime 验收。
- **详细证据**：[实施记录_方案4_20261206.md](file:///F:/警务遥感/docs/比赛方案/分步实施方案_20261206/实施记录_方案4_20261206.md)
