# Skills 目录（AgentArts 领域工作法）

MCP 是“原子手脚”，Skill 是“领域工作法的 SOP”，多 Agent 是“协同组织架构”。三者关系：

```
用户目标
  └─ 多 Agent 黑板（Orchestrator / Scout / Skeptic / Jurist / Inspector / Critic）
       ├─ Skill：决定“按什么顺序、用什么标准”做判断
       └─ MCP 工具：提供只读事实（事件、法条、反证、到达圈、案件、记忆）
```

## 六个 Skill

| Skill | 解决的问题 | 关键门控 |
|---|---|---|
| [change-detection](skill-change-detection/SKILL.md) | 影像对里到底有没有新变化、变化层是否可用？ | `retain / need_more / exclude / gap_stop` |
| [disturbance-triage](skill-disturbance-triage/SKILL.md) | 变化是采掘、农事、施工还是自然？ | `retain / need_more / exclude / gap_stop` |
| [counter-evidence](skill-counter-evidence/SKILL.md) | 能否排除？以前类似情况怎么处理？ | `exclude / need_more` |
| [legal-gap-check](skill-legal-gap-check/SKILL.md) | 涉及哪些法条草稿、缺哪些资料？ | `retain / need_more` |
| [field-dispatch](skill-field-dispatch/SKILL.md) | 要不要去现场、怎么去、带什么？ | 仅 `retain` |
| [review-plan](skill-review-plan/SKILL.md) | 有限影像名额与内业工时下如何排班补查？ | `retain / need_more` |

## 统一约定

- 所有 Skill 只调用 [只读工具](../../../app/agent_tools.py)（`TOOL_SPECS` 中 28 个，全部 `readOnlyHint=true`）。
- 所有法条必须携带 `review_status="draft_requires_legal_review"`。
- 所有输出必须包含 `decision_gate` 与“未校准/需法制复核”声明。
- 观测缺口（`observation_status=gap`）直接 `gap_stop`，不进入定性、法条、派单。

## 与 AgentArts 的对接

云端 AgentArts 通过 Streamable HTTP MCP 接入本地只读工具（`POST /api/mcp`），
Skill 文本作为提示词/工作流节点说明挂载；本地多 Agent 编排器
（`app/agent_orchestrator.py`）是同一套 SOP 的可复现实现，用于离线演示与消融评测 C4。