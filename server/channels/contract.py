"""What an adapter and the Channel core say to each other (channels.md §3).

Plain values and one protocol. Nothing here knows a tool, and an adapter
imports nothing else of Octopus.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol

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
class ChannelKind:
    """One kind of tool, as a value. A difference between tools is a trait
    here, or it does not exist: nothing outside an adapter compares `kind`."""

    kind: str
    display: str
    # How an answer gets back: the core sends it, or the tool comes for it.
    delivery: Literal["pushed", "fetched"]
    # How a person proves whose connection this is (§5).
    sign_in: Literal["oauth", "pairing"]
    fields: tuple[Field, ...] = ()
    # Characters in one message; None is no limit.
    text_limit: int | None = None
    markup: Markup = "markdown"
    # Who can read a reply: its owner, or everybody in the room.
    audience: Literal["owner", "room"] = "owner"
    # Whether it can show a question's options as buttons.
    choices: bool = False


# ------------------------------------------------------------------- inwards


@dataclass(frozen=True)
class InboundFile:
    """A file the person attached. Fetched only once the sender is known to be
    the connection's person, so a stranger cannot make Octopus download."""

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


class Inbox(Protocol):
    async def receive(self, message: Inbound) -> Receipt:
        """Take a message in. Returning is the permission to acknowledge it to
        the tool. Raises `TryAgain` when it was *not* taken (a release is
        waiting), and then it must not be acknowledged."""
        ...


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


@dataclass(frozen=True)
class Connection:
    """One tool, attached to a Channel."""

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

    async def run(self, connection: Connection, inbox: Inbox) -> None:
        """Receive until cancelled. A `fetched` tool has nothing to run: its
        requests arrive over HTTP."""
        ...

    async def deliver(self, connection: Connection, thread_key: str, part: Rendered) -> None:
        """Send one message. `pushed` tools only."""
        ...
