from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SessionStatus(str, Enum):
    idle = "idle"
    running = "running"
    waiting_approval = "waiting_approval"


# What an agent may do through `octox` (server/capabilities.CAPABILITIES; a
# test keeps the two the same).
Capability = Literal[
    "bg", "schedule", "delegate", "ask", "artifacts", "apps", "skills", "create_agents", "create_apps",
    "act_for_you",
]


class BackendKind(str, Enum):
    claude_code = "claude-code"
    codex = "codex"
    antigravity = "antigravity"


class CreateSessionRequest(BaseModel):
    name: str | None = None
    working_dir: str | None = None
    credential_id: str | None = None
    # Owning agent. Required by the API (a session is a conversation with an
    # agent), but left optional on the wire for exactly one release: when
    # omitted the route falls back to the Default Agent. See
    # docs/plans/agent-refactor.md §5.4.
    agent_id: str | None = None
    # Which AI backend drives this session (codex-backend.md §4.1). None =
    # inherit the owning agent's default backend (resolved in the route).
    backend: BackendKind | None = None


class SessionUpdate(BaseModel):
    """Fields a live session can be repointed at after creation.

    `credential_id` is the one that matters: a session's engine credential was
    previously fixed at creation, so swapping a lapsed or deleted sign-in
    meant abandoning the conversation. Pass null to fall back to the agent's
    credential (or the CLI's own login)."""

    # `...` default distinguishes "not provided" from an explicit null, which
    # is how you clear the binding.
    credential_id: str | None = Field(default=None)
    name: str | None = None
    # What `/model` sets. Same shape: null falls back to the agent's model,
    # whose own null means the backend's default.
    model: str | None = Field(default=None)
    # Move the conversation to another engine, in place (harness-errors.md
    # §4.3). With `credential_id` in the same request, that sign-in, which must
    # be the new engine's; without, the agent's while it is on that engine,
    # else the person's first for it.
    backend: BackendKind | None = None


class ForkSessionRequest(BaseModel):
    """Body for `POST /api/sessions/{id}/fork` (session-rewind.md §5.1).
    Rewind to *before* the user message at `rewind_to_msg_seq` and re-spawn."""

    rewind_to_msg_seq: int
    revert_files: bool = False
    label: str | None = None


class DuplicateSessionRequest(BaseModel):
    """Body for `POST /api/sessions/{id}/duplicate` (session-fork.md).
    Fork the whole session onto an independent full copy of its working dir."""

    label: str | None = None


class ImportSessionRequest(BaseModel):
    name: str = "Imported Session"
    working_dir: str | None = None
    claude_session_id: str | None = None
    credential_id: str | None = None
    agent_id: str | None = None  # owner; Default Agent when omitted
    backend: BackendKind = BackendKind.claude_code
    messages: list[MessageContent] = []


class ForkRevertRecord(BaseModel):
    """Durable record of a fork's safe-revert outcome (session-rewind.md
    §5.6.5). Mirrors the `fork_revert_record` JSON column; surfaced on
    SessionInfo so the UI can render "files were restored / revert refused".
    """

    ran: bool = False
    files: list[str] = []
    stash_ref: str | None = None
    # completed | refused | failed | unknown_post_crash
    status: str
    refused_reason: str | None = None
    error: str | None = None


class SessionInfo(BaseModel):
    id: str
    name: str
    working_dir: str
    status: SessionStatus
    created_at: str
    message_count: int = 0
    claude_session_id: str | None = None
    credential_id: str | None = None
    # Owning agent + who created the session ('user' | 'schedule' |
    # 'delegation' | 'fork' | 'application' | 'app' | 'channel').
    agent_id: str | None = None
    origin: str = "user"
    # Which AI backend drives this session.
    backend: BackendKind = BackendKind.claude_code
    # Per-session model override (`/model`); null = the agent's model, whose own
    # null means the backend's default. Sent so the composer can say which is in
    # force without a second request.
    model: str | None = None
    # Agent-to-agent: set on delegation sessions to point at the parent
    # session that spawned them; NULL elsewhere. The verbatim original
    # delegation prompt is kept alongside for UI display.
    # (agent-collaboration.md §4.1)
    parent_session_id: str | None = None
    delegation_request: str | None = None
    # Set on an application's build session and on the conversations the
    # running app holds with an agent (origin='app'). The sidebar hides the
    # latter — an app that talks to an agent all day must not bury the
    # user's own sessions. (app-agent-access.md §3/§7)
    app_id: str | None = None
    # Whether a message typed while this session is running can be handed to
    # the turn in flight instead of queueing behind it (inline-steering.md §8).
    # A backend capability, like `can_fork` below: only a harness that takes
    # input on stdin can be steered. The composer reads it to say what the
    # send button will actually do — claiming "Queue message" when the message
    # will steer is worse than not saying anything.
    can_steer: bool = False
    # Session tree-rewind / fork (session-rewind.md §4). Exactly five
    # fork-related fields are exposed; fork_status, fork_needs_replay and the
    # raw fork_metadata blob are server-internal.
    #   - can_fork: backend capability flag (harness profile)
    #   - forked_from_session_id / fork_after_seq: tree linkage
    #   - fork_prefilled_prompt: rewound user message text (from
    #     fork_metadata.prefilled_prompt while non-null) — populates the
    #     fork's chat input on open
    #   - fork_revert_record: durable safe-revert outcome
    #   - fork_is_full_copy: True for a /fork copy-dir duplicate (carries the
    #     whole history onto an independent working-dir copy), False for a
    #     /rewind branch — the UI renders the banner/badge differently
    can_fork: bool = False
    forked_from_session_id: str | None = None
    fork_after_seq: int | None = None
    fork_prefilled_prompt: str | None = None
    fork_revert_record: ForkRevertRecord | None = None
    fork_is_full_copy: bool = False
    # Hidden from the default `GET /api/sessions` list; surfaced only
    # when the caller passes `?include_archived=true` (or for individual
    # GETs by id, which always work). The `/reset` command and the
    # sidebar's archive set this; `/unarchive` clears it.
    archived: bool = False


class MessageRole(str, Enum):
    user = "user"
    assistant = "assistant"
    system = "system"
    tool = "tool"


# How many of a session's most recent messages an open returns, and how many
# each page back adds (polish-2026-09.md §4 B2). The window keeps opening
# fast: with long tool output a message is often tens of kilobytes, and the
# chat list renders only what is on screen whatever the window. 100, not 200
# (chat-scroll.md §7). One constant for the live open, the archived open and
# the page route.
MESSAGE_WINDOW = 100


