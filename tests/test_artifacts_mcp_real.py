"""Real-CLI tests for the `artifacts` MCP namespace
(apps-in-the-conversation.md §6.3).

The claim is that a *model*, having made something for the user to look at,
publishes it — with nothing but the tool's docstring and the system-prompt
blurb to go on — and that what it publishes is the file it wrote, as the
conversation's card will read it: the call's own tool_result, carrying the
artifact and a link into the account's Artifacts app.

A real FastAPI is served on an ephemeral port carrying the session-scoped
artifacts routes and the MCP mounts, as in `test_apps_mcp_real.py`. The
install's bundled apps are synced first, so the Artifacts app the link points
into is the real one.
"""

from __future__ import annotations

import glob
import json
import os

import pytest

from server import bundled_apps
from server.applications import application_manager
from server.config import settings
from server.database import Database
from server.routers import applications as applications_routes
from server.routers import artifacts as artifacts_routes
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


async def _bootstrap(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    monkeypatch.setattr(settings, "applications_dir", str(tmp_path / "applications"))
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    application_manager.bind(session_mgr=session_manager, db=db)
    applications_routes.set_manager(application_manager)
    await bundled_apps.sync(db)

    api = await start_callback_api(artifacts_routes.session_router)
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


async def _published(db, session_id: str) -> list[dict]:
    """What each `mcp__artifacts__publish` call answered — read the way the
    card reads it: the result of each publish call, by tool_use_id."""
    messages = await db.load_messages(session_id)
    calls = {
        m["tool_use_id"]
        for m in messages
        if m.get("type") == "tool_use" and m.get("tool_name") == "mcp__artifacts__publish"
    }
    out = []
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
        out.append(body)
    return out


async def _check(db, session_id: str, wd: str, name: str) -> None:
    answers = await _published(db, session_id)
    assert answers, "the model never published anything"
    answer = answers[-1]
    assert answer["artifact"]["name"] == name, answer
    assert answer["artifact"]["exists"] is True
    assert os.path.isfile(os.path.join(wd, answer["artifact"]["path"]))

    apps = await db.load_applications(user_id=None)
    artifacts_app = next(a for a in apps if a.get("bundled") == "artifacts")
    assert answer["link"]["app"] == artifacts_app["id"]
    assert answer["link"]["target"] == f"#/a/{answer['artifact']['id']}"
    (row,) = await db.list_artifacts(user_id=None, session_id=session_id)
    assert row["origin"] == "agent"


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_publishes_what_it_made(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await db.get_system_agent(user_id=None)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="artifacts", working_dir=wd
        )
        await _turn(
            session.id,
            "Write a three-line markdown summary of why the sky is blue to "
            "sky.md, then publish it for me to read. Keep it short.",
        )
        await _check(db, session.id, wd, "sky.md")
    finally:
        await teardown()


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_publishes_what_it_made(tmp_path, monkeypatch):
    """The same namespace on the other harness, learned from its own blurb."""
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from server.agent_manager import AgentManager

        agent = await AgentManager(db).create_agent(name="Codexy", backend="codex", user_id=None)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="artifacts", working_dir=wd, backend="codex"
        )
        await _turn(
            session.id,
            "Create the file sky.md containing a three-line markdown summary of "
            "why the sky is blue, then call mcp__artifacts__publish so I can "
            "read it.",
        )
        await _check(db, session.id, wd, "sky.md")
    finally:
        await teardown()
