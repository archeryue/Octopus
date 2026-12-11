"""A custom Connector: an MCP server somebody added by its address
(plugins.md §2, mcp-apps-host.md §3 and §4).

A turn never connects to the server itself. It connects to Octopus's `remote`
namespace, which comes here: this module holds the connections out, puts each
installation's credential on them, and decides which of the server's tools an
Agent sees. So no CLI ever holds the credential, and a tool the person switched
off is off on every engine.

What the server says about itself is data. Its tool descriptions go where every
tool's do; its name is shown as a name, and its `instructions` go nowhere.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx2
from mcp import Client
from mcp.client.auth.utils import extract_resource_metadata_from_www_auth
from mcp.client.extension import advertise
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, Implementation, ReadResourceResult, Tool

from .base import ConnectorBase, ConnectorInstallation
from .discovery import Discovered, DiscoveredOAuth
from .egress import AddressRefused, client

logger = logging.getLogger(__name__)

KIND = "mcp"

CONNECT_SECONDS = 20.0
LIST_SECONDS = 20.0
# As long as a tool may say nothing. A server that reports progress is not
# saying nothing, and a turn that gives up ends the call itself.
CALL_SECONDS = 10 * 60.0
# A server may keep state between an Agent's calls, so a session's connection
# is kept, until it has had none for this long.
IDLE_SECONDS = 5 * 60.0
# A server's list is asked for again once it is this old; until then a turn
# starts on the one kept.
LIST_FRESH_SECONDS = 10 * 60.0
MAX_TOOLS = 512

# MCP Apps (mcp-apps-host.md §4): said to a server only when Octopus can show
# its pages, since a server may answer differently to a host that can.
APPS = "io.modelcontextprotocol/ui"
APP_PAGE = "text/html;profile=mcp-app"

_TOOL_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


class RemoteError(Exception):
    """The server could not be used, in words for whoever is reading."""


class SignInWanted(RemoteError):
    """It answered 401. `metadata_url` is where it said its sign-in is."""

    def __init__(self, message: str, metadata_url: str | None = None) -> None:
        super().__init__(message)
        self.metadata_url = metadata_url


def tidy_name(name: str | None, url: str) -> str:
    """The server's own name, as a label: one line, and no longer than one."""
    words = " ".join("".join(c if c.isprintable() else " " for c in name or "").split())
    return words[:60].strip() or (urlsplit(url).hostname or url)


def slug_of(name: str) -> str:
    """The word its tools are prefixed with. Fixed when it is added: renaming a
    Connector must not rename the tools in the middle of a conversation."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:16].strip("_") or KIND


# ------------------------------------------------------------------ its tools


def _ui(tool: dict[str, Any]) -> dict[str, Any]:
    meta = tool.get("_meta") or {}
    ui = meta.get("ui")
    ui = dict(ui) if isinstance(ui, dict) else {}
    # The extension's first spelling, which servers still send beside the new.
    if not ui.get("resourceUri") and isinstance(meta.get("ui/resourceUri"), str):
        ui["resourceUri"] = meta["ui/resourceUri"]
    return ui


def page_of(tool: dict[str, Any]) -> str | None:
    """The `ui://` page a tool comes with, if it has one."""
    uri = _ui(tool).get("resourceUri")
    return uri if isinstance(uri, str) and uri.startswith("ui://") else None


def for_pages(tool: dict[str, Any]) -> bool:
    """Whether a page may call it: one marked for its pages, or not marked."""
    visibility = _ui(tool).get("visibility")
    return not isinstance(visibility, list) or "app" in visibility


def for_agents(tool: dict[str, Any]) -> bool:
    """MCP Apps: a tool may say it is for its own page and not for a model."""
    visibility = _ui(tool).get("visibility")
    return not isinstance(visibility, list) or "model" in visibility


def keep(tools: list[Tool]) -> list[dict[str, Any]]:
    """The server's tools as they are stored: those a model can call by name."""
    out: list[dict[str, Any]] = []
    for t in tools[:MAX_TOOLS]:
        if not _TOOL_NAME.match(t.name):
            logger.warning("a remote tool's name cannot be used: %r", t.name[:80])
            continue
        out.append(t.model_dump(by_alias=True, mode="json", exclude_none=True))
    return out


def offered(tools: list[dict[str, Any]], off: list[str]) -> list[dict[str, Any]]:
    return [t for t in tools if for_agents(t) and t["name"] not in off]


# -------------------------------------------------------------- the connector