class AttachmentMetadata(BaseModel):
    """Metadata for a user-uploaded file attached to a message.

    Only what clients need to render the chip / fetch the file. The
    on-disk path lives in `server.attachments` and is derivable from
    `session_id + id` — we don't ship it to the client.
    """

    id: str
    filename: str
    size: int
    mime_type: str
    # An image's displayed size, read from its header at upload, so the chat
    # can reserve the thumbnail's box before it loads (chat-scroll.md §5.1).
    # None for non-images and for images whose header could not be read.
    width: int | None = None
    height: int | None = None


class MessageContent(BaseModel):
    role: MessageRole
    type: str  # "text", "tool_use", "tool_result", "error", "result"
    content: Any = None
    tool_name: str | None = None
    tool_input: dict[str, Any] | None = None
    tool_use_id: str | None = None
    is_error: bool | None = None
    session_id: str | None = None
    cost: float | None = None
    # User-uploaded attachments associated with this message (only ever
    # set on user-role messages today). Persisted as JSON in the DB and
    # round-trips back via load_messages.
    attachments: list[AttachmentMetadata] = []
    # Per-session monotonic sequence. Set when the message is loaded from
    # DB or persisted; clients use it to dedupe WebSocket events against
    # the snapshot returned by `GET /api/sessions/{id}` after a reconnect.
    seq: int | None = None
    # On a tool call that is an `octox` command, what it asked for —
    # `{noun, verb, args}` (octo-cli.md §8.4). Not stored: read off the call
    # by the harness (`harness/octo_call.py`) live and on every load, so the
    # cards are drawn from one reading of the command, old rows included.
    octo: dict[str, Any] | None = None
    # A question's answer Octopus gave because nobody answered in time
    # (interaction-review.md §1.3). Not stored: recognised on read.
    auto: bool | None = None
    # When the row was written, ISO-8601 UTC. The UI reveals it on hover, which
    # is what makes a long-running turn legible after the fact. None for
    # messages written before the column existed — there was nothing to backfill
    # it from, and a made-up time is worse than no time.
    created_at: str | None = None


class PendingQuestionInfo(BaseModel):
    question_id: str
    questions: list[dict[str, Any]]
    # When Octopus answers it for nobody (ISO, UTC); None when it never will.
    expires_at: str | None = None


class SubagentRun(BaseModel):
    """A sub-agent the model spawned inside a turn (native-subagents.md).

    Live UI state, not history: the durable record is the `Task` /
    `collab_tool_call` tool call already in `messages`. Carried on the
    snapshot so a browser reload mid-run doesn't blank the card.
    """

    task_id: str
    tool_use_id: str | None = None
    status: str = "running"
    name: str = ""
    description: str = ""
    prompt: str = ""
    summary: str = ""
    tokens: int | None = None
    tool_uses: int | None = None
    duration_ms: int | None = None
    # What it has been doing, newest last (native-subagents.md §5). Carried on
    # the snapshot so a reload mid-run restores the trail, not just the
    # current line.
    steps: list[str] = []


class MessagePage(BaseModel):
    """A page of older transcript, oldest-first (polish-2026-09.md §4 B2).

    `oldest_loaded_seq` is the lowest seq in this page and the cursor for the
    next one; `has_more_messages` says whether anything is left before it, so a
    client never has to guess from a short page.
    """

    messages: list[MessageContent] = []
    oldest_loaded_seq: int | None = None
    has_more_messages: bool = False


class SessionDetail(SessionInfo):
    messages: list[MessageContent] = []
    # The transcript is windowed to the most recent MESSAGE_WINDOW messages:
    # 46,000 rows live in this database and the largest single session holds
    # 4,873, which the client used to be handed in full on every open. These two
    # fields are how it asks for the rest (`GET …/messages?before_seq=`).
    oldest_loaded_seq: int | None = None
    has_more_messages: bool = False
    pending_queue: list[str] = []
    pending_questions: list[PendingQuestionInfo] = []
    # Sub-agents still on screen for this session (native-subagents.md §4).
    subagents: list[SubagentRun] = []
    # High-water mark of the messages above: the seq of the next message
    # the server will assign. Frontends use this to set their dedup
    # baseline so any subsequently-broadcast event with seq <=
    # next_message_seq-1 is treated as already applied.
    next_message_seq: int = 0


# WebSocket protocol messages (client -> server)

class WsSendMessage(BaseModel):
    type: str = "send_message"
    session_id: str
    content: str
    # IDs of attachments previously uploaded via
    # `POST /api/sessions/{id}/attachments`. The session manager resolves
    # them to absolute disk paths and prepends a `<attachments>` block to
    # the prompt so the agent can `Read` them.
    attachment_ids: list[str] = []


class WsToolDecision(BaseModel):
    type: str  # "approve_tool" or "deny_tool"
    session_id: str
    tool_use_id: str
    reason: str | None = None


# Schedules

class ScheduleInfo(BaseModel):
    # Recurrence is exactly one of `interval_seconds` (fire every N seconds) or
    # `cron` + `timezone` (5-field crontab in that tz). `recurrence_label` is
    # the human-readable description the UI shows.
    id: str
    agent_id: str
    name: str
    prompt: str
    interval_seconds: int | None = None
    cron: str | None = None
    timezone: str | None = None
    recurrence_label: str = ""
    enabled: bool
    created_at: str
    last_run_at: str | None = None
    # The session the `/schedule` command was created in. When set and still
    # live, each fire appends into that conversation; otherwise a fresh
    # schedule-origin session is materialized. Null for agent/API-created ones.
    origin_session_id: str | None = None
    # One-time schedule: fire once at this ISO datetime then auto-delete.
    # Null for recurring schedules (interval or cron).
    run_at: str | None = None
    # The session the most recent fire ran in, so "last run" in the UI opens
    # what actually happened. Null before the first fire, and on rows that
    # predate the column.
    last_run_session_id: str | None = None
    # When this schedule fires next, read from APScheduler's live trigger
    # state. Null when disabled (no job registered). The UI shows it in the
    # sidebar summary row and the Schedules page header.
    next_run_at: str | None = None
    # Whether a fire may tell the person on their devices (agent-notify.md
    # §2). The Agent decides in each run whether to; off, it never does.
    notify: bool = False
    # The last time a fire did (agent-notify.md §4), read from the record:
    # when, what it said, and the run it came from. Null when it never has.
    last_notified_at: str | None = None
    last_notified_title: str | None = None
    last_notified_session_id: str | None = None


