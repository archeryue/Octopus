"""`/api/v1/bg` — background tasks (octo-cli.md §7.1).

A task belongs to a session: it runs in that session's working directory and
its result arrives there as a new turn, which is why starting one is still
the turn machinery's (`bg_task_manager`) and this is only the way in. A
session starts and cancels tasks in itself alone; a person names the session.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status

from ..bg_tasks import BgTaskError, BgTaskRecord, bg_task_manager
from ..deps import SessionMgr
from ..sessions import SessionManager
from .caller import Caller, own_session_only, require
from .models import BgCancel, BgStart, BgTaskShow, BgTaskSummary
from .paging import CursorParam, Limit, Page, page_descending
from .sessions import require_readable_session

router = APIRouter(prefix="/bg", tags=["v1"])

# What `show` hands back of each stream unless asked for all of it: the end,
# which is where a failure says what went wrong.
OUTPUT_CAP = 4000


def _summary(rec: BgTaskRecord) -> BgTaskSummary:
    return BgTaskSummary(
        id=rec.id,
        session_id=rec.session_id,
        command=rec.command,
        description=rec.description,
        status=rec.status,
        exit_code=rec.exit_code,
        started_at=rec.started_at,
        completed_at=rec.completed_at,
    )


def _tail(text: str | None, full: bool) -> tuple[str, bool]:
    text = text or ""
    if full or len(text) <= OUTPUT_CAP:
        return text, False
    return "…" + text[-OUTPUT_CAP:], True


def _session_for(caller: Caller, session: str | None) -> str:
    if session is not None:
        return session
    if caller.session_id is not None:
        return caller.session_id
    raise HTTPException(
        status.HTTP_422_UNPROCESSABLE_CONTENT, "Name the session (`session`)."
    )


async def _readable_task(
    session_manager: SessionManager, caller: Caller, task_id: str
) -> BgTaskRecord:
    rec = await bg_task_manager.get_task(task_id)
    if rec is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Background task not found")
    try:
        await require_readable_session(session_manager, caller, rec.session_id)
    except HTTPException:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Background task not found") from None
    return rec


@router.get("", response_model=Page[BgTaskSummary])
async def list_tasks(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("bg:read")],
    session: str | None = Query(None, description="Whose tasks; a session's own by default"),
    limit: int = Limit,
    cursor: str | None = CursorParam,
):
    session_id = _session_for(caller, session)
    await require_readable_session(session_manager, caller, session_id)
    items = [_summary(r) for r in await bg_task_manager.list_tasks(session_id)]
    page, nxt = page_descending(
        items, lambda t: (t.started_at or "", t.id), cursor, limit
    )
    return Page[BgTaskSummary](items=page, next_cursor=nxt)


@router.get("/{task_id}", response_model=BgTaskShow)
async def show_task(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("bg:read")],
    task_id: str,
    full: bool = Query(False, description="Every byte of output, not its end"),
):
    rec = await _readable_task(session_manager, caller, task_id)
    stdout, cut_out = _tail(rec.stdout, full)
    stderr, cut_err = _tail(rec.stderr, full)
    return BgTaskShow(
        **_summary(rec).model_dump(),
        working_dir=rec.working_dir,
        stdout=stdout,
        stderr=stderr,
        truncated=bool(rec.truncated) or cut_out or cut_err,
    )


@router.post("", response_model=BgTaskSummary, status_code=status.HTTP_201_CREATED)
async def start_task(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("bg:write")],
    req: BgStart,
):
    session_id = _session_for(caller, req.session)
    own_session_only(caller, session_id)
    if not req.command.strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "command must be non-empty")
    # Live sessions only: the result has to arrive somewhere.
    session = session_manager.get_session(session_id, caller.user_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    try:
        rec = await bg_task_manager.start_task(
            session_id=session_id,
            command=req.command,
            working_dir=session.working_dir,
            description=req.description,
            tenant=session.user_id,
        )
    except BgTaskError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e))
    return _summary(rec)


@router.post("/{task_id}/cancel", response_model=BgCancel)
async def cancel_task(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("bg:write")],
    task_id: str,
):
    rec = await _readable_task(session_manager, caller, task_id)
    if caller.kind == "session" and rec.session_id != caller.session_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Background task not found")
    return BgCancel(task_id=task_id, cancelled=await bg_task_manager.cancel_task(task_id))
