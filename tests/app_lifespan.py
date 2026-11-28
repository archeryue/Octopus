"""The app with its real lifespan, for tests about what startup does.

Shared by the deploy-pipeline tests (`/health`, passive mode, the admin routes):
what they check is what the lifespan started, so running a stand-in for it
would make each test assert itself.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator

from httpx import ASGITransport, AsyncClient

from server.config import settings
from server.main import app


@contextlib.asynccontextmanager
async def _no_mcp(_app) -> AsyncIterator[None]:
    yield


@contextlib.asynccontextmanager
async def running(tmp_path, monkeypatch, **overrides) -> AsyncIterator[AsyncClient]:
    """Run the lifespan against a database in `tmp_path`, with `overrides`
    applied to settings, and yield a client for the app.

    Everything but the in-process MCP namespaces: their session managers run
    once per process (the SDK refuses a second `run()`), and nothing that uses
    this is about them.
    """
    monkeypatch.setattr("server.main.mcp_lifespan", _no_mcp)
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "octopus.db"))
    monkeypatch.setattr(settings, "metrics_db_path", str(tmp_path / "octopus-metrics.db"))
    monkeypatch.setattr(settings, "enable_tunnel", False)
    for key, value in overrides.items():
        monkeypatch.setattr(settings, key, value)
    # A failing test's exception is held and raised after the lifespan has shut
    # down normally. Thrown into the lifespan instead, it skips the shutdown —
    # the database thread is left open and the test process never exits.
    failure: BaseException | None = None
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            try:
                yield client
            except BaseException as e:
                failure = e
    if failure is not None:
        raise failure
