"""A turn a restart cut off is given an ending (deploy-pipeline.md §7.4).

A drain lets a release wait for turns, but a crash or a watchdog restart still
stops the process mid-turn. The conversation then ends on the person's message
or a tool call, with nothing after it and no word on why.
"""

from __future__ import annotations

import pytest

from server.database import Database
from server.session_manager import SessionManager
from server.sessions.base import INTERRUPTED_BY_RESTART


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "octopus.db"))
    await database.initialize()
    try:
        yield database
    finally:
        await database.close()


async def _session_with(db: Database, rows: list[tuple[str, str]], **extra) -> str:
    mgr = SessionManager()
    await mgr.initialize(db)
    agent = await db.get_system_agent(user_id=None)
    session = await mgr.create_session(agent["id"], working_dir="/tmp")
    for seq, (role, kind) in enumerate(rows):
        await db.append_message(
            session_id=session.id, seq=seq, role=role, type=kind, content="x"
        )
    if extra:
        await db.update_session_field(session.id, **extra)
    await db.flush()
    return session.id


async def _after_restart(db: Database) -> SessionManager:
    mgr = SessionManager()
    await mgr.initialize(db)
    return mgr


async def _last(db: Database, session_id: str) -> dict:
    return (await db.load_messages(session_id))[-1]


@pytest.mark.parametrize(
    "unfinished",
    [
        [("user", "text")],
        [("user", "text"), ("assistant", "text")],
        [("user", "text"), ("assistant", "tool_use")],
        [("user", "text"), ("system", "result"), ("user", "text")],
    ],
    ids=["no answer yet", "mid answer", "mid tool call", "second turn"],
)
async def test_an_unfinished_turn_gets_an_ending(db, unfinished):
    sid = await _session_with(db, unfinished)
    mgr = await _after_restart(db)
    last = await _last(db, sid)
    assert (last["role"], last["type"], last["content"]) == (
        "system", "error", INTERRUPTED_BY_RESTART,
    )
    # The live session's counter moved with it, so the next message does not
    # collide with the marker's seq.
    assert mgr.sessions[sid]._message_count == len(unfinished) + 1


@pytest.mark.parametrize("ending", ["result", "error"])
async def test_a_finished_turn_is_left_alone(db, ending):
    sid = await _session_with(db, [("user", "text"), ("system", ending)])
    await _after_restart(db)
    assert len(await db.load_messages(sid)) == 2


async def test_it_happens_once(db):
    sid = await _session_with(db, [("user", "text")])
    await _after_restart(db)
    await _after_restart(db)
    assert len(await db.load_messages(sid)) == 2


async def test_a_fork_that_has_not_run_a_turn_is_not_unfinished(db):
    """A fork's copied prefix can end anywhere."""
    sid = await _session_with(
        db, [("user", "text"), ("assistant", "text")], fork_after_seq=1
    )
    await _after_restart(db)
    assert len(await db.load_messages(sid)) == 2


async def test_an_empty_session_has_nothing_to_finish(db):
    sid = await _session_with(db, [])
    await _after_restart(db)
    assert await db.load_messages(sid) == []
