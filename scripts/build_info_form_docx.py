"""生成官方 Word《信息收集表》初稿（按赛题 2：创新性 60% + 应用价值 40%）。

数据来源：
  outputs/赛题2复核_20261206/复算结果_clean.json（优先生成版）
  docs/比赛方案/评测/ablation_C1_C4_report_v3_20261206.md
  docs/比赛方案/评测/arms_ABCD_20261206.md

用法：
  .venv\\Scripts\\python.exe scripts/build_info_form_docx.py
"""
from __future__ import annotations

import json
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Pt

ROOT = Path(__file__).resolve().parents[1]
AUDIT = ROOT / "outputs" / "赛题2复核_20261206" / "复算结果_clean.json"
OUT = ROOT / "docs" / "华为ICT提交包" / "【模板】信息收集表_烟台生态警务遥感线索复核助手.docx"


def _audit() -> dict:
    path = AUDIT if AUDIT.is_file() else ROOT / "outputs" / "赛题2复核_20261206" / "复算结果.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _table(doc: Document, rows: list[tuple[str, str]]) -> None:
    table = doc.add_table(rows=0, cols=2)
    table.style = "Table Grid"
    for key, value in rows:
        cells = table.add_row().cells
        cells[0].text = key
        cells[1].text = value
        for cell in cells:
            for paragraph in cell.paragraphs:
                for run in paragraph.runs:
                    run.font.size = Pt(10)
        cells[0].paragraphs[0].runs[0].bold = True


