"""智能体与提交包口径一致性校验脚本（含单一真相快照生成）。

验证：
1. agent_tools.TOOL_SPECS 与 mcp_core.tool_schemas() 工具集完全一致，且全部只读无写工具；
2. agent_orchestrator.ROLE_TOOLS 完整覆盖 TOOL_SPECS，且单角色工具数 <= 6；
3. docs/比赛方案/skills/skill-*/SKILL.md 与 mcp_core.list_prompts() 数量与边界一致；
4. .tmp/release_audit 核心文档声明的本地工具数、知识库数、超时参数、云化形态与真相快照一致，无未加限定的旧口径矛盾表述。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import agent_orchestrator, agent_runtime, agent_skills, agent_tools, mcp_core, region_pack  # noqa: E402

FORBIDDEN_TOOL_PREFIXES = ("create_", "delete_", "update_", "write_", "dispatch_", "upload_", "archive_")
HISTORY_QUALIFIERS = ("历史", "控制台", "2026-12", "2026-11", "12 月", "11 月", "留档", "旧", "基线", "E-2", "评测", "快照", "曾", "同步")

# 版本化预期集合：固定 28 个既有只读工具 + 2 个资料更正只读工具 + 3 个 2026-12-13 只读工具 = 33。
# 不从 TOOL_SPECS 反推，避免“删一个旧工具再加一个陌生工具”仍凑数通过。
EXPECTED_TOOL_NAMES_V2 = (
    "classify_disturbance", "get_active_release_diff", "get_agent_run_trace",
    "get_case", "get_evidence_chain", "get_layer_slot_status",
    "get_learning_metrics", "get_legal_checklist", "get_model_gate_status",
    "get_p07_assessment", "get_platform_health", "get_review_feedback",
    "get_review_plan_context", "get_revision_impact", "get_terrain_context",
    "get_warning_event_case_status", "get_warning_event_timeline",
    "get_weather_window", "get_yantai_event", "get_yantai_overview",
    "list_cases", "list_material_revisions", "list_river_candidates",
    "list_yantai_events", "match_management_zones", "plan_arrival_circle",
    "retrieve_similar_feedback_cases", "score_evidence_sufficiency",
    "search_legal", "search_negative_cases",
    # 2026-12-13 第三批只读工具（更正血缘、知识版本、区域包）
    "trace_material_correction_impact", "check_knowledge_version_applicability",
    "get_region_pack_info",
)


def _env_example_timeouts() -> dict[str, int | None]:
    env_path = ROOT / "deploy" / "huawei" / "police-web.env.example"
    if not env_path.is_file():
        return {"runtime": None, "chat_outer": None}
    text = env_path.read_text(encoding="utf-8")
    rt = re.search(r"^POLICE_AGENT_RUNTIME_TIMEOUT=(\d+)", text, re.M)
    ch = re.search(r"^POLICE_AGENT_CHAT_TIMEOUT_S=(\d+)", text, re.M)
    return {
        "runtime": int(rt.group(1)) if rt else None,
        "chat_outer": int(ch.group(1)) if ch else None,
    }


def build_truth_snapshot() -> dict:
    spec_names = sorted(agent_tools.TOOL_SPECS.keys())
    skills = agent_skills.load_skills(refresh=True)
    prompts = mcp_core.list_prompts()
    kb_dir = ROOT / "docs" / "比赛方案" / "知识库"
    kb_files = sorted(p.name for p in kb_dir.glob("[0-9][0-9]_*.md")) if kb_dir.is_dir() else []
    env_timeouts = _env_example_timeouts()
    return {
        "schema": "production-truth-snapshot.v1",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "code_baseline": {
            "readonly_tool_count": len(spec_names),
            "skill_count": len(skills),
            "mcp_prompt_count": len(prompts),
            "kb_markdown_files_count": len(kb_files),
            "kb_markdown_files": kb_files,
            "region_packs": sorted(region_pack.valid_region_codes()),
            "code_default_timeouts_s": {
                "runtime": int(agent_runtime.runtime_timeout_s()),
                "chat_outer": int(agent_runtime.outer_chat_timeout_s()),
            },
            "recommended_prod_timeouts_s": env_timeouts,
        },
        "console_archived_baseline_20261210": {
            "application": "mining-watch-orchestrator",
            "version": "v20261210200606",
            "version_id": "1796904374720",
            "runtime_version": "v2",
            "mcp_service": "police-rs-readonly",
            "bound_tools_count": 28,
            "synced_kb_files_count": 6,
            "note": "2026-12-10 历史留档版本；已在 2026-12-14 同步升级。",
        },
        "console_live_synced_20261214": {
            "application": "mining-watch-orchestrator",
            "agent_id": "59cdce29-5071-4103-9dbf-c539540b97d9",
            "version": "v20261214230915",
            "version_id": "1797260975081",
            "runtime_name": "agent-arts-5b41281fadfb4f00a0e4d90887558d35",
            "runtime_version": "v2",
            "runtime_spec": "2000mCPU | 8192MiB (port 8082, IAM)",
            "mcp_service": "police-rs-readonly",
            "bound_tools_count": 33,
            "production_health_mcp_tools": 33,
            "synced_kb_files_count": 8,
            "live_preview_cases": "7/7 HTTP 200 (v20261214230915, 14.3s-64.09s)",
            "live_prod_runtime_e2e_20261215": "2/2 HTTP 200 (agentarts_runtime, 52.39s / 52.40s, timeout_s=85/90)",
            "ops_trace_7d_total": 290,
            "prod_ecs_synced_20261215": "已于 2026-12-15 同步 /etc/police-web.env (85/90s)、region_pack 动态解析与 review_rules_hengzhou.jsonl，公网 /api/health 返回 timeout_s=90.0、mcp_readonly_tools=33。",
            "remaining_prod_gap": "real 模式下隔离演练工具默认禁用（保护策略）；Arm A 人工计时基线与最终视频录制需真人完成。",
        },
        "deployment_tiers": {
            "pilot_live": "华为云 ECS + FastAPI + SQLite + Tailscale Funnel + AgentArts Runtime/Studio + OBS 隔离演练桶",
            "scale_ready_templates": "deploy/huawei/ 已适配 Nginx TLS + RDS PostgreSQL 15 + DCS Redis 6 + OBS 生产桶 + LTS",
        },
    }


def _scan_doc_staleness(pack_dir: Path, tool_count: int, kb_count: int, env_timeouts: dict) -> list[str]:
    errors: list[str] = []
    targets = (
        "README.md", "01_作品简介.md", "03_Agent架构与工作流.md",
        "04_工具与知识库说明.md", "06_评测与红队.md", "07_部署与复现.md",
        "09_演示脚本.md", "10_证据索引.md",
    )
    stale_tool_re = re.compile(r"(?<!\d)(?:23|27|28)\s*(?:个只读|只读|个|项)?\s*(?:MCP\s*)?工具|工具(?:总数|数|注册表)[^\n]{0,12}(?:23|27|28)")
    for doc_name in targets:
        path = pack_dir / doc_name
        if not path.is_file():
            errors.append(f"缺少提交包文档: {doc_name}")
            continue
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if stale_tool_re.search(line) and not any(q in line for q in HISTORY_QUALIFIERS):
                errors.append(f"{doc_name}:{lineno} 存在未加历史/控制台限定的旧工具数量表述: {line.strip()[:60]}")
    for doc_name in ("README.md", "03_Agent架构与工作流.md", "04_工具与知识库说明.md", "07_部署与复现.md"):
        text = (pack_dir / doc_name).read_text(encoding="utf-8")
        if str(tool_count) not in text:
            errors.append(f"{doc_name} 未体现当前本地工具总数 {tool_count}")
        if str(kb_count) not in text:
            errors.append(f"{doc_name} 未体现当前本地知识库文件数 {kb_count}")
    deploy_text = (pack_dir / "07_部署与复现.md").read_text(encoding="utf-8")
    rt_val = env_timeouts.get("runtime")
    ch_val = env_timeouts.get("chat_outer")
    if rt_val and str(rt_val) not in deploy_text:
        errors.append(f"07_部署与复现.md 未同步推荐生产远端超时 {rt_val}s")
    if ch_val and str(ch_val) not in deploy_text:
        errors.append(f"07_部署与复现.md 未同步推荐外层熔断超时 {ch_val}s")
    return errors


def check_consistency(*, write_snapshot: bool = False) -> dict:
    errors: list[str] = []

    spec_names = set(agent_tools.TOOL_SPECS.keys())
    schema_names = {item["name"] for item in agent_tools.tool_schemas()}
    mcp_tools = mcp_core.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})[0]["result"]["tools"]
    mcp_names = {item["name"] for item in mcp_tools}

    if spec_names != schema_names or spec_names != mcp_names:
        errors.append(
            f"工具集不一致: TOOL_SPECS={len(spec_names)}, schemas={len(schema_names)}, mcp={len(mcp_names)}"
        )
    expected = set(EXPECTED_TOOL_NAMES_V2)
    if spec_names != expected:
        missing = sorted(expected - spec_names)
        extra = sorted(spec_names - expected)
        errors.append(f"工具集与版本化预期不符: missing={missing}, extra={extra}")
    schema_list = [item["name"] for item in agent_tools.tool_schemas()]
    if len(schema_list) != len(set(schema_list)):
        errors.append("tool_schemas 存在重复工具名")

    for tool in mcp_tools:
        name = tool["name"]
        if any(name.startswith(prefix) for prefix in FORBIDDEN_TOOL_PREFIXES):
            errors.append(f"存在写语义工具名: {name}")
        ann = tool.get("annotations") or {}
        if not ann.get("readOnlyHint") or ann.get("destructiveHint"):
            errors.append(f"MCP 工具未标记只读/非破坏性: {name}")

    role_union: set[str] = set()
    for role, tools in agent_orchestrator.ROLE_TOOLS.items():
        if len(tools) > 6:
            errors.append(f"角色 {role} 工具数超限 ({len(tools)} > 6)")
        for t in tools:
            if t not in spec_names:
                errors.append(f"ROLE_TOOLS[{role}] 引用未知工具: {t}")
            role_union.add(t)

    uncovered = sorted(spec_names - role_union)
    if uncovered:
        errors.append(f"存在未被 ROLE_TOOLS 覆盖的孤儿工具: {uncovered}")

    skills = agent_skills.load_skills(refresh=True)
    prompts = mcp_core.list_prompts()
    if len(skills) < 6:
        errors.append(f"Skill 数量不足 6 个: {len(skills)}")
    if len(prompts) < 5:
        errors.append(f"MCP Prompt 数量不足 5 个: {len(prompts)}")

    for sk in skills:
        for t in sk.get("tools") or []:
            if t not in spec_names:
                errors.append(f"Skill {sk['name']} 引用未知工具: {t}")

    kb_dir = ROOT / "docs" / "比赛方案" / "知识库"
    kb_files = sorted(p.name for p in kb_dir.glob("[0-9][0-9]_*.md")) if kb_dir.is_dir() else []
    if len(kb_files) < 6:
        errors.append(f"知识库文档不足 6 个: {kb_files}")

    env_timeouts = _env_example_timeouts()
    pack_dir = ROOT / ".tmp" / "release_audit"
    if pack_dir.is_dir():
        readme_text = (pack_dir / "README.md").read_text(encoding="utf-8")
        if "仍为 `401`（0/15 未重跑）" in readme_text:
            errors.append("README.md 仍残留 C1 401 0/15 未重跑的旧表述")
        errors.extend(_scan_doc_staleness(pack_dir, len(spec_names), len(kb_files), env_timeouts))

    snapshot = build_truth_snapshot()
    snapshot_path = pack_dir / "证据" / "production_truth_snapshot.json"
    if write_snapshot:
        snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        snapshot_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "ok": not errors,
        "tool_count": len(spec_names),
        "role_covered": len(role_union),
        "skill_count": len(skills),
        "prompt_count": len(prompts),
        "kb_count": len(kb_files),
        "env_example_timeouts": env_timeouts,
        "snapshot_written": str(snapshot_path) if write_snapshot else None,
        "errors": errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write-snapshot", action="store_true", help="输出 production_truth_snapshot.json")
    args = parser.parse_args()
    report = check_consistency(write_snapshot=args.write_snapshot)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
