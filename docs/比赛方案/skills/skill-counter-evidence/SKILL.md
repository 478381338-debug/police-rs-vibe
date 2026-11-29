---
name: counter-evidence
description: 反证优先的排除工作法。当候选与农田清表、温室、道路/水利施工、自然灾害等负样本相似，或用户问“能不能排除”“以前类似情况怎么处理”时使用；先查静态反证库与已策展记忆，再回事件事实，输出 exclude/need_more 并写明待确认资料。
---

# Skill: counter-evidence（反证优先的排除工作法）

| 字段 | 值 |
|---|---|
| 名称 | counter-evidence |
| 版本 | 1.0.0 |
| 适用区域 | 烟台 / 横州 |
| 依赖工具 | `search_negative_cases`、`retrieve_similar_feedback_cases`、`get_yantai_event`、`get_terrain_context` |
| 输出门控 | `exclude` / `need_more` |

## 触发条件

- 候选变化与已知负样本形态相似（农田清表、温室、道路/水利施工、自然灾害）。
- 用户问“能不能排除”“有没有可能是农事”“以前类似情况怎么处理”。
- 复核阶段需要给出“不立案/待排除”的理由链。

## SOP

1. **静态反证库**：调用 `search_negative_cases(query, top_k=3)`，按 `features`、`confusers`、`exclusion_rule` 对齐当前事件。
2. **经验记忆**：调用 `retrieve_similar_feedback_cases(query, region, top_k=3)`，优先使用 `source=episodic_memory` 且 `verdict=excluded` 的已策展记忆。
3. **回到事件事实**：调用 `get_yantai_event(event_id)` 核对面积、形态、时相、周边地类，逐条对照反证规则。
4. **地形/水系佐证**（可选）：`get_terrain_context`，排除“河道行洪/洲滩自然出露”等解释。
5. **写排除条件**：即使倾向排除，也要写明“还需哪份资料确认”，例如承包合同、农事记录、施工许可、水利调度记录。

## 输出契约

```json
{
  "event_id": "YT-E-2026-002",
  "counter_evidence": [{"source": "static_kb|episodic_memory", "title": "", "rule": ""}],
  "exclusion_rule": "条田边界规则；无坑口/堆场/运输道路",
  "missing_confirmation": ["承包与农事记录", "逐景影像"],
  "decision_gate": "exclude",
  "statement": "建议核实资料后排除，不按非法采矿立案"
}
```

## 禁用边界

- 不得把“相似负样本”直接当成“本案已排除”；必须写资料确认条件。
- 不得引用未激活或已停用的记忆版本；`active=0` 的记忆只能出现在“历史参考”里。
- 不得用反证库替代现场核查记录或行政机关认定。