"""F09 试点材料拆分：每个案例按条件生成独立材料，答案与受试材料分离。

输入：R11 试点包（cases/Cxx.md、record_sheet.csv、answer_key.json）。
输出：F09/pilot_pack_v2/{conditions, _frozen, README.md, record_sheet.csv}
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = (ROOT / "outputs/比赛方案/优化验收/review-20261213-205046-4bfdbc"
       / "R11/pilot_pack")
SECTION = re.compile(r"^\*\*(.+?)\*\*：\s*$")


def _split(text: str) -> dict:
    lines = text.splitlines()
    task = ""
    sections: dict[str, list[str]] = {}
    current = None
    for line in lines:
        if line.startswith("**任务**："):
            task = line.split("：", 1)[1].strip()
            continue
        match = SECTION.match(line.strip())
        if match:
            current = match.group(1)
            sections[current] = []
            continue
        if current is not None:
            sections[current].append(line)
    return {"task": task,
            "sections": {key: "\n".join(value).strip()
                         for key, value in sections.items()}}


def _condition_doc(case: str, task: str, name: str, body: str) -> str:
    return (f"# {case} · {name}\n\n"
            f"**任务**：{task}\n\n"
            f"**本条件可读材料**：\n\n{body or '（无）'}\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    out = Path(args.out)
    conditions = out / "conditions"
    frozen = out / "_frozen"
    conditions.mkdir(parents=True, exist_ok=True)
    frozen.mkdir(parents=True, exist_ok=True)

    mapping = [
        ("材料（人工条件）", "human", "人工条件"),
        ("规则条件输出", "rule", "规则条件"),
        ("云辅助条件回执", "cloud", "云辅助条件"),
    ]
    generated = []
    for path in sorted((SRC / "cases").glob("C*.md")):
        parsed = _split(path.read_text(encoding="utf-8"))
        for header, code, label in mapping:
            body = parsed["sections"].get(header, "")
            target = conditions / f"{path.stem}_{code}.md"
            target.write_text(_condition_doc(path.stem, parsed["task"], label, body),
                              encoding="utf-8")
            generated.append(str(target.relative_to(out)).replace("\\", "/"))
    shutil.copy2(SRC / "record_sheet.csv", out / "record_sheet.csv")
    shutil.copy2(SRC / "answer_key.json", frozen / "answer_key.json")
    frozen_meta = {
        "answer_key": "answer_key.json",
        "frozen_by": "执行 AI 从既有试点包复制，未由独立裁定人重新冻结",
        "independent_freeze": False,
        "rule": "答案只放 _frozen，不得进入 conditions 或发给受试者",
    }
    (frozen / "freeze_meta.json").write_text(
        json.dumps(frozen_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    checklist = {
        "cases": len({item.split("/")[1].split("_")[0] for item in generated}),
        "condition_files": len(generated),
        "answer_key_separated": not any("answer" in item for item in generated),
        "conditions": ["human", "rule", "cloud"],
        "generated": generated,
    }
    (out / "pack_manifest.json").write_text(
        json.dumps(checklist, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(checklist, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
