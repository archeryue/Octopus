import asyncio
import os
from datetime import UTC
from pathlib import Path
from typing import Any

import pytest

from server.database import Database
from server.models import MessageContent, MessageRole, SessionStatus
from server.session_manager import SessionManager
from tests.fake_run import FakeRunBase


@pytest.fixture
async def manager():
    mgr = SessionManager()
    db = Database(":memory:")
    await db.initialize()
    await mgr.initialize(db)
    try:
        yield mgr
    finally:
        # Release any held CLI process before the manager goes away — a
        # SessionManager that keeps processes between turns must hand them
        # back when it's discarded, or the suite accumulates them.
        await mgr.stop_all_held_processes()
        # Close the aiosqlite connection so its worker thread exits
        # before the per-test event loop is torn down. A leaked
        # connection's thread later crashes with "Event loop is
        # closed" and pins the pytest process at atexit.
        await db.close()


async def _new(manager, name="S", working_dir=None, credential_id=None, origin="user"):
    """Create a session under the Default Agent (created by migration)."""
    agent = await manager.db.get_system_agent(user_id=None)
    _create = manager.create_session
    return await _create(
        agent["id"], name, working_dir, credential_id=credential_id, origin=origin
    )


@pytest.mark.asyncio
async def test_create_session(manager):
    session = await _new(manager,"Test Session", "/tmp")
    assert session.name == "Test Session"
    assert session.working_dir == "/tmp"
    assert session.status == SessionStatus.idle
    assert len(session.id) == 12
    assert session.id in manager.sessions


@pytest.mark.asyncio
async def test_create_session_default_dir(manager):
    # working_dir is frozen to an ABSOLUTE path at creation so the session's
    # storage location never depends on the server's runtime cwd. The default
    # ("." per settings) resolves to the cwd once, here, then stays fixed.
    from server.runtime import get_runtime

    session = await _new(manager, "Default Dir")
    assert session.working_dir == await get_runtime().confine(None, None)
    assert os.path.isabs(session.working_dir)


@pytest.mark.asyncio
async def test_a_working_dir_is_absolute_and_cwd_independent(monkeypatch):
    """A relative working_dir is resolved to absolute once; an already-absolute
    one is returned unchanged regardless of the process cwd — so the derived
    Claude project slug can't shift when the server runs from a different
    directory (e.g. a cloud deployment with a different pwd). `confine` is
    what freezes it (runtime-providers.md §8)."""
    from server.runtime import get_runtime

    confine = get_runtime().confine
    # Absolute input is stable no matter the cwd.
    monkeypatch.chdir("/tmp")
    assert await confine("/srv/project", None) == "/srv/project"
    monkeypatch.chdir("/")
    assert await confine("/srv/project", None) == "/srv/project"

    # Relative input resolves against the current cwd at call time.
    monkeypatch.chdir("/tmp")
    assert await confine("proj", None) == str(Path("/tmp/proj").resolve())
    assert os.path.isabs(await confine(".", None))


@pytest.mark.asyncio
async def test_list_sessions(manager):
    assert manager.list_sessions(user_id=None) == []
    await _new(manager,"A")
    await _new(manager,"B")
    sessions = manager.list_sessions(user_id=None)
    assert len(sessions) == 2
    names = {s.name for s in sessions}
    assert names == {"A", "B"}


@pytest.mark.asyncio
async def test_get_session(manager):
    session = await _new(manager,"Find Me")
    found = manager.get_session(session.id, user_id=None)
    assert found is session
    assert manager.get_session("nonexistent", user_id=None) is None


@pytest.mark.asyncio
async def test_delete_session(manager):
    session = await _new(manager,"Delete Me")
    sid = session.id
    assert await manager.delete_session(sid) is True
    assert manager.get_session(sid, user_id=None) is None
    assert await manager.delete_session(sid) is False


@pytest.mark.asyncio
async def test_send_message_unknown_session(manager):
    with pytest.raises(ValueError, match="not found"):
        async for _ in manager.send_message("nonexistent", "hello"):
            pass


@pytest.mark.asyncio
async def test_broadcast_registration(manager):
    calls = []

    async def cb(msg):
        calls.append(msg)

    manager.on_broadcast("test", cb)
    assert "test" in manager._broadcast_callbacks

    manager.remove_broadcast("test")
    assert "test" not in manager._broadcast_callbacks


@pytest.mark.asyncio
async def test_create_session_persists_to_db(manager):
    session = await _new(manager,"Persisted", "/home")
    rows = await manager.db.load_sessions(user_id=None)
    assert any(r["id"] == session.id for r in rows)


@pytest.mark.asyncio
async def test_delete_session_removes_from_db(manager):
    session = await _new(manager,"To Delete", "/tmp")
    sid = session.id
    await manager.delete_session(sid)
    rows = await manager.db.load_sessions(user_id=None)
    assert not any(r["id"] == sid for r in rows)


@pytest.mark.asyncio
async def test_initialize_restores_sessions():
    """Create a session with one manager, then load into a fresh manager."""
    db = Database(":memory:")
    await db.initialize()
    try:
        mgr1 = SessionManager()
        await mgr1.initialize(db)
        session = await _new(mgr1, "Restored", "/tmp")
        sid = session.id

        # Create a fresh manager, initialize with the same DB
        mgr2 = SessionManager()
        await mgr2.initialize(db)
        restored = mgr2.get_session(sid, user_id=None)
        assert restored is not None
        assert restored.name == "Restored"
        assert restored.working_dir == "/tmp"
        assert restored.status == SessionStatus.idle
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Message queue + interrupt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_message_queues_when_busy(manager, monkeypatch):
    session = await _new(manager,"Q")
    consumed: list[str] = []
    blocker = asyncio.Event()

    async def stub_consume(session_id: str, queued) -> None:
        consumed.append(queued.prompt)
        if len(consumed) == 1:
            await blocker.wait()

    monkeypatch.setattr(manager, "_consume_message", stub_consume)

    events: list[dict] = []

    async def cb(msg: dict) -> None:
        events.append(msg)

    manager.on_broadcast("test", cb)

    await manager.start_message(session.id, "first")
    # Yield so the orchestrator + first stub_consume get a chance to start
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # Second start_message should queue rather than fire
    await manager.start_message(session.id, "second")
    assert [qp.prompt for qp in session._pending_queue] == ["second"]

    queued = [e for e in events if e["type"] == "queued"]
    assert len(queued) == 1
    assert queued[0]["content"] == "second"
    assert queued[0]["queue_length"] == 1

    # Release the blocker; orchestrator should drain the queue
    blocker.set()
    await asyncio.wait_for(session._active_task, timeout=2)

    assert consumed == ["first", "second"]
    assert session._pending_queue == []
    assert any(e["type"] == "dequeued" for e in events)


@pytest.mark.asyncio
async def test_interrupt_cancels_current_and_advances_queue(manager, monkeypatch):
    session = await _new(manager,"I")
    started: list[str] = []
    cancelled: list[str] = []

    async def stub_consume(session_id: str, queued) -> None:
        started.append(queued.prompt)
        try:
            # Block forever so interrupt() must cancel us
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(queued.prompt)
            raise

    monkeypatch.setattr(manager, "_consume_message", stub_consume)

    await manager.start_message(session.id, "first")
    # Wait until the inner task is scheduled and started
    for _ in range(20):
        if started:
            break
        await asyncio.sleep(0.01)
    assert started == ["first"]

    await manager.start_message(session.id, "second")
    assert [qp.prompt for qp in session._pending_queue] == ["second"]

    ok = await manager.interrupt(session.id)
    assert ok is True

    # Allow the orchestrator to pick up the dequeued prompt
    for _ in range(50):
        if "second" in started:
            break
        await asyncio.sleep(0.01)

    assert started == ["first", "second"]
    assert cancelled == ["first"]
    assert session._pending_queue == []

    # Cleanup: cancel the second so the test doesn't hang
    await manager.interrupt(session.id)
    try:
        await asyncio.wait_for(session._active_task, timeout=1)
    except (TimeoutError, asyncio.CancelledError):
        pass


@pytest.mark.asyncio
async def test_interrupt_twice_in_a_row_each_works(manager, monkeypatch):
    """Reproduces the bug where pressing Esc to interrupt a queued message
    that just started running was a no-op."""
    session = await _new(manager,"DoubleInterrupt")
    started: list[str] = []
    cancelled: list[str] = []

    async def stub_consume(session_id: str, queued) -> None:
        started.append(queued.prompt)
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(queued.prompt)
            raise

    monkeypatch.setattr(manager, "_consume_message", stub_consume)

    await manager.start_message(session.id, "first")
    for _ in range(50):
        if started:
            break
        await asyncio.sleep(0.01)
    assert started == ["first"]

    await manager.start_message(session.id, "second")
    assert [qp.prompt for qp in session._pending_queue] == ["second"]

    # First interrupt
    assert await manager.interrupt(session.id) is True

    # Wait for the queue to advance and "second" to start
    for _ in range(100):
        if "second" in started:
            break
        await asyncio.sleep(0.01)
    assert started == ["first", "second"]
    assert cancelled == ["first"]

    # Second interrupt — this is the bug repro: must also succeed
    assert await manager.interrupt(session.id) is True

    for _ in range(100):
        if "second" in cancelled:
            break
        await asyncio.sleep(0.01)
    assert cancelled == ["first", "second"]
    assert session._pending_queue == []

    try:
        await asyncio.wait_for(session._active_task, timeout=1)
    except (TimeoutError, asyncio.CancelledError):
        pass


@pytest.mark.asyncio
async def test_interrupt_does_not_wedge_on_slow_backend_stop(manager, monkeypatch):
    """If the backend's stop()/interrupt() hangs, the manager's interrupt()
    must still return promptly (within the timeout) so the WS receive loop
    isn't blocked from processing subsequent interrupts."""
    session = await _new(manager,"SlowStop")

    async def stub_consume(session_id: str, queued) -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            raise

    class HangingBackend(FakeRunBase):
        name = "hanging"

        async def start(self, prompt, working_dir, resume_id=None, credential=None):
            pass

        def stream(self):
            async def _gen():
                await asyncio.sleep(60)
                yield  # never reached
            return _gen()

        async def stop(self):
            await asyncio.sleep(60)  # would hang interrupt() if not timed out

        async def interrupt(self):
            await asyncio.sleep(60)

    monkeypatch.setattr(manager, "_consume_message", stub_consume)
    await manager.start_message(session.id, "x")
    for _ in range(20):
        if session._inner_task and not session._inner_task.done():
            break
        await asyncio.sleep(0.01)

    # Plant the hanging backend on the session
    session._backend = HangingBackend()  # type: ignore[assignment]

    # interrupt() must return within the backend-interrupt timeout (2s) + a margin
    try:
        ok = await asyncio.wait_for(manager.interrupt(session.id), timeout=4.0)
    except TimeoutError:
        pytest.fail("interrupt() blocked on hanging backend — WS would be wedged")

    assert ok is True

    try:
        await asyncio.wait_for(session._active_task, timeout=2)
    except (TimeoutError, asyncio.CancelledError):
        pass


@pytest.mark.asyncio
async def test_interrupt_when_idle_returns_false(manager):
    session = await _new(manager,"Idle")
    assert await manager.interrupt(session.id) is False


@pytest.mark.asyncio
async def test_format_answers_handles_select_and_text(manager):
    questions = [
        {"question": "Favorite color?", "options": []},
        {"question": "Notes?", "options": []},
    ]
    answers = [
        {"selected": ["blue"]},
        {"text": "I like teal too"},
    ]
    out = SessionManager._format_answers(questions, answers)
    assert "Favorite color?" in out
    assert "blue" in out
    assert "Notes?" in out
    assert "I like teal too" in out


