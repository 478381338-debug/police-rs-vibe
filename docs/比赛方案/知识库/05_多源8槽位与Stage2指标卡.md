# 多源 8 槽位架构与 Stage 2 / 模型门禁指标卡（v2.0）

- **doc_id**: `kb-multisource-8slots-v2`
- **适用范围**: 烟台生态警务多源遥感预警（陆地采矿 + 河道三目标）与广西横州跨区迁移验证
- **更新日期**: `2026-12-06`
- **口径声明**: 所有规则评分与排序分均为“未校准排序分”，禁止输出违法概率；缺失槽位或字段表示未取得，禁止补 0。

---

## 1. 多源 8 槽位（L1–L8）数据血缘与当前状态

| 槽位 ID | 名称与分辨率 | 来源与版本口径 | 当前关键产出与边界 |
|---|---|---|---|
| `L1_optical_change` | 光学谐波变化与蚀变层（10–20 m） | GEE `S2_SR_HARMONIZED` + CDSE `Sentinel-2 L2A`（已防 BOA offset 重复扣除） | 29 个陆地候选 + 300 个河道候选；已修复 `observed_at` 未来窗上界 |
| `L2_dynamic_lulc` | 动态土地覆盖与农田概率（10–20 m） | GEE `GOOGLE/DYNAMICWORLD/V1`（8 AOI 20 m 栅格 `dw_crops_prob.tif` + 29 对象统计） | 仅作 `N01/N02` 农田观测软降权（0.67），不硬删除候选项 |
| `L3_alphaearth_emb` | 年度卫星表征嵌入（10 m，64 维） | GEE `GOOGLE/SATELLITE_EMBEDDING/V1/ANNUAL` | 已有 `ae_cosine_dist` 与 64 维对象均值；`ae_mine_similarity` 待原型库启用 |
| `L4_sar_insar` | 微波极化与干涉形变（10–20 m） | ASF HyP3 `INSAR_GAMMA`（ASC 171 10 对，5.67 mm/yr） | 21/27 候选有 `F10_disp/F10_ccd`；单轨 LOS 且未做 GACOS/ERA5 大气校正 |
| `L5_terrain_dem` | 地形坡度与地形位置指数（20 m） | GEE COPERNICUS/DEM + 本地 SRTM 合并栅格（EPSG:32651） | 已回填全部 29 个陆地候选 `slope_deg`（1.18°–7.67°）与 `tpi` |
| `L6_history_night` | 历史老坑本底与夜光异常（~463 m） | NOAA VIIRS DNB 月度产品 | 空壳及未来日期已清理，待简化 `VIIRS`（`cf_cvg >= 3`）重入槽 |
| `L7_highres_verify` | 高分目视复核与亚米/米级切片（0.31–0.5 m） | Wayback 亚米前后对比目视核验（`labeling_queue_60.csv` / `verified_labels.csv` 已核验 `42` 条：`14` 正 `28` 负，`field_verified=0`） | 已解锁 **M1**；每事件 F07/GF `hr_factors.json` 仍待 `gscloud` 激活 L7 槽位 |
| `L8_permits_boundary` | 采矿权/采砂许可与生态红线边界 | 未接入（`available=false`） | 合规判断严格返回“暂不评估/缺资料”，严禁猜测无证 |

---

## 2. 河道三目标通道口径

- 覆盖河段：界河（`jiehe`）、五龙河（`wulonghe`）、大沽夹河（`dagujiahe`）。
- 最新运行（`as_of=2026-12-03`，`status=accepted`）：共 `300` 条河道候选，分为：
  - `sand`（河道采砂候选）：`31` 条（局部自适应 CFAR + 水体边界约束）
  - `encroach`（河道侵占/涉河扰动候选）：`218` 条
  - `water_anomaly`（水体浊度/光谱异常）：`51` 条
- 注意：`get_yantai_overview` / `list_yantai_events` 区分 `curated`（人工冻结算例 3 条）与 `active`（人工 3 条 + 当前生效发布 329 条），两类口径禁止混算。

---

## 3. Stage 2 谐波基线与双轨召回口径

- **参数包统一**：8/8 个烟台 AOI（`A_control`, `laizhou`, `longkou`, `mining_belt`, `penglai`, `penglai_core`, `qixia`, `zhaoyuan`）均已统一为 **9 波段 5 项 Huber/Talwar 稳健谐波基线**（20 m，EPSG:32651），校验 `0` 错误 `0` 警告。
- **三轨召回**：
  - 轨 1 `nrt_new`：新增扰动（经验贝叶斯收缩 `shrink_alpha=0.35`，`max_mad_percentile=75`）
  - 轨 2 `remining_s7`：无泄漏 `remining_zone` 内复采/扩边（地形门控 `slope>=6° OR |TPI|>=1.5 m`，`s7_min_area=5000 m²`）
  - 轨 3 `persistent_site`：年度存量矿场（`YT-007` 边界距 `67.1 m`，Top-1 召回 `1/1`）

---

## 4. 样本门禁（M0 / M1 / M2）定义

- **M0（物理机理与分模态规则期）**：`verified_count < 20` 或正/负样本任一类 `< 10`；严禁训练任何监督学习分类器，不报全市准确率/F1。
- **M1（小样本原型与正则化线性校准期，当前生效 ✅）**：`20 <= total < 100` 且正负各 `>= 10`（或 `field_verified < 30`）；当前 `verified_labels.csv` 已积累 **42 条** Wayback 亚米目视核验样本（`14 positive / 28 negative / 0 field_verified`），**已解锁 M1**。只允许收缩类原型与强 L2 逻辑回归，强制 Spatial Block CV（10 AOI 留一实测：`centroid` `PR-AUC 0.8204 / Top-20 0.7857`；`logistic` `PR-AUC 0.7556 / Top-20 0.7857`），仅用于候选排序与难负样本压制。
- **M2（物理约束 GBDT + 可解释双轨期）**：`total >= 100` 且 `positives >= 10`、`negatives >= 10` 且 `field_verified >= 30`（必须来自实地/无人机核查）；单调约束 GBDT + SHAP 与物理规则双轨并跑。

---

## 5. 广西横州跨区双样区（2024-11-07 → 2026-11-29 实测）

- 数据源：Earth Search `Sentinel-2 L2A`（10 m，已校验 `earthsearch:boa_offset_applied=true`）。
- `HZ-E-2026-001`（郁江河湾参考范围，163.7 ha）：`water_frac` 由 `0.2029` 变为 `0.2032`（`+0.0003`），水体 `NDTI` 由 `-0.3245` 变为 `-0.3971`（`-0.0726`），整体变化微弱，保持 `待核查/缺许可资料`。
- `HZ-E-2026-002`（茉莉花田负样本，27.3 ha）：`NDVI` 由 `0.6241` 升至 `0.7524`（`+0.1283`），`BSI` 由 `-0.0619` 降至 `-0.1936`（`-0.1317`），呈明显植被返绿特征，支持非采掘负样本排除口径。
