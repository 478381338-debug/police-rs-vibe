"""T00：为本轮全链路展示固定版本与数据，生成 manifest 与 progress 骨架。

只做只读采集与目录准备：
- 生成 batch_key，建立 .tmp/agentarts-show/<batch_key>/ 隔离目录；
- 记录代码/夹具/知识/工具定义摘要、发布号、模型与运行模式；
- 空值写原因，不猜云端状态；不启动生产库、不写入生产库。

用法：
    python scripts/prepare_agentarts_show.py [--batch-key KEY] [--no-health]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT_ROOT = ROOT / "outputs" / "比赛方案" / "AgentArts全链路验收"
TMP_ROOT = ROOT / ".tmp" / "agentarts-show"

CODE_GLOBS = ("app/*.py", "web/*.js", "web/*.html", "config*.json", "config*.yaml")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def digest_files(paths: list[Path]) -> dict:
    items = []
    for path in sorted(paths):
        rel = path.relative_to(ROOT).as_posix()
        items.append({"path": rel, "sha256": sha256_file(path), "bytes": path.stat().st_size})
    joined = "\n".join(f"{item['path']}:{item['sha256']}" for item in items)
    return {"count": len(items), "digest": hashlib.sha256(joined.encode()).hexdigest(),
            "files": items}


def git_state() -> dict:
    def run(*args: str) -> str:
        result = subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, text=True)
        return result.stdout.strip()

    status = run("status", "--porcelain")
    diff = run("diff", "--binary")
    return {
        "branch": run("rev-parse", "--abbrev-ref", "HEAD"),
        "commit": run("rev-parse", "HEAD"),
        "dirty_files": len([line for line in status.splitlines() if line.strip()]),
        "worktree_digest": hashlib.sha256(diff.encode()).hexdigest() if diff else None,
    }


def collect_health() -> dict:
    """进程内健康检查；只证明服务状态，不代替云端实调。"""
    from fastapi.testclient import TestClient
    from app import main as app_main

    client = TestClient(app_main.app)
    out = {}
    for path in ("/api/health", "/api/health/ready"):
        try:
            response = client.get(path)
            out[path] = {"status_code": response.status_code,
                         "body": response.json() if response.content else None}
        except Exception as exc:  # noqa: BLE001 - 采集失败要留原因
            out[path] = {"error": f"{type(exc).__name__}: {exc}"}
    return out


def collect_manifest() -> dict:
    from app import agent_runtime, agent_tools, yantai_release

    fixture = ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213" / "02_更正回放输入.json"
    demo_events = ROOT / "data" / "material_impact" / "demo_events.json"
    store = ROOT / "data" / "material_impact" / "store.json"
    knowledge_index = ROOT / "data" / "knowledge_index" / "docs.jsonl"
    knowledge_sources = [
        ROOT / "docs" / "比赛方案" / "知识库" / "04_烟台误报与自然灾害反证库_v1.md",
        ROOT / "docs" / "比赛方案" / "知识库" / "06_疑点与补查动作映射_v1.md",
    ]

    code_paths: list[Path] = []
    for pattern in CODE_GLOBS:
        code_paths.extend(ROOT.glob(pattern))
    code = digest_files(code_paths)

    fixture_items = [path for path in (fixture, demo_events, store, knowledge_index) if path.exists()]
    data_digest = digest_files(fixture_items) if fixture_items else {"count": 0, "digest": None}
    knowledge_digest = (digest_files([p for p in knowledge_sources if p.exists()])
                        if any(p.exists() for p in knowledge_sources) else
                        {"count": 0, "digest": None, "reason": "knowledge_source_missing"})

    schemas = agent_tools.tool_schemas()
    schema_digest = hashlib.sha256(
        json.dumps(schemas, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    release = yantai_release.latest()
    slots = release.get("slots") or {}
    focus = slots.get("yantai_full_land") or {}
    history = focus.get("history") or []
    observed = next((item.get("observed_through") for item in reversed(history)
                     if item.get("observed_through")), None)

    workflow_url = (os.getenv("POLICE_AGENT_RUNTIME_WORKFLOW_URL") or "").strip()
    observation_app_id = (os.getenv("POLICE_AGENTARTS_OBS_RESOURCE_ID") or "").strip()

    return {
        "schema": "agentarts-show-manifest.v1",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "code": {**git_state(), **code},
        "data": {
            "groups": {
                "G1": {"fixture": str(fixture.relative_to(ROOT)) if fixture.exists() else None,
                       "unit": "20m_cell",
                       "synthetic": True},
                "G2": {"mode": "historical_replay_if_missing",
                       "reason": None},
                "G3": {"mode": "historical_archive",
                       "path": "docs/烟台真实遥感预警与闭环执行报告-20261209.md"},
            },
            "digest": data_digest,
            "event_list_digest": sha256_file(fixture) if fixture.exists() else None,
        },
        "knowledge": {**knowledge_digest,
                      "files": [p.relative_to(ROOT).as_posix()
                                for p in knowledge_sources if p.exists()]},
        "tools": {
            "registered_count": len(schemas),
            "definition_digest": schema_digest,
            "called_this_round": 0,
            "note": "注册总数按本轮工作树统计；本轮实际调用次数由执行记录累加，两者分开。",
        },
        "release": {
            "active_run_id": release.get("active_run_id"),
            "full_land_run_id": focus.get("active_run_id"),
            "special_mining_belt_run_id": (slots.get("special_mining_belt") or {}).get("active_run_id"),
            "observed_through": observed,
            "note": "发布号来自本地发布台账；隔离演示不使用生产库启动。",
        },
        "cloud": {
            "application_alias": (os.getenv("POLICE_AGENTARTS_APP_ALIAS") or "").strip() or None,
            "instance_alias": (os.getenv("POLICE_AGENTARTS_INSTANCE_ALIAS") or "").strip() or None,
            "workflow_url_configured": bool(workflow_url),
            "workflow_url_reason": None if workflow_url else "env_not_set",
            "observation_resource_id_configured": bool(observation_app_id),
            "observation_reason": None if observation_app_id else "env_not_set",
            "model": (os.getenv("POLICE_AGENT_LLM_MODEL") or os.getenv("AGENT_LLM_MODEL")
                      or "").strip() or None,
            "model_reason": None if (os.getenv("POLICE_AGENT_LLM_MODEL")
                                     or os.getenv("AGENT_LLM_MODEL")) else "env_not_set",
        },
        "runtime": {
            "mode": agent_runtime.runtime_mode(),
            "execution_env": agent_runtime.execution_env_for_mode(),
            "remote_configured": agent_runtime.remote_configured(),
            "policy": agent_runtime.runtime_policy(),
            "timeout_s": agent_runtime.runtime_timeout_s(),
        },
        "test_set_version": "c01-c16-20261214",
        "workflow_version": (os.getenv("POLICE_REVIEW_WORKFLOW_VERSION") or "").strip() or "unset",
    }


def prepare(batch_key: str | None = None, *, health: bool = True) -> dict:
    key = batch_key or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + \
        hashlib.sha256(str(os.getpid()).encode()).hexdigest()[:6]
    out_dir = OUT_ROOT / key
    work_dir = TMP_ROOT / key
    for sub in (out_dir, work_dir / "instance", work_dir / "releases"):
        sub.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("POLICE_INSTANCE_DIR", str(work_dir / "instance"))
    os.environ.setdefault("YANTAI_RELEASE_DIR", str(work_dir / "releases"))
    os.environ.setdefault("POLICE_DB_BACKEND", "sqlite")
    os.environ.setdefault("POLICE_DB_PATH", str(work_dir / "instance" / "police.db"))

    manifest = collect_manifest()
    manifest["batch_key"] = key
    manifest["paths"] = {"work_dir": str(work_dir.relative_to(ROOT)),
                         "out_dir": str(out_dir.relative_to(ROOT))}
    if health:
        manifest["health"] = collect_health()
        manifest["health"]["env"] = "in_process_testclient"
        manifest["health"]["note"] = "只证明服务状态与模式；隔离实例与云端实调另记。"
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    progress = {
        "schema": "agentarts-show-progress.v1",
        "batch_key": key,
        "tasks": {
            task: {"status": "pending", "evidence": [], "blocked_reason": None,
                   "next_action": None}
            for task in ("T00", "T01", "T02", "T03", "T04", "T05", "T06", "T07",
                         "T08", "T09-A", "T09-B")
        },
    }
    (out_dir / "progress.json").write_text(
        json.dumps(progress, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"batch_key": key, "out_dir": out_dir, "manifest": manifest}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-key", default=None)
    parser.add_argument("--no-health", action="store_true")
    args = parser.parse_args()
    result = prepare(args.batch_key, health=not args.no_health)
    print(json.dumps({"batch_key": result["batch_key"],
                      "out_dir": str(result["out_dir"]),
                      "code_digest": result["manifest"]["code"]["digest"],
                      "tool_count": result["manifest"]["tools"]["registered_count"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
