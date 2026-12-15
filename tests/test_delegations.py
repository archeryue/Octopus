"""Tests for agent-to-agent delegation (agent-collaboration.md Phase 1).

Covers:
  * Schema migration adds `parent_session_id` (FK SET NULL on parent
    delete) and `delegation_request`; `origin='delegation'` round-trips.
  * `DelegationManager` agent-name resolution: case-insensitive,
    missing → 404 (None), ambiguous → 409, self-delegation → 409.
  * Cycle + depth guards on the parent chain.
  * Reply / error / cancellation injection paths produce the right
    structured prompt back into the parent session via
    `SessionManager.start_message`.
  * Multiple concurrent delegations under the same target agent.
  * Bridge broadcast scoping skips delegation children automatically
    (no chat ever maps to a delegation session id).
  * The way in: `/api/v1/delegations` with the asking session's own
    bearer — what `octox agents ask` and `octox delegations
    follow-up|cancel|answer` send (octo-cli.md §8) — and the SPA's
    session-scoped list and cancel, which stay.
  * A child's `octox ask` question: the delegation stays open across the
    turn the child ended to wait for it, and the parent is told about it
    without being asked to answer it.

We use real DelegationManager instances bound to per-test in-memory
SessionManagers. The parent session's `start_message` is patched in
the broadcast-injection tests so we never spawn a real harness — the
captured prompts are what matters.
"""

from __future__ import annotations

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from server.agent_manager import AgentManager
from server.api_v1 import PREFIX
from server.database import Database
from server.delegations import (
    DEPTH_CAP,
    DelegationError,
    DelegationManager,
)
from server.delegations import (
    delegation_manager as singleton_delegation_manager,
)
from server.main import app
from server.mcp_identity import mint
from server.routers import agents as agents_mod
from server.routers import schedules as schedules_mod
from server.scheduler import ScheduleRunner
from server.session_manager import session_manager
from tests.fake_run import FakeRunBase
from tests.test_api_v1 import world  # noqa: F401  (fixture)

TOKEN = "changeme"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def _octo(session_id: str) -> dict[str, str]:
    """The bearer `octox` carries inside a session (pre-accounts era)."""
    return {"Authorization": f"Bearer {mint(session_id, None, None)}"}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def db():
    d = Database(":memory:")
    await d.initialize()
    yield d
    await d.close()


@pytest.fixture
async def mgr(db):
    """Per-test SessionManager bound to a per-test DB."""
    from server.session_manager import SessionManager

    m = SessionManager()
    await m.initialize(db)
    yield m


@pytest.fixture
async def dm(mgr, db):
    """Per-test DelegationManager bound to the test session manager.
    A fresh instance every test so registries don't leak across cases."""
    dm = DelegationManager()
    dm.bind(session_mgr=mgr, db=db)
    yield dm
    dm.shutdown()


async def _turn_begins(mgr, sid: str, prompt: str) -> None:
    """A queued turn starts, as the session manager announces it: with the
    prompt it carries. The fakes here take a prompt and run nothing."""
    await mgr._broadcast({"type": "user_message", "session_id": sid, "content": prompt})


async def _make_agent(db, name: str) -> dict:
    am = AgentManager(db)
    return await am.create_agent(name=name, user_id=None)


async def _make_session(
    mgr, agent_id: str, *, name: str = "S", origin: str = "user",
    parent_session_id: str | None = None,
):
    return await mgr.create_session(
        agent_id=agent_id,
        name=name,
        working_dir="/tmp",
        origin=origin,
        parent_session_id=parent_session_id,
    )


# ---------------------------------------------------------------------------
# Schema migration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_schema_has_new_columns(db):
    cols = {row[1] for row in await db._column_info("sessions")}
    assert "parent_session_id" in cols
    assert "delegation_request" in cols


@pytest.mark.asyncio
async def test_origin_delegation_round_trips(mgr, db):
    parent_agent = await db.get_system_agent(user_id=None)
    child_agent = await _make_agent(db, "Vera")
    parent = await _make_session(mgr, parent_agent["id"], name="parent")
    child = await mgr.create_session(
        agent_id=child_agent["id"],
        name="vera-child",
        working_dir="/tmp",
        origin="delegation",
        parent_session_id=parent.id,
        delegation_request="please review",
    )
    assert child.origin == "delegation"
    assert child.parent_session_id == parent.id
    assert child.delegation_request == "please review"

    # Persists across a reload from the DB.
    rows = await db.load_sessions(user_id=None)
    raw = next(r for r in rows if r["id"] == child.id)
    assert raw["origin"] == "delegation"
    assert raw["parent_session_id"] == parent.id
    assert raw["delegation_request"] == "please review"


@pytest.mark.asyncio
async def test_parent_delete_sets_null_on_child(mgr, db):
    parent_agent = await db.get_system_agent(user_id=None)
    child_agent = await _make_agent(db, "Vera")
    parent = await _make_session(mgr, parent_agent["id"])
    child = await mgr.create_session(
        agent_id=child_agent["id"],
        name="c",
        working_dir="/tmp",
        origin="delegation",
        parent_session_id=parent.id,
        delegation_request="r",
    )
    await db.delete_session(parent.id)
    rows = await db.load_sessions(user_id=None)
    raw = next(r for r in rows if r["id"] == child.id)
    assert raw["parent_session_id"] is None
    # The child itself survives — orphaning beats mass-delete.
    assert raw["id"] == child.id


# ---------------------------------------------------------------------------
# Agent resolution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_target_agent_case_insensitive(dm, db):
    await _make_agent(db, "Vera")
    assert (await dm._resolve_target_agent("vera", user_id=None))["name"] == "Vera"
    assert (await dm._resolve_target_agent("VERA", user_id=None))["name"] == "Vera"
    assert (await dm._resolve_target_agent("  Vera  ", user_id=None))["name"] == "Vera"


@pytest.mark.asyncio
async def test_resolve_target_agent_missing_returns_none(dm, db):
    assert await dm._resolve_target_agent("nobody", user_id=None) is None


# ---------------------------------------------------------------------------
# start_delegation: end-to-end happy path + guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_files_resolved_against_working_dir(
    dm, mgr, db, monkeypatch, tmp_path
):
    """Plan §5.7: file paths are resolved against the parent's
    working_dir and missing entries are flagged. Verifies the prompt
    composer no longer leaves relative paths verbatim (which made the
    'absolute under <working_dir>' claim a lie)."""
    started: list[tuple[str, str]] = []

    async def fake_start_message(sid, prompt, attachment_ids=None):
        started.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", fake_start_message)
    # Build a real working dir with one file that exists and one
    # that doesn't, plus an absolute path to verify it passes through.
    wd = tmp_path / "ws"
    wd.mkdir()
    (wd / "real.tsx").write_text("hello")
    abs_real = tmp_path / "abs.txt"
    abs_real.write_text("there")

    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await mgr.create_session(
        agent_id=octo["id"], name="parent", working_dir=str(wd),
    )
    await dm.start_delegation(
        parent_session_id=parent.id,
        agent_name="vera",
        request="review",
        files=["real.tsx", str(abs_real), "missing.tsx"], user_id=None,
    )
    assert started
    _, prompt = started[0]
    # Relative path resolved against working_dir.
    assert str((wd / "real.tsx").resolve()) in prompt
    # Absolute path passes through unchanged (modulo .resolve()).
    assert str(abs_real.resolve()) in prompt
    # Missing path is flagged so the child doesn't trust it.
    assert "(not found)" in prompt
    # Prompt text now reflects the resolution semantics.
    assert "paths resolved against" in prompt


@pytest.mark.asyncio
async def test_delegation_session_archived_after_terminal_inject(
    dm, mgr, db, monkeypatch
):
    """Plan §5.2 with Vera's round-2 nuance: a delegation child is
    archived when its OWN terminal turn has been injected into its
    parent — NOT on generic idle (which would prematurely archive an
    intermediate parent that's waiting for its own child to reply).
    Verifies _inject_terminal drives auto_archive_scheduled_session
    itself, so the chain work is genuinely complete by the time the
    archive runs."""
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    child = mgr.get_session(rec.delegation_id, user_id=None)
    assert child is not None
    child._active_task = None
    # Drive the terminal event. _inject_terminal should both inject
    # into the parent AND archive the child.
    await mgr._broadcast({
        "type": "result", "session_id": rec.delegation_id, "is_error": False,
    })
    assert rec.state == "completed"
    assert mgr.get_session(rec.delegation_id, user_id=None) is None


def _script(mgr, monkeypatch, says):
    """Real turns, with `says(session, prompt)` where the CLI would be."""

    async def run(session, prompt):
        yield {"type": "assistant_text", "session_id": session.id,
               "content": await says(session, prompt)}
        yield {"type": "result", "session_id": session.id, "is_error": False}

    monkeypatch.setattr(mgr, "_run_backend", run)


async def _until(check):
    async with asyncio.timeout(5):
        while not check():
            await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_a_child_is_put_away_after_a_real_turn(dm, mgr, db, monkeypatch):
    """The test above sets the child idle by hand. In a real turn the answer is
    final while the child's own task is still winding down, and the archive
    that ran there always found it busy: children stayed open until the next
    restart. Its CLI process has to go with it, for nobody else would stop it
    once the session is out of the live map."""
    stopped = []

    class Held(FakeRunBase):
        async def stop(self):
            stopped.append(1)

    async def says(session, prompt):
        if session.origin == "delegation":
            session._backend = Held()
            return "42"
        return "relayed"

    _script(mgr, monkeypatch, says)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    await _until(lambda: rec.delegation_id not in mgr.sessions)
    await _until(lambda: rec.delegation_id not in mgr._archiving)
    assert stopped == [1]
    rows = await db.load_sessions(include_archived=True, user_id=None)
    assert next(r for r in rows if r["id"] == rec.delegation_id)["archived"]
    # A follow-up finds it and goes on in it.
    await dm.follow_up_delegation(
        parent_session_id=parent.id, delegation_id=rec.delegation_id,
        request="and again?", user_id=None,
    )
    await _until(lambda: rec.state == "completed" and rec.delegation_id not in mgr.sessions)
    await _until(lambda: parent._active_task is None or parent._active_task.done())


@pytest.mark.asyncio
async def test_a_message_that_arrives_as_the_queue_runs_dry_is_run(mgr, db, monkeypatch):
    """The turn's task is still alive while the idle notice goes out, so a
    message then was queued behind a task that had stopped looking."""
    heard = []

    async def says(session, prompt):
        heard.append(prompt)
        return "ok"

    _script(mgr, monkeypatch, says)
    octo = await db.get_system_agent(user_id=None)
    sess = await _make_session(mgr, octo["id"])
    told = 0

    async def notice(session):
        nonlocal told
        told += 1
        if told == 1:
            await mgr.start_message(session.id, "just then")

    monkeypatch.setattr(mgr, "_fire_session_idle_notification", notice)
    await mgr.start_message(sess.id, "first")
    await sess._active_task
    assert heard == ["first", "just then"]


