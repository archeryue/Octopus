"""Signing an outside app in to an account, which makes its Channel
(docs/plans/channels.md §5).

Octopus is the OAuth 2.1 authorization server here, for its own accounts: the
app registers itself, sends the person's browser to `/oauth/authorize`, the
person allows it on a page of Octopus's own behind the ordinary sign-in, and
the app is given tokens that open one address, the Channel kind's. What is
checked about a request is the `mcp` SDK's handlers; what is kept, and the
token endpoint, are here, because the SDK's compares secrets in the clear.

A request being decided and a code being exchanged live for minutes and only in
this process: a restart in between means starting again from the app. Clients
and tokens are rows, and only their digests.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import html
import json
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, Response
from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.provider import (
    AuthorizationParams,
    AuthorizeError,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import BaseModel

from .channels import registry
from .channels.core import ChannelError, channel_manager
from .deps import CurrentUser, account_active, accounts_exist
from .public_url import public_origin
from .users import new_token, token_digest

if TYPE_CHECKING:
    from .database import Database

logger = logging.getLogger(__name__)

# The one thing an app may be allowed: to ask the Channel's Agents.
SCOPE = "agents"

REQUEST_SECONDS = 15 * 60
CODE_SECONDS = 120
ACCESS_SECONDS = 3600
# From its last use.
REFRESH_DAYS = 90
# A rotated refresh token still works this long: the answer that carried the
# new one may never have arrived.
ROTATION_GRACE_SECONDS = 60

# Registration is open to anybody, so it costs something to repeat and cannot
# fill the disk.
REGISTRATIONS_PER_HOUR = 20
UNAPPROVED_KEPT = 1000
UNAPPROVED_DAYS = 7
METADATA_BYTES = 8192


def resources(origin: str) -> dict[str, str]:
    """The addresses a token can open at `origin` (public_url.py), each with the
    kind of Channel it is."""
    return {
        f"{origin}/channels/{a.kind.kind}": a.kind.kind
        for a in registry.adapters()
        if a.kind.sign_in == "oauth"
    }


def protected_resource_url(kind: str, origin: str) -> str:
    return f"{origin}/.well-known/oauth-protected-resource/channels/{kind}"


class _Client(OAuthClientInformationFull):
    def validate_scope(self, requested_scope: str | None) -> list[str]:
        """There is one scope, whatever an app writes there."""
        return [SCOPE]


@dataclass
class _Asking:
    """An app waiting for a person to say yes."""

    client: _Client
    params: AuthorizationParams
    resource: str
    origin: str
    until: float


@dataclass
class _Code:
    asking: _Asking
    user_id: str
    agents: list[str]
    until: float
    # Once exchanged: the Channel it opened. A code presented twice was
    # stolen by somebody, so what it gave is taken back.
    spent: str | None = None


class _OAuthError(Exception):
    def __init__(self, error: str, description: str, *, status_code: int = 400) -> None:
        super().__init__(description)
        self.error, self.description, self.status_code = error, description, status_code


class OAuthServer:
    def __init__(self) -> None:
        self.db: Database | None = None
        self._asking: dict[str, _Asking] = {}
        self._codes: dict[str, _Code] = {}
        self._registrations: dict[str, list[float]] = {}

    def bind(self, db: Database) -> None:
        self.db = db

    @property
    def _db(self) -> Database:
        assert self.db is not None, "OAuthServer is not bound"
        return self.db

    # ------------------------------------------------ what the SDK asks of us

    async def get_client(self, client_id: str) -> _Client | None:
        row = await self._db.get_oauth_client(client_id)
        return _Client.model_validate(row["metadata"]) if row else None

    async def register_client(self, client: OAuthClientInformationFull) -> None:
        for uri in client.redirect_uris or []:
            local = uri.scheme == "http" and uri.host in ("localhost", "127.0.0.1", "[::1]")
            if uri.scheme != "https" and not local:
                raise RegistrationError(
                    "invalid_redirect_uri", "A redirect URI is https, or http on localhost."
                )
            if uri.fragment:
                raise RegistrationError("invalid_redirect_uri", "A redirect URI has no fragment.")
        if client.token_endpoint_auth_method == "private_key_jwt":
            raise RegistrationError(
                "invalid_client_metadata",
                "token_endpoint_auth_method is none, client_secret_post or client_secret_basic.",
            )
        metadata = client.model_dump(mode="json", exclude_none=True)
        secret = metadata.pop("client_secret", None)
        await self._db.create_oauth_client(
            client_id=client.client_id or "",
            metadata=metadata,
            secret_hash=token_digest(secret) if secret else None,
            now=_now(),
        )
        await self._db.drop_oldest_unapproved_clients(UNAPPROVED_KEPT)

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams, origin: str
    ) -> str:
        """Keep the request and send the browser to the page that asks."""
        assert isinstance(client, _Client)
        resource = self._resource(params.resource, origin)
        if resource is None:
            raise AuthorizeError(
                "invalid_request", f"This server does not protect {params.resource!r}."
            )
        now = time.monotonic()
        self._asking = {k: a for k, a in self._asking.items() if a.until > now}
        rid = secrets.token_urlsafe(16)
        self._asking[rid] = _Asking(client, params, resource, origin, now + REQUEST_SECONDS)
        return f"{origin}/?allow={rid}"

    @staticmethod
    def _resource(asked: str | None, origin: str) -> str | None:
        known = resources(origin)
        if asked is None:
            return next(iter(known)) if len(known) == 1 else None
        return next((r for r in known if r == asked.rstrip("/")), None)

    # ------------------------------------------------------------ registering

    def registration_allowed(self, address: str) -> bool:
        now = time.monotonic()
        for who, times in list(self._registrations.items()):
            recent = [t for t in times if now - t < 3600]
            if recent:
                self._registrations[who] = recent
            else:
                del self._registrations[who]
        seen = self._registrations.setdefault(address, [])
        if len(seen) >= REGISTRATIONS_PER_HOUR:
            return False
        seen.append(now)
        return True

    # ------------------------------------------------------- the person's page

    def asking(self, rid: str) -> _Asking:
        found = self._asking.get(rid)
        if found is None or found.until <= time.monotonic():
            self._asking.pop(rid, None)
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "This request has expired. Start again from the app.",
            )
        return found

    async def allow(self, rid: str, agents: list[str], user_id: str) -> str:
        asking = self.asking(rid)
        try:
            agents = await channel_manager.checked_agents(agents, user_id)
        except ChannelError as e:
            raise HTTPException(e.status_code, str(e)) from None
        del self._asking[rid]
        now = time.monotonic()
        # A spent code is kept a while, to know it if it comes again.
        self._codes = {k: c for k, c in self._codes.items() if c.until + REQUEST_SECONDS > now}
        code = new_token()
        self._codes[token_digest(code)] = _Code(asking, user_id, agents, now + CODE_SECONDS)
        return construct_redirect_uri(
            str(asking.params.redirect_uri), code=code, state=asking.params.state
        )

    def deny(self, rid: str) -> str:
        asking = self.asking(rid)
        del self._asking[rid]
        return construct_redirect_uri(
            str(asking.params.redirect_uri),
            error="access_denied",
            error_description="The person did not allow it.",
            state=asking.params.state,
        )

    # ----------------------------------------------------------------- tokens

    async def authenticated(self, request: Request, form: Any) -> tuple[dict[str, Any], _Client]:
        """The app calling, by the secret it was given, if it was given one."""
        wrong = _OAuthError("invalid_client", "Unknown client or wrong secret.", status_code=401)
        client_id, secret = str(form.get("client_id") or ""), str(form.get("client_secret") or "")
        scheme, _, basic = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "basic":
            try:
                name, _, secret = base64.b64decode(basic, validate=True).decode().partition(":")
            except (binascii.Error, UnicodeDecodeError):
                raise wrong from None
            name, secret = unquote(name), unquote(secret)
            if client_id and client_id != name:
                raise wrong
            client_id = name
        row = await self._db.get_oauth_client(client_id) if client_id else None
        if row is None:
            raise wrong
        if row["secret_hash"] and not hmac.compare_digest(row["secret_hash"], token_digest(secret)):
            raise wrong
        return row, _Client.model_validate(row["metadata"])

    async def token(self, request: Request) -> dict[str, Any]:
        form = await request.form()
        row, client = await self.authenticated(request, form)
        asked = form.get("resource")
        resource = self._resource(str(asked), public_origin(request)) if asked else None
        if asked and resource is None:
            raise _OAuthError("invalid_target", "This server does not protect that resource.")
        match form.get("grant_type"):
            case "authorization_code":
                return await self._exchange_code(row, client, form, resource)
            case "refresh_token":
                return await self._refresh(row, form, resource)
        raise _OAuthError("unsupported_grant_type", "authorization_code or refresh_token.")

    async def _exchange_code(
        self, row: dict[str, Any], client: _Client, form: Any, resource: str | None
    ) -> dict[str, Any]:
        bad = _OAuthError("invalid_grant", "That code is not valid. Sign in again.")
        code = self._codes.get(token_digest(str(form.get("code") or "")))
        if code is None or code.asking.client.client_id != client.client_id:
            raise bad
        if code.spent is not None:
            await self._db.end_channel_sign_in(code.spent, row["id"])
            raise bad
        # Spent by this attempt, whatever is wrong with it.
        code.spent = ""
        params = code.asking.params
        given = str(form.get("redirect_uri") or "")
        if given != str(params.redirect_uri) and (given or params.redirect_uri_provided_explicitly):
            raise bad
        verifier = str(form.get("code_verifier") or "")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        if not hmac.compare_digest(challenge.rstrip(b"="), params.code_challenge.encode()):
            raise bad
        if code.until <= time.monotonic() or resource not in (None, code.asking.resource):
            raise bad
        if not await account_active(code.user_id):
            raise bad
        kind = resources(code.asking.origin).get(code.asking.resource)
        if kind is None:
            raise bad
        try:
            channel = await channel_manager.signed_in(
                kind, app=app_name(client), host=returns_to(client, params.redirect_uri),
                client_id=row["id"], agents=code.agents, origin=code.asking.origin,
                user_id=code.user_id,
            )
        except ChannelError:
            raise bad from None  # an Agent chosen was archived a moment ago
        code.spent = channel["id"]
        await self._db.approve_oauth_client(row["id"], _now())
        tokens = await self._issue(row["id"], channel["id"], code.user_id, code.asking.resource)
        await channel_manager.changed(code.user_id)
        return tokens

    async def _refresh(
        self, row: dict[str, Any], form: Any, resource: str | None
    ) -> dict[str, Any]:
        bad = _OAuthError("invalid_grant", "That refresh token is not valid. Sign in again.")
        presented = token_digest(str(form.get("refresh_token") or ""))
        token = await self._db.get_oauth_token(presented, "refresh")
        if token is None or token["client_id"] != row["id"] or token["expires_at"] <= _now():
            raise bad
        if resource not in (None, token["resource"]) or not await account_active(token["user_id"]):
            raise bad
        about = (row["id"], token["channel_id"], token["user_id"], token["resource"])
        if row["secret_hash"]:
            # Only this client can use it, so it stays (Google asks for that).
            await self._db.extend_oauth_token(presented, _now(timedelta(days=REFRESH_DAYS)))
            return await self._issue(*about, refresh=str(form.get("refresh_token")))
        if token["replaced_at"] and token["replaced_at"] < _now(
            -timedelta(seconds=ROTATION_GRACE_SECONDS)
        ):
            # Two holders of one token: end it for both.
            await self._db.end_channel_sign_in(token["channel_id"], row["id"])
            raise bad
        await self._db.replace_oauth_token(presented, _now())
        return await self._issue(*about)

    async def _issue(
        self, client_id: str, channel_id: str, user_id: str, resource: str,
        *, refresh: str | None = None,
    ) -> dict[str, Any]:
        access = new_token()
        about = {
            "client_id": client_id, "channel_id": channel_id, "user_id": user_id,
            "resource": resource, "created_at": _now(),
        }
        await self._db.store_oauth_token(
            token_hash=token_digest(access), kind="access",
            expires_at=_now(timedelta(seconds=ACCESS_SECONDS)), **about,
        )
        if refresh is None:
            refresh = new_token()
            await self._db.store_oauth_token(
                token_hash=token_digest(refresh), kind="refresh",
                expires_at=_now(timedelta(days=REFRESH_DAYS)), **about,
            )
        return {
            "access_token": access, "token_type": "Bearer", "expires_in": ACCESS_SECONDS,
            "refresh_token": refresh, "scope": SCOPE,
        }

    async def signed_in(self, bearer: str, kind: str, origin: str) -> dict[str, Any] | None:
        """The access token this is, if it opens `kind`'s address at `origin`: whose, and on
        which Channel. None for every reason it is no good."""
        token = await self._db.get_oauth_token(token_digest(bearer), "access") if bearer else None
        if token is None or token["expires_at"] <= _now():
            return None
        if resources(origin).get(token["resource"]) != kind or not await account_active(token["user_id"]):
            return None
        return token

    async def revoke(self, request: Request) -> None:
        """RFC 7009: either token of a sign-in ends all of it, and a token we
        do not know is already ended."""
        form = await request.form()
        row, _ = await self.authenticated(request, form)
        digest = token_digest(str(form.get("token") or ""))
        for kind in ("refresh", "access"):
            token = await self._db.get_oauth_token(digest, kind)
            if token is not None and token["client_id"] == row["id"]:
                await self._db.end_channel_sign_in(token["channel_id"], row["id"])
                await channel_manager.changed(token["user_id"])


def _now(plus: timedelta = timedelta()) -> str:
    return (datetime.now(UTC) + plus).isoformat()


def app_name(client: OAuthClientInformationFull) -> str:
    """What the app calls itself. It says so itself, so the page shows where
    the answer goes beside it."""
    return " ".join((client.client_name or "").split())[:60] or returns_to(client)


def returns_to(client: OAuthClientInformationFull, uri: Any = None) -> str:
    if uri is None and client.redirect_uris:
        uri = client.redirect_uris[0]
    return urlsplit(str(uri or "")).hostname or "an app"


oauth_server = OAuthServer()


# ----------------------------------------------------------------------- routes

NO_STORE = {"Cache-Control": "no-store"}


async def _has_accounts() -> None:
    """A Channel of an app's belongs to an account, so before the first one there is
    nothing here to sign in to."""
    if not await accounts_exist():
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "This Octopus has no accounts yet, so nothing can sign in."
        )


router = APIRouter(tags=["oauth"], dependencies=[Depends(_has_accounts)])


@router.get("/.well-known/oauth-authorization-server")
async def server_metadata(request: Request) -> dict[str, Any]:
    base = public_origin(request)
    methods = ["none", "client_secret_post", "client_secret_basic"]
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "scopes_supported": [SCOPE],
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": methods,
        "revocation_endpoint_auth_methods_supported": methods,
        "code_challenge_methods_supported": ["S256"],
    }


@router.get("/.well-known/oauth-protected-resource/channels/{kind}")
async def resource_metadata(request: Request, kind: str) -> dict[str, Any]:
    origin = public_origin(request)
    found = next((url for url, k in resources(origin).items() if k == kind), None)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    return {
        "resource": found,
        "resource_name": "Octopus Agents",
        "authorization_servers": [origin],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
    }


@router.post("/oauth/register")
async def register(request: Request) -> Response:
    if len(await request.body()) > METADATA_BYTES:
        return JSONResponse(
            {"error": "invalid_client_metadata", "error_description": "Too long."}, 400, NO_STORE
        )
    if not oauth_server.registration_allowed(request.client.host if request.client else "?"):
        return JSONResponse(
            {"error": "temporarily_unavailable", "error_description": "Too many registrations."},
            429,
            {**NO_STORE, "Retry-After": "3600"},
        )
    handler = RegistrationHandler(
        oauth_server,
        ClientRegistrationOptions(enabled=True, default_scopes=[SCOPE]),
    )
    return await handler.handle(request)


class _At:
    """The two things the SDK's handler asks of a server, at one address."""

    def __init__(self, origin: str) -> None:
        self.origin = origin

    async def get_client(self, client_id: str) -> _Client | None:
        return await oauth_server.get_client(client_id)

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        return await oauth_server.authorize(client, params, self.origin)


