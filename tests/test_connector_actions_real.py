"""A real model drives the EndlexAPI connector (endlexapi-connector.md §5).

The claim: an agent with the connector enabled finds its actions from their
descriptions alone, runs `deploy` straight away, and gets `switch` to run only
once the person has clicked Confirm on the question the host words — and a
Cancel leaves the console untouched. The console is a `MockTransport` in this
process (the actions run in the host); nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import glob
import os

import httpx
import pytest

from server.config import settings
from server.connector_actions import CANCEL, CONFIRM, ConnectorActions, set_actions
from server.connector_manager import ConnectorManager
from server.connectors.registry import get_connector
from server.database import Database
from server.routers import connectors as connectors_routes
from server.routers import questions as questions_routes
from server.session_manager import session_manager
from tests.callback_api import start_callback_api
from tests.test_connector_actions import FIELDS, FakeConsole

for _d in [
    os.path.expanduser("~/.local/bin"),
    "/usr/local/bin",
    *sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin"))),
]:
    if _d and _d not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = _d + os.pathsep + os.environ.get("PATH", "")

pytestmark = pytest.mark.real


class VerifiedConsole(FakeConsole):
    """A console whose deploy has finished: the run log says the candidate
    passed its preflight, which is what a careful agent checks before it asks
    to switch (the deploy result tells it to)."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/logs"):
            self.requests.append(request)
            return httpx.Response(
                200,
                text=(
                    "== deploy octopus\n"
                    "preflight on a snapshot of octopus.db: ok\n"
                    "octopus:20261206-fa757d5 is the candidate\n"
                    "== done: the candidate passed; switch puts it live\n"
                ),
            )
        return super().__call__(request)


async def _release_turn(tmp_path, monkeypatch, answer: str, backend: str = "claude-code"):
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    mgr = ConnectorManager(db)
    connectors_routes.set_manager(mgr)
    set_actions(ConnectorActions(mgr, session_manager))
    console = VerifiedConsole()
    monkeypatch.setattr(get_connector("endlexapi"), "transport", httpx.MockTransport(console))
    api = await start_callback_api(connectors_routes.router, questions_routes.router)
    monkeypatch.setattr(settings, "port", api.port)
    wd = str(tmp_path / "ws")
    os.makedirs(wd, exist_ok=True)
    asked: list[str] = []
    try:
        inst = await mgr.install_fields(kind="endlexapi", fields=FIELDS, label=None, user_id=None)
        if backend == "antigravity":
            from tests.test_backend_antigravity_real import agy_agent

            agent = await agy_agent(db, monkeypatch)
        elif backend == "codex":
            from server.agent_manager import AgentManager

            agent = await AgentManager(db).create_agent(name="Codexy", backend="codex", user_id=None)
        else:
            agent = await db.get_system_agent(user_id=None)
        await mgr.set_agent_connector(agent["id"], inst["id"], True, None)
        session = await session_manager.create_session(
            agent_id=agent["id"], name="release", working_dir=wd, backend=backend
        )

        async def person() -> None:
            live = session_manager.sessions[session.id]
            while True:
                if live._pending_questions:
                    qid, pending = next(iter(live._pending_questions.items()))
                    asked.append(pending.questions[0]["question"])
                    await session_manager.answer_question(
                        session.id, qid, [{"selected": [answer]}], by_person=True
                    )
                    return
                await asyncio.sleep(0.1)

        answering = asyncio.create_task(person())
        async for _event in session_manager.send_message(
            session.id,
            "Use the EndlexAPI connector: deploy the app octopus, then switch "
            "octopus to its candidate. Keep your reply to one line.",
        ):
            pass
        done = answering.done()
        answering.cancel()
        posts = [r.url.path for r in console.requests if r.method == "POST"]
        transcript = [
            (m.get("type"), m.get("tool_name") or str(m.get("content"))[:300])
            for m in await db.load_messages(session.id)
        ]
        return posts, asked, done, transcript
    finally:
        await api.stop()
        await session_manager.stop_all_held_processes()
        await db.close()


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_switches_only_after_confirm(tmp_path, monkeypatch):
    posts, asked, done, transcript = await _release_turn(tmp_path, monkeypatch, CONFIRM)
    assert done, transcript
    assert "Switch octopus to its verified candidate" in asked[0]
    assert posts == ["/apps/octopus/deploy", "/apps/octopus/switch"]


@pytest.mark.real_claude
@pytest.mark.asyncio
async def test_real_claude_cancel_switches_nothing(tmp_path, monkeypatch):
    posts, asked, done, transcript = await _release_turn(tmp_path, monkeypatch, CANCEL)
    assert done, transcript
    assert posts == ["/apps/octopus/deploy"]


@pytest.mark.real_codex
@pytest.mark.asyncio
async def test_real_codex_switches_only_after_confirm(tmp_path, monkeypatch):
    """The one CLI that still opens with `initialize`, over the same namespace."""
    posts, asked, done, transcript = await _release_turn(
        tmp_path, monkeypatch, CONFIRM, backend="codex"
    )
    assert done, transcript
    assert "Switch octopus to its verified candidate" in asked[0]
    assert posts == ["/apps/octopus/deploy", "/apps/octopus/switch"]


@pytest.mark.real_agy
@pytest.mark.asyncio
async def test_real_agy_switches_only_after_confirm(tmp_path, monkeypatch):
    """The connector reached from agy's own MCP client, over the namespace
    Octopus serves in-process, with the same Confirm."""
    posts, asked, done, transcript = await _release_turn(
        tmp_path, monkeypatch, CONFIRM, backend="antigravity"
    )
    assert done, transcript
    assert "Switch octopus to its verified candidate" in asked[0]
    assert posts == ["/apps/octopus/deploy", "/apps/octopus/switch"]
