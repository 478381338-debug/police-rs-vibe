"""本地 Skill 加载：与 AgentArts 控制台共享同一份 SKILL.md 事实源。

只解析 frontmatter（name/description）、元数据表（版本/依赖工具/输出门控）
与“禁用边界”小节；文件缺失或格式异常时跳过该 Skill，不影响主流程。
"""
from __future__ import annotations

import re
import threading
from pathlib import Path

from app import config

SKILL_ROOT = Path(config.ROOT) / "docs" / "比赛方案" / "skills"
_CACHE: dict = {"sig": None, "skills": []}
_LOCK = threading.Lock()


def _frontmatter(text: str) -> dict[str, str]:
    found = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
    meta: dict[str, str] = {}
    if not found:
        return meta
    for line in found.group(1).splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        meta[key.strip()] = value.strip()
    return meta


def _table_value(text: str, label: str) -> str:
    found = re.search(rf"^\|\s*{re.escape(label)}\s*\|\s*(.+?)\s*\|$", text, re.M)
    return found.group(1).strip() if found else ""


def _section(text: str, title: str) -> str:
    found = re.search(rf"^##\s*{re.escape(title)}\s*\n(.*?)(?=^##\s|\Z)", text, re.M | re.S)
    return found.group(1) if found else ""


def _bullets(section: str) -> list[str]:
    return [
        re.sub(r"^[-*]\s*", "", line).strip()
        for line in section.splitlines()
        if re.match(r"^\s*[-*]\s+", line)
    ]


def _parse_skill(path: Path) -> dict | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    meta = _frontmatter(text)
    name = meta.get("name") or path.parent.name.removeprefix("skill-")
    if not name:
        return None
    tools_value = _table_value(text, "依赖工具")
    gates_value = _table_value(text, "输出门控")
    return {
        "name": name,
        "description": meta.get("description", ""),
        "version": _table_value(text, "版本") or "0.0.0",
        "region": _table_value(text, "适用区域"),
        "tools": re.findall(r"`([a-z][a-z0-9_]*)`", tools_value),
        "gates": (
            re.findall(r"`([a-z_]+)`", gates_value)
            or [g.strip(" `") for g in re.split(r"[/／]", gates_value) if g.strip(" `")]
        ),
        "boundaries": _bullets(_section(text, "禁用边界")),
        "path": str(path.relative_to(config.ROOT)).replace("\\", "/"),
    }


def load_skills(refresh: bool = False) -> list[dict]:
    files = sorted(SKILL_ROOT.glob("skill-*/SKILL.md")) if SKILL_ROOT.is_dir() else []
    try:
        sig = tuple((str(path), path.stat().st_mtime) for path in files)
    except OSError:
        sig = tuple(str(path) for path in files)
    with _LOCK:
        if not refresh and _CACHE["sig"] == sig:
            return list(_CACHE["skills"])
        skills = []
        for path in files:
            parsed = _parse_skill(path)
            if parsed:
                skills.append(parsed)
        _CACHE["sig"] = sig
        _CACHE["skills"] = skills
        return list(skills)


def by_name(name: str) -> dict | None:
    for skill in load_skills():
        if skill["name"] == name:
            return skill
    return None


def consult(intent: str | None = None, decision_gate: str | None = None,
            message: str = "") -> list[dict]:
    """按意图、门控和问题关键词激活 Skill，最多返回 3 个。"""
    text = message or ""
    gate = (decision_gate or "").strip().lower()
    chosen: list[dict] = []

    def add(name: str) -> None:
        skill = by_name(name)
        if skill and all(item["name"] != name for item in chosen):
            chosen.append(skill)

    if gate == "exclude" or re.search(r"反证|负样本|排除|误报", text):
        add("counter-evidence")
    if re.search(r"变化检测|变化监测|新变化|影像对比|影像比对|新影像|图斑|裸地扩张|变化斑块|变了什么", text):
        add("change-detection")
    if gate in ("retain", "need_more", "gap_stop") or intent in (
        "discovery", "overview", "tool",
    ):
        add("disturbance-triage")
    if intent == "compliance" or gate == "need_more" or re.search(r"法条|取证|许可|红线|合规", text):
        add("legal-gap-check")
    if intent == "dispatch" or gate == "retain" or re.search(r"到达|派单|现场核查", text):
        add("field-dispatch")
    if intent == "review_plan" or re.search(r"补查计划|班次补查|补查草案|排班|影像名额|资源预算", text):
        add("review-plan")
    return chosen[:3]


def applied(skills: list[dict]) -> list[dict]:
    return [
        {"name": item["name"], "version": item["version"], "path": item["path"]}
        for item in skills
    ]


def boundary_text(skills: list[dict]) -> str:
    lines = []
    for skill in skills:
        for rule in skill.get("boundaries") or []:
            line = f"- [{skill['name']}] {rule}"
            if line not in lines:
                lines.append(line)
    return "\n".join(lines)