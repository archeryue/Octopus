"""A message sent on a weak network (interaction-review.md §1.1): the browser
gives it an id, Octopus says it got it, a repeat of it starts nothing, and the
events that show it carry the id so the message the browser drew at once
becomes the one Octopus has."""

from __future__ import annotations

import asyncio

import pytest

from server.database import Database
from server.routers.ws import handle_client_message
from server.session_manager import SessionManager

pytestmark = pytest.mark.asyncio

CID = "c-1a2b3c4d5e6f"


@pytest.fixture
async def env():
    mgr = SessionManager()
    db = Database(":memory:")
    await db.initialize()
    await mgr.initialize(db)
    frames: list[dict] = []

    async def heard(message: dict) -> None:
        frames.append(message)

    mgr.on_broadcast("test-client-messages", heard)
    agent = await db.get_system_agent(user_id=None)
    session = await mgr.create_session(agent["id"], "weak network", None)
    try:
        yield mgr, db, session, frames
    finally:
        mgr.remove_broadcast("test-client-messages")
        await mgr.stop_all_held_processes()
        await db.close()


async def _quiet_backend(session, prompt):
    """A turn whose engine says nothing: what is under test is broadcast before it."""
    if False:
        yield {}


async def _idle(session) -> None:
    for _ in range(200):
        if session._active_task is None or session._active_task.done():
            return
        await asyncio.sleep(0.01)


async def test_a_message_is_acknowledged_and_shown_under_its_own_id(env):
    mgr, db, session, frames = env
    mgr._run_backend = _quiet_backend  # type: ignore[method-assign]
    told: list[dict] = []

    async def send(frame: dict) -> None:
        told.append(frame)

    await handle_client_message(
        mgr, None, {"type": "send_message", "session_id": session.id, "content": "hello", "client_id": CID}, send
    )
    assert told == [{"type": "message_received", "session_id": session.id, "client_id": CID}]
    await _idle(session)
    [shown] = [f for f in frames if f.get("type") == "user_message"]
    assert shown["client_id"] == CID and shown["content"] == "hello"


async def test_a_message_sent_again_starts_no_second_turn(env):
    """Its answer was lost, not the message: the browser sends it again."""
    mgr, db, session, frames = env
    started: list[str] = []

    async def start_message(session_id, prompt, **kw):
        started.append(prompt)

    mgr.start_message = start_message  # type: ignore[method-assign]
    told: list[dict] = []

    async def send(frame: dict) -> None:
        told.append(frame)

    message = {"type": "send_message", "session_id": session.id, "content": "hello", "client_id": CID}
    await handle_client_message(mgr, None, message, send)
    await handle_client_message(mgr, None, message, send)
    assert started == ["hello"]
    assert told[1] == {"type": "message_received", "session_id": session.id, "client_id": CID, "duplicate": True}
    # Another message is its own.
    await handle_client_message(mgr, None, {**message, "client_id": "c-another-one"}, send)
    assert started == ["hello", "hello"]


async def test_a_refused_message_may_be_sent_again(env):
    """Refused, it was not taken: the person's Retry is not a duplicate."""
    mgr, db, session, frames = env
    calls = {"n": 0}

    async def start_message(session_id, prompt, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("Session is busy (forking)")

    mgr.start_message = start_message  # type: ignore[method-assign]
    told: list[dict] = []

    async def send(frame: dict) -> None:
        told.append(frame)

    message = {"type": "send_message", "session_id": session.id, "content": "hello", "client_id": CID}
    await handle_client_message(mgr, None, message, send)
    assert told[0]["type"] == "error" and told[0]["client_id"] == CID
    await handle_client_message(mgr, None, message, send)
    assert calls["n"] == 2 and told[1] == {"type": "message_received", "session_id": session.id, "client_id": CID}


async def test_a_queued_message_carries_its_id(env):
    """Behind a running turn it waits, and the browser still knows it as its own."""
    mgr, db, session, frames = env
    session._active_task = asyncio.get_running_loop().create_future()  # a turn running
    try:
        await mgr.start_message(session.id, "after that", client_id=CID)
        [queued] = [f for f in frames if f.get("type") == "queued"]
        assert queued["client_id"] == CID
        assert session._pending_queue[0].client_id == CID
    finally:
        session._active_task.cancel()
        session._active_task = None
        session._pending_queue.clear()


async def test_an_id_that_is_not_one_is_ignored(env):
    mgr, db, session, frames = env
    seen: list[str | None] = []

    async def start_message(session_id, prompt, **kw):
        seen.append(kw.get("client_id"))

    mgr.start_message = start_message  # type: ignore[method-assign]
    told: list[dict] = []

    async def send(frame: dict) -> None:
        told.append(frame)

    await handle_client_message(
        mgr, None, {"type": "send_message", "session_id": session.id, "content": "x", "client_id": "<script>"}, send
    )
    assert seen == [None] and told == []


async def test_ids_are_kept_a_week(env):
    mgr, db, session, frames = env
    assert await db.claim_client_message(session.id, CID) is True
    assert await db.claim_client_message(session.id, CID) is False
    await db.conn.execute("UPDATE client_messages SET created_at = '2000-01-01T00:00:00+00:00'")
    await db.conn.commit()
    # An old one is let go when the next is claimed.
    assert await db.claim_client_message(session.id, "c-something-else") is True
    assert await db.claim_client_message(session.id, CID) is True


async def test_a_reloaded_browser_asks_which_it_sent(env):
    """It reloaded before hearing back: Octopus says which it has."""
    from httpx import ASGITransport, AsyncClient

    from server.deps import get_session_manager
    from server.main import app

    mgr, db, session, frames = env
    await db.claim_client_message(session.id, CID)
    app.dependency_overrides[get_session_manager] = lambda: mgr
    auth = {"Authorization": "Bearer changeme"}
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get(
                f"/api/sessions/{session.id}/client-messages",
                params=[("id", CID), ("id", "c-never-arrived")],
                headers=auth,
            )
            assert r.status_code == 200, r.text
            assert r.json() == {"taken": [CID]}
            gone = await client.get("/api/sessions/nope/client-messages", params={"id": CID}, headers=auth)
            assert gone.status_code == 404
    finally:
        app.dependency_overrides.pop(get_session_manager, None)


async def test_a_message_to_a_missing_session_is_refused_by_its_id(env):
    mgr, db, session, frames = env
    told: list[dict] = []

    async def send(frame: dict) -> None:
        told.append(frame)

    await handle_client_message(mgr, None, {"type": "send_message", "session_id": "nope", "content": "x", "client_id": CID}, send)
    assert told == [{"type": "error", "session_id": "nope", "message": "Session not found", "client_id": CID}]