class CreateScheduleRequest(BaseModel):
    name: str
    prompt: str
    interval_seconds: int = Field(ge=60)
    # Agent-scoped routes (`/api/agents/{id}/schedules`) take the agent from
    # the path; these are for the standalone `/api/schedules` route. Provide
    # exactly one — `agent_id` directly, or `session_id` (legacy compat,
    # resolved to the session's agent for one release).
    agent_id: str | None = None
    session_id: str | None = None


class ScheduleFromTextRequest(BaseModel):
    """Natural-language schedule: `text` is parsed (rigid fast-path, else AI)
    into a recurrence + prompt. `timezone` is the user's IANA tz (browser-
    detected) so "9am" means their local 9am; `now` lets tests pin the clock."""

    text: str = Field(min_length=1)
    timezone: str | None = None
    now: str | None = None
    # The session the command was typed in. Stored on the schedule so each fire
    # appends the run into that same conversation (rather than a throwaway one).
    session_id: str | None = None
    # Whether a fire may tell the person on their devices (agent-notify.md §2).
    notify: bool = False


class ShowMeResolveRequest(BaseModel):
    # The user's natural reference after `/showme`, e.g. "this file" or
    # "README.md". The backend asks the session's model to resolve it to a
    # concrete file path, then the client opens the viewer.
    text: str = Field(min_length=1)


class ShowMeResolveResponse(BaseModel):
    # Resolved path relative to the session working directory. When null,
    # `message` explains why the model couldn't resolve it cleanly.
    path: str | None = None
    message: str | None = None


class FileMeta(BaseModel):
    """What the viewer needs before it fetches a file's bytes — one shape for a
    working-directory file, an upload and an artifact
    (apps-in-the-conversation.md §3.2)."""

    # The path the viewer was asked for (working-dir relative for /showme),
    # or the display name for an upload.
    path: str
    name: str
    kind: Literal["markdown", "code", "text", "image", "pdf", "file"]
    mime_type: str
    size: int
    # False for a kind the viewer cannot draw, and for text too large to put
    # in the page: it is shown as a download card instead.
    renderable: bool
    # Whether the bytes URL shows the file when opened on its own (a raster
    # image or a PDF) rather than downloading it — what "open in a new tab"
    # needs to know, decided once, here (`file_kinds.disposition_for`).
    inline: bool


class UpdateScheduleRequest(BaseModel):
    """A change to an existing schedule. Recurrence fields are mutually
    exclusive — setting one clears the other two (a schedule has exactly one
    recurrence), and `timezone` alone re-reads the existing cron in the new
    zone."""

    name: str | None = None
    prompt: str | None = None
    interval_seconds: int | None = None
    cron: str | None = None
    run_at: str | None = None
    timezone: str | None = None
    enabled: bool | None = None
    # May a fire tell the person on their devices (agent-notify.md §2).
    notify: bool | None = None


# Agents — the durable definition of an assistant (agent-refactor.md §4).


class AgentRead(BaseModel):
    # use_enum_values keeps `backend` as the plain string ("claude-code")
    # both when built from a DB row and when serialized — matches the TEXT
    # column and avoids enum/value juggling at the storage layer.
    model_config = {"use_enum_values": True}

    id: str
    name: str
    description: str = ""
    avatar: str | None = None
    system_prompt: str = ""
    model: str | None = None
    credential_id: str | None = None
    # Default AI backend for this agent's new sessions (codex-backend.md §4.1).
    # Per-session overrides still win; this is the inherited default.
    backend: BackendKind = BackendKind.claude_code
    # What this agent may do through `octox` (server/capabilities.py).
    capabilities: list[Capability] = []
    # Newline-separated tool/MCP name lists. Empty `tool_allow` = allow all;
    # `tool_deny` wins on conflict.
    tool_allow: str = ""
    tool_deny: str = ""
    # Sub-agents this agent brings with it (native-subagents.md §6), rendered
    # as Claude Code's `--agents` JSON. Empty = the CLI's built-ins only.
    subagents: list[SubagentDefinition] = []
    is_system: bool = False
    archived: bool = False
    # A sidebar shortcut (sidebar-pins.md) and its place among the pinned.
    # Unpinned agents are just as live; the sidebar doesn't list them.
    pinned: bool = True
    pin_order: int | None = None
    # Who may read whose work (ledger-and-agentboard.md §5): this agent's
    # sessions may read other agents' work; other agents' sessions may read
    # this one's. Both on by default — one account, one picture.
    ledger_sees_others: bool = True
    ledger_shared: bool = True
    # Whether a tool connected through a Channel may read its past work
    # (channels.md §6).
    channels_may_read: bool = True
    created_at: str
    updated_at: str
    active_session_count: int = 0


class PinOrderRequest(BaseModel):
    """The sidebar order of the pinned agents or applications, top first.
    Pinned rows it doesn't name keep their order after the named ones."""

    ids: list[str]


class SubagentDefinition(BaseModel):
    """One sub-agent an Octopus agent can hand to the CLI.

    Mirrors Claude Code's `--agents` JSON: a name the model addresses, a
    description telling it when to reach for this one, the sub-agent's own
    system prompt, and optional tool/model narrowing.
    """

    name: str = Field(min_length=1, max_length=64)
    description: str = ""
    prompt: str = ""
    model: str | None = None
    # Empty = inherit the parent's tools.
    tools: list[str] = []


class AgentCreate(BaseModel):
    model_config = {"use_enum_values": True}

    name: str = Field(min_length=1)
    description: str = ""
    avatar: str | None = None
    system_prompt: str = ""
    model: str | None = None
    credential_id: str | None = None
    backend: BackendKind = BackendKind.claude_code
    # None = every capability, which is what a new agent gets unless the
    # caller names a narrower set.
    capabilities: list[Capability] | None = None
    tool_allow: str = ""
    tool_deny: str = ""
    subagents: list[SubagentDefinition] = []
    ledger_sees_others: bool = True
    ledger_shared: bool = True
    channels_may_read: bool = True


