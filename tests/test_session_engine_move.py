"""A conversation moved to another engine, in place (harness-errors.md §4.3).

Archer, 2026-12-23: "we need to support different sessions can use different
engines." The same conversation — its transcript, name, folder and the
schedules that run in it — goes on from its next turn on another engine. That
engine has none of it, so its first turn there is handed the recent history,
the way an engine that lost its own copy is.
"""

from __future__ import annotations

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from server.agent_manager import AgentManager
from server.database import Database
from server.harness.events import HarnessEvent
from server.main import app
from server.models import MessageContent, MessageRole
from server.routers import agents as agents_mod
from server.session_manager import session_manager
from tests.fake_run import FakeRunBase

HEADERS = {"Authorization": "Bearer changeme"}


@pytest.fixture
async def ctx():
    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    agents_mod.set_manager(AgentManager(db))
    seen: list[dict] = []

    async def listen(message: dict) -> None:
        seen.append(message)

    session_manager.on_broadcast("test-engine-move", listen)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        yield {"client": c, "db": db, "seen": seen}
    session_manager._broadcast_callbacks.pop("test-engine-move", None)
    await session_manager.stop_all_held_processes()
    await db.close()
    session_manager.sessions.clear()


async def _credential(db: Database, cid: str, backend: str, **kw) -> str:
    await db.save_credential(
        credential_id=cid, backend=backend, label=cid, auth_type="oauth",
        secret_encrypted="", created_at=kw.pop("created_at", "2026-12-23T00:00:00Z"),
        user_id=None,
    )
    return cid


async def _weber(db: Database) -> tuple[dict, object]:
    """An agent on Claude Code, and its conversation with a past exchange."""
    claude = await _credential(db, "claude1", "claude-code")
    agent = await AgentManager(db).create_agent(
        name="Weber", backend="claude-code", credential_id=claude, user_id=None
    )
    s = await session_manager.create_session(agent["id"], "ideas", None)
    s.claude_session_id = "claude-thread"
    s.model = "opus"
    await db.update_session_field(s.id, claude_session_id="claude-thread", model="opus")
    for role, text in ((MessageRole.user, "remember the plum tree"), (MessageRole.assistant, "noted: plum tree")):
        await session_manager._persist_message(s, MessageContent(role=role, type="text", content=text))
    return agent, s


@pytest.mark.asyncio
async def test_a_conversation_moves_in_place_and_keeps_everything_of_its_own(ctx):
    db, c = ctx["db"], ctx["client"]
    agent, s = await _weber(db)
    await _credential(db, "g1", "antigravity")
    await db.save_schedule(
        "plan", agent["id"], "daily plan", "update the plan", "2026-12-23T00:00:00Z",
        interval_seconds=86400, origin_session_id=s.id,
    )

    res = await c.patch(f"/api/sessions/{s.id}", json={"backend": "antigravity"}, headers=HEADERS)
    assert res.status_code == 200, res.text
    info = res.json()
    # The same conversation, on the new engine, on the person's sign-in for it.
    assert info["id"] == s.id and info["name"] == "ideas"
    assert info["backend"] == "antigravity" and info["credential_id"] == "g1"
    # What meant something only to the old engine is gone.
    assert info["model"] is None
    row = await db.get_session_row(s.id)
    assert row["backend"] == "antigravity" and row["claude_session_id"] is None
    assert row["engine_moved_from"] == "claude-code"
    # Its schedule still runs in it, now on the new engine.
    (sched,) = await db.load_schedules(user_id=None)
    assert sched["origin_session_id"] == s.id
    # Every tab is told.
    assert {
        "type": "session_engine_changed", "session_id": s.id, "backend": "antigravity",
        "credential_id": "g1", "previous": "claude-code",
        "can_steer": info["can_steer"], "can_fork": info["can_fork"],
    } in ctx["seen"]
    # Its agent is untouched.
    assert (await db.get_agent(agent["id"], user_id=None))["backend"] == "claude-code"


class _FakeRun(FakeRunBase):
    def __init__(self):
        self.started_prompt = None
        self.started_resume = "unset"

    async def start(self, prompt, working_dir, resume_id=None, credential=None):
        self.started_prompt = prompt
        self.started_resume = resume_id

    async def stream(self):
        yield HarnessEvent(type="session_started", session_id="agy-thread")
        yield HarnessEvent(type="text", content="the plum tree, yes")
        yield HarnessEvent(type="result", session_id="agy-thread")

    async def stop(self):
        pass

    async def interrupt(self):
        pass


