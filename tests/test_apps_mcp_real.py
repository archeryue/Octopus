"""Real-CLI tests for the `apps` MCP namespace (apps-in-the-conversation.md §9).

The claim is that a *model* can turn "show me my note on X in Sapphire" into a
link the conversation can draw: find the app, read the pages its
`octopus.json` declares, fill the placeholder, and call `mcp__apps__open` —
with nothing but the tools' docstrings and the system-prompt blurb to go on.
What is asserted is the call's own tool_result, which is what the card reads.

A real FastAPI is served on an ephemeral port carrying the session-scoped apps
routes and the MCP mounts, as in `test_schedule_mcp_real.py`. The app row is
written directly, so no build turn runs.
"""

from __future__ import annotations

import glob
import json
import os
from urllib.parse import unquote

import pytest

from server.applications import application_manager
from server.config import settings
from server.database import Database
from server.routers import applications as applications_routes
from server.session_manager import session_manager
from tests.callback_api import start_callback_api

for _d in [
    os.path.expanduser("~/.local/bin"),
    "/usr/local/bin",
    *sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin"))),
]:
    if _d and _d not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = _d + os.pathsep + os.environ.get("PATH", "")

pytestmark = pytest.mark.real

MANIFEST = {
    "links": [{"target": "#/note/{path}", "describe": "A note, by its vault path (e.g. inbox/today.md)"}],
    "navigate": "hash",
}


async def _bootstrap(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    application_manager.bind(session_mgr=session_manager, db=db)
    applications_routes.set_manager(application_manager)

    app_dir = tmp_path / "apps" / "sapphire"
    app_dir.mkdir(parents=True)
    (app_dir / "index.html").write_text("<h1>Sapphire</h1>")
    (app_dir / "octopus.json").write_text(json.dumps(MANIFEST))
    await db.save_application(
        app_id="sapph1",
        name="Sapphire",
        description="The user's notes vault",
        app_dir=str(app_dir),
        created_at="2026-11-30T00:00:00Z",
        updated_at="2026-11-30T00:00:00Z",
        user_id=None,
        status="ready",
    )

    api = await start_callback_api(applications_routes.session_router)
    monkeypatch.setattr(settings, "port", api.port)
    wd = str(tmp_path / "ws")
    os.makedirs(wd, exist_ok=True)

    async def teardown() -> None:
        await api.stop()
        await session_manager.stop_all_held_processes()
        application_manager.shutdown()
        await db.close()

    return db, wd, teardown


async def _turn(session_id: str, prompt: str) -> None:
    async for _event in session_manager.send_message(session_id, prompt):
        pass


async def _opened_links(db, session_id: str) -> list[dict]:
    """Every link `mcp__apps__open` answered with in this session — read the
    way the card reads it: the result of each open call, by tool_use_id."""
    messages = await db.load_messages(session_id)
    calls = {
        m["tool_use_id"]
        for m in messages
        if m.get("type") == "tool_use" and m.get("tool_name") == "mcp__apps__open"
    }
    links = []
    for m in messages:
        if m.get("type") != "tool_result" or m.get("tool_use_id") not in calls:
            continue
        content = m.get("content")
        text = content if isinstance(content, str) else json.dumps(content)
        body = json.loads(text)
        if isinstance(body, dict) and isinstance(body.get("result"), str):
            body = json.loads(body["result"])
        if isinstance(body, list):  # a content-block list from some CLIs
            body = json.loads(body[0]["text"])
        links.append(body["link"])
    return links


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_links_a_note_in_an_app(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await db.get_system_agent(user_id=None)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="apps", working_dir=wd
        )
        await _turn(
            session.id,
            "Show me my note projects/octopus.md in Sapphire — give me the link "
            "card to it. Don't read or write any files.",
        )
        links = await _opened_links(db, session.id)
        assert links, "the model never opened a link"
        link = links[-1]
        assert link["app"] == "sapph1"
        assert unquote(link["target"]) == "#/note/projects/octopus.md", link
    finally:
        await teardown()


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_links_a_note_in_an_app(tmp_path, monkeypatch):
    """The same namespace on the other harness, learned from its own blurb."""
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from server.agent_manager import AgentManager

        agent = await AgentManager(db).create_agent(name="Codexy", backend="codex", user_id=None)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="apps", working_dir=wd, backend="codex"
        )
        await _turn(
            session.id,
            "Call mcp__apps__list, then mcp__apps__open to give me a link to my "
            "note inbox/today.md in Sapphire. Don't use any other tool.",
        )
        links = await _opened_links(db, session.id)
        assert links, "the model never opened a link"
        assert links[-1]["app"] == "sapph1"
        assert unquote(links[-1]["target"]) == "#/note/inbox/today.md", links[-1]
    finally:
        await teardown()
