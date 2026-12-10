"""The outbox: whatever an Agent says back is a row first (channels.md §2).

`pushed` tools are sent their rows by one worker per connection, a thread's rows
in order, until the tool accepts them. `fetched` tools read theirs. Neither is
a special case of the other, and no kind is named here.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from ..instance import instance
from .contract import (
    ChannelAdapter,
    ChannelKind,
    ChannelMessage,
    Connection,
    MessageKind,
    OutboundFile,
    Question,
    Rejected,
    Rendered,
)
from .links import file_link
from .render import pieces

if TYPE_CHECKING:
    from ..database import Database

logger = logging.getLogger(__name__)

# A reply longer than this many messages goes as its first, with the whole as a
# file: nobody reads the ninth message of a wall.
MAX_PARTS = 4
# How long until a delivery the tool did not take is tried again. The last one
# repeats: a tool that is down for a day gets its messages when it is back.
RETRY_SECONDS = (1.0, 5.0, 15.0, 60.0, 300.0)


def now() -> str:
    return datetime.now(UTC).isoformat()


def question_in(row: dict[str, Any]) -> Question | None:
    q = row["question"]
    if not q:
        return None
    return Question(id=q["id"], text=q["text"], options=tuple(q["options"]), multiple=q["multiple"])


class Outbox:
    def __init__(self, db: Database) -> None:
        self._db = db
        self._changed: dict[str, asyncio.Event] = {}

    # ---------------------------------------------------------------- in

    async def post(
        self,
        connection_id: str,
        thread_key: str,
        kind: MessageKind,
        text: str,
        *,
        exchange_id: str | None = None,
        question: Question | None = None,
        files: tuple[str, ...] = (),
    ) -> int:
        """`files` are artifacts, by id."""
        seq = await self._db.post_channel_message(
            connection_id,
            thread_key,
            exchange_id=exchange_id,
            kind=kind,
            body=text,
            question=None
            if question is None
            else {
                "id": question.id,
                "text": question.text,
                "options": list(question.options),
                "multiple": question.multiple,
            },
            files=list(files),
            now=now(),
        )
        self.wake(connection_id)
        return seq

    def wake(self, connection_id: str) -> None:
        """Every waiter on the connection looks again."""
        event = self._changed.pop(connection_id, None)
        if event is not None:
            event.set()

    def _change(self, connection_id: str) -> asyncio.Event:
        return self._changed.setdefault(connection_id, asyncio.Event())

    # ------------------------------------------------------------ fetched

    async def read(
        self,
        connection: dict[str, Any],
        kind: ChannelKind,
        thread_key: str,
        *,
        wait: float = 0.0,
    ) -> list[ChannelMessage]:
        """The rows after the last ones read, waiting up to `wait` seconds for
        one. What this returns has been seen."""
        cid = connection["id"]
        deadline = asyncio.get_running_loop().time() + wait
        while True:
            # Before looking: a row posted in between then sets this one.
            changed = self._change(cid)
            address = await self._db.get_channel_address(cid, thread_key)
            seen = address["cursor"] if address else 0
            rows = await self._db.channel_messages_after(cid, thread_key, seen)
            left = deadline - asyncio.get_running_loop().time()
            if rows or left <= 0:
                break
            if instance.stopping or not await _woken(changed, left):
                break
        messages = [await self._message(connection, kind, r) for r in rows]
        if rows:
            stamp = now()
            for r in rows:
                await self._db.channel_message_delivered(r, stamp)
            await self._db.advance_channel_cursor(cid, thread_key, rows[-1]["seq"])
        return messages

    async def latest(
        self, connection: dict[str, Any], kind: ChannelKind, thread_key: str
    ) -> ChannelMessage | None:
        """The newest row, read or not: an answer may have been read by a
        request nobody was listening to any more."""
        row = await self._db.latest_channel_message(connection["id"], thread_key)
        return await self._message(connection, kind, row) if row else None

    async def _message(
        self, connection: dict[str, Any], kind: ChannelKind, r: dict[str, Any]
    ) -> ChannelMessage:
        return ChannelMessage(
            seq=r["seq"],
            kind=r["kind"],
            text=spelled_out(kind, r["body"], question_in(r)),
            question=question_in(r),
            files=await self._files(connection, r["files"]),
        )

    async def _files(
        self, connection: dict[str, Any], artifact_ids: list[str]
    ) -> tuple[OutboundFile, ...]:
        from ..artifacts import describe, locate
        from ..runtime import get_runtime

        out: list[OutboundFile] = []
        for artifact_id in artifact_ids:
            row = await self._db.get_artifact(artifact_id, user_id=connection["user_id"])
            path = await locate(row) if row else None
            if row is None or path is None:
                continue  # deleted since; the text still says what it was
            said = await describe(row)
            if not said["exists"]:
                continue

            async def read(path: str = path) -> bytes:
                return await get_runtime().read_file(connection["user_id"], path)

            out.append(
                OutboundFile(
                    name=said["name"], mime_type=said["mime_type"], size=said["size"], read=read,
                    id=artifact_id, link=file_link(artifact_id, connection["id"]),
                )
            )
        return tuple(out)

    # ------------------------------------------------------------- pushed

    async def deliver_forever(
        self, row: dict[str, Any], adapter: ChannelAdapter, connection: Connection
    ) -> None:
        """Send this connection its rows until cancelled."""
        while True:
            changed = self._change(row["id"])
            pending = await self._db.next_channel_messages(row["id"])
            stamp = now()
            due = [m for m in pending if not m["next_attempt_at"] or m["next_attempt_at"] <= stamp]
            for message in due:
                await self._deliver(row, adapter, connection, message)
            if due:
                continue
            soonest = min((m["next_attempt_at"] for m in pending), default=None)
            delay = None
            if soonest:
                delay = max(
                    0.0, (datetime.fromisoformat(soonest) - datetime.now(UTC)).total_seconds()
                )
            try:
                await asyncio.wait_for(changed.wait(), delay)
            except TimeoutError:
                pass

    async def _deliver(
        self,
        row: dict[str, Any],
        adapter: ChannelAdapter,
        connection: Connection,
        message: dict[str, Any],
    ) -> None:
        """One row, as the tool's messages. The ones it took are remembered, so
        a retry goes on from there and nothing arrives twice."""
        try:
            parts = parts_of(
                adapter.kind,
                message["body"],
                question_in(message),
                await self._files(row, message["files"]),
            )
            for i, part in enumerate(parts[message["parts_sent"] :], message["parts_sent"] + 1):
                await adapter.deliver(connection, message["thread_key"], part)
                await self._db.channel_part_sent(message, i)
                message["parts_sent"] = i
        except Rejected as refused:
            logger.info(
                "channel connection %s: a message was refused for good: %s", row["id"], refused
            )
            await self._db.channel_message_delivered(message, now(), refused=str(refused))
            return
        except Exception:
            wait = RETRY_SECONDS[min(message["attempts"], len(RETRY_SECONDS) - 1)]
            logger.warning(
                "channel connection %s: delivery failed, again in %.0f s",
                row["id"], wait, exc_info=True,
            )
            await self._db.channel_message_retry(
                message, (datetime.now(UTC) + timedelta(seconds=wait)).isoformat()
            )
            return
        await self._db.channel_message_delivered(message, now())


async def _woken(changed: asyncio.Event, seconds: float) -> bool:
    """Whether something changed in time. Not when the process is stopping: a
    parked request must not hold the exit (instance.py)."""
    waits = [
        asyncio.create_task(changed.wait()),
        asyncio.create_task(instance.until_stopping()),
    ]
    try:
        await asyncio.wait(waits, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        return changed.is_set()
    finally:
        for task in waits:
            task.cancel()


def parts_of(
    kind: ChannelKind, text: str, question: Question | None, files: tuple[OutboundFile, ...]
) -> list[Rendered]:
    """A row as messages this tool accepts: the text, then each file."""
    text = spelled_out(kind, text, question)
    if question is not None and not _has_buttons(kind, question):
        question = replace(question, options=())
    texts = pieces(text, kind.markup, kind.text_limit)
    if len(texts) > MAX_PARTS:
        data = text.encode()

        async def whole() -> bytes:
            return data

        files = (
            OutboundFile(name="reply.md", mime_type="text/markdown", size=len(data), read=whole),
            *files,
        )
        texts = [texts[0], *pieces("*The rest is in the attached file.*", kind.markup, kind.text_limit)]
    parts = [Rendered(text=t) for t in texts]
    if question is not None and parts:
        # The buttons belong under the end of the question.
        parts[-1] = replace(parts[-1], question=question)
    return [*parts, *(Rendered(text="", file=f) for f in files)]


def _has_buttons(kind: ChannelKind, question: Question) -> bool:
    return kind.choices and bool(question.options) and not question.multiple


def spelled_out(kind: ChannelKind, text: str, question: Question | None) -> str:
    """The text with a question's options in it, where no button shows them."""
    if question is None or not question.options or _has_buttons(kind, question):
        return text
    return f"{text}\n\n{numbered(question)}"


def numbered(question: Question) -> str:
    lines = [f"{n}. {o}" for n, o in enumerate(question.options, 1)]
    how = (
        "Reply with the numbers you choose, like `1, 3`, or in your own words."
        if question.multiple
        else "Reply with a number, or in your own words."
    )
    return "\n".join([*lines, "", how])