@pytest.mark.asyncio
async def test_idle_handler_does_not_archive_delegation_child(
    dm, mgr, db, monkeypatch
):
    """Vera's round-2 BLOCKING finding: the generic idle hook used to
    archive delegation children, breaking nested chains. The
    intermediate parent (Vera in Octo→Vera→Pete) is idle while
    waiting for its grandchild's reply; archiving it from the idle
    path would orphan the grandchild's terminal turn.

    _AUTO_ARCHIVE_ORIGINS no longer includes 'delegation' — only
    'schedule'. The auto_archive_scheduled_session helper itself
    still ACCEPTS delegation origin (it's how DelegationManager
    archives after terminal inject), but the idle path no longer
    calls it for delegation children."""
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    child = mgr.get_session(rec.delegation_id, user_id=None)
    assert child is not None
    # The session is still alive; the auto-archive idle-origins set
    # does NOT include "delegation", so a generic idle wouldn't fire
    # the helper for it.
    assert "delegation" not in mgr._AUTO_ARCHIVE_ORIGINS
    # Confirm: even with the child quiesced, the auto-archive helper
    # archives it when called directly (the DelegationManager path),
    # but it's never called from the idle hook for a delegation child.
    child._active_task = None
    ok = await mgr.auto_archive_scheduled_session(rec.delegation_id)
    assert ok is True  # helper still accepts delegation origin
    assert mgr.get_session(rec.delegation_id, user_id=None) is None


@pytest.mark.asyncio
async def test_auto_archive_skips_user_origin_sessions(mgr, db, monkeypatch):
    """Sanity check: the auto-archive helper still respects origin —
    user-origin sessions must NOT be auto-archived even when the
    helper is called directly."""
    octo = await db.get_system_agent(user_id=None)
    sess = await _make_session(mgr, octo["id"], origin="user")
    sess._active_task = None
    ok = await mgr.auto_archive_scheduled_session(sess.id)
    assert ok is False
    assert mgr.get_session(sess.id, user_id=None) is not None


@pytest.mark.asyncio
async def test_orphaned_delegation_archived_on_restart(db):
    """A restart wipes DelegationManager._records (in-memory only) and
    kills the child's subprocess, so a delegation child that was live at
    restart can never finish or auto-archive itself — it would linger
    forever in the sidebar's hidden-delegation count. SessionManager's
    boot-time sweep archives such orphans; a healthy user-origin session
    is left untouched."""
    from server.session_manager import SessionManager

    # Boot 1: a normal parent + a live delegation child (mid-flight when
    # the process dies).
    m1 = SessionManager()
    await m1.initialize(db)
    octo = await db.get_system_agent(user_id=None)
    vera = await _make_agent(db, "Vera")
    parent = await _make_session(m1, octo["id"], name="parent")
    child = await m1.create_session(
        agent_id=vera["id"], name="vera-child", working_dir="/tmp",
        origin="delegation", parent_session_id=parent.id,
        delegation_request="r",
    )
    assert child.id in m1.sessions  # live before the restart

    # Boot 2: a fresh manager over the same DB — the run registry is gone.
    m2 = SessionManager()
    await m2.initialize(db)

    # The orphaned delegation child is swept into the archive and dropped
    # from memory; the user-origin parent survives as a live session.
    assert child.id not in m2.sessions
    assert parent.id in m2.sessions
    rows = {r["id"]: r for r in await db.load_sessions(include_archived=True, user_id=None)}
    assert rows[child.id]["archived"]
    assert not rows[parent.id]["archived"]


@pytest.mark.asyncio
async def test_nested_chain_intermediate_stays_alive_while_grandchild_runs(
    dm, mgr, db, monkeypatch
):
    """The full Vera scenario: Octo asks Vera, Vera asks Pete and
    ends her turn. Vera is now idle waiting for Pete. With the
    pre-fix behaviour, Vera would be archived on idle and Pete's
    reply would land on a missing session. With the fix, Vera stays
    alive until her OWN terminal event fires.

    Vera caught the round-2 version of this test using
    ``_noop_start_message``, which silently absorbed missing-parent
    injections and therefore couldn't observe the original bug. This
    revision uses a fake that mirrors the real ``start_message``'s
    failure mode: it raises when the target session id is no longer
    in the in-memory map. So if anything regresses to archiving Vera
    while Pete is still running, Pete's `_inject_terminal` will fail
    the assertion via the captured exception list, not silently
    succeed.
    """
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    await _make_agent(db, "Pete")
    octo_sess = await _make_session(mgr, octo["id"], name="octo-user")

    from server import delegations as _delegations_module

    delivered: list[tuple[str, str]] = []
    inject_errors: list[str] = []

    async def faithful_start_message(sid, prompt, attachment_ids=None):
        # Mirror SessionManager.start_message: ValueError when the
        # target session id is no longer in the in-memory map. Any
        # archival-too-early bug surfaces here as an exception that
        # the DelegationManager's logger absorbs — we capture it via
        # monkeypatching logger.exception below so the test fails
        # rather than passing under the bug.
        if sid not in mgr.sessions:
            raise ValueError(f"Session {sid} not found")
        delivered.append((sid, prompt))

    def capture_logger_exception(msg, *args, **kwargs):
        # When DelegationManager._inject_terminal catches a missing-
        # parent error, it logs via logger.exception. We capture that
        # so a regression to the original bug becomes a hard failure.
        try:
            inject_errors.append(msg % args if args else msg)
        except Exception:
            inject_errors.append(str(msg))

    monkeypatch.setattr(mgr, "start_message", faithful_start_message)
    monkeypatch.setattr(
        _delegations_module.logger,
        "exception",
        capture_logger_exception,
    )

    # Octo → Vera.
    vera_rec = await dm.start_delegation(
        parent_session_id=octo_sess.id, agent_name="vera", request="r1", user_id=None,
    )
    vera_sess = mgr.get_session(vera_rec.delegation_id, user_id=None)
    assert vera_sess is not None
    # Vera → Pete.
    pete_rec = await dm.start_delegation(
        parent_session_id=vera_sess.id, agent_name="pete", request="r2", user_id=None,
    )
    # Vera is now waiting for Pete; she has no active work of her own.
    vera_sess._active_task = None

    # Drive session_manager's actual idle hook for Vera (mirror of
    # _consume_message's post-queue-drain block). With the round-2
    # fix in place, "delegation" is NOT in _AUTO_ARCHIVE_ORIGINS so
    # this is a no-op; if a future change re-adds it (the original
    # bug), Vera gets archived here and Pete's reply below fails.
    # Vera flagged that the test relied on an adjacent test to catch
    # this directly; this in-place hook makes the nested-chain test
    # self-sufficient at proving the whole bug.
    if vera_sess.origin in mgr._AUTO_ARCHIVE_ORIGINS:
        await mgr.auto_archive_scheduled_session(vera_sess.id)

    # Drive Pete to terminal. If Vera was archived too early,
    # faithful_start_message raises and capture_logger_exception
    # records it — the assertions below fail.
    await mgr._broadcast({
        "type": "result",
        "session_id": pete_rec.delegation_id,
        "is_error": False,
    })
    assert not inject_errors, (
        f"Pete's reply failed to reach Vera — Vera was archived "
        f"too early. Captured errors: {inject_errors!r}"
    )
    # Pete's reply actually landed on Vera's session id.
    assert any(sid == vera_rec.delegation_id for sid, _ in delivered), (
        f"Pete's terminal injection didn't target Vera. "
        f"delivered={delivered!r}"
    )
    # Pete's session is archived now that his chain work is done.
    assert mgr.get_session(pete_rec.delegation_id, user_id=None) is None
    # Vera is STILL alive — she hasn't fired her own terminal yet.
    assert mgr.get_session(vera_rec.delegation_id, user_id=None) is not None

    # Vera's turn 1 ends — the turn that only asked Pete. Even though Pete is
    # already done (he answered above, before she wrapped up), that turn isn't
    # her answer, so it must not finalise or archive her: Pete's reply is
    # queued into her session and she still owes Octo the relay.
    await mgr._broadcast({
        "type": "result",
        "session_id": vera_rec.delegation_id,
        "is_error": False,
    })
    assert mgr.get_session(vera_rec.delegation_id, user_id=None) is not None, (
        "Vera was archived on the turn that merely asked Pete"
    )

    # Turn 2 — the relay Pete's reply woke her for — fires her own terminal.
    await _turn_begins(
        mgr, *next(d for d in delivered if d[1].startswith("[agent-reply:Pete "))
    )
    await mgr._broadcast({
        "type": "result",
        "session_id": vera_rec.delegation_id,
        "is_error": False,
    })
    assert not inject_errors, (
        f"Vera's reply failed to reach Octo. Captured errors: "
        f"{inject_errors!r}"
    )
    # Vera is archived now. Octo (root user session) is untouched.
    assert mgr.get_session(vera_rec.delegation_id, user_id=None) is None
    assert mgr.get_session(octo_sess.id, user_id=None) is octo_sess


@pytest.mark.asyncio
async def test_start_delegation_happy_path(dm, mgr, db, monkeypatch):
    # Disable real harness spawn — we only want to verify the wiring.
    started: list[tuple[str, str]] = []

    async def fake_start_message(sid, prompt, attachment_ids=None):
        started.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", fake_start_message)

    parent_agent = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, parent_agent["id"], name="parent")

    rec = await dm.start_delegation(
        parent_session_id=parent.id,
        agent_name="vera",
        request="review the dashboard",
        files=["web/src/Dashboard.tsx"], user_id=None,
    )
    assert rec.state == "running"
    assert rec.delegation_id != parent.id
    assert rec.target_agent_name == "Vera"
    assert rec.parent_session_id == parent.id

    # A child session row exists with origin=delegation, parent set.
    child = mgr.get_session(rec.delegation_id, user_id=None)
    assert child is not None
    assert child.origin == "delegation"
    assert child.parent_session_id == parent.id
    assert child.delegation_request == "review the dashboard"
    assert child.working_dir == parent.working_dir  # inherited

    # The child's first turn was kicked off — the composed prompt
    # mentions the parent agent and the request, and lists files.
    assert started, "expected start_message to be called on the child"
    sid, prompt = started[0]
    assert sid == rec.delegation_id
    assert "Octo" in prompt  # default system agent's name
    assert "review the dashboard" in prompt
    assert "web/src/Dashboard.tsx" in prompt


