from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status

from ..agent_manager import AgentError, AgentManager
from ..auth import verify_token
from ..deps import ScopeUser, SessionMgr
from ..models import (
    AgentCreate,
    AgentRead,
    AgentUpdate,
    CreateScheduleRequest,
    CreateSessionRequest,
    PinOrderRequest,
    ScheduleFromTextRequest,
    ScheduleInfo,
    SessionInfo,
)

router = APIRouter(prefix="/api/agents", tags=["agents"])

# Injected at startup (mirrors schedules/credentials routers).
_manager: AgentManager | None = None


def set_manager(mgr: AgentManager) -> None:
    global _manager
    _manager = mgr


def _get_manager() -> AgentManager:
    assert _manager is not None
    return _manager


async def _schedule_runner_do(method: str, agent_id: str) -> None:
    """Tell the schedule runner an agent went out of (or back into) use. No
    runner — a test, or startup not yet complete — means nothing is
    registered to change."""
    from . import schedules as schedules_router

    runner = schedules_router._runner
    if runner is not None:
        await getattr(runner, method)(agent_id)


async def _publish(session_manager, kind: str, agent: dict) -> None:
    """Tell every open client about an agent change (sidebar-pins.md §7).

    The same global-event shape applications use: no `session_id`, the row
    comes down whole, and the store mirrors it — `agent_created` /
    `agent_updated` upsert, `agent_archived` / `agent_deleted` remove.
    """
    await session_manager._broadcast(
        {"type": kind, "agent_id": agent["id"], "agent": AgentRead(**agent).model_dump()},
        # An agent event carries a row, not a session, so the owner is told
        # rather than derived (multi-tenancy.md §7). Without this the sidebar
        # of every open tab would learn about everyone's agents.
        user_id=agent.get("user_id"),
    )


def _agent_http_error(e: AgentError) -> HTTPException:
    msg = str(e)
    code = status.HTTP_404_NOT_FOUND if "not found" in msg.lower() else status.HTTP_400_BAD_REQUEST
    return HTTPException(code, msg)


