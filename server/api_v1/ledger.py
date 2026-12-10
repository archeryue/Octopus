"""`/api/v1/ledger` — every session's work, across the account's agents
(docs/plans/ledger-and-agentboard.md §4.1).

Read-only: the Ledger is written by the system (`server/ledger.py`), never
through here. A session reads the work of the agents it may read (§5) — an
agent it may not is left out of the list and 404 for an item, as for every
other `/api/v1` read.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status

from ..deps import SessionMgr
from ..ledger import STATES
from .agents import readable_agent
from .caller import Caller, readable_agent_only, require
from .models import LedgerEvent, LedgerItem, LedgerItemShow, LedgerPage
from .paging import CursorParam, Limit, Page, decode_cursor, encode_cursor, window_start
from .sessions import session_ref

router = APIRouter(prefix="/ledger", tags=["v1"])

# How far `as_of` sits before the read (see `LedgerPage.as_of`).
_AS_OF_MARGIN = timedelta(seconds=5)
ORIGINS = ("user", "schedule", "delegation", "fork", "application", "app", "channel")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="microseconds")


async def _agents(session_manager: Any, caller: Caller) -> dict[str, dict[str, Any]]:
    db = session_manager.db
    if db is None:  # pragma: no cover - startup wiring bug
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "no database")
    rows = await db.load_agents(include_archived=True, user_id=caller.user_id)
    return {r["id"]: r for r in rows}


async def _row(
    session_manager: Any,
    caller: Caller,
    item: dict[str, Any],
    agents: dict[str, dict[str, Any]],
    *,
    show: bool,
) -> Any:
    agent = agents.get(item.get("agent_id") or "")
    fields = {
        **{k: item[k] for k in LedgerItem.model_fields if k in item},
        # The session it came from, only if this caller may read that one.
        "parent_session_id": await session_ref(
            session_manager, caller, item.get("parent_session_id")
        ),
        "agent_name": agent["name"] if agent else None,
        "agent_avatar": agent.get("avatar") if agent else None,
        "files_count": len(item["files_touched"]),
    }
    if show:
        return LedgerItemShow(**fields, files_touched=item["files_touched"])
    return LedgerItem(**fields)


@router.get("", response_model=LedgerPage)
async def list_ledger(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("ledger:read")],
    agent: str | None = Query(None, description="An agent's id or exact name"),
    state: Annotated[
        list[str] | None, Query(description="working | needs_you | idle | archived (repeatable)")
    ] = None,
    active: bool = Query(False, description="Only work in flight: working or needs_you"),
    origin: Annotated[
        list[str] | None,
        Query(description="user | schedule | delegation | fork | application | app (repeatable)"),
    ] = None,
    q: str | None = Query(None, description="Text in the title, summary or last prompt"),
    window: str | None = Query(None, description="Active within: 30m, 24h, 7d"),
    changed_since: str | None = Query(None, description="Only items changed after this (`as_of` of an earlier page)"),
    limit: int = Limit,
    cursor: str | None = CursorParam,
):
    """Most recently active first."""
    as_of = (datetime.now(UTC) - _AS_OF_MARGIN).isoformat(timespec="microseconds")
    states = list(state or [])
    for s in states:
        if s not in STATES:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"Unknown state {s!r}: one of {', '.join(STATES)}.",
            )
    if active:
        states = [s for s in states if s in ("working", "needs_you")] if states else ["working", "needs_you"]
        if not states:
            return LedgerPage(items=[], as_of=as_of)
    for o in origin or []:
        if o not in ORIGINS:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"Unknown origin {o!r}: one of {', '.join(ORIGINS)}.",
            )
    if changed_since is not None:
        try:
            changed_since = datetime.fromisoformat(changed_since).astimezone(UTC).isoformat(
                timespec="microseconds"
            )
        except ValueError:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"Unreadable changed_since {changed_since!r}: pass an earlier page's `as_of`.",
            ) from None

    agent_ids: set[str] | None = (
        set(caller.readable_agents) if caller.readable_agents is not None else None
    )
    include_agentless = caller.sees_others
    if agent is not None:
        agent_id = (await readable_agent(agent, caller))["id"]
        agent_ids = {agent_id}
        include_agentless = False

    after = decode_cursor(cursor, arity=2)
    db = session_manager.db
    assert db is not None
    rows = await db.list_ledger_items(
        user_id=caller.user_id,
        scoped=True,
        agent_ids=agent_ids,
        include_agentless=include_agentless,
        states=states or None,
        origins=list(origin) if origin else None,
        q=q.strip() if q and q.strip() else None,
        active_since=_iso(window_start(window)) if window else None,
        changed_since=changed_since,
        after=(after[0], after[1]) if after else None,
        limit=limit + 1,
    )
    page, more = rows[:limit], len(rows) > limit
    agents = await _agents(session_manager, caller)
    return LedgerPage(
        items=[await _row(session_manager, caller, r, agents, show=False) for r in page],
        next_cursor=(
            encode_cursor((page[-1]["last_activity_at"], page[-1]["session_id"]))
            if more and page else None
        ),
        as_of=as_of,
    )


async def _readable_item(session_manager: Any, caller: Caller, session_id: str) -> dict[str, Any]:
    db = session_manager.db
    assert db is not None
    item = await db.get_ledger_item(session_id)
    if item is None or item["user_id"] != caller.user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ledger item not found")
    readable_agent_only(caller, item["agent_id"], "Ledger item")
    return item


@router.get("/{session_id}", response_model=LedgerItemShow)
async def show_ledger_item(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("ledger:read")],
    session_id: str,
):
    item = await _readable_item(session_manager, caller, session_id)
    return await _row(
        session_manager, caller, item, await _agents(session_manager, caller), show=True
    )


@router.get("/{session_id}/events", response_model=Page[LedgerEvent])
async def ledger_events(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("ledger:read")],
    session_id: str,
    limit: int = Limit,
    cursor: str | None = CursorParam,
):
    """The item's timeline, newest first."""
    await _readable_item(session_manager, caller, session_id)
    after = decode_cursor(cursor, arity=1)
    db = session_manager.db
    assert db is not None
    rows = await db.list_ledger_events(
        session_id, before=int(after[0]) if after else None, limit=limit + 1
    )
    page, more = rows[:limit], len(rows) > limit
    return Page[LedgerEvent](
        items=[LedgerEvent(**{k: r[k] for k in LedgerEvent.model_fields}) for r in page],
        next_cursor=encode_cursor((page[-1]["id"],)) if more and page else None,
    )
