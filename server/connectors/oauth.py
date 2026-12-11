"""OAuth plumbing for connectors (connectors.md §5.2, §5.5.5).

Distinct from `server/oauth_providers.py` + `server/oauth_login.py`, which are
Anthropic-flavored (they `mint_api_key` and use a code-paste callback). Connector
providers (Google, GitHub, …) use the standard redirect-URI authorization-code
flow and return an `OAuthTokenSet` directly — no API-key minting.

This module holds the provider protocol, small PKCE/state helpers, and the
in-memory pending-login manager (CSRF state + TTL). Token persistence and the
code↔token exchange are orchestrated by the router, which has the DB + registry.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol

from ..oauth_providers import OAuthTokenSet

# --- PKCE / state helpers (RFC 7636) --------------------------------------


def _b64url(raw: bytes) -> str:
    """Base64-url-encode without padding."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def gen_verifier() -> str:
    return _b64url(secrets.token_bytes(32))


def gen_state() -> str:
    return _b64url(secrets.token_bytes(24))


def challenge_from(verifier: str) -> str:
    return _b64url(hashlib.sha256(verifier.encode("ascii")).digest())


# --- provider protocol -----------------------------------------------------


class ConnectorOAuthProvider(Protocol):
    """Per-kind OAuth config. Stateless; one instance per connector kind."""

    kind: str
    authorize_url: str
    token_url: str
    default_scopes: list[str]
    pkce: bool

    def build_authorize_url(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str | None,
        state: str,
    ) -> str:
        """The URL the user opens to consent. Client id is resolved by the
        caller (DB-stored config or env) and passed in."""
        ...

    async def exchange_code(
        self,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        code_verifier: str | None,
        state: str,
    ) -> OAuthTokenSet:
        """POST the authorization code to the token endpoint."""
        ...

    async def refresh(
        self, *, client_id: str, client_secret: str, refresh_token: str
    ) -> OAuthTokenSet:
        """Mint a fresh access token from a refresh token."""
        ...

    # Optional: `async def revoke(*, client_id, client_secret, token_set)` —
    # withdraw the grant at the provider when the user disconnects
    # (multi-tenancy-gaps.md C6). Raises ConnectorRevokeError on failure. A
    # provider without one has no revocation endpoint we can call.


# --- refresh failures ------------------------------------------------------

# OAuth error codes (RFC 6749 §5.2) that mean the grant itself is gone — the
# user revoked access, or the client was reconfigured. Only these need the
# user to reconnect; anything else is the provider or the network having a bad
# moment (multi-tenancy-gaps.md C7).
REVOKED_CODES = frozenset({"invalid_grant", "invalid_client", "unauthorized_client"})


class ConnectorRefreshError(Exception):
    """A refresh that failed, and whether the failure means the grant is gone
    (`revoked`) or the attempt merely did not work this time."""

    def __init__(self, message: str, *, code: str, revoked: bool) -> None:
        super().__init__(message)
        self.code = code
        self.revoked = revoked


async def post_refresh(
    token_url: str, data: dict[str, str], *, timeout: float, headers: dict[str, str] | None = None
) -> dict:
    """POST a refresh grant and return the token response, or raise
    ConnectorRefreshError classified as revoked or transient.

    One implementation for every provider: each used to raise a bare
    RuntimeError for any non-200, and the caller then marked the installation
    for reconnect whatever had happened — a Google 503 or a timeout looked
    exactly like `invalid_grant`.
    """
    import httpx

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(token_url, data=data, headers=headers)
    except httpx.HTTPError as e:
        raise ConnectorRefreshError(f"refresh request failed: {e}", code="network_error", revoked=False) from e
    return refresh_body(resp.status_code, resp.content)


def refresh_body(status: int, content: bytes) -> dict:
    """A token endpoint's answer to a refresh: its body, or ConnectorRefreshError
    saying whether the grant is gone."""
    try:
        body = json.loads(content) if content else {}
    except ValueError:
        body = {}
    if status == 200 and isinstance(body, dict) and body.get("access_token"):
        return body
    error = body.get("error") if isinstance(body, dict) else None
    code = error if isinstance(error, str) and error else f"http_{status}"
    # A 4xx naming a revocation code is the grant being gone. 429 and 5xx are
    # the provider, and so is a 4xx that names nothing we recognise. (GitHub
    # names its errors in a 200.)
    raise ConnectorRefreshError(f"refresh failed: {code}", code=code, revoked=code in REVOKED_CODES)


class ConnectorRevokeError(Exception):
    """Revoking a grant at the provider failed; the local installation is
    removed regardless and the caller reports `revoked: false`."""


