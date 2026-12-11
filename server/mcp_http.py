"""Serving the connector MCP namespaces from the main app instead of spawning them.

Each namespace used to be a subprocess the CLI launched over stdio: seven per
session, ~39 MB PSS each, ~85% of Octopus's own memory and ~247 ms of import
cost apiece on the session-start path (docs/plans/polish-2026-09.md §4 B1;
`mcp_sidecar_count` on the monitor page is now the live version of that
measurement, and reads 0). Both CLIs speak streamable-HTTP, and because each
namespace keeps its own mount, the config key — and therefore every
`mcp__<key>__<tool>` name — is preserved exactly.

Only connectors are served here: outside services reached with an
installation's credentials. Octopus's own interface is `octox` over `/api/v1`
(octo-cli.md §8); the six namespaces that were it are gone.

Connector namespaces mount once per *kind*, not per installation: the config
key stays per-installation (`gmail_e255c1`, so the tool name does not move)
while the URL is shared, and which installation a call belongs to comes from
its verified scope. Key and URL are independent, which is what makes that work.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from .mcp_identity import reset_current_scope, set_current_scope

logger = logging.getLogger(__name__)

# Connector kind -> module path. One mount per kind; the installation comes
# from the request scope.
_CONNECTOR_MODULES: dict[str, str] = {
    "github": "server.mcp_servers.connectors.github",
    "gmail": "server.mcp_servers.connectors.gmail",
    # Every custom Connector: an MCP server somebody added (plugins.md §2).
    "remote": "server.mcp_servers.connectors.remote",
    # Every kind with host-executed actions (endlexapi-connector.md §4).
    "actions": "server.mcp_servers.connectors.actions",
}

# Where a namespace is served. Kept in one place because the harness profiles
# build the same URL when they render a turn's MCP config.
MOUNT_PREFIX = "/mcp"


def mount_path(name: str) -> str:
    return f"{MOUNT_PREFIX}/{name}"


def _load(module_path: str, *, fresh: bool = False) -> Any:
    """The module's `MCPServer` instance. Importing is safe: every server module
    guards its `mcp.run()` behind `__main__`."""
    import importlib

    module = importlib.import_module(module_path)
    if fresh:
        module = importlib.reload(module)
    return module.mcp


def build_servers(*, fresh: bool = False) -> dict[str, Any]:
    """The `MCPServer` instance per namespace key.

    `fresh` reloads each module to get *new* instances, which only the tests
    need and which they genuinely cannot do without: a `StreamableHTTPSession-
    Manager` refuses to `run()` twice, the namespace objects are module-level
    singletons, and pytest-asyncio gives each test its own event loop — so a
    server started in one test's loop can neither serve nor be reused in the
    next one's. Production calls this once, at import, and mounts the
    singletons.
    """
    return {
        name: _load(path, fresh=fresh)
        for name, path in _CONNECTOR_MODULES.items()
    }


class _ScopeMiddleware:
    """Bind the request's verified scope for the duration of the call.

    Pure ASGI rather than a FastAPI middleware because it wraps a *mounted*
    sub-application, which FastAPI's decorator-based middleware does not reach.
    An unverifiable bearer is left as no scope rather than rejected here, so the
    tool itself can answer the model in words it understands instead of the
    model seeing a bare HTTP error it cannot act on.
    """

    def __init__(self, app: Any, name: str) -> None:
        self.app = app
        self.name = name

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        if scope["method"] != "POST":
            # Nothing is pushed from a namespace, so there is no stream to open:
            # one held open would keep a release waiting for it.
            await JSONResponse({"detail": "POST only"}, 405, {"Allow": "POST"})(scope, receive, send)
            return
        bearer: str | None = None
        headers = dict(scope.get("headers") or [])
        raw = headers.get(b"authorization", b"").decode("latin-1")
        if raw.lower().startswith("bearer "):
            bearer = raw[7:].strip()
        # The same check REST applies (deps.verified_scope): signed, unexpired,
        # and an active owner — so a disabled account's turn stops at its next
        # tool call rather than when it finishes (multi-tenancy-gaps.md H5).
        from .deps import verified_scope

        resolved = await verified_scope(bearer)
        if resolved is None:
            logger.warning("mcp/%s: call carried no verifiable scope", self.name)
        token = set_current_scope(resolved)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_current_scope(token)


def _served(server: Any) -> Any:
    """The namespace's ASGI app. Stateless: every request carries the bearer
    that says whose it is, so there is no session to keep — nor one for the SDK
    to close after 30 idle minutes under a turn that may run for two hours.

    The tool bodies are sync and call back into this same process, so they must
    not run on the event loop (each call would then wait for a reply the loop
    cannot serve). The SDK gives a sync tool a worker thread of its own accord
    since 2.0, with the caller's context, which is where the scope is."""
    return server.streamable_http_app(stateless_http=True)


@contextlib.asynccontextmanager
async def lifespan(
    app: FastAPI, servers: dict[str, Any] | None = None
) -> AsyncIterator[None]:
    """Run every mounted namespace's session manager.

    Each `MCPServer` owns a session manager that must be running before it will
    serve, and mounting alone does not start it — the sub-app's own lifespan is
    not run by the parent. An exit stack starts them together and unwinds them
    in reverse on shutdown.

    `servers` must be the very objects that were mounted: starting one set and
    serving another would leave every call hitting a manager that was never
    run. It defaults to the module singletons, which is what production mounts.
    """
    async with contextlib.AsyncExitStack() as stack:
        for name, server in (servers or build_servers()).items():
            await stack.enter_async_context(server.session_manager.run())
            logger.debug("mcp/%s session manager started", name)
        yield


def mount_all(app: FastAPI, servers: dict[str, Any] | None = None) -> list[str]:
    """Mount every namespace. Returns the paths, for logging and for tests."""
    mounted: list[str] = []
    for name, server in (servers or build_servers()).items():
        app.mount(mount_path(name), _ScopeMiddleware(_served(server), name))
        mounted.append(mount_path(name))
    return mounted
