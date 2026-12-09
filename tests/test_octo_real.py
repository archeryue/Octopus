"""Real-CLI tests for `octox` in a turn (octo-cli.md §7.4).

The claim is that a *model*, with nothing but its tools prompt's `octox`
paragraph to go on, finds `octox` on its PATH, runs it, and is answered as its
own session: the bearer and base URL every turn carries reach the shell, the
shim resolves, and `/api/v1/whoami` names the session the turn is in.

A real FastAPI is served on an ephemeral port carrying `/api/v1` and the MCP
mounts, as in `test_artifacts_mcp_real.py`; `callback_base` points at it
through `settings.port`.
"""

from __future__ import annotations

import glob
import json
import os

import pytest

from server import api_v1, deps
from server.config import settings
from server.database import Database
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

PROMPT = (
    "Use the `octox` command in your shell to find out which Octopus session "
    "this conversation is, then reply with just that session id."
)


async def _bootstrap(tmp_path, monkeypatch):
    # The turn must learn its identity from what Octopus injects, not from a
    # token the test runner happens to carry.
    monkeypatch.delenv("OCTO_TOKEN", raising=False)
    monkeypatch.delenv("OCTO_API_BASE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    db = Database(":memory:")
    await db.initialize()
    # `/api/v1` looks an agent up by name or id through the agents router's
    # manager (`octox ledger --agent …`, `octox agents show`); without one of
    # this database's, that answered 500 — or another test's database.
    from server.agent_manager import AgentManager
    from server.routers import agents as agents_router

    monkeypatch.setattr(agents_router, "_manager", AgentManager(db))
    deps.forget_accounts_exist()
    session_manager.sessions.clear()
    await session_manager.initialize(db)

    api = await start_callback_api(api_v1.router)
    monkeypatch.setattr(settings, "port", api.port)
    wd = str(tmp_path / "ws")
    os.makedirs(wd, exist_ok=True)

    async def teardown() -> None:
        await api.stop()
        await session_manager.stop_all_held_processes()
        await db.close()
        deps.forget_accounts_exist()

    return db, wd, teardown


async def _turn(session_id: str, prompt: str) -> None:
    async for _event in session_manager.send_message(session_id, prompt):
        pass


async def _check(db, session_id: str) -> None:
    messages = await db.load_messages(session_id)
    calls = [
        json.dumps(m.get("tool_input"))
        for m in messages
        if m.get("type") == "tool_use"
    ]
    assert any("octo" in c for c in calls), f"the model never ran octo: {calls}"
    said = " ".join(
        m["content"] if isinstance(m.get("content"), str) else json.dumps(m.get("content"))
        for m in messages
        if m.get("role") == "assistant" and m.get("type") in (None, "text", "assistant_text")
    )
    results = " ".join(
        m["content"] if isinstance(m.get("content"), str) else json.dumps(m.get("content"))
        for m in messages
        if m.get("type") == "tool_result"
    )
    # What octox answered names this session, and the model reported it.
    assert session_id in results, f"octox did not answer as this session: {results[:2000]}"
    assert session_id in said, f"the model did not report its session: {said[:2000]}"


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_knows_itself_through_octo(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await db.get_system_agent(user_id=None)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="octo", working_dir=wd
        )
        await _turn(session.id, PROMPT)
        await _check(db, session.id)
    finally:
        await teardown()


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_knows_itself_through_octo(tmp_path, monkeypatch):
    """The same in a Codex turn, learned from its own tools prompt."""
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from server.agent_manager import AgentManager

        agent = await AgentManager(db).create_agent(name="Codexy", backend="codex", user_id=None)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="octo", working_dir=wd, backend="codex"
        )
        await _turn(session.id, PROMPT)
        await _check(db, session.id)
    finally:
        await teardown()


@pytest.mark.real_agy
@pytest.mark.asyncio
async def test_real_agy_knows_itself_through_octo(tmp_path, monkeypatch):
    """The same in an Antigravity turn: `octox` through agy's `run_command`,
    signed in through a credential row as production is."""
    from tests.test_backend_antigravity_real import agy_agent

    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await agy_agent(db, monkeypatch)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="octo", working_dir=wd, backend="antigravity"
        )
        await _turn(session.id, PROMPT)
        await _check(db, session.id)
    finally:
        await teardown()