class AgentUpdate(BaseModel):
    # All optional; the route applies only the fields explicitly provided
    # (model_dump(exclude_unset=True)), so passing null clears a nullable
    # field while omitting it leaves the field untouched.
    model_config = {"use_enum_values": True}

    name: str | None = None
    description: str | None = None
    avatar: str | None = None
    system_prompt: str | None = None
    model: str | None = None
    credential_id: str | None = None
    backend: BackendKind | None = None
    capabilities: list[Capability] | None = None
    tool_allow: str | None = None
    tool_deny: str | None = None
    subagents: list[SubagentDefinition] | None = None
    ledger_sees_others: bool | None = None
    ledger_shared: bool | None = None
    channels_may_read: bool | None = None


class IdentityResponse(BaseModel):
    """Who the account row says you are — a label, deliberately not the token.

    `label` is the username now (multi-tenancy.md §3): the field that used to
    carry `OCTOPUS_USER_LABEL` carries the account's own name, so the sidebar
    needed a different value rather than a different shape.
    """

    label: str
    user_id: str | None = None
    is_admin: bool = False


class AuthStateResponse(BaseModel):
    """Which era this install is in, for the sign-in screen.

    Before the first account there is no username to ask for, and the way in
    is the install's own token; after it, there is (multi-tenancy.md §9). The
    screen has to know which question to ask, and this is the only thing it may
    learn without being signed in.
    """

    accounts_exist: bool


class BootstrapRequest(BaseModel):
    username: str
    password: str


class BootstrapResponse(BaseModel):
    token: str
    user_id: str
    username: str
    summary: dict[str, object] = {}


class LoginRequest(BaseModel):
    username: str
    password: str


class RegisterRequest(BaseModel):
    invite_code: str
    username: str
    password: str


class LoginResponse(BaseModel):
    """The bearer, and who it belongs to.

    The token is readable exactly once — here. The row keeps a digest, so this
    reply is the only opportunity to store it, which is why it comes back with
    the identity rather than needing a second call to find out who you are.
    """

    token: str
    user_id: str
    username: str
    is_admin: bool = False


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str


class InviteCreateRequest(BaseModel):
    max_uses: int = 1
    ttl_days: int | None = 14


class InviteInfo(BaseModel):
    code: str
    created_at: str
    expires_at: str | None = None
    max_uses: int
    used_count: int
    revoked_at: str | None = None


class WorkspaceInfo(BaseModel):
    """Where this account may put a session's working directory.

    `confined` is False for an install with no accounts, which has never
    restricted anything and must not start (multi-tenancy.md §6).
    """

    workspace: str
    extra_roots: list[str] = []
    confined: bool = True


class ExtraRootsRequest(BaseModel):
    """The whole list, not a delta.

    Replacing rather than appending because the list *is* the boundary: a
    caller that can only add can only ever widen it, and reading back what you
    just set is then the only way to know what it says.
    """

    extra_roots: list[str]


class UserDisabledRequest(BaseModel):
    """Disable or restore an account — a body, not a query string.

    A state change reads better as something you send than as something you
    append to a URL, and it keeps this route the same shape as every other
    write on the auth router.
    """

    disabled: bool


class UserInfo(BaseModel):
    id: str
    username: str
    is_admin: bool
    created_at: str
    disabled_at: str | None = None


class TokenRotateRequest(BaseModel):
    """Change the access token (token-rotation.md)."""

    new_token: str = Field(min_length=1)
    # True when the old token leaked: other signed-in clients are dropped to
    # the login screen instead of being handed the new one.
    revoke_other_clients: bool = False


class TokenRotateResponse(BaseModel):
    # Which env files were rewritten, and how many secrets were re-keyed per
    # table — the UI says this back so a rotation is never a silent success.
    env_files: list[str] = []
    reencrypted: dict[str, int] = {}


# Backend credentials


class AuthType(str, Enum):
    api_key = "api_key"
    oauth = "oauth"


class CredentialStatus(str, Enum):
    active = "active"
    needs_reconnect = "needs_reconnect"


class CredentialInfo(BaseModel):
    """Credential metadata returned to clients — never includes the secret.

    Refresh-state fields (Steal Plan B-4 / B-5) are populated for OAuth
    providers that issue short-lived access tokens. Claude Code's
    long-lived `sk-ant-` key leaves them null today; they're here so the
    UI can render "needs reconnect" once a refresh-token provider lands
    without another schema/contract pump.
    """

    id: str
    backend: BackendKind
    label: str
    auth_type: AuthType
    created_at: str
    status: CredentialStatus = CredentialStatus.active
    token_expires_at: str | None = None
    needs_reconnect: bool = False
    last_refresh_error_code: str | None = None
    # Used until it expires rather than refreshed (durable-sign-ins.md §2):
    # `token_expires_at` is when its person signs in again, told 14 days ahead.
    long_lived: bool = False


class CreateCredentialRequest(BaseModel):
    backend: BackendKind
    label: str
    auth_type: AuthType = AuthType.api_key
    secret: str = Field(min_length=1)


class UpdateCredentialRequest(BaseModel):
    label: str | None = None
    secret: str | None = Field(default=None, min_length=1)


# Connectors (connectors.md). An installation belongs to one account;
# enablement is agent-scoped (the agent_connectors join). Secrets are never
# returned.


class ConnectorCredentialField(BaseModel):
    """One value a `fields` connector asks for (endlexapi-connector.md §3)."""

    name: str
    label: str
    secret: bool = False  # stored encrypted, never sent back
    default: str | None = None
    url: bool = False  # https://, or http:// on a loopback host
    help: str | None = None


class ConnectorActionInfo(BaseModel):
    """A host-executed action of a connector kind (§2)."""

    name: str
    description: str
    confirm: bool = False  # runs only on a person's explicit yes


class ConnectorCatalogEntry(BaseModel):
    kind: str
    display_name: str
    category: str
    allows_multiple: bool
    # Connectable: an OAuth kind with its client configured (in-app or env),
    # or a `fields` kind, which needs nothing install-wide.
    available: bool
    scopes: list[str] = []  # OAuth scopes requested at sign-in
    setup_url: str | None = None  # provider's app-registration page
    setup_steps: list[str] = []  # in-app "how to register" guidance
    auth: Literal["oauth", "fields"] = "oauth"
    credential_fields: list[ConnectorCredentialField] = []
    actions: list[ConnectorActionInfo] = []


