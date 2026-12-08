"""A question that can no longer be answered, and a server that is stopping.

On 2026-12-08 a release's switch stopped the old process in 39 s instead of 4.
Two `switch` calls had been given up on by their CLI (its 300 s MCP timeout),
but the server side of each kept long-polling its Confirm — every 60 s, for
up to 35 minutes — with its form still live, so pressing it would have run the
action after the model was told it failed. At SIGTERM one of those polls was
open, uvicorn waited for it before running the app's shutdown, and `docker
stop` SIGKILLed the process at 30 s with none of the teardown done.

Pinned here: a blocking question ends with the turn that asked (and with an
interrupt, an archive, a delete), an agent's own `octo ask` question does not,
how a wait ends and what the route says for each, and that the process knows
it is stopping the moment the signal arrives. The whole story against a real
process is `tests/test_sigterm.py`.
"""

from __future__ import annotations

import asyncio
import signal
import threading

import pytest
from httpx import ASGITransport, AsyncClient

from server.database import Database
from server.harness import HarnessEvent
from server.instance import instance
from server.session_manager import SessionManager
from server.sessions.base import (
    WITHDRAWN_INTERRUPTED,
    WITHDRAWN_SESSION_CLOSED,
    WITHDRAWN_TURN_ENDED,
)
from tests.fake_run import FakeRunBase

CONFIRM_FORM = [{"question": "Switch octopus?", "options": [{"label": "Confirm"}, {"label": "Cancel"}]}]


@pytest.fixture(autouse=True)
def _not_stopping():
    instance.reset()
    yield
    instance.reset()


@pytest.fixture
async def manager():
    mgr = SessionManager()
    db = Database(":memory:")
    await db.initialize()
    await mgr.initialize(db)
    frames: list[dict] = []

    async def record(msg):
        frames.append(msg)

    mgr.on_broadcast("test-frames", record)
    mgr.frames = frames  # type: ignore[attr-defined]
    try:
        yield mgr
    finally:
        await mgr.stop_all_held_processes()
        await db.close()


async def _session(mgr, name="S"):
    agent = await mgr.db.get_system_agent(user_id=None)
    return await mgr.create_session(agent["id"], name, None)


def _kinds(mgr, *kinds):
    return [f for f in mgr.frames if f["type"] in kinds]


def _scripted_turn(mgr, ask):
    """A turn whose CLI, mid-stream, makes the host ask (`ask(session_id)`)
    and then finishes without waiting for the answer — what a CLI that gave
    up on a tool call does."""

    class Asking(FakeRunBase):
        name = "asking"

        async def start(self, prompt, working_dir, resume_id=None, credential=None):
            pass

        def stream(self):
            async def _gen():
                yield HarnessEvent(type="assistant_text", content="asking")
                await ask()
                yield HarnessEvent(type="result", session_id="cli-sid", cost=0.0, num_turns=1)

            return _gen()

        async def stop(self):
            pass

    mgr._make_run = lambda s, agent=None, connectors=None: Asking()  # type: ignore[method-assign]


async def _run_turn(mgr, sid):
    return [m async for m in mgr.send_message(sid, "go")]


# --------------------------------------------------------- the turn's end


async def test_a_turn_that_ends_withdraws_the_question_it_was_blocked_on(manager):
    s = await _session(manager)
    asked: dict[str, str] = {}
    waiting: dict[str, asyncio.Task] = {}

    async def ask():
        qid = await manager.create_pending_question(s.id, CONFIRM_FORM)
        asked["qid"] = qid
        # The connector call's long-poll, parked for the full minute.
        waiting["poll"] = asyncio.create_task(
            manager.wait_for_question_answer(s.id, qid, timeout=60)
        )
        await asyncio.sleep(0)

    _scripted_turn(manager, ask)
    await _run_turn(manager, s.id)
    qid = asked["qid"]

    waited = await asyncio.wait_for(waiting["poll"], timeout=2)
    assert (waited.state, waited.reason) == ("withdrawn", WITHDRAWN_TURN_ENDED)
    assert qid not in s._pending_questions
    # A poll that arrives later learns the same, at once.
    later = await asyncio.wait_for(manager.wait_for_question_answer(s.id, qid, timeout=60), 1)
    assert later.state == "withdrawn"
    # The stale form's answer lands on nothing.
    assert await manager.answer_question(s.id, qid, [{"selected": ["Confirm"]}], by_person=True) is False
    assert manager.question_outcome(s.id, qid) is None

    # The page is told before the session goes idle, and the note is kept.
    order = [f["type"] for f in _kinds(manager, "question_withdrawn", "status")]
    assert order.index("question_withdrawn") < len(order) - 1 and order[-1] == "status"
    frame = _kinds(manager, "question_withdrawn")[0]
    assert (frame["question_id"], frame["reason"]) == (qid, WITHDRAWN_TURN_ENDED)
    rows = await manager.db.load_messages(s.id)
    note = [r for r in rows if r["type"] == "question_withdrawn"]
    assert len(note) == 1 and note[0]["tool_use_id"] == qid and note[0]["content"] == WITHDRAWN_TURN_ENDED
    assert note[0]["seq"] == frame["seq"]


