"""Per-session identity for the HTTP-served MCP tool namespaces.

The stdio sidecars each received their identity as process environment at
spawn time. A single HTTP endpoint serving every session has no per-process
environment, so identity has to travel with the request instead.

It travels in the bearer, not in a custom header. Claude Code accepts
arbitrary per-server headers; Codex does not — its `--env` is documented
stdio-only and the sole per-server hook for an HTTP server names an env var
to read a bearer from. A header-based scheme would therefore work on one
backend and be impossible on the other, which is exactly the kind of
capability difference `server/harness/` exists to keep out of feature code.

The shape follows `applications.app_scope_token`: derived rather than stored,
so there is no new secret to persist, back up or leak, and rotating
`OCTOPUS_AUTH_TOKEN` rotates every scope with it (token-rotation.md).
"""

from __future__ import annotations

import hashlib
import hmac
import time
from contextvars import ContextVar
from dataclasses import dataclass

# Set per request by the ASGI middleware below and read by the tool bodies.
# A ContextVar rather than a parameter because the MCP SDK owns the call path
# between the HTTP request and the tool function, so there is nowhere to thread
# an argument through; and a ContextVar is task-local, so concurrent turns from
# different sessions cannot observe each other's scope.
_current: ContextVar[McpScope | None] = ContextVar("octopus_mcp_scope", default=None)


@dataclass(frozen=True)
class McpScope:
    """Who a tool call belongs to: always a session, plus a connector
    installation when the namespace is a connector's."""

    session_id: str
    installation_id: str | None = None
    # Whose call this is (multi-tenancy.md §7). Carried alongside the session
    # rather than looked up from it, so a tool body that needs an owner has one
    # without a round trip — and so the signature covers it, which is what
    # stops a bearer being edited into somebody else's.
    user_id: str | None = None
    # Wall-clock second after which the bearer proves nothing. Signed with the
    # rest, so it cannot be pushed back.
    expires_at: int = 0


def _sign(payload: str) -> str:
    """Signed with the **master key**, not the access token.

    It was the access token, from the era when that string was also the
    encryption key and the client credential. Now that a password can change
    and a bearer can be revoked, signing with either would invalidate every
    tool call in a turn that is currently running the moment somebody changed
    their password (multi-tenancy.md §7). The master key belongs to the
    server, changes only when an operator rotates it, and is exactly the right
    lifetime for this.
    """
    from .crypto import master_key

    return hmac.new(
        master_key().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _payload(scope: McpScope) -> str:
    return (
        f"mcp:{scope.session_id}:{scope.installation_id or ''}:{scope.user_id or ''}"
        f":{scope.expires_at}"
    )


def mint(
    session_id: str,
    installation_id: str | None = None,
    user_id: str | None = None,
) -> str:
    """The bearer for one session (and one connector installation, if any).

    The scope is carried in the clear alongside its signature so the server can
    tell *which* session is calling without a lookup table, while the signature
    is what makes the claim trustworthy. Nothing here is stored.

    It expires `settings.mcp_scope_ttl_seconds` from now: a bearer lives in a
    CLI's argv for the life of the process, and one captured from there must
    stop working on its own (multi-tenancy-gaps.md H5).
    """
    from .config import settings

    scope = McpScope(
        session_id, installation_id, user_id,
        expires_at=int(time.time()) + settings.mcp_scope_ttl_seconds,
    )
    return (
        f"{scope.session_id}.{scope.installation_id or ''}."
        f"{scope.user_id or ''}.{scope.expires_at}.{_sign(_payload(scope))}"
    )


def verify(bearer: str | None) -> McpScope | None:
    """The scope a bearer proves, or None if it proves nothing.

    Returns None rather than raising: an unverifiable bearer is an ordinary
    "not authorised" outcome on a public HTTP surface, not an exception.
    """
    if not bearer:
        return None
    parts = bearer.split(".")
    if len(parts) != 5:
        return None
    session_id, installation_id, user_id, expires, signature = parts
    if not session_id or not expires.isdigit():
        return None
    scope = McpScope(
        session_id, installation_id or None, user_id or None, expires_at=int(expires)
    )
    if not hmac.compare_digest(signature, _sign(_payload(scope))):
        return None
    if scope.expires_at <= time.time():
        return None
    return scope


def current_scope() -> McpScope | None:
    """The scope of the request being served, or None outside one."""
    return _current.get()


def set_current_scope(scope: McpScope | None):
    """Bind the scope for this task. Returns the ContextVar token so the caller
    can restore the previous value."""
    return _current.set(scope)


def reset_current_scope(token) -> None:  # type: ignore[no-untyped-def]
    _current.reset(token)