class ConnectorFieldsInstallRequest(BaseModel):
    """Install a `fields` connector: its values, checked before they are
    stored."""

    kind: str = Field(min_length=1)
    label: str | None = None
    fields: dict[str, str]


class ConnectorFieldsUpdateRequest(BaseModel):
    """Replace an installation's values. A field left empty keeps its stored
    value, which is how a secret is kept without being sent back."""

    fields: dict[str, str]


class ConnectorFieldsResponse(BaseModel):
    """An installation's non-secret values, to prefill the replace form."""

    fields: dict[str, str]


class ConnectorActionSpec(BaseModel):
    """An action as a caller needs it to call it: with its input schema."""

    name: str
    description: str
    input_schema: dict[str, Any]
    confirm: bool = False


class AppConnectorsResponse(BaseModel):
    """The installations an application may use (endlexapi-connector.md §6)."""

    installation_ids: list[str]


class SetAppConnectorsRequest(BaseModel):
    installation_ids: list[str]


class AppConnectorInfo(BaseModel):
    """One installation as an application sees it: what it is and what it can
    run. No credential, ever."""

    id: str
    kind: str
    label: str
    needs_reconnect: bool = False
    actions: list[ConnectorActionSpec] = []


class ConnectorActionRequest(BaseModel):
    args: dict[str, Any] = {}
    # The question id of a confirmation, for an agent's `confirm` action.
    confirmation: str | None = None


class ConnectorActionResponse(BaseModel):
    text: str


class ConnectorConfirmationRequest(BaseModel):
    args: dict[str, Any] = {}


class ConnectorConfirmationResponse(BaseModel):
    question_id: str


class McpConnectorAddRequest(BaseModel):
    """Add a custom Connector: an MCP server, by its address (plugins.md §2)."""

    url: str = Field(min_length=1, max_length=2000)
    label: str | None = Field(default=None, max_length=200)
    # Instead of its sign-in: what it takes as a bearer.
    key: str | None = Field(default=None, max_length=10_000)
    # Only for a service that will not take Octopus on its own word.
    client_id: str | None = Field(default=None, max_length=2000)
    client_secret: str | None = Field(default=None, max_length=10_000)


class McpConnectorSignInRequest(BaseModel):
    """Sign an existing one in again."""

    key: str | None = Field(default=None, max_length=10_000)
    client_id: str | None = Field(default=None, max_length=2000)
    client_secret: str | None = Field(default=None, max_length=10_000)


class McpToolInfo(BaseModel):
    name: str
    title: str | None = None
    description: str = ""
    reads: bool = False  # the server says it changes nothing
    on: bool = True


class McpConnectorTools(BaseModel):
    url: str
    tools: list[McpToolInfo]


class McpToolsOffRequest(BaseModel):
    off: list[str] = Field(max_length=512)


class ConnectorOAuthClientInfo(BaseModel):
    """Non-secret view of a kind's OAuth client config (for the setup dialog)."""

    kind: str
    configured: bool
    client_id: str | None = None
    source: str | None = None  # "db" | "env" | None
    redirect_uri: str


class SetConnectorOAuthClientRequest(BaseModel):
    client_id: str = Field(min_length=1)
    client_secret: str = Field(min_length=1)


class McpServerInfo(BaseModel):
    url: str
    auth: Literal["oauth", "key", "none"]
    tools: int  # that an Agent can use
    off: int  # that its person switched off


class ConnectorInstallationInfo(BaseModel):
    id: str
    kind: str
    label: str
    auth_type: AuthType = AuthType.oauth
    external_account_id: str | None = None
    scopes: list[str] = []
    needs_reconnect: bool = False
    token_expires_at: str | None = None
    last_refresh_error_code: str | None = None
    created_at: str
    # A custom Connector's server; null for a built-in kind.
    server: McpServerInfo | None = None


class McpConnectorAddResponse(BaseModel):
    """What came of giving an address. One of: it is connected; its person has
    to sign in at `authorize_url`; or it `needs` something typed first, and for
    a client made by hand, at `redirect_uri`."""

    installation: ConnectorInstallationInfo | None = None
    login_id: str | None = None
    authorize_url: str | None = None
    needs: Literal["client", "key"] | None = None
    redirect_uri: str | None = None


class ConnectorOAuthStartRequest(BaseModel):
    kind: str
    label: str | None = None


class ConnectorOAuthStartResponse(BaseModel):
    login_id: str
    authorize_url: str


class ConnectorOAuthStatusResponse(BaseModel):
    status: str  # ConnectorLoginState value
    installation_id: str | None = None
    message: str | None = None


class ConnectorOAuthCancelRequest(BaseModel):
    login_id: str


class UpdateConnectorRequest(BaseModel):
    label: str | None = None


class ConnectorDisconnectResponse(BaseModel):
    """Whether the provider withdrew the grant when it was disconnected (C6)."""

    revoked: bool | None


class ConnectorTokenResponse(BaseModel):
    """Internal — returned only to a connector MCP tool call, for its own
    installation."""

    access_token: str
    expires_at_epoch: float


class AgentConnectorsResponse(BaseModel):
    installation_ids: list[str]


class SetAgentConnectorsRequest(BaseModel):
    installation_ids: list[str]


class ToggleAgentConnectorRequest(BaseModel):
    enabled: bool


# Notifiers


# --------------------------------------------------------------- Channels
# (docs/plans/channels.md §10)


class ChannelField(BaseModel):
    """One value a tool's setup asks for."""

    name: str
    label: str
    secret: bool = False
    help: str | None = None


class ChannelGuide(BaseModel):
    """Where to begin in one of the apps a kind of tool covers."""

    app: str
    steps: list[str]


class ChannelKindInfo(BaseModel):
    """A kind of tool that can be connected, as the page draws it."""

    kind: str
    display: str
    # oauth: the app is given `address` and signs in from its own side.
    # pairing: setup takes `fields`, then the person sends a one-time code.
    sign_in: Literal["oauth", "pairing"]
    fields: list[ChannelField] = []
    guides: list[ChannelGuide] = []
    steps: list[str] = []
    address: str | None = None


class ChannelAgent(BaseModel):
    id: str
    name: str
    # What a connected app is told it is for. Empty when nobody has written it.
    description: str
    # Whether the Channel may read this agent's other work, which is set on the
    # agent's own page.
    may_read: bool


