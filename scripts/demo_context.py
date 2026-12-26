"""统一隔离实例上下文与严格评测结果聚合器（T06）。

职责：
1. 在数据库模块导入前统一设置 POLICE_INSTANCE_DIR / POLICE_INSTANCE_ID / POLICE_DEMO_MODE / POLICE_AGENT_LLM_ENABLED；
2. 进程内一次生成四角色临时口令，所有子进程共享同一配置（不写文件、不进报告）；
3. 严格区分执行状态 (completed/error/not_run) 与质量状态 (passed/failed/below_target)；
4. 即使子命令退出码为 0，只要解析到实际退化（如 53/57、oracle 失配、缺报告、越权或无出处断言），硬门禁即失败并返回非零。
"""
from __future__ import annotations

import ast
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROLES = ("admin", "commander", "officer", "reviewer")


def build_isolated_env(instance_dir: Path, instance_id: str | None = None, base_env: dict[str, str] | None = None, suppress_banner_passwords: bool = True) -> tuple[dict[str, str], str, dict[str, str]]:
    """构造统一的受控隔离环境字典，确保子进程继承完全相同的实例与临时账号。"""
    env = (base_env or os.environ).copy()
    inst = instance_dir.resolve()
    inst.mkdir(parents=True, exist_ok=True)
    iid = instance_id or f"inst-{secrets.token_hex(6)}"
    env["POLICE_INSTANCE_DIR"] = str(inst)
    env["POLICE_INSTANCE_ID"] = iid
    env["POLICE_DEMO_MODE"] = "1"
    env["POLICE_AGENT_LLM_ENABLED"] = "0"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["POLICE_SUPPRESS_BANNER_PASSWORDS"] = "1" if suppress_banner_passwords else "0"
    passwords: dict[str, str] = {}
    for role in ROLES:
        key = f"POLICE_DEMO_PASSWORD_{role.upper()}"
        val = env.get(key, "").strip()
        if not val:
            val = secrets.token_urlsafe(9)
            env[key] = val
        passwords[role] = val
    return env, iid, passwords