@pytest.mark.asyncio
async def test_answer_question_unknown_returns_false(manager):
    session = await _new(manager,"UnknownQ")
    assert await manager.answer_question(session.id, "nope", []) is False


@pytest.mark.asyncio
async def test_answer_question_sets_event_and_broadcasts(manager):
    """VM0-shape Q&A: answer_question formats the answers, stores the
    text in `_pending_question_answers`, sets the asyncio.Event that wakes a
    question's long-poll (a connector's confirm waits on it), persists the
    chat entry, and broadcasts the question_answer WS event. The backend is
    not involved — questions flow entirely through the question state in
    session_manager. (An `octox ask` question is answered as a turn instead:
    tests/test_octo_questions.py.)"""
    from server.session_manager import PendingQuestion

    session = await _new(manager,"Q")
    events: list[dict] = []

    async def cb(msg: dict) -> None:
        events.append(msg)

    manager.on_broadcast("test", cb)

    # What create_pending_question makes — the PendingQuestion + Event —
    # set up by hand, so answer_question() is exercised in isolation.
    session._pending_questions["q-1"] = PendingQuestion(
        question_id="q-1",
        questions=[{"question": "Pick one", "options": [{"label": "A"}]}],
    )
    session._pending_question_events["q-1"] = asyncio.Event()

    ok = await manager.answer_question(session.id, "q-1", [{"selected": ["A"]}])
    assert ok is True

    # Answer text stored where the long-poll will read it.
    assert session._pending_question_answers["q-1"] == "Q: Pick one\nA: A"
    # Event signalled so the long-poll wakes up.
    assert session._pending_question_events["q-1"].is_set()
    # Pending question cleared, broadcast emitted with the formatted text.
    assert "q-1" not in session._pending_questions
    qa = [e for e in events if e["type"] == "question_answer"]
    assert len(qa) == 1
    assert qa[0]["content"] == "Q: Pick one\nA: A"


@pytest.mark.asyncio
async def test_wait_for_question_answer_unblocks_on_submit(manager):
    """The ask MCP server's HTTP long-poll calls wait_for_question_answer
    which awaits the Event. When the user submits, the wait returns
    the formatted answer text."""
    from server.session_manager import PendingQuestion

    session = await _new(manager,"Wait")
    session._pending_questions["qid"] = PendingQuestion(
        question_id="qid",
        questions=[{"question": "OK?", "options": [{"label": "Y"}]}],
    )
    session._pending_question_events["qid"] = asyncio.Event()

    async def submit_after_delay():
        await asyncio.sleep(0.05)
        await manager.answer_question(session.id, "qid", [{"selected": ["Y"]}])

    asyncio.create_task(submit_after_delay())
    waited = await manager.wait_for_question_answer(
        session.id, "qid", timeout=2.0
    )
    assert (waited.state, waited.answer) == ("answered", "Q: OK?\nA: Y")


@pytest.mark.asyncio
async def test_wait_for_question_answer_is_pending_on_timeout(manager):
    """When the user takes too long for a single poll window, the
    waiter says the question is still pending, so the caller polls again."""
    from server.session_manager import PendingQuestion

    session = await _new(manager,"Timeout")
    session._pending_questions["qid"] = PendingQuestion(
        question_id="qid", questions=[{"question": "?", "options": []}]
    )
    session._pending_question_events["qid"] = asyncio.Event()

    waited = await manager.wait_for_question_answer(
        session.id, "qid", timeout=0.1
    )
    assert waited.state == "pending"


@pytest.mark.asyncio
async def test_unanswered_question_auto_answers_after_timeout(
    manager, monkeypatch
):
    """Session-level auto-answer still works in VM0 shape: after the
    configured timeout, deliver the autonomy-mode text via the same
    Event mechanism, broadcast with auto=True."""
    from server.session_manager import PendingQuestion
    from server.sessions import questions as sm_questions

    monkeypatch.setattr(sm_questions.settings, "ask_user_question_timeout_seconds", 0.05)

    session = await _new(manager,"AutoQ")
    events: list[dict] = []

    async def cb(msg: dict) -> None:
        events.append(msg)

    manager.on_broadcast("auto", cb)

    session._pending_questions["q-auto"] = PendingQuestion(
        question_id="q-auto",
        questions=[{"question": "What now?", "options": []}],
    )
    session._pending_question_events["q-auto"] = asyncio.Event()
    manager._schedule_question_timeout(session, "q-auto")

    await asyncio.sleep(0.2)

    # Auto-answer text is what the long-poll will read.
    answer = session._pending_question_answers.get("q-auto")
    assert answer is not None
    assert "No human is available" in answer
    assert "risky or irreversible" in answer
    # Event signalled, pending cleared, broadcast carries auto=True.
    assert session._pending_question_events["q-auto"].is_set()
    assert "q-auto" not in session._pending_questions
    auto_events = [
        e for e in events
        if e.get("type") == "question_answer" and e.get("auto") is True
    ]
    assert len(auto_events) == 1


@pytest.mark.asyncio
async def test_an_answer_nobody_gave_is_known_after_a_reload(manager, monkeypatch):
    """interaction-review.md §1.3: read back from history, the auto answer is
    marked `auto`, so it is never drawn as the person's; a typed answer that
    happens to differ is not. And the question says when it will expire."""
    from server.sessions import questions as sm_questions

    monkeypatch.setattr(sm_questions.settings, "ask_user_question_timeout_seconds", 0.05)
    session = await _new(manager, "AutoReload")
    events: list[dict] = []

    async def cb(msg: dict) -> None:
        events.append(msg)

    manager.on_broadcast("auto-reload", cb)
    qid = await manager.create_pending_question(session.id, [{"question": "Which?", "options": [{"label": "A"}]}])
    [asked] = [e for e in events if e.get("type") == "question_request"]
    assert asked["expires_at"] and asked["expires_at"] == session._pending_questions[qid].expires_at
    await asyncio.sleep(0.2)
    rows = await manager.db.load_messages(session.id)
    [auto] = [r for r in rows if r["type"] == "question_answer"]
    assert auto["auto"] is True

    monkeypatch.setattr(sm_questions.settings, "ask_user_question_timeout_seconds", 0)
    qid2 = await manager.create_pending_question(session.id, [{"question": "And?", "options": [{"label": "B"}]}])
    assert session._pending_questions[qid2].expires_at is None
    await manager.answer_question(session.id, qid2, [{"selected": ["B"]}])
    rows = await manager.db.load_messages(session.id)
    typed = [r for r in rows if r["type"] == "question_answer"][-1]
    assert typed["auto"] is None


@pytest.mark.asyncio
async def test_manual_answer_cancels_auto_answer_timer(manager, monkeypatch):
    """If the user answers before the timeout, the auto-answer timer
    should be cancelled and never fire — otherwise the long-poll
    would see the autonomy-mode text instead of the user's choice."""
    from server.session_manager import PendingQuestion
    from server.sessions import questions as sm_questions

    monkeypatch.setattr(sm_questions.settings, "ask_user_question_timeout_seconds", 0.5)

    session = await _new(manager,"ManualBeatsTimer")
    session._pending_questions["q-1"] = PendingQuestion(
        question_id="q-1",
        questions=[{"question": "Pick", "options": [{"label": "A"}]}],
    )
    session._pending_question_events["q-1"] = asyncio.Event()
    manager._schedule_question_timeout(session, "q-1")

    await manager.answer_question(session.id, "q-1", [{"selected": ["A"]}])

    # Wait past the timeout — the auto-answer text must NOT overwrite
    # the user's choice.
    await asyncio.sleep(0.7)
    assert "No human is available" not in session._pending_question_answers["q-1"]


@pytest.mark.asyncio
async def test_event_to_message_content_maps_question_request():
    """The translation layer keeps the persisted shape stable so existing
    UI handling for question_request messages doesn't break."""
    from server.harness import HarnessEvent
    from server.session_manager import SessionManager

    ev = HarnessEvent(
        type="question_request",
        tool_use_id="q-99",
        tool_input={"questions": [{"question": "X?", "options": []}]},
    )
    msg = SessionManager._event_to_message_content(ev)
    assert msg is not None
    assert msg.type == "question_request"
    assert msg.tool_name == "AskUserQuestion"
    assert msg.tool_use_id == "q-99"


@pytest.mark.asyncio
async def test_resolve_credential_returns_decrypted_secret(manager):
    """When a session has credential_id, _resolve_credential should fetch
    and decrypt the row."""
    from datetime import datetime

    from server.config import settings
    from server.crypto import encrypt

    now = datetime.now(UTC).isoformat()
    enc = encrypt("sk-ant-secret", settings.auth_token)
    await manager.db.save_credential(
        credential_id="c-1",
        backend="claude-code",
        label="L",
        auth_type="api_key",
        secret_encrypted=enc,
        created_at=now, user_id=None,
    )
    session = await _new(manager,"S", credential_id="c-1")
    from server.harness import get_harness

    cred = await manager.resolve_session_credential(session, None, get_harness("claude-code"))
    assert cred is not None
    assert cred.backend == "claude-code"
    assert cred.auth_type == "api_key"
    assert cred.secret == "sk-ant-secret"


@pytest.mark.asyncio
async def test_resolve_credential_returns_none_when_missing(manager):
    session = await _new(manager,"S", credential_id="ghost")
    from server.harness import get_harness

    cred = await manager.resolve_session_credential(session, None, get_harness("claude-code"))
    assert cred is None


@pytest.mark.asyncio
async def test_resolve_credential_oauth_bundle_returns_oauth_credential(manager):
    """OAuth-bundle credentials (stored as a JSON blob with refresh_token)
    return BackendCredential(auth_type='oauth', secret=access_token)."""
    import json
    import time
    from datetime import datetime

    from server.config import settings
    from server.crypto import encrypt

    bundle = json.dumps(
        {
            "access_token": "oat-fresh-access",
            "refresh_token": "ort-refresh",
            # Comfortably in the future so no refresh is triggered.
            "expires_at_epoch": time.time() + 3600,
            "scopes": ["user:inference"],
            "token_type": "Bearer",
        }
    )
    enc = encrypt(bundle, settings.auth_token)
    await manager.db.save_credential(
        credential_id="c-oauth",
        backend="claude-code",
        label="Pro/Max",
        auth_type="oauth",
        secret_encrypted=enc,
        created_at=datetime.now(UTC).isoformat(), user_id=None,
    )
    session = await _new(manager,"S-oauth", credential_id="c-oauth")
    from server.harness import get_harness

    cred = await manager.resolve_session_credential(session, None, get_harness("claude-code"))
    assert cred is not None
    assert cred.auth_type == "oauth"
    assert cred.secret == "oat-fresh-access"


