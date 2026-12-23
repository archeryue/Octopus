"""`/api/v1` — the interface layer (docs/plans/octo-cli.md §2.1, §7).

One typed, scoped surface for what agents, Applications and people share,
with `octox` (`server/octo/`) as its client. Every route here names the one
scope it needs (`caller.require`); `tests/test_api_v1.py` fails for one that
does not.
"""

from __future__ import annotations

from fastapi import APIRouter

from ..instance import instance
from . import (
    agents,
    apps,
    artifacts,
    bg,
    channels,
    delegations,
    ledger,
    monitor,
    notifications,
    person,
    questions,
    schedules,
    sessions,
    skills,
    usage,
)
from .caller import AnyCaller
from .models import ServerRelease, WhoAmI

PREFIX = "/api/v1"

router = APIRouter(prefix=PREFIX)


@router.get("/whoami", response_model=WhoAmI, tags=["v1"])
async def whoami(caller: AnyCaller):
    """Who this bearer is, what it may do, and which build answered."""
    return WhoAmI(
        **caller.describe(),
        server=ServerRelease(release=instance.release.release, sha=instance.release.sha),
    )


for _module in (
    agents,
    sessions,
    schedules,
    bg,
    delegations,
    questions,
    notifications,
    artifacts,
    apps,
    skills,
    ledger,
    channels,
    monitor,
    person,
    usage,
):
    router.include_router(_module.router)
