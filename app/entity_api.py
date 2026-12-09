"""业务实体轻量预览：GET /api/entity/preview。

权限沿用案件工作台会话或智能体服务令牌；案件类实体必须有人类会话。
返回体积控制在 1KB 内，前端悬停 180ms 后才请求。
"""
from __future__ import annotations

import hmac
import os

from fastapi import APIRouter, HTTPException, Query, Request

from app import agent_entities, case_api

router = APIRouter(prefix="/api/entity", tags=["entity"])


def _user(request: Request) -> dict | None:
    expected = os.getenv("POLICE_AGENT_TOKEN", "").strip()
    header = request.headers.get("authorization", "")
    if expected and header.lower().startswith("bearer "):
        if hmac.compare_digest(header[7:].strip(), expected):
            return {"id": 0, "username": "agent_service", "role": "reviewer"}
    return case_api.optional_user(request)


@router.get("/preview")
def preview(
    request: Request,
    type: str = Query(..., max_length=16),
    id: str = Query(..., max_length=64),
):
    user = _user(request)
    if not user:
        raise HTTPException(401, "请先登录", headers={"WWW-Authenticate": "Bearer"})
    try:
        entity = agent_entities.preview(type, id, user)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    payload = agent_entities.humanize_entity(entity)
    payload["ok"] = True
    return payload