async def test_an_agents_own_question_outlives_the_turn_that_asked(manager):
    """`octo ask`: the turn ends on purpose, and the answer is the next turn."""
    s = await _session(manager)
    asked: dict[str, str] = {}

    async def ask():
        asked["qid"] = await manager.create_pending_question(s.id, CONFIRM_FORM, answer_as_turn=True)

    _scripted_turn(manager, ask)
    await _run_turn(manager, s.id)
    assert asked["qid"] in s._pending_questions
    assert not _kinds(manager, "question_withdrawn")
    assert asked["qid"] in s._question_timers  # its auto-answer still stands


async def test_an_interrupt_withdraws_every_question(manager, monkeypatch):
    s = await _session(manager)
    blocking = await manager.create_pending_question(s.id, CONFIRM_FORM)
    own = await manager.create_pending_question(s.id, CONFIRM_FORM, answer_as_turn=True)
    poll = asyncio.create_task(manager.wait_for_question_answer(s.id, blocking, timeout=60))

    async def parked(session_id, queued):
        await asyncio.sleep(60)

    monkeypatch.setattr(manager, "_consume_message", parked)
    await manager.start_message(s.id, "x")
    for _ in range(50):
        if s._inner_task is not None:
            break
        await asyncio.sleep(0.01)
    assert await manager.interrupt(s.id) is True

    waited = await asyncio.wait_for(poll, timeout=2)
    assert (waited.state, waited.reason) == ("withdrawn", WITHDRAWN_INTERRUPTED)
    assert not s._pending_questions and not s._question_timers
    assert {f["question_id"] for f in _kinds(manager, "question_withdrawn")} == {blocking, own}
    if s._active_task:
        s._active_task.cancel()


@pytest.mark.parametrize("close", ["archive", "delete"])
async def test_closing_the_session_withdraws_its_questions(manager, close):
    s = await _session(manager)
    qid = await manager.create_pending_question(s.id, CONFIRM_FORM)
    poll = asyncio.create_task(manager.wait_for_question_answer(s.id, qid, timeout=60))
    await asyncio.sleep(0)
    if close == "archive":
        await manager.archive_session(s.id)
    else:
        await manager.delete_session(s.id)
    waited = await asyncio.wait_for(poll, timeout=2)
    assert (waited.state, waited.reason) == ("withdrawn", WITHDRAWN_SESSION_CLOSED)


# --------------------------------------------------------- how a wait ends


async def test_a_question_this_process_never_had_is_unknown_at_once(manager):
    """Not "pending": a caller loops on pending, and would loop as fast as it
    could ask — which is what a poll for a question asked before a restart
    used to do."""
    s = await _session(manager)
    waited = await asyncio.wait_for(manager.wait_for_question_answer(s.id, "nope", timeout=60), 1)
    assert waited.state == "unknown"
    waited = await asyncio.wait_for(manager.wait_for_question_answer("no-session", "nope", timeout=60), 1)
    assert waited.state == "unknown"


async def test_a_wait_lets_go_the_moment_the_process_is_stopping(manager):
    s = await _session(manager)
    qid = await manager.create_pending_question(s.id, CONFIRM_FORM)
    poll = asyncio.create_task(manager.wait_for_question_answer(s.id, qid, timeout=60))
    await asyncio.sleep(0.01)
    assert not poll.done()
    instance.mark_stopping()
    assert (await asyncio.wait_for(poll, timeout=1)).state == "stopping"
    # And one that starts after does not wait at all.
    waited = await asyncio.wait_for(manager.wait_for_question_answer(s.id, qid, timeout=60), 1)
    assert waited.state == "stopping"
    # Stopping is not withdrawing: the question is still the person's to see
    # until the process goes.
    assert qid in s._pending_questions


async def test_an_answer_given_before_the_poll_arrives_is_returned(manager):
    s = await _session(manager)
    qid = await manager.create_pending_question(s.id, CONFIRM_FORM)
    await manager.answer_question(s.id, qid, [{"selected": ["Confirm"]}], by_person=True)
    waited = await manager.wait_for_question_answer(s.id, qid, timeout=60)
    assert (waited.state, waited.answer) == ("answered", "Q: Switch octopus?\nA: Confirm")


# --------------------------------------------------------- the route


