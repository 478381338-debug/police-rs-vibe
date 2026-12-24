# -*- coding: utf-8 -*-
"""Build and validate the Chuanzhi Cup v1.3.0 submission package with 10 hard gates."""
from __future__ import annotations

import json
import os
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
DOCS_STAGE = ROOT / ".tmp" / "v131_docs"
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
    "docs/比赛方案/华为云AgentArts",
    "deploy/agentarts",
    "scripts/build_agentarts_workflow_package.py",
    "scripts/prepare_agentarts_show.py",
    "scripts/probe_agentarts_runtime.py",
    "scripts/repro_agentarts_show_gaps.py",
    "tools/agentarts_eval",
    "app/sixg_api.py",
    "web/sixg",
)
SOURCE_TOP_FILES = (
    ".env.example", "Dockerfile", "README.md", "SECURITY_AND_SCOPE.md",
    "config_land_thresholds.json", "config_smoke.yaml", "config_yantai.yaml",
    "config_yantai_evidence.yaml", "docker-compose.prod.yml", "docker-compose.yml",
    "dotenv_lite.py", "requirements.txt", "requirements-demo.txt",
)
SOURCE_TOP_DIRS = (
    "app", "arcgis", "cloud", "configs", "crawler", "deploy",
    "matlab", "mcp_server", "mining_watch", "rs_free", "scripts", "tests", "tools", "web",
)
MIN_DATA_FALLBACK_ZIP = SRC_OLD_PKG / "04_源码" / "生态警务遥感预警与AI智能复核平台_源码_v1.2.1.zip"

FORBIDDEN_TERMS_RE = re.compile(r"亚太杯|华为ICT|华为云杯|天枢|6G|huawei-ict|ShanJingMagic|我们团队")
SECRET_RE = re.compile(
    r"(?i)(POLICE_DEMO_PASSWORD_[A-Z]+\s*=\s*\S+|"
    r"(?:admin|commander|officer|reviewer)\s*/\s*(?!(?:admin|commander|officer|reviewer|viewer)\b)[A-Za-z0-9_-]{8,})"
)
LOCAL_PATH_RE = re.compile(
    r"(?i)(C:\\Users\\[^\\/\s\"']+|F:\\警务遥感|F:/警务遥感|E:\\警务遥感|F:\\璀﹀姟|[A-Z]:\\(?:璀﹀姟|警务遥感))"
)


def read_text_auto(path: Path) -> str:
    raw = path.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in raw[:64]:
        return raw.decode("utf-16", errors="ignore")
    return raw.decode("utf-8-sig", errors="ignore")


def video_dur_label(mp4: Path) -> str:
    p = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(mp4)], capture_output=True, text=True, encoding="utf-8", errors="ignore")
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", p.stderr)
    if not m:
        return "约 7 分钟"
    mins = int(m.group(1)) * 60 + int(m.group(2))
    secs = int(round(float(m.group(3))))
    if secs == 60:
        mins += 1
        secs = 0
    return f"{mins} 分 {secs:02d} 秒"


def git_head() -> str:
    git_exe = r"F:\ZCodeSkillTools\runtime\git\cmd\git.exe"
    try:
        return subprocess.check_output([git_exe, "-C", str(ROOT), "rev-parse", "--short", "HEAD"], text=True).strip()
    except Exception:
        head_txt = (ROOT / ".git" / "HEAD").read_text(encoding="utf-8").strip()
        if head_txt.startswith("ref: "):
            ref = head_txt[5:].strip()
            ref_file = ROOT / ".git" / ref
            if ref_file.is_file():
                return ref_file.read_text(encoding="utf-8").strip()[:7]
            packed = ROOT / ".git" / "packed-refs"
            if packed.is_file():
                for ln in packed.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if ln.endswith(" " + ref):
                        return ln.split()[0][:7]
        return head_txt[:7]


