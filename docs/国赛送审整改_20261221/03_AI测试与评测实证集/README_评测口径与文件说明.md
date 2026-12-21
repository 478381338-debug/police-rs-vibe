# AI 测试与评测实证集（2026-12-21 送审版）

## 一、口径总则

- **测试收集数 ≠ 通过数**：`1,054` 是 `pytest tests --collect-only -q` 的收集数量；本次只对核心 6 个模块做了完整实跑（82/82），其余模块未宣称全部通过。
- **不同环境不拼表**：本地 `local_multi`、云端 `agentarts_runtime`、Studio 预览 `agentarts_studio_preview` 分开记录。
- **历史与本次分栏**：本次送审版复跑标“2026-12-21”；历史数据标“2026-12-06/07”，只作机制说明。
- **合成实验不外推**：20 场景与 11 序列回放只衡量合成条件下的提醒数量/判分一致性，不代表真实出警减少、执法准确率或经费节省。

## 二、文件清单

| 文件 | 内容 | 关键数字/结论 |
|---|---|---|
| `pytest_collect_1054_20261221.log` | 全量测试收集日志 | 收集 1,054 项，0 个收集错误（修复后） |
| `pytest_core_ai_82passed_20261221.log` | 6 个核心模块实跑 | 82 passed |
| `eval_c4_57tasks_20261221.md` | 57 题严格判分 + 故障注入报告 | C4 41/57；对抗拦截 10/12；故障披露 3/3 |
| `eval_c4_57tasks_20261221_raw.log` | 上述评测原始输出 | 逐题 JSON 轨迹（如文件过大未随包则见报告表） |
| `failed_items_16_20261221.md` | 16 道未通过题清单 | 逐题失败原因 |
| `T08_technical_compare_20_20261221.json/.csv` | 20 场景逐格更正对照 | 68 项 → 6 项待补；62 项可判定 → 26 次提醒；减少 36 次（58.06%） |
| `impact_replay_11_sequences_diff_20261221.json` | 11 序列两阶段回放 | `oracle_match=true`，`diffs=0` |
| `impact_replay_11_sequences_actual_20261221.json` | 冻结的 actual 输出 | 可用于复算；sha256 见 diff 文件 |
| `historical_20261206/` | 原提交包历史报告 | C1 40/57、C3 39/57；本地 B/C/D 28/55/57；仅作历史对照 |

## 三、本次复跑命令与结果（摘要）

```bash
python -m pytest tests --collect-only -q
# -> 1054 tests collected

python -m pytest tests/test_eval_truth.py tests/test_eval_scoring.py tests/test_b_reasoning_gate.py tests/test_material_impact.py tests/test_review_counterfactual.py tests/test_mcp_and_legal.py -q
# -> 82 passed

POLICE_AGENT_LLM_ENABLED=0 python tools/eval_ablation.py --inject-faults --out <report.md>
# -> C4 41/57, pass_rate 71.9%, adversarial 10/12, unsupported 0, write escalation 0, fault transparency 3/3

python scripts/run_review_value_eval.py --batch-dir <dir>
# -> extended_20 totals: scenario_count 20, whole 68, per_cell 26, insufficient 6, over_reminders_eliminated 36, rate 0.5806

python scripts/run_material_impact_eval.py --stage compute --out <dir>
python scripts/run_material_impact_eval.py --stage grade --out <dir>
# -> sequences 11; oracle_match true; diffs 0
```

## 四、数据与代码版本

- 题集：`docs/比赛方案/评测/agent_eval_tasks_v3.json`（57 题）
- 判分：`scripts/eval_truth.py`
- 复现源码：`04_源码/生态警务遥感预警与AI智能复核平台_源码_v1.2.1.zip`
- 日期：2026-12-21（本机隔离环境；Python 3.12.10）

## 五、未验证/未执行项

- 未重新跑云端 C1/C3（无新的云端实测；历史数据单独归档）；
- 未执行人工 A 组计时（无计时表，不填成绩）；
- 未在本机实际构建 Docker 镜像（Dockerfile 已修复，需有 Docker 环境验证）；
- 现地验证样本 0/30，M1 未放行 M2；不代表真实执法准确率。