async def post_revoke(url: str, *, token: str, timeout: float, auth: tuple[str, str] | None = None) -> None:
    """RFC 7009 token revocation: POST `token`, any 2xx is success."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, data={"token": token}, auth=auth)
    except httpx.HTTPError as e:
        raise ConnectorRevokeError(f"revoke request failed: {e}") from e
    if not 200 <= resp.status_code < 300:
        raise ConnectorRevokeError(f"revoke answered HTTP {resp.status_code}")


# --- pending-login manager (CSRF state + TTL) ------------------------------


class ConnectorLoginState(str, Enum):
    pending = "pending"
    success = "success"
    error = "error"
    cancelled = "cancelled"


@dataclass
class PendingLogin:
    login_id: str
    kind: str
    redirect_uri: str
    authorize_url: str
    state: str = ""  # raw CSRF state (the random half of the composite)
    verifier: str | None = None
    requested_label: str | None = None
    # Who asked (multi-tenancy.md §5). The provider's redirect carries no bearer
    # of ours, so the account is remembered here, by the authenticated `start`
    # call, and read back when the callback persists the installation.
    user_id: str | None = None
    # A custom Connector's server, when this is its sign-in (remote_connectors.py).
    remote: Any = None
    # SHA-256 of the random value set as the starting browser's bind cookie
    # (multi-tenancy-gaps.md C3). The callback must present the cookie.
    bind_hash: str = ""
    status: ConnectorLoginState = ConnectorLoginState.pending
    installation_id: str | None = None
    message: str | None = None
    created_at: float = field(default=0.0, repr=False)


_LOGIN_TTL_SECONDS = 15 * 60


class ConnectorLoginError(Exception):
    """Bad login_id or CSRF-state mismatch on the OAuth callback."""


class ConnectorLoginManager:
    """In-memory registry of in-flight OAuth installs, keyed by login_id.

    The `state` carried through the provider is `"{login_id}:{raw_state}"`, so
    the callback can find the pending login *and* verify the random half hasn't
    been tampered with (CSRF). Entries self-expire after _LOGIN_TTL_SECONDS.
    """

    def __init__(self) -> None:
        self._pending: dict[str, PendingLogin] = {}

    @staticmethod
    def _now() -> float:
        return time.monotonic()

    def start(
        self,
        *,
        provider: ConnectorOAuthProvider,
        client_id: str,
        redirect_uri: str,
        requested_label: str | None = None,
        user_id: str | None,
        bind_secret: str = "",
        remote: Any = None,
    ) -> PendingLogin:
        """`bind_secret` is the value the route sets as the starting browser's
        bind cookie; only its hash is kept."""
        self._gc()
        login_id = _b64url(secrets.token_bytes(9))  # 12 url-safe chars
        raw_state = gen_state()
        verifier = gen_verifier() if provider.pkce else None
        challenge = challenge_from(verifier) if verifier else None
        authorize_url = provider.build_authorize_url(
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=challenge,
            state=f"{login_id}:{raw_state}",
        )
        pl = PendingLogin(
            login_id=login_id,
            kind=provider.kind,
            redirect_uri=redirect_uri,
            authorize_url=authorize_url,
            state=raw_state,
            verifier=verifier,
            requested_label=requested_label,
            user_id=user_id,
            remote=remote,
            created_at=self._now(),
            bind_hash=hashlib.sha256(bind_secret.encode()).hexdigest() if bind_secret else "",
        )
        self._pending[login_id] = pl
        return pl

    def get(self, login_id: str) -> PendingLogin | None:
        return self._pending.get(login_id)

    def resolve_callback(self, composite_state: str, bind_secret: str | None = None) -> PendingLogin:
        """Validate the callback's `state` and the browser's bind cookie, and
        return its pending login.

        `state` alone proves the redirect belongs to *a* login, not that the
        person consenting is the one who started it: anyone could start a login
        in their own account and send the consent URL to someone else, whose
        mailbox would then be installed into the sender's account (C3). The
        bind cookie is set on the browser that called `start`, so the callback
        must arrive in that same browser.

        Raises ConnectorLoginError on unknown login_id, CSRF mismatch or a
        missing or foreign bind cookie.
        """
        login_id, _, raw_state = (composite_state or "").partition(":")
        pl = self._pending.get(login_id)
        if pl is None:
            raise ConnectorLoginError("unknown or expired login")
        if not raw_state or not secrets.compare_digest(raw_state, pl.state):
            raise ConnectorLoginError("state mismatch (possible CSRF)")
        if pl.bind_hash and not secrets.compare_digest(
            pl.bind_hash, hashlib.sha256((bind_secret or "").encode()).hexdigest()
        ):
            raise ConnectorLoginError(
                "this sign-in was started in a different browser — start it "
                "again from Octopus in this one"
            )
        return pl

    def mark_success(self, login_id: str, installation_id: str) -> None:
        pl = self._pending.get(login_id)
        if pl is not None:
            pl.status = ConnectorLoginState.success
            pl.installation_id = installation_id

    def mark_error(self, login_id: str, message: str) -> None:
        pl = self._pending.get(login_id)
        if pl is not None:
            pl.status = ConnectorLoginState.error
            pl.message = message

    def cancel(self, login_id: str) -> bool:
        pl = self._pending.get(login_id)
        if pl is None:
            return False
        pl.status = ConnectorLoginState.cancelled
        return True

    def _gc(self) -> None:
        now = self._now()
        stale = [
            lid
            for lid, pl in self._pending.items()
            if now - pl.created_at > _LOGIN_TTL_SECONDS
        ]
        for lid in stale:
            self._pending.pop(lid, None)
