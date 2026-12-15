"""`/api/v1/schedules` — the account's schedules (octo-cli.md §7.1).

The same create / update / delete the SPA's `/api/schedules` uses
(`routers/schedules.py`), behind one scope check. A session reads every
schedule of its account and writes only its own agent's (schedule-tool.md §4);
another agent is asked to schedule something through `octox agents ask`
(octo-cli.md §8.2).
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status

from ..deps import SessionMgr
from ..models import ScheduleInfo, UpdateScheduleRequest
from ..routers import schedules as schedules_router
from ..schedule_ai import ScheduleParseError, build_explicit_schedule
from .agents import readable_agent, resolve_agent
from .caller import (
    Caller,
    own_agent_only,
    own_session_only,
    readable_agent_only,
    require,
)
from .models import ScheduleCreate
from .paging import CursorParam, Limit, Page, page_descending

router = APIRouter(prefix="/schedules", tags=["v1"])


async def _row(schedule_id: str, user_id: str | None) -> dict[str, Any]:
    rows = await schedules_router._get_db().load_schedules(user_id)
    row = next((r for r in rows if r["id"] == schedule_id), None)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Schedule not found")
    return row


async def _writable_row(caller: Caller, schedule_id: str) -> dict[str, Any]:
    """A schedule this caller may change. Another agent's, to a session, is
    as missing as one that does not exist (schedule-tool.md §4)."""
    row = await _row(schedule_id, caller.user_id)
    if caller.kind == "session" and row["agent_id"] != caller.agent_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Schedule not found")
    return row


@router.get("", response_model=Page[ScheduleInfo])
async def list_schedules(
    caller: Annotated[Caller, require("schedules:read")],
    agent: str | None = Query(None, description="An agent's id or exact name"),
    limit: int = Limit,
    cursor: str | None = CursorParam,
):
    rows = await schedules_router._get_db().load_schedules(caller.user_id)
    rows = [r for r in rows if caller.may_read_agent(r["agent_id"])]
    if agent is not None:
        agent_id = (await readable_agent(agent, caller))["id"]
        rows = [r for r in rows if r["agent_id"] == agent_id]
    items = [schedules_router.to_schedule_info(r) for r in rows]
    page, nxt = page_descending(items, lambda s: (s.created_at, s.id), cursor, limit)
    return Page[ScheduleInfo](items=page, next_cursor=nxt)


@router.get("/{schedule_id}", response_model=ScheduleInfo)
async def show_schedule(
    caller: Annotated[Caller, require("schedules:read")], schedule_id: str
):
    row = await _row(schedule_id, caller.user_id)
    readable_agent_only(caller, row["agent_id"], "Schedule")
    return schedules_router.to_schedule_info(row)


@router.post("", response_model=ScheduleInfo, status_code=status.HTTP_201_CREATED)
async def create_schedule(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("schedules:write")],
    req: ScheduleCreate,
):
    if req.agent is not None:
        agent_id = (await resolve_agent(req.agent, caller.user_id))["id"]
    elif caller.agent_id is not None:
        agent_id = caller.agent_id
    else:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Name the agent the schedule belongs to (`agent`).",
        )
    own_agent_only(caller, agent_id)
    origin = req.session
    # Inside a session, fires land in that conversation unless it says
    # otherwise, so the user sees the run where they asked for it
    # (schedule-tool.md §5). A person or the operator names one, or gets a
    # fresh session per fire.
    in_session = req.in_session
    if in_session is None:
        in_session = caller.session_id is not None and origin is None
    if in_session:
        if caller.session_id is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "`in_session` is for a session's own bearer; name the `session` instead.",
            )
        if origin is not None and origin != caller.session_id:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "Pass `in_session` or `session`, not two different sessions.",
            )
        origin = caller.session_id
    if origin is not None:
        own_session_only(caller, origin)
    try:
        parsed = build_explicit_schedule(
            prompt=req.prompt,
            name=req.name,
            cron=req.cron,
            interval_seconds=req.interval_seconds,
            run_at=req.run_at,
            # Unnamed, the zone is the person's, as their browser reported it
            # (schedule-tool.md §10) — not the server's, which in a container
            # is UTC and would move a "9am" by the person's whole offset.
            tz=req.timezone or await schedules_router._get_db().get_timezone(caller.user_id),
        )
    except ScheduleParseError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e))
    row = await schedules_router.create_schedule_for_agent(
        agent_id,
        parsed.name,
        parsed.prompt,
        session_manager=session_manager,
        user_id=caller.user_id,
        interval_seconds=parsed.interval_seconds,
        cron=parsed.cron,
        tz=parsed.timezone,
        recurrence_label=parsed.recurrence_label,
        run_at=parsed.run_at,
        origin_session_id=origin,
        notify=req.notify,
    )
    return schedules_router.to_schedule_info(row)


@router.patch("/{schedule_id}", response_model=ScheduleInfo)
async def update_schedule(
    caller: Annotated[Caller, require("schedules:write")],
    schedule_id: str,
    req: UpdateScheduleRequest,
):
    existing = await _writable_row(caller, schedule_id)
    try:
        updates = schedules_router.schedule_updates(
            existing,
            req,
            default_tz=await schedules_router._get_db().get_timezone(caller.user_id),
        )
    except ScheduleParseError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e))
    if not updates:
        return schedules_router.to_schedule_info(existing)
    await schedules_router._get_db().update_schedule(schedule_id, **updates)
    existing.update(updates)
    await schedules_router._get_runner().reschedule(existing)
    await schedules_router._broadcast_change(caller.user_id)
    return schedules_router.to_schedule_info(existing)


@router.delete("/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_schedule(
    caller: Annotated[Caller, require("schedules:write")], schedule_id: str
) -> None:
    await _writable_row(caller, schedule_id)
    await schedules_router._get_runner().remove(schedule_id)
    await schedules_router._get_db().delete_schedule(schedule_id)
    await schedules_router._broadcast_change(caller.user_id)