@pytest.mark.asyncio
async def test_start_delegation_rejects_empty_request(dm, mgr, db, monkeypatch):
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    await _make_agent(db, "Vera")
    parent_agent = await db.get_system_agent(user_id=None)
    parent = await _make_session(mgr, parent_agent["id"])
    with pytest.raises(DelegationError) as excinfo:
        await dm.start_delegation(
            parent_session_id=parent.id,
            agent_name="vera",
            request="   ", user_id=None,
        )
    assert excinfo.value.status_code == 400


@pytest.mark.asyncio
async def test_start_delegation_unknown_parent(dm):
    with pytest.raises(DelegationError) as excinfo:
        await dm.start_delegation(
            parent_session_id="nonexistent",
            agent_name="vera",
            request="hi", user_id=None,
        )
    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_start_delegation_unknown_target(dm, mgr, db, monkeypatch):
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    parent_agent = await db.get_system_agent(user_id=None)
    parent = await _make_session(mgr, parent_agent["id"])
    with pytest.raises(DelegationError) as excinfo:
        await dm.start_delegation(
            parent_session_id=parent.id,
            agent_name="ghost",
            request="hi", user_id=None,
        )
    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_start_delegation_rejects_self(dm, mgr, db, monkeypatch):
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    parent_agent = await db.get_system_agent(user_id=None)
    parent = await _make_session(mgr, parent_agent["id"])
    with pytest.raises(DelegationError) as excinfo:
        await dm.start_delegation(
            parent_session_id=parent.id,
            agent_name=parent_agent["name"],
            request="hi", user_id=None,
        )
    assert excinfo.value.status_code == 409
    assert "yourself" in str(excinfo.value)


@pytest.mark.asyncio
async def test_cycle_rejected(dm, mgr, db, monkeypatch):
    """Octo → Vera → Octo is rejected at the cycle check."""
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    vera = await _make_agent(db, "Vera")

    # Octo's user session
    octo_sess = await _make_session(mgr, octo["id"], name="octo-user")
    # Vera child under Octo
    vera_sess = await mgr.create_session(
        agent_id=vera["id"],
        name="vera",
        working_dir="/tmp",
        origin="delegation",
        parent_session_id=octo_sess.id,
        delegation_request="r",
    )
    # Now Vera tries to ask Octo — cycle.
    with pytest.raises(DelegationError) as excinfo:
        await dm.start_delegation(
            parent_session_id=vera_sess.id,
            agent_name=octo["name"],
            request="back to you", user_id=None,
        )
    assert excinfo.value.status_code == 409
    assert "Cycle" in str(excinfo.value)


@pytest.mark.asyncio
async def test_chain_walk_rejects_session_id_cycle(dm, mgr, db, monkeypatch):
    """If the parent_session_id pointers form a session-id cycle
    (corrupted, not a real agent cycle), fail closed rather than
    silently treating the chain as terminated. The cycle is forced
    in memory after a valid creation, so the SQLite FK on
    parent_session_id (which would catch the obvious construction
    error) doesn't apply."""
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    a = await _make_agent(db, "A")
    # Build a valid 2-session chain first so the FK is satisfied.
    sess_a = await _make_session(mgr, octo["id"], name="a")
    sess_b = await mgr.create_session(
        agent_id=a["id"], name="b", working_dir="/tmp",
        origin="delegation", parent_session_id=sess_a.id,
        delegation_request="r",
    )
    # Force the cycle in memory only — corrupting the in-memory
    # pointer chain without touching the DB. _check_chain walks via
    # mgr.get_session which reads the in-memory map.
    sess_a.parent_session_id = sess_b.id
    with pytest.raises(DelegationError) as ex:
        await dm.start_delegation(
            parent_session_id=sess_a.id, agent_name="vera", request="r", user_id=None,
        )
    assert ex.value.status_code == 409
    assert "session-id cycle" in str(ex.value)


@pytest.mark.asyncio
async def test_chain_walk_falls_back_to_db_for_archived_ancestor(
    dm, mgr, db, monkeypatch
):
    """Vera's round-3 finding: after the auto-archive-after-terminal
    fix, a delegation child can legitimately have its parent archived
    in the DB. If the user then unarchives the child, ``octox agents ask``
    from it must still succeed — the walk consults the DB for any
    ancestor missing from the in-memory map. Without this fallback,
    every fresh delegation from an unarchived child would 409 with
    "no longer exists"."""
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    vera = await _make_agent(db, "Vera")
    await _make_agent(db, "Pete")
    # Build a valid chain Octo (root) → Vera-child (delegation).
    octo_sess = await _make_session(mgr, octo["id"], name="octo")
    vera_child = await mgr.create_session(
        agent_id=vera["id"], name="vera-child", working_dir="/tmp",
        origin="delegation", parent_session_id=octo_sess.id,
        delegation_request="r",
    )
    # Evict octo_sess from the in-memory map as if it had been
    # archived. The DB row is still there.
    mgr.sessions.pop(octo_sess.id, None)
    # `octox agents ask` from Vera-child to Pete should still work — the DB
    # fallback finds the archived ancestor and the walk completes
    # cleanly. With Vera + Pete + Octo's archived agent in the
    # chain, we still satisfy the depth+cycle checks.
    rec = await dm.start_delegation(
        parent_session_id=vera_child.id, agent_name="pete", request="r", user_id=None,
    )
    assert rec.state == "running"


@pytest.mark.asyncio
async def test_chain_walk_rejects_truly_missing_ancestor(
    dm, mgr, db, monkeypatch
):
    """Only fail-closed when the ancestor is gone from BOTH memory
    AND the DB. A stale parent_session_id pointing at a hard-deleted
    row still produces a 409 — that's actual corruption, not a
    legitimate archived state."""
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    ancestor = await _make_session(mgr, octo["id"], name="ancestor")
    child = await mgr.create_session(
        agent_id=octo["id"], name="orphan", working_dir="/tmp",
        origin="delegation", parent_session_id=ancestor.id,
        delegation_request="r",
    )
    # Evict from memory AND from the DB so the fallback also misses.
    mgr.sessions.pop(ancestor.id, None)
    await db.delete_session(ancestor.id)
    with pytest.raises(DelegationError) as ex:
        await dm.start_delegation(
            parent_session_id=child.id, agent_name="vera", request="r", user_id=None,
        )
    assert ex.value.status_code == 409
    assert "neither memory nor the database" in str(ex.value)


@pytest.mark.asyncio
async def test_depth_cap_rejected(dm, mgr, db, monkeypatch):
    """A 4th delegation hop is rejected (DEPTH_CAP=3)."""
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    a = await _make_agent(db, "A")
    b = await _make_agent(db, "B")
    c = await _make_agent(db, "C")
    d = await _make_agent(db, "D")

    root = await _make_session(mgr, octo["id"], name="root")
    s_a = await mgr.create_session(
        agent_id=a["id"], name="a", working_dir="/tmp",
        origin="delegation", parent_session_id=root.id, delegation_request="r",
    )
    s_b = await mgr.create_session(
        agent_id=b["id"], name="b", working_dir="/tmp",
        origin="delegation", parent_session_id=s_a.id, delegation_request="r",
    )
    s_c = await mgr.create_session(
        agent_id=c["id"], name="c", working_dir="/tmp",
        origin="delegation", parent_session_id=s_b.id, delegation_request="r",
    )
    # Chain so far: 3 delegation hops (A, B, C). Adding D would make 4.
    with pytest.raises(DelegationError) as excinfo:
        await dm.start_delegation(
            parent_session_id=s_c.id, agent_name=d["name"], request="r", user_id=None,
        )
    assert excinfo.value.status_code == 409
    assert str(DEPTH_CAP) in str(excinfo.value)


# ---------------------------------------------------------------------------
# Broadcast → injection
# ---------------------------------------------------------------------------


async def _noop_start_message(sid, prompt, attachment_ids=None):
    return None


@pytest.mark.asyncio
async def test_reply_injection_on_result(dm, mgr, db, monkeypatch):
    """assistant_text + result(is_error=False) → [agent-reply:...] turn."""
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"], name="parent")
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    # First call was the child's start_message; clear it so we only
    # see the injection.
    injected.clear()

    cid = rec.delegation_id
    await mgr._broadcast({"type": "assistant_text", "session_id": cid, "content": "Reviewed. "})
    await mgr._broadcast({"type": "assistant_text", "session_id": cid, "content": "Looks good."})
    await mgr._broadcast({"type": "result", "session_id": cid, "is_error": False})

    assert rec.state == "completed"
    assert rec.finished_at is not None
    assert len(injected) == 1
    target_sid, prompt = injected[0]
    assert target_sid == parent.id
    assert prompt.startswith(f"[agent-reply:Vera delegation={cid}]")
    assert "Reviewed. Looks good." in prompt


@pytest.mark.asyncio
async def test_parent_delegation_waits_for_its_own_sub_delegation(
    dm, mgr, db, monkeypatch
):
    """Octo → Vera → Pete: Vera's turn-1 result must NOT finalise her.

    `octox agents ask` is asynchronous, so Vera's first turn ends the instant she has
    asked Pete — "awaiting Pete's reply" is not her answer. Finalising there
    relayed that non-answer to Octo and auto-archived Vera's session while Pete
    was still running, so Pete's reply could never be relayed
    (agent-collaboration.md §5: "Pete replies, Vera relays, Octo summarises").
    Vera stays running until she has no sub-delegation in flight.
    """
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    await _make_agent(db, "Pete")
    parent = await _make_session(mgr, octo["id"], name="parent")

    vera_rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="ask pete", user_id=None,
    )
    vera_sid = vera_rec.delegation_id
    pete_rec = await dm.start_delegation(
        parent_session_id=vera_sid, agent_name="pete", request="reply HOP-7", user_id=None,
    )
    pete_sid = pete_rec.delegation_id
    injected.clear()

    # Turn 1: Vera says she's asked Pete, then her turn ends.
    await mgr._broadcast(
        {"type": "assistant_text", "session_id": vera_sid, "content": "Awaiting Pete."}
    )
    await mgr._broadcast({"type": "result", "session_id": vera_sid, "is_error": False})
    assert vera_rec.state == "running", "Vera finalised before Pete answered"
    assert injected == [], f"Octo was told {injected!r} before Pete replied"

    # Pete answers → his terminal injection wakes Vera (into HER session).
    await mgr._broadcast(
        {"type": "assistant_text", "session_id": pete_sid, "content": "HOP-7"}
    )
    await mgr._broadcast({"type": "result", "session_id": pete_sid, "is_error": False})
    assert pete_rec.state == "completed"
    assert [sid for sid, _ in injected] == [vera_sid]
    [(_, pete_reply)] = injected
    injected.clear()

    # Turn 2: Vera relays. No sub-delegation in flight now, so she finalises
    # and Octo finally hears the token.
    await _turn_begins(mgr, vera_sid, pete_reply)
    await mgr._broadcast(
        {"type": "assistant_text", "session_id": vera_sid, "content": "Pete says HOP-7"}
    )
    await mgr._broadcast({"type": "result", "session_id": vera_sid, "is_error": False})
    assert vera_rec.state == "completed"
    assert len(injected) == 1
    target_sid, prompt = injected[0]
    assert target_sid == parent.id
    assert prompt.startswith(f"[agent-reply:Vera delegation={vera_sid}]")
    assert "HOP-7" in prompt


