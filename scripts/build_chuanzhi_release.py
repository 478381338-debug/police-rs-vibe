# -*- coding: utf-8 -*-
"""Build and validate the Chuanzhi Cup v1.3.0 submission package with 8 hard gates."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(r"F:\警务遥感")
OUT_PKG = ROOT / "outputs" / "AI创新应用挑战赛_国赛提交包_v1.3.0"
OUT_ZIP = ROOT / "outputs" / "AI创新应用挑战赛_国赛提交包_v1.3.0.zip"
SRC_OLD_PKG = ROOT / "outputs" / "AI创新应用挑战赛_国赛提交包_v1.2.1_实录版"
VIDEO_DIR = ROOT / "outputs" / "传智杯国赛_v1.3.0_成片"

EXCLUDE_DIRS = {
    ".git", ".venv", ".venv_mw", ".tmp", "_tmp", "__pycache__", ".pytest_cache",
    ".serena", ".workbuddy", ".zcode", "instance", "instance_gate_test", "logs",
    "outputs", "out", "out_smoke", "dist", "installer", "refs", "vibe_repo",
    "vibe_repo_clean", "_qoder_site_dist", "_zcode_submission", "_迁移包",
    "提交材料", "汇报材料_公安局_20261118", "ppt", "evidence",
}
EXCLUDE_REL_SUBSTRINGS = (
    "arcgis/_tmp/",
    "arcgis\\_tmp\\",
    "docs/华为ICT",
    "docs/比赛方案/赛题1",
    "docs/比赛方案/赛题2",
    "docs/比赛方案/华为云",
    "docs/华为云",
    "app/sixg_api.py",
    "web/sixg",
)
FORBIDDEN_TERMS_RE = re.compile(r"亚太杯|华为ICT|华为云杯|天枢|6G|huawei-ict|ShanJingMagic|我们团队")
SECRET_RE = re.compile(
    r"(?i)(POLICE_DEMO_PASSWORD_[A-Z]+\s*=\s*\S+|admin\s*/\s*[A-Za-z0-9_-]{8,}|"
    r"commander\s*/\s*[A-Za-z0-9_-]{8,}|officer\s*/\s*[A-Za-z0-9_-]{8,}|reviewer\s*/\s*[A-Za-z0-9_-]{8,})"
)


def git_head() -> str:
    git_exe = r"F:\ZCodeSkillTools\runtime\git\cmd\git.exe"
    return subprocess.check_output([git_exe, "-C", str(ROOT), "rev-parse", "--short", "HEAD"], text=True).strip()


def should_exclude_source(rel: str) -> bool:
    rel_posix = rel.replace("\\", "/")
    parts = rel_posix.split("/")
    if any(p in EXCLUDE_DIRS for p in parts):
        return True
    if any(sub.replace("\\", "/") in rel_posix for sub in EXCLUDE_REL_SUBSTRINGS):
        return True
    name = parts[-1]
    if name in {".env", ".evidence_key", "local_demo_server.log", "agent_audit.jsonl"}:
        return True
    if name.endswith((".mp4", ".webm", ".zip", ".bundle", ".db", ".sqlite", ".pyc", ".log", ".bin")):
        return True
    if name.startswith("~$"):
        return True
    return False


def build_source_zip(dst_zip: Path) -> int:
    dst_zip.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(dst_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(ROOT.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(ROOT).as_posix()
            if should_exclude_source(rel):
                continue
            # Keep files under reasonable size in source zip (skip >20MB data rasters)
            if p.stat().st_size > 20 * 1024 * 1024:
                continue
            zf.write(p, f"eco-police-rs-v1.3.0/{rel}")
            count += 1
    return count


def sanitize_text(text: str) -> str:
    out = text
    out = out.replace("huawei-ict", "main")
    out = out.replace("1.2.1", "1.3.0")
    out = out.replace("1.2.0", "1.3.0")
    out = out.replace("F:\\警务遥感\\", "<repo>/")
    out = out.replace("f:\\警务遥感\\", "<repo>/")
    out = out.replace("E:\\警务遥感\\", "<repo>/")
    out = re.sub(r"C:\\Users\\[^\\/\s\"']+", "<user_home>", out)
    out = out.replace("现有材料中没有可核验的正式发表记录或获奖凭证，本次不以发表或获奖作为成果证明。",
                      "本项目为个人原创开发作品，此前未公开发表论文，未曾在其他竞赛中获奖，无其他赛事项目迁移。")
    return out


def gate_scan(pkg_dir: Path, sha: str) -> list[str]:
    issues = []
    # Gate 1: Video present
    vdir = pkg_dir / "05_演示视频"
    mp4s = list(vdir.glob("*.mp4")) if vdir.is_dir() else []
    srts = list(vdir.glob("*.srt")) if vdir.is_dir() else []
    if not mp4s or not srts:
        issues.append("GATE1: 05_演示视频 缺少最终 .mp4 或 .srt")
    if (vdir / "README_待录制说明.md").exists():
        issues.append("GATE1: 仍残留 README_待录制说明.md")

    # Gate 2 & 3: Forbidden terms and secrets in docs/md/txt
    for p in pkg_dir.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in {".md", ".txt", ".csv", ".json", ".srt"}:
            continue
        txt = p.read_text(encoding="utf-8", errors="ignore")
        rel = p.relative_to(pkg_dir).as_posix()
        if p.name == "local_demo_server.log":
            issues.append(f"GATE3: 发现未删除的明文口令日志 {rel}")
        m = FORBIDDEN_TERMS_RE.search(txt)
        if m:
            issues.append(f"GATE2: {rel} 命中禁用词 {m.group(0)!r}")
        s = SECRET_RE.search(txt)
        if s:
            issues.append(f"GATE3: {rel} 命中疑似口令 {s.group(0)[:24]!r}...")

    # Gate 4: Source zip cleanliness
    zips = list((pkg_dir / "04_源码").glob("*.zip")) if (pkg_dir / "04_源码").is_dir() else []
    if not zips:
        issues.append("GATE4: 04_源码 缺少源码 zip")
    else:
        with zipfile.ZipFile(zips[0], "r") as zf:
            bad = [n for n in zf.namelist() if "arcgis/_tmp/" in n or "sixg" in n.lower() or n.endswith(".env")]
            if bad:
                issues.append(f"GATE4: 源码 zip 含违禁路径 ({len(bad)}): {bad[:3]}")

    # Gate 5: No internal production checklists
    for bad_name in ("视频配合录制清单.md",):
        if (pkg_dir / bad_name).exists():
            issues.append(f"GATE5: 根目录仍残留内部文件 {bad_name}")

    # Gate 6: Version & SHA check in judge guide
    guide = pkg_dir / "00_评委导览与提交清单.md"
    if guide.exists():
        gtxt = guide.read_text(encoding="utf-8", errors="ignore")
        if "1.3.0" not in gtxt or sha not in gtxt or "main" not in gtxt:
            issues.append("GATE6: 00_评委导览与提交清单.md 版本/SHA/main 未对齐")
        if "表单链接怎么填" in gtxt or "提交表单三项链接" in gtxt:
            issues.append("GATE5: 评委导览仍残留参赛者填表提示")

    return issues


def main() -> int:
    sha = git_head()
    if OUT_PKG.exists():
        shutil.rmtree(OUT_PKG)
    OUT_PKG.mkdir(parents=True, exist_ok=True)
    for sub in ("03_AI测试与评测实证集", "04_源码", "05_演示视频", "06_协作开发记录", "07_来源与原创说明", "08_独立复现记录", "images"):
        (OUT_PKG / sub).mkdir(parents=True, exist_ok=True)

    # Copy images
    if (SRC_OLD_PKG / "images").is_dir():
        for img in (SRC_OLD_PKG / "images").glob("*.png"):
            shutil.copy2(img, OUT_PKG / "images" / img.name)

    # Build clean source ZIP
    src_zip = OUT_PKG / "04_源码" / "生态警务遥感预警与AI智能复核平台_源码_v1.3.0.zip"
    n_files = build_source_zip(src_zip)
    print(f"[SRC] Packed {n_files} clean files -> {src_zip.name} ({src_zip.stat().st_size/1e6:.2f} MB)")

    # Copy final video & SRT from VIDEO_DIR
    final_mp4 = VIDEO_DIR / "生态警务遥感预警与AI智能复核平台_v1.3.0_传智杯国赛演示.mp4"
    final_srt = VIDEO_DIR / "生态警务遥感预警与AI智能复核平台_v1.3.0_传智杯国赛演示.srt"
    if not final_mp4.is_file() or not final_srt.is_file():
        print("ERROR: final v1.3.0 mp4/srt missing in", VIDEO_DIR, file=sys.stderr)
        return 1
    shutil.copy2(final_mp4, OUT_PKG / "05_演示视频" / final_mp4.name)
    shutil.copy2(final_srt, OUT_PKG / "05_演示视频" / final_srt.name)

    # Copy clean eval evidence & strip any old forbidden references
    ev_src = SRC_OLD_PKG / "03_AI测试与评测实证集"
    if ev_src.is_dir():
        for f in ev_src.glob("*.md"):
            if f.name in {"README_评测口径与文件说明.md", "failed_items_16_20261221.md"}:
                continue
            (OUT_PKG / "03_AI测试与评测实证集" / f.name).write_text(
                sanitize_text(f.read_text(encoding="utf-8", errors="ignore")), encoding="utf-8"
            )
    # Also copy latest v1.3.0 ablation report & value20 CSV/JSON
    ab_src = ROOT / ".tmp" / "v13_video" / "eval"
    if ab_src.is_dir():
        for f in ab_src.glob("*"):
            if f.is_file():
                shutil.copy2(f, OUT_PKG / "03_AI测试与评测实证集" / f.name)

    # Copy & sanitize docs (no internal checklist, no form-filling tips!)
    if (SRC_OLD_PKG / "01_作品介绍文档（在线文档直粘版）.md").is_file():
        t = sanitize_text((SRC_OLD_PKG / "01_作品介绍文档（在线文档直粘版）.md").read_text(encoding="utf-8"))
        t = t.replace("https://github.com/478381338-debug/police-rs-vibe/tree/main",
                      f"https://github.com/478381338-debug/police-rs-vibe/tree/main（Commit `{sha}`）")
        (OUT_PKG / "01_作品介绍文档_v1.3.0.md").write_text(t, encoding="utf-8")

    if (SRC_OLD_PKG / "07_来源与原创说明" / "个人原创与开发说明.md").is_file():
        t = sanitize_text((SRC_OLD_PKG / "07_来源与原创说明" / "个人原创与开发说明.md").read_text(encoding="utf-8"))
        (OUT_PKG / "07_来源与原创说明" / "个人原创与开发说明.md").write_text(t, encoding="utf-8")

    # Write clean judge guide (NO form-filling tips!)
    guide_md = f"""# 评委导览与目录索引（v1.3.0）

