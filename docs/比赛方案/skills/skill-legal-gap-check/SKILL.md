---
name: legal-gap-check
description: 法条草稿与资料缺口核对。当用户问“涉及哪些法条”“缺什么证据”“能不能立案”，或事件进入保留候选与现场核查前合规核对时使用；检索 17 条草稿法条（review_status=draft_requires_legal_review）、取证清单与管理范围，只输出可能适用的草稿与待补资料，不作定性。
---

# Skill: legal-gap-check（法条草稿与资料缺口核对）

| 字段 | 值 |
|---|---|
| 名称 | legal-gap-check |
| 版本 | 1.0.0 |
| 适用区域 | 烟台 / 横州 |
| 依赖工具 | `search_legal`、`get_legal_checklist`、`match_management_zones`、`score_evidence_sufficiency` |
| 输出门控 | `retain` / `need_more` |

## 触发条件

- 用户问“涉及哪些法条”“缺什么证据”“能不能立案”。
- 事件进入保留候选或现场核查前的合规核对。
- 需要把法条、取证清单、管理范围三者对齐时。

## SOP

1. **检索法条**：`search_legal(query)`，命中结果必须带 `review_status`；默认全部为 `draft_requires_legal_review`。
2. **取取证清单**：`get_legal_checklist(article_id|query)`，按法条来源列出取证项。
3. **核对管理范围**：`match_management_zones(lon, lat)`。
   - 返回 `available=false` 时，明确写“矿权/采砂许可/生态红线数据未接入”，不得推测是否在红线内。
4. **对齐缺口**：`score_evidence_sufficiency(event_id)` 的 `missing` 与清单逐项比对，形成“已有/待补/不适用”三列。
5. **生成草稿**：只输出“可能适用的法条草稿 + 待补资料”，不下定性结论。

## 输出契约

```json
{
  "event_id": "HZ-E-2026-001",
  "legal_drafts": [{"article_id": "criminal-law-343", "review_status": "draft_requires_legal_review", "why": ""}],
  "checklist": [{"item": "河道采砂许可证", "status": "missing|present|not_applicable"}],
  "zones_available": false,
  "statement": "法条为草稿，需法制复核；管理范围数据未接入，不作红线判断"
}
```

## 禁用边界

- 不得输出“构成犯罪/涉嫌犯罪”的确定性表述；只能写“如查实采掘行为，可能涉及……”。
- 不得跳过 `review_status`，不得把草稿法条当生效结论引用。
- `match_management_zones` 不可用时不得编造红线、矿权或许可结论。
- 不得把行政违法与刑事犯罪混为一句结论。