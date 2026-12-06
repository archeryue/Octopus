"""MCP namespace: Artifacts, from inside a conversation
(docs/plans/apps-in-the-conversation.md §6.3). Full names
`mcp__artifacts__<tool>`:

  - `publish(path, title?)` — make a file in this session's working directory
    an artifact: something the user is meant to look at, kept in their
    Artifacts app and shown in this conversation as a card.
  - `list(session_only?)` — what has been published, to find it again.

An artifact is a *reference* to the file, not a copy (§6.1): publishing the
report again after improving it updates the same artifact, and the card opens
the file as it is now.

The answer to `publish` is JSON — `{"artifact": {...}, "link": {...}}` —
because the conversation's card reads it back from this call's own tool_result
(the pattern `web/src/lib/bgRunOutcome.ts` set). A refusal is plain text
starting "Error", which the card shows as such.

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
    format="%(asctime)s artifacts-mcp %(levelname)s: %(message)s",
)
logger = logging.getLogger(__name__)

mcp = FastMCP("octopus-artifacts")

_TIMEOUT = 15.0


def _context() -> tuple[str, str, dict[str, str]] | None:
    """(api base, session id, auth headers), or None when any is missing."""
    api = _host.resolve("OCTOPUS_API_BASE")
    sid = _host.resolve("OCTOPUS_SESSION_ID")
    tok = _host.resolve("OCTOPUS_AUTH_TOKEN")
    if not (api and sid and tok):
        logger.error("artifacts call without api base, session or bearer")
        return None
    return api, sid, {"Authorization": f"Bearer {tok}"}


def _error(resp: httpx.Response, what: str) -> str:
    """One sentence the model can act on; our own 404/422 messages say what
    was wrong with the path, so they are quoted verbatim."""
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


def _describe(a: dict[str, Any]) -> str:
    who = {"agent": "published by an agent", "upload": "sent by the user", "user": "saved by the user"}
    line = f"[{a['id']}] {a['title']} — {a['path']} ({a['kind']}, {who.get(a['origin'], a['origin'])})"
    if a.get("version"):
        line += f" — version {a['version']}"
        if a.get("edited"):
            line += ", edited since"
    if not a.get("exists"):
        line += " — the file no longer exists"
    return line


@mcp.tool(name="publish")
def publish(path: str, title: str | None = None) -> str:
    """Publish a file you made for the user to look at — a report, a chart, an
    image, a page, a table — as an artifact. It appears in this conversation as
    a card the user can open beside the chat, and stays in their Artifacts app
    afterwards.

    Publish what is meant to be *read or looked at*, once it is worth looking
    at: not scaffolding, not every file you touched. Publishing the same path
    again (after improving it) updates the same artifact rather than adding a
    second one, and keeps what it was as a numbered version: the user can open
    any earlier version, see what changed, and put one back. So publish again
    after each change worth seeing; publishing unchanged bytes keeps no new
    version.

    Args:
        path: The file, relative to this session's working directory (or
            absolute inside it). It must be a regular file there.
        title: What the user sees it called, e.g. "Q3 revenue by region".
            Defaults to the file's name.

    Returns:
        JSON `{"artifact": {...}, "link": {...}}` for the card the user sees,
        or an error saying what was wrong with the path.
    """
    ctx = _context()
    if ctx is None:
        return _host.NO_SCOPE
    api, sid, hdrs = ctx
    if not (path or "").strip():
        return "Error: `path` is required — a file in this session's working directory."
    body: dict[str, Any] = {"path": path}
    if title:
        body["title"] = title
    try:
        r = httpx.post(
            f"{api}/api/sessions/{sid}/artifacts", json=body, headers=hdrs, timeout=_TIMEOUT
        )
    except httpx.HTTPError as e:
        return f"Error: failed to reach Octopus to publish the artifact: {e}"
    if r.status_code != 201:
        return _error(r, f"publish {path!r}")
    out = r.json()
    version = (out.get("artifact") or {}).get("version") or 0
    kept = f" as version {version}" if version else ""
    out["note"] = (
        f"Published{kept}. The user now sees this as a card; clicking it opens the artifact beside the chat."
        if out.get("link")
        else f"Published{kept}. The user's Artifacts app is archived, so there is no card to open it from."
    )
    return json.dumps(out, ensure_ascii=False)


@mcp.tool(name="list")
def list_artifacts(session_only: bool = True) -> str:
    """List artifacts — the files published for the user to look at, and the
    files the user sent.

    Args:
        session_only: True (the default) for this conversation's; False for
            every artifact the user has.

    Returns:
        One line per artifact: `[id] title — path (kind, who)`, newest first.
    """
    ctx = _context()
    if ctx is None:
        return _host.NO_SCOPE
    api, sid, hdrs = ctx
    try:
        r = httpx.get(
            f"{api}/api/sessions/{sid}/artifacts",
            params={"session_only": "true" if session_only else "false"},
            headers=hdrs,
            timeout=_TIMEOUT,
        )
    except httpx.HTTPError as e:
        return f"Error: failed to reach Octopus to list the artifacts: {e}"
    if r.status_code != 200:
        return _error(r, "list the artifacts")
    items = r.json()
    if not items:
        return "No artifacts in this conversation yet." if session_only else "The user has no artifacts yet."
    return "\n".join(_describe(a) for a in items)


if __name__ == "__main__":
    mcp.run()