@router.get("/oauth/authorize")
async def authorize(request: Request) -> Response:
    answer = await AuthorizationHandler(_At(public_origin(request))).handle(request)  # type: ignore[arg-type]
    if answer.status_code != 400:
        return answer
    # Nowhere safe to send the browser back to, so a person is reading this.
    why = json.loads(bytes(answer.body)).get("error_description") or "The request was not valid."
    return HTMLResponse(
        "<!doctype html><meta name=viewport content='width=device-width'>"
        "<title>Octopus</title><body style='font:16px/1.5 system-ui;max-width:32em;margin:15vh auto;"
        "padding:0 1.5em'><h1 style='font-size:1.3em'>This app could not be signed in</h1>"
        f"<p>{html.escape(why)}</p><p>Remove the connection in the app and add it again.</p>",
        400,
        NO_STORE,
    )


def _failed(e: _OAuthError) -> JSONResponse:
    headers = dict(NO_STORE)
    if e.status_code == 401:
        headers["WWW-Authenticate"] = 'Basic realm="octopus"'
    return JSONResponse(
        {"error": e.error, "error_description": e.description}, e.status_code, headers
    )


@router.post("/oauth/token")
async def token(request: Request) -> Response:
    try:
        return JSONResponse(await oauth_server.token(request), 200, NO_STORE)
    except _OAuthError as e:
        return _failed(e)


