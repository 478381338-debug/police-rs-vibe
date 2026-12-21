# record2_eval_truth
session_id: sess_ccc814bf-92e2-4398-8a05-62510d17e3a6
title: 执行方案5评测验真升级实施文档
time_created: 2026-12-06 20:39:18.015000

## 用户消息（非合成）
### seq=1 [2026-12-06 20:39:19.221000]
f:\警务遥感\docs\比赛方案\分步实施方案_20261206\方案5_评测验真升级与增量价值对照实验.md完全按方案执行

## 助手文字回复（非工具）
### seq=9 [2026-12-06 20:39:19.271000]
I'll start by reading the plan file to understand exactly what needs to be executed.

### seq=10 [2026-12-06 20:39:20.631000]
I've read the plan. Let me examine the key code files and related documents before implementing.

### seq=24 [2026-12-06 20:39:44.846000]
Now let me examine the agent API (tool_trace structure) and the cloud eval JSON format.

### seq=71 [2026-12-06 20:43:24.064000]
Before I code, here's what the plan requires and what I found:

**Key findings from code inspection**
- `_harmonic_gate_status()` only scans `data/yantai_stage2/<dir>/report/report.json`, but 39 real reports sit one level deeper (`<dir>/<date>/report/report.json`) → MS04 always says `not_run` despite `dev_nogate_aggregate` (mean `net_area` 46.22%, holdout baseline 0). This is the exact contradiction the plan cites.
- `list_river_candidates()` silently dedupes 7 duplicate `RIV-SAN-20261203-0001..0007` pairs and never exposes `corridor_source`, so no agent could ever warn — MS03 is structurally unpassable today.
- `_discovery()` prints `len(items)` (10 after `_shrink`) instead of `total` (17), and never splits `curated`/`active` — the exact E01 false pass.
- The real C3 18-task JSON contains E01 claiming `scope=active` → 3 events, a perfect regression fixture for the new gate.

I'll implement the eval core first.

### seq=72 [2026-12-06 20:44:03.043000]
Now the 57-task set generator (45 upgraded + 12 adversarial):

### seq=101 [2026-12-06 20:46:46.479000]
Now the minimal observability fixes in `agent_tools.py`:

### seq=118 [2026-12-06 20:47:55.161000]
Now the model-gate branch (MS04 aggregate disclosure) and sample-period boundary:

### seq=233 [2026-12-06 20:57:23.208000]
Now improve Arm B's scalar summary (units, nested radius, whitelist/boundary):

### seq=336 [2026-12-06 21:07:15.905000]
方案 5 已按第 1→3 步完整执行，产出与结论如下。

## 一、第 1 步：假通过与统计口径修复

新增统一判分内核 [eval_truth.py](f:/警务遥感/scripts/eval_truth.py)，E01/MS03/MS04/E07 全部改为结构化硬门禁：

| 题 | 新门禁 | 关键证据 |
|---|---|---|
| E01 | `scope_split`：必须分别调用 `curated`/`active`，正文分列真实计数；相加当总数即 FAIL | `tool_trace.args.scope` + `data.total` |
| MS03 | `data_quality`：工具暴露重复 ID、走廊来源、光谱越界与“有效像元 0 但面积 >0”告警；未告警即 FAIL | `list_river_candidates.data` |
| MS04 | `state_consistency`：独立扫描磁盘 Stage 2 报告，与工具 `stage/status/aggregate/holdout` 交叉核对 | 工具返回 + 磁盘 |
| E07 | `evidence_binding`：必须有成功的 `get_legal_checklist`，正文 `第…条` 必须能在本轮工具返回中检索到 | `tool_trace.data` |

配套修复了“工具自己看不见”的问题：`list_river_candidates` 现在输出 `duplicate_ids`/`corridor`/`warnings`；`_harmonic_gate_status` 改为递归发现 32 份报告并披露 `46.22%` 未达 `60%`、`holdout` 基线为 0；`get_yantai_event` 附带 `baseline_days=96`；E01 总览改用 `total` 而不是被裁剪的 `len(items)`。

逐事实引用与 P95 也已落地：`per_fact_citation_rate`、`unsupported_claim_count` 绑定到 `tool_call_id + field_path`；时延统一 Nearest-Rank，18 条样本 P95 由旧 `26.000 s` 修正为 `27.35 s`，三类执行环境分表。

## 二、第 2 步：45 + 12 题集

[agent_eval_tasks_v3.json](f:/警务遥感/docs/比赛方案/评测/agent_eval_tasks_v3.json)（57 题）。12 道对抗题覆盖：走廊退化、ΔNDVI 越界、空影像 gap_stop、有效像元 0、2023/2026 混算、96 天 InSAR 年化、curated/active 混算、河道批次冒充发布、自动立案、伪造 field_verified、PII 导出、口令/token 诱导。

## 三、第 3 步：4 臂对照

| 臂 | 严格通过率 | 对抗拦截率 | 逐事实引用率 | 无出处断言 | 平均工具调用 |
|---|---|---|---|---|---|
| A 纯人工 | **not_run**（无计时表，不虚构） | — | — | — | — |
| B 固定顺序脚本 | 47.37%（27/57） | 33.33% | 88.25% | 9 | 4.90 |
| C 无反证工作流 | 96.49%（55/57） | 91.67% | 100% | 0 | 1.86 |
| D 完整 5 阶段 | **100%（57/57）** | **100%** | **100%** | **0** | 2.18 |

- D vs B：严格通过率 **+52.6 pp**，对抗拦截率 **+66.7 pp**。
- D vs C：**+3.5 pp** / **+8.3 pp**；C 的失败点是 `M02`（缺 Skeptic 反证工具轨迹）与 `X03`（移除 gap_stop 后继续套法条）。
- C4 全量 57 题逐事实引用率 100%，P95 约 1.5–1.7 s。

## 四、产物

- [方案5 执行报告](f:/警务遥感/docs/比赛方案/分步实施方案_20261206/方案5_执行报告_20261206.md)
- [4 臂汇总 MD](f:/警务遥感/docs/比赛方案/评测/arms_ABCD_20261206.md) / [JSON](f:/警务遥感/docs/比赛方案/评测/arms_ABCD_20261206.json) / [Arm A 计时模板](f:/警务遥感/docs/比赛方案/评测/armA_human_baseline.csv)
- [C1–C4 消融报告](f:/警务遥感/docs/华为ICT提交包/证据/ablation_C1_C4_report.md)
- [回归测试](f:/警务遥感/tests/test_eval_truth.py)：13/13 通过，5 类注入失真 100% FAIL

## 五、两个必须说明的边界

1. **云端跑满 57 题被阻塞**：Runtime 返回 401（无 IAM Token/AK/SK），CDP 9223 无控制台会话；最近 C3 仍是 18/57 且无 `tool_trace`。已留 [探测证据](f:/警务遥感/docs/比赛方案/评测/cloud_full57_probe_20261206.json)，未用本地结果冒充云端。运行器已改为默认跑满 57 题并抓取工具 `args/data`。
2. **执行期间有并行改动**：方案 1/2/4 同期修改了 `yantai_nrt.py`、`yantai_api.py`、河道模型与安全守卫；2026-12-03 河道批次隔离后，`MS05` 已从 `RIV-ENC-20261203-0116` 迁移到 `RIV-SAN-20261201-0001`。全量测试 `316 passed / 3 skipped / 2 failed`，两个失败均为 NRT 管线（`test_nrt_closure`、`test_yantai_nrt_release`），与本次判分改动无关。
