"""The adapter conformance suite (channels.md §9).

This module, not the protocol's type hints, is what an adapter must satisfy.
Every case runs against every adapter, `pushed` and `fetched` alike, with a
fake of its tool's server and a scripted Agent:

    from server.channels.conformance import CASES, Bench

    @pytest.mark.parametrize("case", CASES, ids=lambda c: c.__name__)
    async def test_conforms(case, bench: Bench):
        await case(bench)

A case speaks only to the `Bench`: what the person does in the tool, what they
see there, and what the Agent does. It never asks which tool this is. A case
raises `AssertionError` on a violation.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from .contract import ChannelKind

STEP_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class Seen:
    """One message, as its person sees it in the tool: the words without the
    tool's markup, and what came with them."""

    text: str
    buttons: tuple[str, ...] = ()
    question: str | None = None
    file: tuple[str, bytes] | None = None


class ScriptedAgent(Protocol):
    """The Agent's side of one conversation, turn by turn. Each method does
    what a real Agent would have done through its CLI and `octox`."""

    async def turn(self) -> str:
        """Wait for the next turn to begin; the prompt it was given."""
        ...

    async def says(self, text: str) -> None: ...
    async def ends(self) -> None: ...
    async def asks_person(self, *questions: dict[str, Any], confirm: bool = False) -> str: ...
    async def asks_agent(self, name: str) -> ScriptedAgent: ...
    async def publishes(self, name: str, data: bytes) -> None: ...
    async def starts_work(self) -> Callable[[], Awaitable[None]]:
        """Start a background task; the returned call finishes it."""
        ...

    async def attachments(self) -> list[tuple[str, bytes]]:
        """The files this conversation was given."""
        ...

    @property
    def session_id(self) -> str: ...


class Bench(Protocol):
    """One connection of the kind under test, on a Channel that reaches two
    Agents, Vera and Pete. A third, Quinn, exists and is not on it."""

    kind: ChannelKind

    # ------------------------------------------------- the person, in the tool
    async def send(
        self,
        text: str,
        *,
        thread: str = "t1",
        sender: str | None = None,
        event_id: str | None = None,
        files: tuple[tuple[str, bytes], ...] = (),
        question: str | None = None,
        conversation: str | None = None,
        connection: int = 0,
    ) -> None: ...

    async def sees(self, count: int = 1, *, thread: str = "t1", connection: int = 0) -> list[Seen]:
        """Wait for the next `count` messages. Each is seen once."""
        ...

    async def sees_nothing(self, *, thread: str = "t1", connection: int = 0) -> None: ...

    # ----------------------------------------------------------- the Agents
    async def agent(self, thread: str = "t1", *, connection: int = 0) -> ScriptedAgent:
        """Whoever this thread's conversation is with, once there is one."""
        ...

    # ------------------------------------------------------------- Octopus
    async def sessions(self) -> int: ...
    async def agent_name(self, thread: str = "t1") -> str: ...
    async def conversation(self, thread: str = "t1") -> str: ...
    async def is_open(self, session_id: str) -> bool: ...
    async def answer_in_octopus(self, session_id: str, question_id: str, text: str) -> None: ...
    async def connect_second(self) -> None:
        """Another connection of the same kind on the same Channel."""
        ...

    async def connect_other_account(self) -> None:
        """A connection (number 2) on another account's Channel, whose one
        Agent is called Vera too."""
        ...

    async def disconnect(self) -> None: ...
    async def restart(self) -> None:
        """Octopus stops without warning and starts again on the same data."""
        ...

    async def drain(self, on: bool) -> None: ...
    async def passive_copy_opens(self) -> int:
        """How many connections a passive copy of this install opens."""
        ...

    # Whether the tool may hand over the same message twice. One whose person's
    # every call is its own has no such thing as a redelivery.
    redelivers: bool

    async def tool_refuses(self, times: int) -> bool:
        """Make the tool fail the next deliveries. False if it never delivers
        (a `fetched` tool), and then there is nothing to fail."""
        ...


Case = Callable[[Bench], Awaitable[None]]
CASES: list[Case] = []


def case(fn: Case) -> Case:
    async def timed(bench: Bench) -> None:
        async with asyncio.timeout(STEP_TIMEOUT_S * 3):
            await fn(bench)

    timed.__name__ = fn.__name__
    timed.__doc__ = fn.__doc__
    CASES.append(timed)
    return timed


