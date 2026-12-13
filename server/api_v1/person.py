"""`/api/v1/routes` — what an Agent acting for its person may do in Octopus
(octo-cli.md §8.11).

The person's own routes are the web app's; an Agent with 'Act for you in
Octopus' calls them through `octox api <method> <path>`. This is the list it
reads first: every such route, its method, and what it does, less what stays
the person's alone (`person_routes.PERSON_ONLY`).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Request

from .. import person_routes
from .caller import Caller, require
from .models import PersonRoutes

router = APIRouter(tags=["v1"])


@router.get("/routes", response_model=PersonRoutes)
async def person_route_list(request: Request, caller: Annotated[Caller, require("person:read")]):
    """Every route of the person's an Agent acting for them may use. A read any
    session may make: calling one is what takes 'Act for you in Octopus'."""
    del caller
    return PersonRoutes(
        routes=person_routes.listing(request.app),
        person_only=[
            {"method": e.method, "path": e.path, "why": e.why} for e in person_routes.PERSON_ONLY
        ],
        note=(
            "Call one with `octox api <method> <path>` (`--json` for a body, `--file` for an "
            "upload). Each acts as your person: it changes what they see, so tell them what you "
            "did. What is under person_only is theirs alone; ask them."
        ),
    )
