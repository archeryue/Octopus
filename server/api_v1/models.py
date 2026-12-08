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
    mcp_servers: list[str] = []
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
    # A session caller's shorthand for `session` = itself: the fires land in
    # the conversation the schedule was set up in.
    in_session: bool = False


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
