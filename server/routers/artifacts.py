"""Artifacts routes (docs/plans/apps-in-the-conversation.md §6).

Data in the core, view in the app (§6.1): these are the routes the
conversation's cards, the file viewer's "Save as artifact" and the bundled
Artifacts app all read through. Two groups:

  * ``/api/artifacts`` — the account's artifacts: list (with the app's
    filters), one, its bytes, its thumbnail, its versions (each one's bytes
    and thumbnail, and restoring one — artifacts-gallery-and-versions.md §7),
    publish a working-directory file (`origin=user`), remove it.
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
    ArtifactVersionRead,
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


# A thumbnail's URL names the file it was made from (§4: the key is the
# file's size and time, a version's number for a version), so its answer never
# changes and the browser keeps it — for this user only.
_THUMB_HEADERS = {"Cache-Control": "private, max-age=31536000, immutable"}


@router.get("/{artifact_id}/thumbnail")
async def artifact_thumbnail(
    request: Request,
    session_manager: SessionMgr,
    artifact_id: str,
    k: str = Query(..., min_length=1, max_length=64),
    w: int = Query(art.THUMB_PX),
    user_id: ViewerUser = None,
) -> Response:
    """The current file's thumbnail (artifacts-gallery-and-versions.md §4), for
    the key `ArtifactRead.thumbnail` gave, `w` px on its longer side (480 for
    a gallery tile, 960 for the conversation's card). A key that is not the
    file's now is a 404 — the URL named a file this no longer is."""
    if w not in art.THUMB_SIZES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"w is one of {list(art.THUMB_SIZES)}")
    row = await _own(session_manager.db, artifact_id, user_id)
    path = await art.thumbnail(row, k, w)
    if path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No thumbnail for this file")
    return await runtime_file_response(
        request, row.get("user_id"), path, media_type="image/webp",
        disposition="inline", headers=_THUMB_HEADERS,
    )


async def _version(db: Database, row: dict, n: int) -> dict:
    version = await db.get_artifact_version(row["id"], n)
    if version is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Version {n} not found")
    return version


@router.get("/{artifact_id}/versions", response_model=list[ArtifactVersionRead])
async def list_versions(
    session_manager: SessionMgr,
    artifact_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Every version of the artifact, newest first (§3)."""
    db = session_manager.db
    row = await _own(db, artifact_id, user_id)
    return [
        ArtifactVersionRead(**await art.describe_version(row, v))
        for v in await db.list_artifact_versions(artifact_id)
    ]


@router.get("/{artifact_id}/versions/{n}/content")
async def version_content(
    request: Request,
    session_manager: SessionMgr,
    artifact_id: str,
    n: int,
    download: bool = Query(False),
    user_id: ViewerUser = None,
) -> Response:
    """A version's bytes, by the same rules as the current file's. A kept
    version never changes, so the browser may keep it."""
    db = session_manager.db
    row = await _own(db, artifact_id, user_id)
    path = await art.version_path(row, await _version(db, row, n))
    if path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Version {n}'s bytes were not kept")
    name = art.file_name(row)
    mime = mime_for(name, kind_of(name))
    return await runtime_file_response(
        request,
        row.get("user_id"),
        path,
        media_type=mime,
        filename=f"v{n}-{name}" if download else name,
        disposition=disposition_for(mime, download=download),
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


@router.get("/{artifact_id}/versions/{n}/thumbnail")
async def version_thumbnail(
    request: Request,
    session_manager: SessionMgr,
    artifact_id: str,
    n: int,
    w: int = Query(art.THUMB_PX),
    user_id: ViewerUser = None,
) -> Response:
    if w not in art.THUMB_SIZES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"w is one of {list(art.THUMB_SIZES)}")
    db = session_manager.db
    row = await _own(db, artifact_id, user_id)
    path = await art.version_thumbnail(row, await _version(db, row, n), w)
    if path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No thumbnail for this version")
    return await runtime_file_response(
        request, row.get("user_id"), path, media_type="image/webp",
        disposition="inline", headers=_THUMB_HEADERS,
    )


@router.post("/{artifact_id}/versions/{n}/restore", response_model=ArtifactRead)
async def restore_version(
    session_manager: SessionMgr,
    artifact_id: str,
    n: int,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Write version n back as the working file, kept as a new version (§3.4)."""
    db = session_manager.db
    row = await _own(db, artifact_id, user_id)
    try:
        restored = await art.restore(db, row, n)
    except art.ArtifactError as e:
        raise _error(e)
    return ArtifactRead(**await art.announce(session_manager, restored))


@router.delete("/{artifact_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_artifact(
    session_manager: SessionMgr,
    artifact_id: str,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
):
    """Removes the artifact and what was kept of it — its versions and
    thumbnails; the working file is its session's (§6.2)."""
    db = session_manager.db
    row = await _own(db, artifact_id, user_id)
    await db.delete_artifact(artifact_id)
    await art.remove_store(row.get("user_id"), artifact_id)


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
