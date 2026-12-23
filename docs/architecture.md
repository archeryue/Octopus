# Octopus Architecture

**Octopus is a personal agent platform.** It turns the local **Claude Code**,
**Codex** and **Antigravity** CLIs into durable, always-on agents you reach
from a browser, or your phone. It drives the `claude` / `codex` / `agy` CLIs
directly — Claude's and Codex's stream-JSON, Antigravity's Agent Client
Protocol — there is **no `claude-code-sdk` dependency** and
no extra per-token API cost beyond the CLI's own auth (your subscription or an
attached API key).

One install can host **multiple accounts**, each a fully isolated Octopus of
its own (see **Accounts & isolation** below); it stays a personal product —
there is no cross-account sharing. Design:
[`plans/multi-tenancy.md`](plans/multi-tenancy.md).

This doc describes the *current* system design. Per-initiative design history
lives in [`plans/`](plans/); CLI/stream-protocol research notes live in the
`*-notes.md` files. `server/db/schema.py` (`_SCHEMA`) is the source of truth for
the data model — this doc describes it conceptually rather than pasting SQL.

## System Overview

```
             Phone / Browser
              │  REST + WebSocket
              ▼
        ┌──────────────────────────────────┐
        │  FastAPI server (uvicorn) :8000   │  serves API + built SPA on one port
        │  ┌─────────────┐                  │
        │  │ REST routers│                  │
        │  │  + /ws      │                  │
        │  └─────┬───────┘                  │
        │        │                          │
        │        ┌──────▼───────┐            │
        │        │SessionManager│            │  one in-process turn engine
        │        └──────┬───────┘            │
        │        ┌──────▼───────┐            │
        │        │   Harness    │            │  RuntimeProfile per backend kind
        │        └──────┬───────┘            │
        └───────────────┼────────────────────┘
                        │ subprocess (stream-JSON over stdout)
            ┌───────────┴────────────┐
            │  claude --print …      │   or   codex exec --json …
            │  + `octox` on PATH      │        (`octox` → /api/v1: bg · schedule ·
            │  + MCP at /mcp/<name>  │         agents · ask · artifacts · apps;
            │                        │         MCP: connectors only)
            └────────────────────────┘
                        │
            ┌───────────┴───────────┐
            │ Cloudflare Tunnel      │  (optional) public HTTPS via trycloudflare.com
            └────────────────────────┘
```

### Single-port serving

In production `octopus serve` serves everything from one port (default 8000):

- API routes (`/api/*`, `/ws`, `/health`) are FastAPI routers, registered first.
- Every other path serves the built SPA from `web/dist/` via
  `StaticFiles(html=True)` mounted at `/`.
- The frontend uses `window.location.origin` for REST and derives `ws://`/`wss://`
  from `window.location.protocol`, so it works behind any proxy, tunnel, or
  HTTPS terminator with no config.

In development, Vite serves the SPA on port 5173 with HMR and proxies `/api`,
`/ws`, `/health` to the backend on 8000.

## The agent model

An **Agent** is the durable definition of an assistant: name/avatar, system
prompt, model, default backend (`claude-code` | `codex` | `antigravity`), an attached credential,
its MCP/tool set, tool allow/deny policy, and enabled connectors. Agents **own**
their Sessions and Schedules. A protected **Default Agent**
("Octo", `is_system=1`) always exists.

- A **Session** is one conversation thread (an instance of talking to an agent).
  It carries the backend resume id, working dir, origin (`user` | `schedule` |
  `delegation` | `fork` | `application` | `app` | `channel`), an optional `parent_session_id` (set when the
  session was spawned by another agent via `octox agents ask` — see
  [`plans/agent-collaboration.md`](plans/agent-collaboration.md)), and an
  `archived` flag.
- `SessionManager` reads the owning agent's config *directly each turn*, so
  editing an agent is picked up by its open sessions on their next turn (no
  restart, no re-bind).

## Accounts & isolation

One install serves several people, each fully isolated (design:
[`plans/multi-tenancy.md`](plans/multi-tenancy.md)):

- **Accounts.** A `users` row is a username, a scrypt password hash, an admin
  flag, and a wrapped **data-encryption key** (DEK). Signup is invite-only
  (`invites`); a login mints a **session bearer** stored hashed in `auth_tokens`
  (30-day TTL) — that bearer, not the password, is what every later request
  carries. Before the first account exists the install authenticates with its
  **install token** (`OCTOPUS_AUTH_TOKEN`), and creating the first account (`POST
  /api/auth/bootstrap`, install-token-authed) makes it admin and adopts whatever
  data is already on disk.
- **Row ownership.** Every owned table carries a `user_id` — `agents`,
  `sessions`, `applications`, `backend_credentials`, `connector_installations`,
  `notifiers`, `preferences` — and routers resolve the caller's id (the `ScopeUser` /
  `CurrentUser` / `AdminUser` deps in `server/deps.py`) so a query never crosses
  accounts. Schedules are owned transitively through their agent.
- **Key isolation.** A server-held **master key** wraps each account's DEK, and
  that DEK — not the access token — encrypts that account's credentials and
  connector tokens, so even direct DB access cannot read one account's secrets
  with another's key. A password change re-wraps the DEK; dropping it
  crypto-shreds the account.
