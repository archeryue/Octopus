"""The shapes `/api/v1` answers with (octo-cli.md §2.4, §7.1).

Stable field names a model can lean on, and smaller than the SPA's: a list
row carries what an agent decides with, and `show` carries the rest. Where the
SPA's model already is the right shape (`ScheduleInfo`, `AgentRead`) it is
reused rather than restated.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class ServerRelease(BaseModel):
    release: str
    sha: str


class PersonRoute(BaseModel):
    method: str
    path: str
    does: str
    #: The JSON body's top-level fields, so a route can be found by what it sets.
    body: list[str] = []


class PersonOnlyRoute(BaseModel):
    method: str
    path: str
    why: str


class PersonRoutes(BaseModel):
    """What an Agent acting for its person may call (`octox api routes`)."""

    routes: list[PersonRoute]
    person_only: list[PersonOnlyRoute]
    note: str


class WhoAmI(BaseModel):
    kind: str
    user_id: str | None = None
    username: str | None = None
    is_admin: bool = False
    session_id: str | None = None
    agent_id: str | None = None
    scopes: list[str]
    server: ServerRelease


class AgentSummary(BaseModel):
    id: str
    name: str
    description: str = ""
    backend: str
    model: str | None = None
    capabilities: list[str] = []
    is_system: bool = False
    archived: bool = False
    pinned: bool = True
    active_session_count: int = 0
    created_at: str
    updated_at: str


class SessionSummary(BaseModel):
    id: str
    name: str
    agent_id: str | None = None
    status: str
    origin: str = "user"
    backend: str
    model: str | None = None
    created_at: str
    message_count: int = 0
    archived: bool = False
    parent_session_id: str | None = None
    app_id: str | None = None


class SessionShow(SessionSummary):
    working_dir: str
    # What started a delegation child, verbatim.
    delegation_request: str | None = None
    forked_from_session_id: str | None = None
    # Messages typed while a turn ran, waiting their turn; questions the agent
    # asked that nobody has answered yet.
    queued_messages: int = 0
    pending_questions: int = 0


class MessageItem(BaseModel):
    seq: int
    role: str
    # text | tool_use | tool_result | error | result
    type: str
    created_at: str | None = None
    # The message's words: a string as stored, or the text of its blocks with
    # anything else (an image) named in brackets.
    text: str | None = None
    tool_name: str | None = None
    tool_use_id: str | None = None
    tool_input: Any = None
    is_error: bool | None = None
    attachments: list[str] = []
    # True when `text` or `tool_input` was cut; ask again with `full=true`.
    truncated: bool = False


class TranscriptPage(BaseModel):
    items: list[MessageItem]
    # Pass as `before` to read further back, or `after` to read on.
    oldest_seq: int | None = None
    newest_seq: int | None = None
    has_older: bool = False
    has_newer: bool = False


class ScheduleCreate(BaseModel):
    """A schedule, its recurrence stated outright — exactly one of `cron`
    (+`timezone`), `interval_seconds` or `run_at` (schedule-tool.md §3)."""

    prompt: str = Field(min_length=1)
    name: str | None = None
    # An id or an exact name. A session may name only its own agent, and
    # that is the default when it names none.
    agent: str | None = None
    cron: str | None = None
    interval_seconds: int | None = None
    run_at: str | None = None
    timezone: str | None = None
    # Fires append into this session (one of the agent's live sessions)
    # instead of a fresh session each time.
    session: str | None = None
    # Whether the fires land in the calling session itself: the conversation
    # the schedule was set up in. Unset means yes for a session caller naming
    # no `session` (schedule-tool.md §5), and no for anyone else; false gives
    # each fire a fresh session.
    in_session: bool | None = None
    # Whether a fire may tell the person on their devices (`octox notify`,
    # agent-notify.md §2): for a reminder, or a watch whose point is to say
    # when something happens. Off leaves every result to be read.
    notify: bool = False


class BgTaskSummary(BaseModel):
    id: str
    session_id: str
    command: str
    description: str | None = None
    status: str
    exit_code: int | None = None
    started_at: str | None = None
    completed_at: str | None = None


class BgTaskShow(BgTaskSummary):
    working_dir: str | None = None
    stdout: str = ""
    stderr: str = ""
    # True when the task's own capture was cut, or this answer cut it further.
    truncated: bool = False


class BgStart(BaseModel):
    command: str = Field(min_length=1)
    description: str | None = None
    # The session whose task this is; its result arrives there as a turn. A
    # session may start tasks only in itself, and that is the default.
    session: str | None = None


class BgCancel(BaseModel):
    task_id: str
    cancelled: bool


class ServerState(BaseModel):
    release: str
    sha: str
    started_at: str
    uptime_seconds: int
    passive: bool
    draining: bool
    draining_since: str | None = None
    accounts: bool


class EventItem(BaseModel):
    id: int
    ts: float
    kind: str
    session_id: str | None = None
    agent_id: str | None = None
    backend: str | None = None
    duration_ms: float | None = None
    ok: bool | None = None
    error_code: str | None = None
    detail: Any = None


class SampleItem(BaseModel):
    id: int
    ts: float
    metric: str
    value: float
    labels: Any = None


class LogItem(BaseModel):
    seq: int
    ts: float
    level: str
    logger: str
    message: str


class LogPage(BaseModel):
    items: list[LogItem]
    # More records matched than `limit`; these are the newest of them.
    more: bool = False
    # The ring starts empty when the process does: nothing before this is here.
    server_started_at: str


class LedgerItem(BaseModel):
    """One session's work (ledger-and-agentboard.md §3.1), as a list row."""

    session_id: str
    agent_id: str | None = None
    agent_name: str | None = None
    agent_avatar: str | None = None
    origin: str = "user"
    parent_session_id: str | None = None
    title: str = ""
    # working | needs_you | idle | archived
    state: str
    summary: str = ""
    last_prompt: str = ""
    files_count: int = 0
    turns: int = 0
    errors: int = 0
    bg_running: int = 0
    created_at: str
    last_activity_at: str
    archived_at: str | None = None
    updated_at: str