class ChannelInfo(BaseModel):
    """One outside app, and what it reaches."""

    id: str
    # What the person calls it: the app's own name until they change it.
    name: str
    agents: list[ChannelAgent]
    kind: str
    # What the app calls itself.
    app: str
    # unpaired: nobody has sent its code yet. signed_out: the app has to sign
    # in again.
    state: Literal["active", "unpaired", "signed_out", "error"]
    error: str | None = None
    # Messages from people it does not know, which got no answer.
    strangers: int = 0
    created_at: str
    last_message_at: str | None = None


class ChannelsResponse(BaseModel):
    channels: list[ChannelInfo]
    kinds: list[ChannelKindInfo]
    # An app that signs in would be listed, but signs in to an account and this
    # install has none yet: the page says so, and where to make one
    # (interaction-review.md §2.10).
    needs_account: bool = False


class ChannelWriteRequest(BaseModel):
    name: str
    agents: list[str]


class ChannelConnectRequest(BaseModel):
    kind: str
    agents: list[str]
    fields: dict[str, str] = {}


class ChannelPairing(BaseModel):
    channel_id: str
    code: str
    # Opens the tool with the code in place, where the tool can do that.
    link: str | None = None
    expires_at: str


class NotifierType(str, Enum):
    webhook = "webhook"
    # One browser on one device (browser-notifications.md): made by
    # `POST /api/notifiers/push`, never by the generic create.
    browser_push = "browser_push"


class PushKeyInfo(BaseModel):
    """What a browser subscribes with: the install's VAPID public key."""

    public_key: str


class PushSubscribeRequest(BaseModel):
    """A browser's `PushSubscription.toJSON()`, and what to call the device."""

    subscription: dict[str, Any]
    label: str = Field(default="This browser", min_length=1, max_length=80)


class PushUnsubscribeRequest(BaseModel):
    endpoint: str


class CliUpdateRequest(BaseModel):
    """The Harness page's Update (harness-errors.md §5.1): which of the admin's
    agents releases the new CLI."""

    agent_id: str


class CliUpdateStarted(BaseModel):
    #: The session releasing the update, to open.
    session: SessionInfo
    #: False when a session already releasing this version was opened instead.
    created: bool


class Preferences(BaseModel):
    """What the person has told Octopus about themselves (schedule-tool.md §10)."""

    timezone: str | None = None


class UpdatePreferencesRequest(BaseModel):
    """The browser's own IANA zone, e.g. `America/Los_Angeles`."""

    timezone: str


class NotifierInfo(BaseModel):
    """Notifier metadata returned to clients.

    `config` is type-specific (e.g. webhook: `{"url": "..."}`). Clients
    treat it as opaque except for the keys they know how to render.
    """

    id: str
    type: NotifierType
    label: str
    config: dict[str, Any] = {}
    enabled: bool = True
    created_at: str


class CreateNotifierRequest(BaseModel):
    type: NotifierType
    label: str = Field(min_length=1)
    config: dict[str, Any] = {}


class UpdateNotifierRequest(BaseModel):
    label: str | None = None
    config: dict[str, Any] | None = None
    enabled: bool | None = None


# Applications (docs/plans/applications.md §2/§5) — agent-built static web
# apps that Octopus serves under /apps/{id}/ and renders in the main pane.


class ApplicationStatus(str, Enum):
    building = "building"
    ready = "ready"
    failed = "failed"


class ApplicationBackend(BaseModel):
    """Runtime state of an application's own server process.

    A second axis alongside `status`, not folded into it: an app can be
    perfectly built with a crashed backend, or mid-rebuild while the old
    backend still serves (application-backends.md §9).
    """

    #: absent | installing | stopped | starting | running | failed
    state: str = "absent"
    port: int | None = None
    error: str | None = None
    uptime_s: float | None = None
    #: Last lines of install/start output — a dead backend with no log is the
    #: failure this feature exists to avoid.
    log_tail: list[str] = Field(default_factory=list)


class ApplicationRead(BaseModel):
    model_config = {"use_enum_values": True}

    id: str
    name: str
    description: str = ""
    icon: str | None = None
    # The app's own icon, discovered from its files after each build: either a
    # path relative to the app dir (served via `/apps/{id}/…`) or a `data:`
    # URI to use verbatim. **Server-owned** — absent from Create and Update, so
    # a rebuild can refresh it and a removed icon can clear it without ever
    # overwriting the emoji a user typed. The UI prefers `icon` when set.
    icon_src: str | None = None
    # Present for every application; `state: "absent"` when it ships no
    # executable start.sh.
    backend: ApplicationBackend = Field(default_factory=ApplicationBackend)
    # The agent that built it and the session its build turns run in. Both
    # nullable: an application outlives the agent and the conversation
    # (ON DELETE SET NULL), it just can't be rebuilt without a new one.
    agent_id: str | None = None
    session_id: str | None = None
    app_dir: str
    entrypoint: str = "index.html"
    status: ApplicationStatus = ApplicationStatus.building
    error: str | None = None
    # Archived applications keep their row and files but can't be opened;
    # the Applications page lists them with a Restore.
    archived: bool = False
    created_at: str
    updated_at: str
    last_built_at: str | None = None
    # The slug of an application that ships with Octopus
    # (apps-in-the-conversation.md §7): served from the install, changed by
    # upgrading Octopus, forked rather than iterated on. None for an app an
    # agent built.
    bundled: str | None = None
    # A sidebar shortcut (sidebar-pins.md) and its place among the pinned.
    # An unpinned application still serves; the sidebar doesn't list it.
    pinned: bool = True
    pin_order: int | None = None
    # Whether the app may tell its person on their devices (agent-notify.md
    # §8): the person's grant, off until they give it.
    allow_notifications: bool = False


class AppLinkTemplate(BaseModel):
    """One kind of page an application has, as its `octopus.json` declares it
    (apps-in-the-conversation.md §4.2): `target` with `{placeholders}`, and a
    sentence saying what fills them. Documentation the app owns, for the agent
    — not a router Octopus enforces."""

    target: str
    describe: str = ""


class AppToolView(BaseModel):
    """The page a tool comes with (plugins.md §3): a file of the app's own,
    an MCP App drawn under the call, and the sources it may reach (an MCP Apps
    `csp`: `connectDomains`, `resourceDomains`, …)."""

    page: str
    csp: dict[str, Any] | None = None


