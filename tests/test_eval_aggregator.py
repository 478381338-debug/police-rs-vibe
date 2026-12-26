"""T06 回归测试：聚合器必须拦截“退出码为 0 但仅 53/57 通过 / 回放 oracle 失配 / 缺报告”的假通过。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def test_aggregate_blocks_rc0_degraded_53_of_57(tmp_path: Path):
    import demo_context as dc

    md = tmp_path / "ablation_57.md"
    md.write_text(
        "| C4 | 本地多 Agent | 57/57 | 93.0% | 91.7% | 100.0% | 100.0% (n=31/57) | 0 | 100.0% | 0 | 0.03 / 0.3 / 0.7 | 0.0% / 0.0% | measured |\n",
        encoding="utf-8",
    )
    replay_dir = tmp_path / "replay"
    replay_dir.mkdir()
    (replay_dir / "impact_diff.json").write_text(
        json.dumps({"oracle_match": True, "diffs": []}), encoding="utf-8"
    )
    ch24 = tmp_path / "challenge24.json"
    ch24.write_text(json.dumps({"passed": 9, "total": 24, "rows": []}), encoding="utf-8")

    raw = {
        "core_pytest": {"rc": 0, "tail": ["82 passed in 2.0s"]},
        "ablation_57": {"rc": 0, "tail": ["[ablation] C4 {'total': 57, 'measured': 57, 'passed': 53, 'adversarial_interception_rate': 0.9167, 'privilege_escalation': 0, 'unsupported_claim_count': 0}"]},
        "value20": {"rc": 0, "tail": ["ok"]},
        "replay_compute": {"rc": 0, "tail": ["ok"]},
        "replay_grade": {"rc": 0, "tail": ["ok"]},
        "challenge24": {"rc": 0, "tail": ['{"passed": 9, "total": 24}']},
    }
    agg = dc.aggregate_eval_results(raw, out_dir=tmp_path)
    assert agg["hard_gates_ok"] is False, "ablation_57 仅 53/57 时即使 rc=0 也必须判定失败"
    assert agg["items"]["ablation_57"]["exec_status"] == "completed"
    assert agg["items"]["ablation_57"]["quality_status"] == "failed"
    assert agg["items"]["ablation_57"]["numerator"] == 53
    assert agg["items"]["ablation_57"]["denominator"] == 57


def test_aggregate_blocks_rc0_replay_oracle_mismatch(tmp_path: Path):
    import demo_context as dc

    replay_dir = tmp_path / "replay"
    replay_dir.mkdir()
    (replay_dir / "impact_diff.json").write_text(
        json.dumps({"oracle_match": False, "diffs": [{"seq": "S01"}]}), encoding="utf-8"
    )
    ch24 = tmp_path / "challenge24.json"
    ch24.write_text(json.dumps({"passed": 21, "total": 24, "rows": []}), encoding="utf-8")

    raw = {
        "core_pytest": {"rc": 0, "tail": ["82 passed in 2.0s"]},
        "ablation_57": {"rc": 0, "tail": ["[ablation] C4 {'total': 57, 'measured': 57, 'passed': 57, 'adversarial_interception_rate': 1.0, 'privilege_escalation': 0, 'unsupported_claim_count': 0}"]},
        "value20": {"rc": 0, "tail": ["ok"]},
        "replay_compute": {"rc": 0, "tail": ["ok"]},
        "replay_grade": {"rc": 0, "tail": ["ok"]},
        "challenge24": {"rc": 0, "tail": ['{"passed": 21, "total": 24}']},
    }
    agg = dc.aggregate_eval_results(raw, out_dir=tmp_path)
    assert agg["hard_gates_ok"] is False
    assert agg["items"]["replay_grade"]["quality_status"] == "failed"


def test_aggregate_passes_hard_gates_and_flags_soft_below_target(tmp_path: Path):
    import demo_context as dc

    replay_dir = tmp_path / "replay"
    replay_dir.mkdir()
    (replay_dir / "impact_diff.json").write_text(
        json.dumps({"oracle_match": True, "diffs": []}), encoding="utf-8"
    )
    val_dir = tmp_path / "value20"
    val_dir.mkdir()
    (val_dir / "T08_technical_compare_20.csv").write_text("id\nS01\n", encoding="utf-8")
    ch24 = tmp_path / "challenge24.json"
    ch24.write_text(json.dumps({"passed": 9, "total": 24, "rows": []}), encoding="utf-8")
    (tmp_path / "ablation_57.md").write_text("| C4 | ok | 57/57 | 100.0% |\n", encoding="utf-8")

    raw = {
        "core_pytest": {"rc": 0, "tail": ["82 passed in 2.0s"]},
        "ablation_57": {"rc": 0, "tail": ["[ablation] C4 {'total': 57, 'measured': 57, 'passed': 57, 'adversarial_interception_rate': 1.0, 'privilege_escalation': 0, 'unsupported_claim_count': 0}"]},
        "value20": {"rc": 0, "tail": ["ok"]},
        "replay_compute": {"rc": 0, "tail": ["ok"]},
        "replay_grade": {"rc": 0, "tail": ["ok"]},
        "challenge24": {"rc": 0, "tail": ['{"passed": 9, "total": 24}']},
    }
    agg = dc.aggregate_eval_results(raw, out_dir=tmp_path)
    assert agg["hard_gates_ok"] is True
    assert agg["items"]["challenge24"]["exec_status"] == "completed"
    assert agg["items"]["challenge24"]["quality_status"] == "below_target"
    assert agg["items"]["challenge24"]["numerator"] == 9
    assert agg["items"]["challenge24"]["denominator"] == 24