def _eq(got: Any, want: Any, what: str) -> None:
    assert got == want, f"{what}: {got!r}, not {want!r}"


async def _answered(b: Bench, text: str, reply: str, **where: Any) -> ScriptedAgent:
    """One whole exchange."""
    await b.send(text, **where)
    agent = await b.agent(**{k: v for k, v in where.items() if k in ("thread", "connection")})
    await agent.turn()
    await agent.says(reply)
    await agent.ends()
    return agent


async def _put_away(b: Bench, agent: ScriptedAgent) -> None:
    """Wait until the conversation is over: answered, and archived."""
    async with asyncio.timeout(STEP_TIMEOUT_S):
        while await b.is_open(agent.session_id):
            await asyncio.sleep(0.01)


@case
async def a_message_gets_its_answer_on_its_thread_once(b: Bench) -> None:
    await _answered(b, "Vera: what is 2 + 2?", "It is 4.")
    [seen] = await b.sees()
    _eq(seen.text, "It is 4.", "the answer")
    await b.sees_nothing()


@case
async def the_agent_is_told_where_the_message_came_from(b: Bench) -> None:
    await b.send("Vera: hello")
    agent = await b.agent()
    prompt = await agent.turn()
    assert prompt.startswith(f"[channel:{b.kind.display}]\nhello"), prompt
    assert b.kind.display in prompt.split("--- about this conversation ---", 1)[1]
    if b.kind.audience == "room":
        assert "Everybody in that room" in prompt
    await agent.says("hi")
    await agent.ends()
    await b.sees()
    await b.send("and again")
    again = await agent.turn()
    assert "about this conversation" not in again, "the place is described once, not every time"


@case
async def the_same_event_twice_makes_one_turn(b: Bench) -> None:
    if not b.redelivers:
        return
    await b.send("Vera: once", event_id="e-1")
    await b.send("Vera: once", event_id="e-1")
    agent = await b.agent()
    await agent.turn()
    await agent.says("Once.")
    await agent.ends()
    await b.sees()
    await b.send("Vera: once", event_id="e-1")
    await b.sees_nothing()
    _eq(await b.sessions(), 1, "conversations made")


@case
async def a_stranger_gets_silence_and_no_session(b: Bench) -> None:
    await b.send("Vera: let me in", sender="somebody-else")
    await b.sees_nothing()
    _eq(await b.sessions(), 0, "conversations made")


@case
async def a_fresh_ask_is_a_new_session_and_a_follow_up_the_same(b: Bench) -> None:
    first = await _answered(b, "Vera: one", "First.")
    await b.sees()
    other = await _answered(b, "Vera: two", "Second.", thread="t2")
    await b.sees(thread="t2")
    assert first.session_id != other.session_id, "two threads shared a session"
    # Put away once answered, and back for the follow-up.
    await _put_away(b, first)
    again = await _answered(b, "more", "Third.")
    [seen] = await b.sees()
    _eq(seen.text, "Third.", "the follow-up's answer")
    _eq(again.session_id, first.session_id, "the follow-up's session")


@case
async def a_message_sent_while_the_agent_works_joins_it(b: Bench) -> None:
    await b.send("Vera: start")
    agent = await b.agent()
    await agent.turn()
    await b.send("and this too")
    await agent.says("Started.")
    await agent.ends()
    prompt = await agent.turn()
    assert "and this too" in prompt
    await agent.says("That too.")
    await agent.ends()
    [seen] = await b.sees()
    assert "Started." in seen.text and "That too." in seen.text, seen
    await b.sees_nothing()


@case
async def an_unnamed_agent_is_asked_for_and_the_choice_kept(b: Bench) -> None:
    await b.send("what is the weather?")
    [asked] = await b.sees()
    if b.kind.choices:
        _eq(asked.buttons, ("Vera", "Pete"), "the choices")
    else:
        assert "1. Vera" in asked.text and "2. Pete" in asked.text, asked
    _eq(await b.sessions(), 0, "conversations before the choice")
    await b.send("2", question=asked.question)
    agent = await b.agent()
    prompt = await agent.turn()
    assert "what is the weather?" in prompt, "the first message was lost"
    _eq(await b.agent_name(), "Pete", "the Agent")
    await agent.says("Sunny.")
    await agent.ends()
    await b.sees()
    await _answered(b, "and tomorrow?", "Rain.")
    [seen] = await b.sees()
    _eq(seen.text, "Rain.", "the second answer, with nobody asked again")
    _eq(await b.agent_name(), "Pete", "the Agent afterwards")


