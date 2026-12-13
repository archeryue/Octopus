"""`/api/v1/artifacts` — files published for the person to look at
(octo-cli.md §8; apps-in-the-conversation.md §6).

An artifact is a reference to a file in a session's working directory, or an
upload. Publishing goes through `artifacts.publish` exactly as the SPA's "Save
as artifact" does, with `origin=agent`; the answer carries the link the
conversation draws as a card, read back from the `octox artifacts publish` call's
own output.

A session publishes from itself alone. Reads span the account, through
`may_read_agent`, like every other read.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status

from .. import artifacts as art
from ..deps import SessionMgr
from ..models import ArtifactRead
from ..routers.artifacts import published
from .caller import Caller, own_session_only, readable_agent_only, require, session_for
from .models import ArtifactPublishedV1, ArtifactPublishV1
from .paging import CursorParam, Limit, Page, page_descending
from .sessions import require_readable_session

router = APIRouter(prefix="/artifacts", tags=["v1"])


def _note(published: dict) -> str:
    version = (published.get("artifact") or {}).get("version") or 0
    kept = f" as version {version}" if version else ""
    if published.get("link"):
        return (
            f"Published{kept}. The user now sees this as a card; clicking it opens "
            "the artifact in the side panel."
        )
    return (
        f"Published{kept}. The user's Artifacts app is archived, so there is no card "
        "to open it from."
    )


@router.post("", response_model=ArtifactPublishedV1, status_code=status.HTTP_201_CREATED)
async def publish_artifact(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("artifacts:write")],
    req: ArtifactPublishV1,
):
    session_id = session_for(caller, req.session)
    own_session_only(caller, session_id)
    if session_manager.get_session(session_id, caller.user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    db = session_manager.db
    session = await db.session_record(session_id, caller.user_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    try:
        row = await art.publish(
            db, session=session, path=req.path, title=req.title, origin="agent"
        )
    except art.ArtifactError as e:
        raise HTTPException(e.status_code, e.message) from None
    out = (await published(session_manager, row)).model_dump(mode="json")
    return ArtifactPublishedV1(**out, note=_note(out))


@router.get("", response_model=Page[ArtifactRead])
async def list_artifacts(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("artifacts:read")],
    session: str | None = Query(
        None, description="Only this conversation's (inside a session: its own, the default)"
    ),
    everywhere: bool = Query(False, description="Every conversation's, not one session's"),
    agent: str | None = Query(None, description="Only those of this agent's sessions (an id)"),
    kind: str | None = Query(None, description="markdown, code, text, image, pdf, html, table, file"),
    q: str | None = Query(None, description="Words in the title or the path"),
    limit: int = Limit,
    cursor: str | None = CursorParam,
):
    """Artifacts, newest first — only those of agents this caller may read.
    Inside a session it starts at that conversation's, as the person sees them
    on its cards; `everywhere` widens it to the account."""
    if session is None and not everywhere:
        session = caller.session_id
    if session is not None:
        await require_readable_session(session_manager, caller, session)
    if agent is not None:
        readable_agent_only(caller, agent, "Agent")
    rows = await session_manager.db.list_artifacts(
        user_id=caller.user_id, session_id=session, agent_id=agent, kind=kind, query=q
    )
    rows = [r for r in rows if caller.may_read_agent(r.get("agent_id"))]
    page, nxt = page_descending(rows, lambda r: (r["updated_at"], r["id"]), cursor, limit)
    return Page[ArtifactRead](
        items=[ArtifactRead(**d) for d in await art.describe_all(page)], next_cursor=nxt
    )


@router.get("/{artifact_id}", response_model=ArtifactRead)
async def show_artifact(
    session_manager: SessionMgr,
    caller: Annotated[Caller, require("artifacts:read")],
    artifact_id: str,
):
    row = await session_manager.db.get_artifact(artifact_id, caller.user_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Artifact not found")
    readable_agent_only(caller, row.get("agent_id"), "Artifact")
    return ArtifactRead(**await art.describe(row))
