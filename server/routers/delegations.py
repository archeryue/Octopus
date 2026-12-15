"""REST endpoints for agent-to-agent delegations (agent-collaboration.md).

What the conversation's delegation cards read and the cancel button they
offer: a thin translation layer between HTTP and the in-process
`DelegationManager`. An agent starts, continues and answers a delegation
through `octox` (`/api/v1/delegations`, octo-cli.md §8), not here.

Both routes are session-scoped (`/api/sessions/{sid}/delegations`)
because a delegation always has a parent session. The delegation id
*is* the child session id — there's no parallel id space.

Auth: same bearer token as every other API surface.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from ..auth import verify_token
from ..delegations import DelegationError, delegation_manager
from ..deps import ScopeUser, SessionMgr

router = APIRouter(prefix="/api/sessions", tags=["delegations"])


class CancelDelegationRequest(BaseModel):
    reason: str | None = None


@router.get("/{session_id}/delegations")
async def list_delegations(
    session_manager: SessionMgr,
    session_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> list[dict[str, Any]]:
    """Recent delegations spawned by this session, newest first. The
    list includes finished ones so the model can see what it's
    asked recently. Currently capped at 25 inside the manager."""
    # Not `_require_session`: a parent session may have been archived while a
    # delegation is still in our in-memory registry, and we still want list to
    # work for inspection. Ownership is checked either way —
    # `session_belongs_to` answers for the archived case too.
    if not await session_manager.session_belongs_to(session_id, user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    rows = await delegation_manager.list_delegations(session_id)
    return [r.to_public_dict() for r in rows]


@router.post("/{session_id}/delegations/{delegation_id}/cancel")
async def cancel_delegation(
    session_manager: SessionMgr,
    session_id: str,
    delegation_id: str,
    req: CancelDelegationRequest | None = None,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> dict[str, Any]:
    """Best-effort cancel. Idempotent — cancelling a finished
    delegation returns the existing terminal record without touching
    anything. The parent gets an `[agent-error:…]` injection on the
    transition from running → cancelled."""
    rec = await delegation_manager.get_delegation(delegation_id)
    if (
        rec is None
        or rec.parent_session_id != session_id
        or not await session_manager.session_belongs_to(session_id, user_id)
    ):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "Delegation not found"
        )
    try:
        updated = await delegation_manager.cancel_delegation(
            delegation_id, reason=(req.reason if req else None)
        )
    except DelegationError as e:
        raise HTTPException(e.status_code, str(e))
    return updated.to_public_dict()