@pytest.fixture
async def route():
    from server.main import app
    from server.session_manager import session_manager

    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    await session_manager.initialize(db)
    agent = await db.get_system_agent(user_id=None)
    s = await session_manager.create_session(agent["id"], "Route", None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, session_manager, s
    await db.close()


def _poll(client, sid, qid, timeout=0.2):
    return client.get(
        f"/api/sessions/{sid}/questions/{qid}/answer",
        params={"timeout": timeout},
        headers={"Authorization": "Bearer changeme"},
    )


async def test_the_route_says_which_ending_it_was(route):
    client, mgr, s = route
    qid = await mgr.create_pending_question(s.id, CONFIRM_FORM)

    r = await _poll(client, s.id, qid, timeout=1)  # the floor is 1 s
    assert r.status_code == 408  # still open: ask again

    r = await _poll(client, s.id, "never-asked")
    assert r.status_code == 404

    instance.mark_stopping()
    r = await _poll(client, s.id, qid)
    assert r.status_code == 503 and "restarting" in r.json()["detail"]
    instance.reset()

    await mgr._withdraw_questions(s, WITHDRAWN_TURN_ENDED, blocking_only=True)
    r = await _poll(client, s.id, qid)
    assert r.status_code == 410
    assert r.json()["detail"] == f"withdrawn: {WITHDRAWN_TURN_ENDED}"

    answered = await mgr.create_pending_question(s.id, CONFIRM_FORM)
    await mgr.answer_question(s.id, answered, [{"selected": ["Confirm"]}], by_person=True)
    r = await _poll(client, s.id, answered)
    assert r.status_code == 200 and r.json()["answer"].endswith("A: Confirm")


# --------------------------------------------------------- knowing it is stopping


def _on_main_thread():
    assert threading.current_thread() is threading.main_thread(), "signals need the main thread"


async def test_the_exit_signal_marks_the_process_stopping_then_reaches_the_server():
    """`watch_exit_signals` chains onto whatever handler the server installed
    — here a stand-in for uvicorn's `handle_exit` — and undoes itself."""
    _on_main_thread()
    seen: list[int] = []

    def servers_own(sig, frame):
        seen.append(sig)

    before = signal.signal(signal.SIGTERM, servers_own)
    try:
        undo = instance.watch_exit_signals()
        assert signal.getsignal(signal.SIGTERM) is not servers_own
        signal.raise_signal(signal.SIGTERM)
        await asyncio.sleep(0.01)  # the wake-up goes through the loop
        assert instance.stopping
        assert seen == [signal.SIGTERM]
        undo()
        assert signal.getsignal(signal.SIGTERM) is servers_own
    finally:
        signal.signal(signal.SIGTERM, before)


async def test_undo_leaves_a_handler_the_server_already_put_back():
    _on_main_thread()

    def servers_own(sig, frame):
        pass

    def restored(sig, frame):
        pass

    before = signal.signal(signal.SIGTERM, servers_own)
    try:
        undo = instance.watch_exit_signals()
        signal.signal(signal.SIGTERM, restored)  # uvicorn's capture_signals exit
        undo()
        assert signal.getsignal(signal.SIGTERM) is restored
    finally:
        signal.signal(signal.SIGTERM, before)


async def test_an_ignored_signal_stays_ignored():
    _on_main_thread()
    before = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        undo = instance.watch_exit_signals()
        signal.raise_signal(signal.SIGTERM)
        await asyncio.sleep(0.01)
        assert instance.stopping
        undo()
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTERM, before)


async def test_off_the_main_thread_there_is_nothing_to_watch():
    result: list = []

    def other():
        loop = asyncio.new_event_loop()
        try:
            result.append(loop.run_until_complete(_watch()))
        finally:
            loop.close()

    async def _watch():
        return instance.watch_exit_signals()

    t = threading.Thread(target=other)
    t.start()
    t.join()
    result[0]()  # a no-op undo
    assert not instance.stopping


async def test_a_new_server_starts_unstopped():
    instance.mark_stopping()
    instance.start_serving()
    assert not instance.stopping
    waiter = asyncio.create_task(instance.until_stopping())
    await asyncio.sleep(0)
    assert not waiter.done()
    instance.mark_stopping()
    await asyncio.wait_for(waiter, 1)


def test_serve_bounds_how_long_open_requests_may_hold_the_exit(monkeypatch):
    """The backstop for a request that does not answer to `stopping`: uvicorn
    cancels it after `shutdown_grace_seconds` and runs the app's shutdown,
    well inside `docker stop`'s 30 s."""
    import uvicorn

    from server import main
    from server.config import settings

    seen: dict = {}
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: seen.update(kw))
    main.run()
    assert seen["timeout_graceful_shutdown"] == settings.shutdown_grace_seconds
    assert 0 < settings.shutdown_grace_seconds <= 15
