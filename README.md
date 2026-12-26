# 生态警务遥感预警与 AI 智能复核平台（v1.4.0）

面向生态警务（矿山扩边、河道采砂与侵占监测）的个人原创多源遥感预警、AI 协同复核与证据闭环平台。核心聚焦三个可核查问题：**依据在哪里？什么时候应该停？依据变了，谁需要再看一次？**

> **默认分支**：`main`（当前发布线：`v1.4.0`；历史修订标签见 `git tag --sort=-version:refname`）  
> **原创声明**：本平台由闫嘉祺（山东警察学院）独立设计、开发并持续迭代。河道遥感分析方法源于本人前期独立研究积累，并针对本项目重新设计有效观测域控制、河道场景识别、证据缺失处理及智能复核机制。平台架构、业务工作流、交互系统与评测体系均由本人组织设计并借助 AI 辅助编程完成。截至发布日期，本作品未公开发表论文，未曾在其他学科竞赛或创新赛事中获奖。所用开源框架（FastAPI、Leaflet、Three.js、Pytest 等）与公开遥感数据（Sentinel-1/2、Copernicus DEM）均按许可使用。  
> **AI 协作说明**：开发过程中使用 AI 编程助手辅助定位、修改与验证；早期原型按阶段里程碑合并归档（部分早期提交记录中的默认 Git 作者名 `Police RS Team` 为本机环境默认值，实际全程由闫嘉祺个人独立开发），后期按单点问题拆分为细粒度原子提交（见本仓库 `main` 提交历史）。

---

## 一、核心功能与模块

| 模块 | 入口路由 | 核心能力 |
|---|---|---|
| 评委极速导航 | `/judge` | 评委 3–5 分钟体验路线、角色权限说明、真实路由与能力边界 |
| 全域态势一张图 | `/overview` | 矿区/河道风险分布、多源图层叠加与时间筛选 |
| 烟台研判工作区 | `/yantai` | 双期同月卷帘对比（2023-11-02 / 2026-11-11）、河道观测矩阵、观测/活动/合规/处置四态分列 |
| 三维地形沙盘 | `/yantai/p07` | 真实 DEM + 卫星影像贴地三维交互与地质剖切（旧路径 `/p07-sandbox` 自动跳转） |
| 主动查漏盲审 | `/yantai/audit` | 未告警区域主动抽查与双人盲审（已预置纯合成演示批次；旧路径 `/yantai-audit` 自动跳转） |
| 跨河段联合会商 | `/river-joint` | 多河段关联异常协同研判 |
| 智能协办工作流 | `/agent` | 6 智能体协同（遥感侦察、多源核验、反证排误、法制研判、核查规划、合规自检）与 `gap_stop` 门控 |
| 影像更正逐格复核 | `/yantai/review` | 冻结 20m 格网集合求交 `U ∩ R`，精确区分 `依据失效 / 可沿用 / 未引用 / 资料待补` |
| 案件与移动外业闭环 | `/workspace` · `/aircase` · `/m` | 人工建案冻结快照、SM3/SHA-256 双链校验、无人机航点规划、外业断网暂存与自动同步 |

---

## 二、极速复现（本机隔离模式，推荐）

- **环境要求**：Python 3.12+（Windows 10/11 或 Linux）；无需配置云端密钥或外部数据库（默认 SQLite + 本地离线工作流）。
- **源码克隆 vs 完整复现说明**：Git 仓库仅跟踪代码与轻量化合成评测夹具；如需与送审源码包完全一致的最小公开/合成数据附件，请在对应 Release 标签下下载完整可运行数据包并核对 SHA-256 清单。

```powershell
# 1. 创建虚拟环境并安装精简演示依赖（完整抓取/生产依赖见 requirements.txt）
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-demo.txt

# 2. 一键受控隔离启动（自动建隔离实例、写入演示案件/评测样条/更正存储/合成盲审批次并校验全部路由）
.\.venv\Scripts\python.exe scripts\demo_quickstart.py --port 8000

# 3. 或仅执行启动 + 路由校验 + 核心评测后自动退出
.\.venv\Scripts\python.exe scripts\demo_quickstart.py --port 8019 --verify-only --run-eval
```

启动后访问 `http://127.0.0.1:8000/judge` 即可按导航体验全部核心功能；访问 `http://127.0.0.1:8000/api/health` 确认 `status: ok`、`version: 1.4.0`、`mcp_readonly_tools: 45`。
> 实测空白 Python 3.12 环境复现：无缓存 `pip install -r requirements-demo.txt` 耗时 `134.93 s`，`demo_quickstart.py --verify-only --run-eval` 耗时 `42.34 s`，合计 `177.27 s`（2 分 57 秒）；15 分钟持续浸泡 600 次请求 0 错误（路由 P95 `30.05 ms`）。

> 生产部署务必设置 `POLICE_DEMO_MODE=0` 并通过环境变量配置独立密钥与访问口令。

---

## 三、核心测试与评测命令

```powershell
$env:POLICE_DEMO_MODE = "1"
$env:POLICE_AGENT_LLM_ENABLED = "0"

# 1. 测试用例收集
.\.venv\Scripts\python.exe -m pytest tests --collect-only -q

# 2. 核心回归与专项模块（含正式入口对象归属、局部撤回路由、跨用户隔离、双源水体平衡与只读清单校验）
.\.venv\Scripts\python.exe -m pytest tests/test_eval_truth.py tests/test_eval_truth_binding.py tests/test_eval_scoring.py tests/test_b_reasoning_gate.py tests/test_material_impact.py tests/test_review_counterfactual.py tests/test_mcp_and_legal.py tests/test_i_chain_routing.py tests/test_agent_intent_and_session_isolation.py tests/test_p02b_river_balance_edges.py -q

# 3. 57 题严测（含逐事实引用率有效分母 n/57）与故障注入透明度检查
.\.venv\Scripts\python.exe tools\eval_ablation.py --inject-faults --out .tmp\ablation_v14.md

# 4. 20 场景逐格更正合成对比 & 11 序列两阶段回放
.\.venv\Scripts\python.exe scripts\run_review_value_eval.py --batch-dir .tmp\value20
.\.venv\Scripts\python.exe scripts\run_material_impact_eval.py --stage compute --out .tmp\replay
.\.venv\Scripts\python.exe scripts\run_material_impact_eval.py --stage grade --out .tmp\replay
```

---

## 四、目录结构（核心）

- `app/`：FastAPI 服务、智能体编排门控、影像更正影响引擎（`material_impact.py`）、案件与双链存证接口
- `mining_watch/`：自主设计的双源（SAR + 光学）河道水体平衡（`river_balance.py`）与矿区变化识别内核
- `web/`：全域态势、烟台工作区、三维沙盘、智能协办、更正复核、工作台与移动端前端
- `scripts/`：一键隔离演示与核验（`demo_quickstart.py` / `local_demo.py`）、逐事实与对象归属判分内核（`eval_truth.py`）、演示种子与封包门禁脚本（`build_chuanzhi_v140_candidate.py`）
- `tools/eval_ablation.py`：57 题严格消融评测（显式输出逐事实引用率有效分母 `n/total`）
- `tests/`：单元与回归测试集

---

## 五、边界说明

- 规则/证据分未做概率校准，仅用于排序，不代表违法概率。
- 20 场景 `62 → 26（减少 36 次提醒，58.06%）` 为合成逻辑回归实验结果；真实一线执法效率仍待外业联核验证。
- 只读工具测试校验暴露给智能体的工具清单均为只读声明；人工建案、派单与归档需由有权限的人员确认。
