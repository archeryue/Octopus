from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..auto_answer import AUTO_ANSWER_TEXT
from ..database import Database
from ..harness import (
    HarnessCredential,
    HarnessEvent,
    HarnessRun,
    get_harness,
)
from ..models import (
    MessageContent,
    MessageRole,
    SessionStatus,
)
from ..oauth_errors import RefreshErrorCode
from ..scoping import UNSCOPED
from ..turn_watch import TurnWatch

logger = logging.getLogger(__name__)

# What a turn cut off by a restart ends with — the same shape as the
# "(interrupted by user)" row an interrupt writes.
INTERRUPTED_BY_RESTART = "(interrupted: Octopus restarted during this turn)"
# The row an interrupt writes, and the one a turn the CLI dropped mid-way and
# Octopus resumed writes. Neither is a failure of the work; the Ledger counts
# errors without them (ledger-and-agentboard.md §3.1).
INTERRUPTED_BY_USER = "(interrupted by user)"
AUTO_RESUMED = "(auto-resumed after CLI exited mid-turn)"
# Every error-row text that marks an event rather than a failure.
NOT_A_FAILURE = frozenset({INTERRUPTED_BY_USER, AUTO_RESUMED, INTERRUPTED_BY_RESTART})

# How often streamed token deltas are flushed to the client as one WS frame
# (inline-steering.md §4 S1). 50ms is ~20 updates/second: below the rate at
# which a reader perceives stepping, and ~10x fewer frames and renders than
# forwarding every token individually.
_DELTA_FLUSH_SECONDS = 0.05

# How many sub-agent cards a session keeps live state for. They're UI state
# (the transcript holds the durable record), so this only stops a session that
# fans out all day from growing a map forever.
_MAX_SUBAGENTS_PER_SESSION = 64

# Holding a finished CLI process makes the next turn ~1.5s faster and keeps its
# prompt cache warm, but costs ~255MB of RSS for as long as it's held
# (inline-steering.md §7). Two bounds keep that honest: a process is dropped
# after this long without a turn, and only this many are held at once (the
# least-recently-used goes first). A dropped process is never a broken
# session — the next turn spawns and `--resume`s, which is what every turn did
# before reuse existed.
_HELD_PROCESS_IDLE_SECONDS = 600.0
_MAX_HELD_PROCESSES = 4
_REAPER_INTERVAL_SECONDS = 30.0
# How long to wait for one held process to die before giving up on it. Longer
# than `HarnessRun.stop()` needs to get from closing stdin (2 s) through SIGTERM
# (2 s) to SIGKILL: at 2 s the wait ran out just before the first signal, and a
# CLI that ignores a closed stdin was left running.
_HELD_STOP_TIMEOUT = 5.0
# How many un-written steers a single turn will hold. It's a person typing;
# beyond this the message queues for the next turn instead of being refused.
_MAX_PENDING_STEERS = 8


class SessionBusy(Exception):
    """A change that cannot be made while a session is working — moving it to
    another engine with a turn running or queued (harness-errors.md §4.3).
    Routes answer 409."""


