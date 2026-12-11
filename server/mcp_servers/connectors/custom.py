"""Generic MCP server for custom (user-defined) connectors.

One module serves every custom connector kind, in-process, for every
installation. Which kind and which API a call is for comes with its token from
the host's `/token` route — the call's own installation, never a process
environment (multi-tenancy-gaps.md C2) — and the single `request` tool reaches
only that API (`resolve_url`). Token fetch and reconnect handling are shared
with the typed connectors.
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path
from typing import Any

import httpx

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp.server.mcpserver import MCPServer  # noqa: E402

from server.mcp_servers.connectors._shared import (  # noqa: E402
    ConnectorContext,
    ConnectorURLError,
    resolve_url,
    to_text,
    truncate,
)

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s custom-mcp %(levelname)s: %(message)s",
)
logger = logging.getLogger(__name__)

mcp = MCPServer("octopus-custom-connector", subscriptions=False)
ctx = ConnectorContext()

_RECONNECT = (
    "Error: token expired or revoked — ask the user to reconnect this "
    "connector in Octopus's sidebar."
)


@mcp.tool(name="request")
def request(
    method: str, path: str, query: dict | None = None, body: Any = None
) -> str:
    """Make an authenticated HTTP call to this connector's API. `method` is
    GET/POST/PATCH/DELETE/…; `path` is relative to the connector's API base
    (e.g. '/issues'); `query` are optional query params; `body` is an optional
    JSON body for writes. The connector's OAuth token is attached automatically.
    Only the connector's own API can be reached: a full URL, or a path that
    climbs out of the API base, is refused.
    """
    grant, unavailable = ctx.fetch_grant()
    if grant is None:
        return unavailable
    if not grant.api_base:
        return "Error: connector misconfigured (no API base)."
    try:
        url = resolve_url(grant.api_base, path)
    except ConnectorURLError as e:
        return f"Error: {e}."
    headers = {"Authorization": f"Bearer {grant.access_token}", "Accept": "application/json"}
    refreshed = False
    for attempt in range(3):
        try:
            r = httpx.request(
                method.upper(),
                url,
                headers=headers,
                params=query,
                json=body,
                timeout=30.0,
            )
        except httpx.HTTPError as e:
            return f"Error: request failed: {e}"
        if r.status_code == 401:
            # Once, refresh and retry before concluding the grant is gone (C7).
            fresh = None if refreshed else ctx.grant(force_refresh=True)
            refreshed = True
            if fresh is not None and fresh.access_token != headers["Authorization"][7:]:
                headers["Authorization"] = f"Bearer {fresh.access_token}"
                continue
            ctx.mark_needs_reconnect("invalid_grant")
            return _RECONNECT
        if r.status_code == 429 or r.status_code >= 500:
            if attempt < 2:
                time.sleep(min(float(r.headers.get("Retry-After", "1") or 1), 5.0))
                continue
            return f"Error: upstream unavailable ({r.status_code})."
        if r.status_code >= 400:
            return f"Error: HTTP {r.status_code}: {r.text[:300]}"
        try:
            return truncate(to_text(r.json()))
        except Exception:
            return truncate(r.text)
    return "Error: rate-limited; try again shortly."


if __name__ == "__main__":
    mcp.run()
