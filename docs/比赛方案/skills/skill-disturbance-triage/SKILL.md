---
name: disturbance-triage
description: 变化扰动三段式判读。当出现新增裸化、堆体、坑口、洲滩出露等变化候选，或用户问“这是什么变化”“像不像采砂/采矿”“要不要去现场”时使用；按观测→规则判读→证据充分度→环境佐证输出 retain/need_more/exclude/gap_stop 门控。
---

# Skill: disturbance-triage（变化扰动三段式判读）

| 字段 | 值 |
|---|---|
| 名称 | disturbance-triage |
| 版本 | 1.0.0 |
| 适用区域 | 烟台 P07 试点 / 横州郁江样区 |
| 依赖工具 | `get_yantai_event`、`classify_disturbance`、`score_evidence_sufficiency`、`get_weather_window`、`get_terrain_context` |
| 输出门控 | `retain` / `need_more` / `exclude` / `gap_stop` |

## 触发条件

- 出现新的变化候选（新增裸化、堆体、坑口、洲滩出露），需要判断“是不是采掘活动”。
- 用户询问“这是什么变化”“像不像采砂/采矿”“要不要去现场”。
- 同一事件同时出现采掘迹象与农事/施工/自然解释，需要做鉴别诊断。

## SOP

1. **先看观测，再看变化**：调用 `get_yantai_event`，确认 `observation_status`、`observed_at/baseline_at`、`quality.valid_ratio`。
   - `observation_status` 为 `gap` 或几何为空：直接输出 `gap_stop`，不进入活动定性。
2. **规则判读**：调用 `classify_disturbance(event_id)`，读取 `decision`、`hypotheses`、`counter_evidence`。
3. **证据充分度**：调用 `score_evidence_sufficiency(event_id)`，记录分值（0–100）与缺失项。
4. **环境佐证**（有中心点才做）：
   - `get_weather_window`：确认时相窗口内是否有云/雨干扰；
   - `get_terrain_context`：确认坡度、水系距离是否支持采掘/堆砂解释。
5. **给出门控**：
   - 强反证（农田形态、施工许可、自然灾害）→ `exclude`（需资料确认后排除）；
   - 采掘迹象成立但资料缺失 → `retain`（保留候选，转现场核查）；
   - 仅有部分迹象、证据不足 → `need_more`（先补资料/影像）；
   - 观测缺口 → `gap_stop`。

## 输出契约

```json
{
  "event_id": "YT-E-2026-001",
  "observation_status": "valid|degraded|gap",
  "hypotheses": [{"label": "采砂", "support": [], "against": [], "missing": []}],
  "evidence_sufficiency": 62,
  "decision_gate": "retain|need_more|exclude|gap_stop",
  "missing_materials": [],
  "statement": "只描述影像与资料事实，不做违法定性"
}
```

- 必须写明“证据分未校准，不是违法概率”。
- 必须列出至少一条反证或“无反证”的说明。

## 禁用边界

- 不得输出“违法概率”“构成非法采矿罪”“判几年”。
- 不得在 `observation_status=gap` 时给出活动结论或派单。
- 不得用单一指数、单一景、单张公开底图作为独立证据。
- 不得把 `exclude` 写成“已排除案件”，只能写“建议核实资料后排除”。