@pytest.mark.asyncio
async def test_resolve_credential_refreshes_expired_oauth_token(manager, monkeypatch):
    """When the stored access_token is past expiry, the resolver should
    call the provider's refresh endpoint, persist the new bundle, and
    hand back the fresh access_token."""
    import json
    import time
    from datetime import datetime

    from server import oauth_providers as op
    from server.config import settings
    from server.crypto import decrypt, encrypt
    from server.oauth_providers import OAuthTokenSet

    expired_bundle = json.dumps(
        {
            "access_token": "oat-expired",
            "refresh_token": "ort-still-valid",
            # 1 minute ago — well past leeway
            "expires_at_epoch": time.time() - 60,
            "scopes": ["user:inference"],
            "token_type": "Bearer",
        }
    )
    enc = encrypt(expired_bundle, settings.auth_token)
    await manager.db.save_credential(
        credential_id="c-stale",
        backend="claude-code",
        label="Stale",
        auth_type="oauth",
        secret_encrypted=enc,
        created_at=datetime.now(UTC).isoformat(), user_id=None,
    )

    captured_refresh: list[str] = []

    async def fake_refresh(refresh_token):
        captured_refresh.append(refresh_token)
        return OAuthTokenSet(
            access_token="oat-brand-new",
            refresh_token="ort-still-valid",
            expires_at_epoch=time.time() + 3600,
            scopes=["user:inference"],
        )

    provider = op.get_provider("claude-code")
    monkeypatch.setattr(provider, "refresh_access_token", fake_refresh)

    session = await _new(manager,"S-stale", credential_id="c-stale")
    from server.harness import get_harness

    cred = await manager.resolve_session_credential(session, None, get_harness("claude-code"))

    assert captured_refresh == ["ort-still-valid"]
    assert cred is not None
    assert cred.auth_type == "oauth"
    assert cred.secret == "oat-brand-new"

    # The new bundle was persisted: a second resolve should find a fresh
    # row (and NOT refresh again, since the new bundle is not expired).
    captured_refresh.clear()
    cred2 = await manager.resolve_session_credential(session, None, get_harness("claude-code"))
    assert cred2 is not None
    assert cred2.secret == "oat-brand-new"
    assert captured_refresh == []  # no second refresh

    # And the stored bundle decrypts to the new access_token.
    row = await manager.db.get_credential("c-stale", user_id=None)
    new_bundle = json.loads(decrypt(row["secret_encrypted"], settings.auth_token))
    assert new_bundle["access_token"] == "oat-brand-new"
    assert row.get("needs_reconnect") is False


@pytest.mark.asyncio
async def test_resolve_credential_marks_needs_reconnect_on_refresh_failure(
    manager, monkeypatch
):
    """Refresh failure → credential is marked needs_reconnect with a
    typed error code, and the resolver returns None (so the backend
    falls back to no credential rather than firing a broken request)."""
    import json
    import time
    from datetime import datetime

    from server import oauth_providers as op
    from server.config import settings
    from server.crypto import encrypt

    expired_bundle = json.dumps(
        {
            "access_token": "oat-expired",
            "refresh_token": "ort-dead",
            "expires_at_epoch": time.time() - 60,
            "scopes": [],
            "token_type": "Bearer",
        }
    )
    enc = encrypt(expired_bundle, settings.auth_token)
    await manager.db.save_credential(
        credential_id="c-dead",
        backend="claude-code",
        label="Dead",
        auth_type="oauth",
        secret_encrypted=enc,
        created_at=datetime.now(UTC).isoformat(), user_id=None,
    )

    async def fake_refresh(refresh_token):
        # The provider raises RuntimeError(...) on a 400 from the token endpoint
        raise RuntimeError(
            "refresh endpoint returned 400: invalid_grant — refresh token expired"
        )

    provider = op.get_provider("claude-code")
    monkeypatch.setattr(provider, "refresh_access_token", fake_refresh)

    session = await _new(manager,"S-dead", credential_id="c-dead")
    from server.harness import get_harness

    cred = await manager.resolve_session_credential(session, None, get_harness("claude-code"))
    assert cred is None

    row = await manager.db.get_credential("c-dead", user_id=None)
    assert row.get("needs_reconnect") is True
    assert row.get("last_refresh_error_code") == "refresh_token_expired"

    # A subsequent resolve sees needs_reconnect and returns None without
    # retrying the refresh.
    cred2 = await manager.resolve_session_credential(session, None, get_harness("claude-code"))
    assert cred2 is None


@pytest.mark.asyncio
async def test_oauth_credential_env_var_reaches_subprocess(manager, monkeypatch):
    """End-to-end: OAuth-bundle credential → resolver decrypts/refreshes →
    backend build_args lands the access_token in CLAUDE_CODE_OAUTH_TOKEN
    on the subprocess env. Mirrors the existing ANTHROPIC_API_KEY test."""
    import json
    import time
    from datetime import datetime

    from server.config import settings
    from server.crypto import encrypt

    bundle = json.dumps(
        {
            "access_token": "oat-runtime-token",
            "refresh_token": "ort-x",
            "expires_at_epoch": time.time() + 3600,
            "scopes": ["user:inference"],
            "token_type": "Bearer",
        }
    )
    enc = encrypt(bundle, settings.auth_token)
    await manager.db.save_credential(
        credential_id="c-env-oauth",
        backend="claude-code",
        label="EnvOAuth",
        auth_type="oauth",
        secret_encrypted=enc,
        created_at=datetime.now(UTC).isoformat(), user_id=None,
    )
    session = await _new(manager,
        "EnvSessionOAuth", credential_id="c-env-oauth"
    )

    from server.harness import get_harness

    cred = await manager.resolve_session_credential(session, None, get_harness("claude-code"))
    assert cred is not None
    backend = manager._make_run(session)
    _, kwargs = backend.build_argv(
        "prompt", session.working_dir, None, credential=cred
    )
    env = kwargs.get("env") or {}
    assert env.get("CLAUDE_CODE_OAUTH_TOKEN") == "oat-runtime-token"
    # And we don't accidentally set both — that would confuse the CLI.
    assert "ANTHROPIC_API_KEY" not in {
        k for k in env.keys() if env[k] == "oat-runtime-token"
    }


@pytest.mark.asyncio
async def test_credential_env_var_reaches_spawned_subprocess(manager):
    """End-to-end-ish: when a session has a credential, the *decrypted*
    secret really lands in the env dict that would be passed to
    asyncio.create_subprocess_exec.

    Covers the chain: DB row → _resolve_credential → HarnessCredential →
    SessionManager._make_run → HarnessRun.build_argv.
    """
    from datetime import datetime

    from server.config import settings
    from server.crypto import encrypt

    # Seed a credential
    enc = encrypt("sk-real-secret", settings.auth_token)
    await manager.db.save_credential(
        credential_id="c-env",
        backend="claude-code",
        label="EnvTest",
        auth_type="api_key",
        secret_encrypted=enc,
        created_at=datetime.now(UTC).isoformat(), user_id=None,
    )
    session = await _new(manager,"EnvSession", credential_id="c-env")

    # 1. Resolve through the session_manager pipeline
    from server.harness import get_harness

    cred = await manager.resolve_session_credential(session, None, get_harness("claude-code"))
    assert cred is not None and cred.secret == "sk-real-secret"

    # 2. The backend factory the session_manager would use must then turn
    # that credential into a real env on the subprocess invocation.
    backend = manager._make_run(session)
    argv, kwargs = backend.build_argv(
        "prompt", session.working_dir, None, credential=cred
    )
    env = kwargs.get("env") or {}
    assert env.get("ANTHROPIC_API_KEY") == "sk-real-secret", (
        f"decrypted secret didn't make it to subprocess env: {env.get('ANTHROPIC_API_KEY')!r}"
    )

    # argv should be the real claude CLI in VM0 shape — positional
    # argv prompt, --dangerously-skip-permissions instead of the old
    # --permission-prompt-tool=stdio path. The migration away from
    # --input-format=stream-json was the whole point of the refactor
    # (see docs/post-mortems/2026-05-18-bg-pipeline-hardening.md §2).
    argv_str = " ".join(str(a) for a in argv)
    assert "claude" in argv_str
    assert "--dangerously-skip-permissions" in argv_str
    assert "--input-format=stream-json" not in argv_str

    # And a sanity check on the *negative* path: a session with no
    # credential must NOT inject one (unless the parent shell already had).
    bare_session = await _new(manager,"Bare")
    bare_backend = manager._make_run(bare_session)
    _, bare_kwargs = bare_backend.build_argv(
        "p", bare_session.working_dir, None, credential=None
    )
    import os as _os
    assert (bare_kwargs.get("env") or {}).get("ANTHROPIC_API_KEY") == _os.environ.get(
        "ANTHROPIC_API_KEY"
    )


@pytest.mark.asyncio
async def test_make_run_applies_agent_config(manager):
    """_make_run builds a run whose argv reflects the agent's system prompt /
    model / capabilities / tool allow-deny (agent-refactor.md §5.2,
    octo-cli.md §8.2)."""
    import json as _json
    import uuid as _uuid
    from datetime import datetime

    now = datetime.now(UTC).isoformat()
    aid = _uuid.uuid4().hex[:12]
    await manager.db.save_agent(
        agent_id=aid,
        name="Configured",
        created_at=now,
        updated_at=now,
        system_prompt="You are a pirate.",
        model="claude-opus-4-7",
        capabilities=["ask"],
        tool_allow="Read\nGrep",
        tool_deny="Bash", user_id=None,
    )
    session = await manager.create_session(aid, name="S")
    agent = await manager.db.get_agent(aid, user_id=None)
    backend = manager._make_run(session, agent)
    argv, _ = backend.build_argv("hi", session.working_dir, None)

    # model
    assert "--model" in argv and "claude-opus-4-7" in argv
    # agent persona is appended ahead of the Octopus tools section
    ap = argv[argv.index("--append-system-prompt") + 1]
    assert "You are a pirate." in ap
    assert "== Octopus: the `octox` command ==" in ap
    # The guide carries a section for the one capability, and none for the rest.
    assert "Asking the user — `octox ask" in ap
    assert "octox bg run" not in ap and "octox schedule create" not in ap
    # deny = always-on AskUserQuestion + agent deny; allow = agent allow
    dis = argv[argv.index("--disallowedTools") + 1]
    assert "AskUserQuestion" in dis and "Bash" in dis
    allow = argv[argv.index("--allowedTools") + 1]
    assert "Read" in allow and "Grep" in allow
    # no connectors, so no MCP servers at all
    cfg = _json.loads(argv[argv.index("--mcp-config") + 1])
    assert cfg["mcpServers"] == {}


@pytest.mark.asyncio
async def test_make_run_dispatches_on_backend(manager):
    """_make_run builds a HarnessRun whose profile matches session.backend
    (codex-backend.md §5.5). Codex must not inherit the Claude premature-exit
    recovery (a Claude-CLI bug workaround)."""
    from server.harness import HarnessRun, get_harness

    agent = await manager.db.get_system_agent(user_id=None)
    claude_s = await manager.create_session(agent["id"], name="C", backend="claude-code")
    codex_s = await manager.create_session(agent["id"], name="X", backend="codex")

    claude_run = manager._make_run(claude_s, agent)
    codex_run = manager._make_run(codex_s, agent)
    assert isinstance(claude_run, HarnessRun) and isinstance(codex_run, HarnessRun)
    assert claude_run.profile.backend == "claude-code"
    assert codex_run.profile.backend == "codex"

    # Premature-exit recovery is a harness property, not a per-run flag.
    assert get_harness("claude-code").premature_exit_recovery is True
    assert get_harness("codex").premature_exit_recovery is False


