"""Shared plumbing for connector MCP servers (connectors.md §5.3).

Every connector namespace is served in-process, one mount per kind for every
installation of every account (polish-2026-09.md §4 B1). So **nothing here
outlives one tool call** (multi-tenancy-gaps.md §7.2): which installation a
call is for comes from its verified scope, and its token is fetched from the
host's `/token` route on every call. That route is the one place ownership is
checked, and a decrypt per call is noise beside the provider round trip.

It used to cache the token on a module-level object. With one mount serving
everyone, that cache handed the first caller's token to the next installation
of the same kind — another account's mailbox, answered 200 (C1).

Results are capped so a large payload can't trip the CLI premature-exit bug
(docs/post-mortems/2026-05-18-bg-pipeline-hardening.md §2).
"""

from __future__ import annotations

import json
import logging
import posixpath
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx

from .. import _host

logger = logging.getLogger(__name__)

TEMPORARILY_UNAVAILABLE = (
    "Error: the connector's provider is temporarily unavailable — try again "
    "shortly. Nothing needs reconnecting."
)

# Hard cap per tool result. Above this the CLI may silently drop the
# tool_result event; we truncate and tell the model to narrow/paginate.
MAX_RESULT_BYTES = 32 * 1024
_HTTP_TIMEOUT = 10.0


@dataclass(frozen=True)
class Grant:
    """What one call may use: the installation's access token, and — for a
    custom kind — the API base that token is for. `api_base` is None for the
    built-in kinds, whose base is fixed in their module."""

    access_token: str
    api_base: str | None = None


class ConnectorURLError(ValueError):
    """A request that would leave the connector's own API."""


def resolve_url(api_base: str, path: str) -> str:
    """The URL for `path` under `api_base`, or ConnectorURLError.

    The installation's token is attached to whatever this returns, so it only
    ever returns a URL on the base's own scheme, host and port, under the
    base's path (multi-tenancy-gaps.md C2). An absolute or scheme-relative
    path, a backslash or control character, or a `..` that climbs out of the
    base's path — including its percent-encoded form, which the far server may
    decode — is refused rather than repaired.
    """
    if not isinstance(path, str):
        raise ConnectorURLError("path must be a string")
    if any(ord(ch) < 32 or ch == "\\" for ch in path):
        raise ConnectorURLError("path contains a control character or a backslash")
    rel = urlsplit(path)
    if rel.scheme or rel.netloc or path.startswith("//"):
        raise ConnectorURLError(
            "path must be relative to the connector's API base, not a full URL"
        )
    base = urlsplit(api_base.rstrip("/"))
    prefix = base.path.rstrip("/")

    def joined(p: str) -> str:
        out = posixpath.normpath(f"{prefix}/{p.lstrip('/')}") if p.strip("/") else (prefix or "/")
        return "/" + out.lstrip("/")

    # Checked on the decoded form, sent in the original: the decoded one is
    # what a server that decodes `%2e%2e` would act on.
    for candidate in (joined(rel.path), joined(unquote(rel.path))):
        if prefix and candidate != prefix and not candidate.startswith(prefix + "/"):
            raise ConnectorURLError("path leaves the connector's API base")
    final = joined(rel.path)
    if rel.path.endswith("/") and not final.endswith("/"):
        final += "/"
    return urlunsplit((base.scheme, base.netloc, final, rel.query, ""))


class ConnectorContext:
    """Brokers one call's installation token. Holds no state: every property
    resolves from the call's verified scope, and every token is fetched for the
    call that asks (multi-tenancy-gaps.md §7.2)."""

    # Resolved per call from the request's verified scope and from settings.
    # These used to read the process environment, which worked when each
    # installation had its own sidecar; served in-process one module handles
    # every installation, so the installation has to come from the call
    # (polish-2026-09.md §4 B1).
    @property
    def api_base(self) -> str | None:
        return _host.resolve("OCTOPUS_API_BASE")

    @property
    def auth_token(self) -> str | None:
        return _host.resolve("OCTOPUS_AUTH_TOKEN")

    @property
    def installation_id(self) -> str | None:
        return _host.resolve("OCTOPUS_INSTALLATION_ID")

    def ready(self) -> bool:
        return bool(self.api_base and self.auth_token and self.installation_id)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.auth_token}"}

    def fetch_grant(self, *, force_refresh: bool = False) -> tuple[Grant | None, str]:
        """This call's installation token, or `(None, message)` with the
        message the model should see.

        The host refreshes the token if it is near expiry, or — with
        `force_refresh` — regardless, which is what a tool does once when the
        provider answers 401 (multi-tenancy-gaps.md C7). A 503 from the host is
        the provider having a bad moment, not a revoked grant, and says so.
        Fetched every call: there is no cache to hand one installation's token
        to another.
        """
        if not self.ready():
            logger.error("connector MCP misconfigured: missing callback env")
            return None, "Error: connector unavailable — reconnect it in Octopus."
        try:
            r = httpx.get(
                f"{self.api_base}/api/connectors/{self.installation_id}/token",
                params={"force_refresh": "true"} if force_refresh else None,
                headers=self._headers(),
                timeout=_HTTP_TIMEOUT,
            )
        except httpx.HTTPError as e:
            logger.warning("token fetch failed: %s", e)
            return None, TEMPORARILY_UNAVAILABLE
        if r.status_code != 200:
            logger.warning("token fetch HTTP %s", r.status_code)
            _record_connector(self.installation_id, ok=False,
                              error_code=f"token_http_{r.status_code}")
            if r.status_code == 503:
                return None, TEMPORARILY_UNAVAILABLE
            return None, "Error: connector unavailable — reconnect it in Octopus."
        body = r.json()
        return Grant(
            access_token=body["access_token"],
            api_base=body.get("api_base") or None,
        ), ""

    def grant(self, *, force_refresh: bool = False) -> Grant | None:
        return self.fetch_grant(force_refresh=force_refresh)[0]

    def access_token(self) -> str | None:
        grant = self.grant()
        return grant.access_token if grant else None

    def mark_needs_reconnect(self, error_code: str = "invalid_grant") -> None:
        if not self.ready():
            return
        try:
            httpx.post(
                f"{self.api_base}/api/connectors/{self.installation_id}"
                "/mark-needs-reconnect",
                params={"error_code": error_code},
                headers=self._headers(),
                timeout=_HTTP_TIMEOUT,
            )
        except httpx.HTTPError as e:
            logger.warning("mark-needs-reconnect failed: %s", e)


def _record_connector(installation_id, *, ok: bool, error_code: str | None = None,
                      duration_ms: float | None = None) -> None:
    """Count a connector call. This is the hook the Gmail outage needed: the
    connector was unavailable for eleven consecutive days, a schedule failed on
    each of them, and nothing anywhere recorded the repetition
    (polish-2026-09.md §9 G0)."""
    from ...mcp_identity import current_scope
    from ...monitor import Event, record

    scope = current_scope()
    record(Event(
        kind="connector_call",
        session_id=scope.session_id if scope else None,
        duration_ms=duration_ms,
        ok=ok,
        error_code=error_code,
        detail={"installation_id": installation_id},
    ))


def truncate(text: str, cap: int = MAX_RESULT_BYTES) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= cap:
        return text
    head = raw[:cap].decode("utf-8", "ignore")
    return (
        f"{head}\n…[truncated {len(raw) - cap} bytes — narrow your query or "
        "request a specific item]"
    )


def to_text(obj: Any) -> str:
    if isinstance(obj, str):
        return obj
    return json.dumps(obj, indent=2, default=str, ensure_ascii=False)
