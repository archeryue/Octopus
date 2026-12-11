"""Two fake tools and a scripted Agent, for the Channel conformance suite
(server/channels/conformance.py).

`FakeChat` is the opposite of `FakeFetcher` in every trait a `ChannelKind` has:
one is sent its messages, in HTML, in short pieces, with buttons; the other
comes for them, in Markdown, whole, with none. Passing both is what says the
core knows neither.

Everything between them is real: the session manager's queue and turns, the
database, delegations, uploads. Only the model is scripted, at `_run_backend`.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import itertools
import re
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from server.agent_manager import AgentManager
from server.artifacts import announce, publish
from server.bg_tasks import BgTaskRecord
from server.channels import registry
from server.channels.conformance import STEP_TIMEOUT_S, Seen
from server.channels.contract import (
    ChannelKind,
    Connection,
    ConnectionIdentity,
    Desk,
    Field,
    Inbound,
    InboundFile,
    Rejected,
    Rendered,
    TryAgain,
)
from server.channels.core import ChannelManager
from server.config import settings
from server.database import Database
from server.delegations import DelegationManager
from server.instance import instance
from server.models import MessageContent, MessageRole
from server.session_manager import SessionManager

OWNER = "the-owner"
QUIET_S = 0.15


async def until(what: str, check: Callable[[], Any], timeout: float = STEP_TIMEOUT_S) -> Any:
    """Poll an async or plain check until it gives something."""
    end = asyncio.get_running_loop().time() + timeout
    while True:
        got = check()
        if isinstance(got, Awaitable):
            got = await got
        if got:
            return got
        assert asyncio.get_running_loop().time() < end, f"never happened: {what}"
        await asyncio.sleep(0.005)


# ----------------------------------------------------------------- the tools


class FakeChat:
    """A chat service that pushes: its own server side and its adapter."""

    kind = ChannelKind(
        kind="fakechat",
        display="Fakechat",
        delivery="pushed",
        sign_in="pairing",
        fields=(Field("name", "Bot name"), Field("token", "Bot token", secret=True)),
        text_limit=1000,
        markup="html",
        audience="owner",
        choices=True,
    )

    def __init__(self) -> None:
        self.updates: defaultdict[str, asyncio.Queue[tuple[Inbound, asyncio.Event]]] = defaultdict(
            asyncio.Queue
        )
        self.chats: defaultdict[tuple[str, str], list[Seen]] = defaultdict(list)
        self.refusals = 0
        self.gone: set[str] = set()
        self.polling = 0
        self.attempts = 0

    async def verify(self, fields: Mapping[str, str]) -> ConnectionIdentity:
        if fields["token"] == "bad":
            raise Rejected("Fakechat does not know this token.")
        return ConnectionIdentity(
            label=f"@{fields['name']}", pairing_link="https://fake.chat/bot?start={code}"
        )

    async def run(self, connection: Connection, desk: Desk) -> None:
        assert connection.secrets["token"].startswith("token-"), connection.config
        self.polling += 1
        try:
            while True:
                update, done = await self.updates[connection.secrets["token"]].get()
                with contextlib.suppress(TryAgain):
                    await desk.receive(update)
                done.set()
        finally:
            self.polling -= 1

    async def deliver(self, connection: Connection, thread_key: str, part: Rendered) -> None:
        self.attempts += 1
        if thread_key in self.gone:
            raise Rejected("the chat is gone")
        if self.refusals:
            self.refusals -= 1
            raise RuntimeError("Fakechat is having a bad day")
        assert len(part.text) <= (self.kind.text_limit or 0), "over the limit"
        # What the tool would make of the markup: an unbalanced tag is refused.
        tags = re.findall(r"<(/?)([a-z]+)[^>]*>", part.text)
        opened: list[str] = []
        for closing, tag in tags:
            if not closing:
                opened.append(tag)
            else:
                assert opened and opened.pop() == tag, f"broken HTML: {part.text[:200]!r}"
        assert not opened, f"unclosed HTML: {part.text[:200]!r}"
        self.chats[connection.secrets["token"], thread_key].append(
            Seen(
                text=html.unescape(re.sub(r"<[^>]*>", "", part.text)),
                buttons=part.question.options if part.question else (),
                question=part.question.id if part.question else None,
                file=(part.file.name, await part.file.read()) if part.file else None,
            )
        )


class FakeFetcher:
    """A tool that calls in and comes back for its answers."""

    kind = ChannelKind(
        kind="fakefetch",
        display="Fakefetch",
        delivery="fetched",
        sign_in="oauth",
        audience="room",
    )


# ----------------------------------------------------------------- the Agent


class Script:
    """One session's Agent: what it is given and what it does."""

    def __init__(self, bench: Bench, session_id: str) -> None:
        self._bench = bench
        self.session_id = session_id
        self.prompts: asyncio.Queue[str] = asyncio.Queue()
        self.actions: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    async def turn(self) -> str:
        return await asyncio.wait_for(self.prompts.get(), STEP_TIMEOUT_S)

    async def _do(self, event: dict[str, Any]) -> None:
        await self.actions.put({**event, "session_id": self.session_id})

    async def says(self, text: str) -> None:
        await self._do({"type": "assistant_text", "content": text})

    async def ends(self) -> None:
        await self._do({"type": "result", "is_error": False})

    async def fails(self) -> None:
        await self._do({"type": "result", "is_error": True})

    async def asks_person(self, *questions: dict[str, Any], confirm: bool = False) -> str:
        qid = await self._bench.mgr.create_pending_question(
            self.session_id, list(questions), answer_as_turn=not confirm
        )
        assert qid
        return qid

    async def asks_agent(self, name: str) -> Script:
        rec = await self._bench.dm.start_delegation(
            parent_session_id=self.session_id, agent_name=name, request="what do you think?",
            user_id=self._bench.me,
        )
        return self._bench.script(rec.delegation_id)

    async def publishes(self, name: str, data: bytes) -> None:
        s = self._bench.mgr.sessions[self.session_id]
        Path(s.working_dir).mkdir(parents=True, exist_ok=True)
        (Path(s.working_dir) / name).write_bytes(data)
        row = await publish(
            self._bench.db,
            session={"id": s.id, "user_id": s.user_id, "agent_id": s.agent_id,
                     "working_dir": s.working_dir},
            path=name, title=None, origin="agent",
        )
        await announce(self._bench.mgr, row)

    async def starts_work(self) -> Callable[[], Awaitable[None]]:
        tid, started = uuid.uuid4().hex[:12], datetime.now(UTC).isoformat()
        await self._bench.db.create_bg_task(tid, self.session_id, "pytest", "tests", "/tmp", started)

        async def finish() -> None:
            ended = datetime.now(UTC).isoformat()
            await self._bench.db.update_bg_task(tid, status="completed", exit_code=0, completed_at=ended)
            assert await self._bench.mgr.deliver_bg_result(
                BgTaskRecord(tid, self.session_id, "pytest", "tests", "/tmp", "completed", 0,
                             "ok", "", False, started, ended)
            )

        return finish

    async def attachments(self) -> list[tuple[str, bytes]]:
        rows = await self._bench.db.load_messages(self.session_id)
        files = [a for r in rows for a in r.get("attachments") or []]
        from server.attachments import get_path

        return [
            (
                a["filename"],
                Path(await get_path(self._bench.me, self.session_id, a["id"]) or "").read_bytes(),
            )
            for a in files
        ]