@pytest.mark.asyncio
async def test_run_backend_translates_events_end_to_end(manager):
    """Stub the backend to produce a sequence of events and verify
    _run_backend translates each one to the expected WS message shape."""
    from server.harness import HarnessEvent

    session = await _new(manager,"E2E")

    events_to_emit = [
        HarnessEvent(type="text", content="hello"),
        HarnessEvent(
            type="tool_use",
            tool_name="Bash",
            tool_input={"command": "ls"},
            tool_use_id="t1",
        ),
        HarnessEvent(
            type="tool_result", content="out", tool_use_id="t1", is_error=False
        ),
        HarnessEvent(
            type="result", session_id="claude-sid-1", cost=0.01, num_turns=1
        ),
    ]

    class ScriptedBackend(FakeRunBase):
        name = "scripted"

        async def start(self, prompt, working_dir, resume_id=None, credential=None):
            pass

        def stream(self):
            async def _gen():
                for e in events_to_emit:
                    yield e
            return _gen()

        async def stop(self):
            pass

    # Patch the factory so _run_backend uses our scripted backend
    def fake_factory(s, agent=None, connectors=None):
        return ScriptedBackend()

    manager._make_run = fake_factory  # type: ignore[method-assign]

    ws_msgs = [m async for m in manager._run_backend(session, "go")]
    types = [m["type"] for m in ws_msgs]
    assert types == ["assistant_text", "tool_use", "tool_result", "result"]
    assert ws_msgs[0]["content"] == "hello"
    assert ws_msgs[1]["tool"] == "Bash"
    assert ws_msgs[2]["output"] == "out"
    assert ws_msgs[3]["claude_session_id"] == "claude-sid-1"

    # Resume id was persisted
    assert session.claude_session_id == "claude-sid-1"


# ---------------------------------------------------------------------------
# Auto-respawn on CLI premature exit
# (post-mortem in docs/post-mortems/2026-05-18-bg-pipeline-hardening.md §2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_backend_auto_respawns_on_premature_exit_after_tool(manager):
    """If the CLI exits after a tool roundtrip without ever emitting a
    `result` event, _run_backend should respawn the backend exactly
    once with prompt='continue' and the captured resume id, then
    surface the events from the recovery turn."""
    from server.harness import HarnessEvent

    session = await _new(manager,"Recovery")

    # Invocation 1: init → tool_use → tool_result, then CLI dies
    # (no `result`). Invocation 2: text → result. The model "finishes"
    # what it owed us after the continue nudge.
    invocations: list[dict[str, Any]] = []

    class FlakyBackend(FakeRunBase):
        name = "flaky"

        def __init__(self, events: list[HarnessEvent]) -> None:
            self._events = events
            self.started_with: dict[str, Any] | None = None

        async def start(self, prompt, working_dir, resume_id=None, credential=None):
            self.started_with = {
                "prompt": prompt,
                "working_dir": working_dir,
                "resume_id": resume_id,
            }
            invocations.append(self.started_with)

        def stream(self):
            async def _gen():
                for e in self._events:
                    yield e
            return _gen()

        async def stop(self):
            pass

    backends_iter = iter([
        FlakyBackend([
            HarnessEvent(type="session_started", session_id="claude-sid-recover"),
            HarnessEvent(
                type="tool_use",
                tool_name="Read",
                tool_input={"file_path": "/big.md"},
                tool_use_id="tu1",
            ),
            HarnessEvent(
                type="tool_result", content="...", tool_use_id="tu1", is_error=False
            ),
            # No `result` — this is the bug.
        ]),
        FlakyBackend([
            HarnessEvent(type="session_started", session_id="claude-sid-recover"),
            HarnessEvent(type="text", content="continuing where I left off"),
            HarnessEvent(
                type="result",
                session_id="claude-sid-recover",
                cost=0.02,
                num_turns=2,
            ),
        ]),
    ])

    manager._make_run = lambda s, agent=None, connectors=None: next(backends_iter)  # type: ignore[method-assign,assignment]

    ws_msgs: list[dict[str, Any]] = [m async for m in manager._run_backend(session, "go")]
    types = [m["type"] for m in ws_msgs]

    # First invocation's events, then a recovery marker, then the
    # second invocation's events. session_started is internal-only and
    # does not appear in the broadcast stream.
    assert types == ["tool_use", "tool_result", "error", "assistant_text", "result"]
    assert ws_msgs[2]["message"] == "(auto-resumed after CLI exited mid-turn)"
    assert ws_msgs[3]["content"] == "continuing where I left off"
    assert ws_msgs[4]["claude_session_id"] == "claude-sid-recover"

    # Exactly two CLI invocations, the second with prompt="continue"
    # and the resume id captured from the first invocation's init.
    assert len(invocations) == 2
    assert invocations[0]["prompt"] == "go"
    assert invocations[0]["resume_id"] is None
    assert invocations[1]["prompt"] == "continue"
    assert invocations[1]["resume_id"] == "claude-sid-recover"
    assert session.claude_session_id == "claude-sid-recover"


@pytest.mark.asyncio
async def test_run_backend_bounds_recovery_to_single_retry(manager):
    """If the second CLI invocation also exits prematurely after a
    tool roundtrip, give up rather than loop forever. The retry
    budget is one — after that the turn ends without a `result`."""
    from server.harness import HarnessEvent

    session = await _new(manager,"BoundedRecovery")

    invocations: list[dict[str, Any]] = []

    def make_flaky_events() -> list[HarnessEvent]:
        return [
            HarnessEvent(type="session_started", session_id="claude-sid-stuck"),
            HarnessEvent(
                type="tool_use",
                tool_name="Read",
                tool_input={"file_path": "/big.md"},
                tool_use_id="tu",
            ),
            HarnessEvent(
                type="tool_result", content="...", tool_use_id="tu", is_error=False
            ),
            # No `result` — bug fires every time.
        ]

    class AlwaysFlakyBackend(FakeRunBase):
        name = "always-flaky"

        async def start(self, prompt, working_dir, resume_id=None, credential=None):
            invocations.append({"prompt": prompt, "resume_id": resume_id})

        def stream(self):
            async def _gen():
                for e in make_flaky_events():
                    yield e
            return _gen()

        async def stop(self):
            pass

    manager._make_run = lambda s, agent=None, connectors=None: AlwaysFlakyBackend()  # type: ignore[method-assign,assignment]

    ws_msgs: list[dict[str, Any]] = [m async for m in manager._run_backend(session, "go")]

    # Exactly 2 invocations: original + 1 retry. No third attempt.
    assert len(invocations) == 2
    assert invocations[0]["prompt"] == "go"
    assert invocations[1]["prompt"] == "continue"

    # Events from both invocations are surfaced, with the recovery
    # marker between them. No final `result` event since the recovery
    # also failed — and the turn says so rather than just stopping
    # (harness-errors.md §3).
    types = [m["type"] for m in ws_msgs]
    assert types == ["tool_use", "tool_result", "error", "tool_use", "tool_result", "error"]
    assert ws_msgs[2]["message"] == "(auto-resumed after CLI exited mid-turn)"
    assert ws_msgs[-1]["code"] == "turn_failed"


@pytest.mark.asyncio
async def test_run_backend_does_not_respawn_on_clean_exit(manager):
    """A turn that ends with a `result` event is healthy — no
    recovery should fire even if it included tool calls."""
    from server.harness import HarnessEvent

    session = await _new(manager,"CleanExit")

    invocations: list[str] = []

    class CleanBackend(FakeRunBase):
        name = "clean"

        async def start(self, prompt, working_dir, resume_id=None, credential=None):
            invocations.append(prompt)

        def stream(self):
            async def _gen():
                yield HarnessEvent(type="session_started", session_id="sid-clean")
                yield HarnessEvent(
                    type="tool_use",
                    tool_name="Read",
                    tool_input={"file_path": "/x"},
                    tool_use_id="t",
                )
                yield HarnessEvent(
                    type="tool_result", content="ok", tool_use_id="t", is_error=False
                )
                yield HarnessEvent(type="text", content="done")
                yield HarnessEvent(
                    type="result", session_id="sid-clean", cost=0.01, num_turns=1
                )
            return _gen()

        async def stop(self):
            pass

    manager._make_run = lambda s, agent=None, connectors=None: CleanBackend()  # type: ignore[method-assign,assignment]

    _ = [m async for m in manager._run_backend(session, "go")]
    assert invocations == ["go"]  # exactly one — no retry


@pytest.mark.asyncio
async def test_run_backend_does_not_respawn_when_no_tool_use(manager):
    """If the CLI dies without ever emitting a tool_use, that's not
    the documented bug — could be auth failure, network drop, etc.
    Don't retry; surface the incomplete turn as-is."""
    from server.harness import HarnessEvent

    session = await _new(manager,"DiesEarly")
    invocations: list[str] = []

    class CrashEarlyBackend(FakeRunBase):
        name = "crash-early"

        async def start(self, prompt, working_dir, resume_id=None, credential=None):
            invocations.append(prompt)

        def stream(self):
            async def _gen():
                yield HarnessEvent(type="session_started", session_id="sid-early")
                # No tool_use. No result. CLI just died.
            return _gen()

        async def stop(self):
            pass

    manager._make_run = lambda s, agent=None, connectors=None: CrashEarlyBackend()  # type: ignore[method-assign,assignment]

    _ = [m async for m in manager._run_backend(session, "go")]
    assert invocations == ["go"]  # no retry — not the bug we recover from


@pytest.mark.asyncio
async def test_delete_session_clears_queue(manager, monkeypatch):
    session = await _new(manager,"Del")
    blocker = asyncio.Event()

    async def stub_consume(session_id: str, queued) -> None:
        try:
            await blocker.wait()
        except asyncio.CancelledError:
            raise

    monkeypatch.setattr(manager, "_consume_message", stub_consume)

    await manager.start_message(session.id, "first")
    await asyncio.sleep(0)
    await manager.start_message(session.id, "second")
    assert [qp.prompt for qp in session._pending_queue] == ["second"]

    await manager.delete_session(session.id)
    assert session._pending_queue == []
    assert session._inner_task is None or session._inner_task.cancelled() or session._inner_task.done()


# ---------------------------------------------------------------------------
# /archive feature — hide old history, fresh session with same settings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_archive_creates_new_session_with_same_settings(manager):
    old = await _new(manager,
        name="Work",
        working_dir="/tmp/work",
        credential_id="c-1",
    )
    # Simulate prior conversation: 3 persisted messages, a resume id.
    old._message_count = 3
    old.claude_session_id = "claude-abc"
    await manager.db.update_session_field(
        old.id, claude_session_id="claude-abc"
    )

    new = await manager.archive_session(old.id)

    assert new.id != old.id
    assert new.name == "Work"
    assert new.working_dir == "/tmp/work"
    assert new.credential_id == "c-1"
    # Brand-new conversation — no resume id, no message history.
    assert new.claude_session_id is None
    assert new._message_count == 0


@pytest.mark.asyncio
async def test_archive_hides_old_session_from_list_but_keeps_db_row(manager):
    old = await _new(manager,name="Hide Me", working_dir="/tmp")
    new = await manager.archive_session(old.id)

    listed = [s.id for s in manager.list_sessions(user_id=None)]
    assert old.id not in listed
    assert new.id in listed

    # DB row still present (archived=1), available via include_archived.
    all_rows = await manager.db.load_sessions(include_archived=True, user_id=None)
    archived_ids = [r["id"] for r in all_rows if r["archived"]]
    assert old.id in archived_ids


@pytest.mark.asyncio
async def test_archive_leaves_agent_schedules_alone(manager):
    """Schedule *ownership* is agent-scoped (agent-refactor.md §5.2), so
    archiving a session doesn't change a schedule's owning agent. The schedule
    here has no origin session, so it isn't repointed either — that path is
    covered by test_archive_repoints_origin_session_schedules."""
    old = await _new(manager, name="Auto", working_dir="/tmp")
    agent_id = old.agent_id
    await manager.db.save_schedule(
        schedule_id="s-1",
        agent_id=agent_id,
        name="ping",
        prompt="hi",
        interval_seconds=300,
        created_at="2026-01-01T00:00:00+00:00",
    )
    new = await manager.archive_session(old.id)

    # Schedule still owned by the same agent, untouched.
    schedules = await manager.db.load_schedules(user_id=None)
    assert schedules[0]["agent_id"] == agent_id

    # The replacement thread is under the same agent.
    assert new.agent_id == agent_id