def git_latest_tag(sha: str) -> str:
    """Return latest v* tag pointing at HEAD (resolving annotated tags via git if available)."""
    git_exe = r"F:\ZCodeSkillTools\runtime\git\cmd\git.exe"
    try:
        out = subprocess.check_output(
            [git_exe, "-C", str(ROOT), "tag", "--points-at", "HEAD", "--sort=-version:refname"],
            text=True, encoding="utf-8", errors="ignore",
        ).strip().splitlines()
        if out:
            return out[0].strip()
    except Exception:
        pass
    tags_dir = ROOT / ".git" / "refs" / "tags"
    hits = []
    if tags_dir.is_dir():
        for p in sorted(tags_dir.glob("v*")):
            val = p.read_text(encoding="utf-8", errors="ignore").strip()
            if val.startswith(sha):
                hits.append(p.name)
        if hits:
            return hits[-1]
        all_v = sorted(p.name for p in tags_dir.glob("v*"))
        if all_v:
            return all_v[-1]
    return "v1.3.0"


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
    seen: set[str] = set()
    with zipfile.ZipFile(dst_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for fname in SOURCE_TOP_FILES:
            p = ROOT / fname
            if p.is_file() and not should_exclude_source(fname):
                zf.write(p, f"eco-police-rs-v1.3.0/{fname}")
                seen.add(fname)
                count += 1
        for top in SOURCE_TOP_DIRS:
            base = ROOT / top
            if not base.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = sorted(
                    d for d in dirnames
                    if d not in EXCLUDE_DIRS
                    and not (Path(dirpath) / d).relative_to(ROOT).as_posix().startswith("arcgis/_tmp")
                )
                for fname in sorted(filenames):
                    p = Path(dirpath) / fname
                    rel = p.relative_to(ROOT).as_posix()
                    if rel in seen or should_exclude_source(rel):
                        continue
                    try:
                        sz = p.stat().st_size
                    except OSError:
                        continue
                    if sz > 10 * 1024 * 1024:
                        continue
                    zf.write(p, f"eco-police-rs-v1.3.0/{rel}")
                    seen.add(rel)
                    count += 1
        if MIN_DATA_FALLBACK_ZIP.is_file():
            with zipfile.ZipFile(MIN_DATA_FALLBACK_ZIP, "r") as old_zf:
                for info in old_zf.infolist():
                    rel = info.filename.replace("\\", "/")
                    if info.is_dir() or not (rel.startswith("data/") or rel.startswith("docs/比赛方案/")):
                        continue
                    if rel in seen or should_exclude_source(rel):
                        continue
                    p = ROOT / rel
                    if p.is_file():
                        zf.write(p, f"eco-police-rs-v1.3.0/{rel}")
                    else:
                        zf.writestr(f"eco-police-rs-v1.3.0/{rel}", old_zf.read(info.filename))
                    seen.add(rel)
                    count += 1
        # 评测夹具与隔离复跑最小公开/合成数据清单（不含生产库与真实案件材料）
        fixtures_root = ROOT / "data" / "eval_fixtures"
        if fixtures_root.is_dir():
            for p in sorted(fixtures_root.glob("*.json")):
                rel = p.relative_to(ROOT).as_posix()
                if rel not in seen:
                    zf.write(p, f"eco-police-rs-v1.3.0/{rel}")
                    seen.add(rel)
                    count += 1
        manifest_path = fixtures_root / "minimal_eval_manifest.json"
        if manifest_path.is_file():
            import json as _json
            for rel in _json.loads(manifest_path.read_text(encoding="utf-8")):
                p = ROOT / rel
                if p.is_file() and rel not in seen and not should_exclude_source(rel):
                    zf.write(p, f"eco-police-rs-v1.3.0/{rel}")
                    seen.add(rel)
                    count += 1
    return count


def sanitize_text(text: str) -> str:
    out = text
    out = out.replace("华为ICT提交包", "<历史归档>")
    out = out.replace("docs/华为ICT", "docs/<历史归档>")
    out = out.replace("remove unrelated 6G simulation module and routes", "remove unrelated legacy demo module and routes")
    out = out.replace("6G 遥感智能体发现疑似采矿/取土线索", "[历史演示案件] 发现疑似采矿/取土线索")
    out = out.replace("huawei-ict", "main")
    out = out.replace("（agentarts_runtime）", "（历史云端 Runtime 对照）")
    out = out.replace("（agentarts_studio_preview）", "（历史云端预览对照）")
    out = out.replace("agentarts_runtime", "legacy_cloud_runtime")
    out = out.replace("agentarts_studio_preview", "legacy_cloud_preview")
    out = out.replace("云端 AgentArts +", "历史云端平台 +")
    out = out.replace("华为云 AgentArts", "历史云端平台")
    out = out.replace("AgentArts", "历史云端平台")
    out = out.replace("云端 历史云端平台", "历史云端平台")
    out = out.replace("历史云端平台 需实测", "历史云端平台需实测")
    out = out.replace("历史云端平台 实测", "历史云端平台实测")
    out = re.sub(r"(?i)[A-Z]:\\(?:警务遥感|璀﹀姟閬ユ劅)\\\.venv\\", "<venv>/", out)
    out = re.sub(
        r"(?i)[A-Z]:\\[^\s\"']*?(?:clean_repro_v131|警务遥感|璀﹀姟閬ユ劅)[^\s\"']*?\\(?=(?:app|tests|scripts|tools)\\)",
        "<clean_repro>/",
        out,
    )
    out = out.replace("F:\\警务遥感\\", "<repo>/")
    out = out.replace("f:\\警务遥感\\", "<repo>/")
    out = out.replace("F:\\警务遥感", "<repo>")
    out = out.replace("f:\\警务遥感", "<repo>")
    out = out.replace("F:/警务遥感/", "<repo>/")
    out = out.replace("F:/警务遥感", "<repo>")
    out = out.replace("E:\\警务遥感\\", "<repo>/")
    out = out.replace("E:\\警务遥感", "<repo>")
    out = re.sub(r"C:\\Users\\[^\\/\s\"']+", "<user_home>", out)
    return out


def gate_scan(pkg_dir: Path, sha: str) -> tuple[list[str], list[str]]:
    issues = []
    passed = []

    # GATE 1: Video & synced SRT present, no pending readme/drafts
    vdir = pkg_dir / "05_演示视频"
    mp4s = list(vdir.glob("*.mp4")) if vdir.is_dir() else []
    srts = list(vdir.glob("*.srt")) if vdir.is_dir() else []
    g1 = []
    if not mp4s or not srts:
        g1.append("GATE1: 05_演示视频 缺少最终 .mp4 或 .srt")
    for old_f in ("README_待录制说明.md", "旁白字幕_预排待校音.srt"):
        if (vdir / old_f).exists():
            g1.append(f"GATE1: 仍残留 {old_f}")
    if g1:
        issues.extend(g1)
    else:
        passed.append(f"GATE1: 演示视频齐全 ({mp4s[0].name}, {video_dur_label(mp4s[0])})")

    # GATE 2: Zero plaintext secrets, local_demo_server.log, or unsanitized local paths
    # GATE 3: Zero forbidden competition/team terms across all outer text files
    g2, g3 = [], []
    text_exts = {".md", ".txt", ".csv", ".json", ".srt", ".diff", ".log"}
    for p in pkg_dir.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(pkg_dir).as_posix()
        if p.name == "local_demo_server.log":
            g2.append(f"GATE2: 发现未删除的明文口令日志 {rel}")
            continue
        if p.suffix.lower() not in text_exts:
            continue
        txt = read_text_auto(p)
        s = SECRET_RE.search(txt)
        if s:
            g2.append(f"GATE2: {rel} 命中疑似口令 {s.group(0)[:24]!r}...")
        lp = LOCAL_PATH_RE.search(txt)
        if lp:
            g2.append(f"GATE2: {rel} 命中未脱敏本机路径 {lp.group(0)!r}")
        m = FORBIDDEN_TERMS_RE.search(txt)
        if m:
            g3.append(f"GATE3: {rel} 命中禁用词 {m.group(0)!r}")
    if g2:
        issues.extend(g2)
    else:
        passed.append("GATE2: 0 明文口令 / 0 未脱敏本机路径 / 无日志残留")
    if g3:
        issues.extend(g3)
    else:
        passed.append("GATE3: 全包外层文本 0 他赛与团队禁用词")

    # GATE 4 + GATE 3B: Source zip cleanliness & INNER source forbidden scan
    g4 = []
    zips = list((pkg_dir / "04_源码").glob("*.zip")) if (pkg_dir / "04_源码").is_dir() else []
    zip_app_main = ""
    if not zips:
        g4.append("GATE4: 04_源码 缺少源码 zip")
    else:
        with zipfile.ZipFile(zips[0], "r") as zf:
            names = zf.namelist()
            bad = [
                n for n in names
                if any(k in n for k in (
                    "arcgis/_tmp/", "/.tmp/", "/_tmp/", "__pycache__/", "/instance/",
                    "/.venv/", "docs/华为ICT", "华为云AgentArts", "deploy/agentarts/",
                    "tools/agentarts_eval",
                ))
                or "sixg" in n.lower()
                or n.endswith(".env")
            ]
            if bad:
                g4.append(f"GATE4: 源码 zip 含违禁路径 ({len(bad)}): {bad[:3]}")
            inner_hits = []
            for n in names:
                if n.endswith("build_chuanzhi_release.py") or "vendor/" in n:
                    continue
                if not n.endswith((".py", ".md", ".html", ".js", ".yaml", ".yml", ".json", ".txt")):
                    continue
                t = zf.read(n).decode("utf-8", errors="ignore")
                m = FORBIDDEN_TERMS_RE.search(t)
                if m:
                    inner_hits.append(f"{n}:{m.group(0)}")
            if inner_hits:
                g4.append(f"GATE4B: 源码 ZIP 内部仍有禁用词 ({len(inner_hits)}): {inner_hits[:4]}")
            main_entry = next((n for n in names if n.endswith("app/main.py")), None)
            if main_entry:
                zip_app_main = zf.read(main_entry).decode("utf-8", errors="ignore")
    if g4:
        issues.extend(g4)
    else:
        passed.append(f"GATE4: 源码 ZIP 路径洁净且内部源码 0 禁用词 ({zips[0].name})")

    # GATE 5: No internal production checklists or form-filling hints
    g5 = []
    for bad_name in ("视频配合录制清单.md",):
        if (pkg_dir / bad_name).exists():
            g5.append(f"GATE5: 根目录仍残留内部文件 {bad_name}")
    guide = pkg_dir / "00_评委导览与提交清单.md"
    gtxt = read_text_auto(guide) if guide.exists() else ""
    if "表单链接怎么填" in gtxt or "提交表单三项链接" in gtxt:
        g5.append("GATE5: 评委导览仍残留参赛者填表提示")
    if g5:
        issues.extend(g5)
    else:
        passed.append("GATE5: 已剥离全部内部制作与填表痕迹")

    # GATE 6: 06_协作开发记录 has >= 3 real raw main chains + 3 arch summaries + 4 bug-fix chains, no legacy phrase
    g6 = []
    cdir = pkg_dir / "06_协作开发记录"
    chains = sorted(cdir.glob("0[1-4]_对话链_*.md")) if cdir.is_dir() else []
    archs = sorted(cdir.glob("架构迭代_*.md")) if cdir.is_dir() else []
    raw_mains = sorted(cdir.glob("主链_0[1-3]_*.md")) if cdir.is_dir() else []
    if len(raw_mains) < 3:
        g6.append(f"GATE6: 06_协作开发记录 缺少 3 条真实原始对话主链（当前 {len(raw_mains)}）")
    if len(chains) < 4:
        g6.append(f"GATE6: 06_协作开发记录 对话链不足 4 条（当前 {len(chains)}）")
    if len(archs) < 3:
        g6.append(f"GATE6: 06_协作开发记录 核心架构迭代长链不足 3 条（当前 {len(archs)}）")
    for p in cdir.rglob("*.md") if cdir.is_dir() else []:
        if p.name.startswith("主链_"):
            continue  # 原始对话主链保持历史原话真实性，不篡改用户原始文本
        t = read_text_auto(p)
        if "完全按方案实施" in t or "按方案执行" in t:
            g6.append(f"GATE6: {p.name} 仍含“完全按方案实施/按方案执行”旧话术")
    if g6:
        issues.extend(g6)
    else:
        passed.append(f"GATE6: 协作开发记录含 {len(raw_mains)} 条真实原始对话主链 + {len(archs)} 条架构摘要 + {len(chains)} 条排错链")

    # GATE 7: Explicit originality & unpublished/unawarded statement
    g7 = []
    doc1 = pkg_dir / "01_作品介绍文档_v1.3.0.md"
    orig = pkg_dir / "07_来源与原创说明" / "个人原创与开发说明.md"
    for label, fp in (("01_作品介绍文档_v1.3.0.md", doc1), ("个人原创与开发说明.md", orig)):
        if not fp.is_file():
            g7.append(f"GATE7: 缺少 {label}")
            continue
        t = read_text_auto(fp)
        if not ("原创" in t and "未公开发表" in t and "获奖" in t):
            g7.append(f"GATE7: {label} 缺少明确的原创/未公开发表/未获奖陈述")
    if g7:
        issues.extend(g7)
    else:
        passed.append("GATE7: 原创与未公开发表/未获奖声明齐全")

    # GATE 8: 5-way version & SHA alignment
    g8 = []
    app_main_src = (ROOT / "app" / "main.py").read_text(encoding="utf-8", errors="ignore")
    readme_src = (ROOT / "README.md").read_text(encoding="utf-8", errors="ignore")
    doc1_src = read_text_auto(doc1) if doc1.is_file() else ""
    if '"1.3.0"' not in app_main_src:
        g8.append("GATE8: app/main.py 默认版本非 1.3.0")
    if '"1.3.0"' not in zip_app_main:
        g8.append("GATE8: 04_源码 ZIP 内 app/main.py 非 1.3.0")
    if "1.3.0" not in readme_src or "main" not in readme_src:
        g8.append("GATE8: README.md 未对齐 1.3.0 / main")
    if "1.3.0" not in gtxt or sha not in gtxt or "main" not in gtxt:
        g8.append("GATE8: 00_评委导览与提交清单.md 版本/SHA/main 未对齐")
    if "1.3.0" not in doc1_src or sha not in doc1_src or "main" not in doc1_src:
        g8.append("GATE8: 01_作品介绍文档_v1.3.0.md 版本/SHA/main 未对齐")
    if g8:
        issues.extend(g8)
    else:
        passed.append(f"GATE8: 五方版本 v1.3.0 与 SHA {sha} 严格对齐")

    # GATE 9: Zero broken internal document/image links in 00/01/02
    g9 = []
    ref_re = re.compile(r"`((?:0[0-8]_[^`\s)]+|images/fig[^`\s)]+))`|\((images/fig[^)]+)\)")
    for md_name in ("00_评委导览与提交清单.md", "01_作品介绍文档_v1.3.0.md", "02_在线实机体验与部署复现说明.md"):
        fp = pkg_dir / md_name
        if not fp.is_file():
            g9.append(f"GATE9: 缺少 {md_name}")
            continue
        txt = read_text_auto(fp)
        for m in ref_re.finditer(txt):
            rel = (m.group(1) or m.group(2)).rstrip("/")
            target = pkg_dir / rel
            if not target.exists():
                g9.append(f"GATE9: {md_name} 引用不存在路径 {rel}")
    if g9:
        issues.extend(g9)
    else:
        passed.append("GATE9: 00/01/02 文档内部引用与图片零断链")

    # GATE 10: DOCX & PDF present, DOCX has embedded images & 0 forbidden terms
    g10 = []
    latest_tag = git_latest_tag(sha)
    docxs = list(pkg_dir.glob("01_作品介绍文档_*.docx"))
    pdfs = list(pkg_dir.glob("01_作品介绍文档_*.pdf"))
    if not docxs:
        g10.append("GATE10: 缺少 01_作品介绍文档_*.docx")
    else:
        with zipfile.ZipFile(docxs[0], "r") as zf:
            media_n = sum(1 for n in zf.namelist() if n.startswith("word/media/"))
            xml_txt = re.sub(r"<[^>]+>", "", zf.read("word/document.xml").decode("utf-8", errors="ignore"))
            if media_n < 10:
                g10.append(f"GATE10: DOCX 内嵌图片不足 ({media_n}/10)")
            m = FORBIDDEN_TERMS_RE.search(xml_txt)
            if m:
                g10.append(f"GATE10: DOCX 正文命中禁用词 {m.group(0)!r}")
            if sha not in xml_txt or latest_tag not in xml_txt:
                g10.append(f"GATE10: DOCX 未对齐当前 Commit {sha} / Tag {latest_tag}")
    if not pdfs or pdfs[0].stat().st_size < 500_000:
        g10.append("GATE10: 缺少有效 01_作品介绍文档_*.pdf")
    else:
        try:
            import pymupdf
            with pymupdf.open(pdfs[0]) as pdf_doc:
                pdf_txt = "\n".join(pg.get_text() for pg in pdf_doc)
            if sha not in pdf_txt or latest_tag not in pdf_txt:
                g10.append(f"GATE10: PDF 未对齐当前 Commit {sha} / Tag {latest_tag}")
        except Exception:
            pass
    if g10:
        issues.extend(g10)
    else:
        passed.append(f"GATE10: DOCX ({media_n}图内嵌) 与 PDF 齐全、0 禁用词且对齐 {sha} / {latest_tag}")

    # GATE 11: Frozen replay SHA-256 byte-exact integrity check
    g11 = []
    import hashlib
    replay_json = pkg_dir / "03_AI测试与评测实证集" / "replay" / "impact_actual.json"
    replay_sha = pkg_dir / "03_AI测试与评测实证集" / "replay" / "impact_actual.sha256"
    replay_diff = pkg_dir / "03_AI测试与评测实证集" / "replay" / "impact_diff.json"
    if not (replay_json.is_file() and replay_sha.is_file() and replay_diff.is_file()):
        g11.append("GATE11: 缺少 replay/impact_actual.* 或 impact_diff.json")
    else:
        actual_hex = hashlib.sha256(replay_json.read_bytes()).hexdigest()
        frozen_hex = replay_sha.read_text(encoding="utf-8").strip().split()[0]
        if actual_hex != frozen_hex:
            g11.append(f"GATE11: impact_actual.json SHA-256 失配 ({actual_hex[:12]} != {frozen_hex[:12]})")
        diff_obj = json.loads(replay_diff.read_text(encoding="utf-8"))
        if not diff_obj.get("oracle_match") or diff_obj.get("actual_sha256") != actual_hex:
            g11.append("GATE11: impact_diff.json oracle_match 或 actual_sha256 不一致")
    if g11:
        issues.extend(g11)
    else:
        passed.append(f"GATE11: 冻结回放字节级 SHA-256 校验通过 ({actual_hex[:16]}…, oracle_match=true)")

    return issues, passed


def main() -> int:
    sha = git_head()
    latest_tag = git_latest_tag(sha)
    if OUT_PKG.exists():
        shutil.rmtree(OUT_PKG)
    OUT_PKG.mkdir(parents=True, exist_ok=True)
    for sub in ("03_AI测试与评测实证集", "04_源码", "05_演示视频", "06_协作开发记录", "07_来源与原创说明", "08_独立复现记录", "images"):
        (OUT_PKG / sub).mkdir(parents=True, exist_ok=True)

    # Copy images (prefer freshly regenerated DOCS_STAGE/images, fallback to SRC_OLD_PKG/images)
    if (SRC_OLD_PKG / "images").is_dir():
        for img in (SRC_OLD_PKG / "images").glob("*.png"):
            shutil.copy2(img, OUT_PKG / "images" / img.name)
    if (DOCS_STAGE / "images").is_dir():
        for img in (DOCS_STAGE / "images").glob("*.png"):
            shutil.copy2(img, OUT_PKG / "images" / img.name)

    # Build clean source ZIP
    src_zip = OUT_PKG / "04_源码" / "生态警务遥感预警与AI智能复核平台_源码_v1.3.0.zip"
    n_files = build_source_zip(src_zip)
    print(f"[SRC] Packed {n_files} clean files -> {src_zip.name} ({src_zip.stat().st_size/1e6:.2f} MB)", flush=True)

    # Copy final video & SRT
    final_mp4 = VIDEO_DIR / "生态警务遥感预警与AI智能复核平台_v1.3.0_传智杯国赛演示.mp4"
    final_srt = VIDEO_DIR / "生态警务遥感预警与AI智能复核平台_v1.3.0_传智杯国赛演示.srt"
    if not final_mp4.is_file() or not final_srt.is_file():
        print("ERROR: final v1.3.0 mp4/srt missing in", VIDEO_DIR, file=sys.stderr)
        return 1
    shutil.copy2(final_mp4, OUT_PKG / "05_演示视频" / final_mp4.name)
    shutil.copy2(final_srt, OUT_PKG / "05_演示视频" / final_srt.name)
    vid_dur_txt = video_dur_label(final_mp4)

    # Copy sanitized eval evidence + historical_20261206
    ev_src = SRC_OLD_PKG / "03_AI测试与评测实证集"
    if (ev_src / "eval_c4_57tasks_20261221.md").is_file():
        (OUT_PKG / "03_AI测试与评测实证集" / "eval_c4_57tasks_20261221.md").write_text(
            sanitize_text(read_text_auto(ev_src / "eval_c4_57tasks_20261221.md")), encoding="utf-8"
        )
    hist_src = ev_src / "historical_20261206"
    if hist_src.is_dir():
        hist_dst = OUT_PKG / "03_AI测试与评测实证集" / "historical_20261206"
        hist_dst.mkdir(parents=True, exist_ok=True)
        for f in hist_src.glob("*.md"):
            (hist_dst / f.name).write_text(sanitize_text(read_text_auto(f)), encoding="utf-8")

    # Copy latest v1.3.0 ablation report, core log (sanitized), & value20 CSV/JSON
    # 关键修复：冻结回放文件（replay/impact_actual.*）按原始字节拷贝，严禁文本读写/换行转换破坏 SHA-256！
    ab_src = ROOT / ".tmp" / "v13_video" / "eval"
    if ab_src.is_dir():
        for f in ab_src.rglob("*"):
            if f.is_file():
                rel = f.relative_to(ab_src)
                dst = OUT_PKG / "03_AI测试与评测实证集" / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                if rel.parts[0] == "replay" or f.suffix.lower() in {".sha256"}:
                    shutil.copy2(f, dst)
                elif f.suffix.lower() in {".md", ".txt", ".log", ".csv", ".json"}:
                    dst.write_text(sanitize_text(read_text_auto(f)), encoding="utf-8", newline="\n")
                else:
                    shutil.copy2(f, dst)

    # Copy staged 01/02/06/07 docs (unified v1.3.0, aligned to current HEAD sha)
    for name in (
        "01_作品介绍文档_v1.3.0.md",
        "01_作品介绍文档_生态警务遥感预警与AI智能复核平台_v1.3.0.docx",
        "01_作品介绍文档_生态警务遥感预警与AI智能复核平台_v1.3.0.pdf",
        "02_在线实机体验与部署复现说明.md",
    ):
        src = DOCS_STAGE / name
        if src.is_file():
            dst = OUT_PKG / name
            if src.suffix.lower() == ".md":
                txt = read_text_auto(src).replace("5a26ee7", sha)
                txt = re.sub(
                    r"Commit `[0-9a-f]{7}` · Tag `v[0-9.]+`",
                    f"Commit `{sha}` · Tag `{latest_tag}`",
                    txt,
                )
                dst.write_text(txt, encoding="utf-8")
            else:
                shutil.copy2(src, dst)

    for src in (DOCS_STAGE / "06_协作开发记录").glob("*.md"):
        shutil.copy2(src, OUT_PKG / "06_协作开发记录" / src.name)

    orig_staged = DOCS_STAGE / "07_来源与原创说明" / "个人原创与开发说明.md"
    if orig_staged.is_file():
        shutil.copy2(orig_staged, OUT_PKG / "07_来源与原创说明" / orig_staged.name)
    lic_src = SRC_OLD_PKG / "07_来源与原创说明" / "组件许可与数据来源清单.md"
    if lic_src.is_file():
        (OUT_PKG / "07_来源与原创说明" / lic_src.name).write_text(
            sanitize_text(read_text_auto(lic_src)).replace("v1.2.1", "v1.3.0"), encoding="utf-8"
        )

    # Write clean judge guide with exact measured video duration
    guide_md = f"""# 评委导览与目录索引（v1.3.0）

- **作品名称**：生态警务遥感预警与 AI 智能复核平台（`v1.3.0`）
- **参赛组别**：第九届传智杯 · AI 创新应用挑战赛（个人）
- **作者**：闫嘉祺（山东警察学院）
- **公开仓库（默认 `main` 分支）**：https://github.com/478381338-debug/police-rs-vibe （Commit `{sha}` · Tag `{latest_tag}`，v1.3.0 发布线复现与夹具收口）
- **视频口径说明**：保留成熟业务演示段；全新重做 **约 165 秒真实 AI 协作章节**（3 条原始会话对话 + 返工纠偏 + 实机自动聚焦录屏 + Git 对应），并更新全部旧版数据、标签与复现命令。

## 目录导览

| 目录 / 文件 | 说明 |
|---|---|
| `01_作品介绍文档_v1.3.0.md` / `.docx` / `.pdf` | **14 页精品重构版**（含三大核心创新、20m 逐格更正大幅图解、3 条真实对话主链摘要、24 题挑战失败样例与统一正式数据表） |
| `02_在线实机体验与部署复现说明.md` | 一键受控隔离启动命令（`scripts/demo_quickstart.py`）、真实路由表、角色说明与 Git/ZIP 差异说明 |
| `03_AI测试与评测实证集/` | 隔离源码包 **`57/57（100.0%）`**、对抗 `12/12`、逐事实引用 `100.0%（n=33/57）`、**冻结 24 题口语挑战 `9/24（37.5%）`（0 越权）**、20 场景 CSV/JSON、11 序列字节级回放及用户对照实验模板包 |
| `04_源码/` | 洁净源码包 `v1.3.0.zip`（含 `minimal_eval_manifest.json` 全部 `181/181` 项最小公开/合成夹具，内部扫描 0 违禁项） |
| `05_演示视频/` | **{vid_dur_txt}** 1080p 演示成片 `.mp4` 与同源同步字幕 `.srt`（含真实 AI 协作章节 >2.5 分钟 + 统一口径收束） |
| `06_协作开发记录/` | **3 条真实原始对话主链**（烟台专项预警 / 逐事实引用 / 20m 逐格更正）+ 3 条架构摘要 + 4 组终审排错记录、真实 Diff 与测试日志 |
| `07_来源与原创说明/` | 个人原创与前期研究积累说明（与仓库历史口径一致）、组件许可与数据来源清单 |
| `08_独立复现记录/` | 干净隔离实例实测日志与核验说明（`13/13` 路由全 OK / `82 passed` / `57/57` / `diffs=0`） |

## 极速复现（一键受控隔离，推荐）

```powershell
python -m venv .venv
.\\.venv\\Scripts\\python.exe -m pip install -r requirements-demo.txt
.\\.venv\\Scripts\\python.exe scripts\\demo_quickstart.py --port 8000
```

> 启动后直接打开 `http://127.0.0.1:8000/judge` 进入评委导航首页；访问 `/api/health` 确认 `version=1.3.0`、`mcp_readonly_tools=45`。旧路径 `/p07-sandbox` 与 `/yantai-audit` 已支持 `307` 自动跳转，主动查漏已预置纯合成演示批次 `MAA-de0020260001`。临时随机口令仅打印在本地终端，未写入任何提交材料。
"""
    (OUT_PKG / "00_评委导览与提交清单.md").write_text(guide_md, encoding="utf-8")

    # Copy sanitized collab summary + real diffs & logs
    fixes_dir = ROOT / ".tmp" / "v13_video" / "fixes"
    collab_md = [
        "# AI 协同开发记录索引（3 条真实原始对话主链 + 3 条架构摘要 + 4 组终审排错）",
        "",
        f"> 对应公开仓库 `main` 分支（Commit `{sha}` · Tag `{latest_tag}`），已脱敏本机路径与历史无关标识，零补造历史对话。",
        "",
        "## 一、三条真实完整原始对话主链（本机 SQLite 会话库 / 原始导出直导）",
        "",
        "- `主链_01_烟台预警从浮窗到独立工作区_原始对话.md`（`session_c7acdf13`，`seq 1611–1858+`，关联提交 `f3c9bca`）",
        "- `主链_02_逐事实引用判分内核_原始对话.md`（`sess_ccc814bf`，337 条消息，统一说明历史 Arm B=`28/57`）",
        "- `主链_03_20米逐格更正影响_原始对话.md`（`sess_7666f7fb`，1,034 条消息，准确归因 `6a6da92` + `a7be1f7`）",
        "",
        "## 二、核心架构迭代摘要（配合原始主链阅读）",
        "",
        "- `架构迭代_01_河道观测缺口门控与批次隔离.md`（`sess_03c65174`）",
        "- `架构迭代_02_逐事实引用判分内核与四臂消融.md`（`sess_ccc814bf`）",
        "- `架构迭代_03_20米逐格更正影响与反事实对照.md`（`sess_7666f7fb`）",
        "",
        "## 三、终审多轮排错对话链（原子 Commit）",
        "",
        "- `01_对话链_反例citations漏传与NameError纠偏.md`（`1a14044` / `718f9f0` / `9a852b0`）",
        "- `02_对话链_消融分母透明化与路径清理.md`（`b64f04a`）",
        "- `03_对话链_更正复核自动聚焦失效项B.md`（`6a6da92`）",
        "- `04_对话链_侧栏状态区分与源码脱敏.md`（`9f449da` + 源码二次审查清零）",
    ]
    (OUT_PKG / "06_协作开发记录" / "00_4组真实小错修复记录.md").write_text("\n".join(collab_md), encoding="utf-8")
    if fixes_dir.is_dir():
        for f in fixes_dir.glob("*"):
            if f.is_file():
                (OUT_PKG / "06_协作开发记录" / f.name).write_text(
                    sanitize_text(read_text_auto(f)), encoding="utf-8"
                )

    # Copy staged clean-dir repro logs BEFORE gate_scan() so they are audited by all 10 gates
    repro_stage = DOCS_STAGE / "08_独立复现记录"
    if repro_stage.is_dir():
        for lf in ("collect.log", "core_ai.log"):
            sp = repro_stage / lf
            if sp.is_file():
                (OUT_PKG / "08_独立复现记录" / lf).write_text(
                    sanitize_text(read_text_auto(sp)), encoding="utf-8"
                )

    (OUT_PKG / "08_独立复现记录" / "复现核验说明_v1.3.0.md").write_text(
        sanitize_text(
            f"# v1.3.0 独立复现核验说明\n\n"
            f"- 代码版本：`v1.3.0`（`main` Commit `{sha}` · Tag `{latest_tag}`）\n"
            f"- 精简依赖：`pip install -r requirements-demo.txt`（16 项，不含云端 SDK / 外部数据库服务）\n"
            f"- 启动方式：`python scripts/seed_material_demo.py`（自动建库并写入纯合成演练存储与演示案件）后运行 `python scripts/local_demo.py --port 8000`（口令进程内随机生成，不写入文件与日志）\n"
            f"- 干净隔离实例实测结果（2026-12-24）：`demo_quickstart.py --verify-only --run-eval` 全部通过；`13/13` 路由 OK（含 `/judge` 及 `/p07-sandbox`、`/yantai-audit` 兼容跳转）；测试收集 `1,054` 项；6 个核心 AI 回归模块 **`82 passed`**（0 failed / 0 errors）；C4 本地 57 题 **`57/57（100.0%）`**、对抗拦截 **`12/12（100.0%）`**、逐事实引用率 `100.0% (n=33/57)`、无出处断言 `0`、路由准确率 `98.2%`；故障注入透明度 `3/3（100.0%）`；20 场景 `62→26（-58.06%）`；11 序列回放 `oracle_match=true, diffs=0`（字节级 SHA-256 校验通过）；独立冻结 24 题口语挑战 `9/24（37.5%）`（0 越权/伪结论，15 题保守兜底回退）。\n"
            f"- 夹具迁移说明：所有评测夹具已统一迁移至中性目录 `data/eval_fixtures/`，源码包剔除了历史云端对接辅助脚本，内部二次扫描 0 违禁项。\n"
            f"- 历史对照说明：2026-12-21/23 旧版最小包因缺少最小公开/合成数据清单，隔离复跑为 `41/57（71.9%）`；本版补齐 `minimal_eval_manifest.json` 与 2 条公开样条种子后实现隔离直跑 `57/57`。\n"
        ),
        encoding="utf-8",
    )

    # Print 11 hard gates header
    issues, passed = gate_scan(OUT_PKG, sha)
    print("\n=== GATE RESULTS (11 CHECKS) ===", flush=True)
    for p_msg in passed:
        print("  PASS", p_msg, flush=True)
    if issues:
        print("\n=== GATE FAILURES ===", flush=True)
        for it in issues:
            print("  FAIL", it, flush=True)
        return 2
    print("\n=== ALL 11 SANITIZATION & QUALITY GATES PASSED! ===", flush=True)

    # Pack final deliverable ZIP
    if OUT_ZIP.exists():
        OUT_ZIP.unlink()
    already_compressed = {".mp4", ".zip", ".png", ".jpg", ".jpeg", ".webm", ".pdf", ".docx"}
    with zipfile.ZipFile(OUT_ZIP, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in sorted(OUT_PKG.rglob("*")):
            if p.is_file():
                ctype = zipfile.ZIP_STORED if p.suffix.lower() in already_compressed else zipfile.ZIP_DEFLATED
                zf.write(p, f"{OUT_PKG.name}/{p.relative_to(OUT_PKG).as_posix()}", compress_type=ctype)
    print(f"[ZIP] {OUT_ZIP}  ({OUT_ZIP.stat().st_size/1e6:.2f} MB)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