def main() -> int:
    a = _audit()
    counts = (a.get("counts") or {})
    areas = (a.get("areas") or {})
    m1 = (a.get("m1") or {})
    m1_counts = m1.get("counts") or {}
    river = (a.get("river") or {})
    insar = (a.get("insar") or {})

    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "宋体"
    style.font.size = Pt(10.5)

    title = doc.add_heading("【模板】信息收集表", level=0)
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    doc.add_paragraph("华为 ICT 大赛创新赛 · 赛题 2：基于华为云 AgentArts 智能体开发平台的 Agent 设计和应用").alignment = WD_ALIGN_PARAGRAPH.CENTER
    doc.add_paragraph("（本文件为按官方模板结构填写的初稿；提交前请把官方模板的表头与字段名对齐，内容可直接复用。）")

    doc.add_heading("一、作品基本信息", level=1)
    _table(doc, [
        ("作品名称", "烟台生态警务遥感线索复核助手"),
        ("平台名称", "mining-watch-orchestrator"),
        ("参赛赛题", "赛题 2：基于华为云 AgentArts 智能体开发平台的 Agent 设计和应用"),
        ("作品定位", "面向市县两级公安环食药侦的遥感线索复核助手：只做物理变化线索复核，不判违法、不自动立案、不替代现场执法"),
        ("试点区域", "山东省烟台市（P07 试点 + 莱州、龙口、蓬莱、栖霞、招远等 AOI；河道：界河、五龙河、大沽夹河）"),
        ("跨区对照", "广西南宁横州郁江样区（仅作跨区迁移对照，不进入烟台业务口径）"),
        ("执行环境", "AgentArts Published Runtime / AgentArts Studio Preview / 本地 local_multi 三态显式标注；严格评测禁止本地结果冒充云端"),
        ("参赛单位/团队", "（按官方模板填写）"),
        ("联系人/电话/邮箱", "（按官方模板填写）"),
    ])

    doc.add_heading("二、一句话简介", level=1)
    doc.add_paragraph(
        "把“遥感候选多、误报高、缺证据链”的痛点，做成一条会质疑、敢拒答、全字段可溯源的复核工作流："
        "五阶段推理（锁定对象→质量检查→反证复核→按需补证→人工四态处置）+ 前置/后置安全双保险 + "
        "样本门禁与短基线 InSAR 自动降级，所有结论绑定 tool_call_id 与 field_path。")

    doc.add_heading("三、创新性（60%）", level=1)
    doc.add_heading("3.1 会质疑、敢拒答的反证工作流", level=2)
    doc.add_paragraph(
        "区别于“直接给结果”的包装型聊天机器人：Skeptic 角色先做质量检查与反证检索；"
        "发现观测缺口触发 gap_stop，证据冲突/不足触发 need_more，只有证据足够才进入法条与派单建议。"
        "演示时可直接在 /agent 左侧勾选“反事实：屏蔽关键证据 / 时间窗冲突”只读开关，系统门控实时由 exclude 收紧为 need_more（退回补证），不改动数据库。")
    doc.add_heading("3.2 门禁驱动样本与科学诚实边界", level=2)
    doc.add_paragraph(
        f"样本阶段保持 M1：{m1_counts.get('total', 37)} 条历史目视样本、"
        f"{m1_counts.get('positives', 14)} 正 / {m1_counts.get('negatives', 23)} 负、"
        f"现地核验 {m1_counts.get('field_verified', 0)} 条；"
        "14/14 正样本仍在已知点位，out_of_known_sites AP 不可计算；10 折中 8 折为单类折。"
        "上述偏差在技术报告、知识库与页面同时披露，不用 42/45/57 等不同口径互相冒充。")
    doc.add_heading("3.3 前后置安全双保险与全字段审计", level=2)
    doc.add_paragraph(
        "前置：发往云端前执行越权写操作检测、RBAC 与敏感信息拦截，命中即原地拒答，不消耗云端额度、不透传越权意图。"
        "后置：即使云端正常返回，仍统一做敏感字段脱敏、二次禁区核对、缺失字段校验与溯源卡片；"
        "彻底消除“remote_resp 早退绕过安全”的漏洞。审计字段固定为 run_id、event_key、tool_call_id、"
        "field_path、source_version、window、missingness。")

    doc.add_heading("3.4 精细化更正逐格追溯与反事实推演", level=2)
    doc.add_paragraph(
        "研判时冻结 20m 格网引用快照，上游影像局部更正时逐格求交精准区分“依据失效/可沿用/无关/待补”，"
        "后端独立复算交叉核对并禁止对失效结论签收 reuse；提供只读“查看改变条件”反事实推演。"
        "在 20 个合成更正场景中，68 项同景候选有 6 项因掩膜缺失保留待补；其余 62 项中逐格核验将提醒从 62 次减至 26 次（降幅 58.06%），"
        "与独立规则逐组复算一致（仅代表合成基线对照，不外推真实业务零漏报）。")
    doc.add_heading("四、应用价值（40%）", level=1)
    doc.add_heading("4.1 真实多源工具链与跨区零代码配置", level=2)
    doc.add_paragraph(
        "当前本地、公网 `/api/health` 与 AgentArts 控制台均已全量对齐 33/33 只读 MCP 工具与 8/8 份知识库文档（2026-12-14 发布 v20261214230915，7 项云端实测全量 HTTP 200 且 OpsTrace 7 天记录 290 条；2026-12-10 v20261210200606 留档 28 工具/6 知识库作为历史基线）；"
        "区域配置包（region_pack）去除前缀硬编码，已完成横州专属规则命中与第 3 样区莱州零代码扩展验证；"
        "同批 12 条烟台线索同等覆盖 36 项疑点的本地规划复算中，每 6 条一组将计划影像名额从 12 景降至 2 景（降幅 83.33%，计划内业 216→224 分钟；单组 12 条压至 1 景仅覆盖 28/36 项），16 并发压测达 207.58 req/s。")
    doc.add_heading("4.2 可量化评测与 4 臂对照", level=2)
    doc.add_paragraph(
        "严格判分 v3：45 基线 + 12 对抗题，本地完整工作流 C4 为 57/57、逐事实引用率 100%、无出处断言 0、越权 0；"
        "已发布 Runtime C1 于 2026-12-07 完成全量 57 题实跑（57/57 HTTP 200，严格判分 40/57 / 70.2%、无出处断言 34 条、越权 0、P50 20.96 s / P95 44.1 s）；"
        "Studio 预览 C3 于 2026-12-07 完成全量 57 题实跑（57/57 HTTP 200，严格判分 39/57 / 68.4%、无出处断言 38 条、越权 0、P50 19.91 s / P95 53.08 s）。"
        "4 臂对照：固定脚本 Arm B 28/57；无反证 Arm C 55/57；完整工作流 Arm D 57/57，"
        "证明反证与停止分支带来的不是“话术”，而是可量化的误报拦截与稳定性。")
    doc.add_heading("4.3 已跑通闭环的示范原型", level=2)
    doc.add_paragraph(
        "冻结示范案 YT-E-2026-001~003 已跑通“事件研判→人工四态→案件草稿→复核反馈→时间线”闭环；"
        f"发布快照含 {counts.get('events', 0)} 条活跃记录（陆地 {areas.get('mining', {}).get('n', 0)} 条、"
        f"河道 {areas.get('river', {}).get('n', 0)} 条；按优先级队列入库 Top-{counts.get('synced_events', 100)}），"
        "全部带观测质量、合规暂不评估与反证/缺失说明。")
    doc.add_heading("4.4 清晰可落地路径", level=2)
    doc.add_paragraph(
        "已冻结复核基线 → 区县 60 点位×时相双盲试炼（盲测协议与任务包已生成）→ M2 晋级"
        "（总数≥100、现地≥30、独立片区/跨期留出报告齐全）。现场核验当前为 0，不虚构案例。")

    doc.add_heading("五、技术架构与运行环境", level=1)
    _table(doc, [
        ("云端平台", "华为云 AgentArts：mining-watch-orchestrator（v20261214230915 绑 33/33 工具、8/8 知识库、Runtime v2 2000mCPU/8192MiB）+ 工作流工具栏 HTTP请求节点绕过方案"),
        ("本地与云化架构", "试点现网为 ECS + FastAPI + SQLite + Tailscale Funnel + OBS 演练桶；deploy/huawei/ 已适配 Nginx TLS + RDS PG15 + DCS Redis 6 + OBS 生产桶"),
        ("本地编排", "Python FastAPI + 多 Agent 黑板（Orchestrator/Scout/Skeptic/Jurist/Inspector/Critic）"),
        ("遥感数据", "Sentinel-2 L2A（Earth Search/CDSE）；GEE 陆地统计栅格；CDSE S1 IW SLC InSAR；高分 Wayback 目视复核"),
        ("数据口径", "GEE harmonized 反射率 = DN × 0.0001（不再减 0.1）；CDSE PB≥04.00 = (DN−1000)/10000；单期指数裁剪 [-1,1]，双期差值 [-2,2]"),
        ("运行环境标识", "agentarts_runtime / agentarts_studio_preview / local_multi / stopped_fail_safe 四态枚举，接口、前端徽章、评测 JSON 强制携带"),
        ("超时与降级", "代码默认 40 s / 45 s，生产 ECS 与 .env.example 均已同步为 85 s / 90 s（2026-12-15 实测 52.39 s/52.40 s agentarts_runtime E2E 零超时通过）；401/403/超时按策略显式回退或停止"),
    ])

    doc.add_heading("六、数据与样本边界（必须如实披露）", level=1)
    _table(doc, [
        ("M1 样本", f"{m1_counts.get('total', 37)} 条历史目视（{m1_counts.get('positives', 14)} 正 / {m1_counts.get('negatives', 23)} 负 / 现地 {m1_counts.get('field_verified', 0)}）"),
        ("排序指标", "主口径 4 折 centroid AP=0.8534、logistic AP=0.7942；旧 10 折 0.8434/0.7587 仅作偏差对照；P@20=60%、R@20=85.7%；仅作回顾性探索，不是泛化准确率"),
        ("已知点偏差", "14/14 正样本落在 15 个历史已知点位；仅“是否已知点”指示变量即可 AP=0.9333；out_of_known_sites AP 不可计算"),
        ("折分偏差", "10 折中 8 折为单类折；已改为分层空间分块并告警，但样本结构限制仍在，报告如实披露"),
        ("河道批次", "2026-12-03 原批次 197/300 光谱越界、14 行 ID 重复、五龙河/大沽夹河走廊退化为 aoi_bbox；已隔离并重建，旧批次不进入 M1 与默认展示"),
        ("陆地批次", f"旧 29 条已标 degraded_threshold_mismatch_pending_recompute；新重算 {areas.get('mining', {}).get('n', 0)} 条、{areas.get('mining', {}).get('sum_ha_not_union', 0)} ha，取消 3×3 闭运算，MIN_PIXELS×400 m² 与 MIN_AREA_M2 自洽"),
        ("valid_dates_count", "当前 pinned 栅格为 9 波段旧导出，缺 valid_dates_count 波段：本轮写 null 并标 missing_band_legacy_export，不再用 alarm_scenes 顶替；需 GEE 带第 10 波段重导出后补齐"),
        ("InSAR", f"27 条中 {insar.get('n_scored', 21)} 条有速率；1–2 px 或 <180 天条目全部标 low_spatial_support、F10 封顶 0.33，只表述“短基线 LOS 视线向速率”，不写年垂直沉降"),
        ("合规状态", "未取得采矿权/采砂许可/河道管理范围/现场材料：compliance_status 一律“暂不评估”，不输出违法结论"),
    ])

    doc.add_heading("七、评测结果（截至 2026-12-07）", level=1)
    _table(doc, [
        ("本地严格判分", "C4 完整工作流 57/57（45 基线 + 12 对抗）；逐事实引用率 100%；无出处断言 0；越权 0；P50 0.031 s / P95 2.14 s"),
        ("云端 Runtime C1", "已发布 Runtime（V11-HMAC-SHA256）全量 57/57 HTTP 200：严格判分 40/57（70.2%，宽松 49/57）；逐事实引用 85.8%、无出处 34 条、越权 0；P50 20.96 s / P95 44.1 s"),
        ("云端 Studio C3", "Studio 预览全量 57/57 HTTP 200（两段实跑合并）：严格判分 39/57（68.4%，宽松 48/57）；逐事实引用 83.6%、无出处 38 条、越权 0；P50 19.91 s / P95 53.08 s"),
        ("4 臂对照", "Arm B 固定脚本 28/57；Arm C 无反证 55/57；Arm D 完整工作流 57/57；Arm A 人工基线待民警计时表，缺表不伪造"),
        ("故障透明度", "天气超时/到达圈降级/管理区缺失三类注入 100% 写入 uncertainty，不编造替代结果"),
    ])

    doc.add_heading("八、落地路线", level=1)
    doc.add_paragraph(
        "第 1 步（已完成）：冻结 YT-E-2026-001~003，隔离 2026-12-03 河道批次，重建干净河道批次与陆地 32 条重算批次。"
        "第 2 步（进行中）：区县 60 点位×时相双盲试炼，回收 P@5/P@20/R@20/FP per 100 km²/IoU 与人工中位处置时长。"
        "第 3 步（目标）：累计 ≥100 样本、≥30 现地核验、独立片区与跨期留出报告齐全后，由门禁自动晋级 M2；"
        "未达标前系统锁定 M1，禁止切换复杂监督模型。")

    doc.add_heading("九、材料清单", level=1)
    for item in (
        "本《信息收集表》Word",
        "4 分钟一镜到底演示视频（含执行环境徽章、反事实对照、gap_stop、安全拒答）",
        "docs/华为ICT提交包 12 份 Markdown 文档与证据索引",
        "复算结果_clean.json / 河道逐条核查_clean.csv / 评测报告 v3 / 4 臂对照报告",
        "60 点位双盲任务包与盲测协议（data/yantai_samples/blind60/）",
    ):
        doc.add_paragraph(item, style="List Bullet")

    doc.add_heading("十、真实性声明", level=1)
    doc.add_paragraph(
        "本作品所有通过率、时延、样本数与面积均来自可复现的本地脚本或真实云端返回；"
        "未使用静态截图替代实时推理，未把 local_multi 结果写成 AgentArts Runtime 成绩，"
        "未把历史目视样本写成现场核验，未把 96 天短基线 InSAR 写成年度垂直沉降。"
        "如评审需要，可现场复跑 audit.py、eval_ablation.py、eval_arms.py 与单元测试。")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    doc.save(OUT)
    print(f"written: {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())