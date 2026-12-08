"""`/api/preferences` — what the person has told Octopus about themselves
(docs/plans/schedule-tool.md §10).

Today that is their time zone, which the browser reports on load: a schedule an
agent sets without naming a zone fires on the person's clock, not the server's
(a container's is UTC). Scoped like every route: an account's own row, or
before accounts the install's.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, status

from ..auth import verify_token
from ..deps import ScopeUser
from ..models import Preferences, UpdatePreferencesRequest
from ..schedule_ai import ScheduleParseError, resolve_timezone

if TYPE_CHECKING:  # annotations only
    from ..database import Database

router = APIRouter(prefix="/api/preferences", tags=["preferences"])

_db: Database | None = None


def set_db(db: Database) -> None:
    global _db
    _db = db


def _require_db() -> Database:
    if _db is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "database not yet initialized")
    return _db


@router.get("", response_model=Preferences)
async def get_preferences(user_id: ScopeUser = None, _: str = Depends(verify_token)):
    """The caller's preferences; `timezone` is null until a browser reports one."""
    return Preferences(timezone=await _require_db().get_timezone(user_id))


@router.put("", response_model=Preferences)
async def update_preferences(
    req: UpdatePreferencesRequest,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Record the caller's time zone (an IANA name, e.g. `America/Los_Angeles`)."""
    if not req.timezone or not req.timezone.strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Name a time zone.")
    try:
        tz = resolve_timezone(req.timezone)
    except ScheduleParseError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e))
    await _require_db().set_timezone(user_id, tz)
    return Preferences(timezone=tz)
