"""B1：生成候选 v5 清单、运行白名单、测试清单与依赖差异。

在项目根运行：
  .venv/Scripts/python.exe -B docs/比赛方案/损坏版本恢复与分项放行_20261214/build_candidate_v5.py

输入：上轮 v4 白名单/865 项摘要 + 当前工作树。
输出：outputs/比赛方案/优化验收/recovery-<ID>/B/
  candidate_manifest_v5.json
  runtime_allowlist_v5.json
  test_inventory.json
  dependency_diff.md
不打包实例、SQLite、密钥、影像缓存、注册表、数据版本、LATEST 与测试产物。
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
V4_DIR = (ROOT / "outputs" / "比赛方案" / "优化验收"
          / "执行复核-20261213-专项恢复" / "执行复核")
V4_WHITELIST = V4_DIR / "code_whitelist_v4.json"
V4_MANIFEST = V4_DIR / "candidate_manifest_v4.json"

ROLES = {
    "app/yantai_release.py": ("runtime", "发布事务、槽位指针、恢复判定、完整性校验"),
    "app/yantai_sync.py": ("runtime", "交付账本与同步前缀"),
    "app/warning_store.py": ("runtime", "预警运行/事件/复核表与发布同步标记"),
    "app/review_planner.py": ("runtime", "外业复核计划"),
    "app/agent_orchestrator.py": ("runtime", "Agent 编排与工具调度"),
    "app/event_assist.py": ("runtime", "事件研判辅助与预算"),
    "app/yantai_api.py": ("runtime", "烟台业务 API（版本读取/回滚/事件）"),
    "app/agent_tools.py": ("runtime", "33 个只读 MCP 工具"),
    "app/agent_runtime.py": ("runtime", "Agent 运行时与思考流"),
    "app/main.py": ("runtime", "应用入口、启动恢复、就绪检查"),
    "mining_watch/quarry_watch.py": ("runtime", "采石场检测与双期变化"),
    "mining_watch/site_tracks.py": ("runtime", "站点轨迹与身份注册表"),
    "mining_watch/open_watch_job.py": ("runtime", "矿带正式构包入口"),
    "scripts/eval_small_candidates.py": ("script", "小斑评测；按需单列，不随服务常驻"),
    "scripts/reconcile_eval_env.py": ("script", "评测环境对账；按需单列"),
    "scripts/check_agent_consistency.py": ("script", "33 工具一致性检查；发布前运行"),
    "web/yantai-assist.js": ("runtime", "工作台前端脚本"),
    "web/index.html": ("runtime", "主页面静态入口"),
}
TEST_ROLES = {
    "tests/test_release_slots.py": "发布分槽、故障注入与槽位恢复",
    "tests/test_b_reasoning_gate.py": "B 组推理门禁",
    "tests/test_b_recognition_fixes.py": "B 组识别修复",
    "tests/test_material_ack_migration.py": "材料回执迁移",
    "tests/test_quarry_v4_state.py": "采石场 v4 状态机",
    "tests/test_site_track_history.py": "站点轨迹历史",
    "tests/test_agent_ict_enhancements.py": "Agent ICT 增强",
    "tests/test_hengzhou_region.py": "横州样区",
    "tests/test_eval_truth.py": "真值评测",
    "tests/browser/r4_fact_cards_smoke.cjs": "浏览器：事实卡冒烟",
    "tests/browser/value_surface_smoke.cjs": "浏览器：价值面冒烟",
}
MARKERS = {"tests/browser/": "browser", "tests/test_runtime_acceptance_slow.py": "slow"}


def _sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _candidate_id() -> str:
    bases = sorted((ROOT / "outputs" / "比赛方案" / "优化验收").glob("recovery-*"),
                   key=lambda p: p.stat().st_mtime)
    return bases[-1].name.split("recovery-", 1)[1] if bases else "unfrozen"


def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def _listed_untracked() -> list[str]:
    out = _git("status", "--porcelain")
    return [line[3:].strip() for line in out.splitlines() if line.startswith("?? ")]


IMPORT_RE = None


def _module_candidates(module: str) -> list[Path]:
    parts = module.split(".")
    return [ROOT.joinpath(*parts).with_suffix(".py"),
            ROOT.joinpath(*parts) / "__init__.py"]


def _parse_imports(path: Path, rel: str) -> list[str]:
    """解析绝对与相对导入；相对导入按文件所在包解析。"""
    import ast

    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError, ValueError):
        return []
    parts = Path(rel).with_suffix("").parts
    package = list(parts[:-1])
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - (node.level - 1)] if node.level > 1 \
                    else package
                module = ".".join(base + ([node.module] if node.module else []))
            else:
                module = node.module or ""
            if module:
                names.add(module)
                names.update(f"{module}.{alias.name}" for alias in node.names)
    return sorted(names)


def _runtime_closure() -> tuple[set[str], dict[str, list[str]]]:
    """从 uvicorn app.main:app 与 run.py 出发解析本地模块导入闭包。"""
    roots = [ROOT / "app", ROOT / "mining_watch", ROOT / "crawler",
             ROOT / "mcp_server", ROOT / "cloud", ROOT / "scripts"]
    parsed: dict[str, list[str]] = {}
    for base in roots:
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if "__pycache__" in rel:
                continue
            parsed[rel] = _parse_imports(path, rel)
    local_roots = ("app", "mining_watch", "crawler", "mcp_server", "cloud")
    seen: dict[str, list[str]] = {}
    queue = ["run.py", "app/main.py"]
    while queue:
        rel = queue.pop()
        if rel in seen:
            continue
        if rel in parsed:
            names = parsed[rel]
        else:
            path = ROOT / rel
            if not path.is_file():
                continue
            names = _parse_imports(path, rel)
        dependencies = []
        for name in names:
            if not (name.startswith(local_roots) or
                    (ROOT / f"{name}.py").is_file()):
                continue
            for candidate in _module_candidates(name):
                if candidate.is_file():
                    dep = candidate.relative_to(ROOT).as_posix()
                    dependencies.append(dep)
                    queue.append(dep)
                    break
        seen[rel] = sorted(set(dependencies))
    return set(seen), {key: value for key, value in sorted(seen.items())}


def _web_static_refs() -> set[str]:
    """index.html 及其引用的本地 js/css：/static→web、/vendor→web/vendor。"""
    import re

    index_pages = sorted((ROOT / "web").glob("*.html"))
    if not index_pages:
        return set()
    ref_re = re.compile(r"""(?:src|href)\s*=\s*["']([^"'#]+)""")
    found: set[str] = {page.relative_to(ROOT).as_posix() for page in index_pages}
    queue = list(index_pages)
    while queue:
        page = queue.pop()
        try:
            text = page.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw in ref_re.findall(text):
            raw = raw.split("?", 1)[0].strip()
            if raw.startswith(("http://", "https://", "//", "data:", "mailto:")):
                continue
            if raw.startswith("/static/"):
                target = ROOT / "web" / raw[len("/static/"):]
            elif raw.startswith("/vendor/"):
                target = ROOT / "web" / "vendor" / raw[len("/vendor/"):]
            elif raw.startswith("/"):
                continue  # /assets、/data 走 data 目录，不进代码白名单
            else:
                target = (page.parent / raw)
            try:
                target = target.resolve()
                rel = target.relative_to(ROOT).as_posix()
            except (ValueError, OSError):
                continue
            if not target.is_file() or rel in found:
                continue
            found.add(rel)
            if target.suffix.lower() in {".html", ".css", ".js"}:
                queue.append(target)
    return found


def _v4_files() -> dict[str, str]:
    data = json.loads(V4_MANIFEST.read_text(encoding="utf-8"))
    out = {}
    for line in data.get("files") or []:
        digest, name = line.split("  ", 1)
        out[name] = digest
    return out


def _current_files() -> dict[str, str]:
    """当前工作树源码摘要：只在源码根内遍历，排除实例/数据库/密钥/缓存。"""
    roots = ["app", "mining_watch", "scripts", "tests", "web", "crawler",
             "mcp_server", "cloud", "deploy", "configs"]
    skip_dirs = {"__pycache__", "node_modules", ".pytest_cache", "data",
                 "instance", "outputs", ".tmp", "dist"}
    out: dict[str, str] = {}
    for root_name in roots:
        base = ROOT / root_name
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(ROOT).as_posix()
            if any(part in skip_dirs for part in rel.split("/")):
                continue
            if path.suffix.lower() in {".db", ".sqlite", ".sqlite3", ".key",
                                       ".pem", ".p12", ".pfx", ".log", ".pyc",
                                       ".pyo", ".zip", ".7z", ".rar", ".mp4", ".mov"}:
                continue
            if path.name in {"LATEST.json", "registry.json", "checksums.sha256",
                             ".env"}:
                continue
            digest = _sha256(path)
            if digest:
                out[rel] = digest
    for name in (".dockerignore", ".env.example", "Dockerfile", "README.md",
                 "AGENTS.md", "docker-compose.yml", "docker-compose.prod.yml",
                 "requirements.txt", "requirements-dev.txt", "config_yantai.yaml",
                 "config_yantai_evidence.yaml", "config_land_thresholds.json"):
        path = ROOT / name
        if path.is_file():
            out[name] = _sha256(path)
    return out


def main() -> int:
    if not V4_WHITELIST.is_file() or not V4_MANIFEST.is_file():
        raise SystemExit("缺少上轮 v4 白名单或候选摘要")
    v4 = json.loads(V4_WHITELIST.read_text(encoding="utf-8"))
    v4_files = _v4_files()
    current = _current_files()
    server_digests = {item["file"]: item.get("server_sha256")
                      for item in v4.get("files") or []}
    old_local = {item["file"]: item.get("local_sha256")
                 for item in v4.get("files") or []}

    entries = []
    for item in v4.get("files") or []:
        rel = item["file"]
        role, purpose = ROLES.get(rel, ("test", TEST_ROLES.get(rel, "验收测试")))
        if rel.startswith("tests/"):
            role = "test"
        entries.append({
            "file": rel,
            "role": role,
            "purpose": purpose,
            "server_sha256": server_digests.get(rel),
            "v4_sha256": old_local.get(rel),
            "current_sha256": current.get(rel),
            "changed_since_v4": old_local.get(rel) != current.get(rel),
            "rollback_source": ("上一版服务器文件（只读服务器摘要核对后回退）"
                                if server_digests.get(rel) else "上一版发布包/备份"),
            "dependencies": ("app.config/app.warning_store/mining_watch.site_tracks"
                             if rel.startswith(("app/", "mining_watch/")) else ""),
            "server_digest_status": ("已记录旧服务器摘要，未在本轮核对实时值"
                                     if server_digests.get(rel) else "待核（无旧服务器摘要）"),
        })
    # 本轮新增/删除（相对 v4 865 项）：删除以“v4 列出但现在不存在”为准，
    # 避免把范围外目录误报成删除。
    added = sorted(set(current) - set(v4_files))
    v4_present = {name: _sha256(ROOT / name) for name in v4_files
                  if (ROOT / name).is_file()}
    removed = sorted(name for name in v4_files if name not in v4_present)
    changed = sorted(name for name in set(v4_present)
                     if v4_present[name] != v4_files[name])

    # 运行白名单：从 uvicorn app.main:app 出发做导入闭包，再补前端静态引用、
    # 配置与依赖声明；数量允许变化，但不遗漏必需依赖。
    closure, closure_edges = _runtime_closure()
    web_refs = _web_static_refs()
    runtime = sorted(set(closure) | set(web_refs) | {
        name for name in ("requirements.txt", "Dockerfile", "docker-compose.yml",
                          "docker-compose.prod.yml", "run.py", "pytest.ini",
                          "config_yantai.yaml", "config_yantai_evidence.yaml",
                          "config_land_thresholds.json")
        if (ROOT / name).is_file()})
    runtime_allowlist = {
        "candidate_id": _candidate_id(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "files": runtime,
        "file_count": len(runtime),
        "python_closure": sorted(closure),
        "web_static": sorted(web_refs),
        "import_edges": closure_edges,
        "scripts_separate": sorted(set(
            [item["file"] for item in entries if item["role"] == "script"]
            + [name for name in _listed_untracked() if name.startswith("scripts/")
               and name not in closure and not name.endswith(".ps1")
               and not name.endswith(".cjs")])),
        "whitelist_review": [
            {"file": item["file"], "role": item["role"],
             "changed_since_v4": item["changed_since_v4"],
             "in_runtime_closure": item["file"] in closure}
            for item in entries],
        "excluded": ["data/", "instance/", "LATEST.json", "站点注册表", "数据库",
                     "密钥", "影像缓存", "测试产物", "RECOVERY_STATE.json", ".txn/"],
        "rule": "逐文件白名单；禁止整目录覆盖或带删除同步。",
    }

    tests_dir = ROOT / "tests"
    inventory = []
    for path in sorted(tests_dir.rglob("*")) if tests_dir.is_dir() else []:
        if not path.is_file() or path.suffix not in {".py", ".cjs", ".mjs", ".js"}:
            continue
        rel = path.relative_to(ROOT).as_posix()
        marker = next((value for key, value in MARKERS.items() if rel.startswith(key)),
                      "default")
        inventory.append({
            "file": rel,
            "kind": "browser" if rel.endswith((".cjs", ".mjs")) else "pytest",
            "marker": marker,
            "in_whitelist": rel in {item["file"] for item in entries},
            "sha256": _sha256(path),
        })
    test_inventory = {"generated_at": datetime.now(timezone.utc).isoformat(),
                      "count": len(inventory), "files": inventory,
                      "acceptance_set": sorted(TEST_ROLES)}

    # 依赖差异：requirements.txt 与锁文件变化 + 运行 import 清单
    requirements = {}
    for name in ("requirements.txt", "requirements-dev.txt",
                 "deploy/huggingface/space/requirements.txt"):
        path = ROOT / name
        if path.is_file():
            requirements[name] = {"sha256": _sha256(path),
                                  "v4_sha256": v4_files.get(name),
                                  "changed": v4_files.get(name) != _sha256(path)}
    lines = ["# 依赖差异 v5", "",
             f"候选：`{_candidate_id()}`，HEAD `{_git('rev-parse', 'HEAD')}`",
             "", "## 依赖声明", ""]
    for name, info in requirements.items():
        state = "变化" if info["changed"] else "未变"
        lines.append(f"- `{name}`：{state}（v4 `{str(info['v4_sha256'])[:12]}` → "
                     f"当前 `{str(info['sha256'])[:12]}`）")
    lines += ["", "## 新增/删除源码（相对 v4 865 项）", ""]
    lines += [f"- 新增 `{name}`" for name in added] or ["- 无"]
    lines += [f"- 删除 `{name}`" for name in removed] or ["- 无"]
    lines += ["", "## 本轮变化文件（摘要）", ""]
    lines += [f"- `{name}`" for name in changed[:80]] or ["- 无"]
    if len(changed) > 80:
        lines.append(f"- 其余 {len(changed) - 80} 个（略）")
    lines += ["", "## 结论", "",
              "- 运行依赖声明未变化时，代码候选只需按白名单增量覆盖；",
              "- 任何新增目录、静态资源、迁移文件都必须逐项补进白名单后再发布。"]

    out_dir = (ROOT / "outputs" / "比赛方案" / "优化验收"
               / f"recovery-{_candidate_id()}" / "B")
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "candidate_id": _candidate_id(),
        "head": _git("rev-parse", "HEAD"),
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "frozen_at": datetime.now(timezone.utc).isoformat(),
        "source": "v4 whitelist + current worktree",
        "file_count": len(entries),
        "files": entries,
        "added_since_v4": added,
        "removed_since_v4": removed,
        "changed_since_v4": changed,
        "note": ("服务器摘要沿用上轮记录，本轮未连接服务器；实时摘要须在发布前只读复核。"),
    }
    (out_dir / "candidate_manifest_v5.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "runtime_allowlist_v5.json").write_text(
        json.dumps(runtime_allowlist, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "test_inventory.json").write_text(
        json.dumps(test_inventory, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "dependency_diff.md").write_text("\n".join(lines) + "\n",
                                                encoding="utf-8")

    summary = {
        "candidate_id": _candidate_id(),
        "whitelist_files": len(entries),
        "runtime": len(runtime),
        "scripts": len(runtime_allowlist["scripts_separate"]),
        "tests": len(TEST_ROLES),
        "added": len(added), "removed": len(removed), "changed": len(changed),
        "requirements_changed": [n for n, i in requirements.items() if i["changed"]],
        "evidence": str(out_dir.relative_to(ROOT)),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
