"""`/api/v1/channels` — what outside apps reach this account's Agents
(docs/plans/channels.md §10). Read-only: the person decides on the Channels page.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter

from ..channels.describe import channels_of
from ..deps import SessionMgr
from ..models import ChannelInfo
from .caller import Caller, require
from .paging import CursorParam, Limit, Page, page_descending

router = APIRouter(prefix="/channels", tags=["v1"])


@router.get("", response_model=Page[ChannelInfo])
async def list_channels(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("channels:read")],
    limit: int = Limit,
    cursor: str | None = CursorParam,
):
    """Newest first. An agent this caller may not read is left out of a
    Channel's list, as it is out of every other."""
    items = [
        c.model_copy(update={"agents": [a for a in c.agents if caller.may_read_agent(a.id)]})
        for c in await channels_of(session_manager.db, caller.user_id)
    ]
    page, nxt = page_descending(items, lambda c: (c.created_at, c.id), cursor, limit)
    return Page[ChannelInfo](items=page, next_cursor=nxt)
