"""What the deploy pipeline asks of this install (deploy-pipeline.md §7.3).

Two routes, for one caller: EndlexAPI, the console that replaces this process
with a new release. It drains first — no new work starts — and waits for
`active` to reach 0, so a release does not cut a turn off halfway.

They belong to the instance, not to any account, so they take no account scope
(`tests/test_route_scoping.py` lists them with the reason). They answer only
the deploy token: a machine caller should not hold the owner's password, and
it must not be able to read anybody's data either — these return ids and
counts, never content. The request comes over the Docker bridge, not from
127.0.0.1, so the source address proves nothing and the token is the only
check.
"""

from __future__ import annotations

import hmac
import logging
import os
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from ..bg_tasks import bg_task_manager
from ..config import settings
from ..delegations import delegation_manager
from ..deps import SessionMgr
from ..instance import instance
from ..research import research_manager

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/admin", tags=["admin"])

_bearer = HTTPBearer(auto_error=False)

# How far ahead `schedules_due` looks: long enough to cover a drain.
SCHEDULES_DUE_WINDOW_S = 15 * 60


def _deploy_token() -> str | None:
    """The token, read on every call so replacing the file needs no restart."""
    path = settings.deploy_token_file
    if not path:
        return None
    try:
        with open(os.path.expanduser(path)) as f:
            token = f.read().strip()
    except FileNotFoundError:
        return None
    return token or None


async def deploy_caller(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> None:
    """Admit the deploy token and nothing else — not an account's bearer, not
    the install token, not an agent's MCP scope."""
    expected = _deploy_token()
    if expected is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "no deploy token is configured (OCTOPUS_DEPLOY_TOKEN_FILE)",
        )
    if creds is None or not hmac.compare_digest(
        creds.credentials.encode(), expected.encode()
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid deploy token")


DeployCaller = Annotated[None, Depends(deploy_caller)]


@router.get("/activity")
async def activity(
    session_manager: SessionMgr, request: Request, _: DeployCaller
) -> dict[str, Any]:
    """What is running. `active` is the one number a deploy waits on: every
    turn, bg task, research job and delegation in flight. `schedules_due` is
    for the person watching — a drain defers those rather than waiting for
    them, so they are not counted."""
    turns = session_manager.turns_in_flight()
    bg = bg_task_manager.in_flight()
    research = research_manager.in_flight()
    delegations = delegation_manager.in_flight()
    runner = getattr(request.app.state, "schedule_runner", None)
    due = runner.due_within(SCHEDULES_DUE_WINDOW_S) if runner is not None else []
    return {
        "active": len(turns) + len(bg) + len(research) + len(delegations),
        "draining": instance.draining,
        "turns": turns,
        "bg_tasks": bg,
        "research": research,
        "delegations": delegations,
        "schedules_due": due,
    }


class DrainRequest(BaseModel):
    on: bool


@router.post("/drain")
async def drain(
    req: DrainRequest, session_manager: SessionMgr, request: Request, _: DeployCaller
) -> dict[str, Any]:
    """Start or end a drain. Idempotent both ways.

    Ending one without a restart means the release was abandoned, so the
    schedules that came due meanwhile run now rather than after a restart that
    is no longer coming.
    """
    runner = getattr(request.app.state, "schedule_runner", None)
    if req.on and not instance.draining:
        instance.draining_since = datetime.now(UTC).isoformat()
        logger.info("draining for a release: new turns are refused")
    elif not req.on and instance.draining:
        instance.draining_since = None
        logger.info("drain ended without a restart; new turns are accepted again")
        if runner is not None:
            await runner.fire_deferred()
    await session_manager.broadcast_to_everyone(instance.state())
    return {"draining": instance.draining, "since": instance.draining_since}
