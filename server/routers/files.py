"""In-app file viewer endpoint + `/showme` reference resolver.

Streams a file from the session's working_dir to the browser modal.
`/showme` is a client-only flow: the browser sends the user's reference to
the resolver below (a one-shot model call interprets it in conversation
context), receives a concrete path, then fetches bytes through the
endpoints here. Security gates live in `server/file_viewer.py` so the read
paths can't drift.

Auth: bearer header OR `?token=`. The query-param path exists because
the dialog renders images/PDFs via `<img src>` / `<iframe src>`, and
those can't carry custom headers. Same auth value as the bearer one;
no second weaker token to leak.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, Response

from ..deps import SessionMgr, ViewerUser
from ..file_viewer import (
    FileNotFound,
    FileTooLarge,
    PathRejected,
    ResolvedFile,
    UnsupportedType,
    resolve_safe_path,
)
from ..harness import get_harness
from ..models import ShowMeResolveRequest, ShowMeResolveResponse
from ..sessions import SessionManager
from ..showme_ai import resolve_showme_reference
from .responses import runtime_file_response

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/sessions", tags=["files"])


async def _working_dir_for(
    session_manager: SessionManager, session_id: str, user_id: str | None
) -> str:
    """Pull working_dir from the live session or, if archived, from the DB.

    Both halves scoped: these routes hand out the *contents of files*, so a
    session id belonging to another account has to be a 404 rather than a path
    to read from (multi-tenancy.md §5).
    """
    live = session_manager.get_session(session_id, user_id)
    if live is not None:
        return live.working_dir
    archived = await session_manager.load_archived_session_detail(
        session_id, user_id
    )
    if archived is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    return archived.working_dir


async def _resolve_or_raise(
    session_manager: SessionManager, session_id: str, user_id: str | None, path: str
) -> ResolvedFile:
    working_dir = await _working_dir_for(session_manager, session_id, user_id)
    tenant = await session_manager.session_tenant(session_id, user_id)
    try:
        return await resolve_safe_path(tenant, working_dir, path)
    except PathRejected as e:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e))
    except FileNotFound as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    except FileTooLarge as e:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, str(e))
    except UnsupportedType as e:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, str(e))


@router.post("/{session_id}/showme/resolve", response_model=ShowMeResolveResponse)
async def resolve_showme(
    session_manager: SessionMgr,
    session_id: str,
    req: ShowMeResolveRequest,
    user_id: ViewerUser = None,
) -> ShowMeResolveResponse:
    """Resolve a human file reference into a concrete viewer path."""
    session = session_manager.get_session(session_id, user_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    if session.agent_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")

    agent = await session_manager.db.get_agent(session.agent_id, user_id)
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")

    harness = get_harness(session.backend)
    # Resolve through the same path the turn engine uses so the harness gets a
    # proper HarnessCredential (decrypted, OAuth-refreshed for Claude, or
    # `home_dir` for Codex), not a raw DB row. Effective id: session override
    # wins over the agent's default (agent-refactor.md §5.2 / decision #2).
    try:
        credential = await session_manager.resolve_session_credential(
            session, agent, harness,
            context=f"showme resolver for session {session_id}",
        )
        result = await resolve_showme_reference(
            req.text,
            # A one-shot is a turn: counted against the account (H4).
            harness=session_manager.gated(harness, session.user_id),
            model=agent.get("model"),
            credential=credential,
            working_dir=session.working_dir,
            messages=await session_manager.db.load_messages(session_id),
            session_name=session.name,
            user_id=session.user_id,
        )
    except Exception:
        # Don't leak raw model/harness errors (paths, credential labels,
        # tracebacks) to the client; log them for the operator.
        logger.exception("showme resolve failed for session %s", session_id)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "Couldn't resolve the file reference.",
        )
    return ShowMeResolveResponse(path=result.path, message=result.message)


@router.get("/{session_id}/files/meta")
async def file_meta(
    session_manager: SessionMgr,
    session_id: str,
    path: str = Query(...),
    user_id: ViewerUser = None,
) -> JSONResponse:
    """Metadata-only sibling of /files.

    The dialog hits this first to decide which renderer to mount and
    whether to skip the bytes fetch entirely (e.g. for an oversized
    file, we show the error inline rather than streaming kilobytes
    that will never render). Same security path as /files.
    """
    resolved = await _resolve_or_raise(session_manager, session_id, user_id, path)
    return JSONResponse(
        {
            "path": resolved.relative_path,
            "kind": resolved.kind,
            "mime_type": resolved.mime_type,
            "size": resolved.size,
        }
    )


@router.get("/{session_id}/files")
async def get_file(
    request: Request,
    session_manager: SessionMgr,
    session_id: str,
    path: str = Query(...),
    user_id: ViewerUser = None,
) -> Response:
    resolved = await _resolve_or_raise(session_manager, session_id, user_id, path)
    # media_type overridden so e.g. .md is delivered as text/markdown rather
    # than the default application/octet-stream.
    return await runtime_file_response(
        request,
        await session_manager.session_tenant(session_id, user_id),
        str(resolved.abs_path),
        media_type=resolved.mime_type,
        filename=resolved.abs_path.name,
    )
