"""What an adapter is handed: Octopus, for one connection (contract.Desk).

Asking goes through the core. Reading an Agent's other work goes through
`/api/v1`'s own routes, as a `Caller` of kind `channel`, so the rule that
decides what `octox ledger` shows decides this too and there is no second one
(channels.md §6).
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from ..api_v1.caller import Caller, channel_caller
from ..connectors.custom import resolve_connector
from ..scoping import UNSCOPED
from ..users import token_digest
from . import registry
from .contract import (
    AgentCard,
    ChannelMessage,
    ConversationCard,
    ConversationState,
    Inbound,
    NotThere,
    OutboundFile,
    Receipt,
    Said,
    Transcript,
    WorkCard,
)
from .links import drop_link

if TYPE_CHECKING:
    from .core import ChannelManager

DROP_MINUTES = 15
CONVERSATIONS_LISTED = 50
WORK_LISTED = 20
# A page of a transcript: this many messages, or this much text.
SAID_LISTED = 20
SAID_CHARS = 40_000

# Where a first message stops being the person's words (core.compose).
ABOUT = "--- about this conversation ---"

NO_CONVERSATION = "There is no such conversation on this Channel."
NOT_FOUND = "Not found. Either it does not exist or this Channel may not read it."
FILES_NEVER_CAME = (
    "Nobody added files before the link ran out, so the Agent was never asked. Ask again."
)


class ConnectionDesk:
    def __init__(
        self, manager: ChannelManager, connection_id: str, *, person: str | None = None
    ) -> None:
        self._manager = manager
        self._connection_id = connection_id
        self.person = person

    async def _row(self) -> dict[str, Any]:
        row = await self._manager._db.get_channel_connection(self._connection_id, user_id=UNSCOPED)  # unscoped: the connection is what proves the account
        if row is None:
            raise NotThere("This connection has been removed in Octopus.")
        return row

    # ---------------------------------------------------------------- asking

    async def receive(self, message: Inbound) -> Receipt:
        return await self._manager.receive(self._connection_id, message)

    async def read(self, thread_key: str, *, wait: float = 0.0) -> list[ChannelMessage]:
        return await self._manager.read(self._connection_id, thread_key, wait=wait)

    async def latest(self, thread_key: str) -> ChannelMessage | None:
        row = await self._row()
        kind = registry.adapter_for(row["kind"]).kind
        return await self._manager._outbox.latest(row, kind, thread_key)

    async def agents(self) -> list[AgentCard]:
        return [
            AgentCard(
                name=a["name"],
                description=" ".join((a["description"] or "").split()),
                connectors=await self._connectors_of(a["id"]),
                readable=bool(a["channels_may_read"]),
            )
            for a in await self._manager._agents_of(await self._row())
        ]

    async def _connectors_of(self, agent_id: str) -> tuple[str, ...]:
        """The services, never the accounts on them: which address or login it
        is belongs in Octopus. One that has to be reconnected does nothing."""
        db = self._manager._db
        kinds = dict.fromkeys(
            c["kind"]
            for c in await db.get_enabled_connectors_for_agent(agent_id)
            if not c["needs_reconnect"]
        )
        found = [await resolve_connector(db, kind) for kind in kinds]
        return tuple(c.display_name for c in found if c is not None)

    async def conversations(self) -> list[ConversationCard]:
        row = await self._row()
        names = await self._names(row)
        return [
            ConversationCard(
                id=c["id"],
                agent=names.get(c["agent_id"], "an archived Agent"),
                title=c["title"],
                state=self._state_of(c["session_id"]),
                last_active=c["last_active"],
            )
            for c in await self._manager._db.latest_channel_conversations(
                row["channel_id"], CONVERSATIONS_LISTED
            )
        ]

    async def _names(self, row: dict[str, Any]) -> dict[str, str]:
        rows = await self._manager._db.load_agents(include_archived=True, user_id=row["user_id"])
        return {a["id"]: a["name"] for a in rows}

    def _state_of(self, session_id: str) -> ConversationState:
        if session_id in self._manager._asking:
            return "asking"
        return "working" if self._manager.working(session_id) else "done"

    async def state(self, conversation: str) -> ConversationState:
        row = await self._row()
        db = self._manager._db
        found = await db.get_channel_conversation(conversation, channel_id=row["channel_id"])
        if found is None and self._manager.choosing(row["id"], conversation):
            return "asking"
        state = self._state_of(found["session_id"]) if found else "done"
        if state != "done":
            return state
        drop = await db.latest_channel_drop(row["id"], conversation)
        if drop is not None and drop["used_at"] is None:
            if drop["expires_at"] > _now():
                return "waiting_for_files"
            if found is None:
                raise NotThere(FILES_NEVER_CAME)
        if found is None and drop is None:
            raise NotThere(NO_CONVERSATION)
        return "done"

    async def stop(self, conversation: str) -> bool:
        row = await self._row()
        found = await self._manager._db.get_channel_conversation(
            conversation, channel_id=row["channel_id"]
        )
        if found is None:
            raise NotThere(NO_CONVERSATION)
        return await self._manager.stop(found["session_id"])

    # ----------------------------------------------------- files still to come

    async def link_for_files(self, message: Inbound) -> str:
        row = await self._row()
        why = await self._manager.would_refuse(row, message)
        if why:
            raise NotThere(why)
        token = secrets.token_urlsafe(32)
        await self._manager._db.create_channel_drop(
            token_hash=token_digest(token),
            connection_id=row["id"],
            thread_key=message.thread_key,
            message=await _as_json(message),
            expires_at=(datetime.now(UTC) + timedelta(minutes=DROP_MINUTES)).isoformat(),
        )
        return drop_link(row, token)

    # --------------------------------------------------------------- reading

    async def _caller(self, row: dict[str, Any]) -> Caller:
        return channel_caller(
            row["user_id"],
            {a["id"] for a in await self._manager._agents_of(row) if a["channels_may_read"]},
        )

    async def find_work(
        self, query: str | None = None, *, agent: str | None = None, since: str | None = None
    ) -> list[WorkCard]:
        from ..api_v1.ledger import list_ledger

        row = await self._row()
        caller = await self._caller(row)
        if agent:
            named = next(
                (
                    a
                    for a in await self._manager._agents_of(row)
                    if a["name"].lower() == agent.strip().lstrip("@").lower()
                    and caller.may_read_agent(a["id"])
                ),
                None,
            )
            if named is None:
                raise NotThere(f"This Channel cannot read the work of an Agent called “{agent}”.")
            caller = channel_caller(row["user_id"], {named["id"]})
        page = await _asked(
            list_ledger(
                self._manager._mgr, caller, agent=None, state=None, active=False, origin=None,
                q=query, window=since, changed_since=None, limit=WORK_LISTED, cursor=None,
            )
        )
        ours = await self._manager._db.channel_conversations_of(
            row["channel_id"], [i.session_id for i in page.items]
        )
        return [
            WorkCard(
                id=ours.get(i.session_id, i.session_id),
                agent=i.agent_name or "",
                title=i.title or "",
                summary=i.summary or "",
                state=i.state,
                last_active=i.last_activity_at,
                ours=i.session_id in ours,
            )
            for i in page.items
        ]

    async def transcript(self, work: str, *, before: int | None = None) -> Transcript:
        from ..api_v1.sessions import read_messages

        row = await self._row()
        db = self._manager._db
        ours = await db.get_channel_conversation(work, channel_id=row["channel_id"])
        if ours is not None:
            # What was said here, whatever its Agent lets others read.
            sid, caller = ours["session_id"], channel_caller(row["user_id"], {ours["agent_id"]})
        else:
            sid, caller = work, await self._caller(row)
        said: list[Said] = []
        length, earlier = 0, before
        while len(said) < SAID_LISTED and length < SAID_CHARS:
            page = await _asked(
                read_messages(
                    self._manager._mgr, caller, sid,
                    tail=None, before=earlier, after=None, limit=200, full=True,
                )
            )
            if not page.items:
                earlier = None
                break
            for item in reversed(page.items):
                earlier = item.seq
                if item.type != "text" or item.role not in ("user", "assistant") or not item.text:
                    continue
                who = "person" if item.role == "user" else "agent"
                words = _persons_own(item.text) if who == "person" else item.text
                said.append(Said(who, words[:SAID_CHARS], item.created_at))
                length += len(item.text)
                if len(said) >= SAID_LISTED or length >= SAID_CHARS:
                    break
            if not earlier:
                earlier = None
                break
        session = await db.get_session_row(sid)
        assert session is not None  # `read_messages` has just answered for it
        artifacts = [
            a
            for a in await db.list_artifacts(user_id=row["user_id"], session_id=sid)
            if a["origin"] != "upload"
        ]
        return Transcript(
            title=session["name"],
            agent=(await self._names(row)).get(session["agent_id"] or "", ""),
            said=tuple(reversed(said)),
            files=await self._manager._outbox._files(row, [a["id"] for a in artifacts]),
            earlier=earlier,
        )

    async def file(self, artifact: str) -> OutboundFile:
        from ..api_v1.artifacts import show_artifact

        row = await self._row()
        db = self._manager._db
        found = await db.get_artifact(artifact, user_id=row["user_id"])
        ours = found and await db.channel_conversations_of(row["channel_id"], [found["session_id"]])
        if not ours:
            await _asked(show_artifact(self._manager._mgr, await self._caller(row), artifact))
        files = await self._manager._outbox._files(row, [artifact])
        if not files:
            raise NotThere("That file has been deleted.")
        return files[0]


def _persons_own(text: str) -> str:
    """A message without what `core.compose` put around it."""
    marker, _, rest = text.partition("\n")
    words = rest if marker.startswith("[channel:") else text
    return words.split(f"\n\n{ABOUT}\n", 1)[0]


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def _asked(answer: Any) -> Any:
    """A `/api/v1` route's answer. Its refusals, 404 for what may not be read
    among them, are one answer here."""
    try:
        return await answer
    except HTTPException as e:
        raise NotThere(NOT_FOUND if e.status_code == 404 else str(e.detail)) from None


async def _as_json(message: Inbound) -> dict[str, Any]:
    """A message kept until its files come. The ones it has already are text
    the tool wrote out, so they are kept as text."""
    return {
        "event_id": message.event_id,
        "sender": message.sender,
        "text": message.text,
        "agent": message.agent,
        "conversation": message.conversation,
        "begin_as": message.begin_as,
        "documents": [
            {"name": f.name, "text": (await f.fetch()).decode()} for f in message.files
        ],
    }
