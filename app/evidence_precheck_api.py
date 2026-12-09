"""方案 2 接口：移动端清单/预检作业，内业查看与人工更正。"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Header, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from app import case_store as store
from app import evidence_precheck as precheck
from app.case_api import current_user
from app.mobile_api import _fail, _no_store, _token

mobile_router = APIRouter(prefix="/api/mobile", tags=["mobile-evidence-precheck"])
review_router = APIRouter(prefix="/api", tags=["evidence-precheck-review"])


class NoteIn(BaseModel):
    item_id: str = Field(min_length=1, max_length=40)
    note: str = Field(min_length=1, max_length=500)


class OverrideIn(BaseModel):
    item_id: str = Field(min_length=1, max_length=40)
    result: str
    reason: str = Field(min_length=1, max_length=500)


def _actor(ctx: dict) -> dict:
    actor = store.user_by_id(int(ctx["actor_id"]))
    if actor:
        return actor
    return {"id": int(ctx["actor_id"]), "display_name": "到场码", "role": "officer"}


def _case_checked(case_id: str, user: dict) -> None:
    case = store.get_case(case_id, user)
    if not case:
        raise LookupError("案件不存在")


@mobile_router.get("/tasks/{task_id}/evidence-checklist")
def evidence_checklist(
    task_id: str,
    x_arrival_token: str | None = Header(default=None, alias="X-Arrival-Token"),
):
    try:
        ctx = store.arrival_token_context(_token(x_arrival_token))
        return _no_store(precheck.checklist_for_task(ctx["case"]["id"], task_id))
    except Exception as exc:
        _fail(exc)


@mobile_router.post("/evidence-precheck", status_code=202)
def create_evidence_precheck(
    background: BackgroundTasks,
    task_id: str = Form(...),
    photos: str = Form(...),
    checkin_id: str | None = Form(default=None),
    previews: list[UploadFile] = File(default=[]),
    x_arrival_token: str | None = Header(default=None, alias="X-Arrival-Token"),
):
    try:
        ctx = store.arrival_token_context(_token(x_arrival_token))
        if ctx.get("can_checkin") is False:
            raise ValueError("案件已复核或归档，不能再发起现场预检")
        try:
            metas: list[dict[str, Any]] = json.loads(photos)
        except ValueError:
            raise ValueError("photos 必须是 JSON 数组")
        if not isinstance(metas, list):
            raise ValueError("photos 必须是 JSON 数组")
        payload = precheck.create_job(
            ctx["case"]["id"], task_id.strip(), (checkin_id or "").strip() or None,
            metas, list(previews), _actor(ctx),
        )
        if not payload.get("reused"):
            background.add_task(precheck.run_job, payload["job"]["job_id"])
        return JSONResponse(content=payload, status_code=202, headers={"Cache-Control": "no-store"})
    except Exception as exc:
        _fail(exc)


@mobile_router.get("/evidence-precheck/{job_id}")
def evidence_precheck_status(
    job_id: str,
    x_arrival_token: str | None = Header(default=None, alias="X-Arrival-Token"),
):
    try:
        ctx = store.arrival_token_context(_token(x_arrival_token))
        job = precheck.get_job_for_case(job_id, ctx["case"]["id"])
        return JSONResponse(
            content={"job": job, "server_time": store.now_iso()},
            headers={"Cache-Control": "no-store"},
        )
    except Exception as exc:
        _fail(exc)


@mobile_router.post("/evidence-precheck/{job_id}/notes")
def evidence_precheck_note(
    job_id: str,
    body: NoteIn,
    x_arrival_token: str | None = Header(default=None, alias="X-Arrival-Token"),
):
    try:
        ctx = store.arrival_token_context(_token(x_arrival_token))
        actor = _actor(ctx)
        job = precheck.add_note(job_id, ctx["case"]["id"], body.item_id, body.note, actor.get("display_name") or "到场码")
        return JSONResponse(content={"job": job}, headers={"Cache-Control": "no-store"})
    except Exception as exc:
        _fail(exc)


@review_router.get("/cases/{case_id}/evidence-precheck")
def case_evidence_precheck(case_id: str, user: dict = Depends(current_user)):
    try:
        _case_checked(case_id, user)
        return {"jobs": precheck.list_jobs(case_id)}
    except Exception as exc:
        _fail(exc)


@review_router.post("/evidence-precheck/{job_id}/override")
def evidence_precheck_override(
    job_id: str,
    body: OverrideIn,
    user: dict = Depends(current_user),
):
    try:
        if not store.can_review(user):
            raise PermissionError("只有审核员或管理员可以更正预检结论")
        job = precheck.get_job(job_id)
        _case_checked(job["case_id"], user)
        updated = precheck.override_item(
            job_id, job["case_id"], body.item_id, body.result, body.reason, user,
        )
        return {"job": updated}
    except Exception as exc:
        _fail(exc)


@review_router.get("/evidence-precheck/{job_id}/photo/{photo_id}")
def evidence_precheck_photo(
    job_id: str,
    photo_id: str,
    user: dict = Depends(current_user),
):
    try:
        job = precheck.get_job(job_id)
        _case_checked(job["case_id"], user)
        path = precheck.photo_file(job_id, job["case_id"], photo_id)
        return FileResponse(path)
    except Exception as exc:
        _fail(exc)