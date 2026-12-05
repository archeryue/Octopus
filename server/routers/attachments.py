"""Attachment upload/download for sessions.

Three endpoints, all auth-gated by the session-level bearer token:

  POST   /api/sessions/{session_id}/attachments                     multipart upload
  GET    /api/sessions/{session_id}/attachments/{attachment_id}/meta   what the viewer needs
  GET    /api/sessions/{session_id}/attachments/{attachment_id}        the bytes (?download=1)

Upload returns AttachmentMetadata so the frontend can render a chip
immediately and remember the id to include in the next send_message
WebSocket frame. The on-disk path stays server-side; clients only ever
see the metadata and fetch the file back via the GET endpoint.

Attachment storage layout + lifecycle live in `server/attachments.py`.
"""

from __future__ import annotations

import logging
import posixpath

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import Response

from ..artifacts import announce, record_upload
from ..attachments import (
    MAX_FILE_BYTES,
    AttachmentError,
    dimensions_of,
    get_path,
    get_path_with_fork_fallback,
    save_upload,
)
from ..auth import verify_token
from ..deps import ScopeUser, SessionMgr, ViewerUser
from ..file_kinds import describe, disposition_for, kind_of, mime_for
from ..image_size import HEADER_BYTES
from ..models import AttachmentMetadata, FileMeta
from ..runtime import get_runtime
from ..sessions import SessionManager
from .responses import runtime_file_response

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/sessions", tags=["attachments"])


def _require_session(
    session_manager: SessionManager, session_id: str, user_id: str | None
) -> None:
    """404 if the session isn't in memory — or isn't this account's. We don't
    allow uploads to archived sessions: they're read-only history."""
    if session_manager.get_session(session_id, user_id) is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"Session {session_id} not found"
        )


@router.post(
    "/{session_id}/attachments",
    response_model=AttachmentMetadata,
    status_code=status.HTTP_201_CREATED,
)
async def upload_attachment(
    session_manager: SessionMgr,
    session_id: str,
    file: UploadFile,
    user_id: ScopeUser = None,
    _: str = Depends(verify_token),
) -> AttachmentMetadata:
    _require_session(session_manager, session_id, user_id)

    # Read fully into memory: the cap is small (25 MB) and the storage
    # module needs the bytes for size + write. Streaming to disk first
    # would complicate the size-check error path.
    content = await file.read()
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"attachment exceeds {MAX_FILE_BYTES} bytes",
        )

    owner = await session_manager.session_tenant(session_id, user_id)
    try:
        record = await save_upload(
            owner,
            session_id=session_id,
            filename=file.filename or "file",
            content=content,
            declared_mime=file.content_type,
        )
    except AttachmentError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))

    # Every upload is an artifact (apps-in-the-conversation.md §6.2), made in
    # the request that saves the file so the two cannot disagree.
    session = session_manager.get_session(session_id, user_id)
    artifact = await record_upload(
        session_manager.db,
        owner=owner,
        session_id=session_id,
        agent_id=session.agent_id if session else None,
        attachment_id=record.id,
        filename=record.filename,
        path=record.path,
    )
    await announce(session_manager, artifact)

    width, height = dimensions_of(content[:HEADER_BYTES], record.mime_type)
    return AttachmentMetadata(
        id=record.id,
        filename=record.filename,
        size=record.size,
        mime_type=record.mime_type,
        width=width,
        height=height,
    )


async def _stored_attachment(
    session_manager: SessionManager, session_id: str, attachment_id: str, user_id: str | None
) -> tuple[str | None, str, str]:
    """`(owner, path, display name)` of an attachment this account may read;
    404 otherwise.

    The session need not still be in memory — once a message references an
    attachment, the history should render it even after the session is
    archived; a hard delete wipes the files, so a missing file 404s here.
    Fork fallback (session-rewind.md §5.1 step 5.2): a fork copies only
    attachment metadata, so resolve from the fork's own dir first, then walk
    its `forked_from_session_id` ancestors."""
    if not await session_manager.session_belongs_to(session_id, user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")
    owner = await session_manager.session_tenant(session_id, user_id)
    path = await get_path(owner, session_id, attachment_id)
    if path is None:
        ancestors = await session_manager.fork_ancestor_ids(session_id, user_id=user_id)
        path = await get_path_with_fork_fallback(owner, ancestors, attachment_id)
    if path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")
    # On disk it is `<id>__<name>`; the user's own name is what they see.
    base = posixpath.basename(path)
    display_name = base.split("__", 1)[1] if "__" in base else base
    return owner, path, display_name


@router.get(
    "/{session_id}/attachments/{attachment_id}/meta", response_model=FileMeta
)
async def attachment_meta(
    session_manager: SessionMgr,
    session_id: str,
    attachment_id: str,
    user_id: ViewerUser = None,
) -> FileMeta:
    """What the viewer needs to open an upload (apps-in-the-conversation.md
    §3.2) — the same shape `/files/meta` answers for a working-directory file."""
    owner, path, name = await _stored_attachment(
        session_manager, session_id, attachment_id, user_id
    )
    st = await get_runtime().stat(owner, path)
    if st is None or st.kind != "file":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")
    return describe(name, name, st.size)


@router.get("/{session_id}/attachments/{attachment_id}")
async def download_attachment(
    request: Request,
    session_manager: SessionMgr,
    session_id: str,
    attachment_id: str,
    download: bool = Query(False),
    user_id: ViewerUser = None,
) -> Response:
    """The upload's bytes. `ViewerUser` rather than `verify_token`, because an
    `<img src>` cannot carry an Authorization header — it admits the request
    from the header, the query or the cookie, and says whose sessions it may
    read.

    Served as what its *name* says (`file_kinds`), never as what the uploader's
    browser declared: an uploaded `.html` is `text/plain` and an `.svg` is never
    inline, so nothing a user sends can run on this origin. `?download=1` is the
    download button; without it, a raster image or PDF is shown."""
    owner, path, name = await _stored_attachment(
        session_manager, session_id, attachment_id, user_id
    )
    mime = mime_for(name, kind_of(name))
    return await runtime_file_response(
        request,
        owner,
        path,
        media_type=mime,
        filename=name,
        disposition=disposition_for(mime, download=download),
    )
