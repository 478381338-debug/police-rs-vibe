"""C05 版本化知识检索：按地区与业务时间过滤切片，失效切片不进入模型上下文。

边界：
- 只解释“复核办法/口径”，不充当影像事实、许可结论或违法判断；
- 引用必须来自本次命中；无适用版本时返回空结果与原因，不编造；
- 平台知识库若不能返回版本信息，由本模块先校验 doc_id/revision 再传入模型。
"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime
from pathlib import Path
from typing import Iterable, Mapping

_CJK = re.compile(r"[\u4e00-\u9fff]")
_WORD = re.compile(r"[A-Za-z0-9_]+")


def _parse(value: str | None) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def tokens(text: str) -> set[str]:
    """中文二元组 + 拉丁词，大小写归一；足够用于固定样例的可解释匹配。"""
    raw = str(text or "")
    grams = set()
    for match in _WORD.findall(raw):
        grams.add(match.lower())
    chars = [char for char in raw if _CJK.match(char)]
    for index in range(len(chars) - 1):
        grams.add(chars[index] + chars[index + 1])
    return grams


def load_chunks(paths: Iterable[str | Path]) -> list[dict]:
    chunks: list[dict] = []
    for item in paths:
        path = Path(item)
        files = [path] if path.is_file() else sorted(path.glob("*.jsonl"))
        for file in files:
            for line in file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                chunk = json.loads(line)
                chunk.setdefault("region", "all")
                chunk.setdefault("revision", "v1")
                chunk.setdefault("kind", "rule")
                chunks.append(chunk)
    return chunks


def _eligible(chunk: Mapping, *, region: str, business_time: datetime,
              as_of: datetime | None) -> tuple[bool, str | None]:
    chunk_region = str(chunk.get("region") or "all")
    if chunk_region not in ("all", region):
        return False, "region_mismatch"
    valid_from = _parse(chunk.get("valid_from"))
    valid_to = _parse(chunk.get("valid_to"))
    if valid_from and business_time < valid_from:
        return False, "not_yet_valid"
    if valid_to and business_time >= valid_to:
        return False, "expired"
    available = _parse(chunk.get("available_at"))
    if as_of and available and available > as_of:
        return False, "not_yet_available"
    return True, None


def search(chunks: list[dict], query: str, *, region: str,
           business_time: str, as_of: str | None = None,
           top_k: int = 3) -> dict:
    """返回命中与拒绝原因统计；rejected.expired 表示因过期被挡下的条数。"""
    moment = _parse(business_time)
    if moment is None:
        raise ValueError("business_time 必须是带时区的 ISO 时间")
    cutoff = _parse(as_of)
    query_tokens = tokens(query)
    rejected = {"expired": 0, "not_yet_valid": 0, "not_yet_available": 0,
                "region_mismatch": 0, "no_match": 0}
    scored = []
    applicable = 0
    for chunk in chunks:
        ok, reason = _eligible(chunk, region=region, business_time=moment,
                               as_of=cutoff)
        if not ok:
            rejected[reason] = rejected.get(reason, 0) + 1
            continue
        applicable += 1
        chunk_tokens = tokens(chunk.get("text") or "") | tokens(chunk.get("section") or "")
        overlap = query_tokens & chunk_tokens
        if not overlap:
            rejected["no_match"] += 1
            continue
        score = len(overlap) / math.sqrt(max(1, len(chunk_tokens)))
        scored.append((score, chunk))
    scored.sort(key=lambda item: (-item[0], str(item[1].get("doc_id"))))
    hits = []
    for score, chunk in scored[:max(1, int(top_k or 3))]:
        hits.append({
            "doc_id": chunk.get("doc_id"),
            "revision": chunk.get("revision"),
            "region": chunk.get("region"),
            "section": chunk.get("section"),
            "kind": chunk.get("kind"),
            "valid_from": chunk.get("valid_from"),
            "valid_to": chunk.get("valid_to"),
            "available_at": chunk.get("available_at"),
            "source_digest": chunk.get("source_digest"),
            "text": chunk.get("text"),
            "score": round(score, 4),
        })
    versions = {(hit["doc_id"], hit["revision"]) for hit in hits}
    return {
        "query": query,
        "region": region,
        "business_time": business_time,
        "as_of": as_of,
        "applicable_total": applicable,
        "hits": hits,
        "versions": sorted(f"{doc}@{rev}" for doc, rev in versions),
        "conflict": len({hit["doc_id"] for hit in hits}) > 1,
        "rejected": rejected,
    }


def context_block(hits: list[dict]) -> str:
    """只把通过校验的命中转成模型上下文；每段带版本与有效期。"""
    lines = []
    for hit in hits:
        lines.append(
            f"[{hit['doc_id']}@{hit['revision']} | {hit.get('region')} | "
            f"{hit.get('valid_from') or '开放'}..{hit.get('valid_to') or '开放'}] "
            f"{hit.get('section') or ''}：{hit.get('text') or ''}")
    return "\n".join(lines)


def validate_citations(citations: Iterable[str], hits: list[dict]) -> list[str]:
    """模型输出的引用必须属于本次命中，否则视为无效引用。"""
    allowed = {f"{hit['doc_id']}@{hit['revision']}" for hit in hits}
    allowed |= {str(hit["doc_id"]) for hit in hits}
    bad = []
    for item in citations or []:
        text = str(item or "").strip()
        if not text:
            continue
        if text not in allowed:
            bad.append(text)
    return bad
