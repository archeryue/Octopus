"""Artifacts routes (docs/plans/apps-in-the-conversation.md §6).

Data in the core, view in the app (§6.1): these are the routes the
conversation's cards, the file viewer's "Save as artifact" and the bundled
Artifacts app all read through. Two groups:

  * ``/api/artifacts`` — the account's artifacts: list (with the app's
    filters), one, its bytes, publish a working-directory file (`origin=user`),
    remove the reference.
  * ``/api/sessions/{sid}/artifacts`` — the agent's side, behind
    `mcp__artifacts__*`: publish from a turn (`origin=agent`), list. The
    session is the one thing the caller is trusted with; the account whose
    artifacts it sees is the session's.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import Response

from .. import artifacts as art
from ..auth import verify_token
from ..database import Database
from ..deps import ScopeUser, SessionMgr, ViewerUser
from ..file_kinds import disposition_for, kind_of, mime_for
from ..models import (
    AppLink,
    ArtifactPublish,
    ArtifactPublished,
    ArtifactRead,
    SessionArtifactPublish,
)
from ..sessions import SessionManager
from .responses import runtime_file_response

router = APIRouter(prefix="/api/artifacts", tags=["artifacts"])
session_router = APIRouter(prefix="/api/sessions", tags=["artifacts"])


def _error(e: art.ArtifactError) -> HTTPException:
    return HTTPException(e.status_code, e.message)


async def _own(db: Database, artifact_id: str, user_id: str | None) -> dict:
    row = await db.get_artifact(artifact_id, user_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Artifact not found")
    return row


async def _published(session_manager: SessionManager, row: dict) -> ArtifactPublished:
    """The answer to a publish or a save, after telling the owner's browsers."""
    described = await art.announce(session_manager, row)
    link = await art.app_link(session_manager.db, row)
    return ArtifactPublished(
        artifact=ArtifactRead(**described),
        link=AppLink(**link) if link else None,
    )


@router.get("", response_model=list[ArtifactRead])
async def list_artifacts(
    session_manager: SessionMgr,
    session_id: str | None = None,
    agent_id: str | None = None,
    kind: str | None = None,
    origin: str | None = None,
    q: str | None = None,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Every artifact of the account's, newest first; any filter narrows it."""
    db = session_manager.db
    rows = await db.list_artifacts(
        user_id=user_id, session_id=session_id, agent_id=agent_id,
        kind=kind, origin=origin, query=q,
    )
    return [ArtifactRead(**d) for d in await art.describe_all(rows)]


@router.post("", response_model=ArtifactPublished, status_code=status.HTTP_201_CREATED)
async def save_artifact(
    session_manager: SessionMgr,
    req: ArtifactPublish,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """"Save as artifact" on a file the viewer opened (`origin=user`)."""
    db = session_manager.db
    session = await db.session_record(req.session_id, user_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Session {req.session_id} not found")
    try:
        row = await art.publish(db, session=session, path=req.path, title=req.title, origin="user")
    except art.ArtifactError as e:
        raise _error(e)
    return await _published(session_manager, row)


@router.get("/{artifact_id}", response_model=ArtifactRead)
async def get_artifact(
    session_manager: SessionMgr,
    artifact_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    db = session_manager.db
    return ArtifactRead(**await art.describe(await _own(db, artifact_id, user_id)))


@router.get("/{artifact_id}/content")
async def artifact_content(
    request: Request,
    session_manager: SessionMgr,
    artifact_id: str,
    download: bool = Query(False),
    user_id: ViewerUser = None,
) -> Response:
    """The file's bytes, re-confined on this read (§6.4) and served by the
    viewer's rules (§3.3): as what its *name* says, inline only for a raster
    image or a PDF, so nothing an agent wrote runs as Octopus. An HTML
    artifact comes back as text; the Artifacts app is what runs it, in a frame
    with no origin of its own."""
    row = await _own(session_manager.db, artifact_id, user_id)
    path = await art.locate(row)
    if path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This artifact's file no longer exists")
    name = art.file_name(row)
    mime = mime_for(name, kind_of(name))
    return await runtime_file_response(
        request,
        row.get("user_id"),
        path,
        media_type=mime,
        filename=name,
        disposition=disposition_for(mime, download=download),
        headers={"Cache-Control": "no-store"},
    )


@router.delete("/{artifact_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_artifact(
    session_manager: SessionMgr,
    artifact_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    db = session_manager.db
    """Removes the reference only — the file is its session's (§6.2)."""
    await _own(db, artifact_id, user_id)
    await db.delete_artifact(artifact_id)


# ------------------------------------------------------- the agent's side


def _live_session(session_manager: SessionManager, session_id: str, user_id: str | None):
    session = session_manager.get_session(session_id, user_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Session {session_id} not found")
    return session


@session_router.post(
    "/{session_id}/artifacts",
    response_model=ArtifactPublished,
    status_code=status.HTTP_201_CREATED,
)
async def publish_session_artifact(
    session_manager: SessionMgr,
    session_id: str,
    req: SessionArtifactPublish,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """`mcp__artifacts__publish` — a file from this session's working
    directory, published by its agent. The answer carries the link the
    conversation draws as a card (§6.5)."""
    _live_session(session_manager, session_id, user_id)
    db = session_manager.db
    session = await db.session_record(session_id, user_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Session {session_id} not found")
    try:
        row = await art.publish(
            db, session=session, path=req.path, title=req.title, origin="agent"
        )
    except art.ArtifactError as e:
        raise _error(e)
    return await _published(session_manager, row)


@session_router.get("/{session_id}/artifacts", response_model=list[ArtifactRead])
async def list_session_artifacts(
    session_manager: SessionMgr,
    session_id: str,
    session_only: bool = True,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """`mcp__artifacts__list` — this conversation's artifacts, or with
    `session_only=false` every one of the account's."""
    _live_session(session_manager, session_id, user_id)
    rows = await session_manager.db.list_artifacts(
        user_id=user_id,
        session_id=session_id if session_only else None,
    )
    return [ArtifactRead(**d) for d in await art.describe_all(rows)]
