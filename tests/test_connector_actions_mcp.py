"""The `actions` MCP namespace end to end (endlexapi-connector.md §4–§5): a tool
body, served by a live host on loopback, lists an installation's actions,
runs one, and — for a `confirm` action — asks, waits for the person and only
then runs. The console is a `MockTransport`; nothing leaves the machine.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from server.agent_manager import AgentManager
from server.config import settings
from server.connector_actions import CANCEL, CONFIRM, ConnectorActions, set_actions
from server.connector_manager import ConnectorManager
from server.connectors.registry import get_connector
from server.database import Database
from server.mcp_identity import McpScope, reset_current_scope, set_current_scope
from server.mcp_servers.connectors import actions as actions_ns
from server.routers import connectors as connectors_routes
from server.routers import questions as questions_routes
from server.session_manager import session_manager
from tests.callback_api import start_callback_api
from tests.test_connector_actions import FIELDS, FakeConsole


@pytest.fixture
async def host(monkeypatch, tmp_path):
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    mgr = ConnectorManager(db)
    connectors_routes.set_manager(mgr)
    set_actions(ConnectorActions(mgr, session_manager))
    console = FakeConsole()
    monkeypatch.setattr(get_connector("endlexapi"), "transport", httpx.MockTransport(console))
    inst = await mgr.install_fields(kind="endlexapi", fields=FIELDS, label=None, user_id=None)
    agent = await AgentManager(db).create_agent(name="Releaser", user_id=None)
    session = await session_manager.create_session(agent["id"], name="Releaser", working_dir=str(tmp_path))
    api = await start_callback_api(connectors_routes.router, questions_routes.router, mcp=False)
    monkeypatch.setattr(settings, "port", api.port)
    token = set_current_scope(McpScope(session.id, inst["id"], None, expires_at=2**40))
    try:
        yield session.id, inst["id"], console
    finally:
        reset_current_scope(token)
        await api.stop()
        await db.close()


async def _answer_when_asked(sid: str, answer: dict, *, by_person: bool = True) -> None:
    session = session_manager.sessions[sid]
    for _ in range(200):
        if session._pending_questions:
            qid = next(iter(session._pending_questions))
            await session_manager.answer_question(sid, qid, [answer], by_person=by_person)
            return
        await asyncio.sleep(0.02)
    raise AssertionError("no confirmation was asked")


async def test_list_tools_comes_from_the_installation(host):
    tools = await actions_ns.mcp.list_tools()
    names = [t.name for t in tools]
    assert names == ["list_apps", "versions", "logs", "deploy", "switch", "rollback"]
    switch = next(t for t in tools if t.name == "switch")
    assert "confirm" in switch.description
    assert switch.input_schema["required"] == ["app"]


async def test_an_unconfirmed_action_runs_straight_away(host):
    sid, _iid, console = host
    text = await actions_ns.call_action("deploy", {"app": "octopus"})
    assert "run_id 20261206T000000.000-deploy" in text
    assert console.requests[-1].url.path == "/apps/octopus/deploy"
    assert not session_manager.sessions[sid]._pending_questions


async def test_switch_waits_for_the_person_and_then_runs(host):
    sid, _iid, console = host
    answering = asyncio.create_task(_answer_when_asked(sid, {"selected": [CONFIRM]}))
    text = await actions_ns.call_action("switch", {"app": "octopus"})
    await answering
    assert "run_id 20261206T000000.000-switch" in text
    assert [r.url.path for r in console.requests if r.method == "POST"] == ["/apps/octopus/switch"]


@pytest.mark.parametrize(
    ("answer", "by_person"),
    [({"selected": [CANCEL]}, True), ({"text": "Confirm"}, True), ({"selected": [CONFIRM]}, False)],
)
async def test_switch_without_a_person_s_yes_does_nothing(host, answer, by_person):
    sid, _iid, console = host
    answering = asyncio.create_task(_answer_when_asked(sid, answer, by_person=by_person))
    text = await actions_ns.call_action("switch", {"app": "octopus"})
    await answering
    assert text.startswith("Error (403)") and "Nothing was done" in text
    assert not [r for r in console.requests if r.method == "POST"]


async def test_an_unknown_action_says_so(host):
    assert "no action" in await actions_ns.call_action("explode", {})


# --- a Confirm that can no longer be given ------------------------------------
#
# 2026-12-08: two `switch` calls whose CLI gave up on them (its 300 s MCP
# timeout) kept long-polling their Confirm on the server for up to 35 minutes,
# with the form still live. Pressing one would have run a switch the model had
# already been told failed; and one such poll, open at SIGTERM, held the
# process's exit until `docker stop` SIGKILLed it.


async def _asked(sid: str) -> str:
    session = session_manager.sessions[sid]
    for _ in range(200):
        if session._pending_questions:
            return next(iter(session._pending_questions))
        await asyncio.sleep(0.02)
    raise AssertionError("no confirmation was asked")


async def test_a_withdrawn_confirmation_ends_the_call_and_runs_nothing(host):
    from server.sessions.base import WITHDRAWN_TURN_ENDED

    sid, _iid, console = host
    call = asyncio.create_task(actions_ns.call_action("switch", {"app": "octopus"}))
    qid = await _asked(sid)
    session = session_manager.sessions[sid]
    await session_manager._withdraw_questions(session, WITHDRAWN_TURN_ENDED, blocking_only=True)
    # At once — not at the end of the 60 s poll it was parked in.
    text = await asyncio.wait_for(call, timeout=5)
    assert text == (
        f"Error: the confirmation was withdrawn: {WITHDRAWN_TURN_ENDED}. Nothing was done."
    )
    # The stale form's Confirm lands on nothing, and nothing ran.
    assert await session_manager.answer_question(sid, qid, [{"selected": [CONFIRM]}], by_person=True) is False
    assert not [r for r in console.requests if r.method == "POST"]


async def test_a_restart_ends_the_call_and_runs_nothing(host):
    from server.instance import instance

    sid, _iid, console = host
    call = asyncio.create_task(actions_ns.call_action("switch", {"app": "octopus"}))
    await _asked(sid)
    try:
        instance.mark_stopping()
        text = await asyncio.wait_for(call, timeout=5)
    finally:
        instance.reset()
    assert text.startswith("Error: Octopus restarted before the confirmation was answered.")
    assert "Nothing was done" in text
    assert not [r for r in console.requests if r.method == "POST"]
