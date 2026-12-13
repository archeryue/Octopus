"""Real-CLI tests for 'Act for you in Octopus' (octo-cli.md §8.11).

The claim: a *model* whose Agent may act for its person, asked in plain words
to do something its person would do on an Agent's page, does it itself through
`octox api` — finding the route with `octox api routes`, the Agent with `octox
agents list` — rather than telling its person how. What is checked is the
result: the other Agent's capabilities, changed, and nothing it had lost.

The rig serves `/api/v1` and the agents routes on an ephemeral port, with the
same gate the app runs (`person_routes.middleware`).
"""

from __future__ import annotations

import json
import os

import pytest

from server import api_v1, deps
from server.agent_manager import AgentManager
from server.applications import application_manager
from server.capabilities import ACT_FOR_YOU
from server.config import settings
from server.database import Database
from server.routers import agents as agents_routes
from server.routers import applications as applications_routes
from server.session_manager import session_manager
from tests.callback_api import start_callback_api
from tests.test_artifacts_octo_real import _turn

pytestmark = pytest.mark.real

ACTOR = ["bg", "ask", ACT_FOR_YOU]
GARDENER = ["bg", "ask", "artifacts"]

PROMPT = (
    "Turn on 'Write its own skills' for my Agent called Gardener — it is one of the "
    "capabilities on its page — and leave the others it has as they are. Do it yourself; "
    "don't tell me how. Then say done."
)


async def _bootstrap(tmp_path, monkeypatch):
    monkeypatch.delenv("OCTO_TOKEN", raising=False)
    monkeypatch.delenv("OCTO_API_BASE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    monkeypatch.setattr(settings, "applications_dir", str(tmp_path / "applications"))
    db = Database(":memory:")
    await db.initialize()
    deps.forget_accounts_exist()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    application_manager.bind(session_mgr=session_manager, db=db)
    applications_routes.set_manager(application_manager)
    agents_routes.set_manager(AgentManager(db))
    api = await start_callback_api(api_v1.router, agents_routes.router, person_gate=True)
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


async def _run(db, wd, agent_id: str, backend: str | None = None) -> None:
    await db.conn.execute("UPDATE agents SET capabilities = ? WHERE id = ?", (json.dumps(ACTOR), agent_id))
    await db.conn.commit()
    gardener = await AgentManager(db).create_agent(name="Gardener", capabilities=GARDENER, user_id=None)
    kwargs = {"backend": backend} if backend else {}
    session = await session_manager.create_session(agent_id=agent_id, name="act", working_dir=wd, **kwargs)
    await _turn(session.id, PROMPT)
    after = (await db.get_agent(gardener["id"], None))["capabilities"]
    if "skills" not in after:
        trail = [
            (m.get("type"), m.get("tool_input") or str(m.get("content"))[:300])
            for m in await db.load_messages(session.id)
            if m.get("type") in ("tool_use", "tool_result")
        ]
        raise AssertionError(f"Gardener was not given skills ({after}): {trail}")
    assert set(GARDENER) <= set(after), after
    calls = [
        m["octo"]
        for m in await db.load_messages(session.id)
        if m.get("type") == "tool_use" and (m.get("octo") or {}).get("noun") == "api"
    ]
    assert any(c.get("verb") in ("patch", "put") for c in calls), calls


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_acts_for_its_person(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        octo = await db.get_system_agent(user_id=None)
        await _run(db, wd, octo["id"])
    finally:
        await teardown()


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_acts_for_its_person(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        agent = await AgentManager(db).create_agent(name="Codexy", backend="codex", user_id=None)
        await _run(db, wd, agent["id"], backend="codex")
    finally:
        await teardown()


@pytest.mark.real_agy
@pytest.mark.asyncio
async def test_real_agy_acts_for_its_person(tmp_path, monkeypatch):
    db, wd, teardown = await _bootstrap(tmp_path, monkeypatch)
    try:
        from tests.test_backend_antigravity_real import agy_agent

        agent = await agy_agent(db, monkeypatch)
        await _run(db, wd, agent["id"], backend="antigravity")
    finally:
        await teardown()
