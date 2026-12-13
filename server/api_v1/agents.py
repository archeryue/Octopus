"""`/api/v1/agents` — the account's agents (octo-cli.md §7.1), and making a new
one (§8.10): `octox agents create`, with the `create_agents` capability. An
Agent never makes one that can do more than itself."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field

from ..agent_manager import AgentError
from ..capabilities import CAPABILITIES, DEFAULT_CAPABILITIES
from ..deps import SessionMgr
from ..models import AgentRead, BackendKind, Capability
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


class AgentCreateV1(BaseModel):
    """What `octox agents create` sets; the rest its person sets in its config
    (a sign-in, tool limits, who reads its work)."""

    model_config = {"use_enum_values": True}

    name: str = Field(min_length=1, max_length=80)
    description: str = Field("", max_length=500)
    instructions: str = Field("", max_length=50_000)
    avatar: str | None = Field(None, max_length=16)
    backend: BackendKind | None = None
    model: str | None = Field(None, max_length=120)
    # None: what a new Agent gets, within what the creator may do.
    capabilities: list[Capability] | None = None


class AgentCreated(BaseModel):
    agent: AgentRead
    note: str


@router.post("", response_model=AgentCreated, status_code=status.HTTP_201_CREATED)
async def create_agent(
    req: AgentCreateV1,
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("agents:write")],
) -> AgentCreated:
    """A new Agent in the caller's account. From a session it can do no more
    than the Agent that made it: what it may do is cut to the creator's, and
    asking for more is refused rather than silently dropped."""
    mine: set[str] | None = None
    engine = req.backend
    if caller.kind == "session" and caller.agent_id:
        creator = await agents_router._get_manager().get_agent(caller.agent_id, caller.user_id)
        if creator is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "This session's agent is gone")
        mine = set(creator.get("capabilities") or [])
        engine = engine or creator.get("backend")
    if req.capabilities is None:
        wanted = [c for c in DEFAULT_CAPABILITIES if mine is None or c in mine]
    else:
        wanted = [c for c in CAPABILITIES if c in set(req.capabilities)]
        beyond = [c for c in wanted if mine is not None and c not in mine]
        if beyond:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"An agent cannot make one that may do more than itself: {', '.join(beyond)}.",
            )
    try:
        agent = await agents_router._get_manager().create_agent(
            user_id=caller.user_id,
            name=req.name.strip(),
            description=req.description.strip(),
            system_prompt=req.instructions,
            avatar=(req.avatar or "").strip() or None,
            backend=engine or "claude-code",
            model=req.model,
            capabilities=wanted,
        )
    except AgentError as e:
        raise agents_router._agent_http_error(e) from e
    await agents_router._publish(session_manager, "agent_created", agent)
    return AgentCreated(
        agent=AgentRead(**agent),
        note=(
            f"Made the Agent {agent['name']}. The user sees it as a card and can undo it; "
            "its sign-in, tool limits and sharing are theirs to set on its page. "
            f"Ask it for work with `octox agents ask {agent['name']!r} \"…\"`."
        ),
    )