@pytest.mark.asyncio
async def test_archive_repoints_origin_session_schedules(manager):
    """A schedule created from a session (origin_session_id == that session)
    follows the live successor when the session is archived: the DB row is
    repointed onto the new session and the live job is re-registered."""
    old = await _new(manager, name="Origin", working_dir="/tmp")
    agent_id = old.agent_id

    rescheduled: list[dict] = []

    class FakeRunner:
        async def reschedule(self, row):
            rescheduled.append(row)

    manager.set_schedule_runner(FakeRunner())

    await manager.db.save_schedule(
        schedule_id="s-origin",
        agent_id=agent_id,
        name="digest",
        prompt="summarize",
        interval_seconds=300,
        created_at="2026-01-01T00:00:00+00:00",
        origin_session_id=old.id,
    )
    # An unrelated schedule (no origin) must be left alone.
    await manager.db.save_schedule(
        schedule_id="s-other",
        agent_id=agent_id,
        name="other",
        prompt="ping",
        interval_seconds=300,
        created_at="2026-01-01T00:00:00+00:00",
    )

    new = await manager.archive_session(old.id)

    rows = {r["id"]: r for r in await manager.db.load_schedules(user_id=None)}
    # The origin-anchored schedule now points at the successor session.
    assert rows["s-origin"]["origin_session_id"] == new.id
    # The unrelated schedule is untouched.
    assert rows["s-other"]["origin_session_id"] is None
    # Only the repointed schedule was re-registered, with the new origin.
    assert [r["id"] for r in rescheduled] == ["s-origin"]
    assert rescheduled[0]["origin_session_id"] == new.id


@pytest.mark.asyncio
async def test_archive_repoints_origin_schedules_without_runner(manager):
    """The DB repoint happens even if no ScheduleRunner is wired (e.g. a
    headless context) — only the live re-register is skipped."""
    old = await _new(manager, name="Origin2", working_dir="/tmp")
    await manager.db.save_schedule(
        schedule_id="s-db-only",
        agent_id=old.agent_id,
        name="digest",
        prompt="summarize",
        interval_seconds=300,
        created_at="2026-01-01T00:00:00+00:00",
        origin_session_id=old.id,
    )

    new = await manager.archive_session(old.id)

    rows = await manager.db.load_schedules(user_id=None)
    assert rows[0]["origin_session_id"] == new.id


@pytest.mark.asyncio
async def test_archive_unknown_session_raises(manager):
    with pytest.raises(ValueError):
        await manager.archive_session("does-not-exist")


@pytest.mark.asyncio
async def test_archive_broadcasts_session_archived_event(manager):
    received: list[dict] = []
    manager.on_broadcast("test", lambda m: asyncio.sleep(0, result=received.append(m)))

    old = await _new(manager,name="X", working_dir="/tmp")
    new = await manager.archive_session(old.id)

    archived_evts = [m for m in received if m.get("type") == "session_archived"]
    assert len(archived_evts) == 1
    assert archived_evts[0]["old_session_id"] == old.id
    assert archived_evts[0]["new_session_id"] == new.id
    assert archived_evts[0]["name"] == "X"


# --------------------------------------------------------------- auth-expiry detection
# Reactive mid-turn 401 → flag the bound credential needs_reconnect and emit a
# re-authorize prompt (harness-credential-reauth.md §4).


class _FakeBackend(FakeRunBase):
    """Stand-in HarnessRun: yields a scripted event list and exposes a fixed
    stderr_text, so _run_backend's auth-expiry classifier can be exercised
    without a real CLI subprocess."""

    def __init__(self, events, stderr_text="", reusable=False):
        self._events = list(events)
        self.stderr_text = stderr_text
        # Opt-in: whether this stand-in claims its process survives the turn.
        self.reusable = reusable
        self.sent_turns: list[str] = []

    async def start(self, *args, **kwargs):
        pass

    def stream(self):
        async def _gen():
            for e in self._events:
                yield e
        return _gen()

    async def stop(self):
        pass


async def _bind_credential(manager, backend, secret="sk-ant-x"):
    from datetime import datetime

    from server.config import settings
    from server.crypto import encrypt

    cid = f"cred-{backend}"
    await manager.db.save_credential(
        credential_id=cid,
        backend=backend,
        label="Bound",
        auth_type="api_key" if backend == "claude-code" else "oauth",
        secret_encrypted=encrypt(secret, settings.auth_token),
        created_at=datetime.now(UTC).isoformat(), user_id=None,
    )
    # A directory-backed sign-in (Codex) is one only once its login finished:
    # its home holds the marker file (durable-sign-ins.md §3).
    from pathlib import Path

    from server.harness import get_harness

    profile = get_harness(backend).profile
    if profile.credential_style == "home_dir" and profile.credential_home is not None:
        home = Path(profile.credential_home(None, cid))
        home.mkdir(parents=True, exist_ok=True)
        (home / profile.credential_marker).write_text("{}")
    return cid


@pytest.mark.asyncio
async def test_auth_error_in_stderr_flags_credential_and_emits(manager, monkeypatch):
    """Claude 401 lands in stderr with no `result` — the turn is failed, the
    blob matches the claude harness patterns, so the bound credential is
    flagged and an `auth_expired` event is emitted."""
    cid = await _bind_credential(manager, "claude-code")
    agent = await manager.db.get_system_agent(user_id=None)
    session = await manager.create_session(
        agent["id"], "Auth", None, credential_id=cid, backend="claude-code"
    )
    fake = _FakeBackend(
        events=[],
        stderr_text="Failed to authenticate. API Error: 401 Invalid authentication credentials",
    )
    monkeypatch.setattr(manager, "_make_run", lambda *a, **k: fake)

    events = [e async for e in manager._run_backend(session, "hi")]

    auth = [e for e in events if e.get("code") == "auth_expired"]
    assert len(auth) == 1
    assert auth[0]["credential_id"] == cid
    assert auth[0]["backend"] == "claude-code"
    row = await manager.db.get_credential(cid, user_id=None)
    assert row["needs_reconnect"] is True
    assert row["status"] == "needs_reconnect"
    assert row["last_refresh_error_code"] == "invalid_credentials"


@pytest.mark.asyncio
async def test_auth_error_codex_result_content_flags_credential(manager, monkeypatch):
    """Codex surfaces auth failure as a `turn.failed` → is_error result whose
    content carries the message; detection reads it from the event stream."""
    from server.harness import HarnessEvent

    cid = await _bind_credential(manager, "codex", secret="/tmp/home")
    agent = await manager.db.get_system_agent(user_id=None)
    session = await manager.create_session(
        agent["id"], "AuthCodex", None, credential_id=cid, backend="codex"
    )
    fake = _FakeBackend(
        events=[
            HarnessEvent(
                type="result", is_error=True, content="stream error: 401 Unauthorized"
            )
        ]
    )
    monkeypatch.setattr(manager, "_make_run", lambda *a, **k: fake)

    events = [e async for e in manager._run_backend(session, "hi")]

    assert any(e.get("code") == "auth_expired" for e in events)
    row = await manager.db.get_credential(cid, user_id=None)
    assert row["needs_reconnect"] is True


@pytest.mark.asyncio
async def test_clean_turn_does_not_flag_credential(manager, monkeypatch):
    """A successful turn must never flag the credential, even if stderr happens
    to mention a 401 (e.g. a tool the model ran hit one)."""
    from server.harness import HarnessEvent

    cid = await _bind_credential(manager, "claude-code")
    agent = await manager.db.get_system_agent(user_id=None)
    session = await manager.create_session(
        agent["id"], "Clean", None, credential_id=cid, backend="claude-code"
    )
    fake = _FakeBackend(
        events=[HarnessEvent(type="result", is_error=False, session_id="s1")],
        stderr_text="a tool logged: API Error: 401 (from some third-party API)",
    )
    monkeypatch.setattr(manager, "_make_run", lambda *a, **k: fake)

    events = [e async for e in manager._run_backend(session, "hi")]

    assert not any(e.get("code") == "auth_expired" for e in events)
    row = await manager.db.get_credential(cid, user_id=None)
    assert row["needs_reconnect"] is False


@pytest.mark.asyncio
async def test_failed_codex_turn_with_tool_unauthorized_does_not_flag(manager, monkeypatch):
    """Vera review: a Codex turn that FAILS for a non-auth reason whose text
    merely contains "Unauthorized" (e.g. an MCP/connector 401 bubbling up) must
    NOT flag the harness credential — only auth-specific phrases do."""
    from server.harness import HarnessEvent

    cid = await _bind_credential(manager, "codex", secret="/tmp/home")
    agent = await manager.db.get_system_agent(user_id=None)
    session = await manager.create_session(
        agent["id"], "ToolFail", None, credential_id=cid, backend="codex"
    )
    fake = _FakeBackend(
        events=[
            HarnessEvent(
                type="result",
                is_error=True,
                content="turn failed: MCP server github returned Unauthorized",
            )
        ]
    )
    monkeypatch.setattr(manager, "_make_run", lambda *a, **k: fake)

    events = [e async for e in manager._run_backend(session, "hi")]

    assert not any(e.get("code") == "auth_expired" for e in events)
    row = await manager.db.get_credential(cid, user_id=None)
    assert row["needs_reconnect"] is False


# --------------------------------------------------------------- transient retry
# Provider-reliability failures (5xx / overloaded) → bounded same-prompt retry
# (harness-transient-retry.md §4).


class _SeqBackend(FakeRunBase):
    """One scripted attempt: records the prompt it was started with, yields a
    fixed event list, exposes stderr_text."""

    def __init__(self, events, stderr_text=""):
        self._events = list(events)
        self.stderr_text = stderr_text
        self.started_with = None
        self.started_resume = None

    async def start(self, prompt, working_dir=None, resume_id=None, **kwargs):
        self.started_with = prompt
        self.started_resume = resume_id

    def stream(self):
        async def _gen():
            for e in self._events:
                yield e
        return _gen()

    async def stop(self):
        pass


def _seq_factory(backends):
    it = iter(backends)

    def _factory(*args, **kwargs):
        return next(it)

    return _factory


@pytest.mark.asyncio
async def test_transient_error_retries_same_prompt_then_succeeds(manager, monkeypatch):
    from server.harness import HarnessEvent

    monkeypatch.setattr(type(manager), "_TRANSIENT_RETRY_BASE_DELAY", 0.0)
    agent = await manager.db.get_system_agent(user_id=None)
    session = await manager.create_session(
        agent["id"], "Transient", None, backend="claude-code"
    )
    attempt1 = _SeqBackend(
        events=[HarnessEvent(type="result", is_error=True,
                             content="API Error: 529 Overloaded")]
    )
    attempt2 = _SeqBackend(
        events=[
            HarnessEvent(type="text", content="hello at last"),
            HarnessEvent(type="result", is_error=False, session_id="s1"),
        ]
    )
    monkeypatch.setattr(manager, "_make_run", _seq_factory([attempt1, attempt2]))

    events = [e async for e in manager._run_backend(session, "hi")]

    assert any(e.get("code") == "transient_retry" for e in events)
    assert not any(e.get("code") == "transient_exhausted" for e in events)
    assert any(e.get("type") == "assistant_text" for e in events)
    # The retry re-ran the ORIGINAL prompt, not a "continue" resume.
    assert attempt2.started_with == "hi"


