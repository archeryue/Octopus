"""One gate for every turn (multi-tenancy-gaps.md §9 step 6: H4, S4; §7.5).

The cap was checked in one place, for one kind of turn, and it raised: a
schedule's throwaway fire and a one-shot were never counted,
there was no global cap, and every system injection that met the cap lost its
payload. Now every turn takes a slot, waits for one instead of failing, and a
person typing into a full account is told so at once.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.config import settings
from server.session_manager import session_manager
from server.sessions.turn_gate import GatedHarness, TurnGate
from server.sessions.turns import QuotaExceeded
from tests.test_tenant_isolation import two_accounts  # noqa: F401  (fixture)


@pytest.fixture
def caps(monkeypatch):
    def set_caps(*, per_user: int, total: int) -> None:
        monkeypatch.setattr(settings, "max_concurrent_turns_per_user", per_user)
        monkeypatch.setattr(settings, "max_concurrent_turns", total)
    return set_caps


async def _holding(gate: TurnGate, user: str | None, release: asyncio.Event, **kw: Any) -> None:
    async with gate.slot(user, **kw):
        await release.wait()


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


# ------------------------------------------------------------- the gate


@pytest.mark.asyncio
async def test_an_account_at_its_cap_waits_and_another_does_not(caps):
    caps(per_user=1, total=10)
    gate = TurnGate()
    release = asyncio.Event()
    first = asyncio.create_task(_holding(gate, "archer", release))
    await _settle()

    second = asyncio.create_task(_holding(gate, "archer", asyncio.Event()))
    vera = asyncio.create_task(_holding(gate, "vera", asyncio.Event()))
    await _settle()

    assert gate.held_by("archer") == 1, "Archer's second turn did not wait"
    assert gate.held_by("vera") == 1, "Vera waited on Archer's cap"

    release.set()
    await first
    await _settle()
    assert gate.held_by("archer") == 1, "the waiting turn did not take the freed slot"
    for t in (second, vera):
        t.cancel()
    await asyncio.gather(second, vera, return_exceptions=True)


@pytest.mark.asyncio
async def test_the_box_has_a_cap_across_accounts(caps):
    """multi-tenancy.md §8 promised one; there was none."""
    caps(per_user=10, total=2)
    gate = TurnGate()
    holds = [asyncio.create_task(_holding(gate, u, asyncio.Event())) for u in ("a", "b", "c")]
    await _settle()
    assert gate.held_total() == 2
    assert not gate.would_admit("d")
    for t in holds:
        t.cancel()
    await asyncio.gather(*holds, return_exceptions=True)
    assert gate.held_total() == 0


@pytest.mark.asyncio
async def test_a_turn_that_unblocks_another_is_admitted_over_the_cap(caps):
    """A child agent holds a slot while it waits for its parent's answer; the
    parent's turn must not wait for that slot."""
    caps(per_user=1, total=1)
    gate = TurnGate()
    child = asyncio.create_task(_holding(gate, "archer", asyncio.Event()))
    await _settle()

    async def unblocking() -> None:
        async with gate.slot("archer", unblocks=True):
            assert gate.held_by("archer") == 2

    # Bounded: without the bypass this waits for the child forever, which is
    # the deadlock — fail, don't hang.
    await asyncio.wait_for(unblocking(), timeout=2)

    child.cancel()
    await asyncio.gather(child, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelling_a_waiting_turn_leaves_the_count_right(caps):
    caps(per_user=1, total=10)
    gate = TurnGate()
    release = asyncio.Event()
    holder = asyncio.create_task(_holding(gate, "archer", release))
    await _settle()
    waiter = asyncio.create_task(_holding(gate, "archer", asyncio.Event()))
    await _settle()
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    release.set()
    await holder
    assert gate.held_by("archer") == 0 and gate.held_total() == 0


def test_before_accounts_only_the_box_caps(caps):
    caps(per_user=1, total=10)
    gate = TurnGate()
    gate._per_user[None] = 5
    gate._total = 5
    assert gate.would_admit(None)


# ------------------------------------------------- turns go through it


@pytest.mark.asyncio
async def test_an_injection_into_a_full_account_waits_and_is_not_lost(two_accounts, caps, monkeypatch):  # noqa: F811
    """A bg result, a delegation reply, a schedule's fire:
    they raised at the cap and were dropped. Now the turn waits — nothing is
    persisted while it does — and runs when a slot frees."""
    caps(per_user=1, total=10)
    ctx = two_accounts
    archer_id = ctx["archer"]["user"]["id"]
    session = ctx["archer"]["session"]
    ran: list[str] = []

    async def fake_backend(sess, prompt):
        ran.append(prompt)
        if False:
            yield {}

    monkeypatch.setattr(session_manager, "_run_backend", fake_backend)

    release = asyncio.Event()
    other_turn = asyncio.create_task(_holding(session_manager.turn_gate, archer_id, release))
    await _settle()

    await session_manager.start_message(session.id, "[bg-task-result] done")  # does not raise
    # Real time, not a few loop ticks: an ungated turn needs database round
    # trips before it reaches the backend, and a handful of ticks would pass
    # whether or not the gate held it.
    await asyncio.sleep(0.5)
    assert ran == [] and await session_manager.db.load_messages(session.id) == [], (
        "the turn started while the account was at its cap"
    )
    assert not session._active_task.done(), "the turn gave up instead of waiting"

    release.set()
    await other_turn
    await asyncio.wait_for(session._active_task, timeout=5)
    assert ran and "[bg-task-result] done" in ran[0]
    assert session_manager.turn_gate.held_by(archer_id) == 0


@pytest.mark.asyncio
async def test_a_person_typing_into_a_full_account_is_told_at_once(two_accounts, caps):  # noqa: F811
    caps(per_user=1, total=10)
    ctx = two_accounts
    async with session_manager.turn_gate.slot(ctx["archer"]["user"]["id"]):
        with pytest.raises(QuotaExceeded):
            await session_manager.start_message(ctx["archer"]["session"].id, "hi", interactive=True)


# -------------------------------- what bypassed send_message is counted too


class _FakeHarness:
    profile = "p"

    def __init__(self, gate: TurnGate, owner: str) -> None:
        self.gate, self.owner, self.seen = gate, owner, []

    async def run_oneshot(self, ctx: Any, **kw: Any) -> str:
        self.seen.append(self.gate.held_by(self.owner))
        return "ok"


@pytest.mark.asyncio
async def test_one_shots_hold_a_slot(caps):
    """Schedule parsing and `/showme` call the harness directly; they were
    never counted (H4)."""
    caps(per_user=4, total=10)
    gate = TurnGate()
    inner = _FakeHarness(gate, "archer")
    gated = GatedHarness(inner, gate, "archer")

    assert await gated.run_oneshot(object()) == "ok"
    assert inner.seen == [1], "a one-shot ran without a slot"
    assert gate.held_by("archer") == 0

    assert gated.profile == "p"  # everything else passes through


async def _inject(answer_as_turn: bool | None) -> dict[str, Any]:
    """What `_inject_question` passes to `start_message` for a child whose
    question `q1` is pending as given (None: no longer pending at all)."""
    from server.delegations import DelegationManager
    from server.sessions.base import PendingQuestion

    calls: list[dict[str, Any]] = []

    async def start_message(session_id, prompt, **kw):
        calls.append(kw)

    child = type("Child", (), {"_pending_questions": {}})()
    if answer_as_turn is not None:
        child._pending_questions["q1"] = PendingQuestion(
            question_id="q1", questions=[], answer_as_turn=answer_as_turn
        )
    dm = DelegationManager()
    dm.session_mgr = SimpleNamespaceMgr(start_message, child)  # type: ignore[assignment]
    rec = type("Rec", (), {"target_agent_name": "vera", "delegation_id": "d1",
                           "parent_session_id": "p1"})()
    await dm._inject_question(
        rec, {"question_id": "q1", "questions": [{"question": "which?", "options": []}]}
    )
    assert len(calls) == 1
    return calls[0]


@pytest.mark.asyncio
async def test_a_delegation_question_unblocks_its_child():
    """The question injection is the one admitted over the cap: the child is
    mid-turn, holding a slot, waiting inside a call for the answer."""
    assert (await _inject(answer_as_turn=False)).get("unblocks") is True
    # Already answered or gone: nothing is known to hold a slot, and being
    # admitted is harmless — the old behaviour.
    assert (await _inject(answer_as_turn=None)).get("unblocks") is True


@pytest.mark.asyncio
async def test_a_childs_octo_ask_question_queues_like_any_turn():
    """A child that asked with `octox ask` ended its turn and holds nothing, so
    the parent's turn about it waits for a slot like any other (octo-cli.md
    §8.3) — admitting it over the cap would only let the account exceed it."""
    assert (await _inject(answer_as_turn=True)).get("unblocks") is False


class SimpleNamespaceMgr:
    def __init__(self, start_message, child=None) -> None:
        self.start_message = start_message
        self._child = child

    def get_session(self, session_id, user_id=None):
        return self._child


# ---------------------------------------------- per-account, not per-box


@pytest.mark.asyncio
async def test_one_account_cannot_evict_anothers_held_processes(two_accounts, monkeypatch):  # noqa: F811
    import time

    monkeypatch.setattr(settings, "max_held_processes_per_user", 2)
    ctx = two_accounts

    class Proc:
        stopped = False

        async def stop(self) -> None:
            self.stopped = True

    vera_session = ctx["vera"]["session"]
    vera_proc = Proc()
    vera_session._backend, vera_session._held_run_at = vera_proc, time.monotonic() - 100  # type: ignore[assignment]
    archer_procs = []
    for i in range(3):
        s = await session_manager.create_session(ctx["archer"]["agent"]["id"], f"a{i}")
        proc = Proc()
        s._backend, s._held_run_at = proc, time.monotonic() - 50 + i  # type: ignore[assignment]
        archer_procs.append(proc)

    await session_manager._enforce_held_cap()

    assert not vera_proc.stopped, "Archer's processes evicted Vera's"
    assert [p.stopped for p in archer_procs] == [True, False, False], (
        "Archer kept more than his share, or lost the wrong one"
    )
    for s in session_manager.sessions.values():
        s._backend = None


# ------------------------- a subscriber cannot end the turn that broadcasts


@pytest.mark.asyncio
async def test_a_subscribers_cancelled_error_does_not_cancel_the_broadcaster():
    """A subscriber left bound to a closed Database raises CancelledError; it
    used to propagate out of `_broadcast` and end the turn that was sending —
    with no error anywhere, because a turn reads it as an interrupt."""
    from server.sessions import SessionManager

    mgr = SessionManager()
    got: list[str] = []

    async def broken(msg):
        raise asyncio.CancelledError("Database is closed")

    async def healthy(msg):
        got.append(msg["type"])

    mgr.on_broadcast("broken", broken)
    mgr.on_broadcast("healthy", healthy)
    await mgr._broadcast({"type": "status"})  # does not raise
    assert got == ["status"], "the subscribers after the broken one were skipped"


@pytest.mark.asyncio
async def test_a_real_cancellation_still_propagates_through_a_broadcast():
    from server.sessions import SessionManager

    mgr = SessionManager()
    started = asyncio.Event()

    async def slow(msg):
        started.set()
        await asyncio.sleep(3600)

    mgr.on_broadcast("slow", slow)
    task = asyncio.create_task(mgr._broadcast({"type": "status"}))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
