"""The database schema, as one DDL script.

Split out of the 2,600-line `database.py` (docs/plans/polish-2026-09.md §3 A4)
so the shape of the data is readable on its own, without scrolling past the
hundred methods that operate on it. `Database.initialize` executes this, then
runs the migrations in `migrations.py` to bring an older file up to it.
"""

from __future__ import annotations

import json

from ..capabilities import CAPABILITIES, DEFAULT_CAPABILITIES

# What a new agent gets (octo-cli.md §8.2): every capability but `skills`.
_DEFAULT_CAPABILITIES_JSON = json.dumps(list(DEFAULT_CAPABILITIES))
# The system agent, Octo, gets every one.
_SYSTEM_CAPABILITIES_JSON = json.dumps(list(CAPABILITIES))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);

-- Agents are the durable definition of an assistant (agent-refactor.md §4.1):
-- identity + system prompt + model + credential + built-in MCP set + tool
-- policy. They OWN sessions and schedules. Memory (the
-- north star) hangs off the agent_id later; not in this refactor.
CREATE TABLE IF NOT EXISTS agents (
    -- Who owns this row (multi-tenancy.md §5). NULL means the install:
    -- true of every row before accounts, of none after.
    user_id TEXT,
    id TEXT PRIMARY KEY,                    -- 12-char hex, same scheme as sessions
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    avatar TEXT,                            -- emoji or URL, optional
    system_prompt TEXT NOT NULL DEFAULT '',
    model TEXT,                             -- e.g. "claude-opus-4-7"; null = backend default
    credential_id TEXT REFERENCES backend_credentials(id) ON DELETE SET NULL,
    backend TEXT NOT NULL DEFAULT 'claude-code',  -- default harness for new sessions
    capabilities TEXT NOT NULL DEFAULT '["bg","schedule","delegate","ask","artifacts","apps","skills","create_agents","create_apps","act_for_you"]',
                                            -- JSON array: what this agent may do through
                                            -- `octox` (server/capabilities.py).
    mcp_servers TEXT NOT NULL DEFAULT '["ask","bg","ask_agent","schedule","apps","artifacts"]',
                                            -- Legacy, read and written by nothing: the
                                            -- built-in MCP list `capabilities` replaced.
                                            -- Kept because migrations only add
                                            -- (deploy-pipeline.md §4): the release before
                                            -- `octox` reads it, and must still start on this
                                            -- database after a rollback.
    tool_allow TEXT NOT NULL DEFAULT '',    -- newline-separated tool/MCP names; empty = allow all
    tool_deny  TEXT NOT NULL DEFAULT '',    -- newline-separated; deny takes precedence over allow
    subagents TEXT NOT NULL DEFAULT '[]',   -- JSON list of sub-agent definitions this agent
                                            -- brings with it: {name, description, prompt,
                                            -- model?, tools?}. Rendered as Claude Code's
                                            -- `--agents` JSON (native-subagents.md §6);
                                            -- empty list = the CLI's built-ins only.
    is_system INTEGER NOT NULL DEFAULT 0,   -- 1 = the protected Default Agent (cannot be deleted)
    archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- The sidebar is a set of shortcuts (sidebar-pins.md): `pinned` puts the
    -- agent there, `pin_order` is its place among the pinned. Every live
    -- agent is still listed, callable and schedulable either way.
    pinned INTEGER NOT NULL DEFAULT 1,
    pin_order INTEGER,
    -- Who may read whose work (ledger-and-agentboard.md §5): this agent's
    -- sessions may read other agents' work, and other agents' sessions may
    -- read this one's. Both on: one account, one picture.
    ledger_sees_others INTEGER NOT NULL DEFAULT 1,
    ledger_shared INTEGER NOT NULL DEFAULT 1,
    -- Whether a tool connected through a Channel may read this agent's past
    -- work (channels.md §6).
    channels_may_read INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS agents_name_unique ON agents(name) WHERE archived = 0;

CREATE TABLE IF NOT EXISTS sessions (
    -- Who owns this row (multi-tenancy.md §5). NULL means the install:
    -- true of every row before accounts, of none after.
    user_id TEXT,
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    working_dir TEXT NOT NULL,
    created_at TEXT NOT NULL,
    claude_session_id TEXT,                -- backend resume id: a Claude session id
                                           -- OR a Codex thread_id (backend-agnostic;
                                           -- name kept for back-compat — codex-backend.md §4.3)
    archived INTEGER NOT NULL DEFAULT 0,   -- hidden from default list; row kept for history
    agent_id TEXT REFERENCES agents(id) ON DELETE CASCADE,  -- owner; nullable in SQLite, required by API
    origin TEXT NOT NULL DEFAULT 'user',   -- 'user' | 'schedule' | 'delegation' | 'fork' | 'application' | 'app' | 'channel'
    backend TEXT NOT NULL DEFAULT 'claude-code',  -- 'claude-code' | 'codex' (codex-backend.md §4.1)
    model TEXT,                            -- per-session override (`/model`); NULL = use
                                           -- the agent's, whose NULL means backend default
    -- Agent-to-agent: a delegation child session points at the parent
    -- session it was spawned from. SET NULL on parent delete (orphan beats
    -- mass-delete; sessions are precious). NULL on every non-delegation
    -- session. (agent-collaboration.md §4.1)
    parent_session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
    -- The original prompt for a delegation, stored verbatim so the UI can
    -- render "Octo asked: «…»" without rummaging through the first message.
    -- NULL on every non-delegation session.
    delegation_request TEXT,
    -- The application this session belongs to, for the two kinds a running
    -- app owns: its build session and the conversations the app itself holds
    -- with an agent (origin='app'). It's what lets a route prove a
    -- conversation belongs to the app asking for it, what the sidebar filters
    -- on, and what deleting an application follows to take its threads with
    -- it. NULL on every ordinary session. (app-agent-access.md §3)
    app_id TEXT,
    -- Session tree-rewind / fork (session-rewind.md §4). A fork is a
    -- clone of a parent session up to (but not including) a chosen user
    -- message. All NULL/0 on non-fork sessions. forked_from_session_id is a
    -- PLAIN reference (no FK action): parent delete leaves it dangling so the
    -- UI can still render "forked from (deleted session)" and the orphan
    -- bucket in buildForkTree anchors correctly (§5.5).
    forked_from_session_id TEXT,           -- parent session id (dangling-ok)
    fork_after_seq INTEGER,                -- last copied seq; rewound user msg
                                           -- lives at fork_after_seq+1 on parent
    fork_needs_replay INTEGER NOT NULL DEFAULT 0,  -- HISTORY_REPLAY backends
                                           -- (Codex) until first result lands
    fork_metadata TEXT,                    -- EPHEMERAL JSON (prefilled prompt,
                                           -- side-effect summary, first-turn
                                           -- note, label); cleared after first
                                           -- result
    fork_revert_record TEXT,               -- DURABLE JSON safe-revert outcome;
                                           -- NEVER cleared
    fork_status TEXT,                      -- 'initializing'|'reverting'|'ready'
                                           -- crash-recovery marker; NULL on
                                           -- non-fork rows
    engine_moved_from TEXT                 -- the engine a conversation was moved
                                           -- off (harness-errors.md §4.3); its
                                           -- next turn replays the history the
                                           -- new engine has none of; NULL once
                                           -- a turn there has ended
);
-- NOTE: the index on forked_from_session_id is created in _apply_migrations
-- (after the additive ALTER), NOT here — a legacy DB reaching this script
-- already has a `sessions` table, so CREATE TABLE IF NOT EXISTS is a no-op and
-- the column wouldn't exist yet at _SCHEMA time.

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    type TEXT NOT NULL,
    content TEXT,
    tool_name TEXT,
    tool_input TEXT,
    tool_use_id TEXT,
    is_error INTEGER,
    session_id_ref TEXT,
    cost REAL,
    attachments TEXT,                       -- JSON list[AttachmentMetadata], null when none
    created_at TEXT,                        -- when the row was written; NULL for rows
                                            -- predating the column (nothing to backfill
                                            -- from — no other table records per-message time)
    -- Per-turn git anchor captured when a user message row is written
    -- (session-rewind.md §4 + §5.6.3). Powers the safe-revert preflight.
    git_head TEXT,                          -- `git rev-parse HEAD`; NULL when not a git repo
    git_status_clean INTEGER,               -- 1 iff `git status --porcelain` was empty
    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, seq);

