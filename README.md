# Octopus

**Octopus is a personal agent platform.** It turns the **Claude Code**,
**Codex** and **Antigravity** command lines into durable, always-on Agents that
run on your own machine and work for you around the clock — from a desk, an
iPad or a phone.

Octopus drives each CLI directly over its own protocol, so it costs nothing
beyond the subscriptions you already have (Claude, ChatGPT, Google) or an API
key you attach. Your Agents keep their own memory and skills, run work in the
background, build and run web apps for you, reach real services, talk to each
other, and can be reached from Claude, Gemini and any MCP client.

## How it works

```
Desk · iPad · phone ─┐
Claude · Gemini · MCP clients (Channels) ─┤
                     └→ FastAPI: web app + /api + /api/v1, one port
                          → Agent — prompt · engine · sign-in · capabilities · skills · memory · connectors
                              → engine: Claude Code | Codex | Antigravity   (a CLI subprocess, per turn or held open)
                              → `octox`: how the Agent reaches Octopus, from its own shell, over /api/v1
                              → connectors: GitHub · Gmail · EndlexAPI · any MCP server by its address
                          → Applications: the web apps your Agents build, with backends, tools, cards and pages
                          → Runtime: where an account's work and files live (this machine, or another)
```

One install serves one person or a few: each **account** is a separate Octopus —
its own Agents, conversations, apps, sign-ins, memory and a workspace it cannot
see out of. Signup is by invitation from the admin. It stays a personal
product: no shared team space, just private ones side by side.

## What it does

### Agents

- **Durable Agents.** Each has its own prompt, engine, sign-in, model, tool
  policy, avatar and connectors, and owns its conversations and schedules.
  Change an Agent and its open conversations take the change on their next
  turn. An Agent's config is in tabs — General, Skills, Tools, Sharing.
- **Three engines.** Claude Code, Codex and Antigravity (over the Agent Client
  Protocol), behind one harness, so the transcript, cards and tools look the
  same whichever one an Agent runs on. Sign in to each from the **Engines**
  page; a conversation says truthfully which engine and sign-in it runs on.
- **Skills.** Each skill is one Agent's own, set in its config: written there,
  imported from a URL or a zip through a review that shows every script, every
  change kept as a version you can compare and restore, switched off without
  being thrown away. Given to every engine in the way that engine takes them.
  An Agent you allow can keep skills of its own; each change is a card with
  Undo.
- **Memory.** Each Agent has a memory directory every engine reads and writes,
  so it learns your setup instead of starting cold.
- **Sub-agents, surfaced.** A model's own helpers (Claude Code's `Task`, Codex's
  `spawn_agent`) show as live cards; an Agent can bring named helpers of its own.

### What an Agent can do — ten capabilities

Each is a switch on the Agent's page and an `octox` command in its shell.

| Capability | `octox` | What it does |
|---|---|---|
| Background tasks | `bg run` | Long commands that run across turns; the result comes back as a turn |
| Schedules | `schedule create` | Its own recurring or one-off runs, in your time zone |
| Ask other Agents | `agents ask` | Delegation — the reply comes back as a turn; chains, follow-ups, cancel |
| Ask you | `ask` | A form in front of you; your answer starts its next turn |
| Artifacts | `artifacts publish` | Show you what it made, as a card, kept in your Artifacts app |
| Use apps | `apps open/call/exec/restart/logs` | Link a page of an app, run an app's tools, work inside an app it made |
| Write its own skills | `skills write/propose` | Keep how it does a task; you see each change and can undo it |
| Make Agents | `agents create` | A new Agent, able to do no more than its maker |
| Make apps | `apps create/update` | An app from a directory it wrote or from a brief; a new version that keeps its data |
| **Act for you in Octopus** | `api routes`, `api <method> <path>` | Anything you can do in the web app, as you — except signing in, a sign-in's secrets, accounts and invitations, letting an outside app in, and your own answers and Confirms |

The first six are on for a new Agent; the last four are yours to grant. Octo,
the account's operations Agent, has them all.

### `octox` — the one way in

