"""构建天枢 Windows 演示安装包的 payload 与发布 ZIP。"""
from __future__ import annotations

import os
import zipfile
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
STAGE = ROOT / "installer" / "stage"
DIST = ROOT / "dist"
PAYLOAD = STAGE / "payload.zip"

SKIP_DIRS = {
    ".git", ".venv", "venv", "__pycache__", "instance", "logs", "refs", "tools",
    "_tmp", "dist", "installer", "node_modules", ".pytest_cache",
}
SKIP_PREFIXES = ("instance_", "instance-", "yantai_")
SKIP_DATA_DIRS = {
    "cache", "tile_cache", "thumbs", "ndvi_cache", "ndvi_daily_cache",
}
SKIP_DOC_DIRS = {"video", "report", "style-lab", "assets"}
SKIP_SUFFIXES = {".mp4", ".mov", ".avi", ".mkv", ".log", ".pyc"}

ROOT_FILES = {
    "requirements.txt", "README.md", "PLATFORM_ROADMAP.md", ".env.example",
    "Dockerfile", "docker-compose.yml", ".dockerignore",
}
ROOT_PREFIXES = ("start_", "install_autostart", "run_tunnel")
INCLUDE_DIRS = {"app", "web", "data", "crawler", "scripts", "deploy", "fixed_domain", "arcgis", "matlab", "docs"}


def keep(path: Path) -> bool:
    rel = path.relative_to(ROOT)
    parts = rel.parts
    if not parts:
        return False
    if parts[0] in SKIP_DIRS:
        return False
    if any(p.startswith(SKIP_PREFIXES) for p in parts):
        return False
    if len(parts) > 1 and parts[0] == "deploy" and parts[1] == "huggingface":
        return False
    if len(parts) > 1 and parts[0] == "data" and any(p in SKIP_DATA_DIRS for p in parts[1:]):
        return False
    if len(parts) > 1 and parts[0] == "docs" and any(p in SKIP_DOC_DIRS for p in parts[1:]):
        return False
    if path.suffix.lower() in SKIP_SUFFIXES:
        return False
    return True


def build_icon() -> None:
    src = ROOT / "web" / "icon-192.png"
    dst = ROOT / "web" / "tianshu.ico"
    if src.exists():
        img = Image.open(src).convert("RGBA")
        img.save(dst, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
        print(f"icon: {dst} ({dst.stat().st_size} bytes)")


def build_payload() -> None:
    STAGE.mkdir(parents=True, exist_ok=True)
    files: list[Path] = []
    for name in INCLUDE_DIRS:
        base = ROOT / name
        if not base.exists():
            continue
        for current, dirs, names in os.walk(base):
            cur = Path(current)
            dirs[:] = [d for d in dirs if keep(cur / d)]
            for n in names:
                p = cur / n
                if keep(p):
                    files.append(p)
    for p in ROOT.iterdir():
        if p.is_file() and (p.name in ROOT_FILES or p.name.startswith(ROOT_PREFIXES)):
            files.append(p)
    wheels = ROOT / "installer" / "wheels"
    if wheels.exists():
        files.extend(sorted(wheels.glob("*.whl")))

    with zipfile.ZipFile(PAYLOAD, "w", zipfile.ZIP_DEFLATED, compresslevel=5) as zf:
        for p in files:
            arc = p.relative_to(ROOT)
            if p.parent.name == "wheels" and p.parent.parent.name == "installer":
                arc = Path("wheels") / p.name
            zf.write(p, arc.as_posix())
    print(f"payload: {PAYLOAD} ({PAYLOAD.stat().st_size / 1024 / 1024:.1f} MB, {len(files)} files)")


def build_release_zip() -> None:
    DIST.mkdir(parents=True, exist_ok=True)
    out = DIST / "天枢智能体-1.2.0-Windows-x64.zip"
    stage_files = [
        "install.bat", "install.ps1", "uninstall.bat", "uninstall.ps1",
        "README.txt", "payload.zip", "python-3.12.10-amd64.exe",
    ]
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=5) as zf:
        for name in stage_files:
            p = STAGE / name
            if p.exists():
                zf.write(p, name)
    print(f"release zip: {out} ({out.stat().st_size / 1024 / 1024:.1f} MB)")


if __name__ == "__main__":
    build_icon()
    build_payload()
    build_release_zip()