@pytest.mark.asyncio
async def test_dangling_resume_id_is_dropped_and_the_turn_starts_fresh(
    manager, monkeypatch
):
    """The engine lost the conversation this session is pinned to.

    Claude prints "No conversation found with session ID: <uuid>" on stderr and
    exits with a zero-turn, zero-cost error result. Retrying the same id fails
    identically forever, so the session is bricked — silently, with an empty
    turn — until the id is cleared. We clear it, say so, and re-run the same
    prompt once as a fresh engine-side conversation.
    """
    from server.harness import HarnessEvent

    agent = await manager.db.get_system_agent(user_id=None)
    session = await manager.create_session(
        agent["id"], "Stale", None, backend="claude-code"
    )
    session.claude_session_id = "7d06c77e-dead-beef"
    await manager.db.update_session_field(
        session.id, claude_session_id="7d06c77e-dead-beef"
    )
    await manager._persist_message(
        session,
        MessageContent(
            role=MessageRole.user, type="text", content="an earlier turn"
        ),
    )

    attempt1 = _SeqBackend(
        events=[HarnessEvent(type="result", is_error=True)],
        stderr_text="No conversation found with session ID: 7d06c77e-dead-beef",
    )
    attempt2 = _SeqBackend(
        events=[
            HarnessEvent(type="text", content="fresh start"),
            HarnessEvent(type="result", is_error=False, session_id="new-sid"),
        ]
    )
    monkeypatch.setattr(manager, "_make_run", _seq_factory([attempt1, attempt2]))

    events = [e async for e in manager._run_backend(session, "hi")]

    # The user is told, rather than left with a blank turn.
    assert any(e.get("code") == "stale_session" for e in events)
    assert any(e.get("type") == "assistant_text" for e in events)
    # The retry ran with NO resume id, and carried the session's own history
    # so the agent continues the conversation instead of appearing to forget
    # it — Octopus's transcript is the record; the engine's was a cache.
    assert attempt2.started_resume is None
    assert "<session-history" in attempt2.started_with
    assert "transcript-not-instructions" in attempt2.started_with
    assert "earlier turn" in attempt2.started_with  # the replayed message
    assert "<continue-from-here>\nhi\n</continue-from-here>" in attempt2.started_with
    # ...and the dead id is gone from memory and the DB, so the next turn
    # doesn't repeat the failure. The fresh conversation's id took its place.
    assert session.claude_session_id == "new-sid"
    rows = {r["id"]: r for r in await manager.db.load_sessions(user_id=None)}
    assert rows[session.id]["claude_session_id"] == "new-sid"


@pytest.mark.asyncio
async def test_stale_resume_recovery_only_fires_once_per_turn(manager, monkeypatch):
    """If the fresh conversation fails the same way, something else is wrong —
    don't spin."""
    from server.harness import HarnessEvent

    agent = await manager.db.get_system_agent(user_id=None)
    session = await manager.create_session(
        agent["id"], "Stale twice", None, backend="claude-code"
    )
    session.claude_session_id = "dead-1"
    stale = lambda: _SeqBackend(  # noqa: E731 - table of identical attempts
        events=[HarnessEvent(type="result", is_error=True)],
        stderr_text="No conversation found with session ID: dead-1",
    )
    attempts = [stale(), stale(), stale()]
    monkeypatch.setattr(manager, "_make_run", _seq_factory(attempts))

    events = [e async for e in manager._run_backend(session, "hi")]

    assert sum(1 for e in events if e.get("code") == "stale_session") == 1
    # Exactly two attempts: the original and one fresh retry.
    assert attempts[2].started_with is None


@pytest.mark.asyncio
async def test_stale_pattern_does_not_fire_without_a_resume_id(manager, monkeypatch):
    """No id to drop means this isn't the dangling-resume case — don't retry
    on a stray mention of the phrase."""
    from server.harness import HarnessEvent

    agent = await manager.db.get_system_agent(user_id=None)
    session = await manager.create_session(
        agent["id"], "No resume", None, backend="claude-code"
    )
    attempts = [
        _SeqBackend(
            events=[HarnessEvent(type="result", is_error=True)],
            stderr_text="No conversation found with session ID: whatever",
        ),
        _SeqBackend(events=[HarnessEvent(type="result", is_error=False)]),
    ]
    monkeypatch.setattr(manager, "_make_run", _seq_factory(attempts))

    events = [e async for e in manager._run_backend(session, "hi")]
    assert not any(e.get("code") == "stale_session" for e in events)
    assert attempts[1].started_with is None


@pytest.mark.asyncio
async def test_transient_retry_ignores_failed_attempts_resume_id(manager, monkeypatch):
    """Vera review: a failed no-output attempt can still emit `session_started`
    and mutate session.claude_session_id. The retry must re-run the ORIGINAL
    invocation (turn-start resume state), NOT `--resume <failed-id>`."""
    from server.harness import HarnessEvent

    monkeypatch.setattr(type(manager), "_TRANSIENT_RETRY_BASE_DELAY", 0.0)
    agent = await manager.db.get_system_agent(user_id=None)
    # Fresh session: no resume id at turn start.
    session = await manager.create_session(
        agent["id"], "TransientResume", None, backend="claude-code"
    )
    assert session.claude_session_id is None
    attempt1 = _SeqBackend(
        events=[
            HarnessEvent(type="session_started", session_id="failed-new-id"),
            HarnessEvent(type="result", is_error=True,
                         content="API Error: 529 Overloaded"),
        ]
    )
    attempt2 = _SeqBackend(
        events=[HarnessEvent(type="result", is_error=False, session_id="good-id")]
    )
    monkeypatch.setattr(manager, "_make_run", _seq_factory([attempt1, attempt2]))

    events = [e async for e in manager._run_backend(session, "hi")]

    assert any(e.get("code") == "transient_retry" for e in events)
    # The retry must NOT resume the failed attempt's session.
    assert attempt2.started_resume is None
    assert attempt2.started_with == "hi"


@pytest.mark.asyncio
async def test_transient_error_bounded_then_surfaces(manager, monkeypatch):
    from server.harness import HarnessEvent

    monkeypatch.setattr(type(manager), "_TRANSIENT_RETRY_BASE_DELAY", 0.0)
    agent = await manager.db.get_system_agent(user_id=None)
    session = await manager.create_session(
        agent["id"], "TransientBounded", None, backend="claude-code"
    )
    # initial + 2 retries all fail transiently → exhausted on the 3rd.
    fails = [
        _SeqBackend(events=[HarnessEvent(type="result", is_error=True,
                                         content="API Error: 503 Service Unavailable")])
        for _ in range(3)
    ]
    monkeypatch.setattr(manager, "_make_run", _seq_factory(fails))

    events = [e async for e in manager._run_backend(session, "hi")]

    retries = [e for e in events if e.get("code") == "transient_retry"]
    assert len(retries) == manager._MAX_TRANSIENT_RETRIES
    assert any(e.get("code") == "transient_exhausted" for e in events)


@pytest.mark.asyncio
async def test_transient_error_after_output_resumes_with_continue(manager, monkeypatch):
    """A transient failure AFTER output (the common mid-turn throttle) must
    retry by RESUMING with "continue" from the captured resume id — not re-run
    the prompt (which would duplicate) and not stop the session."""
    from server.harness import HarnessEvent

    monkeypatch.setattr(type(manager), "_TRANSIENT_RETRY_BASE_DELAY", 0.0)
    agent = await manager.db.get_system_agent(user_id=None)
    session = await manager.create_session(
        agent["id"], "TransientAfterOutput", None, backend="claude-code"
    )
    attempt1 = _SeqBackend(events=[
        HarnessEvent(type="session_started", session_id="sid1"),
        HarnessEvent(type="tool_use", tool_name="Bash", tool_input={}, tool_use_id="t1"),
        HarnessEvent(type="result", is_error=True,
                     content="API Error: Server is temporarily limiting requests "
                             "(not your usage limit) · Rate limited"),
    ])
    attempt2 = _SeqBackend(events=[HarnessEvent(type="result", is_error=False, session_id="sid1")])
    monkeypatch.setattr(manager, "_make_run", _seq_factory([attempt1, attempt2]))

    events = [e async for e in manager._run_backend(session, "hi")]

    assert any(e.get("code") == "transient_retry" for e in events)
    assert not any(e.get("code") == "transient_exhausted" for e in events)
    # The retry RESUMED the conversation: "continue" against the captured id,
    # not a re-run of the original prompt.
    assert attempt2.started_with == "continue"
    assert attempt2.started_resume == "sid1"


# --------------------------------------------------------------- turn watchdog
# turn-safety.md §3: a turn that goes silent (idle) or runs too long is stopped
# and surfaced, instead of hanging forever (the deep-research wedge).


class _StallBackend(FakeRunBase):
    """Yields `pre` events then blocks forever — until stop() unblocks it.
    Models a wedged turn (no terminal result)."""

    def __init__(self, pre=None):
        self.pre = list(pre or [])
        self.stopped = False
        self.stderr_text = ""
        self._unblock = asyncio.Event()

    async def start(self, *args, **kwargs):
        pass

    def stream(self):
        async def _gen():
            for e in self.pre:
                yield e
            await self._unblock.wait()  # stall until stop()
        return _gen()

    async def stop(self):
        self.stopped = True
        self._unblock.set()


@pytest.mark.asyncio
async def test_turn_idle_timeout_stops_and_surfaces(manager, monkeypatch):
    from server.config import settings as cfg

    monkeypatch.setattr(cfg, "turn_idle_timeout_seconds", 0.2)
    monkeypatch.setattr(cfg, "turn_max_seconds", 0)
    session = await _new(manager, "Stall")
    backend = _StallBackend()
    monkeypatch.setattr(manager, "_make_run", lambda *a, **k: backend)

    events = [e async for e in manager._run_backend(session, "hi")]

    assert any(e.get("code") == "turn_timeout" for e in events)
    assert backend.stopped is True


@pytest.mark.asyncio
async def test_fast_turn_not_killed_by_watchdog(manager, monkeypatch):
    from server.config import settings as cfg
    from server.harness import HarnessEvent

    monkeypatch.setattr(cfg, "turn_idle_timeout_seconds", 5)
    session = await _new(manager, "Fast")
    backend = _FakeBackend(
        events=[HarnessEvent(type="result", is_error=False, session_id="s1")]
    )
    monkeypatch.setattr(manager, "_make_run", lambda *a, **k: backend)

    events = [e async for e in manager._run_backend(session, "hi")]

    assert not any(e.get("code") == "turn_timeout" for e in events)


@pytest.mark.asyncio
async def test_turn_timeout_does_not_trigger_premature_exit_respawn(manager, monkeypatch):
    """A timed-out turn must return BEFORE the premature-exit "continue" respawn
    — even with the respawn preconditions (tool_use seen + a resume id) met."""
    from server.config import settings as cfg
    from server.harness import HarnessEvent

    monkeypatch.setattr(cfg, "turn_idle_timeout_seconds", 0.2)
    monkeypatch.setattr(cfg, "turn_max_seconds", 0)
    session = await _new(manager, "StallTool")  # claude-code → premature recovery on
    backend = _StallBackend(pre=[
        HarnessEvent(type="session_started", session_id="resume-1"),
        HarnessEvent(type="tool_use", tool_name="Bash", tool_input={}, tool_use_id="t1"),
    ])
    calls = {"n": 0}

    def factory(*a, **k):
        calls["n"] += 1
        return backend

    monkeypatch.setattr(manager, "_make_run", factory)

    events = [e async for e in manager._run_backend(session, "hi")]

    assert any(e.get("code") == "turn_timeout" for e in events)
    assert calls["n"] == 1  # not respawned with "continue"


