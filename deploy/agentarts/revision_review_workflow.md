# 更正追溯工作流（AgentArts）配置基线

2026-12-14　·　对应方案：`outputs/比赛方案/真实影像前端与AgentArts更正追溯_20261214/前端真实影像展示与AgentArts更正追溯方案.md` 第 3 节

本文件是**未部署**的契约基线：固定输入/输出字段与工具调用约束，供后续在获授权的隔离发布实例上建工作流。没有真实更正样本前，正向验证保持“待样本”。

## 1 开始节点

契约：`inputs`（`POLICE_AGENT_RUNTIME_WORKFLOW_CONTRACT=inputs`）。

| 字段 | 来源 | 说明 |
|---|---|---|
| `query` | 业务端写入 | 复核员原话，只用于理解与解释 |
| `scope_state` | 业务端 | 固定 `confirmed`；未确认范围不得进入工具节点 |
| `scope_ref` / `context_ref` | 业务端 | 同一次执行的短期只读任务引用（`ctx_…`），由受限 MCP 解析回原操作人；不接受前端自填普通 `scope_ref` |
| `region_alias` | 业务端 | `yantai`；不得由模型改写 |
| `business_run_id` | 业务端 | 业务批次，与云端运行号分开 |
| `release_id` | 业务端 | 发布版本 |
| `change_ref` | 业务端 | 本次更正编号；工具节点只能用它，不得让模型猜 |
| `as_of` | 业务端 | 取更正 `available_at`，不由前端任意填写 |
| `request_ref` | 业务端 | 每次追溯唯一；贯穿工具回执与结束节点 |

## 2 节点顺序

1. **范围校验节点（代码节点）**：`scope_state != confirmed` 或 `context_ref` 为空 → 直接结束，返回 `verification.ok=false`、`reason=tool_not_executed`，不进入模型。
2. **工具节点（双轨：受限 MCP 或 HTTP 请求节点绕过）**：`POST /api/mcp/review`（路径以 `app/mcp_http.py` 的 `REVIEW_PATH` 为准），方法 `tools/call`：
   - `name=review_revision_facts`
   - `arguments={context_ref, request_ref}`
   - 映射输入：`context_ref ← context_ref`，`request_ref ← request_ref`
   - **平台缺陷绕过基线**：2026-12-14 实测控制台 MCP 节点存在运行时忽略 `inputs[].value` 传空串的平台缺陷；当需要不依赖租约降级完成严格参数传透时，使用 `deploy/agentarts/workflow_nodes_http_fallback.json` 中的 `http_request` 节点直接 POST 同一个 JSON-RPC `tools/call` 载荷并绑定 `${N0.context_ref}` / `${N0.request_ref}`。
   - 失败、超时、空回执：结束节点返回 `verification.ok=false`、`violations=["tool_failed"]` 或 `["tool_not_executed"]`；**不得**输出“0 条受影响”。
3. **解释节点（大模型）**：只接收工具回执白名单字段（`assessment/coverage/decisions/receipt_id/snapshot_digest`）与 `query`。要求：
   - 不生成事件号、图斑号、像元数或受影响清单；只能引用回执中的 `event_id/fact_ids`；
   - 动作只能从回执的 `allowed_actions` 中选；
   - 输出 JSON：`{"review":{"support_refs":[],"counter_refs":[],"suggested_action":"","explanation":"","missing":[]}}`；
   - 回执缺项时写“待补”，不得推断可沿用。
4. **结束节点**：按结构化字段返回；未知值为空：
   `request_ref`、`change_ref`、`scope{region,business_run_id,release_id,event_count}`、`items[]`（每项含 `event_id/fact_ids/assessment/affected_cell_count/requires_human/allowed_action/card_id/gap_id/plan_id`）、`missing[]`、`citations[]`、`explanation`、`verification{tool_executed,ok,violations}`。

## 3 业务端核对（不放进提示词）

- 业务端先用 `material_impact.explain_revision` 从真实引用记录算出预期结果，再调用本工作流；
- 返回后由 `app/review_chain.py::_verify_tool_receipts` 比对工具回执与预期：事件集合、`assessment`、`affected_cell_count`、`change_id`；
- 验收通过条件：`execution_env=agentarts_workflow` 且 `verification.ok=true`；`HTTP 200`、只有追问、控制台预览、本地委托均不算云端成功；
- 任何工具未执行、失败、结果缺页或与预期不一致，`status` 分别记为 `tool_not_executed`、`cloud_mismatch`、`failed`，原样保存，不静默改用本地答案。

## 4 运行标识

一次正向验证需同时记录并分列：业务批次 `business_run_id`、发布版本 `release_id`、前端请求号 `request_ref`、平台运行号 `run_id`、工具回执号 `receipt_id`、范围摘要 `scope_digest`。不得用 `trace_id` 或 `task_id` 冒充业务批次。

## 5 验收状态

| 项 | 状态 |
|---|---|
| 本地链路（`local_delegated`） | 已实现，测试 `tests/test_revision_review.py` |
| 云端工具未执行/失败阻断 | 已实现（`review_chain` 核对），云端实调待样本 |
| 真实更正正向追溯 | **待样本**：需先取得一笔真实且可算的更正（见方案 3.2） |
| 隔离实例部署 | 未发起；涉及云端权限、实例与费用，另行授权 |
