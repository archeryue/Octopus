"""MCP namespace: the user's Applications, from inside a conversation
(docs/plans/apps-in-the-conversation.md §9). Full names `mcp__apps__<tool>`:

  - `list()` — the account's live apps: id, name, description, status, and
    the pages each one's `octopus.json` says it has.
  - `open(app, target?, title?)` — a link to a page in one of them, rendered
    in the conversation as a card. The user's click opens it beside the chat;
    the agent never moves the user's screen.

An agent can find and point at apps, not make them: building one is the
Applications page's job (applications.md), with its own session and brief.

The answer to `open` is JSON — `{"link": {...}}` — because the conversation's
card reads it back from this call's own tool_result (the pattern
`web/src/lib/bgRunOutcome.ts` set): the link it draws is the one Octopus
validated, not whatever the model passed in. A refusal is plain text starting
"Error", which the card shows as such.

Served in-process over streamable-HTTP like the other namespaces; the session
comes from the call's verified scope (`_host`), never from a parameter.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import httpx  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402

from . import _host  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s apps-mcp %(levelname)s: %(message)s",
)
logger = logging.getLogger(__name__)

mcp = FastMCP("octopus-apps")

_TIMEOUT = 15.0


def _context() -> tuple[str, str, dict[str, str]] | None:
    """(api base, session id, auth headers), or None when any is missing."""
    api = _host.resolve("OCTOPUS_API_BASE")
    sid = _host.resolve("OCTOPUS_SESSION_ID")
    tok = _host.resolve("OCTOPUS_AUTH_TOKEN")
    if not (api and sid and tok):
        logger.error("apps call without api base, session or bearer")
        return None
    return api, sid, {"Authorization": f"Bearer {tok}"}


def _error(resp: httpx.Response, what: str) -> str:
    """One sentence the model can act on; our own 404/422 messages say
    what to pass instead, so they are quoted verbatim."""
    detail: Any = resp.text[:300]
    try:
        body = resp.json()
        if isinstance(body, dict) and body.get("detail"):
            detail = body["detail"]
    except ValueError:
        pass
    if resp.status_code in (404, 422):
        return f"Error: couldn't {what}: {detail}"
    return f"Error ({resp.status_code}) trying to {what}: {detail}"


def _describe(app: dict[str, Any]) -> str:
    head = f"[{app['id']}] {app['name']}"
    if app.get("status") != "ready":
        head += f" ({app.get('status')})"
    lines = [head]
    if app.get("description"):
        lines.append(f"    {app['description'].strip().splitlines()[0][:200]}")
    links = app.get("links") or []
    if links:
        for link in links:
            describe = f" — {link['describe']}" if link.get("describe") else ""
            lines.append(f"    page: {link['target']}{describe}")
    else:
        lines.append("    pages: front page only (it declares no others)")
    return "\n".join(lines)


@mcp.tool(name="list")
def list_apps() -> str:
    """List the user's Applications — the web apps they have in Octopus —
    with the pages each one can be opened at.

    Call it before `open` when you don't already know an app's id or which
    pages it has. A page's `{placeholder}` is filled in by you, URL-encoded
    (e.g. `#/note/{path}` → `#/note/projects%2Foctopus.md`).

    Returns:
        One block per app: `[id] name`, its description, and its pages.
    """
    ctx = _context()
    if ctx is None:
        return _host.NO_SCOPE
    api, sid, hdrs = ctx
    try:
        r = httpx.get(f"{api}/api/sessions/{sid}/apps", headers=hdrs, timeout=_TIMEOUT)
    except httpx.HTTPError as e:
        return f"Error: failed to reach Octopus to list the apps: {e}"
    if r.status_code != 200:
        return _error(r, "list the apps")
    apps = r.json()
    if not apps:
        return "The user has no Applications yet."
    return "\n\n".join(_describe(a) for a in apps)


@mcp.tool(name="open")
def open_app(app: str, target: str = "", title: str | None = None) -> str:
    """Show the user a link to a page in one of their Applications. It appears
    in this conversation as a card; when they click it, the app opens beside
    the chat at that page.

    Use it when the answer lives in an app — "open my note on X", "show me
    that in Sapphire", or after you changed something an app displays and the
    user should look at it there. It does NOT open anything by itself and
    does not move the user's screen; it gives them the card to click.

    Args:
        app: The app's id (from `list`) or its exact name.
        target: The page inside the app, relative to it — a fragment like
            `#/note/inbox%2Ftoday.md`, a query, or a relative path. Use the
            pages `list` shows; empty opens the front page.
        title: What the card says, e.g. the note's name. Defaults to the
            app's name.

    Returns:
        JSON `{"link": {...}}` for the card the user sees, or an error saying
        what to pass instead.
    """
    ctx = _context()
    if ctx is None:
        return _host.NO_SCOPE
    api, sid, hdrs = ctx
    if not (app or "").strip():
        return "Error: `app` is required — an id or name from mcp__apps__list."
    body: dict[str, Any] = {"app": app, "target": target or ""}
    if title:
        body["title"] = title
    try:
        r = httpx.post(
            f"{api}/api/sessions/{sid}/apps/open", json=body, headers=hdrs, timeout=_TIMEOUT
        )
    except httpx.HTTPError as e:
        return f"Error: failed to reach Octopus to open the app: {e}"
    if r.status_code != 200:
        return _error(r, f"open {app!r}")
    return json.dumps(
        {
            "link": r.json(),
            "note": "The user now sees this as a card; clicking it opens the app beside the chat.",
        },
        ensure_ascii=False,
    )


if __name__ == "__main__":
    mcp.run()
