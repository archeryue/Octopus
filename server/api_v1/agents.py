"""`/api/v1/agents` — the account's agents, read-only in step 1 (octo-cli.md §7.1)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status

from ..models import AgentRead
from ..routers import agents as agents_router
from .caller import Caller, readable_agent_only, require
from .models import AgentSummary
from .paging import CursorParam, Limit, Page, page_descending

router = APIRouter(prefix="/agents", tags=["v1"])


async def resolve_agent(ref: str, user_id: str | None) -> dict[str, Any]:
    """An agent of this account by id, else by exact name — 404 either way
    for one that is another account's. A name is what a person types and
    what an agent remembers; an id is what a list hands back."""
    mgr = agents_router._get_manager()
    agent = await mgr.get_agent(ref, user_id)
    if agent is None:
        agent = await mgr.db.get_agent_by_name(ref, user_id=user_id)
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Agent {ref!r} not found")
    return agent


async def readable_agent(ref: str, caller: Caller) -> dict[str, Any]:
    """`resolve_agent`, and 404 for an agent whose work this caller may not
    read (ledger-and-agentboard.md §5) — for every read that names one."""
    agent = await resolve_agent(ref, caller.user_id)
    readable_agent_only(caller, agent["id"], f"Agent {ref!r}")
    return agent


def _summary(row: dict[str, Any]) -> AgentSummary:
    read = AgentRead(**row)
    return AgentSummary(**read.model_dump(include=set(AgentSummary.model_fields)))


@router.get("", response_model=Page[AgentSummary])
async def list_agents(
    caller: Annotated[Caller, require("agents:read")],
    archived: bool = Query(False, description="Include archived agents"),
    limit: int = Limit,
    cursor: str | None = CursorParam,
):
    rows = await agents_router._get_manager().list_agents(
        include_archived=archived, user_id=caller.user_id
    )
    items = [_summary(r) for r in rows if caller.may_read_agent(r["id"])]
    page, nxt = page_descending(items, lambda a: (a.created_at, a.id), cursor, limit)
    return Page[AgentSummary](items=page, next_cursor=nxt)


@router.get("/{agent}", response_model=AgentRead)
async def show_agent(caller: Annotated[Caller, require("agents:read")], agent: str):
    return AgentRead(**await readable_agent(agent, caller))