class LedgerItemShow(LedgerItem):
    # The paths the session's file-editing tools wrote, newest last (≤ 50).
    files_touched: list[str] = []


class LedgerPage(BaseModel):
    items: list[LedgerItem]
    next_cursor: str | None = None
    # Pass back as `changed_since` to hear only what changed after this page
    # was read. A few seconds before the read, so a write committing while the
    # page was read is not missed; a row can therefore come back twice, and a
    # poller keeps the newer copy by `session_id`.
    as_of: str


class LedgerEvent(BaseModel):
    id: int
    session_id: str
    at: str
    # turn_started | turn_ended | turn_failed | turn_interrupted | question |
    # bg_started | bg_completed | delegated | archived | unarchived | renamed |
    # backfilled
    kind: str
    text: str = ""
    ref: str | None = None


# ------------------------------------------------- what `octox` replaced MCP with
# (octo-cli.md §8). A write that sets turn machinery going answers with a
# `note`: the one sentence of what happens next that the MCP tool's text used
# to carry, so a model reading `octox`'s JSON knows to end its turn.


class Delegation(BaseModel):
    delegation_id: str
    # The same id: a delegation runs in a child session of its own.
    sub_session_id: str
    parent_session_id: str
    target_agent_id: str
    target_agent_name: str
    request: str
    state: str
    created_at: str
    finished_at: str | None = None
    error: str | None = None


class DelegationStarted(Delegation):
    note: str


class DelegationStart(BaseModel):
    agent: str = Field(min_length=1, description="The agent to ask, by name")
    request: str = Field(min_length=1)
    files: list[str] | None = None
    session: str | None = Field(None, description="The asking session; a session's own by default")


class DelegationFollowUp(BaseModel):
    request: str = Field(min_length=1)


class DelegationCancel(BaseModel):
    reason: str | None = None


class DelegationAnswer(BaseModel):
    choice: str = Field(min_length=1)


class DelegationAnswered(BaseModel):
    delegation_id: str
    question_id: str
    choice: str
    ok: bool = True