class AppToolSpec(BaseModel):
    """One tool an application declares in its `octopus.json`
    (app-tools-and-cards.md §3): the agent calls it by name, and the app's
    backend answers at `endpoint`, which is always under `api/`. A tool may
    also name a page (`view`), shown under the call (plugins.md §3)."""

    name: str
    description: str
    input_schema: dict[str, Any]
    endpoint: str
    view: AppToolView | None = None


class AppManifest(BaseModel):
    """An application's `octopus.json`, as read (§4.2). Every field has the
    answer an app with no manifest gets: no declared links, and a reload to
    move an open app to a new target."""

    links: list[AppLinkTemplate] = Field(default_factory=list)
    # How an app already open in the panel moves to a new target without a
    # reload: Octopus sets `location.hash`, or posts `octopus:v1:navigate`.
    # None = reload the frame at the new URL (always correct, merely slower).
    navigate: Literal["hash", "message"] | None = None
    # The tools its backend runs (app-tools-and-cards.md §3). Declared by any
    # app; offered only when the app has a backend to run them.
    tools: list[AppToolSpec] = Field(default_factory=list)


# ---------------------------------------------------------------- cards
#
# A card is data in a closed vocabulary that Octopus draws
# (app-tools-and-cards.md §6). Strict on purpose: a misspelt slot is an
# error the app is told about, not a card that silently draws less.


class _CardPart(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CardStatus(_CardPart):
    label: str = Field(min_length=1, max_length=40)
    tone: Literal["ok", "warn", "error", "busy"] = "ok"


class CardField(_CardPart):
    label: str = Field(min_length=1, max_length=60)
    value: str = Field(max_length=200)


class CardItem(_CardPart):
    title: str = Field(min_length=1, max_length=200)
    subtitle: str | None = Field(default=None, max_length=200)
    # What a click does, at most one of the two: `target` opens a page in the
    # app beside the chat; `send` sends its text as the user's next message,
    # exactly as a `send` action does (§6). Neither: the row is inert.
    target: str | None = Field(default=None, max_length=2048)
    send: str | None = Field(default=None, min_length=1, max_length=2000)

    @model_validator(mode="after")
    def _one_click(self) -> CardItem:
        if self.target is not None and self.send is not None:
            raise ValueError("an item has a target or a send, not both")
        return self


class CardProgress(_CardPart):
    # 0–1, or None while the end is unknown.
    value: float | None = Field(default=None, ge=0.0, le=1.0)
    label: str = Field(default="", max_length=120)


class CardAction(_CardPart):
    """A button. Exactly one of `open` (a page beside the chat), `full` (the
    same at full width) or `send` (the user's next message)."""

    label: str = Field(min_length=1, max_length=40)
    open: str | None = Field(default=None, max_length=2048)
    full: str | None = Field(default=None, max_length=2048)
    send: str | None = Field(default=None, min_length=1, max_length=2000)

    @model_validator(mode="after")
    def _exactly_one(self) -> CardAction:
        given = [k for k in ("open", "full", "send") if getattr(self, k) is not None]
        if len(given) != 1:
            raise ValueError("an action needs exactly one of open, full or send")
        return self


CARD_LAYOUT_LIMITS: dict[str, dict[str, int]] = {
    "summary": {"fields": 6, "items": 0},
    "list": {"fields": 0, "items": 5},
    "media": {"fields": 0, "items": 0},
    "progress": {"fields": 3, "items": 0},
}


class AppCard(_CardPart):
    """What an app says its card shows (§6). One `layout`, its slots, the
    header every layout has, and up to three actions."""

    layout: Literal["summary", "list", "media", "progress"]
    title: str = Field(min_length=1, max_length=120)
    subtitle: str | None = Field(default=None, max_length=200)
    status: CardStatus | None = None
    fields: list[CardField] = Field(default_factory=list)
    items: list[CardItem] = Field(default_factory=list)
    # media: an image among the app's own files, app-relative.
    image: str | None = Field(default=None, max_length=2048)
    caption: str | None = Field(default=None, max_length=200)
    progress: CardProgress | None = None
    actions: list[CardAction] = Field(default_factory=list, max_length=3)

    @model_validator(mode="after")
    def _slots_fit_layout(self) -> AppCard:
        limits = CARD_LAYOUT_LIMITS[self.layout]
        for slot in ("fields", "items"):
            n, cap = len(getattr(self, slot)), limits[slot]
            if n > cap:
                raise ValueError(
                    f"a {self.layout} card takes at most {cap} {slot}, not {n}"
                    if cap else f"a {self.layout} card has no {slot}"
                )
        if self.layout == "media" and not self.image:
            raise ValueError("a media card needs an image")
        if self.layout != "media" and (self.image or self.caption):
            raise ValueError(f"a {self.layout} card has no image or caption")
        if self.layout == "progress" and self.progress is None:
            raise ValueError("a progress card needs progress")
        if self.layout != "progress" and self.progress is not None:
            raise ValueError(f"a {self.layout} card has no progress")
        return self


class AppCardShape(BaseModel):
    """What fixes a card's height (§7), read from its first version: the
    layout, the rows a list reserved, how many fields, whether it has an
    actions row. Every later version must fit it."""

    layout: Literal["summary", "list", "media", "progress"]
    rows: int
    fields: int
    actions: bool


class AppCardRecord(BaseModel):
    """A card as Octopus keeps it (§7): the latest version of what one tool
    call showed, which the app may update after the call."""

    id: str
    app: str
    session_id: str
    tool: str
    state: Literal["pending", "ready", "error"]
    version: int
    card: AppCard | None = None
    # What the first version fixed (§7): the height the conversation reserves
    # for every later one. None only while nothing has been drawn.
    shape: AppCardShape | None = None
    updated_at: str


class AppToolSummary(BaseModel):
    """One of an app's tools as an agent sees it (§4): `name` is the app's
    own, `qualified` the name unique across the account's apps
    (`<app>__<tool>`); `octox apps call` takes either."""

    name: str
    qualified: str
    description: str
    input_schema: dict[str, Any]


class AppToolCallResult(BaseModel):
    """What one app-tool call answers (§5): the text the model reads, and the
    card the user sees, when the app drew one."""

    text: str
    card: AppCardRecord | None = None
    # The page this call came with, when its tool names one (plugins.md §3):
    # the conversation draws it under the call whose result names it.
    view: str | None = None


class AppCardUpdate(BaseModel):
    """A new version of a card (§7): the version must be the current one
    plus one, and the card must keep the shape the first one fixed."""

    card: AppCard
    version: int = Field(ge=1)


class AppLink(BaseModel):
    """A page inside an application (§4.1): opened at `/apps/{app}/{target}`.
    `target` is app-relative — path, query and fragment, or empty for the
    front page."""

    app: str
    target: str = ""
    title: str
    subtitle: str | None = None


class AppSummary(BaseModel):
    """What `octox apps list` tells an agent about one application (§9)."""

    id: str
    name: str
    description: str = ""
    status: ApplicationStatus
    links: list[AppLinkTemplate] = Field(default_factory=list)
    # The tools the agent can call (app-tools-and-cards.md §4), offered only
    # when the app has a backend to run them.
    tools: list[AppToolSummary] = Field(default_factory=list)


class ApplicationCreate(BaseModel):
    name: str = Field(min_length=1)
    # Required: the description IS the brief the agent builds from.
    description: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    icon: str | None = None
    # Free-form extra steer appended to the brief ("use a dark theme", "no
    # emoji"). Optional — the description alone is a valid brief.
    instructions: str = ""
    entrypoint: str = "index.html"


class ApplicationNotificationsUpdate(BaseModel):
    """`PUT /api/applications/{id}/notifications` — the person's grant for an
    app to tell them on their devices (agent-notify.md §8)."""

    allowed: bool


class AppNotifyRequest(BaseModel):
    """`POST $OCTOPUS_NOTIFY_API` — an app telling its person (agent-notify.md
    §8). The same limits as `octox notify`: the title is kept to its first 120
    characters on one line, the body to 400."""

    title: str = Field(min_length=1, max_length=500)
    body: str | None = Field(default=None, max_length=4000)
    # Shown without a sound or a vibration, and not held on screen.
    quiet: bool = False


class AppNotifySent(BaseModel):
    sent: bool
    #: How many of the person's devices it went to (0: recorded, nothing rang).
    delivered_count: int
    notification_id: str
    #: How many more this app may send in the coming hour.
    remaining_this_hour: int
    note: str


class AppNotifyStatus(BaseModel):
    """`GET $OCTOPUS_NOTIFY_API` — whether the app may notify now, so it can
    say so in its own page rather than find out by trying."""

    allowed: bool
    remaining_this_hour: int
    hourly_cap: int


class ApplicationUpdate(BaseModel):
    # All optional; the route applies only explicitly-provided fields.
    name: str | None = None
    description: str | None = None
    icon: str | None = None
    entrypoint: str | None = None


class ArtifactRead(BaseModel):
    """One artifact (apps-in-the-conversation.md §6): the reference, and what
    its file says about itself *now* — read on every request, never stored."""

    id: str
    session_id: str
    session_name: str | None = None
    agent_id: str | None = None
    agent_name: str | None = None
    #: agent | upload | user
    origin: str
    title: str
    #: The file's own name (an upload's, without its storage prefix).
    name: str
    #: Where it is, as the conversation knows it: relative to the session's
    #: working directory, or the upload's name.
    path: str
    #: markdown | code | text | image | pdf | html | table | file
    kind: str
    mime_type: str
    created_at: str
    updated_at: str
    #: False once the file is gone — or no longer where its session may show it.
    exists: bool
    size: int | None = None
    modified_at: str | None = None
    #: Whether the Artifacts app shows it rather than offering a download.
    renderable: bool = False
    #: The newest version's number — 0 when none was kept (a file already
    #: gone) — and how many there are (artifacts-gallery-and-versions.md §3).
    version: int = 0
    versions: int = 0
    #: The working file was written after its newest version was kept.
    edited: bool = False
    #: The current thumbnail's key, for `/thumbnail?k=` (§4); None when there
    #: is no thumbnail to make (not a raster image, missing, too large).
    thumbnail: str | None = None


class ArtifactVersionRead(BaseModel):
    """One kept version of an artifact (artifacts-gallery-and-versions.md §3)."""

    n: int
    #: agent | user | upload | restore
    origin: str
    size: int
    sha256: str
    #: False when the bytes were too large to keep, or have aged out.
    kept: bool
    created_at: str
    #: Its thumbnail's key, for `/versions/{n}/thumbnail` — None when there
    #: is none to make.
    thumbnail: str | None = None


class ArtifactPublish(BaseModel):
    """"Save as artifact" on a file the viewer opened (`origin=user`)."""

    session_id: str = Field(min_length=1)
    path: str = Field(min_length=1)
    title: str | None = None


class ArtifactPublished(BaseModel):
    """The artifact, and the card it is shown as: a link to it in the
    account's Artifacts app — None when that app is archived."""

    artifact: ArtifactRead
    link: AppLink | None = None


class ApplicationFork(BaseModel):
    """Copy a bundled application into one of the account's own (§7): what
    to call the copy, and which agent changes it from here."""

    name: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)