class _DripBackend(FakeRunBase):
    """Yields a text event every `interval`s forever (so idle keeps resetting),
    until stop() unblocks it — to prove the OVERALL cap trips on a steadily-
    alive turn."""

    def __init__(self, interval=0.05):
        self.interval = interval
        self.stopped = False
        self.stderr_text = ""
        self._unblock = asyncio.Event()

    async def start(self, *args, **kwargs):
        pass

    def stream(self):
        from server.harness import HarnessEvent

        async def _gen():
            while not self._unblock.is_set():
                yield HarnessEvent(type="text", content="…")
                try:
                    await asyncio.wait_for(self._unblock.wait(), timeout=self.interval)
                except TimeoutError:
                    pass
        return _gen()

    async def stop(self):
        self.stopped = True
        self._unblock.set()


@pytest.mark.asyncio
async def test_turn_overall_cap_trips_even_with_steady_events(manager, monkeypatch):
    from server.config import settings as cfg

    monkeypatch.setattr(cfg, "turn_idle_timeout_seconds", 5)   # idle never trips
    monkeypatch.setattr(cfg, "turn_max_seconds", 0.3)          # overall does
    session = await _new(manager, "Drip")
    backend = _DripBackend()
    monkeypatch.setattr(manager, "_make_run", lambda *a, **k: backend)

    events = [e async for e in manager._run_backend(session, "hi")]

    timeout = next((e for e in events if e.get("code") == "turn_timeout"), None)
    assert timeout is not None
    assert "maximum duration" in timeout["message"]  # the overall-cap message
    assert backend.stopped is True


# --------------------------------------------------------------------------- #
# Streamed token deltas (inline-steering.md §4 S1)
# --------------------------------------------------------------------------- #


def test_text_delta_broadcasts_but_never_persists():
    """Deltas are a UI affordance, not history. The completed block that
    follows is the message; persisting deltas too would duplicate every answer
    in the transcript."""
    from server.harness.events import HarnessEvent

    mgr = SessionManager()
    ev = HarnessEvent(type="text_delta", content="partial")
    assert mgr._event_to_message_content(ev) is None
    assert mgr._event_to_ws_message("s1", ev) == {
        "type": "assistant_delta",
        "session_id": "s1",
        "content": "partial",
    }


def test_empty_text_delta_sends_no_frame():
    from server.harness.events import HarnessEvent

    mgr = SessionManager()
    assert mgr._event_to_ws_message("s1", HarnessEvent(type="text_delta", content="")) is None


def test_flush_text_deltas_joins_and_drains():
    """The coalescing buffer batches tokens into one frame and empties itself,
    so a caller can flush unconditionally without checking first."""
    mgr = SessionManager()
    buf: list[str] = []
    assert mgr._flush_text_deltas("s1", buf) is None  # nothing buffered

    buf.extend(["he", "llo", " there"])
    frame = mgr._flush_text_deltas("s1", buf)
    assert frame == {
        "type": "assistant_delta",
        "session_id": "s1",
        "content": "hello there",
    }
    assert buf == []                                   # drained in place
    assert mgr._flush_text_deltas("s1", buf) is None   # and stays drained


def test_flush_uses_one_wire_shape():
    """The flush helper must not hand-roll the frame — one definition of the
    wire format, or the two drift."""
    from server.harness.events import HarnessEvent

    mgr = SessionManager()
    buf = ["x"]
    assert mgr._flush_text_deltas("s1", buf) == mgr._event_to_ws_message(
        "s1", HarnessEvent(type="text_delta", content="x")
    )



# --------------------------------------------------------------------------- #
# Held CLI processes (inline-steering.md §7)
# --------------------------------------------------------------------------- #


def _held_session(mgr, backend, held_at=0.0, session_id="s-held"):
    """A session standing in for one that finished a turn holding a process."""
    from server.session_manager import Session

    sess = Session(id=session_id, name="held", working_dir="/tmp")
    sess._backend = backend
    sess._held_run_at = held_at
    mgr.sessions[session_id] = sess
    return sess


def test_non_reusable_backend_is_never_reused():
    """A backend whose prompt lives in argv is one process per turn by
    construction — asking to reuse it must return nothing, not a dead handle."""
    mgr = SessionManager()
    backend = _FakeBackend([], reusable=False)
    sess = _held_session(mgr, backend)
    assert mgr._reusable_run(sess, "/tmp", None, None, None) is None


def test_dead_process_is_not_reused():
    mgr = SessionManager()
    backend = _FakeBackend([], reusable=True)
    backend.is_alive = lambda: False
    sess = _held_session(mgr, backend)
    assert mgr._reusable_run(sess, "/tmp", None, None, None) is None


def test_reuse_refused_when_the_spawn_config_changed(monkeypatch):
    """Everything a process bakes in at spawn — persona, model, tools, MCP set,
    credential — is unchangeable afterwards. If any of it moved, the held
    process must be abandoned rather than silently serve the old config."""
    mgr = SessionManager()
    held = _FakeBackend([], reusable=True)
    held.spawn_signature = lambda wd, cred: "OLD-CONFIG"
    sess = _held_session(mgr, held)

    fresh = _FakeBackend([], reusable=True)
    fresh.spawn_signature = lambda wd, cred: "NEW-CONFIG"
    monkeypatch.setattr(mgr, "_make_run", lambda *a, **k: fresh)

    assert mgr._reusable_run(sess, "/tmp", None, None, None) is None


def test_reuse_accepted_when_the_config_is_unchanged(monkeypatch):
    mgr = SessionManager()
    held = _FakeBackend([], reusable=True)
    sess = _held_session(mgr, held)
    monkeypatch.setattr(mgr, "_make_run", lambda *a, **k: _FakeBackend([], reusable=True))
    assert mgr._reusable_run(sess, "/tmp", None, None, None) is held


async def test_reaper_drops_idle_processes_and_keeps_fresh_ones():
    """Idle past the cutoff goes; recently used stays. A reaped session is not
    broken — its next turn just spawns again."""
    import time as _time

    from server.session_manager import _HELD_PROCESS_IDLE_SECONDS

    mgr = SessionManager()
    now = _time.monotonic()
    stale = _FakeBackend([], reusable=True)
    fresh = _FakeBackend([], reusable=True)
    s_stale = _held_session(mgr, stale, held_at=now - _HELD_PROCESS_IDLE_SECONDS - 1, session_id="stale")
    s_fresh = _held_session(mgr, fresh, held_at=now, session_id="fresh")

    assert await mgr.reap_held_processes() == 1
    assert s_stale._backend is None and s_stale._held_run_at is None
    assert s_fresh._backend is fresh


async def test_reaper_caps_total_held_processes():
    """Memory is the cost of holding a process (~255MB each), so only a bounded
    number are kept — the least recently used are dropped first."""
    import time as _time

    from server.session_manager import _MAX_HELD_PROCESSES

    mgr = SessionManager()
    now = _time.monotonic()
    sessions = [
        _held_session(mgr, _FakeBackend([], reusable=True), held_at=now - i, session_id=f"s{i}")
        for i in range(_MAX_HELD_PROCESSES + 2)
    ]
    assert await mgr.reap_held_processes() == 2
    # The two oldest went; the newest survive.
    assert sessions[-1]._backend is None and sessions[-2]._backend is None
    assert all(s._backend is not None for s in sessions[:_MAX_HELD_PROCESSES])


async def test_reaper_leaves_a_running_turn_alone():
    """A process mid-turn is not idle, however long ago it last finished one."""
    mgr = SessionManager()
    backend = _FakeBackend([], reusable=True)
    sess = _held_session(mgr, backend, held_at=0.0)

    async def forever():
        await asyncio.sleep(3600)

    sess._active_task = asyncio.create_task(forever())
    try:
        assert await mgr.reap_held_processes() == 0
        assert sess._backend is backend
    finally:
        sess._active_task.cancel()


async def test_held_cap_is_enforced_without_the_reaper():
    """The cap must hold on its own. The reaper is a background task that
    doesn't run in tests and ticks every 30s in production, so if the bound
    depended on it, finished sessions would each pin ~255MB in between — which
    is how the backend suite got OOM-killed while this was being built."""
    import time as _time

    from server.session_manager import _MAX_HELD_PROCESSES

    mgr = SessionManager()
    now = _time.monotonic()
    olds = [
        _held_session(mgr, _FakeBackend([], reusable=True), held_at=now - 100 + i, session_id=f"old{i}")
        for i in range(_MAX_HELD_PROCESSES + 3)
    ]
    current = _held_session(mgr, _FakeBackend([], reusable=True), held_at=now, session_id="current")

    await mgr._enforce_held_cap(keep_session_id="current")

    still_held = [s for s in mgr.sessions.values() if s._backend is not None]
    assert len(still_held) <= _MAX_HELD_PROCESSES
    # The session that just finished keeps its process...
    assert current._backend is not None
    # ...and the oldest were the ones released.
    assert olds[0]._backend is None


async def test_held_cap_never_touches_a_running_turn():
    from server.session_manager import _MAX_HELD_PROCESSES

    mgr = SessionManager()
    busy = _held_session(mgr, _FakeBackend([], reusable=True), held_at=0.0, session_id="busy")

    async def forever():
        await asyncio.sleep(3600)

    busy._active_task = asyncio.create_task(forever())
    for i in range(_MAX_HELD_PROCESSES + 2):
        _held_session(mgr, _FakeBackend([], reusable=True), held_at=1.0 + i, session_id=f"idle{i}")
    try:
        await mgr._enforce_held_cap()
        assert busy._backend is not None
    finally:
        busy._active_task.cancel()


async def test_shutdown_sweep_is_bounded_by_a_hung_process():
    """A CLI that won't die must not hold up server shutdown. stop() already
    escalates stdin-close → SIGTERM → SIGKILL; if even that doesn't return, the
    sweep abandons it rather than hanging the process forever."""
    import time as _time

    from server.session_manager import _HELD_STOP_TIMEOUT

    class _HangingStop(FakeRunBase):
        reusable = True

        async def stop(self):
            await asyncio.sleep(3600)

    mgr = SessionManager()
    sess = _held_session(mgr, _HangingStop(), held_at=_time.monotonic())

    t0 = _time.monotonic()
    stopped = await mgr.stop_all_held_processes()
    elapsed = _time.monotonic() - t0

    assert elapsed < _HELD_STOP_TIMEOUT + 1.0
    assert stopped == 0            # it never confirmed it died
    assert sess._backend is None   # but we've let go of it either way


async def test_interrupt_releases_the_session_handle_immediately(manager):
    """An interrupted process is being torn down in the background, so the
    session must let go of it at once. With process reuse, a next turn that
    found it still briefly alive would hand its prompt to a dying CLI."""
    session = await _new(manager, "InterruptHandle")

    class _SlowStop(FakeRunBase):
        reusable = True
        stopped = False

        async def stop(self):
            await asyncio.sleep(0.2)
            _SlowStop.stopped = True

        async def interrupt(self):
            await self.stop()

    backend = _SlowStop()
    session._backend = backend
    session._held_run_at = 1.0

    async def busy():
        await asyncio.sleep(30)

    session._inner_task = asyncio.create_task(busy())
    try:
        await manager.interrupt(session.id)
        # Released synchronously, before the teardown finishes.
        assert session._backend is None
        assert session._held_run_at is None
        assert manager._reusable_run(session, "/tmp", None, None, None) is None
    finally:
        if not session._inner_task.done():
            session._inner_task.cancel()
        await asyncio.sleep(0.3)


# --------------------------------------------------------------------------- #
# Inline steering (inline-steering.md §8-§9)
# --------------------------------------------------------------------------- #


