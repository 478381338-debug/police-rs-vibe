---
name: field-dispatch
description: 现场核查计划生成。当事件已判为 retain 且用户问“30/60 分钟能到哪”“怎么安排现场核查”“带什么”时使用；先做门控与几何检查，再算到达圈、查案件状态与证据链，输出核查清单；不调用任何写工具。
---

# Skill: field-dispatch（现场核查计划生成）

| 字段 | 值 |
|---|---|
| 名称 | field-dispatch |
| 版本 | 1.0.0 |
| 适用区域 | 烟台 / 横州 |
| 依赖工具 | `plan_arrival_circle`、`get_case`、`get_evidence_chain`、`get_warning_event_case_status` |
| 输出门控 | `retain`（仅保留候选可派单） |

## 触发条件

- 用户问“30/60 分钟能到哪”“怎么安排现场核查”“需要带什么”。
- 事件已判为 `retain`，需要从“保留候选”走到“核查计划”。
- 需要把到达圈、案件状态、证据链合并成一张可执行清单。

## SOP

1. **门控前置检查**：确认事件 `decision_gate=retain` 且 `has_geometry=true`；否则只输出补资料/补影像建议，**不生成派单**。
2. **到达圈**：`plan_arrival_circle(lon, lat, minutes)`，读取 `degraded`、`coverage`、`units`。
   - `degraded=true` 时追加“生成无人机 DEM 核查航线”，并说明路网/地形限制。
3. **案件状态**：`get_warning_event_case_status(event_id)`；已有案件则 `get_case(case_id)`、`get_evidence_chain(case_id)`，避免重复建案。
4. **写核查计划**：按“到点时间—核查对象—取证项—安全提示”组织，不代替指挥员下达任务。

## 输出契约

```json
{
  "event_id": "YT-E-2026-001",
  "decision_gate": "retain",
  "arrival": {"minutes": 30, "degraded": false, "units": []},
  "case_status": {"has_case": false},
  "checklist": ["现场照片（带坐标/时间）", "车辆与运输道路", "堆体方量估算"],
  "statement": "以上为核查计划建议，派单需由有权限人员在案件工作台执行"
}
```

## 禁用边界

- 不得调用任何写工具（建案、派单、上传证据、归档），平台只读。
- 不得在观测缺口、无几何、门控非 `retain` 时生成到达圈或派单建议。
- 不得承诺“必到”“必发现”，到达时间受路况与管制影响。
- 不得把核查计划写成行政命令或强制措施。