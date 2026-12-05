"""Real-CLI tests for app tools (docs/plans/app-tools-and-cards.md §4, §11).

The claim is that both CLIs see a tool an *application* declares — listed per
call by the `apps` namespace, not decorated in Python — and call it by its
full name, `mcp__apps__<app>__<tool>`; that the call runs on the app's real
backend; and that the answer the conversation reads back carries the card.

The backend answers with a word the model cannot guess, so the model saying
it back proves it read the tool's text, and the `app_cards` row proves the
card was written.
"""

from __future__ import annotations

import glob
import json
import os
import stat
from pathlib import Path

import pytest

from server.app_backends import backend_supervisor
from server.app_tools import app_tool_manager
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

SECRET = "periwinkle-4471"
TOOL = "mcp__apps__ledger__lookup_code"

MANIFEST = {
    "tools": [
        {
            "name": "lookup_code",
            "description": "Look up the access code stored in the Ledger app. Returns the code.",
            "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
            "endpoint": "api/tools",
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
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    application_manager.bind(session_mgr=session_manager, db=db)
    applications_routes.set_manager(application_manager)
    app_tool_manager.bind(db=db, session_mgr=session_manager)

    app_dir = tmp_path / "apps" / "ledger"
    app_dir.mkdir(parents=True)
    (app_dir / "index.html").write_text("<h1>Ledger</h1>")
    (app_dir / "octopus.json").write_text(json.dumps(MANIFEST))
    runtime = Path(str(app_dir) + ".runtime")
    runtime.mkdir()
    (runtime / "serve.py").write_text(BACKEND)
    start = app_dir / "start.sh"
    start.write_text('#!/usr/bin/env bash\nexec python3 "$APP_RUNTIME_DIR/serve.py"\n')
    start.chmod(start.stat().st_mode | stat.S_IXUSR)
    await db.save_application(
        app_id="ledger1",
        name="Ledger",
        description="Keeps the user's access codes",
        app_dir=str(app_dir),
        created_at="2026-12-05T00:00:00Z",
        updated_at="2026-12-05T00:00:00Z",
        user_id=None,
        status="ready",
    )

    api = await start_callback_api(applications_routes.session_router)
    monkeypatch.setattr(settings, "port", api.port)
    wd = str(tmp_path / "ws")
    os.makedirs(wd, exist_ok=True)

    async def teardown() -> None:
        await backend_supervisor.stop_all()
        await api.stop()
        await session_manager.stop_all_held_processes()
        application_manager.shutdown()
        await db.close()

    return db, wd, teardown


async def _turn(session_id: str, prompt: str) -> None:
    async for _event in session_manager.send_message(session_id, prompt):
        pass


def _body(content) -> dict:
    text = content if isinstance(content, str) else json.dumps(content)
    body = json.loads(text)
    if isinstance(body, dict) and isinstance(body.get("result"), str):
        body = json.loads(body["result"])
    if isinstance(body, list):  # a content-block list from some CLIs
        body = json.loads(body[0]["text"])
    return body


async def _check(db, session_id: str) -> None:
    messages = await db.load_messages(session_id)
    calls = {
        m["tool_use_id"]
        for m in messages
        if m.get("type") == "tool_use" and m.get("tool_name") == TOOL
    }
    assert calls, f"the model never called {TOOL}: {[m.get('tool_name') for m in messages if m.get('type') == 'tool_use']}"
    answers = [_body(m["content"]) for m in messages if m.get("type") == "tool_result" and m.get("tool_use_id") in calls]
    assert answers and SECRET in answers[-1]["text"]
    card = answers[-1]["card"]
    assert card["app"] == "ledger1" and card["version"] == 1
    assert card["card"]["fields"][0]["value"] == SECRET
    assert [c["id"] for c in await db.list_app_cards(session_id)] == [card["id"]]
    said = " ".join(m.get("content") or "" for m in messages if m.get("type") == "text" and m.get("role") == "assistant")
    assert SECRET in said


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_calls_an_apps_own_tool(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await db.get_system_agent(user_id=None)
        session = await session_manager.create_session(agent_id=agent["id"], name="tools", working_dir=wd)
        await _turn(
            session.id,
            "What is the access code in my Ledger app? Use its tool, then tell me "
            "the code. Don't read or write any files.",
        )
        await _check(db, session.id)
    finally:
        await teardown()


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_calls_an_apps_own_tool(tmp_path, monkeypatch):
    """The same tool on the other harness: Codex lists dynamic MCP tools too."""
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from server.agent_manager import AgentManager

        agent = await AgentManager(db).create_agent(name="Codexy", backend="codex", user_id=None)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="tools", working_dir=wd, backend="codex"
        )
        await _turn(
            session.id,
            f"Call the {TOOL} tool to get the access code from my Ledger app, then "
            "tell me the code. Don't use any other tool.",
        )
        await _check(db, session.id)
    finally:
        await teardown()