@pytest.mark.asyncio
async def test_parent_delegation_waits_when_its_sub_delegation_finished_first(
    dm, mgr, db, monkeypatch
):
    """Same chain, inverted timing: Pete answers BEFORE Vera's turn-1 result.

    `_has_running_children` samples at the instant the turn ends, so a fast
    grandchild — or merely a slow wrap-up on Vera's own turn — leaves nothing
    in flight even though the relay turn hasn't happened yet. Vera was then
    finalised with "Delegation started to Pete … waiting for their reply" as
    her answer, and Pete's real reply, already queued into her session, was
    dropped because her record was no longer running.

    The real-CLI `test_real_three_hop_chain` caught this, but only on runs slow
    enough to invert the two events. What decides the deferral is that Vera
    ASKED someone during the turn, not whether they happen to still be working
    when it ends.
    """
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    await _make_agent(db, "Pete")
    parent = await _make_session(mgr, octo["id"], name="parent")

    vera_rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="ask pete", user_id=None,
    )
    vera_sid = vera_rec.delegation_id
    pete_rec = await dm.start_delegation(
        parent_session_id=vera_sid, agent_name="pete", request="reply HOP-7", user_id=None,
    )
    pete_sid = pete_rec.delegation_id
    injected.clear()

    # Pete is quick: he answers while Vera is still wrapping up turn 1. His
    # terminal injection lands in Vera's session, queued behind that turn.
    await mgr._broadcast(
        {"type": "assistant_text", "session_id": pete_sid, "content": "HOP-7"}
    )
    await mgr._broadcast({"type": "result", "session_id": pete_sid, "is_error": False})
    assert pete_rec.state == "completed"
    assert [sid for sid, _ in injected] == [vera_sid]
    [(_, pete_reply)] = injected
    injected.clear()

    # Only now does Vera's turn 1 end. Nothing is running under her — but she
    # still owes Octo the relay, so she must not finalise here.
    await mgr._broadcast(
        {
            "type": "assistant_text",
            "session_id": vera_sid,
            "content": "Delegation started to Pete. Waiting for their reply.",
        }
    )
    await mgr._broadcast({"type": "result", "session_id": vera_sid, "is_error": False})
    assert vera_rec.state == "running", "Vera finalised on the turn that only asked Pete"
    assert injected == [], f"Octo was told {injected!r} instead of Pete's answer"

    # Turn 2 — woken by Pete's reply — is the relay, and it finalises her.
    await _turn_begins(mgr, vera_sid, pete_reply)
    await mgr._broadcast(
        {"type": "assistant_text", "session_id": vera_sid, "content": "Pete says HOP-7"}
    )
    await mgr._broadcast({"type": "result", "session_id": vera_sid, "is_error": False})
    assert vera_rec.state == "completed"
    assert len(injected) == 1
    target_sid, prompt = injected[0]
    assert target_sid == parent.id
    assert prompt.startswith(f"[agent-reply:Vera delegation={vera_sid}]")
    assert "HOP-7" in prompt


@pytest.mark.asyncio
async def test_plain_delegation_finalises_on_its_first_result(
    dm, mgr, db, monkeypatch
):
    """The deferral must not leak onto ordinary one-hop delegations.

    Only a child that asked someone else waits for a second turn; a child that
    simply answers finalises on its first result, as it always has.
    """
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"], name="parent")

    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="just answer", user_id=None,
    )
    injected.clear()

    await mgr._broadcast(
        {"type": "assistant_text", "session_id": rec.delegation_id, "content": "done"}
    )
    await mgr._broadcast(
        {"type": "result", "session_id": rec.delegation_id, "is_error": False}
    )
    assert rec.state == "completed"
    assert [sid for sid, _ in injected] == [parent.id]
    assert "done" in injected[0][1]


@pytest.mark.asyncio
async def test_parent_delegation_still_fails_fast_on_error(dm, mgr, db, monkeypatch):
    """The wait-for-children rule must not swallow failures: an error result
    finalises immediately even with a sub-delegation in flight, otherwise a
    crashed middle agent would hang its caller forever."""
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    await _make_agent(db, "Pete")
    parent = await _make_session(mgr, octo["id"], name="parent")

    vera_rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="ask pete", user_id=None,
    )
    await dm.start_delegation(
        parent_session_id=vera_rec.delegation_id, agent_name="pete", request="r", user_id=None,
    )
    injected.clear()

    await mgr._broadcast(
        {"type": "result", "session_id": vera_rec.delegation_id, "is_error": True}
    )
    assert vera_rec.state == "failed"
    assert [sid for sid, _ in injected] == [parent.id]


@pytest.mark.asyncio
async def test_error_injection_on_result_error(dm, mgr, db, monkeypatch):
    """result(is_error=True) → [agent-error:...] turn, state=failed."""
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    injected.clear()

    cid = rec.delegation_id
    await mgr._broadcast({"type": "result", "session_id": cid, "is_error": True})

    assert rec.state == "failed"
    assert len(injected) == 1
    _, prompt = injected[0]
    assert prompt.startswith(f"[agent-error:Vera delegation={cid}")


@pytest.mark.asyncio
async def test_error_injection_on_error_event(dm, mgr, db, monkeypatch):
    """An explicit error event from the child also terminates."""
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    injected.clear()

    cid = rec.delegation_id
    await mgr._broadcast({
        "type": "error", "session_id": cid, "message": "harness died",
    })

    assert rec.state == "failed"
    assert "harness died" in rec.error
    assert len(injected) == 1


@pytest.mark.asyncio
async def test_post_terminal_events_ignored(dm, mgr, db, monkeypatch):
    """Once a delegation is terminal, late events don't reopen it."""
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    cid = rec.delegation_id
    await mgr._broadcast({"type": "result", "session_id": cid, "is_error": False})
    state_before = rec.state
    await mgr._broadcast({"type": "assistant_text", "session_id": cid, "content": "late"})
    await mgr._broadcast({"type": "result", "session_id": cid, "is_error": True})
    assert rec.state == state_before


@pytest.mark.asyncio
async def test_empty_reply_gets_placeholder(dm, mgr, db, monkeypatch):
    """A child that ends successfully without any assistant_text still
    gets a reply injection, with a placeholder body."""
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    injected.clear()
    cid = rec.delegation_id
    await mgr._broadcast({"type": "result", "session_id": cid, "is_error": False})
    _, prompt = injected[0]
    assert "without producing any text" in prompt


# ---------------------------------------------------------------------------
# Cancellation, listing, concurrency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_delegation(dm, mgr, db, monkeypatch):
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    async def fake_interrupt(sid):
        return True

    monkeypatch.setattr(mgr, "start_message", capture)
    monkeypatch.setattr(mgr, "interrupt", fake_interrupt)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    injected.clear()
    updated = await dm.cancel_delegation(rec.delegation_id, reason="user clicked stop")
    assert updated.state == "cancelled"
    assert len(injected) == 1
    _, prompt = injected[0]
    assert "agent-error:Vera" in prompt
    assert "user clicked stop" in prompt
    # Idempotent.
    again = await dm.cancel_delegation(rec.delegation_id)
    assert again.state == "cancelled"


# ---------------------------------------------------------------------------
# follow_up_delegation: continue a prior delegation in the same child session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_follow_up_happy_path(dm, mgr, db, monkeypatch):
    """Octo asks Vera, Vera replies + her session auto-archives. Octo
    follows up with a new round in the same session. The child is
    unarchived, the record is reset to running, and the new request
    flows to start_message — Vera will see her previous round in
    her transcript when she resumes."""
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"], name="octo")
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="round 1", user_id=None,
    )
    # Drive Vera to terminal so she auto-archives.
    await mgr._broadcast({
        "type": "result", "session_id": rec.delegation_id, "is_error": False,
    })
    assert rec.state == "completed"
    assert mgr.get_session(rec.delegation_id, user_id=None) is None  # archived

    # Follow up.
    injected.clear()
    updated = await dm.follow_up_delegation(
        parent_session_id=parent.id,
        delegation_id=rec.delegation_id,
        request="round 2 — please re-check finding 3", user_id=None,
    )
    # Same identity, fresh round.
    assert updated.delegation_id == rec.delegation_id
    assert updated.state == "running"
    assert updated.request == "round 2 — please re-check finding 3"
    assert updated.captured_text == []
    assert updated.error is None
    assert updated.finished_at is None
    assert updated._terminal_injected is False
    # Child is back in the live map.
    assert mgr.get_session(rec.delegation_id, user_id=None) is not None
    # The new request was delivered to the child's session.
    assert injected
    sid, prompt = injected[0]
    assert sid == rec.delegation_id
    assert "follow-up" in prompt.lower()
    assert "round 2 — please re-check finding 3" in prompt
    # The full chain still works: Vera's NEW reply lands on Octo.
    injected.clear()
    await mgr._broadcast({
        "type": "assistant_text",
        "session_id": rec.delegation_id,
        "content": "Re-checked. Looks fixed.",
    })
    await mgr._broadcast({
        "type": "result", "session_id": rec.delegation_id, "is_error": False,
    })
    assert updated.state == "completed"
    octo_injects = [p for s, p in injected if s == parent.id]
    assert len(octo_injects) == 1
    assert "Re-checked. Looks fixed." in octo_injects[0]


@pytest.mark.asyncio
async def test_follow_up_rejects_while_running(dm, mgr, db, monkeypatch):
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    assert rec.state == "running"
    with pytest.raises(DelegationError) as ex:
        await dm.follow_up_delegation(
            parent_session_id=parent.id,
            delegation_id=rec.delegation_id,
            request="round 2", user_id=None,
        )
    assert ex.value.status_code == 409
    assert "still running" in str(ex.value)