- **Workspace confinement.** Each account gets a directory under `users_root`
  (`~/.octopus/users/<id>/`) holding its workspace, agent memory, applications
  and uploads (`paths_for(user_id)` in `server/workspace.py`). A session's
  working dir must resolve *inside* that workspace (a relative path means "inside
  my workspace"); admins can grant extra roots. Each account also has its own
  concurrency cap (`max_concurrent_turns_per_user`).
- **Admin.** Admins mint/revoke invites, list and disable/enable people, and the
  Monitor application is operator-only. It stays a personal product: no shared
  workspace, no cross-account delegation.

## Components

### Backend (`server/`)

| File | Purpose |
|---|---|
| `main.py` | FastAPI app + lifespan. Clears the `CLAUDECODE` env var so a nested `claude` subprocess behaves normally. Wires DB, SessionManager, ScheduleRunner, ConnectorManager, AgentManager, the in-process connector MCP namespaces, the metrics store, optional CloudflareTunnel. Registers routers, `GET /api/backends`, `GET /health`, and the SPA static mount. |
| `cli_updates.py` | A harness CLI's update as a release (harness-errors.md §5.1): the request that moves the image's pins (`RuntimeProfile.image_pins`), opened as a session of one of the admin's agents; nothing is installed in place. |
| `config.py` | Pydantic settings from `.env` (prefix `OCTOPUS_`) — see **Configuration** below. |
| `auth.py` / `users.py` / `bootstrap.py` | Accounts: login → session bearer, register-against-invite, password change, admin invites/disable, first-account bootstrap. Requests present a session bearer (`Authorization` / WS `?token=`), or the install token before any account exists; `deps.py` resolves the scoped `user_id`. |
| `crypto.py` | Encryption at rest: a server-held **master key** wraps each account's data-encryption key (DEK), which Fernet-encrypts that account's secrets. Install-era secrets (before the first account) are keyed by `OCTOPUS_AUTH_TOKEN`. A password only authenticates. |
| `models.py` | Pydantic request/response models + enums (`SessionStatus`, `MessageRole`, agent/schedule/connector/credential DTOs). |
| `session_manager.py` | Core turn engine. Owns in-memory `Session` objects, drives each turn through the **Harness**, persists + broadcasts events to WebSocket clients, runs tool-result forwarding, interactive questions, mid-turn interrupt, the per-session message queue, premature-exit auto-respawn, and large-prompt spill. |
| `harness/` | The single boundary for all model/runtime interaction (see below). Also normalizes **native sub-agents** ([`plans/native-subagents.md`](plans/native-subagents.md)): Claude Code's `system/task_*` events and Codex's `collab_tool_call` items collapse onto one `SubagentUpdate`, keyed on the spawning tool call's id, and `agents.subagents` renders to `--agents` so an Octopus agent can bring its own helpers. |
| `agent_manager.py` | Agent CRUD (the durable assistant definitions). |
| `agent_memory.py` | Per-agent native memory provisioning (`<agents_dir>/<id>/memory/`). |
| `turn_watch.py` | When an asked-for answer is final ([`plans/channels.md`](plans/channels.md) §2). An agent that asks another agent or its person is *owed* a reply, remembered by id until the turn carrying it begins; the answer is the end of the first turn that leaves nothing owed. One instance, on the `SessionManager`, used by `delegations.py` and `app_agent.py`. |
| `channels/` | What connects to Agents from outside ([`plans/channels.md`](plans/channels.md)): one core (`core.py`, `outbox.py`, `render.py`) and one contract (`contract.py`) for every tool, an adapter per tool in `adapters/`, and the suite each must pass (`conformance.py`). A message becomes an exchange in an ordinary session (`origin='channel'`); the answer is an outbox row before it is sent or read. |
| `delegations.py` | Agent-to-agent delegation manager ([`plans/agent-collaboration.md`](plans/agent-collaboration.md)) — `octox agents ask` (`/api/v1/delegations`) lets one agent spawn a child session under another agent, and `octox delegations follow-up` continues a prior delegation in the same child session. A child that ends its turn waiting on its own `octox ask` stays open until that answer's turn ends. Subscribes to the session-manager broadcast bus; on the child's terminal event (`result` / `error` / `question_request`) injects an `[agent-reply:…]` / `[agent-error:…]` / `[agent-question:…]` turn back into the parent. Owns cycle + depth-3 guards (with DB fallback for archived ancestors), single-inject idempotency, same-session follow-up reset, cascade-cancel of descendants, and child auto-archive after terminal delivery. |
| `scheduler.py` | `ScheduleRunner` — APScheduler runner for recurring prompts, **interval and cron**, fired per agent into fresh auto-archiving sessions. |
| `schedule_ai.py` | Natural-language `/schedule` parsing — turns "every weekday at 9am" into a cron/interval spec via the agent's own harness (backend-agnostic). |
| `database.py` | SQLite (`aiosqlite`, WAL, FK cascade, `busy_timeout`, `synchronous=NORMAL`). `_SCHEMA` defines all tables. Migrations are declared as data and applied through one guarded path that asks `PRAGMA table_info` first, so a genuine DDL failure raises instead of being swallowed; a `schema_migrations` ledger records what ran. Appends defer their commit but are bounded (~0.5 s / 32 rows), so a hard kill cannot lose a whole turn. |
| `jsonl_parser.py` / `jsonl_writer.py` | Read/write Claude Code JSONL session files for `octopus handoff` (import) and `octopus pull` (export → local `claude --resume`). |
| `applications.py` | **Applications** ([`plans/applications.md`](plans/applications.md)) — agent-built web apps. Owns the app directory under the owning account's workspace (`paths_for(user_id).applications`), the *build session* (a normal session with `origin='application'` whose working dir is the app dir), and a `building\|ready\|failed` status **derived** from whether the entrypoint exists when a build turn ends. Subscribes to the SessionManager broadcast bus (the DelegationManager pattern), so a change typed straight into the build session updates the badge too. Archive keeps row *and* files; the name index is live-only, so an archived name frees up. |
| `app_backends.py` | **Application backends** ([`plans/application-backends.md`](plans/application-backends.md)) — an executable `start.sh` at the app root IS the declaration; no manifest. Allocates a port, runs install/start with a **minimal** environment (never the server's, so Octopus credentials cannot leak into app code), waits for the port to accept, proxies `/apps/{id}/api/*`, reaps when idle. Three directories, three owners: `<slug>/` code (a rebuild rewrites it), `<slug>.data/` the app's own state (never touched), `<slug>.runtime/` installed deps (delete to force a clean reinstall). |
| `app_agent.py` | **Application↔agent conversations** ([`plans/app-agent-access.md`](plans/app-agent-access.md)) — a running app can hold a real conversation with an agent. A conversation is a session (`origin='app'`, `sessions.app_id`), so it resumes and is readable in the chat view. Mounted under the app's own path so its page reaches it relatively; its backend reaches it with a scoped token that opens exactly one app's surface. Converts session events into the vocabulary an app consumes (`delta`/`message`/`tool`/`question`/`done`/`error`), streamed as SSE. |
| `app_tools.py` | **App tools and live cards** ([`plans/app-tools-and-cards.md`](plans/app-tools-and-cards.md)) — an app declares `tools` in its `octopus.json`; `octox apps tools` lists them (one account's apps only), `octox apps call` (`/api/v1/apps/{app}/tools/{tool}`) checks the arguments against the declared JSON Schema and POSTs them to the app's backend with its scoped token, and the answer is text for the model plus an optional **card**: data in a closed vocabulary (`list`/`summary`/`media`/`progress`), never markup. A card lives in `app_cards`; its first version fixes its shape (so its height), and the app moves it on with `PUT /apps/{id}/octopus/cards/{card_id}` — version-checked (409), shape-checked (422), broadcast as `app_card_updated`, snapshot at `GET /api/sessions/{sid}/cards`. |
| `token_rotation.py` | **Rotating the access token** ([`plans/token-rotation.md`](plans/token-rotation.md)) — the install token is the credential clients present *and* the key for install-era secrets, so `POST /api/auth/rotate` re-keys those token-encrypted secrets, rewrites the env files, swaps the live setting, and drops the processes holding the old one — in an order where any failure leaves nothing changed. No restart. (Account secrets ride the per-user DEK hierarchy in `crypto.py`, not the token.) |
| `mcp_http.py` | **The connector MCP namespaces, served in-process** ([`plans/polish-2026-09.md`](plans/polish-2026-09.md) §4 B1) — each connector kind is mounted at `/mcp/<kind>` over streamable-HTTP instead of spawned as a stdio subprocess per session. Both CLIs build the tool name from the config key, which stays per-installation while the mount is per kind. Octopus's own namespaces retired in octo step 4 ([`plans/octo-cli.md`](plans/octo-cli.md) §8). |
| `mcp_identity.py` | Per-session scope for those namespaces, and the session bearer `octox` carries (`OCTO_TOKEN`). One HTTP endpoint serves every session, so identity travels with the request rather than in a spawn environment — derived, never stored, and rotated along with the access token. Claude passes it as a header, Codex as an env var it names; that asymmetry stops at the profile boundary. |
| `bg_tasks.py` | Cross-turn background shell tasks: spawn, stream capture (bounded), idle watchdog, cancel, persistence in `bg_tasks`. |
| `large_prompts.py` | Spills any synthesized prompt over ~100 KB to a file and hands the model a small `Read` pointer (avoids `E2BIG` on argv). |
| `attachments.py` / `file_viewer.py` | Per-session upload cache; working-dir-scoped file reads for the viewer. |
| `connector_manager.py` + `connectors/` | Connector framework (see below). |
| `credentials` (`oauth_login.py`, `oauth_providers.py`, `oauth_errors.py`, `codex_login.py`, `antigravity_login.py`) | Stored backend credentials: API keys, OAuth logins, Codex device-auth and Antigravity's Google sign-in, in-app. A directory credential (Codex, Antigravity) is a directory the CLI keeps its own token in; the harness says where and which file marks it signed in. |
| `tunnel.py` | `cloudflared tunnel --url` subprocess manager; parses the public URL, monitors, stops gracefully. |
| `notifiers/` | Notification destinations: a webhook when a session goes idle or an Agent tells its person; a browser on a device when an Agent asks its person or tells them something (`browser_push`, over `webpush.py`: VAPID, RFC 8291 encryption, `web/public/sw.js`; `docs/plans/browser-notifications.md`). |
| `agent_notify.py` | `octox notify` (`/api/v1/notifications`, [`plans/agent-notify.md`](plans/agent-notify.md)): whether a turn may tell its person — a conversation's may, a schedule's fire only while that schedule's `notify` switch is on, a delegate's / Channel's / app's never — the hourly cap, and the `agent_notifications` record the Schedules page's "last told you" is read from. |
| `fork_helpers.py` | Pure helpers for `/rewind`: git-anchor capture at turn-start, side-effect classification over parent rows, safe-revert preflight + git-stash execution. |
| `artifacts.py` + `routers/artifacts.py` | **Artifacts** ([`plans/apps-in-the-conversation.md`](plans/apps-in-the-conversation.md) §6, [`plans/artifacts-gallery-and-versions.md`](plans/artifacts-gallery-and-versions.md)) — an artifact is a *reference* to a file (in the session's working directory, or an upload), `UNIQUE (session_id, path)`, re-confined on every read. Three ways in: every upload, `octox artifacts publish`, and the viewer's "Save as artifact". Publishing changed bytes keeps a numbered version in `artifact_versions` (snapshots ≤25 MB, the newest 20 keep their bytes) that can be diffed and restored; thumbnails are made server-side with Pillow. |
| `bundled_apps.py` + `apps/` | **Applications that ship with Octopus** — source in the repo, read-only from the install; one row per account per app, made at startup and at account creation. Never built, never deleted while shipped; changed by **Fork** into an ordinary app. The **Artifacts** gallery, **AgentBoard** (the Ledger, live, in lanes) and **Usage**. |
| `usage/` + `db/usage.py` + `api_v1/usage.py` | **Usage** ([`plans/usage.md`](plans/usage.md)) — every turn's tokens as its engine reported them (`HarnessEvent.usage`, read by each parser), recorded per model with a list-price equivalent (`usage/pricing.py`; Claude's own `costUSD` difference where it gives one), and every engine's earlier history backfilled once from its own transcripts through the profile's `usage_history`. Read by `/api/v1/usage`, `octox usage` and the bundled Usage app, each person their own. |
| `app_manifest.py` | An app's `octopus.json`, read live and leniently: the pages an agent may link (`links`), how the app is told to navigate, and its declared `tools`. `normalize_target` keeps a link inside the app. |
| `file_kinds.py` | What a file is, for showing it: kind and MIME from its name, and a `Content-Disposition` that is `inline` only for raster images and PDF, so nothing a user or agent names runs on Octopus's origin. |
| `ledger.py` + `db/ledger.py` | **The Ledger** ([`plans/ledger-and-agentboard.md`](plans/ledger-and-agentboard.md)) — one item per session (state working / needs_you / idle / archived, the tail of the last reply, the head of the last prompt, files written, counts) and its timeline, written by `LedgerManager` from the broadcast bus. The bus callback only queues; one writer task folds batches into whole rows and backfills the sessions that predate it, so no turn waits on it. Which tool calls write which files is each `RuntimeProfile`'s `written_paths`. |
| `api_v1/` | **`/api/v1`, the interface layer** ([`plans/octo-cli.md`](plans/octo-cli.md) §7) — agents, sessions and transcripts, schedules, bg tasks, the Ledger, monitor. A session reads another agent's work only when its agent sees others and that agent shares (`Caller.may_read_agent`, on every read). Every route names exactly one scope through `require(scope)`; the `Caller` is a person (account bearer), the operator (install token, before accounts) or a session (its per-session bearer — reads across its account, writes only its own agent and session, write scopes only with the matching tool, refused once the session is not live). Keyset paging (≤200), long text capped inline and lifted with `full`. |
| `octo/` + `octo_env.py` | **`octox`**, the stdlib-only client for `/api/v1` (`server/octo/cli.py`, ~170 ms to start), and the shim `server/octo/bin/octo` that `child_env.agent_path` puts first on every agent's PATH. `octo_env(session_id, user_id)` is the session bearer + callback base laid under every turn's env and every bg task's. |
| `monitor/` | The metrics store (events + ~1/min samples, 30-day retention), the canned reports (`query.py`: overview, turns, errors, latency, connectors, schedules, resources, http) behind the bundled Monitor application (`apps/monitor/`, the operator's alone), `octopus monitor` and `octox monitor`, and `logbuffer.py` — an in-process ring of the server's own log (5,000 records, bearers redacted, the access log excluded). |
| `instance.py` + `routers/admin.py` | **The process as a release** ([`plans/deploy-pipeline.md`](plans/deploy-pipeline.md)) — which build it is (`release.json`), whether it is **passive** (a copy of the data: serves, starts nothing, refuses writes and turns) and whether it is **draining** (new work refused, work in flight finishes, due schedule fires deferred to `schedules.deferred_fire_at`). `/api/admin/{activity,drain}` is what EndlexAPI calls, with the deploy token only. |
| `runtime/` | **Where an account's work runs and its files and history live** ([`plans/runtime-providers.md`](plans/runtime-providers.md)) — the `Runtime` protocol (exec, confined file ops, `history_*`), `LocalRuntime` (this box; one history SQLite file per account), `ManagedRuntime` (ensure/release around every op), the provider conformance suite, and the wire protocol with `RemoteRuntime` and its reference server (`octopus runtime serve`). Every process and every file of an account's goes through it. |
| `cli.py` | `octopus serve` (`--tunnel`), `handoff`, `pull`, `monitor`, `history rollback\|drop-legacy`, `runtime serve`. |

### Harness layer (`server/harness/`)

The harness is the **only** place that talks to a model runtime. There is one
`Harness` class and one `HarnessRun` subprocess engine, configured by a
`RuntimeProfile` **value** per backend kind — *no per-framework subclasses*
(design: [`plans/harness-layer.md`](plans/harness-layer.md)).

| File | Purpose |
|---|---|
| `harness.py` | The `Harness` front door (one per backend kind). |
| `profile.py` | `RuntimeProfile` — the per-backend data record + small collaborators (argv builder, event parser, capability flags). Capabilities (e.g. native memory, premature-exit recovery) are derived from the profile. |
| `run.py` | `HarnessRun` — universal subprocess + JSONL stream engine (4 MiB line limit, graceful shutdown, PATH discovery incl. nvm). Three stdin modes: the prompt in argv (Codex), JSON lines on stdin (Claude), and `ACP`, a JSON-RPC conversation both ways (Antigravity) — opening the session, steering as a further prompt, cancel, permission requests answered by the agent's tool policy. |
| `acp.py` | The Agent Client Protocol, as a transport and nothing about any agent: the connection, the tool policy, the permission answer ([`plans/antigravity-backend.md`](plans/antigravity-backend.md)). |
| `assembly.py` | Shared per-turn assembly: the connector MCP entries, system-prompt composition (the `octox` guide from `octo_guide.py`, connectors blurb, memory blurb), working-dir absolutization. `octo_call.py` says which shell calls are `octox` commands. |
| `events.py` | Backend-neutral `HarnessEvent` DTOs (`text`, `thinking`, `tool_use`, `tool_result`, `question_request`, `result`, `error`, `session_started`). |
| `claude_code.py` | Claude profile — `claude --print --output-format=stream-json` argv, event normalization, JSONL transcript codec, `run_oneshot`. |
| `codex.py` | Codex profile — `codex exec --json` argv (per-turn `-c` TOML overrides for MCP), event normalization, `run_oneshot`. Runs exactly once per turn. |
| `antigravity.py` | Antigravity profile — `agy acp --gemini-dir <home>/.gemini`, agy's tools mapped onto Octopus's names (`Bash`, `Write`, `Edit`, `Read`, `WebSearch`, `mcp__*`, `Task`), its questions onto Octopus's, native `session/fork`, print-mode `run_oneshot`. Every spawn carries `AGY_CLI_DISABLE_AUTO_UPDATE=true`: agy otherwise rewrites its own executable. |
| `registry.py` | `get_harness(backend)` / `available_backends()` (a kind appears only when its CLI resolves on PATH; `claude-code` is always listed). |
| `login.py` | `LoginDriver` protocol for in-app credential login flows. |

### `octox`: how an agent reaches Octopus ([`plans/octo-cli.md`](plans/octo-cli.md) §8)

An agent reaches Octopus itself only through `octox`, a command on every turn's
PATH, signed in as the session (`OCTO_TOKEN` + `OCTO_API_BASE`, `octo_env.py`).
Each command is a call to `/api/v1`, where `Caller` checks it. What an agent may
*do* is its ten **capabilities** (`server/capabilities.py`, `agents.capabilities`),
each one `/api/v1` write scope — the last four its person's to grant, off for a
new Agent and on for Octo; reads need none and span the account through
`Caller.may_read_agent`. The turn's system prompt carries the `octox` guide for
exactly the capabilities the agent has (`harness/octo_guide.py`).

| Capability | Scope | Commands | What it does |
|---|---|---|---|
| `bg` | `bg:write` | `octox bg run/cancel` | Shell commands that run **across turns**; the result arrives as a `[bg-task-result]` turn. |
| `schedule` | `schedules:write` | `octox schedule create/update/delete` | The agent's **own** schedules; fires land in the asking conversation by default. Another agent is asked to schedule itself, through `octox agents ask`. Design: [`plans/schedule-tool.md`](plans/schedule-tool.md). |
| `delegate` | `delegations:write` | `octox agents ask`, `octox delegations follow-up/answer/cancel` | Agent-to-agent delegation in a child session under the other agent; its reply arrives as `[agent-reply:…]`, its questions as `[agent-question:…]`. Design: [`plans/agent-collaboration.md`](plans/agent-collaboration.md). |
| `ask` | `questions:write` | `octox ask`, `octox notify` | A multiple-choice form in front of the person; returns at once, and the answer arrives as a `[user-answer question=…]` turn. In a delegated child the question goes to the parent as `[agent-question:…]`. `octox notify` tells the person on their devices; in a schedule's run only while its switch is on (`plans/agent-notify.md`). |
| `artifacts` | `artifacts:write` | `octox artifacts publish` | Publish a file the agent made; the conversation draws it as a card. |
| `apps` | `apps:write` | `octox apps open`, `octox apps call`, `octox apps exec/restart/logs` | Link a page of one of the account's apps (opened in the side panel), and run the tools apps declare — text for the model and an optional live card. Work inside any of the person's apps but a bundled one: a command in its code or data directory, its backend restarted, its output read (`octo-cli.md` §8.13). Designs: [`plans/apps-in-the-conversation.md`](plans/apps-in-the-conversation.md), [`plans/app-tools-and-cards.md`](plans/app-tools-and-cards.md). |
| `skills` | `skills:write` | `octox skills write/propose` | The Agent's **own** skills: keep or change one it wrote, propose a change to one its person wrote; each change a card with Undo. Design: [`plans/skills.md`](plans/skills.md). Besides its own, every Agent is given the skills Octopus ships (the browser first), on until its person switches one off for it: [`plans/platform-skills.md`](plans/platform-skills.md). |
| `create_agents` | `agents:write` | `octox agents create` | A new Agent in the account, able to do no more than its maker; a card with Undo. Design: [`plans/octo-cli.md`](plans/octo-cli.md) §8.10. |
| `create_apps` | `applications:write` | `octox apps create`, `octox apps update` | A new application, copied from a directory of the session's own work (`--from`) or built from a brief; a card with Undo. A new version of one it made, its data kept and counted, its name, description or emoji changed (§8.12). Same design. |
| `act_for_you` | `person:act` | `octox api routes`, `octox api <method> <path>` | **Act for you in Octopus**: any of the person's own routes, as the person — all but signing in and its secrets, accounts, letting an outside app in, and their own answers and Confirms. One gate (`server/person_routes.py`) judges every agent bearer on those routes; without this capability a turn reaches none of them. Design: [`plans/octo-cli.md`](plans/octo-cli.md) §8.11. |

The conversation still draws its cards for these calls. They are shell
commands now, so the harness says which shell calls are `octox` and what they
asked (`harness/octo_call.py`, read with `octox`'s own parser after each
profile's `shell_command` unwraps its CLI's shell call) as `message.octo` —
on the live frame, and recomputed for every stored row on read. The SPA keys
its cards on that (`web/src/lib/octoCall.ts`), and on the old `mcp__*` names
for transcripts from before.

### Connector MCP servers (`server/mcp_servers/connectors/`)

MCP is for connectors only: outside services reached with an installation's
credentials. Each enabled installation adds one server to a turn, served
**in-process** at `/mcp/<kind>` over streamable-HTTP (`mcp_http.py`) with the
session and installation in a per-session bearer (`mcp_identity.py`) — not
spawned per session.

| Server | Tool(s) | Purpose |
|---|---|---|
| `connectors/github.py`, `gmail.py` | typed API tools | Built-in connector tools (see Connectors). |
| `connectors/remote.py` | whatever the server lists | Every custom Connector: an MCP server added by its address. Lists and calls its tools through the host (`remote_connectors.py`), so the credential never reaches a CLI ([`plans/mcp-apps-host.md`](plans/mcp-apps-host.md) §4). |
| `connectors/actions.py` | one tool per action of the installation's kind | Every kind with host-executed actions (EndlexAPI). Lists and runs them through the host route; for a `confirm` action, asks the user first ([`plans/endlexapi-connector.md`](plans/endlexapi-connector.md)). |
| `connectors/_shared.py` | — | Token fetch+cache, 401→reconnect, 32 KB truncation. |

### Connector system (`server/connectors/` + `connector_manager.py`)

Connectors give an agent OAuth-authorized access to third-party APIs as MCP
tools. Enablement is **agent-scoped**; setup is **browser-only** (paste the
OAuth client id/secret in the UI — no env edit, no restart). The OAuth redirect
URI is derived from the incoming request, so it's correct behind a tunnel.
Built-ins: **GitHub**, **Gmail**, **EndlexAPI**. A **custom Connector** is an MCP
server added by its address ([`plans/plugins.md`](plans/plugins.md) §2):
`connectors/discovery.py` reads its sign-in from the server itself,
`connectors/remote.py` holds the connections out, `connectors/egress.py` keeps
anyone but an admin from naming an address inside, and `remote_connectors.py`
joins them to the stored installation. See
[`connectors-setup.md`](connectors-setup.md) and [`plans/connectors.md`](plans/connectors.md).

Per-kind OAuth client creds live in `connector_oauth_clients`; installations in
`connector_installations` (+ split-secret `connector_installation_secrets`);
the agent↔installation join is `agent_connectors`; a custom Connector's server,
its sign-in and its tools in `connector_mcp_servers`. The manager handles install upsert, DB→env client-config
resolution, and server-side token refresh-on-near-expiry behind a per-install lock.

A kind may instead take **typed credentials** (`auth = "fields"`, stored as
`auth_type='api_key'`) and declare **host-executed actions**
(`ConnectorBase.actions`; EndlexAPI is the one so far). `connector_actions.py`
runs them with the decrypted credentials and holds the confirmation policy:
an agent's `confirm` action needs a host-worded question its user answered with
a click on Confirm; an application's page (`app_connectors`, enabled by the
owner) may run any action, its backend none that need confirming
([`plans/endlexapi-connector.md`](plans/endlexapi-connector.md)).

### Frontend (`web/src/`)

React 19 + TypeScript (strict) + Vite + zustand + Tailwind v4 + Radix.

| Area | Files |
|---|---|
| Shell & accounts | `App.tsx`, `SignIn.tsx` (sign-in / create-first-account), `SidebarAccount.tsx` (account row + menu), `AccountPage.tsx` (workspace roots, password, invites, people), `OctopusLogo.tsx`, `SettingsDialog.tsx` |
| Sidebar (two-level) | `SidebarAgents.tsx` (agents → their sessions), `SidebarApplications.tsx`, `SidebarManage.tsx` (Schedules / Connectors / Channels / Engines summary rows), `SidebarSectionHeader.tsx`, `SidebarEdgeToggle.tsx` (collapse), `SortablePins.tsx` (`@dnd-kit` pin reorder). Design: [`plans/console-redesign.md`](plans/console-redesign.md), [`plans/sidebar-pins.md`](plans/sidebar-pins.md) |
| Main-area pages (store `mainView`) | `AgentFormPage.tsx` (create/edit agent — prompt/model/backend/credential/tools/connectors/avatar via `EmojiPicker.tsx`), `ApplicationFormPage.tsx`, `SchedulesPage.tsx`, `ConnectorsPage.tsx`, `HarnessPage.tsx` (titled Engines), `ItemLibrary.tsx` (the **All** tab — every agent/app: pin / open / archive / restore), `PageHeader.tsx` (shared breadcrumb) |
| Chat | `ChatView.tsx` (virtualized via `react-virtuoso`; Enter-to-send, Esc-interrupt, queued-message badge, per-message "Fork from here"), `MessageBubble.tsx`, `StepsRow.tsx` + `lib/foldSteps.ts` (each run of an Agent's routine steps — commands, reads, edits — as one folded row; words, cards, Connector and sub-agent calls never fold), `MessageTime.tsx` (hover-for-time), `SlashCommandMenu.tsx` (`/schedule`, `/remember`, `/showme`, `/rewind`, `/fork`, `/model`, `/reset`), `ModelPickerDialog.tsx` (`/model`), `ForkDialog.tsx` (message picker + side-effect confirm + optional git-revert), `ArchivedSessionsDialog.tsx` |
| In-turn cards & tools | `FileViewerDialog.tsx` (`/showme`), `BgTaskChip.tsx` (bg task status), `QuestionPrompt.tsx` (ask form), `ToolApproval.tsx` (approval prompt), `AgentDelegationRequestCard.tsx` + `AgentDelegationEventCard.tsx` (delegation status + injected reply/question/error turns), `SubagentCard.tsx` (native sub-agents), `DataCard.tsx` (an app tool's card, four layouts, live by version), `ArtifactCard.tsx` (an artifact drawn by its kind — picture, document excerpt, code, table, page, PDF, file — and live: missing / edited) |
| Backends / creds / apps | `BackendPanel.tsx` (backend pick), `CredentialPicker.tsx`, `AppIcon.tsx`, `ApplicationView.tsx` (app iframe pane), `AppPanel.tsx` + `stores/panelStore.ts` (an app in the side panel beside the conversation, and its `octopus:v1:*` postMessage protocol), `AppLinkCard.tsx` (a linked app page in the chat), `AppConnectorsPanel.tsx` (an app's connectors) |
| State | `stores/sessionStore.ts`, `hooks/useWebSocket.ts`, `hooks/useViewportHeight.ts` |

## Data Flow

### Sending a message (Web UI)

```
ChatView → useWebSocket.sendMessage()
  → optimistic user message in store
  → ws: {"type":"send_message","session_id","content","attachment_ids":[]}

ws.py receives → asyncio.create_task(stream)
  → SessionManager.start_message(session_id, content)
    → large_prompts.spill_if_large(...)        (only if huge)
    → broadcast status: running
    → Harness.run() spawns the agent's backend CLI with injected MCP servers
      → streams HarnessEvents: assistant_text / tool_use / tool_result /
        question_request / result
      → each event is persisted (messages) and broadcast to clients
    → broadcast status: idle
```

### `/showme` — the in-app file viewer (browser only)

`/showme <reference>` is an **explicit user gesture** for opening a file in
the in-app viewer modal. ChatView intercepts it client-side, POSTs the raw
reference to `/api/sessions/{id}/showme/resolve`, and the resolver
(`server/showme_ai.py`) runs a one-shot model call (via the session's own
harness) that sees the last few messages of the conversation, returning JSON
with either `{"path"}` or `{"message"}`. On `path`, the client opens
`FileViewerDialog` directly — no model turn appears in the chat, no MCP tool
fires. The agent is **never** instructed to open the viewer on
its own: it can't tell whether anyone is at the screen.

### Questions & tool approval

`octox ask` POSTs questions to `/api/v1/questions` and returns at once;
SessionManager broadcasts a `question_request` (the Web UI renders
`QuestionPrompt`), and the answer is delivered to the model as a new turn,
`[user-answer question=<id>] …` (hidden in the transcript, where the answer
row shows instead). A connector's confirm-gated action asks the same way and
long-polls `GET /api/sessions/{id}/questions/{qid}/answer` (408 means ask
again; 410 withdrawn, 404 unknown, 503 the server is stopping). An unanswered
question auto-answers after `ask_user_question_timeout_seconds` so headless
scheduled sessions never wedge. A confirm is **withdrawn** when the turn that
asked ends — a CLI can give up on the call while the host still waits — and on
interrupt, archive or delete: its form leaves the page (`question_withdrawn`,
kept in the transcript with the reason) and a late answer confirms nothing. An
`octox ask` question outlives its turn by design. The process marks itself
stopping the moment SIGTERM arrives (`instance.watch_exit_signals`), before
uvicorn waits on open requests, so no long-poll can hold a release's stop. (Native CLI tool-approval also exists via
`PendingApproval` futures, but agents run with skip-permissions by default and
gate sensitive actions through `ask`/connector confirms instead.)

### Cross-turn background work

`octox bg run` spawns a detached shell task (`bg_tasks.py`) that survives across
turns; when it exits, Octopus injects a follow-up turn carrying the captured
output (spilled to a file first if large). An idle watchdog SIGTERMs tasks that
go silent after producing output. Details: [`post-mortems/2026-05-18-bg-pipeline-hardening.md`](post-mortems/2026-05-18-bg-pipeline-hardening.md).

## WebSocket protocol (`/ws`)

**Client → Server**

```json
{"type":"send_message","session_id":"…","content":"…","attachment_ids":[]}
{"type":"interrupt","session_id":"…"}
{"type":"answer_question","session_id":"…","question_id":"…","answers":[…]}
{"type":"approve_tool","session_id":"…","tool_use_id":"…"}
{"type":"deny_tool","session_id":"…","tool_use_id":"…","reason":"…"}
```

**Server → Client**

```json
{"type":"user_message","session_id":"…","content":"…","attachments":[…]}
{"type":"assistant_text","session_id":"…","content":"…"}
{"type":"tool_use","session_id":"…","tool":"Bash","input":{…},"tool_use_id":"…"}
{"type":"tool_result","session_id":"…","tool_use_id":"…","output":"…","is_error":false}
{"type":"question_request","session_id":"…","question_id":"…","questions":[…]}
{"type":"result","session_id":"…","cost":0.03,"turns":2,"duration_ms":5000,"is_error":false}
{"type":"status","session_id":"…","status":"idle|running|waiting_approval"}
{"type":"error","session_id":"…","message":"…"}
{"type":"queued|dequeued","session_id":"…"}
{"type":"session_archived|session_unarchived","session_id":"…"}
```

## REST API

All endpoints require `Authorization: Bearer <token>` — a per-account session
bearer, or the install token before the first account exists. Owned resources
are scoped to the caller's account; admin-only routes are marked below.

```
# Accounts & auth
GET                /api/auth/state                       # does this install have accounts yet?
POST               /api/auth/bootstrap                   # create the first account (install-token auth)
POST               /api/auth/login | /register | /logout # register uses an invite code
POST               /api/auth/password                    # change password (re-wraps the DEK)
GET                /api/auth/identity | /workspace
PUT                /api/auth/users/{id}/extra-roots      # admin: grant workspace roots
GET/POST/DELETE    /api/auth/invites[/{code}]            # admin: mint / list / revoke
GET                /api/auth/users                       # admin: list people
POST               /api/auth/users/{id}/disabled         # admin: disable / enable
POST               /api/auth/rotate                      # rotate the install token

# Agents — durable assistant definitions that own sessions and schedules
GET/POST           /api/agents
GET/PATCH/DELETE   /api/agents/{id}
POST               /api/agents/{id}/archive
GET                /api/agents/{id}/sessions
GET                /api/agents/{id}/schedules
GET/POST/.../DELETE/api/agents/{id}/connectors        # per-agent enablement

# Sessions + per-session sub-resources
GET/POST           /api/sessions
GET/DELETE         /api/sessions/{id}
POST               /api/sessions/import
POST               /api/sessions/{id}/reset            # clear stuck-busy state
POST               /api/sessions/{id}/archive | /unarchive
POST/GET           /api/sessions/{id}/attachments[/{aid}]
GET                /api/sessions/{id}/files[/meta]
POST               /api/sessions/{id}/showme/resolve      # /showme reference → path
POST/GET           /api/sessions/{id}/bg-tasks[/{tid}][/cancel]
GET/POST           /api/sessions/{id}/questions/{qid}/answer  # long-poll (connector confirms) · the form's answer
GET                /api/sessions/{id}/delegations           # the delegation cards
POST               /api/sessions/{id}/delegations/{did}/cancel  # stop a delegation (cascades to descendants)
POST               /api/sessions/{id}/fork                       # /rewind: fork conversation to a prior message
POST               /api/sessions/{id}/duplicate                  # /fork: filesystem copy onto a new working dir

# Schedules (interval + cron), credentials, connectors, notifiers
GET/POST           /api/schedules
GET/PATCH/DELETE   /api/schedules/{id}
GET/POST/PATCH/DELETE  /api/credentials/...            # + OAuth (Claude, Antigravity) + Codex login
GET                /api/connectors/catalog
PUT/DELETE         /api/connectors/{kind}/oauth-client
POST/GET/PATCH/DELETE /api/connectors[/{id}]
POST               /api/connectors/mcp                        # add one by its address
POST               /api/connectors/{id}/mcp/sign-in
GET/PUT            /api/connectors/{id}/mcp/tools             # PUT: which are off
POST               /api/connectors/{id}/mcp/check             # ask the server now
GET                /oauth/client.json                         # public: Octopus as a client
GET/POST/PATCH/DELETE  /api/notifiers[/{id}]
GET   /api/notifiers/push/key        POST /api/notifiers/push[/unsubscribe]   # this browser's notifications
GET/PUT            /api/preferences                # the person's time zone, reported by the browser

# Applications, and an app in the conversation
GET/POST           /api/applications
GET/PATCH/DELETE   /api/applications/{id}
POST               /api/applications/{id}/build | /fork | /archive | /unarchive | /pin | /unpin
GET                /api/applications/{id}/manifest
GET/PUT            /api/applications/{id}/connectors     # which connectors the app's page may use
GET                /apps/{id}/{path}                     # the app itself (bearer / ?token= / cookie)
ANY                /apps/{id}/api/{path}                 # proxied to the app's backend
GET/POST/DELETE    /apps/{id}/agent/...                  # the app's conversations with agents (SSE chat)
PUT                /apps/{id}/octopus/cards/{card_id}    # the app moves a live card on
GET                /api/sessions/{id}/cards              # live cards snapshot

# Artifacts
GET/POST           /api/artifacts                        # list (filter, search) · save a file as one
GET/DELETE         /api/artifacts/{id}
GET                /api/artifacts/{id}/content | /thumbnail | /versions
GET                /api/artifacts/{id}/versions/{n}/content | /thumbnail
POST               /api/artifacts/{id}/versions/{n}/restore

# Connector actions (host-executed, confirm-gated)
GET                /api/connectors/{id}/actions
POST               /api/connectors/{id}/actions/{name}[/confirmations]

# Monitor and the release pipeline
GET                /api/admin/activity                   # deploy token: what is in flight
POST               /api/admin/drain                      # deploy token: start / stop draining

# /api/v1 — the interface layer `octox` speaks (one scope per route)
GET                /api/v1/whoami
GET                /api/v1/agents[/{agent}]                         # agents:read
POST               /api/v1/agents                                   # agents:write (create_agents)
GET                /api/v1/sessions[/{id}] · /sessions/{id}/messages # sessions:read
GET/POST           /api/v1/schedules · GET/PATCH/DELETE /api/v1/schedules/{id}   # schedules:read / :write
GET/POST           /api/v1/bg · GET /api/v1/bg/{id} · POST /api/v1/bg/{id}/cancel  # bg:read / :write
GET                /api/v1/ledger[/{session_id}] · /ledger/{session_id}/events      # ledger:read
GET/POST           /api/v1/delegations[/{id}] · POST /{id}/follow-up | /cancel | /answer  # delegations:read / :write
POST               /api/v1/questions                                # questions:write
POST               /api/v1/notifications                            # questions:write
GET/POST           /api/v1/artifacts · GET /api/v1/artifacts/{id}   # artifacts:read / :write
GET                /api/v1/apps · /apps/{app}/tools · /apps/{app}/logs  # apps:read
POST               /api/v1/apps/{app}/open | /tools/{tool} | /exec | /restart  # apps:write
POST/PATCH         /api/v1/apps · /api/v1/apps/{app}                # applications:write (create_apps): make, update
GET/POST           /api/v1/skills[/{name}] · POST /api/v1/skills/proposals  # skills:read / :write
GET                /api/v1/channels                                 # channels:read
GET                /api/v1/routes                                   # person:read — the person's routes an Agent acting for them may call
GET/POST/PUT/PATCH/DELETE  /api/<anything but v1>                   # the person's routes; an agent only with act_for_you, never PERSON_ONLY (person_routes.py)
GET                /api/v1/monitor/server | /overview | /reports/{name} | /events | /samples | /logs  # monitor:read

GET                /api/backends                        # harnesses usable here
POST               /api/backends/health                 # check every CLI again (operator)
POST               /api/backends/{backend}/update       # hand a CLI's release to an agent (admin)
GET                /health
```

## Data model

`server/db/schema.py` `_SCHEMA` is authoritative; this is the conceptual map.
SQLite, WAL, foreign-key cascade; additive `ALTER`s go through idempotent
migrations (never re-create or duplicate the schema in docs).

- **`users`** + **`invites`** + **`auth_tokens`** — accounts (username, scrypt
  `password_hash`, `is_admin`, wrapped `dek_wrapped`), invite codes (use count +
  TTL), and hashed session bearers (`user_id`, `kind`, `expires_at`). Every
  owned table below carries a `user_id` (`agents`, `sessions`, `applications`,
  `backend_credentials`, `connector_installations`, `notifiers`, `preferences`); routers scope
  queries by it via `server/deps.py`. `user_id IS NULL` is the install-era
  (pre-account) owner. Design: [`plans/multi-tenancy.md`](plans/multi-tenancy.md).
- **`agents`** — durable assistant definition (prompt, model, backend,
  credential, `capabilities` — what it may do through `octox` — tool allow/deny,
  `is_system`, `archived`). Owns the rest. (`mcp_servers`, the built-in tool list
  capabilities replaced, is kept frozen so the previous release can still start.)
- **`sessions`** — one thread: `working_dir`, `claude_session_id` (backend
  resume id, name kept for back-compat), `agent_id`, `origin`
  (`user`|`schedule`|`delegation`|`fork`|`application`|`app`|`channel`), `backend`, `credential_id`,
  `archived`. Delegation rows additionally carry `parent_session_id`
  (the caller session, `ON DELETE SET NULL` — orphaning beats
  mass-delete) and `delegation_request` (the verbatim original prompt
  for UI display) — see [`plans/agent-collaboration.md`](plans/agent-collaboration.md) §4.
  Fork rows additionally carry `forked_from_session_id` (the session that was
  branched), `fork_after_seq` (last copied message seq; the rewound message
  is at seq+1 on the parent), `fork_needs_replay` (Codex: wrap history into
  first turn), `fork_metadata` (ephemeral: prefilled prompt + first-turn note,
  cleared after first result), `fork_revert_record` (durable: git-stash outcome
  and stash ref), and `fork_status` (`initializing`|`reverting`|`ready`) for
  crash recovery — see [`plans/session-rewind.md`](plans/session-rewind.md) §4 and
  [`plans/session-fork.md`](plans/session-fork.md).
- **Session history** — ordered messages per session (`role`, `type`,
  `content`, tool fields, `cost`, `attachments`, `created_at`), stored in the
  owning account's **runtime** (`runtime.history_*`; on `LocalRuntime`, one
  SQLite file per account), not in the main database. The legacy `messages`
  table is what history was migrated out of, kept as the rollback path
  (`octopus history rollback` / `drop-legacy`). User-message rows additionally
  record `git_head` and `git_status_clean` (captured at turn-start) so the fork
  safe-revert preflight can verify the working tree was clean at the branch point.
- **`schedules`** — recurring prompts owned by an agent: `interval_seconds`,
  `cron`+`timezone`, or a one-shot `run_at`; `recurrence_label`,
  `origin_session_id`, `enabled`, `last_run_at` + `last_run_session_id`, and
  `deferred_fire_at` (a fire owed by a drain).
- **`applications`** + **`app_connectors`** — agent-built and bundled apps
  (`bundled` = the shipped slug), pin state, archive; and which connectors an
  app's page may use. **`app_cards`** — the latest version of each live card an
  app tool returned (its first version fixes its shape).
- **`artifacts`** + **`artifact_versions`** — published files, one per
  `(session_id, path)`, and their numbered versions (sha256, size, where the
  snapshot's bytes are, if still kept).
- **`backend_credentials`** + **`credential_secrets`** — credential metadata and
  its secret, stored split; the secret is Fernet-encrypted under the owning
  account's DEK (install-era rows under the access token); refresh/`needs_reconnect` lifecycle.
- **`connector_installations`** + **`connector_installation_secrets`**,
  **`agent_connectors`**, **`connector_oauth_clients`**, **`connector_mcp_servers`** —
  the connector tables (see Connector system).
- **`notifiers`** — notification destinations.
- **`preferences`** — one row per person: the time zone their browser reports,
  which an unnamed schedule zone defaults to
  ([`plans/schedule-tool.md`](plans/schedule-tool.md) §10).
- **`bg_tasks`** — cross-turn background task state (`status`, `exit_code`,
  captured stdio, timestamps).

## Memory

Each agent gets one canonical markdown dir, `<agents_dir>/<id>/memory/`, shared
by both backends (design: [`plans/memory.md`](plans/memory.md)):

- **Claude Code** points its auto-memory there via the
  `CLAUDE_COWORK_MEMORY_PATH_OVERRIDE` env var — **not** `CLAUDE_CONFIG_DIR`, so
  auth and `--resume` transcripts are untouched.
- **Codex** has no usable native memory in headless `exec`, so the dir is named
  in an injected `developer_instructions` blurb and the model reads/writes it
  with ordinary file tools. `CODEX_HOME` is untouched.

Memory is decoupled from both harnesses' config/auth dirs. The dir is
provisioned on agent create, kept on archive, removed on hard delete.

## Configuration (`OCTOPUS_*`)

| Setting | Default | Purpose |
|---|---|---|
| `auth_token` | `changeme` | The **install token**: pre-account API/WS auth, and the Fernet key for install-era secrets. Per-account requests use a session bearer instead. |
| `master_key` / `master_key_file` | — / `~/.octopus/master.key` | Wraps each account's DEK. Hand it in from a secret manager, or let the server create one on first boot. |
| `users_root` | `~/.octopus/users` | One directory per account (`<id>/` → workspace, agent memory, applications, uploads). |
| `max_concurrent_turns_per_user` | `4` | Per-account cap on simultaneously running turns (`0` disables). |
| `host` / `port` | `0.0.0.0` / `8000` | Bind address. |
| `default_working_dir` | `.` | Workspace base for the install-era (no-account) owner; accounts work under `users_root/<id>/`. |
| `db_path` | `octopus.db` | SQLite file. |
| `attachments_dir` / `large_prompts_dir` / `agents_dir` / `codex_home_dir` / `antigravity_home_dir` | under `~/.octopus/` | Upload cache · large-prompt spill · agent memory roots · per-credential Codex auth · per-credential Antigravity home. |
| `data_dir` | — | Puts every path setting not given explicitly under one directory (how the Docker image is laid out). |
| `passive` | `false` | Serve a copy of the data: start nothing, refuse writes and turns (a release's preflight, the mirror). |
| `deploy_token_file` | — | The token `/api/admin/*` accepts (EndlexAPI's). |
| `runtime_provider` | `local` | Where accounts' work runs: `local`, `remote`, or `package.module:Class`. |
| `enable_tunnel` | `false` | Start a Cloudflare Tunnel. |
| `ask_user_question_timeout_seconds` | `1800` | Auto-answer an unanswered question (so headless sessions don't wedge). |
| `public_base_url` | computed | Stable public host for connector OAuth redirect URIs (tunnel). |
| `gmail_/github_oauth_client_id`/`_secret` | — | Optional env fallback for connector OAuth clients (in-app config takes precedence). |

## Key design decisions

- **One harness, profiles not subclasses.** All model interaction goes through a
  single `Harness` + `HarnessRun` engine parameterized by a `RuntimeProfile`
  value per backend. Adding a backend is a new profile, not a new class tree.
- **CLIs, not an SDK.** Octopus spawns `claude --print` / `codex exec --json`
  / `agy acp` and speaks their protocols itself (`harness/run.py`), so there's no
  `claude-code-sdk` dependency and behavior tracks the CLIs directly.
- **Agent-centric data model.** Sessions and schedules hang off an agent; `SessionManager` reads agent config live each turn, so edits
  take effect on the next turn without restart.
- **Single-port, same-origin.** API + SPA on one port; the client derives all
  URLs from `window.location`, so tunnels/proxies/HTTPS work with zero config.
- **`octox` is the one internal interface.** Everything an agent does inside
  Octopus is an `octox` command over `/api/v1`, checked in one place
  (`Caller`), the same on every CLI; MCP is left to connectors.
- **`octox ask` over permission prompts.** Structured questions are a UI form
  whose answer arrives as a turn, with an auto-answer timeout — robust for
  headless scheduled sessions where no human may be watching.
- **Session branching — two commands.** `/rewind` forks a
  conversation to any prior user message; the harness layer owns the per-backend
  resume strategy (both Claude and Codex use HISTORY_REPLAY: wrap the truncated
  transcript into the first turn's user-message channel; turn 2+ resumes natively).
  `/fork [name]` duplicates the current session onto an independent full copy of
  the working directory using a native transcript copy (Claude: copy the JSONL
  and rewrite session id + cwd; Codex: copy the rollout file) so the fork resumes
  with genuine context. Both commands produce `origin='fork'` session rows with a
  `forked_from_session_id` pointer; the sidebar builds a disclosure tree from this
  DAG. File revert on `/rewind` uses `git stash` gated on a strict preflight (clean
  tree at branch point, matching HEAD, only agent-touched files dirty). Designs:
  [`plans/session-rewind.md`](plans/session-rewind.md) and
  [`plans/session-fork.md`](plans/session-fork.md).
- **Per-turn safety net.** Every harness turn runs with a configurable idle
  timeout (`turn_idle_timeout_seconds`, default 300 s) and an overall cap
  (`turn_max_seconds`, default 7200 s). The child subprocess is spawned in its
  own process group (`start_new_session=True`) so `stop()` kills the whole
  group, not just the direct child. A timed-out turn surfaces a `turn_timeout`
  error and never enters premature-exit recovery or transient retry. Design:
  [`plans/turn-safety.md`](plans/turn-safety.md).
- **Three-tier failed-turn disposition.** After a turn fails, the run loop
  classifies the error: (1) auth-credential rejection (401/revoked/expired) →
  flag the bound credential `needs_reconnect` and stop — re-auth won't fix
  itself; (2) transient backend error (5xx/overloaded/dropped stream) →
  bounded exponential retry (max 2, resumes from captured session id when
  output was already streamed); (3) everything else (quota/credit/billing) →
  surface as-is. Classifiers are backend-declared pattern sets in
  `RuntimeProfile`. Designs: [`plans/harness-credential-reauth.md`](plans/harness-credential-reauth.md)
  and [`plans/harness-transient-retry.md`](plans/harness-transient-retry.md).
- **Hardened bg pipeline.** Large prompts spill to a file (`E2BIG` guard),
  premature CLI exit after a tool use auto-respawns once, and an idle watchdog
  reaps silent bg tasks. See [`post-mortems/2026-05-18-bg-pipeline-hardening.md`](post-mortems/2026-05-18-bg-pipeline-hardening.md).
- **Secrets split + encrypted.** Credential/connector secrets live in dedicated
  `*_secrets` tables, Fernet-encrypted under the owning account's DEK (a
  master-wrapped per-user key; install-era secrets under the access token), read
  only by the in-process MCP namespace at tool-call time.
- **Schema evolves additively.** New tables go in `_SCHEMA`; column changes go
  through idempotent migrations — never an in-place destructive change.
- **One interface layer for data.** Agents, people and (next) applications
  reach Octopus's data through `/api/v1` and its client `octox`, not each through
  its own private route or the database. A route names one scope; the caller is
  resolved once (`api_v1/caller.py`); a session's bearer is what an agent's
  shell already holds, so no agent ever needs a credential of its own to read
  what its account owns. Design: [`plans/octo-cli.md`](plans/octo-cli.md).
- **Releases are images, verified before traffic moves.** The gates run inside
  the image build; a candidate runs passive on a snapshot before it may go live;
  going live drains in-flight work first, and the previous release stays up as a
  passive mirror. Design: [`plans/deploy-pipeline.md`](plans/deploy-pipeline.md).

## Running

```bash
# Production (single command)
cd web && bun run build && cd ..    # build the SPA (once)
octopus serve                       # API + UI on :8000
octopus serve --tunnel              # + public HTTPS via Cloudflare Tunnel

# Development (hot reload)
.venv/bin/uvicorn server.main:app --host 0.0.0.0 --port 8000 --reload   # backend
cd web && bun dev                                                        # frontend :5173

# CLI
octopus handoff [--session-id ID] [--name N]   # import a local Claude Code session
octopus pull SESSION_ID [--cwd DIR]            # export a session to local JSONL
octopus monitor [REPORT] [--window 24h]        # what the server recorded
octopus history rollback | drop-legacy         # session history: back to / done with the legacy table
octopus runtime serve [--host H]               # serve this box as a remote runtime

# octox — the /api/v1 client (an agent's turn is already signed in)
octox login --base URL | whoami | agents | sessions | schedule | bg | ledger | monitor | health
```

## Tech stack

- **Backend**: Python 3.12 · FastAPI · uvicorn · pydantic-settings · aiosqlite
  (WAL) · APScheduler · cryptography (Fernet) · MCP namespaces served in-process
  (streamable-HTTP) · httpx.
- **Model runtime**: `claude` + `codex` (stream-JSON) and `agy` (ACP) CLI subprocesses via the
  harness layer — no `claude-code-sdk`.
- **Frontend**: React 19 · TypeScript (strict) · Vite · zustand · Tailwind v4 ·
  Radix · react-markdown · react-virtuoso.
- **Tunnel**: Cloudflare Tunnel (optional, `cloudflared`).

## Tests

```bash
.venv/bin/pytest -m "not real"    # 2,417 backend, hermetic (no CLI, no network)
.venv/bin/pytest -m real          # 65 that drive a live model (needs a signed-in claude / codex / agy)
cd web && bun run test            # 525 frontend unit (vitest)
cd web && bun run typecheck       # TypeScript check (tsc -b)
cd web && bun run test:e2e        # 143 Playwright e2e (98 fast UI-only + 45 real-CLI @llm)
```
