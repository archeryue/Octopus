"""The `actions` namespace: every connector kind whose operations run in the
host (docs/plans/endlexapi-connector.md §4).

One mount serves every installation of every such kind. Which installation a
call is for comes from its verified scope, as for the other connector modules,
and the tools are not decorated functions: `list_tools` asks the host what that
installation's kind can do, and `call_tool` asks the host to do it. The model
sees `mcp__<kind>_<id6>__<action>`, like any connector tool.

The credentials never come here. The host runs the action (`connector_actions`)
and returns text. For an action marked `confirm`, this module first has the
host ask the user — in words the host chooses, not the model — waits for the
answer on the question's long-poll, and then presents that question's id. The
host decides whether it counts.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import httpx  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.types import CallToolResult, TextContent  # noqa: E402
from mcp.types import Tool as MCPTool  # noqa: E402

from server.mcp_servers import _host  # noqa: E402
from server.mcp_servers.connectors._shared import truncate  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s actions-mcp %(levelname)s: %(message)s",
)
logger = logging.getLogger(__name__)

_TIMEOUT = 15.0
# An action is one call to the service, which answers a deploy at once (it
# runs in the background there); a slow log fetch is the long case.
_ACTION_READ_TIMEOUT = 90.0
# Waiting for the user's answer, as `ask.py` does: 60 s long-polls, up to a
# little past the session's auto-answer.
_PER_POLL_TIMEOUT = 60.0
_MAX_WAIT_SECONDS = 35 * 60
_BACKOFF_MAX = 30.0


class _ActionsMCP(MCPServer):
    async def list_tools(self) -> list[MCPTool]:
        return [
            MCPTool(
                name=a["name"],
                description=a["description"]
                + (" Asks the user to confirm before it runs." if a.get("confirm") else ""),
                input_schema=a["input_schema"],
            )
            for a in await _specs()
        ]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Any = None
    ) -> CallToolResult:
        text = await call_action(name, arguments or {})
        return CallToolResult(content=[TextContent(type="text", text=text)])


mcp = _ActionsMCP("octopus-connector-actions", subscriptions=False)


def _context() -> tuple[str, str, dict[str, str]] | None:
    """(api base, installation id, auth headers), or None without a scope."""
    api = _host.resolve("OCTOPUS_API_BASE")
    iid = _host.resolve("OCTOPUS_INSTALLATION_ID")
    tok = _host.resolve("OCTOPUS_AUTH_TOKEN")
    if not (api and iid and tok):
        return None
    return api, iid, {"Authorization": f"Bearer {tok}"}


def _detail(r: httpx.Response) -> str:
    try:
        body = r.json()
        if isinstance(body, dict) and body.get("detail"):
            return str(body["detail"])
    except ValueError:
        pass
    return r.text[:300]


async def _specs() -> list[dict[str, Any]]:
    ctx = _context()
    if ctx is None:
        return []
    api, iid, hdrs = ctx
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.get(f"{api}/api/connectors/{iid}/actions", headers=hdrs)
    except httpx.HTTPError as e:
        logger.warning("listing connector actions failed: %s", e)
        return []
    if r.status_code != 200:
        logger.warning("listing connector actions: %s %s", r.status_code, r.text[:200])
        return []
    return r.json()


async def _await_answer(
    client: httpx.AsyncClient, api: str, sid: str, qid: str, hdrs: dict[str, str]
) -> str | None:
    """Block until the confirmation question is answered. Returns None when it
    was, or the error to give the model."""
    deadline = time.monotonic() + _MAX_WAIT_SECONDS
    backoff = 1.0
    while time.monotonic() < deadline:
        try:
            r = await client.get(
                f"{api}/api/sessions/{sid}/questions/{qid}/answer",
                params={"timeout": _PER_POLL_TIMEOUT},
                headers=hdrs,
                timeout=_PER_POLL_TIMEOUT + 5.0,
            )
        except httpx.HTTPError as e:
            logger.warning("confirmation long-poll failed (retry in %.0fs): %s", backoff, e)
            await asyncio.sleep(min(backoff, max(0.0, deadline - time.monotonic())))
            backoff = min(backoff * 2, _BACKOFF_MAX)
            continue
        backoff = 1.0
        if r.status_code == 200:
            return None
        if r.status_code == 408:
            continue
        if r.status_code == 503:
            return (
                "Error: Octopus restarted before the confirmation was answered. "
                "Nothing was done; ask again if it is still wanted."
            )
        if r.status_code == 410:
            return f"Error: the confirmation was {_detail(r)}. Nothing was done."
        return f"Error: the confirmation went away ({r.status_code}): {_detail(r)}. Nothing was done."
    return "Error: nobody answered the confirmation. Nothing was done."


async def call_action(name: str, arguments: dict[str, Any]) -> str:
    ctx = _context()
    sid = _host.resolve("OCTOPUS_SESSION_ID")
    if ctx is None or not sid:
        return _host.NO_SCOPE
    api, iid, hdrs = ctx
    base = f"{api}/api/connectors/{iid}/actions/{name}"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(_TIMEOUT, read=_ACTION_READ_TIMEOUT)) as client:
            confirmation: str | None = None
            spec = next((a for a in await _specs() if a["name"] == name), None)
            if spec is None:
                return f"Error: this connector has no action {name!r}."
            if spec.get("confirm"):
                r = await client.post(
                    f"{base}/confirmations", json={"args": arguments}, headers=hdrs
                )
                if r.status_code != 201:
                    return f"Error ({r.status_code}): {_detail(r)}"
                confirmation = r.json()["question_id"]
                waited = await _await_answer(client, api, sid, confirmation, hdrs)
                if waited is not None:
                    return waited
            r = await client.post(
                base, json={"args": arguments, "confirmation": confirmation}, headers=hdrs
            )
    except httpx.HTTPError as e:
        return f"Error: failed to reach Octopus to run {name}: {e}"
    if r.status_code != 200:
        return f"Error ({r.status_code}): {_detail(r)}"
    return truncate(r.json()["text"])


if __name__ == "__main__":
    mcp.run()