@pytest.mark.asyncio
async def test_follow_up_rejects_unknown_delegation(dm, mgr, db, monkeypatch):
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    parent = await _make_session(mgr, octo["id"])
    with pytest.raises(DelegationError) as ex:
        await dm.follow_up_delegation(
            parent_session_id=parent.id,
            delegation_id="ghost",
            request="hi", user_id=None,
        )
    assert ex.value.status_code == 404


@pytest.mark.asyncio
async def test_follow_up_rejects_wrong_parent(dm, mgr, db, monkeypatch):
    """A delegation can only be followed up by its OWN parent — a
    different session can't continue someone else's conversation."""
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent_a = await _make_session(mgr, octo["id"], name="A")
    parent_b = await _make_session(mgr, octo["id"], name="B")
    rec = await dm.start_delegation(
        parent_session_id=parent_a.id, agent_name="vera", request="r", user_id=None,
    )
    await mgr._broadcast({
        "type": "result", "session_id": rec.delegation_id, "is_error": False,
    })
    with pytest.raises(DelegationError) as ex:
        await dm.follow_up_delegation(
            parent_session_id=parent_b.id,
            delegation_id=rec.delegation_id,
            request="hi", user_id=None,
        )
    assert ex.value.status_code == 404


@pytest.mark.asyncio
async def test_follow_up_rejects_empty_request(dm, mgr, db, monkeypatch):
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    await mgr._broadcast({
        "type": "result", "session_id": rec.delegation_id, "is_error": False,
    })
    with pytest.raises(DelegationError) as ex:
        await dm.follow_up_delegation(
            parent_session_id=parent.id,
            delegation_id=rec.delegation_id,
            request="   ", user_id=None,
        )
    assert ex.value.status_code == 400


@pytest.mark.asyncio
async def test_route_follow_up_requires_live_parent(client, monkeypatch):
    """Vera-round-5 finding: a follow-up from a parent session that's
    no longer in the live sessions map (archived / deleted between
    rounds) must 404 — otherwise the manager would round-reset the
    record and start the child, then silently drop the terminal
    turn because there's no live parent to inject into."""
    async def noop(sid, prompt, attachment_ids=None):
        return None

    monkeypatch.setattr(session_manager, "start_message", noop)

    agents = (await client.get("/api/agents", headers=HEADERS)).json()
    octo = next(a for a in agents if a["is_system"])
    await _post_agent(client, "Vera")
    parent = await _post_session(client, octo["id"])
    create = await client.post(
        f"{PREFIX}/delegations",
        json={"agent": "vera", "request": "round 1"},
        headers=_octo(parent["id"]),
    )
    did = create.json()["delegation_id"]
    await session_manager._broadcast({
        "type": "result", "session_id": did, "is_error": False,
    })
    # Evict the parent session from the live map (simulating archive
    # / hard delete between rounds).
    session_manager.sessions.pop(parent["id"], None)

    # The session's own bearer is refused once it is not live; the install's
    # operator, who may act for any session, meets the route's own check.
    for headers in (_octo(parent["id"]), HEADERS):
        r = await client.post(
            f"{PREFIX}/delegations/{did}/follow-up",
            json={"request": "round 2"},
            headers=headers,
        )
        assert r.status_code in (401, 404), r.text
    assert r.status_code == 404
    # The record must still be in its terminal state — the route
    # rejected before round-reset, so subsequent attempts (if the
    # user unarchives the parent) still see the original state.
    rec = await singleton_delegation_manager.get_delegation(did)
    assert rec is not None
    assert rec.state == "completed"


@pytest.mark.asyncio
async def test_route_follow_up(client, monkeypatch):
    """HTTP path mirrors the manager: 200/201 happy path; 404 for
    unknown delegation; 409 while running."""
    async def noop(sid, prompt, attachment_ids=None):
        return None

    monkeypatch.setattr(session_manager, "start_message", noop)

    agents = (await client.get("/api/agents", headers=HEADERS)).json()
    octo = next(a for a in agents if a["is_system"])
    await _post_agent(client, "Vera")
    parent = await _post_session(client, octo["id"])
    create = await client.post(
        f"{PREFIX}/delegations",
        json={"agent": "vera", "request": "round 1"},
        headers=_octo(parent["id"]),
    )
    did = create.json()["delegation_id"]

    # Drive the delegation to terminal via the broadcast bus so the
    # record can be followed-up.
    await session_manager._broadcast({
        "type": "result", "session_id": did, "is_error": False,
    })

    r = await client.post(
        f"{PREFIX}/delegations/{did}/follow-up",
        json={"request": "round 2"},
        headers=_octo(parent["id"]),
    )
    assert r.status_code in (200, 201), r.text
    body = r.json()
    assert body["delegation_id"] == did
    assert body["state"] == "running"
    assert body["request"] == "round 2"


@pytest.mark.asyncio
async def test_cancel_cascades_to_descendants(dm, mgr, db, monkeypatch):
    """Vera's round-3 finding: cancelling a delegation must cascade
    to its descendants, otherwise a grandchild keeps burning tokens
    and its eventual reply lands on a cancelled parent.

    Scenario: Octo→Vera→Pete. Cancel Vera. Pete should also be
    cancelled with a reason naming the parent cancel."""
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    async def fake_interrupt(sid):
        return True

    monkeypatch.setattr(mgr, "start_message", capture)
    monkeypatch.setattr(mgr, "interrupt", fake_interrupt)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    await _make_agent(db, "Pete")
    octo_sess = await _make_session(mgr, octo["id"], name="octo")
    vera_rec = await dm.start_delegation(
        parent_session_id=octo_sess.id, agent_name="vera", request="r1", user_id=None,
    )
    pete_rec = await dm.start_delegation(
        parent_session_id=vera_rec.delegation_id,
        agent_name="pete",
        request="r2", user_id=None,
    )
    assert pete_rec.state == "running"
    injected.clear()

    await dm.cancel_delegation(
        vera_rec.delegation_id, reason="user stop"
    )

    assert (await dm.get_delegation(vera_rec.delegation_id)).state == "cancelled"
    # Pete cascade-cancelled too.
    assert (await dm.get_delegation(pete_rec.delegation_id)).state == "cancelled"
    assert "parent delegation cancelled" in (
        (await dm.get_delegation(pete_rec.delegation_id)).error or ""
    )
    # Two terminal injections: one into Vera's session for Pete's
    # cancel, one into Octo's session for Vera's cancel. Pete's
    # injection fires BEFORE Vera's so the cascade unwinds bottom-up.
    pete_injects = [p for s, p in injected if s == vera_rec.delegation_id]
    vera_injects = [p for s, p in injected if s == octo_sess.id]
    assert len(pete_injects) == 1
    assert "agent-error:Pete" in pete_injects[0]
    assert "user stop" in pete_injects[0]
    assert len(vera_injects) == 1
    assert "agent-error:Vera" in vera_injects[0]
    assert "user stop" in vera_injects[0]


@pytest.mark.asyncio
async def test_cancel_delegation_single_inject_under_interrupt_broadcast(
    dm, mgr, db, monkeypatch
):
    """The bug Vera caught: cancel_delegation() calls interrupt()
    which broadcasts an `error` event before returning; without the
    release-first order, the watch would catch that error,
    finalize the record as `failed`, and inject `[agent-error
    reason=child error]`. Then cancel_delegation would inject a
    SECOND `[agent-error reason=cancelled]` — two terminal turns
    for one cancellation.

    With the fix, state flips to "cancelled" and the watch is released
    before interrupt fires, so nothing is listening for that error."""
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)

    async def fake_interrupt(sid):
        # Mirror the real session_manager.interrupt: broadcast an
        # `error` event on the child session before returning.
        await mgr._broadcast({
            "type": "error",
            "session_id": sid,
            "message": "(interrupted by user)",
        })
        return True

    monkeypatch.setattr(mgr, "interrupt", fake_interrupt)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    injected.clear()
    updated = await dm.cancel_delegation(
        rec.delegation_id, reason="user stop"
    )
    assert updated.state == "cancelled"
    # Single terminal injection, NOT two.
    assert len(injected) == 1, (
        f"expected one terminal turn for one cancellation, "
        f"got {len(injected)}: {injected!r}"
    )
    _, prompt = injected[0]
    # The reason should be the cancel reason, not the "child error"
    # placeholder — confirms the cancel path won, not the error path.
    assert "user stop" in prompt
    assert "child session error" not in prompt


@pytest.mark.asyncio
async def test_terminal_injection_is_idempotent(dm, mgr, db, monkeypatch):
    """Belt-and-suspenders: even if two terminal-producing events
    race past the state guard (e.g. a `result` and an `error` from a
    crashing child arrive in quick succession), exactly one
    `[agent-…]` turn lands in the parent."""
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    injected.clear()
    # Force the bypass: call `_inject_terminal` twice directly.
    rec.state = "completed"
    await dm._inject_terminal(rec)
    await dm._inject_terminal(rec)
    assert len(injected) == 1


@pytest.mark.asyncio
async def test_list_delegations_newest_first(dm, mgr, db, monkeypatch):
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    await _make_agent(db, "Pete")
    parent = await _make_session(mgr, octo["id"])
    r1 = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r1", user_id=None,
    )
    r2 = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="pete", request="r2", user_id=None,
    )
    listed = await dm.list_delegations(parent.id)
    assert [r.delegation_id for r in listed] == [r2.delegation_id, r1.delegation_id]


@pytest.mark.asyncio
async def test_a_delegation_from_before_a_restart_is_still_known(dm, mgr, db, monkeypatch):
    """The registry is in memory; after a restart every earlier delegation
    was unknown and its card said "starting" for good (2026-12-15: Weber's to
    Doctor, answered three times). Read back from its session, it is finished,
    and its own transcript says how."""
    async def _noop_start_message(*a, **k):
        return None

    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Doctor")
    parent = await _make_session(mgr, octo["id"])
    answered = await dm.start_delegation(parent_session_id=parent.id, agent_name="doctor", request="check the plan", user_id=None)
    failed = await dm.start_delegation(parent_session_id=parent.id, agent_name="doctor", request="b", user_id=None)
    silent = await dm.start_delegation(parent_session_id=parent.id, agent_name="doctor", request="c", user_id=None)
    await db.append_message(answered.delegation_id, 1, "user", "text", "check the plan")
    await db.append_message(answered.delegation_id, 2, "assistant", "text", "Nothing changes.", created_at="2026-12-14T19:00:00+00:00")
    await db.append_message(failed.delegation_id, 1, "assistant", "error", "It crashed.")

    # A new process: nothing in memory.
    fresh = DelegationManager()
    fresh.bind(session_mgr=mgr, db=db)
    try:
        listed = {r.delegation_id: r for r in await fresh.list_delegations(parent.id)}
        assert set(listed) == {answered.delegation_id, failed.delegation_id, silent.delegation_id}
        done = listed[answered.delegation_id]
        assert (done.state, done.target_agent_name, done.request) == ("completed", "Doctor", "check the plan")
        assert done.finished_at == "2026-12-14T19:00:00+00:00"
        assert (listed[failed.delegation_id].state, listed[failed.delegation_id].error) == ("failed", "It crashed.")
        assert listed[silent.delegation_id].state == "cancelled"
        # Nothing restored counts as work in flight, or is handed back again.
        assert fresh.in_flight() == []
        assert not fresh.has_active_delegation_for_parent(parent.id)
        # One looked up by its id, without the list.
        again = DelegationManager()
        again.bind(session_mgr=mgr, db=db)
        assert (await again.get_delegation(answered.delegation_id)).state == "completed"
        assert await again.get_delegation(parent.id) is None  # not a delegation
        again.shutdown()
    finally:
        fresh.shutdown()


