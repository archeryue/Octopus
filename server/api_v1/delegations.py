"""`/api/v1/delegations` — one agent asking another (octo-cli.md §8;
agent-collaboration.md).

A delegation runs in a child session under the other agent. Its reply comes
back to the asking session as a new turn (`[agent-reply:…]`), and a question
the child asks comes back as `[agent-question:…]`. That is `delegation_manager`'s
work; this is only the way in, so the routes call it exactly as the SPA's
session-scoped routes do.

A session delegates, follows up, cancels and answers from itself alone. Reads
span the account, through `may_read_agent`, like every other read.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status

from ..delegations import DelegationError, DelegationRunState, delegation_manager
from ..deps import SessionMgr
from ..sessions import SessionManager
from .caller import Caller, own_session_only, require, session_for
from .models import (
    Delegation,
    DelegationAnswer,
    DelegationAnswered,
    DelegationCancel,
    DelegationFollowUp,
    DelegationStart,
    DelegationStarted,
)
from .paging import CursorParam, Limit, Page, page_descending
from .sessions import require_readable_session

router = APIRouter(prefix="/delegations", tags=["v1"])


def _row(rec: DelegationRunState) -> Delegation:
    return Delegation(**rec.to_public_dict())


def _raise(e: DelegationError) -> HTTPException:
    return HTTPException(e.status_code, str(e))


async def _readable(
    session_manager: SessionManager, caller: Caller, delegation_id: str
) -> DelegationRunState:
    rec = await delegation_manager.get_delegation(delegation_id)
    if rec is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Delegation not found")
    try:
        await require_readable_session(session_manager, caller, rec.parent_session_id)
    except HTTPException:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Delegation not found") from None
    return rec


async def _own(session_manager: SessionManager, caller: Caller, delegation_id: str) -> DelegationRunState:
    """A delegation this caller may act on: readable, and for a session, one it
    started itself."""
    rec = await _readable(session_manager, caller, delegation_id)
    if caller.kind == "session" and rec.parent_session_id != caller.session_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Delegation not found")
    return rec


def _live_parent(session_manager: SessionManager, caller: Caller, session_id: str) -> None:
    """Starting or continuing needs a live asking session: the reply has to
    arrive somewhere someone will see it."""
    if session_manager.get_session(session_id, caller.user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")


def _reply_note(rec: DelegationRunState, *, continued: bool) -> str:
    target = rec.target_agent_name
    first = (
        f"Continued delegation {rec.delegation_id} with {target} in the same session; "
        "they have the earlier rounds in their transcript."
        if continued
        else f"Started delegation {rec.delegation_id} to {target}; they are working on it now."
    )
    return (
        f"{first} Tell the user briefly what you asked, then end your turn. The reply "
        f"arrives as a new turn starting `[agent-reply:{target} delegation={rec.delegation_id}]` "
        "(or `[agent-error:…]`)."
    )


@router.get("", response_model=Page[Delegation])
async def list_delegations(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("delegations:read")],
    session: str | None = Query(None, description="Whose delegations; a session's own by default"),
    limit: int = Limit,
    cursor: str | None = CursorParam,
):
    session_id = session_for(caller, session)
    await require_readable_session(session_manager, caller, session_id)
    items = [_row(r) for r in await delegation_manager.list_delegations(session_id)]
    page, nxt = page_descending(items, lambda d: (d.created_at, d.delegation_id), cursor, limit)
    return Page[Delegation](items=page, next_cursor=nxt)


@router.get("/{delegation_id}", response_model=Delegation)
async def show_delegation(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("delegations:read")],
    delegation_id: str,
):
    return _row(await _readable(session_manager, caller, delegation_id))


@router.post("", response_model=DelegationStarted, status_code=status.HTTP_201_CREATED)
async def start_delegation(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("delegations:write")],
    req: DelegationStart,
):
    session_id = session_for(caller, req.session)
    own_session_only(caller, session_id)
    _live_parent(session_manager, caller, session_id)
    try:
        rec = await delegation_manager.start_delegation(
            parent_session_id=session_id,
            agent_name=req.agent,
            request=req.request,
            files=req.files,
            user_id=caller.user_id,
        )
    except DelegationError as e:
        raise _raise(e) from None
    return DelegationStarted(**rec.to_public_dict(), note=_reply_note(rec, continued=False))


@router.post("/{delegation_id}/follow-up", response_model=DelegationStarted, status_code=status.HTTP_201_CREATED)
async def follow_up_delegation(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("delegations:write")],
    delegation_id: str,
    req: DelegationFollowUp,
):
    rec = await _own(session_manager, caller, delegation_id)
    _live_parent(session_manager, caller, rec.parent_session_id)
    try:
        rec = await delegation_manager.follow_up_delegation(
            parent_session_id=rec.parent_session_id,
            delegation_id=delegation_id,
            request=req.request,
            user_id=caller.user_id,
        )
    except DelegationError as e:
        raise _raise(e) from None
    return DelegationStarted(**rec.to_public_dict(), note=_reply_note(rec, continued=True))


@router.post("/{delegation_id}/cancel", response_model=Delegation)
async def cancel_delegation(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("delegations:write")],
    delegation_id: str,
    req: DelegationCancel | None = None,
):
    await _own(session_manager, caller, delegation_id)
    try:
        rec = await delegation_manager.cancel_delegation(
            delegation_id, reason=(req.reason if req else None)
        )
    except DelegationError as e:
        raise _raise(e) from None
    return _row(rec)


@router.post("/{delegation_id}/answer", response_model=DelegationAnswered)
async def answer_delegation(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("delegations:write")],
    delegation_id: str,
    req: DelegationAnswer,
):
    await _own(session_manager, caller, delegation_id)
    try:
        out: dict[str, Any] = await delegation_manager.answer_pending_question(
            delegation_id, req.choice, user_id=caller.user_id
        )
    except DelegationError as e:
        raise _raise(e) from None
    return DelegationAnswered(**out)
