"""Attachment upload/download for sessions.

Two endpoints, both auth-gated by the session-level bearer token:

  POST   /api/sessions/{session_id}/attachments   multipart upload
  GET    /api/sessions/{session_id}/attachments/{attachment_id}

Upload returns AttachmentMetadata so the frontend can render a chip
immediately and remember the id to include in the next send_message
WebSocket frame. The on-disk path stays server-side; clients only ever
see the metadata and fetch the file back via the GET endpoint.

Attachment storage layout + lifecycle live in `server/attachments.py`.
"""

from __future__ import annotations

import logging
import mimetypes
import posixpath

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import Response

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
from ..image_size import HEADER_BYTES
from ..models import AttachmentMetadata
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

    width, height = dimensions_of(content[:HEADER_BYTES], record.mime_type)
    return AttachmentMetadata(
        id=record.id,
        filename=record.filename,
        size=record.size,
        mime_type=record.mime_type,
        width=width,
        height=height,
    )


@router.get("/{session_id}/attachments/{attachment_id}")
async def download_attachment(
    request: Request,
    session_manager: SessionMgr,
    session_id: str,
    attachment_id: str,
    user_id: ViewerUser = None,
) -> Response:
    """`ViewerUser` rather than `verify_token`, because an `<img src>` cannot
    carry an Authorization header — it admits the request from the header, the
    query or the cookie, and says whose sessions it may read."""
    if not await session_manager.session_belongs_to(session_id, user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")

    # Don't require the session to still exist in memory — once a message
    # references an attachment, the chat history should be able to render
    # the chip / thumbnail even if the session was just archived. Hard
    # delete wipes the files, so a missing file naturally 404s below.
    #
    # Fork fallback (session-rewind.md §5.1 step 5.2): a fork copies only
    # attachment metadata, so resolve from the fork's own dir first, then walk
    # its `forked_from_session_id` ancestors.
    owner = await session_manager.session_tenant(session_id, user_id)
    path = await get_path(owner, session_id, attachment_id)
    if path is None:
        ancestors = await session_manager.fork_ancestor_ids(session_id, user_id=user_id)
        path = await get_path_with_fork_fallback(owner, ancestors, attachment_id)
    if path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")
    # Filename in the response: strip the `<id>__` prefix we use on disk
    # so the browser's "Save As" suggests the user's original name.
    base = posixpath.basename(path)
    display_name = base.split("__", 1)[1] if "__" in base else base
    return await runtime_file_response(
        request,
        owner,
        path,
        media_type=mimetypes.guess_type(display_name)[0] or "application/octet-stream",
        filename=display_name,
    )