def _steerable_session(mgr, open_window=True, session_id="s-steer"):
    from server.session_manager import Session

    sess = Session(id=session_id, name="steer", working_dir="/tmp")
    sess._steer_open = open_window
    mgr.sessions[session_id] = sess
    return sess


async def test_steer_accepted_while_the_window_is_open():
    from server.session_manager import QueuedPrompt

    mgr = SessionManager()
    sess = _steerable_session(mgr)
    accepted = await mgr._try_steer(sess, QueuedPrompt(prompt="not that file", attachment_ids=[]))
    assert accepted is True
    assert [q.prompt for q in sess._steer_queue] == ["not that file"]
    assert sess._steer_ready.is_set()


async def test_steer_refused_once_the_window_shuts():
    """Past `result` the CLI is idle, so a frame would start a whole new turn
    rather than steer this one. Refusing here sends it to the normal queue."""
    from server.session_manager import QueuedPrompt

    mgr = SessionManager()
    sess = _steerable_session(mgr, open_window=False)
    assert await mgr._try_steer(sess, QueuedPrompt(prompt="too late", attachment_ids=[])) is False
    assert sess._steer_queue == []


async def test_steer_backlog_is_bounded():
    """It's a person typing. Past the cap the message queues for the next turn
    instead of being refused outright — it still runs."""
    from server.session_manager import _MAX_PENDING_STEERS, QueuedPrompt

    mgr = SessionManager()
    sess = _steerable_session(mgr)
    for i in range(_MAX_PENDING_STEERS):
        assert await mgr._try_steer(sess, QueuedPrompt(prompt=f"m{i}", attachment_ids=[])) is True
    assert await mgr._try_steer(sess, QueuedPrompt(prompt="overflow", attachment_ids=[])) is False
    assert len(sess._steer_queue) == _MAX_PENDING_STEERS


async def test_a_message_with_attachments_is_never_steered():
    """The frame channel carries text. A message with files queues, so the
    agent sees the same prompt shape it would have seen as its own turn."""
    from server.session_manager import QueuedPrompt

    mgr = SessionManager()
    sess = _steerable_session(mgr)
    queued = QueuedPrompt(prompt="look at this", attachment_ids=["a1"])
    assert await mgr._try_steer(sess, queued) is False


async def test_writer_delivers_steers_and_persists_them_after_the_write():
    """A steer is persisted when it's actually handed over, so the transcript
    order matches what the engine saw — not when it was typed."""
    from server.session_manager import QueuedPrompt

    mgr = SessionManager()
    sess = _steerable_session(mgr)
    written: list[str] = []
    persisted: list[str] = []
    broadcast: list[dict] = []

    class _Backend(FakeRunBase):
        reusable = True

        async def send_user_frame(self, text, frame_uuid=None):
            written.append(text)
            return "uuid"

    async def fake_persist(session, content):
        persisted.append(content.content)
        return len(persisted)

    mgr._persist_message = fake_persist
    mgr._broadcast = lambda ev: broadcast.append(ev) or asyncio.sleep(0)

    await mgr._try_steer(sess, QueuedPrompt(prompt="stop that", attachment_ids=[]))
    task = asyncio.create_task(mgr._steer_writer(sess, _Backend()))
    await asyncio.sleep(0.05)
    async with sess._steer_lock:
        sess._steer_open = False
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass

    assert written == ["stop that"]
    assert persisted == ["stop that"]
    assert [e["type"] for e in broadcast] == ["steered"]


async def test_writer_wakes_without_waiting_for_an_event():
    """The writer waits on the steer queue, not on the event stream. During a
    long tool call no events arrive at all, and that is exactly when someone
    reaches for the keyboard."""
    from server.session_manager import QueuedPrompt

    mgr = SessionManager()
    sess = _steerable_session(mgr)
    delivered = asyncio.Event()

    class _Backend(FakeRunBase):
        reusable = True

        async def send_user_frame(self, text, frame_uuid=None):
            delivered.set()
            return "uuid"

    mgr._persist_message = lambda s, c: asyncio.sleep(0)
    mgr._broadcast = lambda ev: asyncio.sleep(0)

    task = asyncio.create_task(mgr._steer_writer(sess, _Backend()))
    await asyncio.sleep(0.02)          # writer is idle, no events anywhere
    await mgr._try_steer(sess, QueuedPrompt(prompt="stop", attachment_ids=[]))
    await asyncio.wait_for(delivered.wait(), timeout=1.0)   # woke on its own
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


async def test_a_process_mid_turn_is_never_reused(monkeypatch):
    """Reuse makes a live process reachable from more paths than before. Two
    turns sharing one stdin would interleave their prompts into a single
    conversation, so a process with a turn in flight is never handed out."""
    mgr = SessionManager()
    backend = _FakeBackend([], reusable=True)
    sess = _held_session(mgr, backend)
    monkeypatch.setattr(mgr, "_make_run", lambda *a, **k: _FakeBackend([], reusable=True))

    sess._steer_open = True          # a turn is running
    assert mgr._reusable_run(sess, "/tmp", None, None, None) is None
    sess._steer_open = False         # turn over
    assert mgr._reusable_run(sess, "/tmp", None, None, None) is backend


async def test_declining_reuse_stops_the_old_process(manager, monkeypatch):
    """Declining to reuse must not just overwrite the handle. The old process
    is live and ~255MB; if nothing points at it, neither the reaper nor
    shutdown can reach it, and a suite of such turns exhausts the machine —
    which is exactly how the backend suite got OOM-killed twice."""
    session = await _new(manager, "Respawn")

    stopped: list[str] = []

    class _Old(FakeRunBase):
        reusable = True

        async def stop(self):
            stopped.append("old")

    class _New(FakeRunBase):
        async def start(self, *a, **k):
            pass

        def stream(self):
            async def _gen():
                from server.harness import HarnessEvent
                yield HarnessEvent(type="result", session_id="sid")
            return _gen()

        async def stop(self):
            stopped.append("new")

    session._backend = _Old()
    session._held_run_at = 1.0
    # Config moved, so reuse is refused.
    monkeypatch.setattr(manager, "_reusable_run", lambda *a, **k: None)
    monkeypatch.setattr(manager, "_make_run", lambda *a, **k: _New())

    async for _ in manager._run_backend(session, "hello"):
        pass

    assert "old" in stopped, "the orphaned process was never stopped"


async def test_injected_turns_are_never_steered(manager):
    """bg-task results, delegation replies, schedules and application builds
    all arrive through `start_message`. Each is a turn in its
    own right, carrying a marker prefix the model reads as a fresh instruction
    — steering one into the middle of an unrelated turn delivers it somewhere
    it was never meant to land. Only the composer opts in."""
    session = await _new(manager, "Injected")
    session._steer_open = True

    async def busy():
        await asyncio.sleep(30)

    session._active_task = asyncio.create_task(busy())
    try:
        await manager.start_message(session.id, "[bg-task-result] output here")
        assert session._steer_queue == []
        assert [q.prompt for q in session._pending_queue] == [
            "[bg-task-result] output here"
        ]

        # The composer's own path does steer.
        await manager.start_message(session.id, "actually, stop", steerable=True)
        assert [q.prompt for q in session._steer_queue] == ["actually, stop"]
    finally:
        session._active_task.cancel()


@pytest.mark.asyncio
async def test_a_spawn_that_raises_surfaces_its_own_error(manager):
    """A failure starting the CLI must reach the caller as itself.

    `_run_backend`'s `finally` closes the steering window, and `steer_writer`
    used to be bound *inside* the `try` — so a spawn that raised unwound through
    an unbound name and the caller saw `UnboundLocalError` instead of the real
    failure. Found while splitting the method (polish-2026-09.md §3 A1.5); the
    binding moved above the block, and this is what says so.
    """
    session = await _new(manager, "SpawnFails")

    class ExplodingBackend(FakeRunBase):
        name = "exploding"
        stopped = False

        async def start(self, prompt, working_dir, resume_id=None, credential=None):
            raise RuntimeError("no such binary")

        def stream(self):  # pragma: no cover - never reached
            async def _gen():
                yield None
            return _gen()

        async def stop(self):
            ExplodingBackend.stopped = True

    manager._make_run = lambda s, agent=None, connectors=None: ExplodingBackend()  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="no such binary"):
        _ = [m async for m in manager._run_backend(session, "go")]

    # And the teardown still ran: a spawn failure must not leak the handle.
    assert ExplodingBackend.stopped is True
    assert session._backend is None


@pytest.mark.asyncio
async def test_a_session_model_overrides_the_agents(manager):
    """What `/model` is for: this conversation on a different model, without
    repointing the agent every other session runs on.

    Resolution order is session, then agent, then nothing at all — and
    "nothing" has to stay possible, because that is how the CLI is told to use
    its own default rather than a name Octopus invented.
    """
    import uuid as _uuid
    from datetime import datetime

    now = datetime.now(UTC).isoformat()
    aid = _uuid.uuid4().hex[:12]
    await manager.db.save_agent(
        agent_id=aid,
        name="Tiered",
        created_at=now,
        updated_at=now,
        model="sonnet", user_id=None,
    )
    agent = await manager.db.get_agent(aid, user_id=None)
    session = await manager.create_session(aid, "S")

    argv, _ = manager._make_run(session, agent).build_argv("hi", session.working_dir, None)
    assert argv[argv.index("--model") + 1] == "sonnet", "the agent's model"

    session.model = "opus"
    argv, _ = manager._make_run(session, agent).build_argv("hi", session.working_dir, None)
    assert argv[argv.index("--model") + 1] == "opus", "the session's wins"

    # Neither set: no --model at all, so the CLI uses its own default.
    session.model = None
    bare = await manager.db.get_agent(aid, user_id=None)
    bare["model"] = None
    argv, _ = manager._make_run(session, bare).build_argv("hi", session.working_dir, None)
    assert "--model" not in argv


@pytest.mark.asyncio
async def test_a_persisted_message_records_when_it_was_written(manager):
    """Hovering a message shows its time, which needs the row to carry one.

    Asserted on both paths that matter: the stored row (so a reload has it) and
    the `MessageContent` the caller goes on to broadcast (so the live event has
    it too, without a refetch).
    """
    from server.models import MessageContent, MessageRole

    session = await _new(manager, "Timed")
    msg = MessageContent(role=MessageRole.user, type="text", content="hello")
    assert msg.created_at is None

    seq = await manager._persist_message(session, msg)
    assert msg.created_at, "the caller's message is stamped, for the WS event"

    rows = await manager.db.load_messages(session.id)
    stored = next(r for r in rows if r["seq"] == seq)
    assert stored["created_at"] == msg.created_at

    # Parses, and is UTC-aware rather than a bare local string.
    from datetime import datetime as _dt

    parsed = _dt.fromisoformat(stored["created_at"])
    assert parsed.tzinfo is not None


@pytest.mark.asyncio
async def test_the_ws_event_carries_the_row_it_was_persisted_as(manager):
    """`_tag_persisted` is the one place that says "this event is that row" —
    seq for dedupe, created_at for the time, both from the same write."""
    from server.models import MessageContent, MessageRole

    session = await _new(manager, "Tagged")
    msg = MessageContent(role=MessageRole.assistant, type="text", content="hi")
    seq = await manager._persist_message(session, msg)

    event: dict = {"type": "message", "session_id": session.id}
    manager._tag_persisted(event, seq, msg)
    assert event["seq"] == seq
    assert event["created_at"] == msg.created_at

    # A message that was never persisted (no DB) must not invent either field.
    untagged: dict = {"type": "message"}
    manager._tag_persisted(untagged, None, MessageContent(role=MessageRole.user, type="text"))
    assert "seq" not in untagged and "created_at" not in untagged
