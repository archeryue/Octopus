"""Where outside apps and browsers reach a Channel over HTTP
(docs/plans/channels.md §7).

`/channels/<kind>` is a `fetched` tool's own address: every request is signed in
here, by `oauth_server`, and handed to the kind's adapter with its connection's
desk. Two pages beside it need no sign-in, because an app's built-in browser has
none: adding files to a message, and opening a file an Agent sent.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from string import Template
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from ..artifacts import file_name, locate
from ..attachments import MAX_ATTACHMENTS_PER_MESSAGE, MAX_FILE_BYTES
from ..deps import account_active
from ..file_kinds import disposition_for, kind_of, mime_for
from ..mcp_http import refuse_discover
from ..oauth_server import oauth_server, protected_resource_url
from ..public_url import public_origin
from ..routers.responses import runtime_file_response
from ..scoping import UNSCOPED
from ..users import token_digest
from . import registry
from .contract import Inbound, InboundFile, TryAgain
from .core import channel_manager
from .links import DROP_PATH, FILE_PATH, file_grant
from .outbox import now

logger = logging.getLogger(__name__)

# The proxies in front of an Octopus commonly take 100 MB in one request.
MAX_DROP_BYTES = 90 * 1024 * 1024


class ChannelEndpoints:
    """The ASGI app at `/channels`: one address per `fetched` kind."""

    def __init__(self) -> None:
        self._apps: dict[str, ASGIApp] = {}

    @asynccontextmanager
    async def serving(self) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            for adapter in registry.adapters():
                if adapter.kind.delivery == "fetched":
                    self._apps[adapter.kind.kind] = await stack.enter_async_context(adapter.serve())
            try:
                yield
            finally:
                self._apps.clear()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        kind = scope["path"].removeprefix(scope.get("root_path", "")).strip("/")
        app = self._apps.get(kind)
        if app is None:
            await JSONResponse({"detail": "Not found"}, 404)(scope, receive, send)
            return
        request = Request(scope)
        origin = public_origin(request)
        scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
        token = None
        if scheme.lower() == "bearer":
            token = await oauth_server.signed_in(bearer.strip(), kind, origin)
        if token is None:
            # How a client learns where to sign in (RFC 9728).
            challenge = f'Bearer resource_metadata="{protected_resource_url(kind, origin)}"'
            if bearer:
                challenge += ', error="invalid_token"'
            answer = JSONResponse(
                {"error": "invalid_token", "error_description": "Sign in to Octopus."},
                401,
                {"WWW-Authenticate": challenge},
            )
            await answer(scope, receive, send)
            return
        if scope["method"] != "POST":
            # Nothing is pushed over this address, so there is no stream to open.
            await JSONResponse({"detail": "POST only"}, 405, {"Allow": "POST"})(scope, receive, send)
            return
        replayed = await refuse_discover(receive, send)
        if replayed is None:
            return
        # A call that waits for an Agent is not a slow request (main.py).
        scope.setdefault("state", {})["long_poll"] = True
        scope["desk"] = channel_manager.desk(token["connection_id"], person=token["user_id"])
        await app(scope, replayed, send)


endpoints = ChannelEndpoints()


def mount(app: FastAPI) -> None:
    """After `router`, whose two pages are under the same prefix."""
    app.mount("/channels", endpoints)


# ------------------------------------------------------------------------ pages

router = APIRouter(tags=["channels"])

_PAGE = Template((Path(__file__).parent / "drop.html").read_text())
_EXPIRED = "This link has been used or has run out. Ask in the app for a new one."


def _page(state: str, *, token: str = "", code: int = 200, words: str = "") -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    return HTMLResponse(
        _PAGE.substitute(
            nonce=nonce,
            state=state,
            # Both are ours: a token is URL-safe characters, checked before
            # this is reached, and the words are constants.
            token=token,
            words=words,
            most_files=MAX_ATTACHMENTS_PER_MESSAGE,
            most_each=MAX_FILE_BYTES,
            most_together=MAX_DROP_BYTES,
        ),
        code,
        {
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": (
                f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
                "img-src blob:; connect-src 'self'; form-action 'none'; base-uri 'none'; "
                "frame-ancestors 'none'"
            ),
        },
    )


async def _waiting(token: str) -> dict[str, Any] | None:
    """The message this link adds files to, while it can."""
    drop = await channel_manager._db.get_channel_drop(token_digest(token)) if token else None
    if drop is None or drop["used_at"] is not None or drop["expires_at"] <= now():
        return None
    return drop


@router.get(DROP_PATH, response_class=HTMLResponse)
async def drop_page(token: str = "") -> HTMLResponse:
    if await _waiting(token) is None:
        return _page("over", code=410, words=_EXPIRED)
    return _page("open", token=token)


@router.post(DROP_PATH)
async def drop_files(request: Request, token: str = "") -> dict[str, str]:
    """The person's files. They go with the message and the link is spent."""
    drop = await _waiting(token)
    if drop is None:
        raise HTTPException(status.HTTP_410_GONE, _EXPIRED)
    if int(request.headers.get("content-length") or 0) > MAX_DROP_BYTES + 64 * 1024:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE, "Together these are over 90 MB. Send fewer."
        )
    form = await request.form(max_files=MAX_ATTACHMENTS_PER_MESSAGE, max_fields=1)
    uploads = [u for u in form.getlist("files") if not isinstance(u, str)]
    if not uploads:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose at least one file.")
    for u in uploads:
        if not u.size:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{u.filename} is empty.")
        if u.size > MAX_FILE_BYTES:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"{u.filename} is over 25 MB.")
    if not await channel_manager._db.claim_channel_drop(drop["token_hash"], now()):
        raise HTTPException(status.HTTP_410_GONE, _EXPIRED)
    message = drop["message"]
    documents = message.pop("documents")
    try:
        receipt = await channel_manager.receive(
            drop["connection_id"],
            Inbound(
                **message,
                thread_key=drop["thread_key"],
                files=(
                    *(_document(d) for d in documents),
                    *(InboundFile(u.filename or "file", u.read, u.content_type, u.size) for u in uploads),
                ),
            ),
        )
    except TryAgain as e:
        await channel_manager._db.release_channel_drop(drop["token_hash"])
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e)) from None
    if receipt.state != "accepted":
        # The words are in the app, where the person asked.
        raise HTTPException(
            status.HTTP_409_CONFLICT, "The Agent could not take this. Go back to the app to see why."
        )
    return {"state": "sent"}


def _document(d: dict[str, str]) -> InboundFile:
    data = d["text"].encode()

    async def fetch() -> bytes:
        return data

    return InboundFile(d["name"], fetch, "text/plain", len(data))


@router.get(FILE_PATH)
@router.head(FILE_PATH)
async def open_file(request: Request, token: str = "") -> Response:
    """A file an Agent sent, by the link that came with it. Good for a day, and
    only while the connection it was given to stands."""
    grant = file_grant(token)
    db = channel_manager._db
    connection = (
        await db.get_channel_connection(grant.connection_id, user_id=UNSCOPED)  # unscoped: the signed link names the connection, and that its account
        if grant
        else None
    )
    row = None
    if grant and connection and await account_active(connection["user_id"]):
        row = await db.get_artifact(grant.artifact_id, user_id=connection["user_id"])
    path = await locate(row) if row else None
    if row is None or path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This link has run out, or its file is gone.")
    # By what its name says, as in Octopus: nothing an Agent wrote runs here.
    name = file_name(row)
    mime = mime_for(name, kind_of(name))
    return await runtime_file_response(
        request,
        row["user_id"],
        path,
        media_type=mime,
        filename=name,
        disposition=disposition_for(mime, download=False),
        headers={"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"},
    )
