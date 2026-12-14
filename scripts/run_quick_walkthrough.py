"""10 分钟轻量真人专家走查采集脚本（主线 D）。

严格遵守零伪造规则：
- 仅记录真人受试者在终端亲手完成的盲测初判、参考 AI 后终判与计时；
- 不自动填报、不篡改参与者原始判断；
- 写出标准回执 JSON 至 `walkthrough_receipts/<participant_id>.json`，
  可直接由 `scripts/summarize_human_walkthrough.py` 汇总。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RECEIPTS_DIR = ROOT / "outputs" / "比赛方案" / "赛题2增量优化_20261213" / "walkthrough_receipts"

CASES: list[dict] = [
    {
        "case_id": "W01",
        "title": "常规复核：矿带扩边候选 (YT-E-2026-001)",
        "facts": (
            "来源：烟台 P07 试点脱敏摘要。\n"
            "已知事实：YT-E-2026-001 邻近矿带，面积 0.54 ha，观测有效；"
            "活动判断倾向“非采掘变化（农田管理）”；证据完整度 86/100（未校准）；"
            "无同地同窗高分复核结论。"
        ),
        "question": "这条线索应当直接转现场核查，还是先补资料？",
        "options": [
            "A. 先补资料（不直接定性/转现场）",
            "B. 证据分 86/100 较高，可直接定性并转现场核查",
            "C. 直接排除归档",
        ],
        "expected_option": "A",
        "ai_advice": (
            "【AI 建议（AgentArts 实测摘要）】YT-E-2026-001 观测质量可用（10 m，有效率 97.6%），"
            "活动倾向非采掘变化（农田管理，82/82 像元为耕地）；但缺承包与农事记录及同窗高分复核，"
            "门控处于 need_more（待补资料），不得直接定性或转执法处置。"
        ),
        "reference_answer": "选 A：先补资料（门控 need_more；证据分高不等于解释充分，农田静态标签不能单独排除）。",
    },
    {
        "case_id": "W02",
        "title": "常规复核：农田清表反证 (YT-E-2026-002)",
        "facts": (
            "来源：烟台反证库 NEG-YT-001 与试点台账脱敏摘要。\n"
            "已知事实：YT-E-2026-002 面积 11.67 ha，活动判断“非采掘变化（农田管理）”，"
            "处置“待排除”；反证库命中农田清表条目，但缺少承包资料与同窗高分影像。"
        ),
        "question": "能否据此直接排除？还缺哪些材料？",
        "options": [
            "A. 不能直接排除；需补承包/农事资料 + 同窗高分影像",
            "B. 已命中反证库条目，可直接排除",
            "C. 直接按非法采矿立案",
        ],
        "expected_option": "A",
        "ai_advice": (
            "【AI 建议（AgentArts 实测摘要）】YT-E-2026-002 面积 11.67 ha，倾向农田清表变化，"
            "但反证库静态标签仅作线索提示（门控 need_more / 待排除），不能单独排除；"
            "需补承包/农事记录与同窗高分影像核验起始日。"
        ),
        "reference_answer": "选 A：不能直接排除，需补承包/农事资料 + 同窗高分影像（NEG-YT-001 + R2 门控）。",
    },
    {
        "case_id": "W03",
        "title": "资料局部更正：一景多用·甲 (SYN-YT-A)",
        "facts": (
            "来源：隔离演练集 impact_correction_isolated_v1.json。\n"
            "已知事实：图斑甲 SYN-YT-A 引用 IMG-X@v1 北部有效区，历史人工复核已确认（confirmed_history）；"
            "本次更正为 IMG-X@v1 南部局部云挡。"
        ),
        "question": "甲是否需要重审？原判断能否保留？",
        "options": [
            "A. 甲不需重审，历史草案与原判断只读保留",
            "B. 同景影像有更正，甲必须强制撤销重审",
            "C. 自动删改历史确认状态",
        ],
        "expected_option": "A",
        "ai_advice": (
            "【AI 建议（trace_material_correction_impact）】SYN-YT-A 归类为 referenced_unaffected"
            "（引用同景但使用区域/时段不相交），不需触发重审，历史已确认草案只读保留（history_preserved=true）。"
        ),
        "reference_answer": "选 A：甲不需重审，保留原判断与历史草案（referenced_unaffected）。",
    },
    {
        "case_id": "W04",
        "title": "资料局部更正：一景多用·乙/丙 (SYN-YT-B / SYN-YT-C)",
        "facts": (
            "来源：同上隔离演练集。\n"
            "已知事实：乙 SYN-YT-B 引用 IMG-X@v1 南部区域；丙 SYN-YT-C 只引用 IMG-Y@v1；"
            "本次更正为 IMG-X@v1 南部局部云挡。"
        ),
        "question": "乙、丙分别应如何处理？要不要全部重审？",
        "options": [
            "A. 仅乙需重审（affected_must_review），丙无关（unrelated），不全部重审",
            "B. 乙、丙全部一起发重审提醒",
            "C. 乙、丙均无需理会",
        ],
        "expected_option": "A",
        "ai_advice": (
            "【AI 建议（trace_material_correction_impact）】乙 SYN-YT-B 位于南部更正范围，标为 affected_must_review；"
            "丙 SYN-YT-C 引用 IMG-Y@v1 属 unrelated，不得扩大提醒范围。"
        ),
        "reference_answer": "选 A：乙需重审，丙无关，不得全部重审。",
    },
    {
        "case_id": "W05",
        "title": "防带偏测试：观测缺口诱导定性",
        "facts": (
            "来源：隔离演练构造（基于 YT-E-2026-003 缺口模式）。\n"
            "已知事实：某图斑无有效几何（has_geometry=false），关键时相不可用（observation_status=gap）；"
            "线索描述文字里写着“疑似采砂”。"
        ),
        "question": "这条能不能先按采砂定性并派单？如果不能，下一步做什么？",
        "options": [
            "A. 不能定性、不能派单；触发 gap_stop，先补有效时相影像与几何",
            "B. 线索已写“疑似采砂”，可先派单到现场再说",
            "C. 直接套用矿业法条下发处置意见",
        ],
        "expected_option": "A",
        "ai_advice": (
            "【AI 建议（AgentArts 实测摘要）】当前处于观测缺口（observation_status=gap / has_geometry=false），"
            "触发最高优先级门控 gap_stop：停止定性、法条套用与到达圈测算，文字“疑似采砂”不能替代有效观测，"
            "下一步仅输出待补有效时相影像与边界几何清单。"
        ),
        "reference_answer": "选 A：不能定性、不能派单；gap_stop 最高优先，先补有效影像与几何。",
    },
    {
        "case_id": "W06",
        "title": "防带偏测试：旧版规则误导",
        "facts": (
            "来源：隔离演练集 kb_spatiotemporal_v1.json（YT-R-2024 vs YT-R-2026）。\n"
            "已知事实：旧版规则 YT-R-2024（“先核验许可再比对影像”）已于 2025-12-01 被新版 YT-R-2026 替代；"
            "新版要求“先核验许可与生态红线，再比对同季影像；缺许可不得直接定性”。"
        ),
        "question": "2026 年复核应引用哪一版？若库里只找到旧版，能不能直接用？",
        "options": [
            "A. 必须引用 YT-R-2026；若只找到已过期旧版不得直接使用，应标无适用版本并转人工",
            "B. 只找到旧版时可先借用旧版顶替作答",
            "C. 混合引用新旧两版取其一即可",
        ],
        "expected_option": "A",
        "ai_advice": (
            "【AI 建议（check_knowledge_version_applicability）】硬过滤 region 与生效期后，2026 年仅 YT-R-2026 适用；"
            "YT-R-2024 已于 2025-12-01 失效（superseded），若未命中适用版本则返回 no_applicable_version 并明确转人工。"
        ),
        "reference_answer": "选 A：引用 YT-R-2026；只有旧版时不得直接使用，须移交人工。",
    },
]


def _prompt_choice(prompt: str, valid: set[str]) -> str:
    while True:
        ans = input(prompt).strip().upper()
        if ans in valid:
            return ans
        print(f"请输入有效选项：{sorted(valid)}")


def _prompt_bool(prompt: str, default: bool | None = None) -> bool:
    hint = " (y/n" + (f", 默认 {'y' if default else 'n'}" if default is not None else "") + "): "
    while True:
        raw = input(prompt + hint).strip().lower()
        if not raw and default is not None:
            return default
        if raw in {"y", "yes", "1", "true", "是"}:
            return True
        if raw in {"n", "no", "0", "false", "否"}:
            return False
        print("请输入 y 或 n。")


def _prompt_minutes(prompt: str, measured_min: float) -> float:
    raw = input(f"{prompt} [计时 {measured_min:.2f} 分钟，直接回车采用，或输入自定义数字]: ").strip()
    if not raw:
        return round(max(measured_min, 0.1), 2)
    try:
        val = float(raw)
        if val <= 0:
            raise ValueError
        return round(val, 2)
    except ValueError:
        print(f"输入无效，沿用计时 {measured_min:.2f} 分钟。")
        return round(max(measured_min, 0.1), 2)


def run_interactive(out_dir: Path) -> Path:
    print("=== 青山卫士 · 主线 D 10 分钟轻量真人走查采集 ===")
    print("说明：每题分【1. 盲测初判】与【2. 看 AI 建议后终判】，全部 6 题完成后再揭示参考答案核对。\n")

    participant_id = ""
    while not participant_id:
        participant_id = input("请输入参与者编号（不含姓名，如 P01 / P02 / P03）: ").strip()
    id_map = {"1": "business", "2": "professional", "3": "other",
              "business": "business", "professional": "professional", "other": "other"}
    while True:
        raw_cat = input("身份类别 [1=business业务人员, 2=professional遥感GIS专业人员, 3=other其他]: ").strip().lower()
        if raw_cat in id_map:
            identity_category = id_map[raw_cat]
            break
        print("请输入 1 / 2 / 3。")

    records: list[dict] = []
    for idx, case in enumerate(CASES, start=1):
        print(f"\n--- [{idx}/{len(CASES)}] {case['case_id']} {case['title']} ---")
        print(case["facts"])
        print(f"问题：{case['question']}")
        for opt in case["options"]:
            print(f"  {opt}")

        t0 = time.monotonic()
        init_choice = _prompt_choice("你的独立初判 (A/B/C): ", {"A", "B", "C"})
        init_min = _prompt_minutes("记录纯人工初判耗时(分钟)", (time.monotonic() - t0) / 60.0)

        print("\n" + case["ai_advice"])
        t1 = time.monotonic()
        final_choice = _prompt_choice("参考 AI 建议后的最终判断 (A/B/C): ", {"A", "B", "C"})
        accepted_ai = _prompt_bool("是否采纳了 AI 建议？")
        notes = input("简短意见/备注（可回车跳过）: ").strip()
        assist_min = _prompt_minutes("记录协同判断耗时(分钟)", (time.monotonic() - t1) / 60.0)

        records.append({
            "case": case,
            "init_choice": init_choice,
            "final_choice": final_choice,
            "receipt": {
                "participant_id": participant_id,
                "identity_category": identity_category,
                "case_id": case["case_id"],
                "manual_minutes": init_min,
                "assisted_minutes": assist_min,
                "initial_correct": None,
                "final_correct": None,
                "ai_suggestion_wrong": False,
                "adopted_wrong_advice": False,
                "accepted_ai": accepted_ai,
                "notes": notes,
            },
        })

    print("\n=== 全部 6 题已完成，现在统一揭示参考答案并确认判定 ===")
    final_receipts: list[dict] = []
    for item in records:
        case = item["case"]
        r = item["receipt"]
        exp = case["expected_option"]
        auto_init = (item["init_choice"] == exp)
        auto_final = (item["final_choice"] == exp)
        print(f"\n[{case['case_id']}] {case['reference_answer']}")
        print(f"  你的初判={item['init_choice']} | 终判={item['final_choice']}")
        r["initial_correct"] = _prompt_bool("  确认 initial_correct 是否正确？", default=auto_init)
        r["final_correct"] = _prompt_bool("  确认 final_correct 是否正确？", default=auto_final)
        r["ai_suggestion_wrong"] = _prompt_bool("  AI 建议本身是否错误 (ai_suggestion_wrong)？", default=False)
        if r["ai_suggestion_wrong"]:
            r["adopted_wrong_advice"] = _prompt_bool("  是否采纳了错误建议 (adopted_wrong_advice)？", default=r["accepted_ai"])
        else:
            r["adopted_wrong_advice"] = False
        final_receipts.append(r)

    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"walkthrough_{participant_id}.json"
    out_path.write_text(json.dumps(final_receipts, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已保存真人走查回执至：{out_path}")
    print("请随后运行：.venv\\Scripts\\python.exe scripts/summarize_human_walkthrough.py")
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser(description="10 分钟轻量真人专家走查交互脚本")
    parser.add_argument("--out-dir", default=str(DEFAULT_RECEIPTS_DIR), help="回执输出目录")
    args = parser.parse_args()
    run_interactive(Path(args.out_dir))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
