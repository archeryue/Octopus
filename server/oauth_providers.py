"""OAuth provider registry — pluggable backends for the login flow.

Each provider knows how to:
  - build an authorize URL (with PKCE challenge + state)
  - exchange the user-pasted code for an `OAuthTokenSet`
    (access + refresh + expires_at)
  - optionally mint a long-lived API key from that access token
  - refresh an expired access token using its refresh token

The `OAuthLoginManager` (in `oauth_login.py`) is provider-agnostic — it
just calls `PROVIDERS[name].build_authorize_url(...)`,
`.exchange_code(...)`, `.mint_api_key(...)`, `.refresh_access_token(...)`.
Adding GitHub / Lark / Codex later is a new class in this module + a
`PROVIDERS[...] = ...` entry.

For Claude Code the token set is the credential (`mints_api_key` False):
a year-long token, as `claude setup-token` makes it (durable-sign-ins.md
§2). A provider that mints an API key raises `ScopeMissingError` when the
token lacks the scope for it, and the login manager keeps the token set.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlencode

import httpx

from .oauth_errors import ScopeMissingError


@dataclass
class OAuthTokenSet:
    """The product of an OAuth code exchange or refresh.

    All Anthropic OAuth flows return access + refresh + expires_in. We
    store `expires_at_epoch` (absolute) rather than a relative duration
    so refresh logic doesn't need to remember when the call returned.

    `scopes` is the granted scope list (the server may grant fewer than
    requested — Pro/Max accounts drop `org:create_api_key`).
    """

    access_token: str
    refresh_token: str | None
    expires_at_epoch: float
    scopes: list[str] = field(default_factory=list)
    token_type: str = "Bearer"

    @property
    def long_lived(self) -> bool:
        """A token that is used until it expires rather than refreshed: no
        refresh token came with it (durable-sign-ins.md §2)."""
        return not self.refresh_token


class OAuthProvider(Protocol):
    """The contract every provider must satisfy.

    Stateless: providers hold only the constants for the upstream OAuth
    endpoints; per-login state (PKCE verifier, state token) lives on the
    `OAuthLoginManager`'s `LoginSession`.
    """

    name: str
    #: Whether a finished sign-in is traded for an API key (`mint_api_key`);
    #: otherwise the token set itself is the credential.
    mints_api_key: bool

    def build_authorize_url(self, *, code_challenge: str, state: str) -> str:
        """Build the URL the user opens in their browser to consent."""
        ...

    async def exchange_code(
        self, *, code: str, code_verifier: str, state: str
    ) -> OAuthTokenSet:
        """POST the auth code to the token endpoint. Returns the full token set."""
        ...

    async def mint_api_key(self, access_token: str) -> str:
        """Trade the access_token for a long-lived API key the agent can use.

        Raises `ScopeMissingError` when the token lacks `org:create_api_key`
        (the user is a Pro/Max subscriber without a Console org). The login
        manager treats that as the signal to keep the OAuthTokenSet itself.
        """
        ...

    async def refresh_access_token(self, refresh_token: str) -> OAuthTokenSet:
        """Mint a fresh access_token from a refresh_token."""
        ...


class ClaudeCodeProvider:
    """Claude.ai OAuth, asking for the token `claude setup-token` makes
    (durable-sign-ins.md §2).

    Constants taken from the bundled `claude` CLI. A Claude subscription
    signs in on claude.ai, the person pastes the code back, and the code is
    exchanged for a token **valid for a year with no refresh token**: scope
    `user:inference` only and `expires_in = 31536000`, exactly what the CLI's
    `setup-token` sends (confirmed against Anthropic's server 2026-12-21:
    "valid for 1 year"). It is used as `CLAUDE_CODE_OAUTH_TOKEN` until it
    expires.

    It used to ask for an interactive login's token instead: short-lived,
    kept alive with a refresh token that rotates on every use and has an
    absolute end of its own. That chain died for mechanical reasons — the
    end reached, a sign-in elsewhere revoking it, two turns refreshing it at
    once — and each death asked its person to sign in again. A credential
    stored that way still refreshes (`refresh_access_token`) until it is
    re-authorized.
    """

    name = "claude-code"
    mints_api_key = False

    #: A year, what `claude setup-token` asks for.
    LONG_LIVED_SECONDS = 31536000

    CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
    AUTHORIZE_URL = "https://claude.ai/oauth/authorize"
    TOKEN_URL = "https://console.anthropic.com/v1/oauth/token"
    API_KEY_URL = "https://api.anthropic.com/api/oauth/claude_cli/create_api_key"
    MANUAL_REDIRECT_URI = "https://console.anthropic.com/oauth/code/callback"
    # Inference only: what a long-lived token may be granted, and all a turn
    # needs. (Remote Control and Claude in Chrome want more; Octopus uses
    # neither.)
    SCOPES = ["user:inference"]

    TOKEN_EXCHANGE_TIMEOUT = 20.0
    API_KEY_TIMEOUT = 20.0
    REFRESH_TIMEOUT = 20.0

    # Scope required for `mint_api_key`. If the token endpoint's response
    # scope list omits this, we won't even bother calling the API-key
    # endpoint — we know it'll 403.
    _API_KEY_SCOPE = "org:create_api_key"

    def build_authorize_url(self, *, code_challenge: str, state: str) -> str:
        params = {
            "client_id": self.CLIENT_ID,
            "response_type": "code",
            "redirect_uri": self.MANUAL_REDIRECT_URI,
            "scope": " ".join(self.SCOPES),
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        return f"{self.AUTHORIZE_URL}?{urlencode(params)}"

    async def exchange_code(
        self, *, code: str, code_verifier: str, state: str
    ) -> OAuthTokenSet:
        payload = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.MANUAL_REDIRECT_URI,
            "client_id": self.CLIENT_ID,
            "code_verifier": code_verifier,
            "state": state,
            "expires_in": self.LONG_LIVED_SECONDS,
        }
        async with httpx.AsyncClient(timeout=self.TOKEN_EXCHANGE_TIMEOUT) as client:
            resp = await client.post(self.TOKEN_URL, json=payload)
        if resp.status_code != 200:
            raise RuntimeError(
                f"token endpoint returned {resp.status_code}: {resp.text[:300]}"
            )
        return self._parse_token_response(resp.json())

    async def mint_api_key(self, access_token: str) -> str:
        async with httpx.AsyncClient(timeout=self.API_KEY_TIMEOUT) as client:
            resp = await client.post(
                self.API_KEY_URL,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                },
                json={},
            )
        if resp.status_code == 403 and self._API_KEY_SCOPE in resp.text:
            # Surfaced as scope error so the caller can route the user into
            # the OAuth-token-storage path instead.
            raise ScopeMissingError(
                f"api-key endpoint returned 403 — token lacks "
                f"{self._API_KEY_SCOPE} scope: {resp.text[:300]}",
                missing_scope=self._API_KEY_SCOPE,
            )
        if resp.status_code not in (200, 201):
            raise RuntimeError(
                f"api-key endpoint returned {resp.status_code}: {resp.text[:300]}"
            )
        body = resp.json()
        # Be defensive about the exact field name in case Anthropic renames it.
        for key in ("raw_key", "api_key", "key", "value"):
            v = body.get(key)
            if isinstance(v, str) and v.startswith("sk-ant-"):
                return v
        raise RuntimeError(
            f"api-key response didn't include a sk-ant- key; keys={list(body.keys())}"
        )

    async def refresh_access_token(self, refresh_token: str) -> OAuthTokenSet:
        payload = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self.CLIENT_ID,
        }
        async with httpx.AsyncClient(timeout=self.REFRESH_TIMEOUT) as client:
            resp = await client.post(self.TOKEN_URL, json=payload)
        if resp.status_code != 200:
            raise RuntimeError(
                f"refresh endpoint returned {resp.status_code}: {resp.text[:300]}"
            )
        body = resp.json()
        # Some OAuth servers omit `refresh_token` on a refresh response when
        # the existing one stays valid. Keep the old one in that case.
        ts = self._parse_token_response(body)
        if ts.refresh_token is None:
            ts.refresh_token = refresh_token
        return ts

    def _parse_token_response(self, body: dict) -> OAuthTokenSet:
        access_token = body.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise RuntimeError(
                f"token response missing access_token; keys={list(body.keys())}"
            )
        expires_in = body.get("expires_in")
        # Default to a conservative 1 hour if the server omits expires_in
        # (refresh logic will then kick in earlier — safer than assuming
        # indefinite life).
        if not isinstance(expires_in, (int, float)) or expires_in <= 0:
            expires_in = 3600
        scope_raw = body.get("scope") or ""
        scopes = scope_raw.split() if isinstance(scope_raw, str) else []
        return OAuthTokenSet(
            access_token=access_token,
            refresh_token=body.get("refresh_token") or None,
            expires_at_epoch=time.time() + float(expires_in),
            scopes=scopes,
            token_type=body.get("token_type", "Bearer"),
        )


# Registry. Add new providers by registering them here.
PROVIDERS: dict[str, OAuthProvider] = {
    ClaudeCodeProvider.name: ClaudeCodeProvider(),
}


def get_provider(name: str) -> OAuthProvider:
    """Look up a provider by `name`. Raises KeyError if unregistered."""
    provider = PROVIDERS.get(name)
    if provider is None:
        raise KeyError(
            f"unknown OAuth provider: {name!r}. "
            f"Registered: {sorted(PROVIDERS.keys())}"
        )
    return provider