@pytest.mark.asyncio
async def test_concurrent_delegations_to_same_target(dm, mgr, db, monkeypatch):
    """Two delegations to Vera in flight at once: both run, both reply
    independently, parent sees both terminal turns."""
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])

    rec1 = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r1", user_id=None,
    )
    rec2 = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r2", user_id=None,
    )
    assert rec1.delegation_id != rec2.delegation_id
    injected.clear()

    # Send each child its own result.
    await mgr._broadcast({"type": "assistant_text", "session_id": rec1.delegation_id, "content": "one"})
    await mgr._broadcast({"type": "result", "session_id": rec1.delegation_id, "is_error": False})
    await mgr._broadcast({"type": "assistant_text", "session_id": rec2.delegation_id, "content": "two"})
    await mgr._broadcast({"type": "result", "session_id": rec2.delegation_id, "is_error": False})

    assert rec1.state == "completed"
    assert rec2.state == "completed"
    # Two terminal injections into the same parent, ordered by completion.
    assert len(injected) == 2
    assert all(t[0] == parent.id for t in injected)
    assert f"delegation={rec1.delegation_id}" in injected[0][1]
    assert f"delegation={rec2.delegation_id}" in injected[1][1]


# ---------------------------------------------------------------------------
# Bridges don't fan out delegation sessions
# ---------------------------------------------------------------------------


@pytest.fixture
async def client(db):
    """HTTP test client with the module-level singletons rebound to the
    per-test in-memory DB. Bridges/scheduler are stood up so app
    lifespan doesn't matter for these tests."""
    session_manager.sessions.clear()
    await session_manager.initialize(db)

    agents_mod.set_manager(AgentManager(db))
    runner = ScheduleRunner(session_manager, db)
    await runner.initialize()
    schedules_mod._db = db
    schedules_mod._runner = runner

    singleton_delegation_manager.bind(session_mgr=session_manager, db=db)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c

    singleton_delegation_manager.shutdown()
    # Drain the registry between tests so list_delegations doesn't leak
    # state into the next case.
    singleton_delegation_manager._records.clear()
    await runner.shutdown()


async def _post_agent(client, name, **extra):
    r = await client.post(
        "/api/agents", json={"name": name, **extra}, headers=HEADERS
    )
    assert r.status_code == 201, r.text
    return r.json()


async def _post_session(client, agent_id, name="parent"):
    r = await client.post(
        "/api/sessions",
        json={"name": name, "working_dir": "/tmp", "agent_id": agent_id},
        headers=HEADERS,
    )
    assert r.status_code == 201, r.text
    return r.json()


@pytest.mark.asyncio
async def test_route_start_delegation(client, monkeypatch):
    """POST /sessions/{sid}/delegations succeeds; child session shows
    up via GET /sessions/{child_sid}."""
    monkeypatch.setattr(session_manager, "start_message", _noop_start_message)

    agents = (await client.get("/api/agents", headers=HEADERS)).json()
    octo = next(a for a in agents if a["is_system"])
    await _post_agent(client, "Vera")
    parent = await _post_session(client, octo["id"])

    r = await client.post(
        f"{PREFIX}/delegations",
        json={"agent": "vera", "request": "review the dashboard"},
        headers=_octo(parent["id"]),
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["state"] == "running"
    assert body["target_agent_name"] == "Vera"
    assert body["parent_session_id"] == parent["id"]
    assert body["delegation_id"] == body["sub_session_id"]

    # Child session is visible via the normal GET route.
    cid = body["delegation_id"]
    detail = (await client.get(f"/api/sessions/{cid}", headers=HEADERS)).json()
    assert detail["origin"] == "delegation"
    assert detail["parent_session_id"] == parent["id"]
    assert detail["delegation_request"] == "review the dashboard"


@pytest.mark.asyncio
async def test_route_list_and_cancel(client, monkeypatch):
    monkeypatch.setattr(session_manager, "start_message", _noop_start_message)

    async def fake_interrupt(sid):
        return True

    monkeypatch.setattr(session_manager, "interrupt", fake_interrupt)

    agents = (await client.get("/api/agents", headers=HEADERS)).json()
    octo = next(a for a in agents if a["is_system"])
    await _post_agent(client, "Vera")
    parent = await _post_session(client, octo["id"])

    create = await client.post(
        f"{PREFIX}/delegations",
        json={"agent": "vera", "request": "go"},
        headers=_octo(parent["id"]),
    )
    did = create.json()["delegation_id"]

    listing = await client.get(
        f"/api/sessions/{parent['id']}/delegations", headers=HEADERS
    )
    assert listing.status_code == 200
    rows = listing.json()
    assert [r["delegation_id"] for r in rows] == [did]
    # `octox delegations list` / `show` read the same records.
    v1 = await client.get(f"{PREFIX}/delegations", headers=_octo(parent["id"]))
    assert [r["delegation_id"] for r in v1.json()["items"]] == [did]
    shown = await client.get(f"{PREFIX}/delegations/{did}", headers=_octo(parent["id"]))
    assert shown.json()["state"] == "running"

    cancel = await client.post(
        f"{PREFIX}/delegations/{did}/cancel",
        json={"reason": "test"},
        headers=_octo(parent["id"]),
    )
    assert cancel.status_code == 200, cancel.text
    assert cancel.json()["state"] == "cancelled"


@pytest.mark.asyncio
async def test_route_404s(client, monkeypatch):
    monkeypatch.setattr(session_manager, "start_message", _noop_start_message)
    # Unknown parent session.
    r = await client.post(
        f"{PREFIX}/delegations",
        json={"agent": "vera", "request": "go", "session": "ghost"},
        headers=HEADERS,
    )
    assert r.status_code == 404

    # Known parent, unknown agent.
    agents = (await client.get("/api/agents", headers=HEADERS)).json()
    octo = next(a for a in agents if a["is_system"])
    parent = await _post_session(client, octo["id"])
    r = await client.post(
        f"{PREFIX}/delegations",
        json={"agent": "ghost", "request": "go"},
        headers=_octo(parent["id"]),
    )
    assert r.status_code == 404

    # Cancel an unknown delegation.
    r = await client.post(
        f"{PREFIX}/delegations/nope/cancel",
        json={},
        headers=_octo(parent["id"]),
    )
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_route_self_delegation_409(client, monkeypatch):
    monkeypatch.setattr(session_manager, "start_message", _noop_start_message)
    agents = (await client.get("/api/agents", headers=HEADERS)).json()
    octo = next(a for a in agents if a["is_system"])
    parent = await _post_session(client, octo["id"])
    r = await client.post(
        f"{PREFIX}/delegations",
        json={"agent": octo["name"], "request": "x"},
        headers=_octo(parent["id"]),
    )
    assert r.status_code == 409


# ---------------------------------------------------------------------------
# Caller-aware ask: child question → parent injection (Phase 3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_question_request_routed_to_parent(dm, mgr, db, monkeypatch):
    """A child raises a question; the manager injects
    `[agent-question:…]` into the parent. The pending question itself
    stays on the child's queue, intact — the parent's `answer` route
    drains it later."""
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    injected.clear()

    await mgr._broadcast({
        "type": "question_request",
        "session_id": rec.delegation_id,
        "question_id": "q-abc",
        "questions": [
            {
                "question": "Which file should I focus on?",
                "multiSelect": False,
                "options": [
                    {"label": "Dashboard.tsx", "description": "main UI"},
                    {"label": "Sidebar.tsx"},
                ],
            }
        ],
    })

    assert len(injected) == 1
    target_sid, prompt = injected[0]
    assert target_sid == parent.id
    # Prefix carries enough id-disambiguation for parallel delegations.
    assert "[agent-question:Vera" in prompt
    assert f"delegation={rec.delegation_id}" in prompt
    assert "question_id=q-abc" in prompt
    assert "Which file should I focus on?" in prompt
    assert "Dashboard.tsx" in prompt
    assert "Sidebar.tsx" in prompt
    assert "main UI" in prompt
    assert "single-choice" in prompt
    # The injection names the actual commands the parent's model should
    # run. Vera once caught a version of this prompt that named a tool that
    # didn't exist (a Python function name leaked into it); guard that the
    # words are the ones `octox` takes, and that no retired MCP tool is named.
    assert f'octox delegations answer {rec.delegation_id} "<choice>"' in prompt
    assert f"octox delegations cancel {rec.delegation_id}" in prompt
    assert "octox ask" in prompt
    assert "mcp__" not in prompt
    assert "answer_agent_question" not in prompt
    # Delegation state stays running — question isn't a terminal event.
    assert rec.state == "running"


@pytest.mark.asyncio
async def test_question_with_empty_questions_does_not_crash(
    dm, mgr, db, monkeypatch
):
    """An edge case: the child emits a malformed question_request with
    no questions. We still inject a sensible placeholder so the parent
    can decide to cancel."""
    captured: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        captured.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    captured.clear()
    await mgr._broadcast({
        "type": "question_request",
        "session_id": rec.delegation_id,
        "question_id": "q-x",
        "questions": [],
    })
    assert len(captured) == 1
    assert "empty payload" in captured[0][1]


@pytest.mark.asyncio
async def test_terminated_delegations_ignore_questions(
    dm, mgr, db, monkeypatch
):
    """A late question event after a child finished is dropped — the
    parent's reply has already been injected."""
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    # Drive to terminal.
    await mgr._broadcast({
        "type": "result", "session_id": rec.delegation_id, "is_error": False,
    })
    # Now a stray question_request should be a no-op.
    captured = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        captured.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)
    await mgr._broadcast({
        "type": "question_request",
        "session_id": rec.delegation_id,
        "question_id": "q-stray",
        "questions": [{"question": "huh?", "options": []}],
    })
    assert captured == []