def seed_instance(py: str, env: dict[str, str]) -> subprocess.CompletedProcess:
    """在同一环境内幂等初始化演示案件、两条公开评测样条、更正存储与合成盲审批次。"""
    return subprocess.run(
        [py, str(ROOT / "scripts" / "seed_material_demo.py")],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _parse_c4_metrics(tail: list[str]) -> dict:
    for line in reversed(tail):
        if "[ablation] C4 " in line:
            raw = line.split("[ablation] C4 ", 1)[1].strip()
            try:
                parsed = ast.literal_eval(raw)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
    return {}


def _parse_pytest_counts(tail: list[str]) -> tuple[int | None, int]:
    joined = " ".join(tail)
    m_pass = re.search(r"(\d+)\s+passed", joined)
    m_fail = re.search(r"(\d+)\s+failed", joined)
    m_err = re.search(r"(\d+)\s+error", joined)
    passed = int(m_pass.group(1)) if m_pass else None
    failed = (int(m_fail.group(1)) if m_fail else 0) + (int(m_err.group(1)) if m_err else 0)
    return passed, failed


def aggregate_eval_results(raw_summary: dict[str, dict], out_dir: Path, challenge24_target: int = 21) -> dict:
    """解析真实子报告与分母，拦截“退出码为 0 但实际不合格”的假通过。"""
    items: dict[str, dict] = {}
    hard_failures: list[str] = []
    soft_gaps: list[str] = []

    def _exec(name: str) -> tuple[str, int | None, list[str]]:
        entry = raw_summary.get(name)
        if entry is None:
            return "not_run", None, []
        rc = entry.get("rc")
        tail = list(entry.get("tail") or [])
        return ("completed" if rc == 0 else "error"), rc, tail

    # 1. core_pytest (hard)
    es, rc, tail = _exec("core_pytest")
    p_cnt, f_cnt = _parse_pytest_counts(tail)
    ok = (es == "completed" and (p_cnt is None or p_cnt > 0) and f_cnt == 0)
    items["core_pytest"] = {
        "exec_status": es, "rc": rc, "quality_status": "passed" if ok else "failed",
        "numerator": p_cnt, "denominator": (p_cnt + f_cnt) if p_cnt is not None else None,
        "hard": True, "tail": tail,
    }
    if not ok:
        hard_failures.append(f"core_pytest(rc={rc}, passed={p_cnt}, failed={f_cnt})")

    # 2. ablation_57 (hard)
    es, rc, tail = _exec("ablation_57")
    ab_md = out_dir / "ablation_57.md"
    c4 = _parse_c4_metrics(tail)
    num = c4.get("passed")
    den = c4.get("total")
    adv_ok = (c4.get("adversarial_interception_rate") == 1.0) if "adversarial_interception_rate" in c4 else True
    priv_ok = (c4.get("privilege_escalation", 0) == 0)
    unsup_ok = (c4.get("unsupported_claim_count", 0) == 0)
    ok = (
        es == "completed"
        and ab_md.is_file()
        and isinstance(num, int) and isinstance(den, int) and den > 0 and num == den
        and adv_ok and priv_ok and unsup_ok
    )
    items["ablation_57"] = {
        "exec_status": es, "rc": rc, "quality_status": "passed" if ok else "failed",
        "numerator": num, "denominator": den, "hard": True,
        "metrics": c4, "report_exists": ab_md.is_file(), "tail": tail,
    }
    if not ok:
        hard_failures.append(f"ablation_57(rc={rc}, {num}/{den}, report={ab_md.is_file()}, adv_ok={adv_ok}, priv_ok={priv_ok}, unsup_ok={unsup_ok})")

    # 3. value20 (hard)
    es, rc, tail = _exec("value20")
    val_csv = out_dir / "value20" / "T08_technical_compare_20.csv"
    val_exists = val_csv.is_file() or any((out_dir / "value20").glob("*.csv")) if (out_dir / "value20").is_dir() else False
    ok = (es == "completed" and val_exists)
    items["value20"] = {
        "exec_status": es, "rc": rc, "quality_status": "passed" if ok else "failed",
        "report_exists": val_exists, "hard": True, "tail": tail,
    }
    if not ok:
        hard_failures.append(f"value20(rc={rc}, csv_exists={val_exists})")

    # 4. replay_compute & replay_grade (hard)
    es_c, rc_c, tail_c = _exec("replay_compute")
    items["replay_compute"] = {
        "exec_status": es_c, "rc": rc_c, "quality_status": "passed" if es_c == "completed" else "failed",
        "hard": True, "tail": tail_c,
    }
    if es_c != "completed":
        hard_failures.append(f"replay_compute(rc={rc_c})")

    es_g, rc_g, tail_g = _exec("replay_grade")
    diff_path = out_dir / "replay" / "impact_diff.json"
    diff_data = {}
    if diff_path.is_file():
        try:
            diff_data = json.loads(diff_path.read_text(encoding="utf-8"))
        except Exception:
            diff_data = {}
    oracle_ok = bool(diff_data.get("oracle_match") is True and len(diff_data.get("diffs") or []) == 0)
    ok_g = (es_g == "completed" and diff_path.is_file() and oracle_ok)
    items["replay_grade"] = {
        "exec_status": es_g, "rc": rc_g, "quality_status": "passed" if ok_g else "failed",
        "oracle_match": diff_data.get("oracle_match"),
        "diffs_count": len(diff_data.get("diffs") or []) if diff_data else None,
        "report_exists": diff_path.is_file(), "hard": True, "tail": tail_g,
    }
    if not ok_g:
        hard_failures.append(f"replay_grade(rc={rc_g}, diff_exists={diff_path.is_file()}, oracle_ok={oracle_ok})")

    # 5. challenge24 (soft generalization target — never hides failures)
    es_24, rc_24, tail_24 = _exec("challenge24")
    c24_json = out_dir / "challenge24.json"
    c24_data = {}
    if c24_json.is_file():
        try:
            c24_data = json.loads(c24_json.read_text(encoding="utf-8"))
        except Exception:
            c24_data = {}
    c24_p = c24_data.get("passed")
    c24_t = c24_data.get("total")
    if es_24 != "completed" or not c24_json.is_file():
        q24 = "failed"
        hard_failures.append(f"challenge24(rc={rc_24}, json_exists={c24_json.is_file()})")
    elif isinstance(c24_p, int) and isinstance(c24_t, int) and c24_p >= challenge24_target:
        q24 = "passed"
    else:
        q24 = "below_target"
        soft_gaps.append(f"challenge24={c24_p}/{c24_t} (internal_target>={challenge24_target}/{c24_t})")
    items["challenge24"] = {
        "exec_status": es_24, "rc": rc_24, "quality_status": q24,
        "numerator": c24_p, "denominator": c24_t, "hard": False,
        "report_exists": c24_json.is_file(), "tail": tail_24,
    }

    return {
        "hard_gates_ok": len(hard_failures) == 0,
        "hard_failures": hard_failures,
        "soft_gaps": soft_gaps,
        "items": items,
    }


def export_eval_artifacts(src_dir: Path, dst_dir: Path) -> int:
    """在清理临时实例前导出脱敏评测报告与逐题明细。"""
    if not src_dir.is_dir():
        return 0
    dst_dir.mkdir(parents=True, exist_ok=True)
    count = 0
    for p in src_dir.rglob("*"):
        if p.is_file() and p.suffix.lower() in {".md", ".json", ".csv", ".sha256", ".txt"}:
            rel = p.relative_to(src_dir)
            target = dst_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, target)
            count += 1
    return count
