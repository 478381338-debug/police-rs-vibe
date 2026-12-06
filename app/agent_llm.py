"""可选的模型改写层。

默认关闭。工作流本身已经能给出完整回答；只有显式设置
POLICE_AGENT_LLM_ENABLED=1 且配置了 URL/KEY/MODEL 时，才会把
“工具结果 + 工作流草稿”交给模型改写。模型不能新增事实，也不能
输出违法概率/犯罪结论。
"""
from __future__ import annotations

import json
import os
import re

import requests

_FORBIDDEN = re.compile(r"(违法概率|构成犯罪|确定违法|必然是非法|百分百确定)")
_NEGATION = re.compile(r"[不无未非禁避勿]")
_DOUBLE_NEGATION = re.compile(r"(?:不能排除|不排除|未能排除|无法排除|难以排除|并非不|不无可能)")


def _has_unnegated_forbidden(text: str) -> bool:
    for m in _FORBIDDEN.finditer(text or ""):
        prefix = text[max(0, m.start() - 8):m.start()]
        if _DOUBLE_NEGATION.search(prefix) or not _NEGATION.search(prefix):
            return True
    return False


def enabled() -> bool:
    return (
        os.getenv("POLICE_AGENT_LLM_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
        and bool(os.getenv("POLICE_AGENT_LLM_URL", "").strip())
        and bool(os.getenv("POLICE_AGENT_LLM_KEY", "").strip())
        and bool(os.getenv("POLICE_AGENT_LLM_MODEL", "").strip())
    )


def _endpoint() -> str:
    url = os.getenv("POLICE_AGENT_LLM_URL", "").strip().rstrip("/")
    if url.endswith("/chat/completions"):
        return url
    if re.search(r"/v\d+$", url):
        return url + "/chat/completions"
    return url + "/v1/chat/completions"


def refine(question: str, draft: str, tool_results: list[dict],
           skill_boundaries: str = "") -> str | None:
    if not enabled():
        return None
    system = (
        "你是生态警务平台的回答改写器。只能使用给定的工具结果和草稿；"
        "不得新增事实、不得编造法条或坐标、不得输出违法概率或是否构成犯罪；"
        "必须保留草稿中的不确定性、降级说明和“草稿法条需法制复核”的边界；"
        "用中文分点回答，简洁，不写空话。"
    )
    if skill_boundaries:
        system += "\n必须遵守以下本地 Skill 禁用边界：\n" + skill_boundaries
    payload = {
        "model": os.getenv("POLICE_AGENT_LLM_MODEL", "").strip(),
        "temperature": 0.1,
        "max_tokens": 900,
        "messages": [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "问题": question,
                        "工具结果": tool_results[:6],
                        "草稿": draft,
                    },
                    ensure_ascii=False,
                ),
            },
        ],
    }
    try:
        res = requests.post(
            _endpoint(),
            headers={
                "Authorization": "Bearer " + os.getenv("POLICE_AGENT_LLM_KEY", "").strip(),
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=20,
        )
        res.raise_for_status()
        body = res.json()
        content = (((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    except (requests.RequestException, ValueError, KeyError, IndexError):
        return None
    if not content or _has_unnegated_forbidden(content):
        return None
    return content[:4000]