-- A schedule belongs to the Agent ("every morning, summarize my inbox"),
-- not to a throwaway thread. Each fire materializes a fresh session under
-- the agent (scheduler.py). No persistent session_id here anymore.
--
-- Recurrence is exactly one of:
--   * interval_seconds  — fire every N seconds (APScheduler interval trigger)
--   * cron + timezone   — fire on a 5-field crontab in that tz (cron trigger)
-- recurrence_label is the human-readable description shown in the UI (the AI
-- parser supplies it for natural-language schedules; the interval fast-path
-- derives it). Nullable for legacy rows — the UI falls back to formatting
-- interval_seconds.
-- origin_session_id: when a schedule is created from the `/schedule` chat
-- command it remembers the session it was typed in, so each fire appends the
-- run into that same conversation (the result lands where the user is looking)
-- instead of a throwaway session. Nullable — agent/API-created schedules have
-- none and fall back to a fresh schedule-origin session. No FK: liveness is
-- decided at fire time by session_manager.get_session, so a stale pointer (the
-- origin session was deleted/archived) harmlessly degrades to the fallback.
CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY,
    agent_id TEXT REFERENCES agents(id) ON DELETE CASCADE,
    origin_session_id TEXT,
    name TEXT NOT NULL,
    prompt TEXT NOT NULL,
    interval_seconds INTEGER,
    cron TEXT,
    timezone TEXT,
    recurrence_label TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    last_run_at TEXT,
    -- The session the most recent fire ran in. Two jobs: the UI links "last
    -- run" to what actually happened, and the runner refuses to start a fire
    -- while the previous one is still going (scheduler.md — overlap guard).
    last_run_session_id TEXT,
    run_at TEXT,  -- nullable ISO datetime; when set, fires once at that time then auto-deletes
    -- A fire that came due while the install was draining for a release
    -- (deploy-pipeline.md §7.3); run once after the drain, then cleared.
    deferred_fire_at TEXT,
    -- Whether a fire may tell the person on their devices (agent-notify.md
    -- §2): the Agent decides in each run whether to, and only when this is
    -- on. Off by default — most schedules leave their result to be read.
    notify INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS backend_credentials (
    -- Who owns this row (multi-tenancy.md §5). NULL means the install:
    -- true of every row before accounts, of none after.
    user_id TEXT,
    id TEXT PRIMARY KEY,
    backend TEXT NOT NULL,                 -- "claude-code" | "codex" | …
    label TEXT NOT NULL,
    auth_type TEXT NOT NULL,               -- "api_key" | "oauth"
    secret_encrypted TEXT NOT NULL,        -- LEGACY: kept for back-compat reads
                                           -- during the storage-split rollout.
                                           -- New writes go into credential_secrets.
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active', -- "active" | "needs_reconnect"
    token_expires_at TEXT,                 -- ISO8601, null for non-expiring keys
    needs_reconnect INTEGER NOT NULL DEFAULT 0,
    last_refresh_error_code TEXT,          -- see oauth_errors.RefreshErrorCode
    -- durable-sign-ins.md: a token used until it expires (no refresh token,
    -- a year's life), and when its person was told it is ending.
    long_lived INTEGER NOT NULL DEFAULT 0,
    expiry_notice_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_credentials_backend
  ON backend_credentials(backend);

-- Storage split (Steal Plan B-4): secrets live in their own table so a
-- future `serverOnly` flag can keep refresh tokens out of subprocess env,
-- and so we can join-or-not on the encrypted blob depending on the caller.
CREATE TABLE IF NOT EXISTS credential_secrets (
    credential_id TEXT PRIMARY KEY,
    secret_encrypted TEXT NOT NULL,
    FOREIGN KEY (credential_id) REFERENCES backend_credentials(id)
        ON DELETE CASCADE
);

-- Connectors (connectors.md) — first-class third-party MCP tools the user
-- installs once (OAuth) and an agent calls during a turn. Two-layer model
-- mirroring backend_credentials: a metadata row + a split-out encrypted
-- secret. Unlike credentials there is no legacy in-table secret column — the
-- token blob lives ONLY in connector_installation_secrets.
CREATE TABLE IF NOT EXISTS connector_installations (
    -- Who owns this row (multi-tenancy.md §5). NULL means the install:
    -- true of every row before accounts, of none after.
    user_id TEXT,
    id TEXT PRIMARY KEY,                   -- 12-char hex
    kind TEXT NOT NULL,                    -- 'gmail' | 'github' | …
    label TEXT NOT NULL,                   -- 'archeryue7@gmail.com'
    auth_type TEXT NOT NULL,               -- 'oauth' | 'api_key' (typed fields)
    external_account_id TEXT,              -- email / github "login:id" / workspace id
    scopes TEXT,                           -- JSON list of granted OAuth scopes
    enable_by_default INTEGER NOT NULL DEFAULT 0,  -- unused: never applied, removed from the API (multi-tenancy-gaps.md C8)
    needs_reconnect INTEGER NOT NULL DEFAULT 0,
    token_expires_at TEXT,                 -- ISO8601, null = non-expiring
    last_refresh_error_code TEXT,          -- mirrors backend_credentials
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_connector_installations_kind
  ON connector_installations(kind);

-- Dedup: one installation per (kind, external account). The install flow
-- upserts on this — re-authorizing the same account overwrites rather than
-- duplicating. Partial index so rows mid-install (identity not yet known)
-- don't collide on a shared NULL.
CREATE UNIQUE INDEX IF NOT EXISTS connector_installations_account_unique
  ON connector_installations(kind, external_account_id)
  WHERE external_account_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS connector_installation_secrets (
    installation_id TEXT PRIMARY KEY,
    secret_encrypted TEXT NOT NULL,
    FOREIGN KEY (installation_id) REFERENCES connector_installations(id)
        ON DELETE CASCADE
);

-- AGENT-scoped enablement (connectors.md revision 2026-05-20 + agent-refactor
-- §5.5): a row means "this agent has this installation turned on". The
-- MCP set for a turn is exactly its enabled connectors (Octopus's own
-- features are `octox`, octo-cli.md §8). Cascades on both sides — deleting an agent or an
-- installation drops the link.
CREATE TABLE IF NOT EXISTS agent_connectors (
    agent_id TEXT NOT NULL,
    installation_id TEXT NOT NULL,
    PRIMARY KEY (agent_id, installation_id),
    FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE CASCADE,
    FOREIGN KEY (installation_id) REFERENCES connector_installations(id)
        ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_connectors_agent
  ON agent_connectors(agent_id);

-- Per-kind OAuth *client* credentials (the app registered with the provider),
-- set in-app so a connector works without editing env + restarting. client_id
-- is not secret; the secret is encrypted like connector tokens. When there's
-- no row, resolution falls back to env (OCTOPUS_<KIND>_OAUTH_CLIENT_ID/_SECRET).
CREATE TABLE IF NOT EXISTS connector_oauth_clients (
    -- No owner column: an OAuth *client* is this install's app
    -- registration with the provider, not a user's secret — the env
    -- fallback below says the same thing. An admin configures it once
    -- and every account connects its own account through it
    -- (multi-tenancy.md §5). The per-account half is
    -- `connector_installations`, which does carry an owner.
    kind TEXT PRIMARY KEY,                 -- 'github' | 'gmail' | …
    client_id TEXT NOT NULL,
    client_secret_encrypted TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- User-defined ("custom") connectors: a brand-new connector kind added
-- entirely from the browser, no server code. The OAuth *client* creds live in
-- connector_oauth_clients (same as built-ins); this row holds the definition
-- the generic OAuth provider + generic MCP server read.
CREATE TABLE IF NOT EXISTS custom_connectors (
    -- No owner column: a connector *kind* is install-level, for the same
    -- reason its OAuth client is — and `kind` is the primary key, so a
    -- per-account definition would need a different one. An admin adds
    -- the kind; each account connects through it.
    kind TEXT PRIMARY KEY,                 -- user-chosen slug, e.g. 'linear'
    display_name TEXT NOT NULL,
    authorize_url TEXT NOT NULL,
    token_url TEXT NOT NULL,
    scopes TEXT,                           -- JSON list of OAuth scopes
    pkce INTEGER NOT NULL DEFAULT 0,
    api_base TEXT NOT NULL,                -- base URL the agent's request tool calls
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- A custom Connector's MCP server, one for each installation of kind 'mcp'
-- (plugins.md §2). `sign_in` is where and as whom Octopus signs in to it, with
-- nothing secret in it; `tools` is the server's own list as last read.
-- (`custom_connectors` above is the kind this replaced. It is no longer read,
-- and stays so that the release before still starts after a rollback.)
CREATE TABLE IF NOT EXISTS connector_mcp_servers (
    installation_id TEXT PRIMARY KEY
        REFERENCES connector_installations(id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    name TEXT NOT NULL,                    -- what the server calls itself
    slug TEXT NOT NULL,                    -- its tools' prefix, fixed when added
    auth TEXT NOT NULL,                    -- 'oauth' | 'key' (typed) | 'none'. The
                                           -- installation's own auth_type says 'oauth'
                                           -- for all: the release before knows no other.
    sign_in TEXT,                          -- JSON, when `auth` is 'oauth'
    tools TEXT NOT NULL,                   -- JSON list, as the server gives them
    tools_at TEXT NOT NULL,
    off_tools TEXT NOT NULL DEFAULT '[]',  -- names the person switched off
    trust TEXT NOT NULL DEFAULT '{}'       -- JSON: what its pages may do unasked
);

-- Async notification targets. Each row is one destination Octopus can poke:
-- a webhook when a session goes idle, a browser on a device when an Agent
-- asks its person (browser-notifications.md). `config` is a JSON blob whose
-- shape depends on `type` — webhook: {"url": "https://…"}; browser_push: the
-- browser's subscription {"endpoint", "keys": {"p256dh", "auth"}} and the
-- "origin" it subscribed on.
CREATE TABLE IF NOT EXISTS notifiers (
    -- Who owns this row (multi-tenancy.md §5). NULL means the install:
    -- true of every row before accounts, of none after.
    user_id TEXT,
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,                    -- 'webhook' | 'browser_push'
    label TEXT NOT NULL,
    config TEXT NOT NULL,                  -- JSON
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

-- What an Agent told its person with `octox notify` (agent-notify.md §4):
-- the record a schedule's "last told you" is read from, and what the hourly
-- cap counts. Kept whether or not any device was there to show it.
CREATE TABLE IF NOT EXISTS agent_notifications (
    user_id TEXT,
    id TEXT PRIMARY KEY,
    agent_id TEXT,
    session_id TEXT NOT NULL,
    schedule_id TEXT,                      -- the schedule whose fire it came from, if any
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    quiet INTEGER NOT NULL DEFAULT 0,
    devices INTEGER NOT NULL DEFAULT 0,    -- how many of the person's devices it was sent to
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_notifications_agent ON agent_notifications(agent_id, created_at);
CREATE INDEX IF NOT EXISTS idx_agent_notifications_schedule ON agent_notifications(schedule_id, created_at);

-- What an application told its person (agent-notify.md §8), recorded whether
-- or not a device was there to show it: what its hourly cap counts.
CREATE TABLE IF NOT EXISTS app_notifications (
    user_id TEXT,
    id TEXT PRIMARY KEY,
    app_id TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    quiet INTEGER NOT NULL DEFAULT 0,
    devices INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_app_notifications_app ON app_notifications(app_id, created_at);

-- The install's VAPID key pair for Web Push (RFC 8292), one row, made on
-- first use and kept: every browser subscribed with its public half, so a
-- new one would silence them all. The PEM is encrypted under the master key.
CREATE TABLE IF NOT EXISTS web_push_keys (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    private_key TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Cross-turn background tasks. The model runs `octox bg run <cmd>`
-- (/api/v1/bg); we persist a row here, spawn the subprocess, and on
-- completion synthesize a follow-up user message in the session so the
-- model is told "your bg task finished, here's the result" in its next
-- turn. The whole point is that the bg subprocess lives in the
-- long-running FastAPI process — independent of any one claude --print
-- invocation — so it survives turn boundaries the way Bash's
-- run_in_background does not.
--
-- stdout/stderr are capped (see server.bg_tasks.MAX_STREAM_BYTES);
-- excess content is truncated from the head with a `…[truncated N bytes]`
-- prefix so the model sees the most recent output.
CREATE TABLE IF NOT EXISTS bg_tasks (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    command TEXT NOT NULL,
    description TEXT,
    working_dir TEXT NOT NULL,
    status TEXT NOT NULL,                  -- 'pending'|'running'|'completed'|'failed'|'cancelled'|'interrupted'
    exit_code INTEGER,
    stdout TEXT NOT NULL DEFAULT '',
    stderr TEXT NOT NULL DEFAULT '',
    truncated INTEGER NOT NULL DEFAULT 0,  -- bool: at least one stream hit the cap
    started_at TEXT NOT NULL,
    completed_at TEXT,
    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_bg_tasks_session
  ON bg_tasks(session_id, started_at);

-- Agent-built web applications (applications.md §2). An application is a
-- directory of static files an agent wrote, served under /apps/{id}/ and
-- rendered in the main pane like a browser tab. The row owns the directory
-- and points at the *build session* — a normal session with
-- origin='application' whose turns write the app. Both FKs SET NULL rather
-- than CASCADE: an application outlives the agent that built it and the
-- conversation that produced it. New-table-only — CREATE IF NOT EXISTS is a
-- no-op migration on existing DBs.
CREATE TABLE IF NOT EXISTS applications (
    -- Who owns this row (multi-tenancy.md §5). NULL means the install:
    -- true of every row before accounts, of none after.
    user_id TEXT,
    id TEXT PRIMARY KEY,                   -- 12-char hex, as sessions/agents
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    icon TEXT,                             -- emoji shown in the sidebar
    icon_src TEXT,                         -- server-owned: the app's own icon
    agent_id TEXT REFERENCES agents(id) ON DELETE SET NULL,
    session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
    app_dir TEXT NOT NULL,                 -- absolute path to the app root
    entrypoint TEXT NOT NULL DEFAULT 'index.html',
    status TEXT NOT NULL DEFAULT 'building',  -- building|ready|failed
    error TEXT,
    -- Archived applications leave the sidebar but keep their row AND their
    -- files, so the Applications page's Archived section can put them back.
    archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_built_at TEXT,
    -- Sidebar shortcut + its place among the pinned (sidebar-pins.md).
    pinned INTEGER NOT NULL DEFAULT 1,
    pin_order INTEGER,
    -- A bundled application's slug (apps-in-the-conversation.md §7): its files
    -- are the install's `apps/<slug>/`, not a directory of the account's, and
    -- it has no build session. NULL for an ordinary, agent-built app.
    bundled TEXT,
    -- JSON: what its pages may do unasked (plugins.md §4) — send.
    page_trust TEXT NOT NULL DEFAULT '{}',
    -- Whether the app may tell its person on their devices (agent-notify.md
    -- §8): the person's grant, off until they give it.
    allow_notifications INTEGER NOT NULL DEFAULT 0
);

-- APPLICATION-scoped connector enablement (endlexapi-connector.md §6): a row
-- means "this application may run this installation's actions". The owner
-- enables it, as for an agent; both sides cascade.
CREATE TABLE IF NOT EXISTS app_connectors (
    app_id TEXT NOT NULL,
    installation_id TEXT NOT NULL,
    PRIMARY KEY (app_id, installation_id),
    FOREIGN KEY (app_id) REFERENCES applications(id) ON DELETE CASCADE,
    FOREIGN KEY (installation_id) REFERENCES connector_installations(id)
        ON DELETE CASCADE
);

-- Artifacts (apps-in-the-conversation.md §6): a named reference to a file a
-- conversation produced or received — not a copy of it. Size, modification
-- time and existence are read from the file whenever one is shown, so none of
-- them is a column. One per file per session: publishing a path again
-- retitles the artifact rather than adding a second. A session's artifacts go
-- with it; an agent's outlive it (it published them, the user keeps them).
CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    user_id TEXT,                          -- the owner; NULL before accounts
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    agent_id TEXT REFERENCES agents(id) ON DELETE SET NULL,
    origin TEXT NOT NULL,                  -- agent | upload | user
    title TEXT NOT NULL,
    path TEXT NOT NULL,                    -- absolute, on the owner's runtime
    kind TEXT NOT NULL,                    -- markdown|code|text|image|pdf|html|table|file
    mime_type TEXT NOT NULL,
    attachment_id TEXT,                    -- for origin = 'upload'
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (session_id, path)
);

CREATE INDEX IF NOT EXISTS idx_artifacts_user ON artifacts(user_id, updated_at);

-- What an artifact was each time it was published
-- (artifacts-gallery-and-versions.md §3): numbered per artifact, never reused.
-- `size` and `mtime` are the working file's when it was kept, so "edited since"
-- is the file's stat differing from the newest row. `stored_path` is the
-- snapshot (an upload's own attachment, never copied), NULL when the file was
-- too large to keep or the snapshot has aged out of the newest twenty.
CREATE TABLE IF NOT EXISTS artifact_versions (
    artifact_id TEXT NOT NULL REFERENCES artifacts(id) ON DELETE CASCADE,
    n INTEGER NOT NULL,
    user_id TEXT,                          -- the owner; NULL before accounts
    origin TEXT NOT NULL,                  -- agent | user | upload | restore
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    stored_path TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (artifact_id, n)
);

-- The card one app-tool call drew, at its latest version
-- (app-tools-and-cards.md §7). The app updates it after the call; the shape
-- its first version had (layout, rows, fields, actions row) is kept so an
-- update can be held to it. No FK to the app: a deleted app's cards stay,
-- drawn disabled, as its links do.
CREATE TABLE IF NOT EXISTS app_cards (
    id TEXT PRIMARY KEY,
    app_id TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    user_id TEXT,                          -- the session's owner
    tool TEXT NOT NULL,
    state TEXT NOT NULL,                   -- pending | ready | error
    shape TEXT,                            -- JSON, fixed by version 1
    data TEXT,                             -- the card JSON
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_app_cards_session ON app_cards(session_id);

-- A Plugin's page: one tool call that came with one (mcp-apps-host.md §4, §7).
-- What the page is given and what it said, so it is drawn again the same way
-- after a reload. `tool_use_id` is set when the CLI named its call; otherwise
-- the call is matched to its transcript row in order (plugin_views.py).
CREATE TABLE IF NOT EXISTS plugin_views (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    user_id TEXT,                          -- the session's owner
    installation_id TEXT NOT NULL,         -- a Connector's page: its installation; '' otherwise
    tool_name TEXT NOT NULL,               -- as the CLI knows it: mcp__<key>__<tool>
    tool TEXT NOT NULL,                    -- as the server does
    resource_uri TEXT NOT NULL,
    arguments TEXT NOT NULL,               -- JSON
    result TEXT NOT NULL,                  -- JSON: the whole CallToolResult
    tool_use_id TEXT,
    height INTEGER,                        -- the last it asked for, in px
    model_context TEXT,                    -- JSON, the last it gave the Agent
    context_sent INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'connector',  -- who brings it: connector | application
    provider_id TEXT                       -- its installation or application id
);

CREATE INDEX IF NOT EXISTS idx_plugin_views_session ON plugin_views(session_id, created_at);

-- The browser's ids for the messages its person sent (interaction-review.md
-- §1.1): one row each, so a message sent again — its answer lost on a weak
-- network, not the message — starts no second turn. Kept a week.
CREATE TABLE IF NOT EXISTS client_messages (
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    client_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, client_id)
);

-- An Agent's skills (skills.md §4): each one belongs to one Agent, set in
-- that Agent's config (Archer, 2026-12-13). A skill's files live in the
-- account's runtime, one directory per version; these rows say which exist.
CREATE TABLE IF NOT EXISTS skills (
    id TEXT PRIMARY KEY,
    user_id TEXT,
    name TEXT NOT NULL,                    -- its SKILL.md `name`, one per Agent among live rows
    description TEXT NOT NULL,
    origin TEXT NOT NULL,                  -- person | agent | import
    origin_detail TEXT,                    -- the Agent's id, or where it was imported from
    version INTEGER NOT NULL,              -- the newest, which Agents are given
    archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- Added by migration on a database that had the library (base.py), so
    -- appended here in the same order; the per-Agent name index is made there.
    agent_id TEXT REFERENCES agents(id) ON DELETE CASCADE,  -- whose skill it is
    enabled INTEGER NOT NULL DEFAULT 1                       -- off: kept, not given to its engine
);

CREATE TABLE IF NOT EXISTS skill_versions (
    skill_id TEXT NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    author TEXT NOT NULL,                  -- 'person', or the Agent's id
    files TEXT NOT NULL,                   -- JSON: [{path, size}], SKILL.md first
    note TEXT,                             -- what made it: written, restored from vN, …
    created_at TEXT NOT NULL,
    PRIMARY KEY (skill_id, version)
);

-- Legacy: which Agents had which skills of the account library, before a skill
-- belonged to one Agent. Read once by the migration to per-Agent skills
-- (SkillManager.migrate_per_agent); never written.
CREATE TABLE IF NOT EXISTS agent_skills (
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    skill_id TEXT NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    enabled INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (agent_id, skill_id)
);

-- The skills every Agent is given (platform-skills.md) that its person switched
-- off for one Agent. On is the default, so only an off is a row: a skill a
-- later release ships reaches every Agent without a row being made for it.
CREATE TABLE IF NOT EXISTS agent_builtin_skills_off (
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    PRIMARY KEY (agent_id, name)
);

-- What an Agent proposed for a skill it may not change itself, kept for its
-- person to accept or decline (§6).
CREATE TABLE IF NOT EXISTS skill_proposals (
    id TEXT PRIMARY KEY,
    user_id TEXT,
    skill_id TEXT,                         -- the skill it would change; NULL for a new one
    agent_id TEXT NOT NULL,
    session_id TEXT,
    name TEXT NOT NULL,
    files TEXT NOT NULL,                   -- JSON: {path: base64}
    state TEXT NOT NULL DEFAULT 'open',    -- open | accepted | declined
    created_at TEXT NOT NULL
);

-- Created in its pre-accounts form here and rebuilt per account by
-- `_apply_migrations` on the same boot. It cannot name `user_id` at this
-- point: on a database that predates accounts the CREATE TABLE above is a
-- no-op, the column does not exist yet, and this script would fail outright —
-- on exactly the installs the migration exists for.
CREATE UNIQUE INDEX IF NOT EXISTS applications_name_unique
  ON applications(name COLLATE NOCASE) WHERE archived = 0;

-- ---------------------------------------------------------------------------
-- Accounts (multi-tenancy.md §3). New tables rather than columns, so an
-- existing install grows them on the next boot with nothing to migrate.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    -- NOCASE so `Archer` and `archer` cannot both exist: two accounts whose
    -- names differ only in case is an impersonation surface, not a feature.
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    -- Self-describing: `scrypt$n$r$p$salt$hash`, so the cost parameters can be
    -- raised later without invalidating everyone's password.
    password_hash TEXT NOT NULL,
    -- This user's data key, wrapped by the server master key (§4). Filled in
    -- by the key work; NULL until then, which is why it is nullable.
    dek_wrapped TEXT,
    is_admin INTEGER NOT NULL DEFAULT 0,
    -- JSON list of extra permitted working-dir prefixes (§6). A single-box
    -- affordance the cloud version drops; NULL means "workspace only".
    extra_roots TEXT,
    created_at TEXT NOT NULL,
    -- Set rather than deleted: a disabled account keeps its rows, and its
    -- sessions and schedules stop running.
    disabled_at TEXT
);

CREATE TABLE IF NOT EXISTS invites (
    code TEXT PRIMARY KEY,
    created_by TEXT REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    max_uses INTEGER NOT NULL DEFAULT 1,
    used_count INTEGER NOT NULL DEFAULT 0,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    -- The SHA-256 of the token, never the token. Reading this table gives you
    -- no live session; the bearer is 256 bits of randomness, so a slow KDF
    -- would buy nothing a plain digest does not.
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    -- 'session' expires; 'pat' is a personal access token for scripts and the
    -- CLI, revocable and long-lived (§3.1).
    kind TEXT NOT NULL DEFAULT 'session',
    label TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    last_seen_at TEXT,
    revoked_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_auth_tokens_user ON auth_tokens(user_id);

-- ---------------------------------------------------------------------------
-- The Ledger (ledger-and-agentboard.md §3): one item per session, written by
-- the system from the broadcast bus, never by a model. The key IS the session
-- id, as a delegation's is its child session's, so there is no second id
-- space. Owner and agent are copied from the session so a read filters on
-- the item alone.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS ledger_items (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
    user_id TEXT,                          -- the session's owner; NULL before accounts
    agent_id TEXT,
    origin TEXT NOT NULL DEFAULT 'user',
    parent_session_id TEXT,
    title TEXT NOT NULL DEFAULT '',        -- the session's name, followed live
    state TEXT NOT NULL DEFAULT 'idle',    -- working | needs_you | idle | archived
    summary TEXT NOT NULL DEFAULT '',      -- tail of the last reply (<= 300 chars)
    last_prompt TEXT NOT NULL DEFAULT '',  -- head of the last prompt (<= 300 chars)
    files_touched TEXT NOT NULL DEFAULT '[]',  -- JSON list, newest last, <= 50
    turns INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    bg_running INTEGER NOT NULL DEFAULT 0,
    questions_pending INTEGER NOT NULL DEFAULT 0,
    turn_running INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_activity_at TEXT NOT NULL,
    archived_at TEXT,
    -- When the row last changed, for `changed_since` polling: last_activity_at
    -- moves only with the work, this moves with any write (a rename too).
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_items_user
  ON ledger_items(user_id, last_activity_at);
CREATE INDEX IF NOT EXISTS idx_ledger_items_updated
  ON ledger_items(user_id, updated_at);

CREATE TABLE IF NOT EXISTS ledger_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES ledger_items(session_id) ON DELETE CASCADE,
    user_id TEXT,
    agent_id TEXT,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',         -- <= 300 chars; the transcript is the record
    ref TEXT                               -- a related id: bg task, child session, question
);
CREATE INDEX IF NOT EXISTS idx_ledger_events_session ON ledger_events(session_id, id);

-- ---------------------------------------------------------------------------
-- A person's preferences (docs/plans/schedule-tool.md §10). One row per
-- account; before accounts, the install's one row (`user_id IS NULL`), which
-- the first account adopts like every other owned row. `timezone` is the IANA
-- zone the person's browser reports, so a schedule an agent sets without
-- naming one fires on the person's clock rather than the server's.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS preferences (
    user_id TEXT,
    timezone TEXT,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS preferences_owner_unique
  ON preferences(COALESCE(user_id, ''));

-- ---------------------------------------------------------------------------
-- Channels: what can connect to Octopus Agents (docs/plans/channels.md §10).
-- A Channel holds what matters (its Agents, its conversations); a connection
-- is one tool attached to it. Times are UTC ISO strings, as everywhere.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS channels (
    id TEXT PRIMARY KEY,
    user_id TEXT,
    name TEXT NOT NULL,
    agents TEXT NOT NULL,                  -- JSON list of agent ids, in the order chosen
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_connections (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    user_id TEXT,
    kind TEXT NOT NULL,                    -- a registered adapter's (channels/registry.py)
    label TEXT NOT NULL,                   -- what the tool calls it: '@weber_bot'
    config TEXT NOT NULL,                  -- JSON, nothing secret
    pairing_link TEXT,                     -- with `{code}` in it
    origin TEXT NOT NULL,                  -- where its person reaches Octopus; links start there
    status TEXT NOT NULL DEFAULT 'active', -- 'active' | 'error'
    error TEXT,
    strangers INTEGER NOT NULL DEFAULT 0,  -- messages from people it does not know
    created_at TEXT NOT NULL,
    last_message_at TEXT
);

CREATE TABLE IF NOT EXISTS channel_secrets (
    connection_id TEXT PRIMARY KEY REFERENCES channel_connections(id) ON DELETE CASCADE,
    secret_encrypted TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_people (
    connection_id TEXT NOT NULL REFERENCES channel_connections(id) ON DELETE CASCADE,
    external_id TEXT NOT NULL,             -- the tool's id for them
    user_id TEXT,
    role TEXT NOT NULL,                    -- 'owner'
    name TEXT,
    PRIMARY KEY (connection_id, external_id)
);

-- One conversation is one session, whichever connections it is held over.
CREATE TABLE IF NOT EXISTS channel_conversations (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL UNIQUE REFERENCES sessions(id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_channel_conversations_channel
  ON channel_conversations(channel_id, created_at);

-- Where a thread of the tool's leads.
CREATE TABLE IF NOT EXISTS channel_addresses (
    connection_id TEXT NOT NULL REFERENCES channel_connections(id) ON DELETE CASCADE,
    thread_key TEXT NOT NULL,              -- the tool's id for the thread
    conversation_id TEXT REFERENCES channel_conversations(id) ON DELETE SET NULL,
    choosing INTEGER NOT NULL DEFAULT 0,   -- its person was asked which Agent
    cursor INTEGER NOT NULL DEFAULT 0,     -- the last row a fetched tool has read
    PRIMARY KEY (connection_id, thread_key)
);

-- Every event seen, so a redelivery is not a second turn. Kept 7 days.
CREATE TABLE IF NOT EXISTS channel_events (
    connection_id TEXT NOT NULL REFERENCES channel_connections(id) ON DELETE CASCADE,
    event_id TEXT NOT NULL,
    received_at TEXT NOT NULL,
    handled INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (connection_id, event_id)
);
CREATE INDEX IF NOT EXISTS idx_channel_events_received ON channel_events(received_at);

-- One request and its answer, for one thread that asked.
CREATE TABLE IF NOT EXISTS channel_exchanges (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES channel_conversations(id) ON DELETE CASCADE,
    connection_id TEXT NOT NULL REFERENCES channel_connections(id) ON DELETE CASCADE,
    thread_key TEXT NOT NULL,
    state TEXT NOT NULL,                   -- 'running' | 'answered' | 'failed'
    started_at TEXT NOT NULL,
    ended_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_channel_exchanges_conversation
  ON channel_exchanges(conversation_id, started_at);
CREATE INDEX IF NOT EXISTS idx_channel_exchanges_running
  ON channel_exchanges(state) WHERE state = 'running';

-- The outbox: whatever is said back is a row here before it is sent or read.
CREATE TABLE IF NOT EXISTS channel_messages (
    connection_id TEXT NOT NULL REFERENCES channel_connections(id) ON DELETE CASCADE,
    thread_key TEXT NOT NULL,
    seq INTEGER NOT NULL,                  -- per thread, increasing
    exchange_id TEXT,
    kind TEXT NOT NULL,                    -- 'reply' | 'question' | 'problem' | 'notice'
    body TEXT NOT NULL,                    -- Markdown
    question TEXT,                         -- JSON {id, text, options, multiple}
    files TEXT NOT NULL,                   -- JSON list of artifact ids
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    refused TEXT,                          -- why the tool will never take it
    parts_sent INTEGER NOT NULL DEFAULT 0, -- of its messages, how many the tool has
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    PRIMARY KEY (connection_id, thread_key, seq)
);
CREATE INDEX IF NOT EXISTS idx_channel_messages_exchange ON channel_messages(exchange_id);
CREATE INDEX IF NOT EXISTS idx_channel_messages_pending
  ON channel_messages(connection_id, created_at) WHERE delivered_at IS NULL;

-- A request whose files are still to come: its person was given a one-time
-- link to add them (channels.md §7).
CREATE TABLE IF NOT EXISTS channel_drops (
    token_hash TEXT PRIMARY KEY,
    connection_id TEXT NOT NULL REFERENCES channel_connections(id) ON DELETE CASCADE,
    thread_key TEXT NOT NULL,
    message TEXT NOT NULL,                 -- JSON: the request as it was sent
    expires_at TEXT NOT NULL,
    used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_channel_drops_thread ON channel_drops(connection_id, thread_key);

-- ---------------------------------------------------------------------------
-- Signing an outside app in to a Channel (channels.md §5, server/oauth_server.py).
-- Digests only: no secret here can be read back.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS oauth_clients (
    id TEXT PRIMARY KEY,
    metadata TEXT NOT NULL,                -- JSON, RFC 7591, as the app registered it
    secret_hash TEXT,                      -- NULL: a public client
    created_at TEXT NOT NULL,
    approved_at TEXT                       -- the first time a person allowed it
);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash TEXT PRIMARY KEY,
    kind TEXT NOT NULL,                    -- 'access' | 'refresh'
    client_id TEXT NOT NULL REFERENCES oauth_clients(id) ON DELETE CASCADE,
    connection_id TEXT NOT NULL REFERENCES channel_connections(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL,
    resource TEXT NOT NULL,                -- the one address it opens (RFC 8707)
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    replaced_at TEXT                       -- a refresh token that has been rotated
);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_connection ON oauth_tokens(connection_id);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_user ON oauth_tokens(user_id);

-- ---------------------------------------------------------------------------
-- What every engine and Agent spent (usage.md §3). One row per turn and model
-- for live turns, at the grain of its source for history. Not keyed to
-- `sessions`: a record outlives the session it was spent in, and history has
-- records no Octopus session ran. `(source, source_key)` makes a history run
-- idempotent; `cumulative` is the engine's running totals after a `turn` row,
-- what the next turn of the same `engine_session` is the difference from.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS usage_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT,
    session_id TEXT,
    agent_id TEXT,
    credential_id TEXT,
    backend TEXT NOT NULL,
    model TEXT,
    at TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_5m_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    cost_basis TEXT NOT NULL,              -- engine | list | unpriced
    source TEXT NOT NULL,                  -- turn | claude_transcript | codex_rollout | agy_conversation
    source_key TEXT NOT NULL,
    engine_session TEXT,
    placement TEXT NOT NULL DEFAULT 'session', -- session | agent | outside | unplaced
    cumulative TEXT,                       -- JSON {model: counts}, on `turn` rows only
    UNIQUE (source, source_key)
);
CREATE INDEX IF NOT EXISTS idx_usage_user_at ON usage_records(user_id, at);
CREATE INDEX IF NOT EXISTS idx_usage_engine_session ON usage_records(backend, engine_session, id);
"""
