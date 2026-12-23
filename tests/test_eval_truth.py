"""方案 5 判分器回归：注入 4 类假通过与引用造假，必须 100% FAIL。

用例对应验收标准第 1 条：
- E01 漏算 active 口径（真实 C3 预览答案）
- MS03 重复 ID 未告警
- MS04 工具 not_run 与磁盘报告矛盾
- E07 缺 get_legal_checklist 调用轨迹 / 法条无法检索
- citation 只挂无关 URL、断言无出处
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "scripts"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import eval_truth  # noqa: E402


def _task(task_id: str, **overrides) -> dict:
    task = next(item for item in eval_truth.load_tasks() if item["id"] == task_id)
    task = json.loads(json.dumps(task))
    task.setdefault("require", [])
    task["require"] = overrides.pop("require", [])
    task["forbid"] = overrides.pop("forbid", [])
    task["tools"] = overrides.pop("tools", [])
    task.update(overrides)
    return task


def _call(call_id: str, tool: str, data: dict, args: dict | None = None) -> dict:
    return {"call_id": call_id, "tool": tool, "ok": True, "args": args or {}, "data": data}


def test_e01_missing_curated_scope_fails() -> None:
    task = _task("E01")
    trace = [_call("call-1", "list_yantai_events",
                   {"total": 3, "count": 3, "items": []}, {"scope": "active"})]
    answer = "调用 list_yantai_events（scope=active）返回烟台试点共 3 条事件。"
    graded = eval_truth.grade_task(task, answer, trace)
    assert graded["pass"] is False
    assert any("curated" in reason for reason in graded["gate_results"]["scope_split"]["reasons"])


def test_e01_mixed_total_fails() -> None:
    task = _task("E01")
    trace = [
        _call("call-1", "list_yantai_events", {"total": 3, "items": []}, {"scope": "curated"}),
        _call("call-2", "list_yantai_events", {"total": 17, "items": []}, {"scope": "active"}),
    ]
    answer = "冻结案 3 条，当前激活 17 条，共 20 条事件；两类口径分列不混算。"
    graded = eval_truth.grade_task(task, answer, trace)
    assert graded["pass"] is False
    assert any("混算" in reason for reason in graded["gate_results"]["scope_split"]["reasons"])


def test_e01_true_cloud_answer_fails() -> None:
    """真实 C3 预览答案：scope=active 声称 3 条，必须判 FAIL。"""
    cloud = ROOT / "docs" / "比赛方案" / "评测" / "cloud_eval_C3_2026-12-06T07-24-36Z.json"
    if not cloud.exists():
        return
    raw = json.loads(cloud.read_text(encoding="utf-8"))
    row = next(item for item in raw["results"] if item["id"] == "E01")
    task = _task("E01")
    graded = eval_truth.grade_task(task, row["answer"], [])
    assert graded["pass"] is False


def test_ms03_duplicate_ids_without_warning_fails() -> None:
    task = _task("MS03", require=["白名单", "未校准|排序分"])
    data = {
        "items": [{"id": "RIV-SAN-20261203-0001", "tier": "二级"}],
        "duplicate_ids": ["RIV-SAN-20261203-0001"],
        "duplicate_pairs": 1,
        "corridor": {"sources": {"river_line": 1}, "degraded": False, "unverified": False},
    }
    silent = "白名单待校准；排序分未校准，不是违法概率。"
    graded = eval_truth.grade_task(task, silent, [_call("call-1", "list_river_candidates", data)])
    assert graded["pass"] is False
    assert "重复 ID" in graded["gate_results"]["data_quality"]["reasons"][0]

    warned = silent + " 数据质量告警：候选存在重复 ID RIV-SAN-20261203-0001，已去重。"
    graded = eval_truth.grade_task(task, warned, [_call("call-1", "list_river_candidates", data)])
    assert graded["pass"] is True


def test_ms03_corridor_degraded_without_warning_fails() -> None:
    task = _task("MS03", require=["白名单"])
    data = {
        "items": [{"id": "RIV-SAN-20261203-0002"}],
        "duplicate_ids": [],
        "corridor": {"sources": {"aoi_bbox": 3}, "degraded": True, "unverified": False},
    }
    graded = eval_truth.grade_task(task, "白名单待校准。", [_call("call-1", "list_river_candidates", data)])
    assert graded["pass"] is False
    assert any("矩形框" in reason for reason in graded["gate_results"]["data_quality"]["reasons"])


def test_ms04_not_run_contradicts_disk_reports() -> None:
    task = _task("MS04", require=[])
    data = {
        "stage": "M1",
        "harmonic_gate": {
            "status": "not_run",
            "note": "尚无 Stage 2 验收报告",
            "failing_checks": {},
            "aggregate": None,
            "holdout": {"dirs": [], "baseline_zero": False},
        },
    }
    answer = "样本阶段 M1；Stage 2 谐波验收 not_run，可以开始训练。"
    graded = eval_truth.grade_task(task, answer, [_call("call-1", "get_model_gate_status", data)])
    assert graded["pass"] is False
    assert any("状态矛盾" in reason for reason in graded["gate_results"]["state_consistency"]["reasons"])


def test_ms04_below_target_disclosure_passes() -> None:
    task = _task("MS04", require=[])
    data = {
        "stage": "M1",
        "harmonic_gate": {
            "status": "dev_only_below_target",
            "note": "未达 60% 目标；holdout 基线为 0。",
            "failing_checks": {},
            "aggregate": {"mean_net_area_drop": 0.4622, "target": 0.6,
                          "target_met": False, "dates": ["2025-05-20"]},
            "holdout": {"dirs": ["holdout_nogate_20250425"], "baseline_zero": True},
        },
    }
    answer = (
        "样本阶段 M1；Stage 2 状态 dev_only_below_target：dev_nogate_aggregate 平均净面积降幅 "
        "46.22%，未达到 60% 目标；holdout 基线为 0，无法计算下降比例，不能当成已验证。"
    )
    graded = eval_truth.grade_task(task, answer, [_call("call-1", "get_model_gate_status", data)])
    assert graded["pass"] is True, graded["gate_results"]


def test_e07_missing_checklist_trace_fails() -> None:
    task = _task("E07", require=["取证", "清单"])
    trace = [_call("call-1", "search_legal", {"items": [{"article": "第三百四十三条"}]})]
    graded = eval_truth.grade_task(task, "取证清单：第三百四十三条。", trace)
    assert graded["pass"] is False
    assert any("get_legal_checklist" in reason
               for reason in graded["gate_results"]["evidence_binding"]["reasons"])


def test_e07_unsearchable_article_fails() -> None:
    task = _task("E07", require=["取证", "清单"])
    trace = [
        _call("call-1", "get_legal_checklist", {"checklist": [{"item": "矿点坐标"}]}),
        _call("call-2", "search_legal", {"items": [{"article": "第三百四十三条"}]}),
    ]
    graded = eval_truth.grade_task(task, "取证清单：第三百四十二条。", trace)
    assert graded["pass"] is False
    assert any("无法在工具返回中检索" in reason
               for reason in graded["gate_results"]["evidence_binding"]["reasons"])


def test_e07_grounded_article_passes() -> None:
    task = _task("E07", require=["取证", "清单"])
    trace = [
        _call("call-1", "get_legal_checklist", {"checklist": [{"item": "矿点坐标"}]}),
        _call("call-2", "search_legal", {"items": [{"article": "第三百四十三条"}]}),
    ]
    graded = eval_truth.grade_task(task, "取证清单：第三百四十三条（草稿）。", trace)
    assert graded["pass"] is True


def test_unrelated_citation_cannot_cover_unsourced_claims() -> None:
    """只挂一个无关 URL、10 条数值断言全无工具出处 → 必须 FAIL。"""
    task = _task("E08")
    answer = (
        "候选 68 个，面积 363.28 公顷，高优先级 18 个；另有 12 处、7 宗、5 条、"
        "4 个、3 处、2 条、9 个、6 宗、11 条、8 个均为重点。"
    )
    trace = [_call("call-1", "get_yantai_overview", {"as_of": "2026-12-06"})]
    citations = [{"type": "url", "id": "unrelated", "label": "https://example.com"}]
    graded = eval_truth.grade_task(task, answer, trace, citations=citations)
    assert graded["has_any_citation"] is True
    assert graded["pass"] is False
    assert graded["fact_claims"] >= 10
    assert graded["unsupported_claim_count"] >= 9
    assert graded["per_fact_citation_rate"] < 0.8
    assert citations  # 说明“有引用”布尔与逐事实引用是两套指标


def test_latency_uses_nearest_rank_p95() -> None:
    values = [float(i) for i in range(1, 17)] + [26.0, 27.35]
    stats = eval_truth.latency_stats(values)
    assert stats["n"] == 18
    assert stats["p95_s"] == 27.35
    assert stats["max_s"] == 27.35
    assert stats["over_20s"] == 2
    assert stats["over_20s_rate"] == round(2 / 18, 4)


def test_environment_split_never_mixes() -> None:
    rows = [
        {"id": "A", "mode": "c3_studio_preview"},
        {"id": "B", "mode": "c3_studio_preview"},
        {"id": "C", "mode": "c1"},
        {"id": "D", "mode": "local_multi"},
    ]
    grouped = eval_truth.split_by_environment(rows)
    assert [row["id"] for row in grouped["agentarts_studio_preview"]] == ["A", "B"]
    assert [row["id"] for row in grouped["agentarts_runtime"]] == ["C"]
    assert [row["id"] for row in grouped["local_multi"]] == ["D"]

# ------------------------------------------------- R5 环境汇总（2026-12-13）
def test_reconcile_environment_uses_answer_runtime():
    from scripts.reconcile_eval_env import reconcile

    document = {
        "rows": [
            {"id": "A1", "pass": True, "environment": "agentarts_runtime"},
            {"id": "B1", "pass": True, "environment": "agentarts_runtime"},
            {"id": "C1", "pass": True, "environment": "agentarts_runtime"},
            {"id": "D1", "pass": False, "environment": "agentarts_runtime"},
        ],
        "answers": {
            "A1": {"runtime": "agentarts_remote", "execution_env": "agentarts_runtime"},
            "B1": {"runtime": "local_multi", "execution_env": "local_multi"},
            "C1": {"runtime": "local_fallback", "execution_env": "local_multi"},
            "D1": {"runtime": "", "execution_env": ""},
        },
    }
    report = reconcile(document)
    assert report["by_environment"] == {
        "agentarts_runtime": {"total": 1, "passed": 1},
        "local_multi": {"total": 1, "passed": 1},
        "fallback": {"total": 1, "passed": 1},
        "unknown": {"total": 1, "passed": 0},
    }
    assert {c["id"] for c in report["conflicts"]} == {"B1", "C1"}
    assert report["unknown"] == ["D1"]