# ---------------------------------------------------------------------------
# A child's `octox ask` question (octo-cli.md §8.3)
# ---------------------------------------------------------------------------


async def _child_asks(dm, mgr, db, monkeypatch, *, answer_as_turn: bool):
    """A delegation whose child has put a question to its person, the way
    `octox ask` does (`answer_as_turn`) or the way a call waiting inside its
    turn does. Returns the record, the question id, and every turn started
    since the child's first."""
    injected: list[tuple[str, str]] = []

    async def capture(sid, prompt, attachment_ids=None, **kw):
        injected.append((sid, prompt))

    monkeypatch.setattr(mgr, "start_message", capture)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"], name="parent")
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="pick a database", user_id=None,
    )
    injected.clear()
    qid = await mgr.create_pending_question(
        rec.delegation_id,
        [{"question": "Which database?", "options": [{"label": "Postgres"}, {"label": "SQLite"}]}],
        answer_as_turn=answer_as_turn,
    )
    assert qid
    return rec, qid, parent, injected


@pytest.mark.asyncio
async def test_a_child_waiting_on_octo_ask_is_not_finished(dm, mgr, db, monkeypatch):
    """The child asks with `octox ask` and ends its turn, as it is told to.
    That turn's result is not its reply: the delegation stays open, the
    parent is asked, its answer starts the child's next turn, and *that*
    turn's result is the reply."""
    rec, qid, parent, injected = await _child_asks(dm, mgr, db, monkeypatch, answer_as_turn=True)
    cid = rec.delegation_id
    # The question reached the parent off the bus …
    assert [sid for sid, _ in injected] == [parent.id]
    assert injected[0][1].startswith(f"[agent-question:Vera delegation={cid} question_id={qid}]")
    injected.clear()

    # … and the child's turn ending does not finish the delegation.
    await mgr._broadcast({"type": "assistant_text", "session_id": cid, "content": "Asked."})
    await mgr._broadcast({"type": "result", "session_id": cid, "is_error": False})
    assert rec.state == "running"
    assert injected == []

    # The parent answers (`octox delegations answer`): the child gets a turn.
    out = await dm.answer_pending_question(cid, "Postgres", user_id=None)
    assert out["question_id"] == qid
    assert len(injected) == 1
    sid, prompt = injected[0]
    assert sid == cid
    assert prompt.startswith(f"[user-answer question={qid}]\n")
    assert "Postgres" in prompt
    injected.clear()

    # That turn's result is the reply.
    await _turn_begins(mgr, cid, prompt)
    await mgr._broadcast({"type": "assistant_text", "session_id": cid, "content": "Using Postgres."})
    await mgr._broadcast({"type": "result", "session_id": cid, "is_error": False})
    assert rec.state == "completed"
    assert len(injected) == 1
    assert injected[0][0] == parent.id
    assert injected[0][1].startswith(f"[agent-reply:Vera delegation={cid}]")
    assert "Using Postgres." in injected[0][1]
    assert "Asked." not in injected[0][1]


@pytest.mark.asyncio
async def test_an_answer_before_the_asking_turn_ends_still_waits_for_its_turn(
    dm, mgr, db, monkeypatch
):
    """agent-collaboration.md §5.5, from the real tier: the parent answered while
    the child was still wrapping up the turn that asked. At that turn's result
    the question was no longer pending, so the delegation finished on "I've
    put the question in front of the user" and the answer's turn went unheard.
    What decides the deferral is that the child asked, not what is pending
    when its turn happens to end."""
    rec, qid, parent, injected = await _child_asks(dm, mgr, db, monkeypatch, answer_as_turn=True)
    cid = rec.delegation_id
    injected.clear()

    # The answer arrives first; its turn queues behind the one still running.
    await dm.answer_pending_question(cid, "Postgres", user_id=None)
    assert [sid for sid, _ in injected] == [cid]
    [(_, answer)] = injected
    injected.clear()

    # The asking turn ends: not the reply.
    await mgr._broadcast({"type": "assistant_text", "session_id": cid, "content": "I've asked."})
    await mgr._broadcast({"type": "result", "session_id": cid, "is_error": False})
    assert rec.state == "running"
    assert injected == []

    # The answer's turn ends: that is the reply, and only what it said.
    await _turn_begins(mgr, cid, answer)
    await mgr._broadcast({"type": "assistant_text", "session_id": cid, "content": "Using Postgres."})
    await mgr._broadcast({"type": "result", "session_id": cid, "is_error": False})
    assert rec.state == "completed"
    [(sid, prompt)] = injected
    assert sid == parent.id
    assert "Using Postgres." in prompt and "I've asked." not in prompt


@pytest.mark.asyncio
async def test_a_question_waited_on_inside_a_turn_does_not_hold_the_delegation(
    dm, mgr, db, monkeypatch
):
    """Only an `octox ask` question defers: one answered inside a call still
    running would be resolved before the turn's result, so a result with it
    still pending finishes the delegation exactly as before."""
    rec, _, parent, injected = await _child_asks(dm, mgr, db, monkeypatch, answer_as_turn=False)
    injected.clear()
    await mgr._broadcast({"type": "result", "session_id": rec.delegation_id, "is_error": False})
    assert rec.state == "completed"
    assert [sid for sid, _ in injected] == [parent.id]


@pytest.mark.asyncio
async def test_an_error_still_fails_a_child_waiting_on_octo_ask(dm, mgr, db, monkeypatch):
    rec, _, parent, injected = await _child_asks(dm, mgr, db, monkeypatch, answer_as_turn=True)
    injected.clear()
    await mgr._broadcast({"type": "result", "session_id": rec.delegation_id, "is_error": True})
    assert rec.state == "failed"
    assert len(injected) == 1
    assert injected[0][1].startswith(f"[agent-error:Vera delegation={rec.delegation_id} ")


# ---------------------------------------------------------------------------
# HTTP: who may delegate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_route_needs_the_delegate_capability(client, monkeypatch):
    monkeypatch.setattr(session_manager, "start_message", _noop_start_message)
    await _post_agent(client, "Vera")
    mute = await _post_agent(client, "Mute", capabilities=["bg", "ask"])
    parent = await _post_session(client, mute["id"])
    r = await client.post(
        f"{PREFIX}/delegations",
        json={"agent": "vera", "request": "go"},
        headers=_octo(parent["id"]),
    )
    assert r.status_code == 403
    assert "delegations:write" in r.json()["detail"]
    # Reading stays open.
    listed = await client.get(f"{PREFIX}/delegations", headers=_octo(parent["id"]))
    assert listed.status_code == 200 and listed.json()["items"] == []


@pytest.mark.asyncio
async def test_route_a_session_acts_only_on_its_own_delegations(client, monkeypatch):
    """Another session may read a delegation (reads span the account) but not
    follow it up, answer or cancel it — and it may not start one on another
    session's behalf."""
    monkeypatch.setattr(session_manager, "start_message", _noop_start_message)
    agents = (await client.get("/api/agents", headers=HEADERS)).json()
    octo = next(a for a in agents if a["is_system"])
    await _post_agent(client, "Vera")
    parent = await _post_session(client, octo["id"])
    other = await _post_session(client, octo["id"], name="other")
    did = (await client.post(
        f"{PREFIX}/delegations", json={"agent": "vera", "request": "go"}, headers=_octo(parent["id"]),
    )).json()["delegation_id"]

    theirs = _octo(other["id"])
    assert (await client.get(f"{PREFIX}/delegations/{did}", headers=theirs)).status_code == 200
    for verb, body in (("follow-up", {"request": "x"}), ("answer", {"choice": "x"}), ("cancel", {})):
        r = await client.post(f"{PREFIX}/delegations/{did}/{verb}", json=body, headers=theirs)
        assert r.status_code == 404, (verb, r.text)
    started = await client.post(
        f"{PREFIX}/delegations",
        json={"agent": "vera", "request": "go", "session": parent["id"]},
        headers=theirs,
    )
    assert started.status_code == 404
    assert (await singleton_delegation_manager.get_delegation(did)).state == "running"


# ---------------------------------------------------------------------------
# answer_pending_question on the manager
# ---------------------------------------------------------------------------


def _seed_pending_question(
    child_session, question_id: str, questions: list[dict]
) -> None:
    """Wire a fake pending question onto a child session without going
    through the full create_pending_question flow (which would need a
    persistence path)."""
    import asyncio as _asyncio

    from server.session_manager import PendingQuestion

    child_session._pending_questions[question_id] = PendingQuestion(
        question_id=question_id, questions=questions
    )
    child_session._pending_question_events[question_id] = _asyncio.Event()


@pytest.mark.asyncio
async def test_answer_pending_question_happy(dm, mgr, db, monkeypatch):
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    child = mgr.get_session(rec.delegation_id, user_id=None)
    _seed_pending_question(
        child, "q-1", [{"question": "X?", "options": [{"label": "A"}, {"label": "B"}]}]
    )

    # Capture answer_question call shape.
    called: dict = {}

    async def fake_answer(sid, qid, answers):
        called["sid"] = sid
        called["qid"] = qid
        called["answers"] = answers
        return True

    monkeypatch.setattr(mgr, "answer_question", fake_answer)

    out = await dm.answer_pending_question(rec.delegation_id, "A", user_id=None)
    assert out["ok"] is True
    assert out["question_id"] == "q-1"
    assert called["sid"] == rec.delegation_id
    assert called["qid"] == "q-1"
    assert called["answers"] == [{"selected": ["A"], "text": None}]


@pytest.mark.asyncio
async def test_answer_pending_question_pads_multi_question_batch(
    dm, mgr, db, monkeypatch
):
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    child = mgr.get_session(rec.delegation_id, user_id=None)
    _seed_pending_question(
        child,
        "q-1",
        [
            {"question": "first?", "options": [{"label": "A"}]},
            {"question": "second?", "options": [{"label": "B"}]},
            {"question": "third?", "options": [{"label": "C"}]},
        ],
    )

    seen: dict = {}

    async def fake_answer(sid, qid, answers):
        seen["answers"] = answers
        return True

    monkeypatch.setattr(mgr, "answer_question", fake_answer)

    await dm.answer_pending_question(rec.delegation_id, "A", user_id=None)
    # First question gets the parent's choice; the rest get blank
    # selected, same shape the human UI sends when entries are skipped.
    assert seen["answers"][0] == {"selected": ["A"], "text": None}
    assert seen["answers"][1] == {"selected": [], "text": None}
    assert seen["answers"][2] == {"selected": [], "text": None}