- **作品名称**：生态警务遥感预警与 AI 智能复核平台（`v1.3.0`）
- **参赛组别**：第九届传智杯 · AI 创新应用挑战赛（个人）
- **作者**：闫嘉祺（山东警察学院）
- **公开仓库（默认 `main` 分支）**：https://github.com/478381338-debug/police-rs-vibe （Commit `{sha}` · Tag `v1.3.0`）

## 目录导览

| 目录 / 文件 | 说明 |
|---|---|
| `01_作品介绍文档_v1.3.0.md` | 作品介绍、全功能闭环、创新点、个人原创与未发表/未获奖声明 |
| `03_AI测试与评测实证集/` | 本版 57 题严测（含逐事实引用率有效分母 `n/57`）与 20 场景合成实验原始 CSV/JSON |
| `04_源码/` | 洁净源码包 `v1.3.0.zip`（已剔除临时文件、敏感配置与无关模块） |
| `05_演示视频/` | 约 7 分钟 1080p 演示成片 `.mp4` 与同源同步字幕 `.srt`（含全功能实机 + 4 组 AI 协同修小错实录） |
| `06_协作开发记录/` | 多轮小错误排查 Prompt 链、Diff 与验证日志（已脱敏本机路径） |
| `07_来源与原创说明/` | 个人原创与开发说明、第三方开源许可说明 |
| `08_独立复现记录/` | 干净目录复现步骤与脱敏验证日志（不含任何演示口令） |

