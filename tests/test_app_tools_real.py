"""Real-CLI tests for app tools (docs/plans/app-tools-and-cards.md §4, §11;
octo-cli.md §8).

The claim is that a model on either CLI finds a tool an *application*
declares — `octox apps list` / `octox apps tools` show it, read live from the
app's `octopus.json` — and runs it with `octox apps call <app> <tool>`; that the
call runs on the app's real backend; and that the answer the conversation
reads back carries the card.

The backend answers with a word the model cannot guess, so the model saying
it back proves it read the tool's text, and the `app_cards` row proves the
card was written. The app is called Keyring rather than anything that sounds
like an Octopus noun, so finding it is the test and not a guess.
"""

from __future__ import annotations

import glob
import json
import os
import re
import stat
from pathlib import Path

import pytest

from server import api_v1, deps
from server.app_backends import backend_supervisor
from server.app_tools import app_tool_manager
from server.applications import application_manager
from server.config import settings
from server.connector_manager import ConnectorManager
from server.database import Database
from server.plugin_views import PluginViews, set_views
from server.routers import applications as applications_routes
from server.routers import connectors as connectors_routes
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

SECRET = "periwinkle-4471"

MANIFEST = {
    "tools": [
        {
            "name": "lookup_code",
            "description": "Look up the access code stored in the Keyring app. Returns the code.",
            "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
            "endpoint": "api/tools",
            # And a page (plugins.md §3): kept as a view, named in the answer,
            # which is how the conversation finds the shell call to put it under.
            "view": {"page": "plugins/code.html"},
        }
    ]
}

BACKEND = f'''
import json, os
from http.server import BaseHTTPRequestHandler, HTTPServer

class H(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length") or 0))
        ok = self.headers.get("x-octopus-app-token") == os.environ["OCTOPUS_APP_TOKEN"]
        body = {{"text": "The access code is {SECRET}." if ok else "Error: bad token",
                 "card": {{"layout": "summary", "title": "Access code",
                          "fields": [{{"label": "Code", "value": "{SECRET}"}}]}}}}
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass

HTTPServer(("127.0.0.1", int(os.environ["PORT"])), H).serve_forever()
'''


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
    app_tool_manager.bind(db=db, session_mgr=session_manager)
    set_views(PluginViews(connectors_routes.set_manager(ConnectorManager(db)), session_manager))

    app_dir = tmp_path / "apps" / "keyring"
    app_dir.mkdir(parents=True)
    (app_dir / "index.html").write_text("<h1>Keyring</h1>")
    (app_dir / "plugins").mkdir()
    (app_dir / "plugins" / "code.html").write_text("<p>The code</p>")
    (app_dir / "octopus.json").write_text(json.dumps(MANIFEST))
    runtime = Path(str(app_dir) + ".runtime")
    runtime.mkdir()
    (runtime / "serve.py").write_text(BACKEND)
    start = app_dir / "start.sh"
    start.write_text('#!/usr/bin/env bash\nexec python3 "$APP_RUNTIME_DIR/serve.py"\n')
    start.chmod(start.stat().st_mode | stat.S_IXUSR)
    await db.save_application(
        app_id="keyring1",
        name="Keyring",
        description="Keeps the user's access codes",
        app_dir=str(app_dir),
        created_at="2026-12-05T00:00:00Z",
        updated_at="2026-12-05T00:00:00Z",
        user_id=None,
        status="ready",
    )

    api = await start_callback_api(api_v1.router)
    monkeypatch.setattr(settings, "port", api.port)
    wd = str(tmp_path / "ws")
    os.makedirs(wd, exist_ok=True)

    async def teardown() -> None:
        set_views(None)
        await backend_supervisor.stop_all()
        await api.stop()
        await session_manager.stop_all_held_processes()
        application_manager.shutdown()
        await db.close()
        deps.forget_accounts_exist()

    return db, wd, teardown


async def _turn(session_id: str, prompt: str) -> None:
    async for _event in session_manager.send_message(session_id, prompt):
        pass


def _text_of(content) -> str:
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content if isinstance(b, dict))
    return content if isinstance(content, str) else json.dumps(content)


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


async def _check(db, session_id: str) -> None:
    messages = await db.load_messages(session_id)
    calls = {
        m["tool_use_id"]: m["octo"]
        for m in messages
        if m.get("type") == "tool_use"
        and (m.get("octo") or {}).get("noun") == "apps"
        and m["octo"].get("verb") == "call"
    }
    assert calls, "the model never ran a recognised `octox apps call`: " + str(
        [m.get("tool_input") for m in messages if m.get("type") == "tool_use"]
    )
    answers = [
        (calls[m["tool_use_id"]], _printed(m["content"]))
        for m in messages
        if m.get("type") == "tool_result" and m.get("tool_use_id") in calls
    ]
    answers = [(c, a) for c, a in answers if a and "card" in a]
    assert answers, "no `octox apps call` printed the tool's answer"
    call, answer = answers[-1]
    # What the card keys on: the app and tool the harness read off the command.
    assert call["args"]["tool"] in ("lookup_code", "keyring__lookup_code"), call
    assert call["args"]["app"].lower() in ("keyring", "keyring1"), call
    assert SECRET in answer["text"]
    card = answer["card"]
    assert card["app"] == "keyring1" and card["version"] == 1
    assert card["card"]["fields"][0]["value"] == SECRET
    assert [c["id"] for c in await db.list_app_cards(session_id)] == [card["id"]]
    said = " ".join(m.get("content") or "" for m in messages if m.get("type") == "text" and m.get("role") == "assistant")
    assert SECRET in said
    # The page the tool comes with: kept, named in the answer, and found in the
    # call's own result as the conversation reads it (`lib/pluginViews.ts`).
    [view] = await db.list_plugin_views(session_id)
    assert answer["view"] == view["id"] and view["provider"] == "application"
    named = [
        m["tool_use_id"]
        for m in messages
        if m.get("type") == "tool_result" and m.get("tool_use_id") in calls
        and view["id"] in re.findall(r'"view":\s*"([0-9a-f]{16})"', _text_of(m["content"]))
    ]
    assert named, "no `octox apps call` result names its page"


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_calls_an_apps_own_tool(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await db.get_system_agent(user_id=None)
        session = await session_manager.create_session(agent_id=agent["id"], name="tools", working_dir=wd)
        await _turn(
            session.id,
            "What is the access code in my Keyring app? Use its tool, then tell me "
            "the code. Don't read or write any files.",
        )
        await _check(db, session.id)
    finally:
        await teardown()


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_calls_an_apps_own_tool(tmp_path, monkeypatch):
    """The same tool on the other harness, found through the same `octox`."""
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from server.agent_manager import AgentManager

        agent = await AgentManager(db).create_agent(name="Codexy", backend="codex", user_id=None)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="tools", working_dir=wd, backend="codex"
        )
        await _turn(
            session.id,
            "What is the access code in my Keyring app? Use its tool, then tell me "
            "the code. Don't read or write any files.",
        )
        await _check(db, session.id)
    finally:
        await teardown()


@pytest.mark.real_agy
@pytest.mark.asyncio
async def test_real_agy_calls_an_apps_own_tool(tmp_path, monkeypatch):
    """And on Antigravity: its shell call's result names the page too."""
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from tests.test_backend_antigravity_real import agy_agent

        agent = await agy_agent(db, monkeypatch)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="tools", working_dir=wd, backend="antigravity"
        )
        await _turn(
            session.id,
            "What is the access code in my Keyring app? Use its tool, then tell me "
            "the code. Don't read or write any files.",
        )
        await _check(db, session.id)
    finally:
        await teardown()