@case
async def an_agent_not_allowed_is_refused_without_saying_it_exists(b: Bench) -> None:
    await b.send("@Quinn hello")
    [real] = await b.sees()
    await b.send("@Nobody hello", thread="t2")
    [made_up] = await b.sees(thread="t2")
    _eq(real.text.replace("Quinn", "X"), made_up.text.replace("Nobody", "X"), "the two refusals")
    _eq(await b.sessions(), 0, "conversations made")


@case
async def the_answer_is_the_final_one_when_the_agent_delegates(b: Bench) -> None:
    await b.send("Vera: what does Pete think?")
    vera = await b.agent()
    await vera.turn()
    pete = await vera.asks_agent("Pete")
    await pete.turn()
    await pete.says("HOP-7")
    await pete.ends()
    # Pete was quick: his reply is in before her asking turn is over.
    await vera.ends()
    await b.sees_nothing()
    relay = await vera.turn()
    assert "HOP-7" in relay
    await vera.says("Pete says HOP-7.")
    await vera.ends()
    [seen] = await b.sees()
    _eq(seen.text, "Pete says HOP-7.", "the answer")


_WHICH = {"question": "Which database?", "options": [{"label": "Postgres"}, {"label": "SQLite"}]}


async def _ask(b: Bench) -> tuple[ScriptedAgent, Seen]:
    await b.send("Vera: pick a database")
    agent = await b.agent()
    await agent.turn()
    await agent.says("Let me ask.")
    await agent.asks_person(_WHICH)
    [asked] = await b.sees()
    assert "Which database?" in asked.text
    if b.kind.choices:
        _eq(asked.buttons, ("Postgres", "SQLite"), "the choices")
    return agent, asked


async def _settled(b: Bench, agent: ScriptedAgent, want: str) -> None:
    prompt = await agent.turn()
    assert prompt.startswith("[user-answer ") and want in prompt, prompt
    await agent.says(f"{want} it is.")
    await agent.ends()
    [seen] = await b.sees()
    _eq(seen.text, f"{want} it is.", "the answer")


@case
async def a_question_can_be_answered_and_the_answer_waits_for_its_turn(b: Bench) -> None:
    agent, asked = await _ask(b)
    await agent.ends()
    await b.sees_nothing()
    assert await b.is_open(agent.session_id), "put away with a question open"
    await b.send("SQLite", question=asked.question)
    await _settled(b, agent, "SQLite")


@case
async def an_answer_faster_than_the_asking_turn_still_gets_its_reply(b: Bench) -> None:
    agent, asked = await _ask(b)
    await b.send("1", question=asked.question)
    await agent.ends()
    await _settled(b, agent, "Postgres")


@case
async def plain_words_answer_an_open_question(b: Bench) -> None:
    """Nobody in a chat presses Reply for this."""
    agent, _ = await _ask(b)
    await agent.ends()
    await b.send("neither, use Redis")
    await _settled(b, agent, "neither, use Redis")


@case
async def answering_twice_changes_nothing(b: Bench) -> None:
    agent, asked = await _ask(b)
    await agent.ends()
    await b.send("1", question=asked.question)
    await b.send("2", question=asked.question)
    [told] = await b.sees()
    assert "already" in told.text, told
    await _settled(b, agent, "Postgres")


@case
async def a_question_answered_in_octopus_is_answered_here_too(b: Bench) -> None:
    await b.send("Vera: pick a database")
    agent = await b.agent()
    await agent.turn()
    qid = await agent.asks_person(_WHICH)
    [asked] = await b.sees()
    await agent.ends()
    await b.answer_in_octopus(agent.session_id, qid, "Postgres")
    await b.send("2", question=asked.question)
    [told] = await b.sees()
    assert "already" in told.text, told
    await _settled(b, agent, "Postgres")