class RemoteConnector(ConnectorBase):
    """One installation's server, as the rest of Octopus knows a Connector.
    Unlike a built-in kind it is not the same for everybody, so it is made from
    the installation's own row (`resolve.connector_of`)."""

    kind = KIND
    category = "custom"
    allows_multiple = True

    def __init__(self, server: dict[str, Any], *, inside: bool) -> None:
        self.server = server
        # The service, as the person may have named the installation for the
        # account it is (channels/desk.py says one and not the other).
        self.display_name = server["name"]
        self.url: str = server["url"]
        self.inside = inside
        self.tools = tuple(t["name"] for t in offered(server["tools"], server["off_tools"]))
        self.found = Discovered.from_json(server["sign_in"]) if server["sign_in"] else None
        if self.found is not None:
            self.oauth = DiscoveredOAuth(self.found, inside=inside)

    @property
    def mcp_namespace(self) -> str:
        return "remote"

    def mcp_key(self, installation: ConnectorInstallation) -> str:
        return f"{self.server['slug']}_{installation.id[:6]}"

    def system_prompt_blurb(self, installation: ConnectorInstallation) -> str:
        lines = "\n".join(f"  {self.tool_name(installation, t)}" for t in self.tools)
        return f"[{installation.label} / MCP server at {urlsplit(self.url).hostname}]\n{lines}"


# ------------------------------------------------------------ the connections

Bearer = Callable[[bool], Awaitable[str | None]]


class _Auth(httpx2.Auth):
    """The installation's credential on each request, refreshed once when the
    server no longer takes it. What it finally answered is noted, not raised: an
    exception here would surface inside the SDK's transport."""

    def __init__(self, bearer: Bearer | None) -> None:
        self._bearer = bearer
        self.refused: httpx2.Response | None = None
        # It no longer knows this connection's session, which is how the
        # protocol says 404: it was restarted, or let the session go.
        self.forgotten = False

    async def async_auth_flow(self, request: httpx2.Request) -> Any:
        token = await self._bearer(False) if self._bearer else None
        if token:
            request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == 401 and token and self._bearer:
            fresh = await self._bearer(True)
            if fresh and fresh != token:
                request.headers["Authorization"] = f"Bearer {fresh}"
                response = yield request
        self.refused = response if response.status_code == 401 else None
        if response.status_code == 404 and "mcp-session-id" in request.headers:
            self.forgotten = True


def _cause(e: BaseException) -> BaseException:
    """What went wrong, out of the groups a task group wraps it in."""
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return e


def explain(e: BaseException, url: str) -> RemoteError:
    e = _cause(e)
    host = urlsplit(url).hostname
    if isinstance(e, RemoteError):
        return e
    if isinstance(e, AddressRefused):
        return RemoteError(str(e))
    if isinstance(e, MCPError):
        return RemoteError(f"{host} answered: {str(e)[:300]}")
    if isinstance(e, (TimeoutError, httpx2.TimeoutException)):
        return RemoteError(f"{host} did not answer in time.")
    if isinstance(e, httpx2.HTTPStatusError):
        return RemoteError(f"{host} answered HTTP {e.response.status_code}.")
    if isinstance(e, httpx2.HTTPError):
        return RemoteError(f"{host} could not be reached.")
    logger.warning("remote MCP server %s: %s: %s", host, type(e).__name__, e)
    return RemoteError(f"{host} did not answer as an MCP server.")


class _Connection:
    """One open connection. The SDK's client has to be left by the task that
    entered it, and a connection outlives the call that opened it, so it lives
    in a task of its own."""

    def __init__(self, url: str, inside: bool, bearer: Bearer | None, pages: bool = False) -> None:
        self.url = url
        self._pages = pages
        self.auth = _Auth(bearer)
        self.calls = 0
        self.used_at = time.monotonic()
        self._inside = inside
        self._ready = asyncio.Event()
        self._leave = asyncio.Event()
        self._error: BaseException | None = None
        self._client: Client | None = None
        self._task = asyncio.create_task(self._live(), name="remote-mcp")

    async def _live(self) -> None:
        try:
            async with (
                client(
                    inside=self._inside, timeout=CONNECT_SECONDS, read_timeout=CALL_SECONDS,
                    auth=self.auth,
                ) as http,
                Client(
                    streamable_http_client(self.url, http_client=http),
                    client_info=Implementation(name="Octopus", version="1"),
                    read_timeout_seconds=CALL_SECONDS,
                    cache=None,
                    extensions=[advertise(APPS, {"mimeTypes": [APP_PAGE]})] if self._pages else None,
                ) as mcp,
            ):
                self._client = mcp
                self._ready.set()
                await self._leave.wait()
        except Exception as e:
            self._error = e
        finally:
            self._client = None
            self._ready.set()

    async def opened(self) -> Client:
        try:
            await asyncio.wait_for(self._ready.wait(), CONNECT_SECONDS)
        except TimeoutError:
            await self.close()
            raise RemoteError(f"{urlsplit(self.url).hostname} did not answer in time.") from None
        if self._client is None:
            raise self.failure(self._error or ConnectionError("closed"))
        return self._client

    def failure(self, e: BaseException) -> RemoteError:
        if self.auth.refused is not None:
            return SignInWanted(
                f"{urlsplit(self.url).hostname} wants a sign-in.",
                extract_resource_metadata_from_www_auth(self.auth.refused),
            )
        return explain(self._error or e, self.url)

    @property
    def open(self) -> bool:
        return not self._task.done() and not self._leave.is_set()

    def leave(self) -> None:
        self._leave.set()

    async def close(self) -> None:
        self.leave()
        if self._client is None:
            self._task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(self._task), 5.0)
        except (TimeoutError, asyncio.CancelledError):
            self._task.cancel()


