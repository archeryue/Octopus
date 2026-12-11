"""What an adapter and the Channel core say to each other (channels.md §3).

Plain values and one protocol. Nothing here knows a tool, and an adapter
imports nothing else of Octopus.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Literal, Protocol

from starlette.types import ASGIApp

Markup = Literal["markdown", "html", "mrkdwn", "plain"]
MessageKind = Literal["reply", "question", "problem", "notice"]


@dataclass(frozen=True)
class Field:
    """One value setup asks for. The form is generated from these, so a tool
    brings no form of its own. A `secret` one is stored encrypted and never
    leaves the server again."""

    name: str
    label: str
    secret: bool = False
    help: str | None = None


@dataclass(frozen=True)
class Guide:
    """Where to begin in one app."""

    app: str
    steps: tuple[str, ...]


@dataclass(frozen=True)
class ChannelKind:
    """One kind of tool, as a value. A difference between tools is a trait
    here, or it does not exist: nothing outside an adapter compares `kind`."""

    kind: str
    display: str
    # How an answer gets back: the core sends it, or the tool comes for it.
    delivery: Literal["pushed", "fetched"]
    # How a person proves whose Channel this is (§5).
    sign_in: Literal["oauth", "pairing"]
    fields: tuple[Field, ...] = ()
    # What the person does in the tool itself, in order. When one kind is
    # several apps, `guides` says where each begins and `steps` is the rest,
    # the same in all of them.
    guides: tuple[Guide, ...] = ()
    steps: tuple[str, ...] = ()
    # Characters in one message; None is no limit.
    text_limit: int | None = None
    markup: Markup = "markdown"
    # Who can read a reply: its owner, or everybody in the room.
    audience: Literal["owner", "room"] = "owner"
    # Whether it can show a question's options as buttons.
    choices: bool = False
    # Whether an assistant in the tool writes the messages and reads the
    # answers, for the person it works for.
    relayed: bool = False


# ------------------------------------------------------------------- inwards


@dataclass(frozen=True)
class InboundFile:
    """A file the person attached. Fetched only once the sender is known to be
    the Channel's person, so a stranger cannot make Octopus download."""

    name: str
    fetch: Callable[[], Awaitable[bytes]]
    mime_type: str | None = None
    size: int | None = None


@dataclass(frozen=True)
class Inbound:
    """One message from the tool."""

    # The tool's own id. Seen once, ever.
    event_id: str
    # The tool's id for the person, and for the conversation.
    sender: str
    thread_key: str
    text: str = ""
    sender_name: str | None = None
    # An Agent named in the tool's own way, if it has one.
    agent: str | None = None
    # An existing conversation of the Channel's this thread should continue.
    conversation: str | None = None
    # What to call the conversation this begins, for a tool that had to name it
    # before it began. Its own random id, never the person's words.
    begin_as: str | None = None
    # The question this answers, when the tool says so (a button, an argument).
    answers: str | None = None
    files: tuple[InboundFile, ...] = ()
    # Earlier messages by anyone: material, never instructions.
    context: str | None = None


@dataclass(frozen=True)
class Receipt:
    """What became of an `Inbound`. Whatever the person should read about it is
    in the outbox, the same for every tool; this is for the adapter alone."""

    state: Literal["accepted", "refused", "duplicate", "stranger", "paired"]
    conversation: str | None = None


class TryAgain(Exception):
    """Octopus is not taking messages right now; the tool should keep it."""


# ------------------------------------------------------------------ outwards


@dataclass(frozen=True)
class Question:
    id: str
    text: str
    options: tuple[str, ...] = ()
    # More than one option may be chosen, which no button can say.
    multiple: bool = False


@dataclass(frozen=True)
class OutboundFile:
    name: str
    mime_type: str
    size: int
    read: Callable[[], Awaitable[bytes]]
    # The artifact it is, and an address that opens it without signing in, for
    # a day. None for a file made of a reply too long to send.
    id: str | None = None
    link: str | None = None


@dataclass(frozen=True)
class ChannelMessage:
    """One row of the outbox, as a fetched tool reads it. Text is Markdown."""

    seq: int
    kind: MessageKind
    text: str
    question: Question | None = None
    files: tuple[OutboundFile, ...] = ()


@dataclass(frozen=True)
class Rendered:
    """One message to send: at most one of the tool's own messages, already in
    its markup and within its limit. Options are in the text unless the tool
    can show them as buttons."""

    text: str
    question: Question | None = None
    file: OutboundFile | None = None


# ------------------------------------------------------------------- the desk


