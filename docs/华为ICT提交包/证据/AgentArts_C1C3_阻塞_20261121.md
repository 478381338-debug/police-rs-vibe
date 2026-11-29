# AgentArts C1/C3 实跑阻塞记录（2026-11-21）

## 结论

- C1（单 Agent + 工具）与 C3（工作流 + 知识库）本轮**未完成**。
- 原因不是应用配置或插件工具错误，而是华为云账号欠费/配额限制：控制台顶部持续显示“您的账号已欠费，无法正常购买和使用按需计费云服务，请您尽快充值。去充值”。
- 所有平台模型调用在进入插件前即失败，没有工具调用记录。

## 复现与错误

- 会话 API：`POST /agentarts/v1/studio/agents/59cdce29-5071-4103-9dbf-c539540b97d9/conversations/{uuid}`
- SSE 返回 `event=error`：

```
Execution error, error code：103004
Failed to call model, root cause=[100025]Model request error:
{"error_code":"AgentArts.02501024", ...}
```

- 分别切换以下模型均失败，排除单模型故障：
  - `glm-5.3`（`maas-0399cd62-6e0d-463f-bccc-a154387c074b`）
  - `openpangu-2.1-pro`（`maas-a6ea783f-678f-4099-ac9b-5cd3e4d4529d`）
  - `openpangu-2.0-pro`（`maas-ab67069c-d5dc-4183-9b59-6dd98b5fe8c9`）
- 同一应用在前一日（2026-11-20）曾成功运行 30 题；2026-11-21 首次调用新工具成功后，后续调用开始全部失败。

## 截图

- `截图_新界面/08_控制台_欠费横幅.png`：控制台总览顶部欠费提示。

## 未做与禁止表述

- 不用 `docs/比赛方案/评测/agentarts_eval_results_30.json`（2026-11-20，18 工具 + 知识库）冒充本轮 C3。
- 不把 C2 本地 30/30 冒充 C1 或 C3。
- 欠费解除、运行时实例部署完成后，按 `06_评测与红队.md` 的同一题集补跑 C1/C3。
