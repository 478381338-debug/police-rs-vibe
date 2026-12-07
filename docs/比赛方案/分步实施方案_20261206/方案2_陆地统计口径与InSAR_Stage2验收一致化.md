# 方案 2：陆地统计口径与 InSAR / Stage 2 验收一致化方案

- **优先级**：`P0`（陆地统计口径与快照日期修复，第 1–4 天）+ `P1`（Stage 2 谐波基线与 InSAR 物理口径对齐，第 3–7 天）
- **所属总纲**：[00_实施总纲与阶段路线图.md](file:///F:/警务遥感/docs/比赛方案/分步实施方案_20261206/00_实施总纲与阶段路线图.md)
- **核心目标**：消除 GEE 导出与 Python 候选提取之间的阈值、像素面积和 `valid_dates_count` 口径矛盾；补全 `329` 条快照缺失的 `baseline_at` 与影像清单；将 Stage 2 谐波验收态（`not_run`）和 InSAR 短基线速度物理解释拉齐到可自洽审计的边界。

---

## 一、现状问题与代码精确证据

结合 [警务遥感项目优化方案.docx](file:///F:/警务遥感/outputs/赛题2复核_20261206/警务遥感项目优化方案.docx)（第 05、07、08、10 节）与源码核查，确认以下两类问题：

### 1. 陆地变化检测与快照口径冲突（`P0`）
1. **`valid_dates_count` 字段名实不符**：
   - 在 [gee_land_raster_to_candidates.py](file:///F:/警务遥感/scripts/gee_land_raster_to_candidates.py#L144-L147) 中，导出 `29` 条陆地记录时将 `valid_dates_count` 写为 `int(np.nanmax(alarm[comp]))`（即斑块内**最大告警景数**），而非栅格里已经计算好的有效无云观测总景数波段 [code_editor_yantai_bundle.js](file:///F:/警务遥感/scripts/gee/code_editor_yantai_bundle.js#L199-L221)（`valid_dates_count`）。结果导致 `29/29` 条记录将告警景数充当有效观测次数。
2. **配置文件与实际执行阈值打架**：
   - 说明文档/旧配置口径为 `R_BSI=0.12 / BSI=0.25 / z=3 / 2景 / 2000 m²`；
   - 实际 `20 m` `EPSG:32651` 9 波段栅格与脚本执行口径为 `R_BSI_MIN = 0.15`、`BSI_MIN = 0.30`、`D_NDVI_MAX = -0.10`、`ALARM_MIN = 3`、`SPAN_MIN = 15` 天、无 `z` 检验（见 [gee_land_raster_to_candidates.py](file:///F:/警务遥感/scripts/gee_land_raster_to_candidates.py#L28-L38) 与 [code_editor_yantai_bundle.js](file:///F:/警务遥感/scripts/gee/code_editor_yantai_bundle.js#L192-L225)）。
   - 同时脚本设定 `MIN_AREA_M2 = 3000.0` 与 `MIN_PIXELS = 12` 自相矛盾：`20 m × 20 m = 400 m²/px`，`12 px` 实际下限是 `4800 m²`；且连通域前调用了 `ndi.binary_closing`（`3×3` 结构元），会把低于阈值的缝隙像素闭合进大斑块（当前 `29` 条陆地多边形合计 `96.52 ha`，单斑最大达 `44.52 ha`，含 `27 P3 + 2 Q`）。
3. **日期钳位掩盖真实窗尾与快照元信息空洞**：
   - [yantai_backfill_l5_and_dates.py](file:///F:/警务遥感/scripts/yantai_backfill_l5_and_dates.py#L39-L50) 将超出当日的 `observed_at` 统一钳位到 `"2026-12-03"`；
   - 另发现 `329` 条快照记录存在 `images` 数组为空、缺少 `baseline_at` 起算基准日，需同步重点复查 `GEE-L-longkou-00020` 等异常超大斑块。

### 2. Stage 2 谐波基线与 InSAR 物理解释错位（`P1`）
1. **Stage 2 净面积下降未达 `60%` 目标且工具状态与盘点冲突**：
   - `dev_nogate_aggregate` 平均净候选面积下降为 `46.22%`（`2025-05-20`: `72.62%`、`2025-06-11`: `14.90%`、`2025-10-27`: `51.15%`），未达到 `60%` 压降目标；`holdout_nogate_*` 基线候选为 `0` 导致无法直接计算下降比例。
   - `get_model_gate_status` / `MS04` 报告 Stage 2 为 `not_run`，而本地目录扫描（`app/yantai_nrt.py` 谐波检查逻辑）可发现已有实验目录，形成“工具说未运行、文件盘上有目录”的评测矛盾。
2. **InSAR `F10` 打分忽略覆盖像元数与短基线时间窗边界**：
   - `F10` 在 `15/21` 个点位拿到满分，但其中 `14` 个点位有效像元仅覆盖 `1–2 px`（极易受配准与斑点噪声扰动）；
   - [insar_hyp3_timeseries.py](file:///F:/警务遥感/scripts/insar_hyp3_timeseries.py#L145-L210) 基于 `2025-11-12` 至 `2026-02-16` 仅 `8` 个短基线像对（约 `96` 天）按 `disp_mm / t_days * 365.25` 外推速率（要求 `>= 2` 有效像对），物理意义仅代表“约 96 天观测窗内 `LOS` 视线向短基线增量等效速率”，**不能**表述为年尺度垂直地表沉降量。

---

## 二、分步实施计划

### 第 1 步（第 1–2 天）：存量退化标注与静态/动态口径声明
1. 将当前 `29` 条陆地结果（`27 P3`、`2 Q`）在展示层与输出 JSON 中统一打标为 `degraded_threshold_mismatch_pending_recompute`（口径待重算退化样本），并在特征卡注明 `96.52 ha` 为 `3×3` 闭合与 `0.15/0.30` 口径产物。
2. 明确对外文案与工具提示边界：`10–20 m` 多光谱与当前 InSAR 产品只支持地表扰动线索提示，**不支持单台作业设备识别**；恒州（`hengzhou`）严格定位为单一跨区验证样例；明确拆分“新近扰动 / 历史持续迹地 / 归属未知”三类变化状态，将静态 AHP/灾害先验分数与动态变化检测结果拆列存放，并强制统一栅格同尺度配准。

### 第 2 步（第 2–5 天）：统一陆地阈值算法、修正 `valid_dates_count` 与快照回填
1. **统一单一权威参数表（Single Source of Truth）**：
   - 将陆地阈值（`R_BSI_MIN`、`BSI_MIN`、`D_NDVI_MAX`、`ALARM_MIN`、`SPAN_MIN`、`MIN_AREA_M2`、`MIN_PIXELS`、`closing_kernel`）抽离至共享配置 JSON / Python 常量，并让 [code_editor_yantai_bundle.js](file:///F:/警务遥感/scripts/gee/code_editor_yantai_bundle.js) 与 [gee_land_raster_to_candidates.py](file:///F:/警务遥感/scripts/gee_land_raster_to_candidates.py) 保持逐项一致；
   - 修正像素与面积门限矛盾：在 `20 m` 分辨率下显式设定一致下限（如统一采用 `MIN_PIXELS = 8 -> 3200 m²` 或将 `MIN_AREA_M2` 显式调为 `4800.0` 并给出说明），并移除或严格限制 `binary_closing` 填充未达标像素，记录闭运算前后斑块面积对比。
2. **修复 `valid_dates_count` 与统计波段读数**：
   - 修改 [gee_land_raster_to_candidates.py](file:///F:/警务遥感/scripts/gee_land_raster_to_candidates.py#L144-L147)，从栅格真实 `valid_dates_count` 波段读取有效观测景数（均值/中位与最小值），同时保留 `alarm_scenes` 作为独立字段，彻底解绑混淆。
3. **补全 `329` 条快照的 `baseline_at` 与影像来源**：
   - 修复 [yantai_backfill_l5_and_dates.py](file:///F:/警务遥感/scripts/yantai_backfill_l5_and_dates.py) 与快照生成链路：对每条线索明确回写 `window_start` / `baseline_at` / `observed_at`（不再仅做粗暴日期钳位而丢失原始参考窗）与真实引用 `images` ID 列表（空列表必须显式标记缺口而非空数组静默通过）；专项核查 `GEE-L-longkou-00020` 的闭合连接合理性。

### 第 3 步（第 4–7 天）：Stage 2 门禁口径统一与 InSAR 置信度加权
1. **对齐 Stage 2 目录发现与门禁报告状态**：
   - 核查并统一 `app/agent_tools.py` 门禁检查工具与 `app/yantai_nrt.py` 的 Stage 2 检测目录规范：仅当完整具备 `dev` 与 `holdout` 无漏报对照组且产出检验摘要时才标为 `verified`/`active`；现有未过 `60%` 目标且 `holdout=0` 基线的目录统一标为 `dev_only_below_target`（而非在不同工具间出现 `not_run` 与“已存在实验目录”互相矛盾）。
2. **改造 InSAR 评分与门控输出**（[insar_hyp3_timeseries.py](file:///F:/警务遥感/scripts/insar_hyp3_timeseries.py#L145-L210)）：
   - 增加有效相干像元覆盖数字段 `valid_pixel_count` 与有效时长字段 `span_days`；
   - 设定硬性降级门槛：若斑块内相干像元 `<= 2 px` 或有效跨度 `< 180` 天，**严禁赋予 `F10` 满分或输出年化垂直沉降表述**，强制标注 `low_spatial_support`（空间支撑不足）与 `"96天短基线LOS视线向位移速率估算"`，仅作辅助参考信号。

---

## 三、验收标准与回归测试

- **陆地重算验收**：
  1. 新导出陆地候选 `100%` 具备独立的 `valid_dates_count >= alarm_scenes`（两者不等同赋值）。
  2. 配置文件、JS 导出脚本、Python 矢量化脚本中 `MIN_AREA_M2 == MIN_PIXELS * 400` 数学自洽，且无“零像素填充合并导致单斑虚胖”。
  3. `329` 条快照不再出现 `baseline_at` 缺失且无说明的空白 `images` 数组。
- **Stage 2 / InSAR 验收**：
  1. `MS04` / `get_model_gate_status` 与 NRT 扫描结果对 Stage 2 状态结论完全一致，清晰标注 `46.22%` 未达标与 `holdout=0` 边界。
  2. 原 `14` 个仅 `1–2 px` 的 InSAR 点位全部失去 `F10` 满分并带出 `low_spatial_support` 警告；所有字段说明移除“年垂直沉降”误导文案。

---

## 四、风险与回滚边界

- **主要风险**：取消 `binary_closing` 并收紧 `InSAR <= 2 px` 门限后，短期内多源高分候选条数与辅助评分覆盖率会明显下降。
- **应对边界**：本方案严格遵循“宁可召回收敛、不以膨胀合并斑块和单像素噪声充数”的工程底线；切换前先保留现有陆地 GeoJSON 备份以供对比前后面积与单斑数量变化（重跑前后对比图纳入初赛可解释性素材）。
