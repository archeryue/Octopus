"""`/api/v1/notifications` — an Agent telling its person (agent-notify.md).

The same reach as `octox ask` — the person, on their devices — so the same
scope (`questions:write`, the `ask` capability): an Agent that may ask its
person may tell them something. Whether this turn may is
`server/agent_notify.py`'s, and a turn that may not is answered with
`sent: false` and why, not an error, so the Agent leaves its result in the
conversation instead.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, status

from .. import agent_notify
from ..deps import SessionMgr
from ..routers import schedules as schedules_router
from .caller import Caller, own_session_only, require, session_for
from .models import NotificationSend, NotificationSent

router = APIRouter(prefix="/notifications", tags=["v1"])


@router.post("", response_model=NotificationSent, status_code=status.HTTP_201_CREATED)
async def send(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("questions:write")],
    req: NotificationSend,
):
    session_id = session_for(caller, req.session)
    own_session_only(caller, session_id)
    session = session_manager.get_session(session_id, caller.user_id)
    if session is None or session_manager.db is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    outcome = await agent_notify.notify(
        db=session_manager.db,
        notifier_manager=session_manager._notifier_manager,
        session=session,
        title=req.title,
        body=req.body or "",
        quiet=req.quiet,
    )
    if outcome.sent and outcome.schedule_id is not None:
        # The Schedules page shows when each schedule last told the person.
        await schedules_router._broadcast_change(caller.user_id)
    return NotificationSent(
        sent=outcome.sent,
        notification_id=outcome.notification_id,
        session_id=session_id,
        devices=outcome.devices,
        schedule_id=outcome.schedule_id,
        note=outcome.note,
    )
