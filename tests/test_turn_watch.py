"""When an asked-for answer is final (server/turn_watch.py).

The rule in isolation, over the frames a session manager broadcasts. That
delegations and Applications follow it is in their own suites.
"""

from __future__ import annotations

import pytest

from server.database import Database
from server.session_manager import SessionManager
from server.turn_watch import CLOSED, UNDELIVERED, Ending, TurnWatch

S = "sess"


class Asked:
    """A watched session, driven turn by turn."""

    def __init__(self) -> None:
        self.tw = TurnWatch()
        self.endings: list[Ending] = []
        self.watch = self.tw.watch(S, self._ended)

    async def _ended(self, ending: Ending) -> None:
        self.endings.append(ending)

    async def frame(self, kind: str, **fields) -> None:
        await self.tw.on_broadcast({"type": kind, "session_id": S, **fields})

    async def turn(self, prompt: str, says: str = "", **result) -> None:
        await self.frame("user_message", content=prompt)
        if says:
            await self.frame("assistant_text", content=says)
        await self.frame("result", **{"is_error": False, **result})


@pytest.fixture
def asked() -> Asked:
    return Asked()


async def test_a_plain_answer_is_final_at_the_first_result(asked):
    await asked.turn("hi", "hello", cost=0.5)
    assert asked.endings == [Ending(text=("hello",), cost=0.5)]
    # And once only: the session's next turn is nobody's answer.
    await asked.turn("something else", "x")
    assert len(asked.endings) == 1


async def test_two_agents_asked_and_the_second_replies_during_the_first_relay(asked):
    """Sampling "is anybody still running?" at the end of a turn called this
    final at Pete's relay: Quinn had finished, and her reply was still queued."""
    await asked.frame("user_message", content="ask both")
    asked.tw.expect(S, "d-pete")
    asked.tw.expect(S, "d-quinn")
    await asked.frame("result", is_error=False)
    await asked.turn("[agent-reply:Pete delegation=d-pete]\nA", "Pete says A.")
    assert asked.endings == []
    await asked.turn("[agent-reply:Quinn delegation=d-quinn]\nB", "Quinn says B.")
    assert [e.text for e in asked.endings] == [("Pete says A.", "Quinn says B.")]


async def test_a_turn_that_carries_no_reply_is_not_the_relay(asked):
    """A background task's result, or the person typing in the same session,
    runs a turn while the reply is out. Its end is not the answer."""
    await asked.frame("user_message", content="go")
    asked.tw.expect(S, "d1")
    await asked.frame("result", is_error=False)
    await asked.turn("[bg-task-result] done", "Tests pass.")
    await asked.turn("[agent-question:Pete delegation=d1 question_id=q]\nWhich?", "Answered.")
    assert asked.endings == []
    await asked.turn("[agent-error:Pete delegation=d1 reason=boom]\nx", "Pete failed.")
    assert len(asked.endings) == 1


async def test_a_marker_that_is_only_quoted_settles_nothing(asked):
    await asked.frame("user_message", content="go")
    asked.tw.expect(S, "d1")
    await asked.frame("result", is_error=False)
    await asked.turn("what is this?\n[agent-reply:Pete delegation=d1]", "A quote.")
    assert asked.endings == []


async def test_asking_again_in_the_relay_turn_waits_again(asked):
    await asked.frame("user_message", content="go")
    asked.tw.expect(S, "d1")
    await asked.frame("result", is_error=False)
    # The same delegation followed up, so the same id.
    await asked.frame("user_message", content="[agent-reply:Pete delegation=d1]\nhalf")
    asked.tw.expect(S, "d1")
    await asked.frame("result", is_error=False)
    assert asked.endings == []
    await asked.turn("[agent-reply:Pete delegation=d1]\nall", "All of it.")
    assert asked.endings[0].text == ("All of it.",)


async def test_what_was_said_while_asking_the_person_is_not_the_answer(asked):
    await asked.frame("user_message", content="go")
    asked.tw.expect(S, "q1", person=True)
    asked.tw.expect(S, "q2", person=True)
    await asked.frame("assistant_text", content="I've asked you two things.")
    await asked.frame("result", is_error=False)
    await asked.turn("[user-answer question=q1]\nyes", "Noted.")
    assert asked.endings == []
    await asked.turn("[user-answer question=q2]\nno", "Done.")
    assert asked.endings[0].text == ("Noted.", "Done.")


@pytest.mark.parametrize(
    "kind, fields, error",
    [
        ("result", {"is_error": True}, None),
        ("error", {"message": "(interrupted by user)"}, "(interrupted by user)"),
        ("error", {}, None),
    ],
)
async def test_a_failure_ends_it_whatever_is_owed(asked, kind, fields, error):
    asked.tw.expect(S, "d1")
    await asked.frame(kind, **fields)
    assert asked.endings == [Ending(failed=True, error=error)]


async def test_a_question_withdrawn_is_not_waited_for(asked):
    asked.tw.expect(S, "q1", person=True)
    await asked.frame("question_withdrawn", question_id="q1")
    await asked.frame("assistant_text", content="Never mind.")
    await asked.frame("result", is_error=False)
    assert asked.endings[0].text == ("Never mind.",)


async def test_a_reply_that_cannot_be_delivered_ends_the_wait(asked):
    asked.tw.expect(S, "d1")
    # Mid-turn the Agent may still have an answer; the turn's end decides.
    asked.tw.expect(S, "d2")
    await asked.tw.undeliverable(S, "d2")
    await asked.frame("result", is_error=False)
    assert asked.endings == []
    await asked.tw.undeliverable(S, "unheard-of")
    assert asked.endings == []
    await asked.tw.undeliverable(S, "d1")
    assert asked.endings == [Ending(failed=True, error=UNDELIVERED)]