class QuestionOption(BaseModel):
    label: str = Field(min_length=1, max_length=200)
    description: str = Field("", max_length=1000)


class QuestionItem(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    header: str | None = Field(None, max_length=40)
    multiSelect: bool = False  # noqa: N815 — the name the form and the stored question use
    # The form always adds an "Other" with free text, so two named options
    # are the fewest that make a choice.
    options: list[QuestionOption] = Field(min_length=2, max_length=4)


class QuestionAsk(BaseModel):
    questions: list[QuestionItem] = Field(min_length=1, max_length=4)
    session: str | None = Field(None, description="Whose person to ask; a session's own by default")


class QuestionAsked(BaseModel):
    question_id: str
    session_id: str
    note: str


class NotificationSend(BaseModel):
    """`octox notify "<title>" [--body] [--quiet]` — tell the person on their
    devices (agent-notify.md)."""

    title: str = Field(min_length=1, max_length=500)
    body: str | None = Field(default=None, max_length=4000)
    # Shown without a sound or a vibration, and not held on screen.
    quiet: bool = False
    session: str | None = None


class NotificationSent(BaseModel):
    # False when this turn may not tell the person; `note` says why, and
    # where the result should go instead.
    sent: bool
    notification_id: str | None = None
    session_id: str
    # How many of the person's devices it went to (0: recorded, nothing rang).
    devices: int = 0
    # The schedule whose fire this turn is, if any.
    schedule_id: str | None = None
    note: str


class ArtifactPublishV1(BaseModel):
    """`octox artifacts publish <path> [--title]` — a file in the session's
    working directory, for the person to look at."""

    path: str = Field(min_length=1)
    title: str | None = None
    #: The session that publishes; a session caller's own by default.
    session: str | None = None


class ArtifactPublishedV1(BaseModel):
    """The artifact, the link the conversation draws as a card (None when
    the account's Artifacts app is archived), and a sentence for the agent."""

    artifact: dict[str, Any]
    link: dict[str, Any] | None = None
    note: str


class AppOpen(BaseModel):
    """`octox apps open <app> [<target>] [--title]` — a link into one of the
    account's apps, drawn in the conversation as a card. The app is the
    path's; an empty body opens its front page."""

    target: str = ""
    title: str | None = None


class AppOpened(BaseModel):
    """The link Octopus validated — what the card draws, never what the model
    passed in — and a sentence for the agent."""

    link: dict[str, Any]
    note: str


class AppCall(BaseModel):
    """`octox apps call <app> <tool> --json '{…}'` — one of an app's tools,
    run on its backend for the calling session."""

    arguments: dict[str, Any] = Field(default_factory=dict)
    session: str | None = None


class UsageCounts(BaseModel):
    """Tokens and their list-price equivalent (usage.md §3, §5). `cost_usd`
    counts only priced records; `unpriced_records` says how many were not."""

    cost_usd: float = 0.0
    input_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    records: int = 0
    unpriced_records: int = 0


class UsageGroup(UsageCounts):
    """One engine, Agent or model. `key` is its id (`~outside` and
    `~unplaced` for work no Agent did, `~other` for the Agents a session may
    not read); `label` is what a person reads."""

    key: str
    label: str
    first_at: str | None = None
    last_at: str | None = None


class UsageBucket(UsageCounts):
    """One day or week, starting at `start` in the asked time zone, with its
    cost split by the groups (`by_group`: key → dollars)."""

    start: str
    by_group: dict[str, float] = Field(default_factory=dict)


class UsageSummary(BaseModel):
    """`GET /api/v1/usage/summary`."""

    start: str | None
    end: str
    tz: str
    per: str
    by: str
    first_at: str | None = None
    totals: UsageCounts
    groups: list[UsageGroup]
    buckets: list[UsageBucket]
    basis: str = (
        "An API list-price equivalent of the tokens each engine reported — "
        "not a bill. A subscription is priced by its plan."
    )


class UsageSession(UsageCounts):
    """One session's spend in the range."""

    session_id: str
    name: str | None = None
    agent_id: str | None = None
    agent_name: str | None = None
    backend: str
    first_at: str | None = None
    last_at: str | None = None
