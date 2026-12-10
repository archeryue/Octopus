"""When an asked-for answer is final (docs/plans/channels.md §2).

Something outside a session asks its Agent for an answer: another Agent
(`delegations.py`), an Application (`app_agent.py`), a Channel. The end of a
turn is not the end of that answer, because an Agent may end its turn *waiting*:

  - it asked another Agent (`octox agents ask`), whose reply arrives as a later
    turn, so what it has said so far is "I've asked Pete";
  - it asked its person (`octox ask`), whose answer arrives as a later turn.

So each reply an Agent is owed is remembered by its id from the moment it asks
until the turn that carries the reply *begins*, and the answer is final at the
end of the first turn that leaves nothing owed. The turn is recognised by the
marker it starts with. Nothing here samples what happens to be running or
pending when a turn ends: both were tried, and both lost to a fast reply
(agent-collaboration.md §5.5).

`SessionManager` owns the one instance and feeds it its own events. No other
code decides whether an Agent is done.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# How a turn that carries a reply begins. A question *from* another Agent
# (`[agent-question:…]`) is not one: that Agent still owes its reply.
_REPLY_MARKERS = ("[agent-reply:", "[agent-error:", "[user-answer ")

CLOSED = "the conversation was closed before it answered"
UNDELIVERED = "the reply it was waiting for could not be delivered"


@dataclass(frozen=True)
class Ending:
    """What a watched session's work came to."""

    text: tuple[str, ...] = ()
    cost: float | None = None
    failed: bool = False
    # Why it failed, in the session's words; None when the turn's result was an
    # error and said nothing more.
    error: str | None = None


@dataclass(eq=False)
class Watch:
    """One asked-for answer, from the first turn to the last."""

    session_id: str
    on_end: Callable[[Ending], Awaitable[None]]
    # What the answer is so far. A turn that ended by asking another Agent may
    # already hold half of it, so its text stays; "I've put the question to
    # you" never is, so a turn that asked the person starts it over.
    text: list[str] = field(default_factory=list)
    _owed: set[str] = field(default_factory=set)
    _asked_person: bool = False
    _in_turn: bool = True
    # Messages of the asker's own that have yet to reach the Agent, by their
    # words. Each is a turn of its own or joins the one running, and either way
    # the answer is not final before it has.
    _unheard: list[str] = field(default_factory=list)
    _waiting: list[Callable[[], bool]] = field(default_factory=list)
    # Whether the first of them has: until then the session is doing something
    # else, whose words and end are not this answer's.
    _begun: bool = True


class TurnWatch:
    """The watches in progress, at most one per session."""

    def __init__(self) -> None:
        self._watches: dict[str, Watch] = {}

    # ------------------------------------------------------- who is waiting

    def watch(
        self,
        session_id: str,
        on_end: Callable[[Ending], Awaitable[None]],
        *,
        prompt: str | None = None,
        waiting: Callable[[], bool] | None = None,
    ) -> Watch:
        """Wait for this session's answer. Called *before* its turn starts: the
        first event can land while `start_message` is still awaiting. `on_end`
        runs once, unless the watch is released first.

        A session that may be busy with something else is watched for `prompt`:
        the answer begins where that message does. `waiting` says whether it is
        still in the session's queue, which tells a failure before it begins
        from the failure of what it is queued behind."""
        watch = Watch(session_id=session_id, on_end=on_end)
        self._watches[session_id] = watch
        if prompt is not None:
            watch._begun = watch._in_turn = False
            self.expect_turn(session_id, prompt, waiting=waiting)
        return watch

    def expect_turn(
        self, session_id: str, prompt: str, *, waiting: Callable[[], bool] | None = None
    ) -> None:
        """The asker says more while the Agent works; the same answer covers it."""
        watch = self._watches.get(session_id)
        if watch is not None:
            watch._unheard.append(prompt)
            if waiting is not None:
                watch._waiting.append(waiting)

    def release(self, watch: Watch | None) -> None:
        """Nobody is waiting any more; `on_end` will not run."""
        if watch is not None and self._watches.get(watch.session_id) is watch:
            del self._watches[watch.session_id]

    # ------------------------------------------------- what the Agent is owed

    def expect(self, session_id: str, reply_id: str, *, person: bool = False) -> None:
        """The session asked, and a later turn will carry the reply: a
        delegation's id, or a question's (`person`)."""
        watch = self._watches.get(session_id)
        if watch is not None:
            watch._owed.add(reply_id)
            watch._asked_person = watch._asked_person or person

    async def undeliverable(self, session_id: str, reply_id: str) -> None:
        """The turn that was to carry this reply could not be started."""
        watch = self._watches.get(session_id)
        if watch is None or reply_id not in watch._owed:
            return
        watch._owed.discard(reply_id)
        if not watch._owed and not watch._unheard and not watch._in_turn:
            await self._end(watch, Ending(failed=True, error=UNDELIVERED))

    async def closed(self, session_id: str) -> None:
        """The session is gone: archived, deleted, its Agent archived."""
        watch = self._watches.get(session_id)
        if watch is not None:
            await self._end(watch, Ending(failed=True, error=CLOSED))

    # --------------------------------------------------------------- the bus

    async def on_broadcast(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        if kind == "session_archived":
            await self.closed(msg.get("old_session_id") or "")
            return
        watch = self._watches.get(msg.get("session_id") or "")
        if watch is None:
            return
        if kind in ("user_message", "steered"):
            prompt = msg.get("content") or ""
            if prompt in watch._unheard:
                watch._unheard.remove(prompt)
                watch._begun = True
            if watch._begun:
                watch._in_turn = True
                self._note_reply(watch, prompt)
        elif kind == "error":
            if any(still() for still in watch._waiting):
                # An interrupt stops one turn, and what is queued behind it
                # runs: the answer is that turn's.
                watch._in_turn = False
                return
            await self._end(
                watch, Ending(failed=True, error=str(msg.get("message") or "") or None)
            )
        elif not watch._begun:
            return
        elif kind == "assistant_text":
            text = msg.get("content")
            if isinstance(text, str) and text:
                watch.text.append(text)
        elif kind == "question_withdrawn":
            # An interrupt or a close: its own event follows and ends the watch.
            watch._owed.discard(msg.get("question_id") or "")
        elif kind == "result":
            await self._turn_ended(watch, msg)

    @staticmethod
    def _note_reply(watch: Watch, prompt: str) -> None:
        marker = prompt.split("\n", 1)[0]
        if marker.startswith(_REPLY_MARKERS):
            watch._owed = {
                i for i in watch._owed if f"={i}]" not in marker and f"={i} " not in marker
            }

    async def _turn_ended(self, watch: Watch, msg: dict[str, Any]) -> None:
        watch._in_turn = False
        queued = any(still() for still in watch._waiting)
        if msg.get("is_error") and not queued:
            # At once, whatever is owed: a crashed Agent in the middle of a
            # chain would otherwise hang its caller.
            await self._end(watch, Ending(failed=True))
            return
        if queued or watch._owed or watch._unheard:
            if watch._asked_person:
                watch.text.clear()
                watch._asked_person = False
            logger.debug(
                "session %s ended a turn still owed %d replies and %d turns",
                watch.session_id, len(watch._owed), len(watch._unheard),
            )
            return
        await self._end(watch, Ending(text=tuple(watch.text), cost=msg.get("cost")))

    async def _end(self, watch: Watch, ending: Ending) -> None:
        # Released first: `on_end` starts turns and archives sessions, and what
        # those broadcast must not end it again.
        self.release(watch)
        await watch.on_end(ending)