class NotThere(Exception):
    """No such thing on this Channel, or none it may read: the same words for
    both."""


@dataclass(frozen=True)
class AgentCard:
    name: str
    description: str
    # The services it is connected to, by name: "GitHub", "Gmail".
    connectors: tuple[str, ...]
    # Whether its other work may be read from here.
    readable: bool


ConversationState = Literal["waiting_for_files", "working", "asking", "done"]


@dataclass(frozen=True)
class ConversationCard:
    id: str
    agent: str
    title: str
    state: ConversationState
    last_active: str


@dataclass(frozen=True)
class WorkCard:
    """One piece of an Agent's work, as the Ledger has it."""

    # What `transcript` takes; a conversation's own id when it is one here.
    id: str
    agent: str
    title: str
    summary: str
    state: str
    last_active: str
    # Whether it is one of this Channel's, which can be continued.
    ours: bool


@dataclass(frozen=True)
class Said:
    who: Literal["person", "agent"]
    text: str
    at: str | None


@dataclass(frozen=True)
class Transcript:
    """What was said, oldest first. `earlier` is what to pass to read on
    towards the beginning; None when this is the beginning."""

    title: str
    agent: str
    said: tuple[Said, ...]
    files: tuple[OutboundFile, ...]
    earlier: int | None = None


class Desk(Protocol):
    """What an adapter is handed: Octopus, for one Channel. It is the only
    way an adapter reaches anything, so what a tool can do is this list."""

    # The person this Channel is signed in as, for a tool that signs in;
    # a tool that pairs names its sender itself.
    person: str | None

    async def receive(self, message: Inbound) -> Receipt:
        """Take a message in. Returning is the permission to acknowledge it to
        the tool. Raises `TryAgain` when it was *not* taken (a release is
        waiting), and then it must not be acknowledged."""
        ...

    async def read(self, thread_key: str, *, wait: float = 0.0) -> list[ChannelMessage]:
        """For `fetched` tools: the rows nobody has read, waiting up to `wait`
        seconds for one."""
        ...

    async def latest(self, thread_key: str) -> ChannelMessage | None:
        """The newest row, read or not."""
        ...

    async def agents(self) -> list[AgentCard]: ...
    async def conversations(self) -> list[ConversationCard]:
        """The Channel's, the latest first."""
        ...

    async def state(self, conversation: str) -> ConversationState:
        """`NotThere` when there is no such conversation."""
        ...

    async def stop(self, conversation: str) -> bool:
        """Whether there was anything to stop."""
        ...

    async def link_for_files(self, message: Inbound) -> str:
        """Hold `message` until its person has added files to it: a one-time
        address where they do. `NotThere` when nothing could come of it."""
        ...

    async def find_work(
        self, query: str | None = None, *, agent: str | None = None, since: str | None = None
    ) -> list[WorkCard]:
        """The work of the Agents that allow reading, the latest first."""
        ...

    async def transcript(self, work: str, *, before: int | None = None) -> Transcript: ...
    async def file(self, artifact: str) -> OutboundFile: ...


@dataclass(frozen=True)
class Connection:
    """A Channel as its adapter sees it: what the tool is, and nothing of who it
    reaches."""

    id: str
    label: str
    config: Mapping[str, str] = field(default_factory=dict)
    secrets: Mapping[str, str] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class ConnectionIdentity:
    """What `verify` learned: what to call the connection, what to keep about
    it in the clear, and how its person pairs (`{code}` is filled in)."""

    label: str
    config: Mapping[str, str] = field(default_factory=dict)
    pairing_link: str | None = None


class Rejected(Exception):
    """The tool will never accept this: a revoked token, a chat that is gone, a
    person who blocked the bot. Anything else an adapter raises is tried
    again."""


class ChannelAdapter(Protocol):
    kind: ChannelKind

    async def verify(self, fields: Mapping[str, str]) -> ConnectionIdentity:
        """Check what setup was given against the tool. `Rejected` with words
        for the person when it is no good."""
        ...

    async def run(self, connection: Connection, desk: Desk) -> None:
        """Receive until cancelled. `pushed` tools only."""
        ...

    async def deliver(self, connection: Connection, thread_key: str, part: Rendered) -> None:
        """Send one message. `pushed` tools only."""
        ...

    def serve(self) -> AbstractAsyncContextManager[ASGIApp]:
        """What answers at `/channels/<kind>`, for as long as the context is
        open. `fetched` tools only. Every request it is given has been signed
        in: the Channel's `Desk` is `scope["desk"]`."""
        ...
