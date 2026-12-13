"""把知识库材料切分成带版本元数据的检索单元。

用法：
    .venv\\Scripts\\python.exe scripts/build_knowledge_index.py

元数据是显式清单，不按文件名或修改时间猜测有效期。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

KB = ROOT / "docs" / "比赛方案" / "知识库"
DEFAULT_OUT = ROOT / "data" / "knowledge_index" / "docs.jsonl"

# doc_id: (文件名, region, revision, valid_from, available_at, kind)
MANIFEST = {
    "law-draft": ("01_生态警务法条草稿_17条.md", "all", "v1",
                  "2025-01-01T00:00:00+08:00", "2025-12-01T00:00:00+08:00", "rule"),
    "p07-card": ("02_烟台P07试点模型卡_v2.md", "yantai", "v2",
                 "2025-01-01T00:00:00+08:00", "2025-12-01T00:00:00+08:00", "rule"),
    "report-2025": ("03_烟台2025遥感分析报告_v2.md", "yantai", "v2",
                    "2025-01-01T00:00:00+08:00", "2025-12-01T00:00:00+08:00", "rule"),
    "neg-cases": ("04_烟台误报与自然灾害反证库_v1.md", "yantai", "v1",
                  "2025-01-01T00:00:00+08:00", "2025-12-01T00:00:00+08:00", "rule"),
    "multisource": ("05_多源8槽位与Stage2指标卡.md", "all", "v1",
                    "2025-01-01T00:00:00+08:00", "2025-12-01T00:00:00+08:00", "rule"),
    "gap-actions": ("06_疑点与补查动作映射_v1.md", "all", "v1",
                    "2025-01-01T00:00:00+08:00", "2025-12-01T00:00:00+08:00", "rule"),
}

_HEAD = re.compile(r"^#{2,3}\s+(.+)$", re.M)


def split_sections(text: str) -> list[tuple[str, str]]:
    """按二级/三级标题切段；没有标题的整篇作为一段。"""
    matches = list(_HEAD.finditer(text))
    if not matches:
        return [("正文", text.strip())]
    sections = []
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        if body:
            sections.append((match.group(1).strip(), body))
    return sections


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for doc_id, (filename, region, revision, valid_from, available_at, kind) in MANIFEST.items():
        path = KB / filename
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        for section, body in split_sections(text):
            digest = hashlib.sha256((section + "\n" + body).encode("utf-8")).hexdigest()[:16]
            rows.append({
                "doc_id": doc_id, "revision": revision, "region": region,
                "kind": kind, "valid_from": valid_from, "valid_to": None,
                "available_at": available_at, "section": section,
                "source_digest": digest, "text": body[:1200],
            })
    out.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
                   encoding="utf-8")
    print(json.dumps({"chunks": len(rows), "out": str(out)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