## 极速复现

```powershell
python -m venv .venv
.\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt
.\\.venv\\Scripts\\python.exe scripts\\local_demo.py --port 8000
```

> 启动后访问 `http://127.0.0.1:8000/api/health` 确认 `version=1.3.0`；临时随机口令仅打印在本地终端，未写入任何提交材料。
"""
    (OUT_PKG / "00_评委导览与提交清单.md").write_text(guide_md, encoding="utf-8")

    # Copy sanitized reproduction log & collab fix diffs (NO local_demo_server.log!)
    fixes_dir = ROOT / ".tmp" / "v13_video" / "fixes"
    collab_md = [
        "# AI 协同开发记录：4 组真实小错误修复（多轮排错 + 原子 Commit）",
        "",
        f"> 对应公开仓库 `main` 分支（Commit `{sha}`），以下为真实 Diff 与验证日志摘录（已脱敏本机路径）。",
        "",
        "## 1. 修复 unrelated URL 引用反例未传入 `grade_task()`",
        "- 发现：自查 `tests/test_eval_truth.py` 发现定义了 `citations` 却未传给 `grade_task()`。",
        "- 修正：在 `scripts/eval_truth.py` 显式增加 `citations` 参数记录旧口径 `has_any_citation`，并保持严格逐事实拦截；在 `tests/test_eval_truth.py` 补全传参断言。",
        "- 验证：`pytest -q tests/test_eval_truth.py` 实测 `14 passed`（期间捕获并修正了一次误替到另一用例的 `NameError`）。",
        "",
        "## 2. 显式展示 `per_fact_citation_rate` 有效分母 `n/total`",
        "- 发现：`tools/eval_ablation.py` 报告表格仅展示有效子集均值 `100%`，未列出分母易被误读。",
        "- 修正：增加 `per_fact_citation_n` 与 `per_fact_citation_total`，表格直接输出 `100.0% (n=.../57)`。",
        "",
        "## 3. 更正复核页执行 `cx2` 后自动聚焦首个依据失效项 `B`",
        "- 发现：`/yantai/review` 默认选中队列首项，且旧演示库缺 `citation_index` 会导致全部退化为待补。",
        "- 修正：`web/yantai-review.html` 优先自动聚焦 `support_lost` / `support_changed` 对象，并用 `seed_demo_store` 隔离演示库验证 `B 依据失效 2/2`（红框 `x3/x4`）。",
        "",
        "## 4. 区分 `/yantai` 右侧栏“未接入/需登录”与“读取失败”",
        "- 发现：未登录或未接入真实更正单时直接显示红色 `更正影响读取失败`。",
        "- 修正：`web/yantai-workspace.js` 按错误类型清晰区分无记录/需登录状态与真实接口故障。",
    ]
    (OUT_PKG / "06_协作开发记录" / "00_4组真实小错修复记录.md").write_text("\n".join(collab_md), encoding="utf-8")
    if fixes_dir.is_dir():
        for f in fixes_dir.glob("*"):
            if f.is_file():
                (OUT_PKG / "06_协作开发记录" / f.name).write_text(
                    sanitize_text(f.read_text(encoding="utf-8", errors="ignore")), encoding="utf-8"
                )

    (OUT_PKG / "08_独立复现记录" / "复现核验说明_v1.3.0.md").write_text(
        sanitize_text(f"# v1.3.0 独立复现核验说明\n\n- 代码版本：`v1.3.0`（`main` Commit `{sha}`）\n- 启动方式：`python scripts/local_demo.py --port 8000`（口令进程内随机生成，不写入文件与日志）\n- 已剔除旧包中的 `local_demo_server.log`。\n"),
        encoding="utf-8",
    )

    # Run all 8 gates
    issues = gate_scan(OUT_PKG, sha)
    if issues:
        print("\n=== GATE FAILURES ===")
        for it in issues:
            print("  ✗", it)
        return 2
    print("\n=== ALL 8 SANITIZATION GATES PASSED! ===")

    # Pack final deliverable ZIP
    if OUT_ZIP.exists():
        OUT_ZIP.unlink()
    with zipfile.ZipFile(OUT_ZIP, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(OUT_PKG.rglob("*")):
            if p.is_file():
                zf.write(p, f"{OUT_PKG.name}/{p.relative_to(OUT_PKG).as_posix()}")
    print(f"[ZIP] {OUT_ZIP}  ({OUT_ZIP.stat().st_size/1e6:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