@pytest.mark.asyncio
async def test_its_first_turn_there_is_handed_the_history_and_the_next_is_not(ctx, monkeypatch):
    db, c = ctx["db"], ctx["client"]
    _, s = await _weber(db)
    res = await c.patch(f"/api/sessions/{s.id}", json={"backend": "antigravity"}, headers=HEADERS)
    assert res.status_code == 200, res.text

    first = _FakeRun()
    monkeypatch.setattr(session_manager, "_make_run", lambda *a, **k: first)
    async for _ in session_manager.send_message(s.id, "what did I ask you to remember?"):
        pass
    assert first.started_resume is None
    p = first.started_prompt
    assert '<session-history origin="this-session"' in p
    assert "moved here from Claude Code" in p
    assert "remember the plum tree" in p and "noted: plum tree" in p
    # This turn's own words are the request, not part of the history.
    assert p.count("what did I ask you to remember?") == 1
    assert p.endswith("<continue-from-here>\nwhat did I ask you to remember?\n</continue-from-here>")
    # What was persisted is what the person typed.
    rows = await db.load_messages(s.id)
    assert [m["content"] for m in rows if m["role"] == "user"][-1] == "what did I ask you to remember?"
    # The new engine now holds the conversation.
    assert s.engine_moved_from is None and s.claude_session_id == "agy-thread"
    assert (await db.get_session_row(s.id))["engine_moved_from"] is None

    second = _FakeRun()
    monkeypatch.setattr(session_manager, "_make_run", lambda *a, **k: second)
    async for _ in session_manager.send_message(s.id, "and now?"):
        pass
    assert second.started_prompt == "and now?" and second.started_resume == "agy-thread"


@pytest.mark.asyncio
async def test_its_sign_in(ctx):
    """Named in the request (and it must be the new engine's); else the
    agent's, inherited, while the agent is on that engine; else the person's
    first working one; else none."""
    db, c = ctx["db"], ctx["client"]
    agent, s = await _weber(db)
    # None for Antigravity yet: the CLI's own.
    res = await c.patch(f"/api/sessions/{s.id}", json={"backend": "antigravity"}, headers=HEADERS)
    assert res.json()["credential_id"] is None
    # A dead one is passed over for a working one.
    await _credential(db, "g-dead", "antigravity", created_at="2026-12-01T00:00:00Z")
    await db.update_credential("g-dead", needs_reconnect=True)
    await _credential(db, "g-ok", "antigravity", created_at="2026-12-02T00:00:00Z")
    await c.patch(f"/api/sessions/{s.id}", json={"backend": "claude-code"}, headers=HEADERS)
    res = await c.patch(f"/api/sessions/{s.id}", json={"backend": "antigravity"}, headers=HEADERS)
    assert res.json()["credential_id"] == "g-ok"
    # Back on its agent's engine: the agent's, inherited.
    res = await c.patch(f"/api/sessions/{s.id}", json={"backend": "claude-code"}, headers=HEADERS)
    assert res.json()["credential_id"] is None
    live = session_manager.get_session(s.id, None)
    assert session_manager.effective_credential_id(live, agent) == "claude1"
    # Named: used, but only the new engine's.
    res = await c.patch(
        f"/api/sessions/{s.id}", json={"backend": "antigravity", "credential_id": "claude1"},
        headers=HEADERS,
    )
    assert res.status_code == 400
    assert (await db.get_session_row(s.id))["backend"] == "claude-code"
    res = await c.patch(
        f"/api/sessions/{s.id}", json={"backend": "antigravity", "credential_id": "g-dead"},
        headers=HEADERS,
    )
    assert res.status_code == 200 and res.json()["credential_id"] == "g-dead"


@pytest.mark.asyncio
async def test_not_while_it_is_working(ctx):
    db, c = ctx["db"], ctx["client"]
    _, s = await _weber(db)
    from server.session_manager import QueuedPrompt

    # A turn running.
    running = asyncio.get_running_loop().create_future()
    s._active_task = running
    res = await c.patch(f"/api/sessions/{s.id}", json={"backend": "antigravity"}, headers=HEADERS)
    assert res.status_code == 409, res.text
    running.cancel()
    s._active_task = None
    # One waiting.
    s._pending_queue.append(QueuedPrompt(prompt="later", attachment_ids=[]))
    res = await c.patch(f"/api/sessions/{s.id}", json={"backend": "antigravity"}, headers=HEADERS)
    assert res.status_code == 409
    assert (await db.get_session_row(s.id))["backend"] == "claude-code"


@pytest.mark.asyncio
async def test_the_same_engine_is_no_move(ctx):
    db, c = ctx["db"], ctx["client"]
    _, s = await _weber(db)
    res = await c.patch(f"/api/sessions/{s.id}", json={"backend": "claude-code"}, headers=HEADERS)
    assert res.status_code == 200
    row = await db.get_session_row(s.id)
    assert row["claude_session_id"] == "claude-thread" and row["model"] == "opus"
    assert row["engine_moved_from"] is None
    assert not any(m["type"] == "session_engine_changed" for m in ctx["seen"])


@pytest.mark.asyncio
async def test_an_engine_octopus_does_not_have_is_refused(ctx):
    db, c = ctx["db"], ctx["client"]
    _, s = await _weber(db)
    res = await c.patch(f"/api/sessions/{s.id}", json={"backend": "gpt-9"}, headers=HEADERS)
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_the_move_survives_a_restart(ctx):
    db, c = ctx["db"], ctx["client"]
    _, s = await _weber(db)
    await c.patch(f"/api/sessions/{s.id}", json={"backend": "antigravity"}, headers=HEADERS)
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    back = session_manager.get_session(s.id, None)
    assert back.backend == "antigravity" and back.engine_moved_from == "claude-code"