@router.post("/oauth/revoke")
async def revoke(request: Request) -> Response:
    try:
        await oauth_server.revoke(request)
    except _OAuthError as e:
        return _failed(e)
    return Response(status_code=200, headers=NO_STORE)


# --- the page that asks (web/src/components/AllowPage.tsx)


class AllowRequest(BaseModel):
    agents: list[str]


class SignInRequest(BaseModel):
    """An app asking to be let in."""

    app: str
    # Where the answer is sent, which the app cannot make up.
    returns_to: str
    kind: str
    display: str
    # The Channel it has already, by the name its person gave it, and the
    # Agents that reaches: signing in again opens the same one.
    channel: str | None
    agents: list[str]


class SignInDecided(BaseModel):
    # Where the browser goes now.
    redirect: str


@router.get("/api/oauth/requests/{request_id}", response_model=SignInRequest)
async def sign_in_request(request_id: str, user: CurrentUser) -> SignInRequest:
    asking = oauth_server.asking(request_id)
    kind = resources(asking.origin)[asking.resource]
    app, host = app_name(asking.client), returns_to(asking.client, asking.params.redirect_uri)
    had = await channel_manager.channel_of_app(
        kind, app=app, host=host, client_id=asking.client.client_id or "", user_id=user["id"]
    )
    return SignInRequest(
        app=app,
        returns_to=host,
        kind=kind,
        display=registry.adapter_for(kind).kind.display,
        channel=had["name"] if had else None,
        agents=had["agents"] if had else [],
    )


@router.post("/api/oauth/requests/{request_id}/allow", response_model=SignInDecided)
async def allow_sign_in(request_id: str, req: AllowRequest, user: CurrentUser) -> SignInDecided:
    return SignInDecided(
        redirect=await oauth_server.allow(request_id, req.agents, user["id"])
    )


@router.post("/api/oauth/requests/{request_id}/deny", response_model=SignInDecided)
async def deny_sign_in(request_id: str, _user: CurrentUser) -> SignInDecided:
    return SignInDecided(redirect=oauth_server.deny(request_id))