class ApplicationBuildRequest(BaseModel):
    """Another build turn — "add a dark mode", "the header should stick"."""

    prompt: str = Field(min_length=1)


# --------------------------------------------------------------------------
# An application talking to an agent (app-agent-access.md §2). These are the
# app's API, not the SPA's: the caller is a page in the iframe or the app's
# own backend script.
# --------------------------------------------------------------------------


class AppAgentTurnRequest(BaseModel):
    """One message from an application to an agent."""

    message: str = Field(min_length=1)
    # What the app wants the agent to look at — the article, the selection,
    # the row. Kept separate from `message` so the agent can be told it's
    # material rather than instructions.
    context: str | None = None
    # Agent name. Omitted → the application's own agent, so the common case
    # needs no configuration.
    agent: str | None = None
    # Omitted → a new conversation; the id comes back in the response.
    conversation_id: str | None = None
    # Names a new conversation (ignored when continuing one).
    title: str | None = None


class AppAgentReply(BaseModel):
    conversation_id: str
    reply: str
    cost: float | None = None


class AppAgentInfo(BaseModel):
    """An agent as an application sees it: addressable by name, with nothing
    about how it's wired up."""

    name: str
    description: str = ""
    avatar: str = ""
    is_default: bool = False


class AppConversationMessage(BaseModel):
    role: str
    text: str | None = None
    seq: int


class AppConversation(BaseModel):
    id: str
    title: str
    agent_id: str | None = None
    created_at: str
    message_count: int = 0
    running: bool = False


class AppConversationDetail(AppConversation):
    messages: list[AppConversationMessage] = []
