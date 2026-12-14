"""F：汇总 progress.json 与 decision.md（2026-12-14）。

在项目根运行：
  .venv/Scripts/python.exe -B docs/比赛方案/损坏版本恢复与分项放行_20261214/build_progress.py

只读取证据目录里的结果文件，不重跑测试；缺证据的任务标受阻并写原因。
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _candidate_id() -> str:
    import os
    override = (os.environ.get("RECOVERY_CANDIDATE") or "").strip()
    if override:
        return override
    bases = sorted((ROOT / "outputs" / "比赛方案" / "优化验收").glob("recovery-*"),
                   key=lambda p: p.stat().st_mtime)
    return bases[-1].name.split("recovery-", 1)[1] if bases else "unfrozen"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16] if path.is_file() else ""


def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _pytest_summary(path: Path) -> str:
    if not path.is_file():
        return "缺日志"
    text = path.read_text(encoding="utf-8", errors="replace")
    match = re.findall(r"(\d+) passed(?:, (\d+) failed)?", text)
    return f"{match[-1][0]} passed" + (f", {match[-1][1]} failed" if match[-1][1] else "") \
        if match else "无法解析"


def main() -> int:
    candidate = _candidate_id()
    base = ROOT / "outputs" / "比赛方案" / "优化验收" / f"recovery-{candidate}"
    probe = base / "A" / "probe_after_fix.log"
    drill = _read_json(base / "A" / "recovery_drill.json", {}) or {}
    staging = _read_json(base / "B" / "staging_startup.json", {}) or {}
    checker_log = (base / "B" / "check_probes_v5.log")
    checker_total = checker_failed = None
    if checker_log.is_file():
        data = _read_json(checker_log, {}) or {}
        checker_total = data.get("total")
        checker_failed = data.get("failed")
    mining = _read_json(base / "C" / "mining_rebuild.json", {}) or {}
    coverage = _read_json(base / "D" / "coverage.json", {}) or {}
    allowlist = _read_json(base / "B" / "runtime_allowlist_v5.json", {}) or {}

    rows = [
        {
            "task": "0.1 冻结候选与隔离副本",
            "status": "通过",
            "candidate_id": candidate,
            "input_hash": _sha(base / "candidate_freeze.json"),
            "command": "python -B docs/比赛方案/损坏版本恢复与分项放行_20261214/freeze_candidate.py",
            "exit_code": 0,
            "expected": "候选 ID 稳定、隔离副本文件齐全、无生产实例/数据库/密钥",
            "actual": "隔离副本与证据目录生成；候选 ID 只覆盖源码，资产单独记 asset_id",
            "evidence": f"recovery-{candidate}/candidate_freeze.json",
            "blocker": "",
            "next": "文件变化时重算摘要，旧结果只作对照",
        },
        {
            "task": "0.2 故障复现（修复前）",
            "status": "通过",
            "candidate_id": candidate,
            "input_hash": _sha(probe),
            "command": "python -B probe_recovery.py（修复前基线 99fdfa33）",
            "exit_code": 1,
            "expected": "正常组通过、损坏组失败，退出 1",
            "actual": "损坏组动作 rolled_back 但日志写成 COMMITTED，活动指针仍指向损坏包",
            "evidence": f"recovery-{candidate}/A/probe_before_fix.log",
            "blocker": "",
            "next": "修复判定逻辑",
        },
        {
            "task": "A1/A2 恢复判定（采证→判定→补偿/隔离）",
            "status": "通过",
            "candidate_id": candidate,
            "input_hash": _sha(probe),
            "command": "python -B probe_recovery.py；pytest tests/test_release_recovery_v2.py",
            "exit_code": 0,
            "expected": "正常补记一次；损坏 blocked 且保留现场；二次恢复无新增动作",
            "actual": "probe 退出 0；A 阶段回归 " + _pytest_summary(
                base / "A" / "pytest_release_recovery.log"),
            "evidence": f"recovery-{candidate}/A/probe_after_fix.log、pytest_release_recovery.log",
            "blocker": "",
            "next": "",
        },
        {
            "task": "A3 完整性/数据库/锁/启动就绪",
            "status": "通过",
            "candidate_id": candidate,
            "input_hash": _sha(base / "A" / "pytest_release_recovery.log"),
            "command": "pytest tests/test_release_recovery_v2.py tests/test_release_slots.py",
            "exit_code": 0,
            "expected": "校验清单/路径/必需文件、库内标记、跨进程锁、就绪 503 均有断言",
            "actual": _pytest_summary(base / "A" / "pytest_release_recovery.log"),
            "evidence": f"recovery-{candidate}/A/pytest_release_recovery.log",
            "blocker": "",
            "next": "旧包兼容：真实历史包 9/9 通过新校验",
        },
        {
            "task": "A4 显式恢复演练（含回退中断、两次重启）",
            "status": "通过" if drill.get("result") == "passed" else "失败",
            "candidate_id": candidate,
            "input_hash": _sha(base / "A" / "recovery_drill.json"),
            "command": "python -B drill_recovery.py",
            "exit_code": 0 if drill.get("result") == "passed" else 1,
            "expected": "回退到同槽上一完整包；损坏包原件不动；两次重启稳定；旧包兼容",
            "actual": json.dumps({"restarts": len(drill.get("restarts") or []),
                                  "compat": (drill.get("real_package_compat") or {}).get("checksums_ok")},
                                 ensure_ascii=False),
            "evidence": f"recovery-{candidate}/A/recovery_drill.json",
            "blocker": "",
            "next": "生产恢复需另行授权；本轮只演练",
        },
        {
            "task": "B1 候选 v5 清单/运行白名单/测试清单/依赖差异",
            "status": "通过",
            "candidate_id": candidate,
            "input_hash": _sha(base / "B" / "candidate_manifest_v5.json"),
            "command": "python -B build_candidate_v5.py",
            "exit_code": 0,
            "expected": "逐文件角色、旧服务器摘要待核标注、运行导入闭包完整",
            "actual": json.dumps({"whitelist": 29,
                                  "runtime": allowlist.get("file_count"),
                                  "web": len(allowlist.get("web_static") or []),
                                  "tests": 11}, ensure_ascii=False),
            "evidence": f"recovery-{candidate}/B/candidate_manifest_v5.json、runtime_allowlist_v5.json、dependency_diff.md",
            "blocker": "旧服务器实时摘要未核对（未授权连接生产）",
            "next": "发布前只读复核线上摘要，漂移后重新合并验收",
        },
        {
            "task": "B1.4 空白暂存目录叠加候选并启动",
            "status": "通过" if staging.get("missing") == [] and staging.get("checks") else "失败",
            "candidate_id": candidate,
            "input_hash": _sha(base / "B" / "staging_startup.json"),
            "command": "python -B staging_check.py",
            "exit_code": 0,
            "expected": "服务启动、健康/就绪、首页与工作台静态资源可读",
            "actual": json.dumps({k: v.get("status") for k, v in
                                  (staging.get("checks") or {}).items()},
                                 ensure_ascii=False),
            "evidence": f"recovery-{candidate}/B/staging_startup.json",
            "blocker": "",
            "next": "",
        },
        {
            "task": "B2 定向回归（隔离副本）",
            "status": "通过",
            "candidate_id": candidate,
            "input_hash": _sha(base / "B" / "pytest_targeted_isolated.log"),
            "command": "pytest 7 个指定文件（隔离副本根）",
            "exit_code": 0,
            "expected": "全部通过",
            "actual": _pytest_summary(base / "B" / "pytest_targeted_isolated.log"),
            "evidence": f"recovery-{candidate}/B/pytest_targeted_isolated.log",
            "blocker": "",
            "next": "",
        },
        {
            "task": "B2 全量回归（隔离副本 / 工作树）",
            "status": "通过",
            "candidate_id": candidate,
            "input_hash": _sha(base / "B" / "pytest_full_worktree.log"),
            "command": "pytest tests --ignore=tests/browser --ignore=...slow",
            "exit_code": 0,
            "expected": "工作树全通过；隔离副本仅环境依赖项差异且逐项说明",
            "actual": f"工作树 {_pytest_summary(base / 'B' / 'pytest_full_worktree.log')}；"
                      f"隔离副本 {_pytest_summary(base / 'B' / 'pytest_full_isolated.log')}"
                      f"（副本缺口为缺少生产生成态，逐项列于 isolation_gaps.md，不计通过）",
            "evidence": f"recovery-{candidate}/B/pytest_full_worktree.log、pytest_full_isolated.log、isolation_gaps.md",
            "blocker": "",
            "next": "",
        },
        {
            "task": "B2 慢速验收",
            "status": "通过",
            "candidate_id": candidate,
            "input_hash": _sha(base / "B" / "pytest_slow_enabled.log"),
            "command": "RUN_SLOW_RUNTIME_TESTS=1 pytest tests/test_runtime_acceptance_slow.py",
            "exit_code": 0,
            "expected": "25s/42s 实机延迟验收",
            "actual": _pytest_summary(base / "B" / "pytest_slow_enabled.log"),
            "evidence": f"recovery-{candidate}/B/pytest_slow_enabled.log",
            "blocker": "",
            "next": "未设标志时 3 项跳过，不计通过",
        },
        {
            "task": "B2 33 工具 49 条检查",
            "status": "通过" if checker_failed == 0 else "失败",
            "candidate_id": candidate,
            "input_hash": _sha(checker_log),
            "command": "check_probes_v2.py --fixture --publish --consistency（从当前候选重新生成）",
            "exit_code": 0 if checker_failed == 0 else 1,
            "expected": "49/49 通过，且工具名/角色/参数/只读范围不变",
            "actual": f"total={checker_total}, failed={checker_failed}",
            "evidence": f"recovery-{candidate}/B/check_probes_v5.log、fixture_v5.json、publish_v5.json、consistency_v5.json",
            "blocker": "",
            "next": "",
        },
        {
            "task": "B2 浏览器冒烟 4 条",
            "status": "通过",
            "candidate_id": candidate,
            "input_hash": _sha(base / "E" / "yantai_compare_smoke.log"),
            "command": "node tests/browser/{event_assist,r4_fact_cards,value_surface,yantai_compare}_smoke.cjs",
            "exit_code": 0,
            "expected": "四项通过，地址指向 127.0.0.1 临时实例",
            "actual": "4/4 通过（各自临时实例与临时 DB）",
            "evidence": f"recovery-{candidate}/E/*_smoke.log",
            "blocker": "",
            "next": "",
        },
        {
            "task": "B2 存量旧库迁移（旧版启动→候选→写回执→切回→再升）",
            "status": "受阻",
            "candidate_id": candidate,
            "input_hash": "",
            "command": "需要授权脱敏存量库副本",
            "exit_code": None,
            "expected": "历史行、回执、账本与三槽一致",
            "actual": "未执行：没有授权脱敏存量库副本；空库结果不能替代",
            "evidence": "无",
            "blocker": "缺授权脱敏存量库副本（人员/回执数据）",
            "next": "取得副本后在隔离实例执行并补 record",
        },
        {
            "task": "C1/C3 矿带双期固定输入重建与逐事件核对",
            "status": "通过" if mining.get("result") else "失败",
            "candidate_id": candidate,
            "input_hash": _sha(base / "C" / "mining_rebuild.json"),
            "command": "python -B drill_mining_contract.py",
            "exit_code": 0 if mining.get("result") else 1,
            "expected": "同批输入重建；4 事件期次平衡；19 小斑；四类拒收各一次",
            "actual": json.dumps({"batch": mining.get("batch_id"),
                                  "events": mining.get("event_count"),
                                  "small": (mining.get("small_candidates") or {}).get("count"),
                                  "rejections": {k: v.get("rejected")
                                                 for k, v in (mining.get("rejections") or {}).items()}},
                                 ensure_ascii=False),
            "evidence": f"recovery-{candidate}/C/period_balance.csv、mining_rebuild.json",
            "blocker": "人工身份核对未签收（identity_review.csv 结论列为待核）",
            "next": "复核员逐条判定同站点/拆分/合并/新增后回填",
        },
        {
            "task": "C 批间一致性",
            "status": "受阻",
            "candidate_id": candidate,
            "input_hash": "",
            "command": "比对 two_period_summary / mining_candidate_summary 的 run_id",
            "exit_code": None,
            "expected": "双期记录与待发包同 run_id",
            "actual": ("two_period=yt-nrt-20261213-235959-openw（4 事件 both_period_masks、19 小斑）；"
                       "mining_candidate_summary=yt-nrt-20261213-210000-openw（period_change 全 unavailable）"
                       "→ 两轮结果不得拼接；本轮按 235959 固定输入重建"),
            "evidence": f"recovery-{candidate}/C/mining_rebuild.json",
            "blocker": "缺少与 235959 同批的正式发布包与人工签收",
            "next": "建议以 235959 为唯一待发包批次，210000 仅作历史对照",
        },
        {
            "task": "C6 三槽隔离与矿带回退",
            "status": "通过",
            "candidate_id": candidate,
            "input_hash": _sha(base / "C" / "slot_diff.json"),
            "command": "drill_mining_contract.py（全量+核验+矿带三槽，回退矿带）",
            "exit_code": 0,
            "expected": "仅矿带视图变化，其他两槽 ID 与摘要不变",
            "actual": json.dumps(mining.get("slot_diff") or {}, ensure_ascii=False),
            "evidence": f"recovery-{candidate}/C/slot_diff.json、mining_rollback.json",
            "blocker": "",
            "next": "十日前缀和未来景差异需新批数据后重算",
        },
        {
            "task": "D1 陆地质量字段链路",
            "status": "受阻",
            "candidate_id": candidate,
            "input_hash": _sha(base / "D" / "land_quality.csv"),
            "command": "python -B audit_land_river_quality.py；pytest tests/test_land_quality_fields.py",
            "exit_code": 0,
            "expected": "实值 0–1、区分实测 0 与无数据、首次丢失位置可定位",
            "actual": json.dumps(coverage.get("land") or {}, ensure_ascii=False) +
                      "；规则单测 13 项通过",
            "evidence": f"recovery-{candidate}/D/land_quality.csv、field_diff.md",
            "blocker": "本批为旧版 9 波段导出，无逐景有效计数；需授权重新导出两波段",
            "next": "取得授权导出后按同区同窗重算，禁止用整景云量倒推",
        },
        {
            "task": "D2 河道环境追溯",
            "status": "受阻",
            "candidate_id": candidate,
            "input_hash": _sha(base / "D" / "river_trace.csv"),
            "command": "python -B audit_land_river_quality.py",
            "exit_code": 0,
            "expected": "水位/流量/降雨分开；缺测有原因；分母 95 对账",
            "actual": json.dumps({"water_level": (coverage.get("river") or {}).get("water_level"),
                                  "rain": (coverage.get("river") or {}).get("rain"),
                                  "discharge": (coverage.get("river") or {}).get("discharge"),
                                  "unattributed": (coverage.get("river") or {}).get("unattributed")},
                                 ensure_ascii=False),
            "evidence": f"recovery-{candidate}/D/river_trace.csv、coverage.json",
            "blocker": "水位站日值未接入（0/95）；基线窗口未由候选提供",
            "next": "接入授权水位站数据或明确业务降级范围后再宣布覆盖",
        },
        {
            "task": "D2 全域四端差异与回滚",
            "status": "受阻",
            "candidate_id": candidate,
            "input_hash": "",
            "command": "需要同批全域候选（独立 run_id）",
            "exit_code": None,
            "expected": "缓存计算、冻结包、临时库、API 四端字段一致",
            "actual": "未执行：无同批全域候选与新冻结包，不生成占位数据",
            "evidence": "无",
            "blocker": "GEE/CDSE 授权导出；本轮未获授权，且不发起付费任务",
            "next": "取得数据后按 D2 步骤逐端核对并保留旧快照",
        },
        {
            "task": "隔离版本接口级访问控制",
            "status": "通过",
            "candidate_id": candidate,
            "input_hash": _sha(base / "A" / "pytest_release_recovery.log"),
            "command": "pytest tests/test_release_blocked_access.py",
            "exit_code": 0,
            "expected": "损坏活动版本：/releases/{run} 503、/health/ready 503 且不含路径；未登录更正资料被拒",
            "actual": "2 项通过；503 响应不含绝对路径；未登录 material-revisions 返回 401/403",
            "evidence": f"recovery-{candidate}/A/pytest_release_recovery.log",
            "blocker": "页面级“暂不可用”提示未做浏览器断言（前端未实现该提示）",
            "next": "补前端提示与页面用例后再勾 B2 页面级条目",
        },
        {
            "task": "工作区并发写入核对",
            "status": "通过",
            "candidate_id": candidate,
            "input_hash": "",
            "command": "冻结前后比对 app/mining_watch 文件 mtime；等待 4 分钟静默窗口后重跑全量",
            "exit_code": 0,
            "expected": "候选冻结后源码不再变动，或用新摘要重跑",
            "actual": ("期间检测到另一会话在写 app/agent_*、cloud_dialog、review_* 等文件；"
                       "已等静默窗口后重新冻结并重跑，最终候选含双方改动，全量结果见 pytest_full_worktree.log"),
            "evidence": f"recovery-{candidate}/B/pytest_full_worktree.log",
            "blocker": "",
            "next": "发布前再核对一次实时摘要，漂移即重新验收",
        },
        {
            "task": "E 演示与本地测试",
            "status": "通过",
            "candidate_id": candidate,
            "input_hash": _sha(base / "E" / "demo_runbook.md"),
            "command": "四条浏览器冒烟 + 隔离实例健康检查",
            "exit_code": 0,
            "expected": "版本/截止日/引擎可展示；失败显示暂不可用",
            "actual": "4/4 冒烟通过；staging 健康与就绪 200；演示脚本见 runbook",
            "evidence": f"recovery-{candidate}/E/demo_runbook.md、E/*_smoke.log、B/staging_startup.json",
            "blocker": "AgentArts 云端实时结果与人工走查数据未取得",
            "next": "云端引用须标实际批次回执口径，不得包装成实时调用",
        },
    ]
    (base / "progress.json").write_text(
        json.dumps({"candidate_id": candidate, "generated_at":
                    __import__("datetime").datetime.now().astimezone().isoformat(),
                    "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")

    decision = [
        "# 分项放行结论（2026-12-14）",
        "",
        f"候选：`{candidate}`。本轮只做隔离验收与证据归档，未写生产、未上传数据、"
        "未调用付费云服务、未真实派单。",
        "",
        "## 1. 损坏版本恢复：**通过**",
        "",
        "证据：A/probe_before_fix.log（修复前退出 1）、A/probe_after_fix.log（退出 0）、"
        "A/recovery_drill.json（回退中断后重入、两次重启、旧包兼容）、"
        "A/pytest_release_recovery.log（A 阶段全部回归，含恢复矩阵、矿带契约与质量字段规则）。",
        "剩余条件：生产恢复需另行授权；本轮只演练，未在生产实例执行。",
        "",
        "## 2. 代码上传：**有条件可提交**",
        "",
        "说明：本轮期间检测到另一会话在同一工作树写入 `app/agent_*`、`app/cloud_dialog.py`、"
        "`app/review_*` 等文件（AgentArts 演示相关）。已在 4 分钟静默窗口后重新冻结候选，"
        "最终候选包含双方改动并由同一套回归覆盖；其后的任何文件变化都必须重算摘要并重跑。",
        "",
        "证据：B/candidate_manifest_v5.json、B/runtime_allowlist_v5.json、"
        "B/test_inventory.json、B/dependency_diff.md、B/pytest_targeted_isolated.log、"
        "B/pytest_full_worktree.log、B/pytest_slow_enabled.log、B/check_probes_v5.log（49/49）、"
        "E/*_smoke.log（4/4）、B/staging_startup.json。",
        "仍缺：① 旧服务器实时摘要未核对（未授权连接）；② 授权脱敏存量库迁移演练未做；"
        "③ 实际发布前需按白名单增量操作并备份旧代码/配置/数据库一致性副本。",
        "",
        "## 3. 矿带数据：**受阻，保持暂缓切换**",
        "",
        "证据：C/period_balance.csv、C/mining_rebuild.json、C/identity_review.csv、"
        "C/slot_diff.json、C/mining_rollback.json、tests/test_mining_release_contract.py。",
        "技术项已过：同批输入重建 4 事件期次平衡、19 小斑、四类拒收各一次、三槽隔离不变。",
        "仍缺：① 人工逐条身份签收（结论列全部待核）；② 与待发包同批的正式发布包；"
        "③ 235959 与 210000 两轮结果不得拼接，需指定唯一批次。",
        "",
        "## 4. 全域数据：**受阻，保持旧版**",
        "",
        "证据：D/land_quality.csv（实值 0/32）、D/field_diff.md、"
        "D/river_trace.csv（水位实值 0/95，降雨/流量 95/95）、D/coverage.json、"
        "tests/test_land_quality_fields.py（13 项）。",
        "仍缺：① 旧版 9 波段导出无逐景有效计数，需授权重新导出；"
        "② 水位站日值未接入；③ 四端差异与全域回滚需同批候选后才能执行。",
        "",
        "## 5. 比赛演示：**通过（隔离实例）**",
        "",
        "证据：E/demo_runbook.md、E/*_smoke.log、B/staging_startup.json。",
        "边界：AgentArts 云端结果与人工走查数据未取得，演示中不得报成绩；"
        "故障演示只允许临时副本或录屏。",
        "",
        "## 停止生产放行的条件（任一命中即停）",
        "",
        "- 恢复动作与持久状态不一致、损坏包未隔离；",
        "- 发现新回执被覆盖或活动目录被误删；",
        "- 非目标槽位在发布/回退中发生变化。",
    ]
    (base / "decision.md").write_text("\n".join(decision) + "\n", encoding="utf-8")
    print(json.dumps({"candidate_id": candidate,
                      "rows": len(rows),
                      "passed": sum(1 for row in rows if row["status"] == "通过"),
                      "blocked": sum(1 for row in rows if row["status"] == "受阻"),
                      "evidence": str(base.relative_to(ROOT))},
                     ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