@dataclass(frozen=True)
class ServerInfo:
    name: str
    tools: list[dict[str, Any]]


class Connections:
    """The open connections, one for each session's use of an installation: a
    server that keeps state keeps it for that conversation alone."""

    def __init__(self, pages: Callable[[], bool] = lambda: False) -> None:
        self._open: dict[tuple[str, str], _Connection] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._reaper: asyncio.Task[None] | None = None
        # Whether Octopus can show pages: asked at each new connection.
        self._pages = pages

    async def look(self, url: str, *, inside: bool, bearer: Bearer | None) -> ServerInfo:
        """Connect once to see what is there. Raises SignInWanted or RemoteError."""
        c = _Connection(url, inside, bearer, self._pages())
        try:
            mcp = await c.opened()
            return ServerInfo(
                name=tidy_name(
                    (mcp.server_info.title or mcp.server_info.name) if mcp.server_info else None,
                    url,
                ),
                tools=keep(await self._list(c, mcp)),
            )
        finally:
            await c.close()

    @staticmethod
    async def _list(c: _Connection, mcp: Client) -> list[Tool]:
        try:
            found: list[Tool] = []
            cursor: str | None = None
            async with asyncio.timeout(LIST_SECONDS):
                while len(found) < MAX_TOOLS:
                    page = await mcp.list_tools(cursor=cursor)
                    found += page.tools
                    cursor = page.next_cursor
                    if not cursor:
                        break
            return found
        except Exception as e:
            raise c.failure(e) from e

    @asynccontextmanager
    async def _using(
        self, key: tuple[str, str], connector: RemoteConnector, bearer: Bearer | None
    ) -> AsyncIterator[tuple[_Connection, Client]]:
        async with self._locks.setdefault(key, asyncio.Lock()):
            c = self._open.get(key)
            if c is None or not c.open or c.url != connector.url:
                if c is not None:
                    await c.close()
                c = self._open[key] = _Connection(
                    connector.url, connector.inside, bearer, self._pages()
                )
                if self._reaper is None or self._reaper.done():
                    self._reaper = asyncio.create_task(self._reap(), name="remote-mcp-reaper")
            c.calls += 1
        try:
            yield c, await c.opened()
        finally:
            c.calls -= 1
            c.used_at = time.monotonic()

    async def list(
        self, installation_id: str, session_id: str, connector: RemoteConnector,
        bearer: Bearer | None,
    ) -> list[dict[str, Any]]:
        async with self._using((installation_id, session_id), connector, bearer) as (c, mcp):
            return keep(await self._list(c, mcp))

    async def call(
        self, installation_id: str, session_id: str, connector: RemoteConnector,
        bearer: Bearer | None, name: str, arguments: dict[str, Any],
        progress: Callable[[float, float | None, str | None], Awaitable[None]] | None = None,
    ) -> CallToolResult:
        key = (installation_id, session_id)
        for attempt in range(2):
            async with self._using(key, connector, bearer) as (c, mcp):
                try:
                    return await mcp.call_tool(name, arguments, progress_callback=progress)
                except Exception as e:
                    # The server forgot this connection, so it did not take
                    # the call: once more, on a new one.
                    if attempt == 0 and c.auth.forgotten:
                        c.leave()
                        continue
                    raise c.failure(e) from e
        raise RemoteError("unreachable")  # pragma: no cover

    async def read(
        self, installation_id: str, session_id: str, connector: RemoteConnector,
        bearer: Bearer | None, uri: str,
    ) -> ReadResourceResult:
        async with self._using((installation_id, session_id), connector, bearer) as (c, mcp):
            try:
                async with asyncio.timeout(LIST_SECONDS):
                    return await mcp.read_resource(uri)
            except Exception as e:
                raise c.failure(e) from e

    async def drop(self, installation_id: str) -> None:
        """Its credential or its address changed, or it is gone."""
        for key in [k for k in self._open if k[0] == installation_id]:
            self._locks.pop(key, None)
            await self._open.pop(key).close()

    async def _reap(self) -> None:
        while self._open:
            await asyncio.sleep(30.0)
            now = time.monotonic()
            for key, c in list(self._open.items()):
                if not c.open or (not c.calls and now - c.used_at > IDLE_SECONDS):
                    self._open.pop(key, None)
                    self._locks.pop(key, None)
                    await c.close()

    async def close(self) -> None:
        if self._reaper is not None:
            self._reaper.cancel()
        held, self._open = list(self._open.values()), {}
        self._locks.clear()
        await asyncio.gather(*(c.close() for c in held))