# ----------------------------------------------------------------- the bench


class Bench:
    """Octopus with one Channel and one connection of `kind`."""

    redelivers = True

    def __init__(self, db: Database, me: str | None, other: str | None, adapter: Any) -> None:
        self.db, self.me, self.other, self.adapter = db, me, other, adapter
        self.kind: ChannelKind = adapter.kind
        self._events = itertools.count(1)
        self._scripts: dict[str, Script] = {}
        self._read: defaultdict[tuple[int, str], int] = defaultdict(int)
        self.connections: list[tuple[str, str]] = []  # (id, token)

    def script(self, session_id: str) -> Script:
        return self._scripts.setdefault(session_id, Script(self, session_id))

    async def open(self) -> None:
        registry.register(self.adapter)
        agents = AgentManager(self.db)
        ids = {
            name: (await agents.create_agent(name=name, user_id=self.me))["id"]
            for name in ("Vera", "Pete", "Quinn")
        }
        await self._boot()
        self.channel = await self.channels.create_channel(
            name="Mine", agents=[ids["Vera"], ids["Pete"]], user_id=self.me
        )
        self.agents = ids
        await self._connect(self.channel["id"], self.me)

    async def _boot(self) -> None:
        self.mgr = SessionManager()
        await self.mgr.initialize(self.db)
        self.mgr._run_backend = self._play  # type: ignore[method-assign]
        self.dm = DelegationManager()
        self.dm.bind(session_mgr=self.mgr, db=self.db)
        self.channels = ChannelManager()
        self.channels.bind(self.mgr, self.db)
        await self.channels.start()

    async def _play(self, session: Any, prompt: str) -> AsyncIterator[dict[str, Any]]:
        """The scripted Agent, where a CLI would have been."""
        script = self.script(session.id)
        await script.prompts.put(prompt)
        while True:
            event = await script.actions.get()
            if event is None:
                return
            if event["type"] == "assistant_text":
                await self.mgr._persist_message(
                    session,
                    MessageContent(role=MessageRole.assistant, type="text", content=event["content"]),
                )
            yield event
            if event["type"] == "result":
                return

    async def _connect(self, channel_id: str, user_id: str | None) -> None:
        token = f"token-{len(self.connections)}"
        if self.kind.sign_in == "oauth":
            row = await self.channels.signed_in(
                channel_id, self.kind.kind, app=self.kind.display, client_id=token,
                origin="http://octopus.test", user_id=user_id,
            )
            await self.db.set_channel_owner(row["id"], OWNER, user_id=user_id, name=None)
            self.connections.append((row["id"], token))
        else:
            row = await self.channels.connect(
                channel_id, self.kind.kind, {"name": "bot", "token": token},
                origin="http://octopus.test", user_id=user_id,
            )
            self.connections.append((row["id"], token))
            n = len(self.connections) - 1
            code = await self.channels.pairing_code(row["id"], user_id=user_id)
            await self.send(f"/start {code['code']}", thread="pairing", connection=n)
            await self.sees(thread="pairing", connection=n)

    async def close(self) -> None:
        registry.unregister(self.kind.kind)
        await self.channels.shutdown()
        self.dm.shutdown()
        await self._kill()

    async def _kill(self) -> None:
        for s in list(self.mgr.sessions.values()):
            for task in (s._inner_task, s._active_task):
                if task and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task

    def thread_key(self, thread: str, connection: int) -> str:
        """What the tool calls this thread."""
        return thread

    # ------------------------------------------------------------- the person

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
        context: str | None = None,
        agent: str | None = None,
    ) -> None:
        def fetch(data: bytes) -> Callable[[], Awaitable[bytes]]:
            async def get() -> bytes:
                return data

            return get

        message = Inbound(
            event_id=event_id or f"ev-{next(self._events)}",
            sender=sender or OWNER,
            thread_key=thread,
            text=text,
            agent=agent,
            answers=question,
            conversation=conversation,
            files=tuple(InboundFile(n, fetch(d), size=len(d)) for n, d in files),
            context=context,
        )
        cid, token = self.connections[connection]
        if self.kind.delivery == "fetched":
            with contextlib.suppress(TryAgain):
                await self.channels.desk(cid).receive(message)
            return
        done = asyncio.Event()
        await self.adapter.updates[token].put((message, done))
        if self.channels._runners.get(cid):
            await asyncio.wait_for(done.wait(), STEP_TIMEOUT_S)

    async def _new(self, thread: str, connection: int, wait: float) -> list[Seen]:
        cid, token = self.connections[connection]
        if self.kind.delivery == "fetched":
            return [
                seen
                for m in await self.channels.read(cid, thread, wait=wait)
                for seen in (
                    Seen(text=m.text, question=m.question.id if m.question else None),
                    *[Seen(text="", file=(f.name, await f.read())) for f in m.files],
                )
            ]
        chat, at = self.adapter.chats[token, thread], self._read[connection, thread]
        end = asyncio.get_running_loop().time() + wait
        while len(chat) <= at and asyncio.get_running_loop().time() < end:
            await asyncio.sleep(0.005)
        new = chat[at:]
        self._read[connection, thread] = len(chat)
        return new

    async def sees(self, count: int = 1, *, thread: str = "t1", connection: int = 0) -> list[Seen]:
        seen: list[Seen] = []
        while len(seen) < count:
            new = await self._new(thread, connection, STEP_TIMEOUT_S)
            assert new, f"nothing arrived on {thread}, after {seen}"
            seen += new
        return seen

    async def sees_nothing(self, *, thread: str = "t1", connection: int = 0) -> None:
        new = await self._new(thread, connection, QUIET_S)
        assert not new, f"{thread} was told {new}"

    # -------------------------------------------------------------- Octopus

    async def _at(self, thread: str, connection: int) -> dict[str, Any] | None:
        cid, _ = self.connections[connection]
        address = await self.db.get_channel_address(cid, self.thread_key(thread, connection))
        if not address or not address["conversation_id"]:
            return None
        row = await self.db.get_channel_connection(cid, user_id=None)
        assert row is not None
        return await self.db.get_channel_conversation(
            address["conversation_id"], channel_id=row["channel_id"]
        )

    async def agent(self, thread: str = "t1", *, connection: int = 0) -> Script:
        at = await until("a conversation", lambda: self._at(thread, connection))
        return self.script(at["session_id"])

    async def sessions(self) -> int:
        return len(await self.db.list_channel_conversations(self.channel["id"]))

    async def agent_name(self, thread: str = "t1") -> str:
        at = await self._at(thread, 0)
        assert at is not None
        return next(n for n, i in self.agents.items() if i == at["agent_id"])

    async def conversation(self, thread: str = "t1") -> str:
        at = await self._at(thread, 0)
        assert at is not None
        return at["id"]

    async def is_open(self, session_id: str) -> bool:
        return session_id in self.mgr.sessions

    async def answer_in_octopus(self, session_id: str, question_id: str, text: str) -> None:
        assert await self.mgr.answer_question(
            session_id, question_id, [{"selected": [text], "text": None}]
        )

    async def connect_second(self) -> None:
        await self._connect(self.channel["id"], self.me)

    async def connect_other_account(self) -> None:
        self.connections.append(("", ""))  # so the next one is number 2
        agent = await AgentManager(self.db).create_agent(name="Vera", user_id=self.other)
        channel = await self.channels.create_channel(
            name="Theirs", agents=[agent["id"]], user_id=self.other
        )
        await self._connect(channel["id"], self.other)

    async def disconnect(self) -> None:
        await self.channels.disconnect(self.connections[0][0], user_id=self.me)

    async def restart(self) -> None:
        # Nothing is told: the tasks simply stop, as a killed process's do.
        for cid in list(self.channels._runners):
            await self.channels._close(cid)
        self.channels._exchanges.clear()
        await self.channels.shutdown()
        self.mgr.turn_watch._watches.clear()
        self.dm.shutdown()
        await self._kill()
        self._scripts.clear()
        await self._boot()

    async def drain(self, on: bool) -> None:
        instance.draining_since = datetime.now(UTC).isoformat() if on else None

    async def passive_copy_opens(self) -> int:
        copy = ChannelManager()
        was, settings.passive = settings.passive, True
        try:
            copy.bind(SessionManager(), self.db)
            await copy.start()
            return len(copy._runners)
        finally:
            settings.passive = was
            await copy.shutdown()

    async def tool_refuses(self, times: int) -> bool:
        if self.kind.delivery == "fetched":
            return False
        self.adapter.refusals = times
        return True