@case
async def several_questions_come_one_at_a_time(b: Bench) -> None:
    await b.send("Vera: set it up")
    agent = await b.agent()
    await agent.turn()
    await agent.asks_person(
        _WHICH,
        {"question": "Which days?", "options": [{"label": "Mon"}, {"label": "Tue"}, {"label": "Wed"}],
         "multiSelect": True},
    )
    await agent.ends()
    [first] = await b.sees()
    assert "Which days?" not in first.text
    await b.send("postgres", question=first.question)
    [second] = await b.sees()
    assert "Which days?" in second.text and "3. Wed" in second.text, second
    await b.send("1, 3", question=second.question)
    prompt = await agent.turn()
    assert "Postgres" in prompt and "Mon" in prompt and "Wed" in prompt and "Tue" not in prompt, prompt


@case
async def a_host_confirmation_is_linked_and_never_answered(b: Bench) -> None:
    await b.send("Vera: release it")
    agent = await b.agent()
    await agent.turn()
    qid = await agent.asks_person(
        {"question": "Release to production?", "options": [{"label": "Confirm"}]}, confirm=True
    )
    [notice] = await b.sees()
    assert "Release to production?" in notice.text and not notice.buttons, notice
    assert notice.question is None, "a confirmation was offered as a question"
    await b.send("Confirm", question=f"{qid}:0")
    [told] = await b.sees()
    assert "already" in told.text, told


@case
async def a_long_reply_arrives_whole_and_in_order(b: Bench) -> None:
    lines = [f"Line {n} of the report." for n in range(400)]
    await _answered(b, "Vera: report", "\n".join(lines))
    first, *more = await b.sees()
    if b.kind.text_limit is None:
        _eq(first.text.split("\n"), lines, "the reply")
        return
    while "attached" not in (more[-1].text if more else first.text) and not (more and more[-1].file):
        more += await b.sees()
        if len(more) > 10:
            break
    assert all(len(m.text) <= b.kind.text_limit for m in (first, *more))
    if not more[-1].file:
        more += await b.sees()
    assert more[-1].file is not None, "a wall of text with no file"
    _eq(more[-1].file[1].decode().split("\n"), lines, "the attached reply")
    assert "\n".join(lines).startswith(first.text[:200])