@router.get("", response_model=list[AgentRead])
async def list_agents(
    include_archived: bool = Query(False), user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    agents = await _get_manager().list_agents(include_archived=include_archived, user_id=user_id)
    return [AgentRead(**a) for a in agents]


@router.post("", response_model=AgentRead, status_code=status.HTTP_201_CREATED)
async def create_agent(
    session_manager: SessionMgr, req: AgentCreate, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    try:
        # The owner, which is the whole point of the `ScopeUser` above: it was
        # declared and never passed, so every agent created through this route
        # was unowned — invisible to the account that made it, and a 404 the
        # moment they tried to open a session under it.
        agent = await _get_manager().create_agent(
            user_id=user_id, **req.model_dump()
        )
    except AgentError as e:
        raise _agent_http_error(e)
    await _publish(session_manager, "agent_created", agent)
    return AgentRead(**agent)


@router.put("/pin-order", response_model=list[AgentRead])
async def reorder_agent_pins(
    session_manager: SessionMgr, req: PinOrderRequest, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    """The sidebar order of the pinned agents (sidebar-pins.md). Returns
    every live agent, so the caller replaces its list in one step."""
    mgr = _get_manager()
    before = {
        a["id"]: a["pin_order"] for a in await mgr.list_agents(user_id=user_id)
    }
    try:
        agents = await mgr.reorder_pins(req.ids, user_id)
    except AgentError as e:
        raise _agent_http_error(e)
    # Only the rows whose position moved need to travel to other clients.
    for a in agents:
        if a["pin_order"] != before.get(a["id"]):
            await _publish(session_manager, "agent_updated", a)
    return [AgentRead(**a) for a in agents]


@router.get("/{agent_id}", response_model=AgentRead)
async def get_agent(agent_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)):
    agent = await _get_manager().get_agent(agent_id, user_id)
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
    return AgentRead(**agent)


@router.patch("/{agent_id}", response_model=AgentRead)
async def update_agent(
    session_manager: SessionMgr,
    agent_id: str,
    req: AgentUpdate,
    user_id: ScopeUser = None, _: str = Depends(verify_token),
):
    # exclude_unset so omitting a field leaves it untouched while explicitly
    # passing null clears a nullable field (model/credential_id/avatar).
    fields = req.model_dump(exclude_unset=True)
    before = await session_manager.db.get_agent(agent_id, user_id)
    try:
        agent = await _get_manager().update_agent(agent_id, user_id, **fields)
    except AgentError as e:
        raise _agent_http_error(e)
    if before is not None and fields.get("backend") is not None:
        # Its sessions stay on the backend they were created with; this keeps
        # the credential they were running on (harness-errors.md §4.1).
        await session_manager.keep_credential_on_backend_change(
            before, str(agent.get("backend"))
        )
    await _publish(session_manager, "agent_updated", agent)
    return AgentRead(**agent)


@router.post("/{agent_id}/archive", response_model=AgentRead)
async def archive_agent(session_manager: SessionMgr, agent_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)):
    try:
        agent = await _get_manager().archive_agent(agent_id, user_id)
    except AgentError as e:
        raise _agent_http_error(e)
    # Only once the agent is known to be this account's: its sessions leave
    # the in-memory map so they drop off the live list immediately, and its
    # schedules stop firing (S7) — the rows stay for an unarchive.
    await session_manager.evict_agent_sessions(agent_id)
    await _schedule_runner_do("remove_for_agent", agent_id)
    await _publish(session_manager, "agent_archived", agent)
    return AgentRead(**agent)


@router.post("/{agent_id}/unarchive", response_model=AgentRead)
async def unarchive_agent(
    session_manager: SessionMgr, agent_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    """Restore an archived agent (the Agents page's Archived section). It
    comes back pinned; its sessions stay archived — those come back from the
    archived-sessions page individually."""
    try:
        agent = await _get_manager().unarchive_agent(agent_id, user_id)
    except AgentError as e:
        raise _agent_http_error(e)
    await _schedule_runner_do("add_for_agent", agent_id)
    await _publish(session_manager, "agent_updated", agent)
    return AgentRead(**agent)


async def _set_pinned(
    session_manager, agent_id: str, pinned: bool, user_id: str | None
) -> AgentRead:
    try:
        agent = await _get_manager().set_pinned(agent_id, pinned, user_id)
    except AgentError as e:
        raise _agent_http_error(e)
    await _publish(session_manager, "agent_updated", agent)
    return AgentRead(**agent)


@router.post("/{agent_id}/pin", response_model=AgentRead)
async def pin_agent(
    session_manager: SessionMgr, agent_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    """Put the agent in the sidebar, at the bottom of the pinned ones."""
    return await _set_pinned(session_manager, agent_id, True, user_id)


@router.post("/{agent_id}/unpin", response_model=AgentRead)
async def unpin_agent(
    session_manager: SessionMgr, agent_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    """Take the agent out of the sidebar. It stays live — listed on the
    Agents page, callable, its schedules running."""
    return await _set_pinned(session_manager, agent_id, False, user_id)


@router.delete("/{agent_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_agent(
    session_manager: SessionMgr, agent_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    from .schedules import _runner as runner

    # The rows go with the agent (ON DELETE CASCADE) but its jobs would not,
    # and a job whose row is gone fails every tick until a restart (S7). Read
    # which they are before, unregister them after — only once the delete has
    # actually happened. Read through the agent manager's database: it is the
    # one this delete acts on.
    doomed = [
        r["id"]
        for r in await _get_manager().db.load_schedules(user_id)
        if r["agent_id"] == agent_id
    ]
    try:
        agent = await _get_manager().delete_agent(agent_id, user_id)
    except AgentError as e:
        raise _agent_http_error(e)
    if runner is not None:
        for schedule_id in doomed:
            await runner.remove(schedule_id)
    await _publish(session_manager, "agent_deleted", agent)


@router.get("/{agent_id}/sessions", response_model=list[SessionInfo])
async def list_agent_sessions(session_manager: SessionMgr, agent_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)):
    if await _get_manager().get_agent(agent_id, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
    from .sessions import _to_session_info

    return [
        _to_session_info(s)
        for s in session_manager.list_sessions(user_id=user_id)
        if s.agent_id == agent_id
    ]


@router.post(
    "/{agent_id}/sessions",
    response_model=SessionInfo,
    status_code=status.HTTP_201_CREATED,
)
async def create_agent_session(
    session_manager: SessionMgr,
    agent_id: str, req: CreateSessionRequest, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    """Preferred path to start a session — the agent comes from the URL, so
    the body's `agent_id` (if any) is ignored."""
    from .sessions import _check_credential, _to_session_info

    # Scoped, and *enforced*: the lookup was already scoped, but a `None` fell
    # through to `create_session` below, which takes the session's owner from
    # the agent — so another account's agent id planted a session in their
    # account. Found by the isolation suite.
    agent = await _get_manager().get_agent(agent_id, user_id)
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
    # Inherit the agent's default backend when the request doesn't pin one.
    backend = (
        req.backend.value
        if req.backend is not None
        else agent.get("backend") or "claude-code"
    )
    await _check_credential(session_manager, req.credential_id, backend, user_id)
    try:
        s = await session_manager.create_session(
            agent_id,
            req.name,
            req.working_dir,
            credential_id=req.credential_id,
            backend=backend,
        )
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    return _to_session_info(s, message_count=0)


@router.get("/{agent_id}/schedules", response_model=list[ScheduleInfo])
async def list_agent_schedules(agent_id: str, user_id: ScopeUser = None, _: str = Depends(verify_token)):
    if await _get_manager().get_agent(agent_id, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
    from .schedules import _get_db, to_schedule_info

    rows = await _get_db().load_schedules(user_id)
    return [to_schedule_info(r) for r in rows if r["agent_id"] == agent_id]


@router.post(
    "/{agent_id}/schedules",
    response_model=ScheduleInfo,
    status_code=status.HTTP_201_CREATED,
)
async def create_agent_schedule(
    session_manager: SessionMgr,
    agent_id: str, req: CreateScheduleRequest, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    if await _get_manager().get_agent(agent_id, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
    from .schedules import create_schedule_for_agent, to_schedule_info

    row = await create_schedule_for_agent(
        agent_id,
        req.name,
        req.prompt,
        session_manager=session_manager,
        interval_seconds=req.interval_seconds,
        origin_session_id=req.session_id, user_id=user_id,
    )
    return to_schedule_info(row)


@router.post(
    "/{agent_id}/schedules/from_text",
    response_model=ScheduleInfo,
    status_code=status.HTTP_201_CREATED,
)
async def create_agent_schedule_from_text(
    session_manager: SessionMgr,
    agent_id: str, req: ScheduleFromTextRequest, user_id: ScopeUser = None, _: str = Depends(verify_token)
):
    """Natural-language schedule creation. Parses `text` (rigid `<interval>
    <prompt>` fast-path, else a one-shot AI parse on the agent's own harness)
    into a recurrence + prompt, then creates the schedule. Parse failures
    surface as 422 with a user-facing detail."""
    agent = await _get_manager().get_agent(agent_id, user_id)
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
    from ..harness import get_harness
    from ..schedule_ai import ScheduleParseError, parse_schedule_text
    from .schedules import create_schedule_for_agent, to_schedule_info

    # The AI parse runs on the agent's own harness (claude-code or codex —
    # both support one-shot, D2), with its own model + credential resolved in
    # the shape that harness needs. No backend-kind branching.
    harness = get_harness(agent.get("backend"))
    credential = await session_manager.resolve_credential_by_id(
        agent.get("credential_id"),
        owner=agent.get("user_id"),
        style=harness.profile.credential_style,
        backend=harness.backend,
        context=f"schedule-parse agent {agent_id}",
    )
    try:
        parsed = await parse_schedule_text(
            req.text,
            # A one-shot is a turn: counted against the account (H4).
            harness=session_manager.gated(harness, agent.get("user_id")),
            timezone=req.timezone,
            now_iso=req.now,
            model=agent.get("model") or None,
            credential=credential,
            user_id=agent.get("user_id"),
        )
    except ScheduleParseError as e:
        raise HTTPException(422, str(e))

    row = await create_schedule_for_agent(
        agent_id,
        parsed.name,
        parsed.prompt,
        session_manager=session_manager,
        interval_seconds=parsed.interval_seconds,
        cron=parsed.cron,
        tz=parsed.timezone,
        recurrence_label=parsed.recurrence_label,
        origin_session_id=req.session_id,
        run_at=parsed.run_at, user_id=user_id,
        notify=req.notify,
    )
    return to_schedule_info(row)