A small command-line client (standard library only) over a versioned API,
`/api/v1`. It is the only way an Agent reaches Octopus itself: every turn and
background task carries its session's identity, so an Agent simply runs `octox
whoami`, `octox sessions read <id> --tail 20` or `octox ledger list --active`.
A person runs `octox login` once. Every route names one permission; a session
reads across its account and acts only through the capabilities its Agent has.
JSON by default, `--human` for tables.

Your own routes — everything the web app does — sit behind one gate: an Agent
reaches them only with **Act for you**, and never the ones that are yours alone.
`octox api routes --grep <setting>` finds the route that changes a setting.

### Conversations

- Live streaming with collapsible tool calls; work keeps running when the
  browser goes away and the view catches up when it returns.
- Steer a running turn, queue the next message, interrupt with Esc.
- A message sent on a weak network shows at once, waits, retries, and is never
  sent twice; a draft is kept per conversation.
- `/rewind` to any earlier message and redo it, with a branch tree and an
  honest list of side effects; `/fork` onto a full copy of the working
  directory; `/showme` to open a file in the viewer; `/model` per conversation.
- Long conversations stay light: a virtualized list that opens at the newest
  message and keeps your place while older pages load.

### Applications

- **Built by your Agents.** Describe an app and an Agent builds it in its own
  build session; ask for changes from the app's own pane. An Agent can also add
  an app it wrote itself (`octox apps create --from`), put in a new version that
  keeps the app's data (`apps update`), run the app's own scripts or `git` in
  its data (`apps exec`), and restart or read its backend.
- **Backends.** An executable `start.sh` gets a port, a proxy at
  `/apps/{id}/api/*`, its own data directory a rebuild never touches, and is
  stopped when idle.
- **In the conversation.** An Agent links a page of an app and it opens in the
  **side panel** beside the conversation (a sheet on a phone). An app declares
  **tools** in its `octopus.json`; their answers can carry a live **card** the
  app keeps updating, or an interactive **page** drawn under the call.
- **Bundled apps.** Every account gets **Artifacts** (a gallery of everything
  your Agents published, with versions, diff and restore), **AgentBoard** (every
  Agent's work, live) and, for the admin, **Monitor**. Fork one to change it.

### Connectors and pages

- **Built in:** GitHub, Gmail, and **EndlexAPI**, which deploys, switches and
  rolls back sites — a switch runs only after you click Confirm.
- **Custom Connectors:** any MCP server, added by its address; its sign-in is
  read from the server. Switch tools off; see which Agents use it.
- **Pages (MCP Apps):** when a Connector or an app brings an interactive page,
  it is drawn in the conversation on its own sandboxed origin, with no Octopus
  cookie or API in reach. Set up from the browser —
  [setup guide](docs/connectors-setup.md).

### Channels — reach your Agents from outside

Connect Claude, Gemini or any MCP client to Octopus: it signs in to your
account through Octopus's own OAuth, you choose which Agents it may reach, and
it talks to them as you would — files included. Each outside app is one
Channel; disconnect it in one click.

### The Ledger and AgentBoard

The system keeps one record per conversation — what it is, whether it is
working, waiting on you or idle, what it last did, the files it wrote — written
from what happened, never by a model. Agents read it (`octox ledger`) when their
work may overlap; **AgentBoard** shows it to you live. Two settings per Agent
decide who may read whose work.

### Desk, iPad and phone

Every core thing works on all three ([interface principles](docs/ui-principles.md)):
a drawer on a phone, touch-sized targets, row actions on the row you chose,
headers that shed context rather than function, safe-area insets for a home
screen install. The fonts are served by Octopus itself — nothing the page needs
comes from another host, so it loads fully from mainland China too.
`octopus serve --tunnel` gives a public HTTPS address in one command.

### Accounts and security

- **Accounts:** username and password (scrypt), invite-only signup, per-account
  concurrency, an admin who manages invites and people. Before the first
  account the install runs on its token; creating that account adopts
  everything already there.
- **Isolation:** every owned row carries its account; a conversation's working
  directory is confined to its account's workspace; a test fails for any route
  that forgets to scope.
- **Encryption at rest:** a server-held master key wraps each account's own
  key, which encrypts its sign-ins and connector tokens. Rotating the install
  token is one operation, with no restart.

### Releases and runtimes

Octopus ships as a Docker image built by
[EndlexAPI](https://github.com/archeryue/EndlexAPI): the tests run inside the
build, so no image exists for a commit that fails them. A candidate is checked
**passive** on a copy of the live data before it may go live; going live drains
first — new work refused, work in flight finished, due schedules owed — and the
previous release stays up as a read-only mirror. Everything an account runs or
keeps goes through one `Runtime` interface: this machine by default, or another
over a small wire protocol.

## Quick start

```bash
git clone https://github.com/archeryue/Octopus.git && cd Octopus
python3 -m venv .venv && .venv/bin/pip install -e "."
cp .env.example .env              # set OCTOPUS_AUTH_TOKEN

cd web && bun install && bun run build && cd ..   # the server serves web/dist/
octopus serve                     # web app + API on port 8000
```

Open `http://localhost:8000` and enter the install token. On a fresh install
that takes you to **Create the first account** — your username and password,
and that account becomes the admin. Sign in to an engine on the **Engines**
page (or let the CLI's own `claude login` / `codex login` be used), pick
**Octo**, start a conversation. For a phone, `octopus serve --tunnel`.

### Development

```bash
.venv/bin/uvicorn server.main:app --host 0.0.0.0 --port 8000 --reload   # backend
cd web && bun dev                                                          # frontend on :5173
```

## Command line

```bash
octopus serve [--tunnel]          # the server (and a public Cloudflare Tunnel)
octopus handoff                   # import a local Claude Code session
octopus pull <session-id>         # export a session as JSONL for `claude --resume`
octopus monitor [report]          # what the server recorded: overview, turns, errors, latency…
octopus history rollback          # session history back to the legacy table (or drop-legacy)
octopus runtime serve             # serve this machine as a runtime
```

```bash
octox login --base https://your-octopus      # once, from a terminal; an Agent's turn needs none
octox whoami                                 # who this is, and what it may do
octox agents list | create <name> | ask <agent> "…"
octox sessions list --agent Octo | read <id> --tail 20
octox schedule create --prompt "…" --cron "0 9 * * 1-5" | list | update <id> --disable
octox bg run "pytest -q" | list | show <id> | cancel <id>
octox apps list | open <app> [<page>] | call <app> <tool> --json '{…}'
octox apps create <name> --description "…" --from <dir> | update <app> --from <dir> | exec <app> [--data] -- <command> | restart <app> | logs <app>
octox skills list | write <dir> | propose <dir>
octox ledger list --active | show <session> | events <session>
octox api routes --grep capabilities | api patch /api/agents/<id> --json '{…}'
octox monitor overview --window 24h | events --failed | logs --level warning
```

Exit codes say what went wrong: 2 usage, 3 not found, 4 not allowed, 5
unreachable.

## Tech stack

**Backend:** Python 3.12 · FastAPI · aiosqlite (WAL) · APScheduler ·
cryptography · the `claude`, `codex` and `agy` CLIs as subprocesses · connector
MCP namespaces served in-process over streamable HTTP.
**Frontend:** React 19 · TypeScript (strict) · Vite · zustand · Tailwind v4 ·
Radix · self-hosted fonts.

## Testing

```bash
./scripts/check.sh                # every gate: ruff · mypy · pytest · eslint · vitest · tsc · contracts · docs index

.venv/bin/pytest -m "not real"    # 2,893 backend tests, hermetic — no CLI, no network
.venv/bin/pytest -m real          # 87 that drive a live model, on every engine (needs signed-in CLIs)
cd web && bun run test            # 722 frontend unit tests
cd web && bun run typecheck       # TypeScript across the project
cd web && bun run test:e2e:fast   # 125 browser tests that need no model
cd web && bun run test:e2e:llm    # 51 browser tests with real turns
```

Every commit passes all of them. [lefthook](https://github.com/evilmartians/lefthook)
plus `./scripts/setup-hooks.sh` runs the same gates on what you staged.

## Documentation

Start with [docs/architecture.md](docs/architecture.md) for how the system
works, and [docs/ui-principles.md](docs/ui-principles.md) for the rules every
interface change follows. [docs/](docs/README.md) indexes every design plan by
its status — which is also where to look for what is being built.
