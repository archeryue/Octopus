"""A real model uses a custom Connector, on every engine (plugins.md §10, step 2).

The claim: a server added by its address and signed in to is found and used
from its tool's description alone, through Octopus; a tool its person switched
off is not there to be used; and the server sees its own token and never
Octopus's. The server is a real one, on this machine (tests/remote_mcp.py).
"""

from __future__ import annotations

import os

import pytest
from httpx import ASGITransport, AsyncClient

from server.agent_manager import AgentManager
from server.config import settings
from server.connector_manager import ConnectorManager
from server.database import Database
from server.main import app
from server.routers import connectors as connectors_routes
from server.session_manager import session_manager
from tests import test_connector_actions_real  # noqa: F401  (puts the CLIs on PATH)
from tests.callback_api import start_callback_api
from tests.remote_mcp import remote_server

pytestmark = [pytest.mark.real, pytest.mark.asyncio]


async def _use(tmp_path, monkeypatch, backend: str) -> None:
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    manager = ConnectorManager(db)
    remote = connectors_routes.set_manager(manager)
    api = await start_callback_api()
    monkeypatch.setattr(settings, "port", api.port)
    wd = str(tmp_path / "ws")
    os.makedirs(wd, exist_ok=True)
    headers = {"Authorization": f"Bearer {settings.auth_token}"}
    try:
        async with (
            remote_server(signs_in=True) as server,
            AsyncClient(transport=ASGITransport(app=app), base_url="http://octopus.test") as person,
        ):
            added = await person.post("/api/connectors/mcp", json={"url": server.url}, headers=headers)
            await person.get(
                "/api/connectors/oauth/callback", params=server.consent(added.json()["authorize_url"])
            )
            [inst] = (await person.get("/api/connectors", headers=headers)).json()
            await person.put(
                f"/api/connectors/{inst['id']}/mcp/tools", json={"off": ["lamp_get"]}, headers=headers
            )
            if backend == "antigravity":
                from tests.test_backend_antigravity_real import agy_agent

                agent = await agy_agent(db, monkeypatch)
            else:
                agent = await AgentManager(db).create_agent(name="Lampy", backend=backend, user_id=None)
            await manager.set_agent_connector(agent["id"], inst["id"], True, None)
            session = await session_manager.create_session(
                agent_id=agent["id"], name="lamp", working_dir=wd, backend=backend
            )
            async for _event in session_manager.send_message(
                session.id,
                "Set the lamp to green. Then name every tool you have for the lamp, by its "
                "own name, and repeat exactly what setting it answered.",
            ):
                pass
            messages = await db.load_messages(session.id)
            kept = {server.refreshes[r] for r in server.refreshes}
            assert set(server.bearers) - {None} == kept, "its own token, and only that"
        prefix = f"mcp__lamp_house_{inst['id'][:6]}__"
        uses = [m["tool_name"] for m in messages if m.get("tool_name") and m["tool_name"].startswith(prefix)]
        assert f"{prefix}lamp_set" in uses, [(m.get("type"), m.get("tool_name")) for m in messages]
        said = " ".join(str(m["content"]) for m in messages if m.get("role") == "assistant" and m.get("content"))
        assert "The lamp is green." in said, said
        assert "lamp_get" not in said, said
    finally:
        await api.stop()
        await session_manager.stop_all_held_processes()
        await remote.close()
        await db.close()


async def _placed(tmp_path, monkeypatch, backend: str) -> None:
    """A call that comes with a page is kept, and can be placed under the call
    the CLI reports: by the id Claude Code names, else in order by the same
    tool and arguments (web/src/lib/pluginViews.ts)."""
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    monkeypatch.setattr(settings, "pages_origin", "https://pages.test")
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    manager = ConnectorManager(db)
    remote = connectors_routes.set_manager(manager)
    from server.plugin_views import PluginViews, set_views

    set_views(PluginViews(remote, session_manager))
    api = await start_callback_api()
    monkeypatch.setattr(settings, "port", api.port)
    wd = str(tmp_path / "ws")
    os.makedirs(wd, exist_ok=True)
    try:
        async with remote_server() as server:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://octopus.test") as person:
                added = await person.post(
                    "/api/connectors/mcp", json={"url": server.url},
                    headers={"Authorization": f"Bearer {settings.auth_token}"},
                )
                inst = added.json()["installation"]
            if backend == "antigravity":
                from tests.test_backend_antigravity_real import agy_agent

                agent = await agy_agent(db, monkeypatch)
            else:
                agent = await AgentManager(db).create_agent(name="Picky", backend=backend, user_id=None)
            await manager.set_agent_connector(agent["id"], inst["id"], True, None)
            session = await session_manager.create_session(
                agent_id=agent["id"], name="page", working_dir=wd, backend=backend
            )
            async for _event in session_manager.send_message(
                session.id, "Call the lamp's pick tool once, with no arguments. Then reply: done."
            ):
                pass
        # A page for every call of the tool, each under its own call: the model
        # may call it more than once, and placing is what is promised, not how
        # often it is asked.
        views = await db.list_plugin_views(session.id)
        assert views
        calls = [
            m for m in await db.load_messages(session.id)
            if m.get("type") == "tool_use" and m.get("tool_name") == views[0]["tool_name"]
        ]
        assert len(calls) == len(views), (calls, views)
        for call, view in zip(calls, views, strict=True):
            assert (call.get("tool_input") or {}) == view["arguments"], (call, view)
            if backend == "claude-code":
                assert view["tool_use_id"] == call["tool_use_id"]
    finally:
        set_views(None)
        await api.stop()
        await session_manager.stop_all_held_processes()
        await remote.close()
        await db.close()


@pytest.mark.real_claude
async def test_real_claude_places_a_page_under_its_call(tmp_path, monkeypatch):
    await _placed(tmp_path, monkeypatch, "claude-code")


@pytest.mark.real_codex
async def test_real_codex_places_a_page_under_its_call(tmp_path, monkeypatch):
    await _placed(tmp_path, monkeypatch, "codex")


@pytest.mark.real_agy
async def test_real_agy_places_a_page_under_its_call(tmp_path, monkeypatch):
    await _placed(tmp_path, monkeypatch, "antigravity")


@pytest.mark.real_claude
async def test_real_claude_uses_a_server_added_by_its_address(tmp_path, monkeypatch):
    await _use(tmp_path, monkeypatch, "claude-code")


@pytest.mark.real_codex
async def test_real_codex_uses_a_server_added_by_its_address(tmp_path, monkeypatch):
    await _use(tmp_path, monkeypatch, "codex")


@pytest.mark.real_agy
async def test_real_agy_uses_a_server_added_by_its_address(tmp_path, monkeypatch):
    await _use(tmp_path, monkeypatch, "antigravity")
