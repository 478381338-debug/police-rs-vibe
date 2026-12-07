---
name: change-detection
description: 卫星影像变化检测筛查。当用户问“有没有新变化”“这片裸地是不是扩大了”“新影像和上期比变了什么”“帮我做变化检测/变化监测”，或事件出现新增裸化、堆体、坑口、图斑扩张时使用；按影像对有效性→变化层→形变→反证→环境佐证输出 retain/need_more/exclude/gap_stop 门控。只读取平台已有变化层，不在对话里凭空估算图斑。
---

# Skill: change-detection（卫星影像变化检测筛查）

| 字段 | 值 |
|---|---|
| 名称 | change-detection |
| 版本 | 1.0.0 |
| 适用区域 | 烟台 P07 试点 / 章丘样区 |
| 依赖工具 | `get_yantai_event`、`list_yantai_events`、`classify_disturbance`、`score_evidence_sufficiency`、`search_negative_cases`、`get_weather_window`、`get_terrain_context` |
| 输出门控 | `retain` / `need_more` / `exclude` / `gap_stop` |

## 触发条件

- 用户问“有没有新变化”“和上期影像比变了什么”“这片裸地/堆场是不是扩大了”。
- 事件出现新增裸化、堆体、坑口、图斑扩张，需要判断变化是否成立。
- 新影像到访后，需要决定是否进入扰动判读或现场核查。

## SOP

1. **确认影像对**：调用 `get_yantai_event`，读取 `observed_at` / `baseline_at` / `window` 与 `quality`。
   - `observation_status` 为 `gap`，或 `observed_at`/`baseline_at` 缺失：输出 `gap_stop`，只说明缺哪一期影像。
   - `quality.valid_ratio` 偏低或 `cloud_pct_now` 偏高：降级为 `need_more`，写明云量与有效像元比例。
2. **确认变化层存在**：读取 `area_ha`、`rule_score`、`score_label`、`dynamic_world`、`source_type`。
   - 没有变化层（`area_ha` 为空且无 `s2_change` 来源）：输出 `gap_stop`，说明“平台尚未产出该期变化层”，**不得估算面积或坐标**。
3. **合并形变证据**：读取 `insar` 与 `insar_context` 的 `unit`、`baseline_days`、`orbit_direction`、`caveat`。
   - 只按 `unit` 表述（如 LOS 年化速率），不得写成“垂直沉降 X 毫米”。
4. **反证检索**：调用 `search_negative_cases(query=事件标题或地类, region=区域)`，并读取事件 `counter_evidence`。
   - 命中农田清表、温室、道路/水利施工、自然灾害等负样本时，必须逐条写入输出。
5. **环境佐证**：有中心点时调用 `get_weather_window` 与 `get_terrain_context`；无中心点则注明“未做环境佐证”。
6. **判读与门控**：调用 `classify_disturbance(event_id)` 与 `score_evidence_sufficiency(event_id)`，按四门控输出：
   - 变化成立且有采掘迹象 → `retain`（转现场核查）；
   - 变化成立但影像/资料不足 → `need_more`；
   - 强反证成立 → `exclude`（写“建议核实资料后排除”）；
   - 影像对或变化层缺失 → `gap_stop`。

## 输出契约

```json
{
  "event_id": "YT-E-2026-001",
  "image_pair": {"baseline_at": "2025-11-02", "observed_at": "2026-05-18", "valid_ratio": 0.93},
  "change_layer": {"available": true, "area_ha": 12.4, "rule_score": 61, "label": "疑似新增裸地"},
  "insar": {"unit": "mm/year", "baseline_days": 12, "caveat": "单轨 LOS 位移"},
  "counter_evidence": [],
  "evidence_sufficiency": 62,
  "decision_gate": "retain|need_more|exclude|gap_stop",
  "missing_materials": [],
  "statement": "只描述影像与资料事实，不做违法定性"
}
```

- 必须写明“证据分未校准，不是违法概率”。
- 必须区分“影像变化”与“地表扰动成因”，不得把前者直接写成后者。

## 禁用边界

- 无变化层时不得给出图斑面积、周长、坐标或“扩大 X 亩”。
- 不得用单一指数（NDVI/BSI/NDBI）、单一景、单张公开底图作为独立证据。
- 不得把 InSAR 的 LOS 年化速率写成垂直沉降，也不得用形变单独证明地下开采。
- 不得把目标检测框（挖掘机/卡车/堆场）当作独立违法证据。
- 不得跨区域套用阈值（烟台 P07 与章丘格网参数不同）。
- 不得输出“违法概率”“构成非法采矿罪”“判几年”。
- `gap_stop` 时不得继续给判读结论或派单建议。