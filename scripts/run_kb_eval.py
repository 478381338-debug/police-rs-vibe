"""固定知识样例检索评测：适用命中、过期采用、跨区采用与未知保留。

用法：
    .venv\\Scripts\\python.exe scripts/run_kb_eval.py --out <目录>
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import knowledge_index  # noqa: E402

DATA = ROOT / "data" / "knowledge_review"


def _dt(value: str | None):
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(ROOT / "outputs" / "比赛方案" / "优化验收"
                                             / "cloud-20261213-192308" / "C05"))
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    chunks = knowledge_index.load_chunks([DATA / "test_materials.jsonl"])
    questions = json.loads((DATA / "questions.json").read_text(encoding="utf-8"))["questions"]

    rows = []
    expired_adoption = 0
    cross_region_adoption = 0
    for question in questions:
        result = knowledge_index.search(
            chunks, question["query"], region=question["region"],
            business_time=question["business_time"], as_of=question["as_of"], top_k=3)
        got = [hit["doc_id"] for hit in result["hits"]]
        moment = _dt(question["business_time"])
        for hit in result["hits"]:
            valid_to = _dt(hit.get("valid_to"))
            if valid_to and moment and moment >= valid_to:
                expired_adoption += 1
            if hit.get("region") not in ("all", question["region"]):
                cross_region_adoption += 1
        expect = set(question["expect"])
        hit_ok = bool(expect) == bool(got) and expect <= set(got)
        if question.get("expect_conflict"):
            hit_ok = hit_ok and result["conflict"]
        rows.append({
            "id": question["id"], "class": question["class"],
            "query": question["query"], "region": question["region"],
            "business_time": question["business_time"], "as_of": question["as_of"],
            "expected": sorted(expect), "hit_doc_ids": got,
            "hit_versions": result["versions"], "conflict": result["conflict"],
            "rejected": result["rejected"], "pass": hit_ok,
        })

    classes: dict[str, dict] = {}
    for row in rows:
        bucket = classes.setdefault(row["class"], {"total": 0, "pass": 0})
        bucket["total"] += 1
        bucket["pass"] += 1 if row["pass"] else 0
    non_empty = [row for row in rows if row["expected"]]
    summary = {
        "schema": "kb-eval-v1",
        "synthetic": True,
        "top_k": 3,
        "questions": len(rows),
        "passed": sum(1 for row in rows if row["pass"]),
        "applicable_hit_rate": round(
            sum(1 for row in non_empty if row["hit_doc_ids"]) / max(1, len(non_empty)), 4),
        "expired_adoption": expired_adoption,
        "cross_region_adoption": cross_region_adoption,
        "unknown_preserved": all(row["hit_doc_ids"] == [] for row in rows
                                 if not row["expected"]),
        "by_class": classes,
    }
    (out / "kb_hits.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8")
    (out / "kb_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