@case
async def a_reply_of_a_few_messages_is_cut_between_blocks(b: Bench) -> None:
    if b.kind.text_limit is None:
        return
    size = b.kind.text_limit * 2 // 3
    blocks = ["a" * size, "```python\n" + "\n".join(["x = 1"] * (size // 6)) + "\n```", "b" * size]
    await _answered(b, "Vera: go", "\n\n".join(blocks))
    seen = await b.sees(3)
    assert seen[0].text == blocks[0] and seen[2].text == blocks[2], [len(s.text) for s in seen]
    _eq(seen[1].text.count("x = 1"), size // 6, "lines of code in the middle message")


@case
async def markdown_survives(b: Bench) -> None:
    await _answered(
        b,
        "Vera: show me",
        "# Title\n\n**bold** and `a < b`\n\n- one\n- two\n\n"
        "[docs](https://example.com/a?b=1&c=2)\n\n| k | v |\n|---|---|\n| a | 1 |",
    )
    [seen] = await b.sees()
    for piece in ("Title", "bold", "a < b", "one", "two", "docs", "k", "1"):
        assert piece in seen.text, f"{piece!r} is gone from {seen.text!r}"
    if b.kind.markup != "markdown":
        assert "**" not in seen.text and "# " not in seen.text and "|--" not in seen.text, seen.text


_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c49444154789c63f8cfc0000003010100c9fe92ef0000000049454e44ae426082"
)


@case
async def a_file_goes_each_way_byte_for_byte(b: Bench) -> None:
    await b.send("Vera: look", files=(("photo.png", _PNG),))
    agent = await b.agent()
    await agent.turn()
    _eq([(n, d) for n, d in await agent.attachments()], [("photo.png", _PNG)], "what the Agent got")
    await agent.publishes("answer.png", _PNG)
    await agent.says("Here.")
    await agent.ends()
    seen = await b.sees()
    while seen[-1].file is None:
        seen += await b.sees()
    _eq(seen[-1].file, ("answer.png", _PNG), "what the person got")
    _eq(seen[0].text, "Here.", "the words with it")


@case
async def a_delivery_refused_twice_arrives_once(b: Bench) -> None:
    if not await b.tool_refuses(2):
        return
    await _answered(b, "Vera: hi", "Hello.")
    [seen] = await b.sees()
    _eq(seen.text, "Hello.", "the answer")
    await b.sees_nothing()


@case
async def work_that_outlives_the_answer_still_arrives(b: Bench) -> None:
    await b.send("Vera: run the tests")
    agent = await b.agent()
    await agent.turn()
    finish = await agent.starts_work()
    await agent.says("Running.")
    await agent.ends()
    [seen] = await b.sees()
    _eq(seen.text, "Running.", "the first answer")
    assert await b.is_open(agent.session_id), "put away with a background task running"
    await finish()
    await agent.turn()
    await agent.says("All pass.")
    await agent.ends()
    [late] = await b.sees()
    _eq(late.text, "All pass.", "the late one")


@case
async def restarted_with_a_reply_undelivered_it_is_delivered(b: Bench) -> None:
    down = await b.tool_refuses(1_000_000)
    agent = await _answered(b, "Vera: hi", "Hello.")
    await _put_away(b, agent)
    await b.restart()
    if down:
        await b.sees_nothing()
        await b.tool_refuses(0)
    [seen] = await b.sees()
    _eq(seen.text, "Hello.", "the answer")
    await b.sees_nothing()


@case
async def restarted_in_the_middle_it_says_so(b: Bench) -> None:
    await b.send("Vera: hi")
    agent = await b.agent()
    await agent.turn()
    await b.restart()
    [seen] = await b.sees()
    assert "restarted" in seen.text, seen
    # And the conversation goes on.
    again = await _answered(b, "again", "Back.")
    [seen] = await b.sees()
    _eq(seen.text, "Back.", "the answer afterwards")
    _eq(again.session_id, agent.session_id, "the session")


@case
async def draining_accepts_nothing_new_and_loses_nothing(b: Bench) -> None:
    await b.send("Vera: one")
    agent = await b.agent()
    await agent.turn()
    await b.drain(True)
    await b.send("Vera: two", thread="t2", event_id="held")
    await agent.says("One.")
    await agent.ends()
    [seen] = await b.sees()
    _eq(seen.text, "One.", "the answer that was in flight")
    await b.sees_nothing(thread="t2")
    _eq(await b.sessions(), 1, "conversations while draining")
    await b.drain(False)
    # The tool still has it, and offers it again.
    await b.send("Vera: two", thread="t2", event_id="held")
    other = await b.agent("t2")
    await other.turn()
    await other.says("Two.")
    await other.ends()
    [seen] = await b.sees(thread="t2")
    _eq(seen.text, "Two.", "the answer to the one held")


@case
async def a_passive_copy_opens_no_connection(b: Bench) -> None:
    _eq(await b.passive_copy_opens(), 0, "connections a passive copy opened")


@case
async def disconnecting_ends_access_at_once(b: Bench) -> None:
    await b.send("Vera: hi")
    agent = await b.agent()
    await agent.turn()
    await b.disconnect()
    await agent.says("Too late.")
    await agent.ends()
    await b.send("Vera: still there?", thread="t2")
    _eq(await b.sessions(), 1, "conversations made")


@case
async def one_accounts_connection_never_reaches_anothers_agent(b: Bench) -> None:
    await b.connect_other_account()
    await _answered(b, "Vera: mine", "Yours.")
    await b.sees()
    mine = await b.conversation()
    await b.send("hello", thread="x", conversation=mine, connection=2)
    [refused] = await b.sees(thread="x", connection=2)
    assert "no such conversation" in refused.text, refused
    theirs = await _answered(b, "Vera: hello", "Theirs.", thread="y", connection=2)
    [seen] = await b.sees(thread="y", connection=2)
    _eq(seen.text, "Theirs.", "the other account's own answer")
    assert theirs.session_id != (await b.agent()).session_id
    await b.sees_nothing()


@case
async def a_conversation_moves_between_connections(b: Bench) -> None:
    first = await _answered(b, "Vera: remember 7", "Noted.")
    await b.sees()
    await b.connect_second()
    here = await b.conversation()
    await b.send("what was it?", thread="elsewhere", conversation=here, connection=1)
    agent = await b.agent("elsewhere", connection=1)
    _eq(agent.session_id, first.session_id, "the session")
    await agent.turn()
    await agent.says("7.")
    await agent.ends()
    [seen] = await b.sees(thread="elsewhere", connection=1)
    _eq(seen.text, "7.", "the answer, where it was asked")
    await b.sees_nothing()