async def test_released_means_nobody_is_told(asked):
    asked.tw.release(asked.watch)
    await asked.turn("hi", "hello")
    assert asked.endings == []
    # An old watch let go late does not take a newer one with it.
    again = asked.tw.watch(S, asked._ended)
    asked.tw.release(asked.watch)
    await asked.turn("hi", "hello")
    assert len(asked.endings) == 1
    asked.tw.release(again)


# ---------------------------------------- every way a session can close


@pytest.fixture
async def mgr():
    db = Database(":memory:")
    await db.initialize()
    m = SessionManager()
    await m.initialize(db)
    yield m
    await db.close()


@pytest.mark.parametrize("how", ["archive", "archive_and_replace", "delete", "agent_archived"])
async def test_a_session_that_closes_ends_the_wait(mgr, how):
    agent = await mgr.db.ensure_system_agent(None)
    session = await mgr.create_session(agent_id=agent["id"], name="s", working_dir="/tmp")
    endings: list[Ending] = []

    async def ended(ending: Ending) -> None:
        endings.append(ending)

    mgr.turn_watch.watch(session.id, ended)
    # Idle and waiting for its person, the state nothing else would ever end.
    await mgr.create_pending_question(
        session.id, [{"question": "Which?", "options": []}], answer_as_turn=True
    )
    await mgr._broadcast({"type": "result", "session_id": session.id, "is_error": False})
    assert endings == []
    if how == "archive":
        await mgr.archive_session(session.id, replace=False)
    elif how == "archive_and_replace":
        await mgr.archive_session(session.id)
    elif how == "delete":
        await mgr.delete_session(session.id)
    else:
        await mgr.evict_agent_sessions(agent["id"])
    assert endings == [Ending(failed=True, error=CLOSED)]


async def test_an_answer_that_cannot_start_its_turn_ends_the_wait(mgr, monkeypatch):
    agent = await mgr.db.ensure_system_agent(None)
    session = await mgr.create_session(agent_id=agent["id"], name="s", working_dir="/tmp")
    endings: list[Ending] = []

    async def ended(ending: Ending) -> None:
        endings.append(ending)

    async def refuse(*a, **k):
        raise ValueError("account disabled")

    monkeypatch.setattr(mgr, "start_message", refuse)
    mgr.turn_watch.watch(session.id, ended)
    qid = await mgr.create_pending_question(
        session.id, [{"question": "Which?", "options": []}], answer_as_turn=True
    )
    await mgr._broadcast({"type": "result", "session_id": session.id, "is_error": False})
    await mgr.answer_question(session.id, qid, [{"selected": [], "text": "x"}])
    assert endings == [Ending(failed=True, error=UNDELIVERED)]


# ------------------------------- an answer that begins behind something else


class AskedWhileBusy(Asked):
    """Watched for a message that is still in the session's queue."""

    def __init__(self) -> None:
        self.tw = TurnWatch()
        self.endings = []
        self.queued = {"mine"}
        self.watch = self.tw.watch(
            S, self._ended, prompt="mine", waiting=lambda: "mine" in self.queued
        )

    async def hears(self, prompt: str, kind: str = "user_message") -> None:
        self.queued.discard(prompt)
        await self.frame(kind, content=prompt)


async def test_the_turn_in_front_is_not_the_answer():
    asked = AskedWhileBusy()
    await asked.frame("assistant_text", content="for somebody else")
    await asked.frame("result", is_error=False)
    await asked.hears("mine")
    await asked.frame("assistant_text", content="for you")
    await asked.frame("result", is_error=False)
    assert asked.endings == [Ending(text=("for you",))]


@pytest.mark.parametrize("how", [{"type": "error"}, {"type": "result", "is_error": True}])
async def test_what_is_in_front_may_fail_without_failing_this(how):
    """The person interrupts the turn in front, or it crashes; the one behind
    it still runs."""
    asked = AskedWhileBusy()
    kind = {k: v for k, v in how.items() if k != "type"}
    await asked.frame(how["type"], **kind)
    assert asked.endings == []
    await asked.hears("mine")
    await asked.frame("result", is_error=False)
    assert len(asked.endings) == 1 and not asked.endings[0].failed


async def test_a_message_steered_into_the_turn_is_answered_by_it():
    asked = AskedWhileBusy()
    await asked.hears("mine", "steered")
    await asked.frame("assistant_text", content="both done")
    await asked.frame("result", is_error=False)
    assert asked.endings == [Ending(text=("both done",))]


async def test_saying_more_puts_the_end_off_until_it_is_heard(asked):
    await asked.frame("user_message", content="go")
    asked.queued = {"more"}
    asked.tw.expect_turn(S, "more", waiting=lambda: "more" in asked.queued)
    await asked.frame("assistant_text", content="one")
    await asked.frame("result", is_error=False)
    assert asked.endings == []
    asked.queued.clear()
    await asked.turn("more", "two")
    assert asked.endings == [Ending(text=("one", "two"))]


async def test_an_error_with_nothing_queued_ends_it(asked):
    asked.tw.expect_turn(S, "more", waiting=lambda: False)
    await asked.frame("error", message="the CLI is gone")
    assert asked.endings == [Ending(failed=True, error="the CLI is gone")]