class ForkError(Exception):
    """A fork request was rejected for a reason the route maps to a status
    code (session-rewind.md §5.1). `reason` is a stable machine token;
    `status_code` is the HTTP status the route should return."""

    def __init__(self, message: str, *, reason: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.reason = reason
        self.status_code = status_code


def _session_fork_kwargs(row: dict[str, Any]) -> dict[str, Any]:
    """Extract the six persisted fork columns from a `load_sessions` row dict
    into Session(**…) kwargs. Centralised so every Session-from-row site stays
    in lock-step (session-rewind.md §4)."""
    return {
        "forked_from_session_id": row.get("forked_from_session_id"),
        "fork_after_seq": row.get("fork_after_seq"),
        "fork_needs_replay": bool(row.get("fork_needs_replay")),
        "fork_metadata": row.get("fork_metadata"),
        "fork_revert_record": row.get("fork_revert_record"),
        "fork_status": row.get("fork_status"),
    }


def session_from_row(row: dict[str, Any]) -> Session:
    """The live `Session` for a `load_sessions` row.

    One function for every place a session comes back from the database — the
    boot load and `/unarchive` — because two hand-written copies drift: the
    unarchive copy had lost `user_id`, `model` and `app_id`, so a restored
    conversation belonged to nobody and vanished from its own account
    (multi-tenancy.md §5)."""
    return Session(
        id=row["id"],
        name=row["name"],
        working_dir=row["working_dir"],
        created_at=row["created_at"],
        claude_session_id=row["claude_session_id"],
        credential_id=row.get("credential_id"),
        agent_id=row.get("agent_id"),
        origin=row.get("origin") or "user",
        backend=row.get("backend") or "claude-code",
        model=row.get("model") or None,
        user_id=row.get("user_id") or None,
        parent_session_id=row.get("parent_session_id"),
        delegation_request=row.get("delegation_request"),
        app_id=row.get("app_id"),
        engine_moved_from=row.get("engine_moved_from") or None,
        **_session_fork_kwargs(row),
    )


def fork_info_fields(
    *,
    backend: str,
    forked_from_session_id: str | None,
    fork_after_seq: int | None,
    fork_metadata: str | None,
    fork_revert_record: str | None,
) -> dict[str, Any]:
    """The fork-related fields exposed on `SessionInfo`
    (session-rewind.md §4). `can_fork` comes from the harness profile;
    `fork_prefilled_prompt` is read out of the ephemeral `fork_metadata` blob
    (while non-null); `fork_revert_record` is the durable revert outcome.
    fork_status / fork_needs_replay / the raw blob stay server-internal."""
    try:
        can_fork = get_harness(backend).profile.can_fork
    except Exception:
        can_fork = False
    prefilled: str | None = None
    full_copy = False
    if fork_metadata:
        try:
            meta = json.loads(fork_metadata)
            prefilled = meta.get("prefilled_prompt")
            full_copy = bool(meta.get("full_copy"))
        except (json.JSONDecodeError, AttributeError):
            prefilled = None
    revert: dict[str, Any] | None = None
    if fork_revert_record:
        try:
            revert = json.loads(fork_revert_record)
        except json.JSONDecodeError:
            revert = None
    return {
        "can_fork": can_fork,
        "forked_from_session_id": forked_from_session_id,
        "fork_after_seq": fork_after_seq,
        "fork_prefilled_prompt": prefilled,
        "fork_revert_record": revert,
        # A /fork copy-dir duplicate vs a /rewind branch — the UI renders the
        # fork banner / sidebar badge differently (session-fork.md).
        "fork_is_full_copy": full_copy,
    }


@dataclass
class QueuedPrompt:
    """A user turn waiting to run.

    Carries both the raw prompt text and any attachments the user
    uploaded with it — we resolve attachments → absolute paths only at
    spawn time (not at enqueue time) so the agent sees the same prompt
    shape regardless of whether the turn ran immediately or after a
    queue drain.
    """

    prompt: str
    attachment_ids: list[str]
    # Admitted over the turn caps: an injection whose turn unblocks one that
    # already holds a slot (a child agent waiting on this session's answer).
    # Waiting for a slot would wait on the turn that waits for it.
    unblocks: bool = False
    # The browser's own id for a message its person typed
    # (interaction-review.md §1.1): echoed on `queued`, `steered` and
    # `user_message`, so the message it drew at once becomes this one.
    client_id: str | None = None
    # The schedule whose fire this turn is (agent-notify.md §3), so `octox
    # notify` inside it obeys that schedule's switch. None for every other
    # turn, the conversation's own.
    schedule_id: str | None = None


@dataclass
class PendingApproval:
    """Held for legacy WS approve_tool/deny_tool messages.

    The CLI-direct backend handles tool permissions itself via the control
    protocol, so we don't populate this from the new code path — it's
    retained only so existing WS clients don't get errors on the old
    message types.
    """

    tool_name: str
    tool_input: dict[str, Any]
    tool_use_id: str
    future: asyncio.Future


# Why a question was withdrawn, as the waiter (and the model, through it) reads.
WITHDRAWN_TURN_ENDED = "the turn that asked for it ended before it was answered"
WITHDRAWN_INTERRUPTED = "the turn was interrupted"
WITHDRAWN_SESSION_CLOSED = "the session was closed"


@dataclass
class PendingQuestion:
    """Mirror of an AskUserQuestion the backend is currently asking us.

    The backend owns the actual control-protocol future; this is just the
    info we surface to the UI so reload-on-reconnect can re-render the form.
    """

    question_id: str
    questions: list[dict[str, Any]]
    # An agent's question through `octox ask` (octo-cli.md §8.3): the call
    # returned at once and the turn ended, so the answer reaches the model as
    # a new turn. False for a question something is still waiting on inside
    # its own call (a connector action's confirmation long-polls it).
    answer_as_turn: bool = False
    # When nobody having answered, Octopus answers for them (ISO, UTC); None
    # when auto-answering is off. The form says it, so it is no surprise.
    expires_at: str | None = None


@dataclass(frozen=True)
class QuestionOutcome:
    """How a question was answered, beside the text the model reads.

    The text cannot tell a click on "Confirm" from someone typing the word,
    nor the user from the auto-answer, nor a person from a parent agent
    answering its delegate's question. A host-side confirmation has to
    (endlexapi-connector.md §5), so the answer is recorded structurally too.
    """

    # Per question: the option labels selected, or None when it was answered
    # with free text (or not at all).
    selected: tuple[tuple[str, ...] | None, ...]
    # The session-level timeout answered, not anybody.
    auto: bool
    # A person's bearer submitted it — the browser, by REST or the socket. An
    # agent (an MCP scope bearer, or a parent answering its delegate) is not.
    by_person: bool


@dataclass
class Session:
    id: str
    name: str
    working_dir: str
    status: SessionStatus = SessionStatus.idle
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    claude_session_id: str | None = None
    credential_id: str | None = None
    # Owning agent (agent-refactor.md). agent_id is required for any session
    # created post-refactor; left optional on the dataclass so legacy
    # in-memory construction paths don't break mid-migration.
    agent_id: str | None = None
    # Who created this session: 'user' | 'schedule' | 'delegation' | 'fork' |
    # 'application' | 'app' | 'channel'. Scheduler fires auto-archive on idle
    # (§5.6); user sessions persist. 'delegation' sessions auto-archive on idle too — they're a
    # transient child spawned by an agent-to-agent delegation (`octox agents ask`)
    # (agent-collaboration.md §5.2).
    origin: str = "user"
    # Which AI backend drives this session ('claude-code' | 'codex').
    backend: str = "claude-code"
    # Per-session model (`/model`). None = inherit the agent's, whose None
    # means the backend's own default. Same shape as `backend` above.
    model: str | None = None
    # Who owns this conversation (multi-tenancy.md §5). Denormalised from the
    # agent on purpose: `agent_id` is nullable, and the WebSocket fan-out has
    # to route by owner on every frame.
    user_id: str | None = None
    # Agent-to-agent: parent session that spawned this delegation, or None
    # for every non-delegation session. Used by the delegation listener to
    # route replies/questions/errors back to the parent and by guards to
    # walk the caller chain (cycle + depth). (agent-collaboration.md §4.1)
    parent_session_id: str | None = None
    # The original delegation prompt, kept verbatim for UI display on
    # delegation sessions. NULL elsewhere.
    delegation_request: str | None = None
    # The application that owns this session — its build session, or a
    # conversation the running app is holding with an agent (origin='app').
    # NULL on every ordinary session. (app-agent-access.md §3)
    app_id: str | None = None
    # Live sub-agent runs, keyed by the tool call that spawned them
    # (native-subagents.md §4). Broadcast-only state: the durable record is
    # the Task / collab tool call already in the transcript, so this exists
    # to keep a card alive across a browser reload, not across a restart.
    _subagents: dict[str, Any] = field(default_factory=dict, repr=False)
    # Session tree-rewind / fork (session-rewind.md §4). All NULL/False
    # on non-fork sessions. fork_metadata / fork_revert_record hold raw JSON
    # strings (parsed lazily); fork_status drives crash recovery.
    forked_from_session_id: str | None = None
    fork_after_seq: int | None = None
    fork_needs_replay: bool = False
    fork_metadata: str | None = None
    fork_revert_record: str | None = None
    fork_status: str | None = None
    # The engine this conversation was moved off (harness-errors.md §4.3):
    # the new engine holds none of it, so its next turn is handed the recent
    # history. Cleared by that turn's result.
    engine_moved_from: str | None = None
    _message_count: int = field(default=0, repr=False)
    # Set True for the lifetime of a fork-create saga against this session as
    # the PARENT (session-rewind.md §5.4). start_message() refuses while
    # set; cleared in fork_session's finally. A real mutex even though
    # start_message sets _active_task without holding _lock.
    _forking: bool = field(default=False, repr=False)
    _active_task: asyncio.Task | None = field(default=None, repr=False)
    # When `_active_task` was started (time.monotonic()), for "running for"
    # in the deploy pipeline's activity report.
    _turn_started_monotonic: float | None = field(default=None, repr=False)
    # True while `send_message` runs a turn for this session. Most turns also
    # have `_active_task`, but a schedule's fire into a fresh session drives
    # `send_message` directly, and the activity report must see it too.
    _turn_running: bool = field(default=False, repr=False)
    # The schedule whose fire the running turn is, while it runs
    # (agent-notify.md §3); None between turns and for every other turn.
    _turn_schedule_id: str | None = field(default=None, repr=False)
    # Per-prompt task that interrupt() targets; the outer _active_task is
    # the orchestrator loop and survives interrupts so it can drain the queue.
    _inner_task: asyncio.Task | None = field(default=None, repr=False)
    _backend: HarnessRun | None = field(default=None, repr=False)
    # When the held CLI process last finished a turn — the reaper's clock
    # (inline-steering.md §7). None whenever no process is being held.
    _held_run_at: float | None = field(default=None, repr=False)
    # When the held process was spawned (wall clock) — the age its MCP scope
    # bearers have, since they are minted at spawn (multi-tenancy-gaps.md H5).
    _backend_spawned_at: float | None = field(default=None, repr=False)
    # This turn's skills (skills.md §5): the Agent's skills directory and its
    # listing, laid out once per turn before the process is chosen, so the
    # reuse check and the spawn agree on them.
    _skills: tuple[str | None, list[dict[str, str]]] = field(default=(None, []), repr=False)
    _pending_approvals: dict[str, PendingApproval] = field(default_factory=dict, repr=False)
    _pending_questions: dict[str, PendingQuestion] = field(default_factory=dict, repr=False)
    # question_id -> background timer that auto-answers if the user
    # never replies (see SessionManager._schedule_question_timeout).
    _question_timers: dict[str, asyncio.Task] = field(default_factory=dict, repr=False)
    # Delivery of an answer to a caller waiting inside its own call (a
    # connector action's Confirm): it long-polls the answer endpoint, which
    # awaits the Event below. The UI submit sets
    # `_pending_question_answers[q_id]` and signals the Event; the long-poll
    # unblocks and the call carries on. An agent's own `octox ask` waits on
    # neither: its answer starts the next turn (`PendingQuestion.answer_as_turn`).
    _pending_question_events: dict[str, asyncio.Event] = field(default_factory=dict, repr=False)
    _pending_question_answers: dict[str, str] = field(default_factory=dict, repr=False)
    # question_id -> why it was withdrawn: no longer answerable, because what
    # it would have unblocked is gone (the turn that asked ended, an
    # interrupt, the session archived). Its Event is set so a waiter returns
    # at once, and kept here so a poll arriving after it learns why
    # (`SessionManager.wait_for_question_answer`).
    _withdrawn_questions: dict[str, str] = field(default_factory=dict, repr=False)
    # question_id -> how it was answered (QuestionOutcome), for host-side
    # confirmations. Cleared with the answers.
    _question_outcomes: dict[str, QuestionOutcome] = field(default_factory=dict, repr=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _pending_queue: list[QueuedPrompt] = field(default_factory=list, repr=False)
    # Set by `archive_when_idle`, asked each time the queue runs dry: whether
    # the session can be put away now. Somebody typing here clears it.
    _archive_check: Callable[[], Awaitable[bool]] | None = field(default=None, repr=False)
    # Steers: messages typed while THIS turn is running, to be handed to the
    # CLI mid-turn rather than queued behind the turn (inline-steering.md §8).
    # The turn's writer task drains this; `_steer_ready` is how it learns
    # there's something to write without waiting for the next event — during a
    # long tool call no events arrive at all, and a slow tool is exactly when
    # someone reaches for the keyboard.
    _steer_queue: list[QueuedPrompt] = field(default_factory=list, repr=False)
    _steer_ready: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    # Set while a turn can still accept a steer: from the moment the stream
    # starts until `result` is seen. Checked under `_steer_lock` so accepting a
    # steer and closing the window can't interleave.
    _steer_open: bool = field(default=False, repr=False)
    _steer_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


class SessionManagerBase:
    """Shared state and the broadcast bus every other slice stands on.

    Holds the session map, the subscriber list, the injected collaborators and
    the tuning constants. A mixin inherits this rather than declaring the
    attributes it borrows, so the type checker knows what it may touch — the
    lesson from the database split, where a method-only partition silently
    dropped the class constants and `Database` ended up with no `initialize`.
    """

    # ---------------------------------------------------------------- contracts
    #
    # What one slice calls on another. Declared here rather than left implicit
    # because the split makes the dependency real: `turns` in particular reaches
    # into credentials, processes, events, outcomes and questions, which is the
    # honest shape of driving a turn and worth being able to see in one place.
    #
    # Every one is overridden by the mixin that owns it — the mixins precede
    # this class in the MRO — so these bodies never run. They exist so the type
    # checker can verify the calls, which is the check that caught the database
    # split dropping its class constants.

    async def _blit_attachments_to_descendant_forks(
        self, session_id: str, user_id: str | None
    ) -> None:
        raise NotImplementedError  # provided by a mixin

    async def drain_turns(self, timeout: float = 5.0) -> int:
        raise NotImplementedError  # provided by a mixin

    def _cancel_all_question_timers(self, session: Session) -> None:
        raise NotImplementedError  # provided by a mixin

    async def _clear_fork_first_turn_state(self, session: Session) -> None:
        raise NotImplementedError  # provided by a mixin

    async def _enforce_held_cap(self, *, keep_session_id: str | None = None) -> int:
        raise NotImplementedError  # provided by a mixin

    async def release_held_process(self, session_id: str) -> bool:
        raise NotImplementedError  # provided by a mixin

    @staticmethod
    def _event_to_message_content(event: HarnessEvent) -> MessageContent | None:
        raise NotImplementedError  # provided by a mixin

    @staticmethod
    def _event_to_ws_message(session_id: str, event: HarnessEvent) -> dict[str, Any] | None:
        raise NotImplementedError  # provided by a mixin

    def _flush_text_deltas(
        self, session_id: str, buf: list[str]
    ) -> dict[str, Any] | None:
        raise NotImplementedError  # provided by a mixin

    def _forget_backend(self, session: Session) -> None:
        raise NotImplementedError  # provided by a mixin

    async def _load_agent(self, session: Session) -> dict[str, Any] | None:
        raise NotImplementedError  # provided by a mixin

    def _make_run(
        self,
        session: Session,
        agent: dict[str, Any] | None = None,
        connectors: list[tuple[Any, Any]] | None = None,
    ) -> HarnessRun:
        raise NotImplementedError  # provided by a mixin

    async def _mark_needs_reconnect(
        self, credential_id: str, code: RefreshErrorCode
    ) -> None:
        raise NotImplementedError  # provided by a mixin

    async def _persist_message(
        self,
        session: Session,
        msg: MessageContent,
        *,
        git_head: str | None = None,
        git_status_clean: bool | None = None,
    ) -> int | None:
        raise NotImplementedError  # provided by a mixin

    @staticmethod
    def _record_subagent(session: Session, update: Any) -> None:
        raise NotImplementedError  # provided by a mixin

    async def _recover_incomplete_forks(self) -> None:
        raise NotImplementedError  # provided by a mixin

    @staticmethod
    def effective_credential_id(
        session: Session, agent: dict[str, Any] | None
    ) -> str | None:
        raise NotImplementedError  # provided by a mixin

    async def resolve_session_credential(
        self,
        session: Session,
        agent: dict[str, Any] | None,
        harness,
        *,
        context: str | None = None,
        require_auth: bool = True,
    ) -> HarnessCredential | None:
        raise NotImplementedError  # provided by a mixin

    def _reusable_run(
        self,
        session: Session,
        working_dir: str,
        credential: Any,
        agent: dict[str, Any] | None,
        connectors: list[tuple[Any, Any]] | None,
    ) -> HarnessRun | None:
        raise NotImplementedError  # provided by a mixin

    async def interrupt(self, session_id: str) -> bool:
        raise NotImplementedError  # provided by a mixin

    async def _safe_backend_interrupt(self, backend: HarnessRun) -> None:
        raise NotImplementedError  # provided by a mixin

    def _schedule_question_timeout(self, session: Session, question_id: str) -> None:
        raise NotImplementedError  # provided by a mixin

    async def _withdraw_questions(
        self, session: Session, reason: str, *, blocking_only: bool = False
    ) -> int:
        raise NotImplementedError  # provided by a mixin

    async def start_message(
        self,
        session_id: str,
        prompt: str,
        attachment_ids: list[str] | None = None,
        *,
        steerable: bool = False,
        interactive: bool = False,
        unblocks: bool = False,
        schedule_id: str | None = None,
    ) -> None:
        raise NotImplementedError  # provided by a mixin

    def _start_turn_watchdog(
        self, backend: HarnessRun, state: dict[str, Any]
    ) -> asyncio.Task | None:
        raise NotImplementedError  # provided by a mixin

    async def _surface_auth_expiry(
        self, session: Session, *, cred_id: str | None, backend: str, words: str
    ) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    async def tell_expiring_sign_ins(self, now: datetime | None = None) -> int:
        raise NotImplementedError  # provided by a mixin

    async def _surface_unusable_credential(
        self, session: Session, *, cred_id: str | None, backend: str, problem: str
    ) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    async def resolve_session_credential_or_problem(
        self, session: Session, agent: dict[str, Any] | None, harness: Any, *,
        context: str | None = None, require_auth: bool = True,
    ) -> tuple[HarnessCredential | None, str | None]:
        raise NotImplementedError  # provided by a mixin

    async def _surface_turn_failed(
        self, session: Session, *, backend: str, words: str, code: str
    ) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    async def _credential_worked(self, cred_id: str, owner: str | None) -> None:
        raise NotImplementedError  # provided by a mixin

    async def _surface_stale_session(
        self, session: Session, *, backend: str, replayed: int = 0, omitted: int = 0
    ) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    async def _surface_transient_exhausted(
        self, session: Session, *, backend: str, attempts: int, words: str
    ) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    async def _surface_transient_retry(
        self, session: Session, *, attempt: int, max_attempts: int, delay: float
    ) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    async def _surface_turn_timeout(
        self, session: Session, *, reason: str, limit: int, backend: str
    ) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    async def auto_archive_scheduled_session(self, session_id: str) -> bool:
        raise NotImplementedError  # provided by a mixin

    async def archive_when_idle(
        self, session_id: str, still: Callable[[], Awaitable[bool]]
    ) -> None:
        raise NotImplementedError  # provided by a mixin

    async def resolve_credential_by_id(
        self,
        cred_id: str | None,
        *,
        owner: str | None,
        style: str = "env_secret",
        backend: str | None = None,
        context: str = "",
        require_auth: bool = True,
    ) -> HarnessCredential | None:
        raise NotImplementedError  # provided by a mixin

    _DURABLE_FORK_META_KEYS = ("full_copy", "duplicated_from")
    _AUTO_ARCHIVE_ORIGINS = ("schedule",)
    _AUTO_ARCHIVE_ELIGIBLE = ("schedule", "delegation", "channel")
    _MAX_RECOVERY_ATTEMPTS = 1
    _MAX_TRANSIENT_RETRIES = 2
    _TRANSIENT_RETRY_BASE_DELAY = 1.0  # seconds; doubles each attempt
    _OAUTH_REFRESH_LEEWAY_SEC = 300
    # Sent when a question expires; in its own module so history can tell it apart.
    AUTO_ANSWER_TEXT = AUTO_ANSWER_TEXT

    def __init__(self) -> None:
        from .turn_gate import TurnGate

        self.sessions: dict[str, Session] = {}
        # Sessions on their way into the archive: out of `sessions`, and not
        # yet written down, or their CLI process not yet stopped. A read takes
        # one as archived already; `unarchive_session` waits for it to arrive.
        self._archiving: dict[str, asyncio.Event] = {}
        # Every turn takes a slot here before it runs (multi-tenancy-gaps.md
        # §7.5): the per-account cap and the global one.
        self.turn_gate = TurnGate()
        # key -> (callback, subscriber user_id or None for internal)
        self._broadcast_callbacks: dict[str, tuple[Callable, str | None]] = {}
        # When an answer somebody outside a session asked for is final
        # (channels.md §2): delegations, Applications.
        self.turn_watch = TurnWatch()
        self.on_broadcast("turn_watch", self.turn_watch.on_broadcast)
        self.db: Database | None = None
        # Background task that drops idle held CLI processes.
        self._reaper_task: asyncio.Task[None] | None = None
        # Wired in by main.py once the manager is constructed. Kept as
        # an opaque object — we only call `.fire(event)` on it — so the
        # session manager doesn't take a hard dependency on the
        # notifiers package's import surface.
        self._notifier_manager: Any = None
        # Question notifications in flight, held so they are not collected.
        self._notify_tasks: set[asyncio.Task[None]] = set()
        # One OAuth refresh per credential at a time (durable-sign-ins.md §3).
        self._refresh_locks: dict[str, asyncio.Lock] = {}
        # Likewise wired in by main.py — the ScheduleRunner. Used to
        # re-register jobs when archiving a session repoints the schedules
        # anchored to it. Opaque: we only call `.reschedule(row)`.
        self._schedule_runner: Any = None

    def set_notifier_manager(self, mgr: Any) -> None:
        self._notifier_manager = mgr

    def set_schedule_runner(self, runner: Any) -> None:
        self._schedule_runner = runner

    async def initialize(self, db: Database) -> None:
        self.db = db
        # The skills library a turn lays an Agent's skills out from (skills.md
        # §5): this manager's own, on its own database, so a turn never reaches
        # through a module global to a connection someone else opened.
        from ..skills import SkillManager

        self.skill_library = SkillManager(db)
        # Skills from the build where they were an account library become each
        # its Agent's (skills.md §4). Stamped only when it completes, so one
        # that fails — a runtime not up yet — is tried again at the next start.
        try:
            moved = await self.skill_library.migrate_per_agent()
            if any(moved.values()):
                logger.info("skills: moved to their Agents: %s", moved)
        except Exception:
            logger.exception("skills: moving the library's skills to their Agents failed; will retry")
        # And what each Agent's engine already gave it from its own place
        # becomes the Agent's own, so nothing it used before is lost. Once.
        try:
            adopted = await self.skill_library.adopt_engine_skills()
            if any(adopted.values()):
                logger.info("skills: brought in from the engines' own places: %s", adopted)
        except Exception:
            logger.exception("skills: bringing in the engines' own skills failed; will retry")
        # Turns in flight unwind before this connection does (see
        # `drain_turns`). Registered here rather than in the lifespan so a test
        # that builds its own manager gets it too — which is where the hang it
        # prevents actually showed up.
        db.add_close_hook(self.drain_turns)
        rows = await db.load_sessions(user_id=UNSCOPED)  # unscoped: boot: every account's live sessions into memory
        for row in rows:
            session = session_from_row(row)
            session._message_count = await db.count_messages(session.id)
            self.sessions[session.id] = session
        logger.info("Loaded %d sessions from database", len(rows))
        # Close out turns a restart cut off (deploy-pipeline.md §7.4).
        await self._close_interrupted_turns()
        # Sweep forks left mid-saga by a crash (session-rewind.md §5.6.7).
        await self._recover_incomplete_forks()
        # Sweep delegation children orphaned by a restart (agent-collaboration.md §5.2).
        await self._recover_orphaned_delegations()

    def on_broadcast(
        self, key: str, callback: Callable, user_id: str | None = None
    ) -> None:
        """Subscribe to the bus.

        `user_id=None` means *internal*: the delegation manager, the
        application manager and the notifier all need every frame, because
        their job is to react to other people's sessions on the server's
        behalf. A browser connection passes its account and sees only that
        account's frames (multi-tenancy.md §7).
        """
        self._broadcast_callbacks[key] = (callback, user_id)

    def remove_broadcast(self, key: str) -> None:
        self._broadcast_callbacks.pop(key, None)

    def _audience(self, message: dict, user_id: str | None) -> str | None:
        """Whose frame this is, or None when no owner can be named.

        Told explicitly when the caller knows (an agent row carries its owner),
        otherwise derived from the session the frame is about. A frame with
        neither has no owner, and `_broadcast` treats that as "nobody's", not
        "everybody's".
        """
        if user_id is not None:
            return user_id
        sid = message.get("session_id")
        if isinstance(sid, str):
            session = self.sessions.get(sid)
            if session is not None:
                return session.user_id
        return None

    async def _broadcast(self, message: dict, *, user_id: str | None = None) -> None:
        """Deliver to the subscribers entitled to see it.

        Before accounts this was a fan-out to every callback, which with
        accounts would stream one person's assistant text into another
        person's browser — the quietest possible way to get multi-tenancy
        wrong, since nothing errors and both tabs look plausible.

        It fails closed (multi-tenancy-gaps.md §7.5). An account's browser gets
        a frame only when the frame's owner *is* that account; a frame whose
        owner cannot be named reaches the subscribers with no account — the
        internal ones, and before accounts every browser, which subscribes as
        None. That used to be the other way round, so every sender that forgot
        an owner (S2, S8) and every session that lost one leaked to everyone.
        """
        audience = self._audience(message, user_id)
        subscribers = list(self._broadcast_callbacks.values())
        if audience is None and any(sub is not None for _, sub in subscribers):
            # Accounts are signed in and this frame reaches none of them. Right
            # for an install frame; for anything else a sender forgot its
            # owner, and the feature it drives has quietly stopped working.
            logger.warning(
                "Broadcast %r names no owner; no account's browser receives it",
                message.get("type"),
            )
        for cb, subscriber in subscribers:
            if subscriber is not None and subscriber != audience:
                continue
            try:
                await cb(message)
            except asyncio.CancelledError:
                # A subscriber's own CancelledError (a closed Database raises
                # one, by design) is not this task being cancelled. Letting it
                # through ended the *turn* that was broadcasting — silently,
                # since the turn reads a CancelledError as an interrupt. Only a
                # real cancellation of this task propagates.
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise
                logger.error(
                    "Broadcast callback for %r raised CancelledError; skipped",
                    message.get("type"),
                )
            except Exception:
                logger.exception("Broadcast callback error")

    async def broadcast_to_everyone(self, message: dict) -> None:
        """Deliver to every subscriber, whichever account it belongs to.

        The one deliberate exception to `_broadcast`'s owner routing, for
        frames about the install rather than anybody's data — today only
        `server_state` (deploy-pipeline.md §7.2/§7.3: "Octopus is updating"),
        which every signed-in person needs to see. Nothing that names a
        session, an agent or any content may go through here.
        """
        for cb, _subscriber in list(self._broadcast_callbacks.values()):
            try:
                await cb(message)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise
                logger.error("Broadcast callback for %r raised CancelledError; skipped",
                             message.get("type"))
            except Exception:
                logger.exception("Broadcast callback error")

    def list_sessions(self, user_id: str | None) -> list[Session]:
        """Every live session, or only one account's (multi-tenancy.md §5).

        `user_id=None` means "no scoping asked for", which is what the
        background paths want — the scheduler firing everyone's jobs, the
        delegation manager walking a chain, the recovery sweeps at boot. A
        *request* must always pass one, and `deps.Ctx` is what makes that the
        path of least resistance rather than a thing to remember.
        """
        rows = list(self.sessions.values())
        if user_id is None:
            return rows
        return [s for s in rows if s.user_id == user_id]

    async def session_belongs_to(
        self, session_id: str, user_id: str | None
    ) -> bool:
        """Does this account own the session — live or archived?

        For the routes that deliberately serve an archived session: an
        attachment's thumbnail has to keep rendering after the conversation is
        put away, so they cannot resolve ownership through the in-memory map
        alone. `user_id=None` is the pre-accounts install, where nobody owns
        anything and everybody who got past `verify_token` is the operator.
        """
        if user_id is None:
            return True
        if self.get_session(session_id, user_id) is not None:
            return True
        if self.db is None:
            return False
        rows = await self.db.load_sessions(include_archived=True, user_id=user_id)
        return any(row["id"] == session_id for row in rows)

    async def session_tenant(self, session_id: str, user_id: str | None) -> str | None:
        """Whose runtime holds a session's files — its owner's. The caller's
        account when it has one (the routes have already checked the session
        is theirs), else the row's, else the pre-accounts install's (None)."""
        if user_id is not None:
            return user_id
        live = self.sessions.get(session_id)
        if live is not None:
            return live.user_id
        if self.db is None:
            return None
        return await self.db.session_owner(session_id)

    def adopt_orphan_sessions(self, user_id: str) -> int:
        """Give every live session with no owner to `user_id`.

        The database half of the upgrade (`db.adopt_orphan_rows`) does not
        reach the `Session` objects already in memory, and this manager is a
        long-lived process: until it was restarted, the account that had just
        claimed the install saw none of its own sessions (they no longer match
        the filter) and their frames still went out to everyone (`_audience`
        reads the same field). Called by `bootstrap_first_account`, so the two
        halves happen together.
        """
        adopted = 0
        for session in self.sessions.values():
            if session.user_id is None:
                session.user_id = user_id
                adopted += 1
        return adopted

    def get_session(
        self, session_id: str, user_id: str | None
    ) -> Session | None:
        """One session, or None — including when it exists but belongs to
        someone else, which a caller must not be able to tell apart from
        "no such session"."""
        session = self.sessions.get(session_id)
        if session is None:
            return None
        if user_id is not None and session.user_id != user_id:
            return None
        return session

    async def _close_interrupted_turns(self) -> int:
        """Give every turn the last process left unfinished an ending.

        A drain lets a release wait for turns, but a crash, a watchdog restart
        or an abandoned drain still stops a process mid-turn. Its session then
        ends on a user message or a tool call with nothing after it, forever —
        the conversation simply stops, with no word on why. This writes the same
        kind of row an interrupt does, so the chat says what happened and the
        next message starts cleanly.

        A fork's copied prefix can end anywhere; a fork that has not run a turn
        of its own yet is not unfinished, so it is left alone.
        """
        assert self.db is not None
        closed = 0
        for session_id, last_seq in await self.db.load_unfinished_turns():
            session = self.sessions.get(session_id)
            if session is None:
                continue  # archived: nobody is looking at it
            if session.fork_after_seq is not None and last_seq <= session.fork_after_seq:
                continue
            marker = MessageContent(
                role=MessageRole.system, type="error", content=INTERRUPTED_BY_RESTART
            )
            await self._persist_message(session, marker)
            closed += 1
        if closed:
            await self.db.flush()
            logger.info("closed %d turn(s) a restart interrupted", closed)
        return closed

    async def _recover_orphaned_delegations(self) -> None:
        """Archive delegation children left live by a restart
        (agent-collaboration.md §5.2).

        Delegation run records live ONLY in `DelegationManager._records`
        (in-memory; never persisted — "the delegation id IS the child
        session id, no parallel id space"). A restart wipes that registry,
        and the child's subprocess is dead, so the chain can never finish:
        no `result`/`error` will ever arrive to drive `_inject_terminal`,
        and therefore nothing will ever auto-archive the child. Loaded back
        by `initialize` as a live `origin == "delegation"` session, it would
        otherwise sit forever in the sidebar's "+N delegations hidden"
        count with no path to cleanup.

        Any delegation-origin session that reaches this boot un-archived is
        by definition abandoned (a healthy one archives itself the moment
        its terminal turn is delivered, before the process ever exits). So
        sweep them all into the archive — they stay browsable via the
        account-menu manage page, exactly like a normal terminal delegation.
        Idempotent: a clean boot finds none. Pure session lifecycle — no
        backend specifics, so no harness involvement."""
        orphans = [
            sid for sid, s in self.sessions.items() if s.origin == "delegation"
        ]
        archived = 0
        for sid in orphans:
            try:
                if await self.auto_archive_scheduled_session(sid):
                    archived += 1
            except Exception:
                logger.exception(
                    "delegation recovery: failed to archive orphan %s", sid
                )
        if archived:
            logger.info(
                "delegation recovery: archived %d orphaned delegation session(s)",
                archived,
            )

    # Who an asked question reaches on the person's devices: not an Agent's
    # delegate's (its question goes to the Agent that asked it), not a
    # Channel's (it is answered in the outside app), not a running app's (the
    # app holds that conversation and asks its own way).
    _NOT_THE_PERSONS = frozenset({"delegation", "channel", "app"})

    def _notify_question(
        self, session: Session, question_id: str, questions: list[dict[str, Any]]
    ) -> None:
        """Tell the person's devices that an Agent is asking them
        (browser-notifications.md). In the background: a push service's
        answer is no part of asking, and the turn must not wait on it."""
        if self._notifier_manager is None or session.origin in self._NOT_THE_PERSONS:
            return
        task = asyncio.create_task(self._send_question_notification(session, question_id, questions))
        self._notify_tasks.add(task)
        task.add_done_callback(self._notify_tasks.discard)

    async def _send_question_notification(
        self, session: Session, question_id: str, questions: list[dict[str, Any]]
    ) -> None:
        try:
            from ..notifiers import NotifierEvent

            agent = (
                await self.db.get_agent(session.agent_id, session.user_id)
                if self.db and session.agent_id
                else None
            )
            who = (agent or {}).get("name") or "Your Agent"
            first = str((questions[0] if questions else {}).get("question") or "").strip()
            more = len(questions) - 1
            body = first or "It is waiting for your answer."
            if more > 0:
                body += f" (+{more} more)"
            await self._notifier_manager.fire(
                NotifierEvent(
                    type="question_pending",
                    title=f"{who} is asking you",
                    message=body,
                    session_id=session.id,
                    session_name=session.name,
                    extra={"question_id": question_id},
                ),
                session.user_id,
            )
        except Exception:
            logger.exception("question notification failed for session %s", session.id)

    async def _fire_session_idle_notification(self, session: Session) -> None:
        """Notify async targets that this session just went fully idle.

        Best-effort: any failure inside a notifier is logged by the
        manager. Skipped if no manager is wired (tests, etc.).
        """
        if self._notifier_manager is None:
            return
        try:
            from ..notifiers import NotifierEvent

            await self._notifier_manager.fire(
                NotifierEvent(
                    type="session_idle",
                    title=session.name or "Session idle",
                    message=(
                        f"Session '{session.name}' finished its work and is idle."
                    ),
                    session_id=session.id,
                    session_name=session.name,
                ),
                session.user_id,
            )
        except Exception:
            logger.exception(
                "notifier_manager.fire raised for session %s", session.id
            )




def _guess_mime(filename: str) -> str:
    """Lightweight MIME guess for replayed attachments.

    Mirrors the upload-time logic in `server.attachments._detect_mime`,
    but we don't have the client's declared MIME at replay so we always
    derive from the filename extension.
    """
    import mimetypes

    guess, _ = mimetypes.guess_type(filename)
    return guess or "application/octet-stream"


def _split_tool_list(raw: str | None) -> list[str] | None:
    """Parse an agent's newline-separated tool/MCP name list.

    Empty / whitespace-only → None (meaning "no restriction" for allow,
    "nothing extra" for deny). Order preserved, blanks dropped.
    """
    if not raw:
        return None
    items = [line.strip() for line in raw.splitlines() if line.strip()]
    return items or None


def _augment_prompt_with_attachments(prompt: str, paths: list[str]) -> str:
    """Prepend an `<attachments>` block listing absolute paths.

    The agent (Claude Code, Codex, anything with a Read tool) sees the
    paths in its input and can open them on demand. Format kept terse
    and obvious — one path per line so the model doesn't have to parse
    anything clever.
    """
    if not paths:
        return prompt
    lines = ["<attachments>"]
    lines.extend(f"- {p}" for p in paths)
    lines.append("</attachments>")
    lines.append("")
    lines.append(prompt)
    return "\n".join(lines)


# Singleton
