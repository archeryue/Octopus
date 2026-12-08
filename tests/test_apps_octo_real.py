"""Real-CLI tests for `octox apps open` (apps-in-the-conversation.md §9,
octo-cli.md §8).

The claim is that a *model* can turn "show me my note on X in Sapphire" into a
link the conversation can draw: find the app, read the pages its
`octopus.json` declares, fill the placeholder, and run `octox apps open` — with
nothing but the `octox` guide in its system prompt and `octox --help` to go on.
What is asserted is what the card keys on: the stored call's `octox` (the
harness's reading of the shell command) and the JSON object line the command
printed into its tool_result.

A real FastAPI is served on an ephemeral port carrying `/api/v1`, as in
`test_octo_real.py`. The app row is written directly, so no build turn runs.
"""

from __future__ import annotations

import glob
import json
import os
from urllib.parse import unquote

import pytest

from server import api_v1, deps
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
    # The turn must reach Octopus with what Octopus injects, not with a token
    # the test runner happens to carry.
    monkeypatch.delenv("OCTO_TOKEN", raising=False)
    monkeypatch.delenv("OCTO_API_BASE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    db = Database(":memory:")
    await db.initialize()
    deps.forget_accounts_exist()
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

    api = await start_callback_api(api_v1.router)
    monkeypatch.setattr(settings, "port", api.port)
    wd = str(tmp_path / "ws")
    os.makedirs(wd, exist_ok=True)

    async def teardown() -> None:
        await api.stop()
        await session_manager.stop_all_held_processes()
        application_manager.shutdown()
        await db.close()
        deps.forget_accounts_exist()

    return db, wd, teardown


async def _turn(session_id: str, prompt: str) -> None:
    async for _event in session_manager.send_message(session_id, prompt):
        pass


def _printed(content) -> dict | None:
    """The JSON object `octox` printed, out of a shell tool's result — the
    last line that is one, as the card reads it (`resultBody`,
    web/src/lib/octoCall.ts): the CLI may put an exit-code line or stderr
    around it."""
    text = content if isinstance(content, str) else json.dumps(content)
    if isinstance(content, list):  # a content-block list
        text = "".join(b.get("text", "") for b in content if isinstance(b, dict))
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                body = json.loads(line)
            except ValueError:
                continue
            if isinstance(body, dict):
                return body
    return None


async def _opened_links(db, session_id: str) -> list[tuple[dict, dict]]:
    """Every `octox apps open` in this session, as `(octo, link)`: the call the
    harness recognised, and the link its output carries — what the card
    draws, joined by tool_use_id."""
    messages = await db.load_messages(session_id)
    calls = {
        m["tool_use_id"]: m["octo"]
        for m in messages
        if m.get("type") == "tool_use"
        and (m.get("octo") or {}).get("noun") == "apps"
        and m["octo"].get("verb") == "open"
    }
    opened = []
    for m in messages:
        if m.get("type") != "tool_result" or m.get("tool_use_id") not in calls:
            continue
        body = _printed(m.get("content"))
        if body and isinstance(body.get("link"), dict):
            opened.append((calls[m["tool_use_id"]], body["link"]))
    return opened


def _check(opened: list[tuple[dict, dict]], path: str) -> None:
    assert opened, "the model never opened a link with `octox apps open`"
    call, link = opened[-1]
    assert call["args"]["app"].lower() in ("sapphire", "sapph1"), call
    assert unquote(call["args"].get("target", "")) == f"#/note/{path}", call
    assert link["app"] == "sapph1"
    assert unquote(link["target"]) == f"#/note/{path}", link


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
        _check(await _opened_links(db, session.id), "projects/octopus.md")
    finally:
        await teardown()


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_links_a_note_in_an_app(tmp_path, monkeypatch):
    """The same on the other harness, learned from the same guide."""
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from server.agent_manager import AgentManager

        agent = await AgentManager(db).create_agent(name="Codexy", backend="codex", user_id=None)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="apps", working_dir=wd, backend="codex"
        )
        await _turn(
            session.id,
            "Show me my note inbox/today.md in Sapphire — give me the link card "
            "to it. Don't read or write any files.",
        )
        _check(await _opened_links(db, session.id), "inbox/today.md")
    finally:
        await teardown()