@pytest.mark.asyncio
async def test_answer_pending_question_rejects_empty_choice(
    dm, mgr, db, monkeypatch
):
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    child = mgr.get_session(rec.delegation_id, user_id=None)
    _seed_pending_question(child, "q-1", [{"question": "?", "options": []}])
    with pytest.raises(DelegationError) as ex:
        await dm.answer_pending_question(rec.delegation_id, "   ", user_id=None)
    assert ex.value.status_code == 400


@pytest.mark.asyncio
async def test_answer_pending_question_when_no_pending(
    dm, mgr, db, monkeypatch
):
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    with pytest.raises(DelegationError) as ex:
        await dm.answer_pending_question(rec.delegation_id, "A", user_id=None)
    assert ex.value.status_code == 409


@pytest.mark.asyncio
async def test_answer_pending_question_after_terminal(
    dm, mgr, db, monkeypatch
):
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    await mgr._broadcast({
        "type": "result", "session_id": rec.delegation_id, "is_error": False,
    })
    with pytest.raises(DelegationError) as ex:
        await dm.answer_pending_question(rec.delegation_id, "A", user_id=None)
    assert ex.value.status_code == 409


@pytest.mark.asyncio
async def test_answer_pending_question_human_race_409(
    dm, mgr, db, monkeypatch
):
    """If session_manager.answer_question returns False (the human UI
    drained the queue first) we surface 409."""
    monkeypatch.setattr(mgr, "start_message", _noop_start_message)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    child = mgr.get_session(rec.delegation_id, user_id=None)
    _seed_pending_question(child, "q-1", [{"question": "?", "options": []}])

    async def fake_answer(*a, **k):
        return False

    monkeypatch.setattr(mgr, "answer_question", fake_answer)
    with pytest.raises(DelegationError) as ex:
        await dm.answer_pending_question(rec.delegation_id, "A", user_id=None)
    assert ex.value.status_code == 409


# ---------------------------------------------------------------------------
# HTTP: answer route
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_route_answer_happy(client, monkeypatch):
    monkeypatch.setattr(session_manager, "start_message", _noop_start_message)

    agents = (await client.get("/api/agents", headers=HEADERS)).json()
    octo = next(a for a in agents if a["is_system"])
    await _post_agent(client, "Vera")
    parent = await _post_session(client, octo["id"])

    create = await client.post(
        f"{PREFIX}/delegations",
        json={"agent": "vera", "request": "go"},
        headers=_octo(parent["id"]),
    )
    did = create.json()["delegation_id"]

    # Seed the child's pending-question queue directly + patch the
    # underlying answer_question to capture.
    child = session_manager.get_session(did, user_id=None)
    _seed_pending_question(
        child, "q-route", [{"question": "?", "options": [{"label": "Yes"}]}]
    )

    async def fake_answer(sid, qid, answers):
        assert sid == did and qid == "q-route"
        assert answers == [{"selected": ["Yes"], "text": None}]
        return True

    monkeypatch.setattr(session_manager, "answer_question", fake_answer)

    r = await client.post(
        f"{PREFIX}/delegations/{did}/answer",
        json={"choice": "Yes"},
        headers=_octo(parent["id"]),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["question_id"] == "q-route"


@pytest.mark.asyncio
async def test_route_answer_404_for_unknown_delegation(client, monkeypatch):
    monkeypatch.setattr(session_manager, "start_message", _noop_start_message)
    agents = (await client.get("/api/agents", headers=HEADERS)).json()
    octo = next(a for a in agents if a["is_system"])
    parent = await _post_session(client, octo["id"])
    r = await client.post(
        f"{PREFIX}/delegations/nope/answer",
        json={"choice": "X"},
        headers=_octo(parent["id"]),
    )
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_route_answer_409_when_no_pending(client, monkeypatch):
    monkeypatch.setattr(session_manager, "start_message", _noop_start_message)
    agents = (await client.get("/api/agents", headers=HEADERS)).json()
    octo = next(a for a in agents if a["is_system"])
    await _post_agent(client, "Vera")
    parent = await _post_session(client, octo["id"])
    create = await client.post(
        f"{PREFIX}/delegations",
        json={"agent": "vera", "request": "go"},
        headers=_octo(parent["id"]),
    )
    did = create.json()["delegation_id"]
    r = await client.post(
        f"{PREFIX}/delegations/{did}/answer",
        json={"choice": "X"},
        headers=_octo(parent["id"]),
    )
    assert r.status_code == 409


# ---------------------------------------------------------------------------
# `octox agents ask` / `octox delegations …`, end to end
# ---------------------------------------------------------------------------


@pytest.fixture
async def octo_world(world, monkeypatch):  # noqa: F811
    """`test_api_v1`'s two accounts, with the delegation manager bound to
    them and every turn recorded instead of run."""
    started: list[tuple[str, str]] = []

    async def start_message(sid, prompt, attachment_ids=None, **kw):
        started.append((sid, prompt))

    async def interrupt(sid):
        return True

    monkeypatch.setattr(session_manager, "start_message", start_message)
    monkeypatch.setattr(session_manager, "interrupt", interrupt)
    singleton_delegation_manager.bind(session_mgr=session_manager, db=world["db"])
    # The fixture's agents do not delegate; these may.
    for name in ("vera", "archer"):
        await world["db"].update_agent(
            world[name]["agent"]["id"], capabilities=["bg", "ask", "schedule", "delegate"]
        )
    world["started"] = started
    yield world
    singleton_delegation_manager.shutdown()
    singleton_delegation_manager._records.clear()


@pytest.mark.asyncio
async def test_octo_agents_ask_and_the_delegation_verbs(octo_world, capsys):
    from tests.test_octo_cli import octo

    w, vera = octo_world, octo_world["vera"]
    t = vera["session_token"]
    code, started, err = await octo(
        w, capsys, "agents", "ask", "vera-bare", "Review the dashboard.", "--file", "notes.md", token=t
    )
    assert code == 0, err
    did = started["delegation_id"]
    assert started["parent_session_id"] == vera["session"].id
    assert started["target_agent_name"] == "vera-bare"
    assert started["state"] == "running"
    # The note tells the model what comes back, and how.
    assert f"[agent-reply:vera-bare delegation={did}]" in started["note"]
    # The child's first turn carries the request and the file it was pointed at.
    child_turns = [p for sid, p in w["started"] if sid == did]
    assert len(child_turns) == 1
    assert "Review the dashboard." in child_turns[0] and "notes.md" in child_turns[0]

    code, listed, _ = await octo(w, capsys, "delegations", "list", token=t)
    assert [d["delegation_id"] for d in listed["items"]] == [did]
    code, shown, _ = await octo(w, capsys, "delegations", "show", did, token=t)
    assert shown["request"].startswith("Review the dashboard.")

    # Nothing pending yet: answering is refused in the server's words.
    code, _, err = await octo(w, capsys, "delegations", "answer", did, "yes", token=t)
    assert code != 0 and "No pending question" in err
    # A follow-up while it is still running is refused too.
    code, _, err = await octo(w, capsys, "delegations", "follow-up", did, "and the sidebar", token=t)
    assert code != 0

    code, cancelled, err = await octo(
        w, capsys, "delegations", "cancel", did, "--reason", "changed my mind", token=t
    )
    assert code == 0, err
    assert cancelled["state"] == "cancelled"

    code, again, err = await octo(w, capsys, "delegations", "follow-up", did, "round two", token=t)
    assert code == 0, err
    assert again["delegation_id"] == did and again["state"] == "running"
    assert "same session" in again["note"]


@pytest.mark.asyncio
async def test_octo_agents_ask_reaches_only_this_accounts_agents(octo_world, capsys):
    from tests.test_octo_cli import octo

    w = octo_world
    code, _, err = await octo(
        w, capsys, "agents", "ask", "vera-bare", "hello", token=w["archer"]["session_token"]
    )
    assert code == 3, err
    code, _, err = await octo(
        w, capsys, "agents", "ask", "archer-agent", "hello", token=w["archer"]["bare_token"]
    )
    assert code == 4, err
    assert "delegations:write" in err


@pytest.mark.asyncio
async def test_a_child_with_a_task_running_is_put_away_after_it(dm, mgr, db, monkeypatch):
    """Archived at once, its task's result would have had no session to wake."""

    async def says(session, prompt):
        if session.origin == "delegation" and "[bg-task-result]" not in prompt:
            await db.create_bg_task("b1", session.id, "pytest", "tests", "/tmp", "t")
        return "ok"

    _script(mgr, monkeypatch, says)
    octo = await db.get_system_agent(user_id=None)
    await _make_agent(db, "Vera")
    parent = await _make_session(mgr, octo["id"])
    rec = await dm.start_delegation(
        parent_session_id=parent.id, agent_name="vera", request="r", user_id=None,
    )
    child = mgr.sessions[rec.delegation_id]
    await _until(lambda: rec.state == "completed" and child._active_task.done())
    assert rec.delegation_id in mgr.sessions
    await db.update_bg_task("b1", status="completed", exit_code=0, completed_at="t")
    await mgr.start_message(rec.delegation_id, "[bg-task-result] `b1` done")
    await _until(lambda: rec.delegation_id not in mgr.sessions)
    await _until(lambda: parent._active_task is None or parent._active_task.done())


@pytest.mark.asyncio
async def test_a_session_being_put_away_can_be_read_and_comes_back_after(mgr, db):
    """Its CLI may take seconds to exit. Meanwhile it was in neither place: the
    reply card asked for the child, got "not found", and drew no link to it."""
    let_go = asyncio.Event()

    class Slow(FakeRunBase):
        async def stop(self):
            await let_go.wait()

    octo = await db.get_system_agent(user_id=None)
    sess = await _make_session(mgr, octo["id"], origin="delegation")
    sess._backend = Slow()
    going = asyncio.create_task(mgr.auto_archive_scheduled_session(sess.id))
    await _until(lambda: sess.id in mgr._archiving)
    detail = await mgr.load_archived_session_detail(sess.id, user_id=None)
    assert detail is not None and detail.archived
    # Two processes on one conversation would each write its transcript.
    back = asyncio.create_task(mgr.unarchive_session(sess.id, user_id=None))
    await asyncio.sleep(0.02)
    assert not back.done()
    let_go.set()
    assert await going is True
    assert (await back).id == sess.id and sess.id in mgr.sessions


def test_the_wait_for_a_process_outlasts_its_own_escalation():
    """`HarnessRun.stop()` waits 2 s for a closed stdin and 2 s for SIGTERM
    before SIGKILL. A shorter wait cancels it with the CLI still running."""
    from server.sessions.base import _HELD_STOP_TIMEOUT

    assert _HELD_STOP_TIMEOUT > 4.0
