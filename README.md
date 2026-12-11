# Octopus

**Octopus is a personal agent platform.** It turns **Claude Code** and **Codex**
into durable, always-on AI agents that run on your own machine and work for you
around the clock — reachable from your phone or any browser.

One install can serve more than one person. Each **account** is a completely
separate Octopus — its own agents, sessions, applications, credentials, memory,
and a workspace it cannot see out of — so a household or a few trusted people
share the machine without sharing anything else. Signup is invite-only, and the
first account (created with the install's own token) is the admin who mints the
invites. It stays a *personal* product either way: there is no cross-account
collaboration, no shared team space — just several private ones side by side.

Each agent keeps its own persistent setup (prompt, model, tools, schedules,
connectors), keeps work running in the background across turns, and can reach
real third-party APIs. Octopus drives the `claude` / `codex` CLIs directly via
their stream protocols, so there's **no extra API cost** — it uses your existing
Claude and ChatGPT subscriptions (or an API key you attach).

## How It Works

```
Phone / Browser
  → REST + WebSocket → FastAPI (web UI + API on one port)
      → Agent  (durable: prompt · model · credential · tool policy · connectors)
          → backend:  Claude Code   or   Codex      (local CLI subprocess, stream-json)
          → `octox`:    how it reaches Octopus — bg · schedule · agents · ask ·
                       artifacts · apps · reads — over /api/v1, from its own shell
                       (every turn carries its session's bearer and the server URL)
          → MCP tools: connectors only (served in-process at /mcp/<kind>)
```

## Features

- **Agents** — Each agent is a durable assistant with its own system prompt,
  model, credential, tool policy, and connectors. Agents own their sessions,
  and schedules; edit an agent and its open sessions pick up
  the change on the next turn. The sidebar is two-pane: pick an agent, see its
  sessions.
- **Two backends** — Run an agent on **Claude Code** or **Codex**, selectable
  per session. Same chat UX, schedules, and in-app tools either way.
- **Connectors** — Give agents OAuth access to third-party APIs as tools, set
  up entirely from the browser: built-in **GitHub** and **Gmail**, or a **custom**
  Connector: any MCP server, by its address. Enabled per agent; client config +
  tokens encrypted at rest; the OAuth redirect URI is derived from your request
  so it works behind a tunnel. A connector can instead take typed credentials
  and run **actions on the host** — the **EndlexAPI** connector deploys,
  switches and rolls back sites — where an action marked `confirm` runs only
  after its user clicks Confirm on a question Octopus words itself.
  ([setup guide](docs/connectors-setup.md))
- **Credentials** — Store backend API keys / OAuth logins in-app, encrypted at
  rest (Fernet, under your account's key), and attach them per agent; falls back
  to the CLI's own login (`claude login` / `codex login`) when none is attached.
- **Accounts & isolation** — Multiple people on one install, each fully
  isolated. Accounts sign in with a username + password (scrypt-hashed);
  signup is **invite-only** (admins mint codes with a use count and TTL). Every
  owned row — sessions, agents, applications, credentials, connectors, schedules
  — carries a `user_id`, so one account never sees another's data, and each
  account's secrets are encrypted under a **per-user key** so even the database
  can't cross the line. A session's working directory is **confined** to the
  account's own workspace (a relative path means "inside my workspace"; admins
  can grant extra roots), and each account gets its own concurrency quota.
  Admin surface: invites, disable/enable people, operator-only Monitor. Before
  the first account exists the install runs on its **install token**; creating
  that first account adopts whatever is already there.
  Design: [`docs/plans/multi-tenancy.md`](docs/plans/multi-tenancy.md).
- **Run from anywhere** — One command serves the API and web UI on a single
  port; reach it from any browser or phone. `octopus serve --tunnel` gives
  instant public HTTPS via Cloudflare Tunnel. Session-bearer auth that a browser
  or phone remembers for 30 days; HTTPS/WSS behind tunnels and reverse proxies.
- **Background & scheduled work** — Agents fire off shell commands that run in
  the background **across turns** (the result arrives as a follow-up turn), and
  recurring scheduled prompts run per agent into fresh, auto-archiving sessions.
- **Agent-to-agent collaboration** — One agent can delegate to another by
  name: "ask Vera to review this file" spawns Vera in her own session
  under her own agent config (credentials, memory, tools, even a different
  backend — `claude-code` agent can delegate to a `codex` agent), and her
  reply lands back in the caller's session as a follow-up turn. The
  model:
  - **The principal-chain rule.** Every session has exactly one *caller*
    (the human for root sessions, the parent agent's session for
    delegations). Questions and replies always travel one hop — to the
    caller. If Vera doesn't know something, she asks her caller; if the
    caller is another agent and *it* doesn't know, it asks *its* caller;
    only the top of the chain (the human) ever sees a question that
    propagated all the way up.
  - **Async by default**, like background tasks. The model runs
    `octox agents ask`, gets a `delegation_id` immediately, ends its
    turn; the reply (`[agent-reply:Vera …]`) arrives as a new turn when
    Vera finishes. Multiple delegations in flight at once give you
    parallel fan-out for free.
  - **Same-session follow-ups** for iteration. `octox delegations follow-up`
    with a prior `delegation_id` continues that child session, so the delegated
    agent keeps her own transcript for review rounds instead of starting
    cold.
  - **Cascade-cancel + nested chains.** Octo → Vera → Pete is supported
    (depth-3 cap with cycle detection); cancelling Vera also cancels
    Pete. Chat UI renders three card types — the in-flight delegation,
    the reply when it lands, and a question that travelled back to you
    — and the sidebar surfaces hidden delegation sessions on demand.
  - Design: [`docs/plans/agent-collaboration.md`](docs/plans/agent-collaboration.md).
- **What an agent can do** — six capabilities, each switched on or off on the
  agent's page, each an `octox` command in its shell: a **background runner**
  (`octox bg run`), its own **schedules** (`octox schedule create` — an agent sets
  itself a reminder or a recurring job, and asks another agent to schedule
  itself), the agent-to-agent **delegation** above (`octox agents ask`), a
  structured **ask-the-user** form whose answer comes back as a turn (`octox
  ask`), **artifacts** (publish something it made for you to look at) and
  **apps** (link a page of one of your Applications into the conversation, or
  call a tool an app declares). The conversation draws the same cards for
  them as ever. Each enabled connector adds its own MCP tools.
- **`octox` — one way in to your data** — A small command-line client over a
  versioned API (`/api/v1`): agents, sessions and their transcripts, schedules,
  background tasks, delegations, questions, artifacts, apps, the Ledger, and
  the Monitor — the raw events and samples behind it and the server's own log.
  It is the only way an agent reaches Octopus itself. Every agent turn and background task carries its
  session's identity, so an agent just runs `octox whoami`, `octox sessions read
  <id> --tail 20` or `octox monitor report latency` in its shell; a person runs
  `octox login` once. Every route names one permission: a session reads across
  its account but acts only from its own session and on its own agent's
  schedules, only with the matching capability, and its bearer dies with the
  session; the Monitor is admin-only. JSON by default, `--human` for tables.
  Design: [`docs/plans/octo-cli.md`](docs/plans/octo-cli.md) §7–§8.
- **The Ledger and AgentBoard — every Agent's work in one place** — The system
  keeps one record per session — what it is, whether it is working, waiting on
  you or idle, what it last did, which files it wrote, and a timeline — written
  from what actually happens, never by a model, and never on a turn's path. An
  agent reads it when its task may overlap with another session's (`octox ledger
  list`, its own Agent's by default, `--all-agents` for every one); nothing is
  pushed into a turn. The bundled **AgentBoard** app shows it to you live, in
  lanes: Needs you, Working, Recent, Archived. Two settings per agent decide who
  may read whose work — *Sees other Agents' work* and *Shares its work with
  other Agents*, both on by default — and they hold for every `/api/v1` read,
  transcripts included, not only the Ledger.
  Design: [`docs/plans/ledger-and-agentboard.md`](docs/plans/ledger-and-agentboard.md).
- **In-app file viewer** — `/showme <reference>` opens a file from the
  session's working directory in a browser modal — markdown rendered,
  images/PDFs inline, code highlighted. Exact paths short-circuit (no
  model call); fuzzy references like `the readme` are resolved by a
  one-shot model call that reads recent conversation. Browser-only by
  design — the agent never opens files on its own, since it can't tell
  whether anyone is at the screen.
- **Built for long sessions** — Real-time WebSocket streaming with collapsible
  tool blocks; work keeps running if the browser disconnects and re-syncs on
  reconnect (with a `POST /api/sessions/{id}/reset` escape hatch); mid-turn
  interrupt (Esc) + message queue; virtualized, lazy-loaded chat that stays
  light on thousand-message sessions.
- **Session branching** — Two commands for exploring alternatives without
  losing context:
  - **`/rewind`** — rewind a conversation to any prior user message and
    re-issue it (edited, redone, or replaced). A sidebar tree shows branches; a
    confirm popover discloses side effects (file edits, bg tasks, irreversible
    tool calls) and optionally reverts file edits via `git stash` when the
    working tree is clean. Design:
    [`docs/plans/session-rewind.md`](docs/plans/session-rewind.md).
  - **`/fork [name]`** — duplicate the **current** session onto an independent
    full copy of its working directory, leaving the original untouched. The fork
    resumes the real conversation history (native transcript copy), so the model
    sees full context. Design:
    [`docs/plans/session-fork.md`](docs/plans/session-fork.md).
- **Applications** — Ask an agent to build you a web app and it lands in the
  sidebar. Describe what you want, pick the agent, and it writes a
  self-contained static site into a directory Octopus owns inside your account's
  workspace; the moment the entry page exists, the app
  renders in the main pane like a browser tab. Ask for changes right from that
  pane — each request is another turn in the same build session, so the agent
  keeps its context and the frame reloads itself when the rebuild lands. An app
  that needs a server gets one: drop an executable `start.sh` at its root and
  Octopus allocates a port, runs it, proxies `/apps/{id}/api/*` to it and stops
  it when idle — with the app's own state in a directory a rebuild never
  touches. A running app can also hold conversations with your agents through
  its own scoped token.
  Design: [`docs/plans/applications.md`](docs/plans/applications.md),
  [`application-backends.md`](docs/plans/application-backends.md),
  [`app-agent-access.md`](docs/plans/app-agent-access.md).
- **Apps in the conversation** — An agent can link a page of one of your apps
  into the chat, and the app opens **beside the conversation** (a sheet on a
  phone) at that page. An app can declare **tools** in its `octopus.json`; an
  agent calls them like any other tool, and the answer can carry a **live
  card** — a list, summary, picture or progress bar drawn by Octopus, never
  markup — that the app's backend keeps updating after the turn ends. Some apps
  **ship with Octopus** (every account gets them; fork one to change it).
  Design: [`docs/plans/apps-in-the-conversation.md`](docs/plans/apps-in-the-conversation.md),
  [`app-tools-and-cards.md`](docs/plans/app-tools-and-cards.md).
- **Artifacts** — What an agent makes for you to look at — a report, a chart, a
  page, a PDF, a table — it publishes as an artifact: a card in the conversation
  drawn by kind (thumbnail, excerpt, first PDF page, table corner) that opens
  beside the chat. Every upload is one too, and the viewer can save any file as
  one. The bundled **Artifacts** app is the gallery: filter, search, and open
  each one in a real viewer (HTML only in a sandboxed frame). An artifact is a
  reference to the file, not a copy, and publishing it again keeps a numbered
  **version** you can diff and restore.
  Design: [`docs/plans/artifacts-gallery-and-versions.md`](docs/plans/artifacts-gallery-and-versions.md).
- **Per-agent memory** — Each agent has its own memory directory that both
  harnesses write to and read back across sessions, so an agent accumulates what
  it learned about your setup instead of starting cold every time. Claude's
  native auto-memory is pointed at it; Codex is told where it is. Auth and
  `--resume` transcripts are untouched by this.
  Design: [`docs/plans/memory.md`](docs/plans/memory.md).
- **Native sub-agents, surfaced** — When a model spawns its own helpers
  (Claude Code's `Task`, Codex's `spawn_agent`), the run shows up as a live card
  with status and token counts rather than a tool call that sits there. An
  Octopus agent can also bring its own named sub-agents.
  Design: [`docs/plans/native-subagents.md`](docs/plans/native-subagents.md).
- **Monitor** — A page for what the system actually did: request and turn
  counts, error rates, latency by route, per-process memory (PSS, so shared
  pages are not counted twice), database and WAL size. Sampled continuously,
  kept 30 days, and an empty section says "nothing recorded" rather than
  rendering blank — a blank panel reads as a clean bill of health. Through
  `octox monitor` the raw events and samples are queryable too, and so is the
  server's own log, kept in memory — so checking on the server needs neither a
  database shell nor journald.
- **Releases** — Octopus ships as a Docker image built by
  [EndlexAPI](https://github.com/archeryue/EndlexAPI); the hermetic tests,
  vitest and the type check run *inside* the build, so no image exists for a
  commit that fails them. A candidate is started **passive** on a snapshot of
  the live data (it serves, but starts nothing and refuses writes) before it may
  go live; going live **drains** first — new work is refused, work in flight
  finishes, due schedules are owed rather than lost — then swaps the container
  in about ten seconds. The previous release keeps running as a passive mirror.
  Design: [`docs/plans/deploy-pipeline.md`](docs/plans/deploy-pipeline.md).
- **Runtimes** — Everything Octopus runs or keeps for an account — agent turns,
  background tasks, app backends, its files, its session history — goes through
  one `Runtime` interface. The default runs on this machine; a runtime on
  another machine speaks a small wire protocol (`octopus runtime serve` is the
  reference server).
  Design: [`docs/plans/runtime-providers.md`](docs/plans/runtime-providers.md).
- **Encryption at rest** — Secrets ride a key hierarchy: a server-held **master
  key** wraps each account's data-encryption key (DEK), which encrypts that
  account's credentials and connector tokens. A password only authenticates —
  changing it re-wraps just that account's DEK, and dropping the DEK
  crypto-shreds the account (its ciphertext becomes noise). Install-era secrets,
  from before the first account, are keyed by the access token instead.
- **Token rotation** — The access token is the credential clients present *and*
  the key for those install-era secrets, so changing it is one operation from
  Settings (`POST /api/auth/rotate`), with no restart and nothing to edit by
  hand: editing `.env` yourself changes what the server checks while leaving
  those secrets keyed to a token nobody has. Rotation re-keys them, rewrites the
  env files, swaps the live setting, drops the processes carrying the old token,
  and hands the new one to tabs already open.
  Design: [`docs/plans/token-rotation.md`](docs/plans/token-rotation.md).
- **Local handoff** — `octopus handoff` imports local Claude Code sessions;
  `octopus pull` exports a session as JSONL for local `claude --resume`.
- **Persistence** — SQLite (WAL, batched commits per turn); accounts, invites,
  sessions, agents, credentials, connectors, schedules, applications and
  artifacts survive restarts. Session history lives in each account's runtime
  (one SQLite file per account on the default runtime).

## Quick Start

```bash
# Clone and set up
git clone https://github.com/archeryue/Octopus.git && cd Octopus
python3 -m venv .venv && .venv/bin/pip install -e "."
cp .env.example .env          # edit OCTOPUS_AUTH_TOKEN

# Build the frontend (the server serves web/dist/)
cd web && bun install && bun run build && cd ..

# Run (API + UI on port 8000)
octopus serve
```

Open `http://localhost:8000` and enter the install token from your `.env`. On a
fresh install that first token gets you to **Create the first account** —
pick a username and password, and that account becomes the admin (it also
adopts any agents/sessions already on disk). From then on you sign in with that
username and password, and the admin mints **invite codes** for anyone else who
should have their own account. Then pick the default **Octo** agent, create a
session, and start chatting. For phone access, `octopus serve --tunnel` gives
you a public HTTPS URL.

Auth for the agent's backend uses your existing CLI login (`claude login` /
`codex login`) by default — or add an API key under **Credentials** and attach
it to an agent.

From a terminal, `octox login --base http://localhost:8000` signs you in to the
same data (see [`octox`](#octo) below); inside an agent's turn it is already
signed in.

### Development mode

```bash
# Terminal 1 — backend (hot-reload)
.venv/bin/uvicorn server.main:app --host 0.0.0.0 --port 8000 --reload

# Terminal 2 — frontend (Vite proxies /api + /ws to the backend)
cd web && bun dev
```

Open `http://localhost:5173` for the hot-reloading dev server.

## CLI

```bash
octopus serve                  # Start server (API + UI on port 8000)
octopus serve --tunnel         # ... with a public Cloudflare Tunnel (HTTPS)
octopus handoff                # Import a local Claude Code session
octopus pull <session-id>      # Export an Octopus session as local JSONL
octopus monitor [report]       # What the server recorded: overview, turns, errors, latency, …
octopus history rollback       # Move session history back to the legacy table (or drop-legacy)
octopus runtime serve          # Serve this box as a runtime over the wire protocol
```

### `octox`

`octox` is the client for `/api/v1` — standard library only, so it starts in
about 170 ms. JSON by default, `--human` for tables; `--limit`, `--cursor` and
`--all` page any list; exit codes say what went wrong (2 usage, 3 not found,
4 not allowed, 5 unreachable).

```bash
octox login --base https://your-octopus   # once, from a terminal (an agent's turn needs no login)
octox whoami                              # who this bearer is, and what it may do
octox agents list | sessions list --agent Octo | sessions read <id> --tail 20
octox schedule list | create --prompt "…" --cron "0 9 * * 1-5" | update <id> --disable | delete <id>
octox bg run "pytest -q" | bg list | bg show <id> | bg cancel <id>
octox ledger list --active | list --all-agents --window 7d | show <session> | events <session>
octox monitor server | overview --window 24h | report latency
octox monitor events --failed --exclude-route '/mcp/*' | samples --metric server_pss_mb | logs --level warning
octox health --base https://bak.example    # is an instance up? (no sign-in)
```

## Tech Stack

**Backend**: Python 3.12 · FastAPI · `claude` + `codex` CLI subprocesses ·
aiosqlite · APScheduler · cryptography (Fernet) · `octox` over `/api/v1` ·
connector MCP namespaces served
in-process over streamable-HTTP
**Frontend**: React 19 · TypeScript (strict) · Vite · zustand · Tailwind v4 · Radix

## Testing

```bash
./scripts/check.sh                # every gate: ruff · mypy · pytest · eslint · vitest · tsc · contracts · docs index

.venv/bin/pytest -m "not real"    # 2,718 backend tests, hermetic — no CLI, no network, ~2 min
.venv/bin/pytest -m real          # the 43 that drive a live model (needs a signed-in claude / codex)
cd web && bun run test            # 491 frontend unit tests (vitest)
cd web && bun run typecheck       # TypeScript check (tsc -b across the project)
cd web && bun run test:e2e        # 137 Playwright tests in a real browser
cd web && bun run test:e2e:fast   # ... the 93 that need no model (~80s)
cd web && bun run test:e2e:llm    # ... the 44 that drive real Claude / Codex turns (~5 min)
```

The real-CLI tier is selected by marker rather than by filename, so a plain
`--collect-only` never spawns a model.

### Pre-commit hooks (optional)

Install [lefthook](https://github.com/evilmartians/lefthook) and run
`./scripts/setup-hooks.sh`. Commits then run the same gates `./scripts/check.sh`
does, scoped to what you staged: ruff + mypy + the hermetic pytest tier for
Python, eslint + `tsc` + vitest for web, and the generated-contract and
docs-index checks when they could have drifted. Each skips when no relevant file
is staged, so a doc-only commit stays fast.

## Architecture

See [docs/](docs/) for all documentation — start with
[docs/architecture.md](docs/architecture.md) for system design, data flow, and
the WebSocket protocol; [docs/plans/](docs/plans/) holds the per-initiative
design records.
