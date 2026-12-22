# `octox` — one way in to Octopus's data

> **Status:** shipped — Steps 1, 2 and 4 built (§7, [`ledger-and-agentboard.md`](ledger-and-agentboard.md), §8: `octox` replaced the Octopus MCP namespaces; making Agents and apps §8.10; acting for the person in all but signing in §8.11; changing and working inside an app §8.12, §8.13), step 3 and a static binary deferred (§6): a single client, `octox`, over one server-side interface layer, so agents, Applications and people reach Octopus's data the same way instead of each hacking the web API or the database.

> Every feature planned next — the Ledger and its Board, the Ontology, the Router
> ([`agent-router-and-channels.md`](agent-router-and-channels.md)) — needs the same
> internal data, read by agents, by Applications and by people. Today each
> consumer gets there its own way. This plan puts one interface on the server
> and one client, `octox`, in front of it. Step 1 — the interface layer for what
> exists, and `octox` over it — is built; §7 is how.

---

## 1. The problem: every consumer finds its own way in

| Consumer | How it reaches Octopus today |
|---|---|
| An agent in a session | One hand-written MCP namespace per capability — `bg`, `ask`, `ask_agent`, `research`, `schedule`, plus the connector namespaces — each its own thin HTTP shim ([`polish-2026-09.md`](polish-2026-09.md) §4 B1) |
| An Application | Only the agent API under its own `/apps/<id>/agent/…`, with `OCTOPUS_APP_TOKEN` ([`app-agent-access.md`](app-agent-access.md)); no data API at all |
| An operator, or an agent checking the system | Straight to SQLite. `octopus monitor` reads `octopus-metrics.db` directly; the nightly SRE check and ad-hoc investigations open `octopus.db` read-only |

Each new feature would add one more path. A path that reads the database
bypasses the one place that scopes data to its owner — the multi-tenancy
boundary ([`multi-tenancy.md`](multi-tenancy.md)) — and every web-API caller
re-learns routes that were written for the SPA.

And the next features multiply the consumers. Board and Ontology are to be
**official Applications users can change freely** (§6), so their data has to
be reachable from an Application through a stable, permissioned surface. That
data still belongs to Octopus and is served by Octopus.

---

## 2. Design

```
   agent (Bash)   Application backend   person (terminal)   MCP tools   the SPA
        │                 │                    │                │          │
        └──────── octo ───┴────────────────────┘                │          │
                    │ HTTP, bearer = who is calling             │          │
   ┌────────────────▼───────────────────────────────────────────▼──────────▼───┐
   │  /api/v1 — the interface layer: one route per operation, typed, scoped     │
   │  permission check · tenant scoping · audit — done here, once               │
   └────────────────────────────────┬──────────────────────────────────────────┘
                                    ▼
                      managers (sessions, ledger, ontology, …) → DB
```

### 2.1 The interface layer is the single source of truth

- A versioned, typed surface (`/api/v1/…`) for the operations agents and
  Applications need. Same FastAPI + pydantic stack as today, so it is in the
  OpenAPI schema and in the generated `contracts.ts`.
- **Every check happens here**: who the caller is, what they may do, which
  account's rows they see. A client cannot widen it.
- **`octox` is a thin client over it. It never opens a database.** The MCP
  namespaces become thin shells over the same routes; the SPA keeps its own
  routes where they serve UI only, and uses these where the data is shared.

### 2.2 Identity is the bearer

What `octox` can see and do is decided entirely by the token it presents. The
commands do not know or care who is calling.

| Caller | Bearer | Scope |
|---|---|---|
| A session's agent (and its sub-agents, and anything its shell runs) | The session's existing MCP bearer, `mcp_identity.mint(session_id, installation_id, user_id)` — signed, stateless, already carries the session and its owner | That session's account; actions attributed to that session |
| An Application backend | Its app token, extended to carry the permissions its manifest declares (§2.3) | Those permissions, in its owner's account |
| A person in a terminal | Their account's bearer (`octox login`, as the SPA's sign-in) | Their account |

The bearer reaches the process as `OCTO_TOKEN` and the base URL as
`OCTO_API_BASE`. Inside a session these come from the same assembly that already
builds the MCP entries, and the base URL is the runtime's `callback_base` — the
server as seen from wherever the session runs. That is already a designed
direction of the Runtime interface
([`runtime-providers.md`](runtime-providers.md)
§7), so `octox` works unchanged on the local
box and inside a tenant's VM.

### 2.3 Permissions

A short list of scopes, checked by the interface layer:

```
sessions:read  ledger:read  ledger:write  board:read
ontology:read  ontology:write  schedules:read  schedules:write
agents:read  agents:ask  apps:data
```

- A **session** gets its Agent's tool policy translated into scopes. By default it
  gets read access across its own account, plus write access to its own Ledger
  item and its own schedules.
- An **Application** declares the scopes it needs in its manifest. The user
  confirms them when installing or forking, and the app token carries exactly
  those. This is the same permission declaration the template marketplace needs
  — one mechanism, built once.
- A **person** has everything their account has.

### 2.4 Designed for agents first

- **JSON by default**, `--human` for tables; stable field names; non-zero exit
  codes that mean something (`2` usage, `3` not found, `4` forbidden).
- **Progressive help.** `octox --help` lists the nouns; `octox ledger --help` the
  verbs. A model asks for what it needs when it needs it, instead of every MCP
  tool schema riding in every turn. A short skill text tells agents `octox` exists
  and when to reach for it.
- **Bounded output.** Lists are paged; long fields are spilled behind `--full` or a
  follow-up `show`. This is the Inline & Spill discipline from
  [`agent-router-and-channels.md`](agent-router-and-channels.md) §2, applied
  to a CLI.
- **Reads are safe to retry; writes are idempotent** where an id makes them so.

### 2.5 Commands (first cut)

```
octox whoami
octox agents   list | show <agent>
octox sessions list [--agent A] [--status S] | show <session> | read <session> [--tail N]
octox ledger   list [--agent A] [--status S] [--origin O] | show <item> | note <item> <text>
octox board    [--agent A]                       # the Ledger's current view
octox schedule list | show | create | update | delete
octox channels list                              # what reaches the Agents from outside (channels.md)
octox bg       run <command> [--description D] | list | show <task>
octox ask      <agent> <request> [--files …]     # agent-to-agent, as mcp__ask_agent__ask
octox ontology search <query> | get <entity> | put <entity> …
octox apps     list | data get|put <key> …       # an Application's own store
octox monitor  overview | turns | errors | …     # replaces reading octopus-metrics.db
octox devices  | device show|exec|cp|forward|notify …   # machines the user connected
```

The `device` verbs, and the `--device` option of `octox bg run`, are specified
in [`devices.md`](devices.md). Device control is part of this CLI, not a
separate tool: the same interface layer, bearers and scopes, extended with
per-device grants.

`octox monitor` moves the reports of today's `octopus monitor` behind the
interface layer, so even operational reads stop opening the database.

### 2.6 `octox` and `octopus`

- **`octopus`** (`server/cli.py`: `serve`, `handoff`, `pull`) runs and administers
  a server. It stays as it is.
- **`octox`** is the everyday client for agents, Applications and people. It
  ships in the same Python package first, as a second console script.
- It is designed to become a **single static binary** later. A copy in every
  tenant VM image costs a few MB and no interpreter
  ([`runtime-providers.md`](runtime-providers.md)).
  The interface is the contract, so the client's language can change without
  any consumer noticing.

### 2.7 `octox` and MCP

- **Data and actions — Ledger, sessions, Board, Ontology, schedules, apps:**
  `octox` first. Any agent with a shell can use it — Claude, Codex, sub-agents,
  scripts, an Application's `start.sh` — and it costs no per-turn tokens until
  used.
- **Decided 2026-12-08: `octox` is the only internal interface** (§8). The
  turn machinery does not need a tool call to stay open. A bg result, an
  agent's reply and now a question's answer all come back as a new turn.
  The cards in the conversation key on the `octox` call (§8.4). MCP stays
  only for the connectors, which are outside services.

---

## 3. Order of work

1. **The interface layer for what exists.** `/api/v1` routes for sessions,
   agents, schedules, bg tasks and monitor reports, with scopes and tenant
   checks; `octox` covering them; the session bearer and base URL injected into
   every turn's environment; the skill text.
   *Done when* the nightly SRE check runs on `octox` alone, without opening a
   database.
2. **The Ledger and AgentBoard**, built on this layer
   ([`ledger-and-agentboard.md`](ledger-and-agentboard.md)): `/api/v1/ledger`,
   `octox ledger`, per-agent visibility across every v1 read, and the bundled
   AgentBoard app.
3. **Application permissions**: manifest scopes, the confirm step, app tokens
   that carry scopes, `apps:data`. *Deferred* by Archer's call on 2026-12-08
   (§6).
4. **`octox` replaces the Octopus MCP namespaces** (Archer's call on
   2026-12-08, superseding "re-pointed" and the measurement of §2.7).
   Designed in §8.
5. **Static binary**, when a VM image wants it.
6. **Devices** ([`devices.md`](devices.md)), on top of step 1.

The Ontology routes that were step 5 went with the Router design (dropped
2026-12-07; [`agent-router-and-channels.md`](agent-router-and-channels.md)).

Every step keeps the direct path of a hand-made session unchanged. A session
that never runs `octox` pays nothing for its existence beyond two environment
variables.

---

## 4. Security

- No client reads a database; the interface layer is the only reader, so tenant
  scoping exists in one place.
- Bearers are scoped and attributable: a write records which session,
  Application or person made it.
- The session bearer is today stateless and lives as long as the master key.
  Before Applications and VMs hold it, decide its lifetime and revocation
  (§5).
- An Application's scopes are confirmed by a person and shown on its page; a
  fork does not inherit a grant it was not given.

## 5. Open questions

1. ~~Session bearer lifetime and revocation.~~ Settled in §7.2: the session's
   existing MCP scope, minted per spawn with a 12-hour expiry, and refused by
   `/api/v1` the moment its session is archived or deleted.
2. ~~A separate surface or the existing routes tightened.~~ Settled in §7.1: a
   separate surface whose routes call the same functions the SPA's routes do.
3. Which MCP namespaces, if any, retire in favour of `octox` (§2.7), by
   measurement — step 4.
4. Rate limits per bearer kind, once Applications call it on a loop — step 3,
   with app tokens.

## 6. What this defers

- A public, third-party API. `/api/v1` serves Octopus's own agents,
  Applications and users. Opening it to outside developers is a later product
  decision.
- Language bindings beyond the CLI. An Application backend in any language can
  call `octox` or the HTTP surface directly.
- Step 3, Application permissions (§2.3, §3). Archer's call on 2026-12-08:
  no Application needs Octopus's data from its backend yet. AgentBoard reads
  the Ledger from its page, signed in as the person viewing it. Taken up when
  an app backend has a real need, e.g. a digest that runs with no tab open.
- Step 5, a static `octox` binary. The client is stdlib Python on every
  agent's PATH (`server/octo/bin/octox`); a single binary waits until a VM
  image without Python wants one.

---

## 7. Step 1, as built

### 7.1 The surface

`server/api_v1/` mounts `/api/v1`. It is a separate surface: the SPA's routes
keep their shapes and are free to change with the UI, and a route here calls
the same functions they do (`routers/schedules.create_schedule_for_agent`,
`bg_task_manager`, `monitor/query`) rather than a copy of them.

| Route | Scope |
|---|---|
| `GET /whoami` | any caller |
| `GET /agents`, `/agents/{agent}` — `{agent}` is an id or an exact name | `agents:read` |
| `GET /sessions?agent&status&origin&archived&limit&cursor`, `/sessions/{id}` | `sessions:read` |
| `GET /sessions/{id}/messages?tail|before|after&limit&full` | `sessions:read` |
| `GET /schedules?agent`, `/schedules/{id}` | `schedules:read` |
| `POST /schedules`, `PATCH /schedules/{id}`, `DELETE /schedules/{id}` | `schedules:write` |
| `GET /bg?session`, `/bg/{task}` | `bg:read` |
| `POST /bg`, `POST /bg/{task}/cancel` | `bg:write` |
| `GET /monitor/{server,overview,reports/{name},events,samples,logs}` | `monitor:read` |

Every list is a page: `{items, next_cursor}`, at most 200, with an opaque
keyset cursor so a page never skips or repeats a row that moved. A transcript
message carries its text cut at 2,000 characters and its tool input at 1,000
unless `full=true`, and says `truncated` when it was — Inline & Spill.

### 7.2 Who is calling — `Caller`

One dependency resolves the bearer into a `Caller` (`kind`, `user_id`,
`username`, `is_admin`, `session_id`, `agent_id`, `scopes`) and every route
declares the scope it needs with `require("…")`; `tests/test_api_v1.py` fails
for a route that declares none.

| Bearer | `kind` | Scopes |
|---|---|---|
| An account's (`octox login`) | `person` | all, `monitor:read` only for an admin |
| The install token, before any account exists | `operator` | all |
| A session's MCP scope (`mcp_identity.mint`, no installation) | `session` | `sessions:read agents:read schedules:read bg:read`; `schedules:write` if its agent has the `schedule` tool, `bg:write` if it has `bg`; `monitor:read` if its owner is an admin (or before accounts) |

- A session's **writes reach only its own agent and its own session**: it
  creates, changes and deletes its agent's schedules and runs and cancels bg
  tasks in its own session. Reads span its account (§2.3).
- A session bearer is refused once its session is archived or deleted, on top
  of its 12-hour expiry and the disabled-account check every scope bearer
  already gets. That is the revocation §4 asked for, at no new state.
- A connector installation's bearer and an application's token are refused
  here: the first is for one connector's tools, and apps get scopes in step 3.

### 7.3 The client

`server/octo/` is the client, **standard library only** — no server module is
imported, so it starts in tens of milliseconds and runs on any Python 3.10+.

- `OCTO_TOKEN` and `OCTO_API_BASE` win; otherwise `~/.config/octo/config.json`
  (0600), written by `octox login` (username + password → an account bearer,
  or `--token` read from a prompt for the pre-accounts install token).
- JSON on stdout by default, `--human` for tables; errors as JSON on stderr.
  Exit codes: `0` ok, `1` server error, `2` usage, `3` not found, `4` not
  allowed (401/403), `5` server unreachable.
- Help is progressive: `octox --help` lists the nouns, `octox <noun> --help` the
  verbs.
- `octox health` asks any instance's unauthenticated `/health`, which is how a
  check looks at another one (the mirror) without a token for it.

It reaches a session two ways. `server/octo/bin/octo` is a shell shim that
runs the client with the install's own interpreter (`.venv/bin/python`, else
`python3`); the agent environment (`child_env.agent_env`) puts that directory
first on `PATH`, so every shell a turn or a bg task runs finds it, on a
checkout, a systemd install and the Docker image alike. And `pyproject.toml`
declares the `octox` console script for a person's own machine.

### 7.4 Into every turn

`octo_env.octo_env(session_id, user_id)` is `OCTO_TOKEN` (the session's
scope bearer) and `OCTO_API_BASE` (`Runtime.callback_base`, the server as seen
from where the session runs). `HarnessRun` lays it under the profile's own env
for every turn on every backend, and `bg_tasks` gives it to every task, so a
command a bg task runs is the same caller as its session. A session that never
runs `octox` pays for two variables.

Both harness guides carry a short skill text: `octox` exists, what it reaches,
`octox --help` to find the rest.

### 7.5 Monitor, without opening a database

`/monitor/*` reads the metrics file read-only, as `/api/monitor` already did,
and adds what the nightly SRE check used to open SQLite and journald for:

- `events` and `samples` — the raw rows, filtered (`kind`, `route`, `ok`,
  `error_code`, `metric`, a window) and paged.
- `logs` — the server's own log records, kept in a bounded ring
  (`monitor/logbuffer.py`, 5,000 records, the access log excluded because
  every request is already an `http` event), filtered by level, logger and
  text. Inside Docker there is no journald to read, and the ring is what the
  process itself saw since it started.
- `server` — release, start time and uptime, passive and draining.

*Done when* the nightly SRE check runs on `octox` alone: its reads are
`octox monitor overview|events|samples|logs|server`, `octox schedule list` for
`last_run_at`, and `octox health --base <mirror>` for the fallback.

Each read the check's prompt makes, and the `octox` that replaces it — run on
2026-12-07 against a passive copy of the live data (the account's admin
bearer), every one answering:

| The check read | `octox` |
|---|---|
| `events` in the metrics DB, failures and 4xx by route | `monitor overview --window 24h`, `monitor events --failed --exclude-route '/mcp/*'` |
| HTTP p50/p95/p99, long-polls excluded | `monitor report latency` |
| turn durations | `monitor events --kind turn` |
| `samples` (PSS, engines, WAL) | `monitor samples --metric server_pss_mb` |
| `schedules.last_run_at` in the app DB | `schedule list` |
| journald for WARNING/ERROR and "was missed by" | `monitor logs --level warning`, `monitor logs --contains "was missed by"` |
| `systemctl show … NRestarts`, `git log` for deploys | `monitor server` (start time, uptime, release, sha) |
| the fallback is alive | `health --base <its URL>` |

The ring holds only what the process saw since it started, so a log line from
before a restart is gone where journald kept it; `monitor server`'s
`started_at` says where that horizon is, and a restart is itself the finding.

---

## 8. Step 4: `octox` is the only internal interface

Archer's call on 2026-12-08: **`octox` is the one way an agent reaches
Octopus.** The six Octopus MCP namespaces (`bg`, `schedule`, `ask_agent`,
`ask`, `artifacts`, `apps`) retire, and each becomes `octox` verbs over
`/api/v1`. The measurement §2.7 left open is not needed. The connector
namespaces (`github`, `gmail`, custom) stay MCP: they are outside services
reached with an installation's credentials, not Octopus's own interface.

What this buys:
- One surface where every check happens (`Caller`).
- No tool schemas riding in every turn.
- The same commands for Claude, Codex, a sub-agent, a bg task's script and a
  person in a terminal.
- An agent finds the rest with `octox --help`.

### 8.1 The commands

| Was | Now |
|---|---|
| `mcp__bg__run/list/show/cancel` | `octox bg run/list/show/cancel` (built in step 1) |
| `mcp__schedule__create/list/update/delete` | `octox schedule create/list/update/delete` (built in step 1) |
| `mcp__ask_agent__ask(name=…)` / `(delegation_id=…)` | `octox agents ask <agent> "<request>" [--file …]` / `octox delegations follow-up <id> "<text>"` |
| `mcp__ask_agent__cancel/answer/list` | `octox delegations cancel <id>`, `octox delegations answer <id> <choice>`, `octox delegations list` |
| `mcp__ask__user` | `octox ask "<question>" --option "<label>: <description>" … [--multi] [--header …]`, repeatable for up to 4 questions |
| `mcp__artifacts__publish/list` | `octox artifacts publish <path> [--title …]`, `octox artifacts list` |
| `mcp__apps__list/open` | `octox apps list`, `octox apps open <app> [<target>] [--title …]` |
| `mcp__apps__<app>__<tool>` | `octox apps tools <app>` (each tool's description and input schema), `octox apps call <app> <tool> --json '{…}'` |

Each prints JSON, as every `octox` command does. Where a tool's result fed a
card, the JSON is the same object the tool returned, so the card reads it
unchanged (§8.4).

### 8.2 Routes, scopes and what an agent may do

New `/api/v1` routes, each calling the function its old session-scoped route
called, so behaviour does not change:

- `/delegations`: start, list, show, follow-up, cancel, answer;
- `/questions`: ask;
- `/artifacts`: publish, list, show;
- `/apps`: list, open, tools, call.

`/schedules` and `/bg` are already there.

| Scope | A session gets it when its agent has the capability | Covers |
|---|---|---|
| `bg:write` | `bg` | run, cancel in its own session |
| `schedules:write` | `schedule` | create, change, delete **its own agent's** schedules |
| `delegations:write` | `delegate` | start, follow up, cancel, answer, from its own session |
| `questions:write` | `ask` | ask its own person |
| `artifacts:write` | `artifacts` | publish into its own session |
| `apps:write` | `apps` | open a link, call an app's tool, from its own session |
| `*:read` | always | reads across the account, through `may_read_agent` |

**Scheduling stays with the agent.** A session writes schedules only for its
own agent; that is already true of `/api/v1/schedules` (§7.2), and a test pins
it. An agent that wants another agent to do something on a schedule asks it
through A2A: `octox agents ask <agent> "every weekday at 9, …"`. The other
agent's session then schedules itself, under its own capability and its own
judgment.

The capabilities replace the six built-in names in `agents.mcp_servers`. A new
column, `agents.capabilities` (JSON, default all six), is filled by a
startup migration from each agent's current `mcp_servers`. `ask_agent` maps to
`delegate`, and the other names keep theirs. `mcp_servers` itself stays,
frozen (§8.8). The agent page shows them as six switches, "What this Agent
can do", where the built-in tool checkboxes are today.

### 8.3 Asking the person: the answer comes back as a turn

`mcp__ask__user` blocked its tool call until the person answered, for up to
the session's auto-answer timeout (30 min). A shell command cannot do that
the same way on both CLIs: each CLI caps a command's runtime differently, and
a model sets its own timeouts. So `octox ask` returns at once with the
question's id. The answer arrives the way a bg result and an agent's reply
already do: Octopus starts a new turn, `[user-answer question=<id>] …`,
through `start_message`.

- The form in the conversation, the pending-question notifier and the
  auto-answer timeout are unchanged. The auto-answer injects the same "act
  autonomously" text it returns today, as that turn.
- In a delegated child, a question still goes to the parent as
  `[agent-question …]`. The parent answers with `octox delegations answer`.
- The harness guide says it plainly: ask, then end your turn; the answer
  comes back as the next one.

### 8.4 The conversation keeps its cards

The UI recognises the bg chip, the app-link card, the artifact card, app-tool
data cards and the delegation cards by the MCP tool's name. After this step
those calls are shell commands. The harness normalises them, so nothing
outside `server/harness/` branches on a backend:

- `RuntimeProfile.shell_command(event)` gives the command string of a shell
  tool call. For Claude that is `Bash`'s `input.command`. For Codex it is a
  `command_execution`'s command, with its `bash -c` wrapper unwrapped.
- A shared parser, `harness/octo_call.py`, recognises an `octox` invocation:
  the command's first word is `octox`, optionally after `cd <dir> &&`. It
  attaches `octo: {noun, verb, args}` to the tool-use frame and to the
  stored row.
- The UI keys each card on `(noun, verb)` and reads its result from the
  call's own `tool_result`, which is now the command's stdout (the same JSON
  object). Old transcripts keep their `mcp__*` names, and the UI recognises
  those too, so history still draws its cards.

### 8.5 The prompt

Both harness guides drop their per-tool sections and the MCP entries for the
six namespaces. What replaces them is the `octox` skill text: one line per
capability the agent has, plus `octox <noun> --help` for the rest. The agent
sees only what its capabilities allow.

The per-turn input tokens are measured once, before and after, on both CLIs,
and recorded here as a fact, not a decision.

Two things every agent is told because getting them wrong shows the person
nothing (Archer, 2026-12-15, after a screenshot published as `… >/dev/null &&
…` never appeared): the guide's head says a card is made from an `octox`
call's own output, so each call that draws one is a shell call of its own,
its output whole; and the Artifacts section says publishing is how the person
sees a file at all, so an agent publishes what it made for them to look at
unasked. Every agent has `artifacts` (it is one of the six on by default).
Kept in the guide rather than in each agent's memory: it is the platform's
rule, the same for every agent and engine.

Measured 2026-12-08: one trivial turn ("Reply with exactly: OK"), every
built-in on, twice per CLI, input tokens as each CLI reported them on its
result event (cache reads and writes included):

| | Six MCP namespaces (`9ede587`) | `octox` | Change |
|---|---|---|---|
| Claude Code | 21,559 / 21,565 | 20,429 / 20,427 | −1,134 (−5.3%) |
| Codex | 15,437 / 15,435 | 15,899 / 15,913 | +470 (+3.0%) |

Claude Code loses the six namespaces' tool schemas. Codex did not count them
against the turn before (its `developer_instructions` were the whole cost), and
the `octox` guide is longer than the per-tool text it replaces (6,963 characters
against 5,227), because the commands' shape is now said in prose rather than a
schema. An agent with fewer capabilities pays less on both, since the guide
has a section per capability and nothing for the rest.

### 8.6 What retires

- `server/mcp_servers/{bg,schedule,ask_agent,ask,artifacts,apps}.py`, their
  mounts in `mcp_http`, and their entries in `harness/assembly.py`.
- `_DEFAULT_MCP_SERVERS` and the agent form's `BUILTIN_MCP`.
- The session-scoped routes only those namespaces called, as checked with
  `grep` on 2026-12-08:
  - `/api/sessions/{sid}/schedules`, all four;
  - `POST …/bg-tasks`;
  - `POST …/delegations`, `…/{id}/follow-up`, `…/{id}/answer`;
  - `POST …/questions`;
  - `/api/sessions/{sid}/artifacts`;
  - `…/apps`, `…/apps/open`, `…/apps/{app}/tools/{tool}`.

  The SPA keeps the ones it uses: bg-task `GET`s and cancel, delegation `GET`
  and cancel, `GET …/cards`, and `POST …/questions/{qid}/answer`. `GET
  …/questions/{qid}/answer` stays too: a connector's confirm-gated action
  (`mcp_servers/connectors/actions.py`) long-polls it, which the grep above
  missed.
- `mcp_http` and `mcp_identity` remain for the connector namespaces.
  `OCTO_TOKEN` is the session's scope bearer, as it already is.

### 8.7 Tests

- Hermetic tests:
  - every new route, against each caller kind;
  - the capability → scope grants;
  - a session that cannot write another agent's schedules;
  - the capabilities migration;
  - every new `octox` verb;
  - `octo_call` on both profiles' shell events;
  - the answer-as-a-turn path;
  - the removed routes answering 404;
  - a structural test that no module outside `server/mcp_servers/connectors/`
    serves an Octopus namespace.
- Real-CLI, on both CLIs: the existing per-namespace cases rewritten to the
  `octox` verbs:
  - bg;
  - scheduling itself;
  - a delegation chain (including a parent scheduling through A2A);
  - linking a page in an app;
  - calling an app's tool;
  - publishing an artifact;
  - a question answered through the form.
- e2e: the `@llm` bucket's bg, AskUserQuestion, delegation, schedule,
  artifacts and app-tool specs, against the cards drawn from `octox` calls.

### 8.8 As built (2026-12-08)

Built as designed, with these differences, each found while building or
testing it:

- **`agents.mcp_servers` is kept, frozen.** Migrations only add
  ([`deploy-pipeline.md`](deploy-pipeline.md) §4): the release before this
  one selects the column, and must still start on the database after a
  rollback. Nothing reads or writes it now; it holds each agent's tools as
  they were on the day of the move. The conversion runs once, by its stamp
  (`migrate:agents_capabilities`), after delivering any built-in backfill
  still pending, so an install that skipped releases converts what its agents
  would have had. A blob that does not decode converts to no capabilities.
- **`message.octo` is worked out, not stored.** `octo_call.recognize`
  reads a command with `octox`'s own parser, so a command is recognised exactly
  when `octox` would run it the same way. What counts is the script's **last**
  command: Codex batches a turn's work into one script (read its memory, write
  a file, `octox artifacts publish` it), and a card reads the last JSON line of
  the result, which is `octox`'s whatever ran before. In the call, `VAR=value`
  and a trailing `2>&1` are allowed; after it, only a `;` or a line end. A
  pipe or redirect on it, a command after it, a background `&` or a subshell
  around it are not recognised, since the output would no longer end with
  `octox`'s. The script is read from its last line backwards until it lexes, so
  an apostrophe in a heredoc earlier on cannot hide the call. The first rule —
  a lone `octox` call only — drew no card for about one Codex turn in four, which
  the real-CLI schedule, delegation and artifacts tests caught; under this one
  they passed 12 runs of 12. The
  call's own output. The live frame carries it from the run's profile; every
  stored row gets it on read, from whichever profile reads the row as its own
  shell call (a session can change CLIs). The history schema is unchanged and
  every transcript, older ones included, gets the same answer each time.
- **`octox bg run` takes a command as written.** `octox bg run pytest -q
  --description suite` runs `pytest -q`: `--description` and `--session` are
  lifted out wherever they stand and every other word is the command's
  (`cli.prepare_argv`, which the recogniser uses too).
- **A schedule set from a session fires into it by default**, as
  [`schedule-tool.md`](schedule-tool.md) §5 has it; `--new-session-each-fire`
  opts out. A person or the operator gets a fresh session per fire unless they
  name one.
- **`octox ask` takes up to four questions** — `--question` starts the next,
  and the `--option`, `--header` and `--multi` after it are its own — and
  refuses fewer than two options before anything reaches the person.
- **The `[user-answer question=<id>]` turn is hidden in the conversation,**
  like the other injected turns; the person sees their answer on the form's
  own row.
- **A delegation waits for its child's question.** A child that ends its turn
  with an `octox ask` question pending is not finished: the question reaches
  the parent as `[agent-question:…]`, and the delegation completes with the
  turn the answer starts. A question waited on inside a call (a connector's
  confirm) still lets the parent's answer unblock the child at once.
- **`octox` needs the shell.** An agent whose tool policy denies its CLI's
  shell tool (`tool_deny: Bash`) cannot run `octox`, so it reads and does
  nothing through it, whatever its capabilities say — the same as denying
  an MCP tool used to do to that tool.
- **An agentless session can act on nothing.** Every live session has an
  agent; one without would get reads only.
- **v1 reads hide a pointer to a session the caller may not read.** The
  visibility sweep gained a delegation and found it: a delegation's child is
  the asked agent's session, but its `parent_session_id` named the asking
  session even when that was a private agent's. Sessions and Ledger items now
  show a parent or fork source only to a caller who may read it.
- **A question ends explicitly.** A connector's Confirm is withdrawn when the
  turn that asked ends (and on interrupt, archive, delete): its form leaves the
  page with a `question_withdrawn` note, its waiter is told `410` at once, and a
  late answer finds nothing to confirm. An `octox ask` question is the one that
  outlives its turn — and the Ledger, which zeroed `questions_pending` at every
  idle, now counts endings instead, so AgentBoard shows an agent waiting on its
  person as needing them (ledger-and-agentboard.md §11).
- **The suite no longer hangs on a failed test.** A test that failed before
  closing its database left aiosqlite's non-daemon worker thread running, and
  the process never exited after printing its summary (`tests/conftest.py`,
  `pytest_sessionfinish`).


### 8.9 The command is called `octox` (2026-12-08)

The command was `octo` until the day §8 shipped. Two things went wrong with
that name on the first day, both in the same conversation with the agent
Weber:

- **It is also an agent's name.** The account's operations agent is called
  Octo, and the people who use it are used to that name, so the name to change
  was the command's. Told "you can create the schedule with Octo", Weber
  took Octo to mean the agent and answered that it could no longer reach it.
- **A long conversation saw its tools vanish and nothing take their place.**
  Weber's session had used `mcp__schedule__*` and the rest for months. After
  the release its CLI reported those servers removed, and it concluded it had
  lost the capabilities — while every turn's guide named `octo`. It then read
  the schedules out of Octopus's database to check they survived.

So:

- **`octox` is the command's name**: the console script
  (`pyproject.toml`), the shim on every agent PATH (`server/octo/bin/octox`),
  `prog`, `User-Agent`, the guide, every route's help and docstring, the docs.
  The Python package (`server/octo/`), `message.octo`, `octo_call`,
  `octo_guide`, `octo_env` and `OCTO_TOKEN` / `OCTO_API_BASE` keep their names:
  nobody types them, and renaming them would move nothing a model or a person
  reads.
- **The old name is still read.** `octo_call.COMMAND_NAMES` holds both, so a
  transcript's `octo …` calls keep their cards; nothing runs `octo` any more.
  `octox login` saved its token in `$XDG_CONFIG_HOME/octo/`; the first read
  moves it to `octox/`, and `logout` removes either.
- **The guide says what `octox` is not.** Its head now says `octox` is the
  Octopus command line, the same for every agent, not an agent and not the
  agent called Octo; that it replaces Octopus's own MCP tools (described, never named — the
  guide names no tool the model could try) and the old `octo`;
  and that Octopus is learned and changed through it, never through its
  database or files.
- **Agents are told.** A change to how every agent works is announced to each
  of them once it is live, through `octox agents ask`, and each keeps what it
  needs in its own memory. That, not a notice stitched into old sessions,
  is what reaches a conversation months long: an agent consults its own
  memory whatever conversation it is in.

### 8.10 Making Agents and applications (2026-12-13)

Archer, 2026-12-13: "给 Octox 增加这两项能力：1、创建新的 Agent，2、创建新的 APP。这两个核心功能都不支持的话，那这个命令行就太弱。"
Before this, an agent could list Agents and apps, ask one, open one, call one's
tools, and make neither. An Agent that had written an app in its working
directory had to hand the person a path to register by hand.

**Two capabilities, two scopes.**

| Scope | Capability | Covers |
|---|---|---|
| `agents:write` | `create_agents` | `POST /api/v1/agents` — `octox agents create` |
| `applications:write` | `create_apps` | `POST /api/v1/apps` — `octox apps create` |

Both are **the person's to grant** (`capabilities.PERSON_GRANTED`, with
`skills`): off for a new Agent, a switch in its config's Tools tab. Octo, the
account's operations agent, has them; a startup migration
(`migrate:octo_creates`) gives an existing Octo them once, so a person who
later takes them away keeps them away.

**`octox agents create <name>`** — `--description`, `--instructions` or
`--instructions-file`, `--avatar`, `--engine`, `--model`, `--capability`
(repeated). The rule that keeps this from being a way round the person:
**an Agent cannot make one that may do more than itself.** Asked-for
capabilities outside the maker's are refused (403, naming them); with none
asked for, the new Agent has the default ones the maker has. So `create_agents`
can be passed on, but never grown. The engine defaults to the maker's, the
sign-in to none (the person's to pick, as on the page), connectors and sharing
to off. It is the person's row like any other: listed, pinned, archived from
its page; `agent_created` reaches the sidebar at once.

**`octox apps create <name> --description …`** with exactly one of:

- `--from <dir>` — an app the Agent already wrote. The directory must be inside
  the **asking session's working directory**, checked after resolving links
  (`realpath`), so neither a path nor a symlink reaches anything else; at most
  2,000 files and 200 MB. It is **copied** into the account's applications
  directory, so later edits to the source do not change the app; a new version
  goes in with `octox apps update --from` (§8.12), or through the app's build
  session, created with it and given no turn. A
  `start.sh` makes it an app with a backend, said in the answer. No entry page:
  made, `failed`, and the answer says it cannot be opened.
- `--brief <text>` (or `--brief-file`) — built exactly as the Applications page
  builds one: a build session with the brief as its first turn, `building`
  until that turn ends.

The app belongs to the asking Agent (`agent_id`) and the person's account.

**The card.** Both draw a card in the conversation (`CreatedCard.tsx`): the
Agent (a click opens its config) or the app (a click opens it beside the
conversation, ⌘/Ctrl full width), live with the account's lists — an app from a
brief says Building until it is ready, and either says Archived once it is,
here or on its page. **Undo** archives it, which keeps the row and files to
restore. The result row is left to the card (`CARD_SAYS_ALL`), since the card
also says why nothing was made.

Tests: `tests/test_octox_create.py` (capabilities, Octo's migration, the
escalation rule, the copy and its confinement, the brief, one source at a time),
`test_octo_calls.py` (the guide's sections), `CreatedCard.test.tsx`,
`AgentFormPage.test.tsx` (the two switches, off for a new Agent).

### 8.11 Act for you in Octopus (2026-12-13)

Archer, 2026-12-13: *"Everything I can do on the Octopus you're supposed to can
do it also, except the auth!"* — said after an import into Doctor's skills, and
then a capability switch, were handed back to him as chores. `octox` had a verb
for some things and none for the rest, so every missing verb was a chore for
the person.

**One capability, the whole web app.** `act_for_you` ("Act for you in
Octopus"; scope `person:act`) is the person's to grant, off for a new Agent,
given to Octo once (`migrate:octo_acts`). An Agent with it may call any of the
person's own routes — everything under `/api/` but `/api/v1` — as the person:

- `octox api routes [--grep <word>]` (`GET /api/v1/routes`) lists every route
  it may call, its method and what it does (the handler's first docstring
  line), and what stays the person's alone, with why.
- `octox api <get|post|put|patch|delete> <path>` calls one, `--json` /
  `--json-file` for a body, `--file name=path` for an upload (multipart,
  stdlib), `--query key=value`. A path under `/api/v1/` is refused: those are
  octox's own commands.

The routes are the web app's, so `octox` cannot fall behind it again: a
feature built for the person is an Agent's the day it ships. The guide's
section tells the Agent never to hand its person such a chore, to prefer
octox's own commands where one exists, and to say what it changed.

**What stays the person's alone** (`person_routes.PERSON_ONLY`): signing in and
a sign-in's secrets (engine credentials beyond listing them, a Connector's
OAuth, client, fields, token and sign-in, adding a custom Connector, which can
carry its key), accounts and invitations (`/api/auth/*`), letting an outside
app in (making a Channel, its pairing code, which Agents it reaches, the OAuth
request page), and the person's own answers and consents (answering a
question, a Confirm, trusting a page). `/api/admin/*` is the deploy token's.

**One gate, for every bearer an agent carries.** `person_routes.middleware`
runs before routing on every `/api/` path but `/api/v1/`, so a route written
later is judged without anyone listing it:

| bearer | the person's routes |
|---|---|
| the person's own (account bearer; the install token before accounts) | untouched |
| a connector namespace's (scope naming an installation) | `INSTALLATION_ROUTES` only: its token, its actions, the Confirm it waits on |
| a turn's (scope naming a session) without `act_for_you` | none |
| a turn's with `act_for_you` | all but `PERSON_ONLY` |

This closed a hole. Before, a turn's bearer passed `verify_token` and
`scope_user_id` on every route that did not check for an agent itself — and the
agents route did not: any Agent could change any Agent's capabilities, its own
included. The per-route checks it had grown (skills, channels, a custom
Connector's tools) give way to the gate; those on routes that stay the
person's are kept as a second line.

**Trust, plainly.** An Agent acting for its person can change any Agent, itself
included, and make one with any capability: it is the person, less signing in.
The switch says so: give it only to an Agent you trust as you trust yourself.
§8.10's rule (a made Agent can do no more than its maker) still holds for an
Agent with `create_agents` alone.

Tests: `tests/test_person_routes.py` (the gate over every route for every kind
of bearer, the lists' routes existing, what stays the person's, the hole
closed, an Agent acting for its person end to end — another Agent's
capabilities, a skill imported from a zip into another Agent's skills, a
sign-in refused), `test_act_for_you_real.py` (on each engine, an Agent asked in
plain words gives another Agent a capability through `octox api`),
`AgentFormPage.test.tsx` (the switch, off for a new Agent).

### 8.12 Changing an application (2026-12-13)

`octox apps create --from` copied an Agent's directory in, and nothing could
put a second version in after it: the next iteration of Shape (Doctor's weight
app) sat built and tested in Octo's working directory while the live copy stayed
the old one, and its emoji — which, set, hides the app's own `icon.svg` — could
not be cleared. Archer chose a verb over a chore: `octox apps update`.

`octox apps update <app>` (`PATCH /api/v1/apps/{app}`, the `create_apps`
capability's `applications:write` scope) with any of:

- `--from <dir>` — a new version of the code, from a directory in the asking
  session's working directory, under the same rules as `create --from` (links
  resolved, at most 2,000 files / 200 MB), and not overlapping the app's own
  directories. **Only the code directory changes.** The app's data
  (`<app_dir>.data`, its `$APP_DATA_DIR`) and installed dependencies
  (`<app_dir>.runtime`) are siblings the update never opens, and the app
  directory keeps its path, so `$APP_DATA_DIR` names the same directory after.
  The new tree is copied beside the old (`<app_dir>.update-<token>`) and
  swapped in by two renames, so a failed copy changes nothing and a failed swap
  is put back — moving the old version aside is guarded the same way. A
  directory with no entry page at its top is refused before anything moves, so
  an update never turns a working app into one that cannot be opened. The
  build session works in the app directory, so a CLI held open for it would go
  on in the old one: an idle one is let go first
  (`SessionManager.release_held_process`, as the reaper would), and a turn
  running there refuses the update until it ends; the backend is stopped for the swap and, as after a build,
  restarts — reinstalling — on its next request. Status and the discovered icon
  are re-read as a build's are (`_evaluate`). Anything the running app wrote
  into its code directory (not its data directory) goes, as on a rebuild.
- `--name`, `--description`.
- `--icon <emoji>`, or `--no-icon`, which sends `icon: null` and clears it, so
  the app's own icon file shows. (The web app's `PATCH /api/applications/{id}`
  already clears on an explicit null; the UI shows the emoji whenever one is
  set.)

**Whose app.** Any of the account's apps, by any of its Agents with
`create_apps` — not only the Agent that made it. It was the maker alone at
first, and that rule was taken out the same day (Archer, 2026-12-13): an app
one Agent builds is often another's daily work, and security is never had at
the cost of an Agent's work (CLAUDE.md). A bundled app is refused (it ships
read-only), and so is an app whose build turn is running.

**The data, in numbers.** The answer counts the data directory's files and bytes
before and after a code update and says them (`data`), and the guide tells the
Agent to tell the user if they differ — so "the update kept the data" is
something the caller can check, not a promise.

Tests: `tests/test_octox_update.py` (code replaced and data byte-identical, the
census in the answer, the backend restarted, icon set and cleared, the owner
rule, bundled and building refused, confinement and overlap, a failed copy
leaves the app as it was, and so do a failed move aside and a version with no
entry page; the build session's held CLI let go, its running turn waited for;
`release_held_process` itself, nothing to change refused), `test_octo_calls.py`
(the guide's section).

### 8.13 Working inside an application (2026-12-13)

Archer, 2026-12-13: *"Is everything supported by octox? Otherwise this change
just cuts capabilities away — is that what we want?"* — asked when "go through
`octox`, never Octopus's database or files" turned out to stop work Agents had
always done. So every session's transcript was read for what an Agent had done
to Octopus's own data directly (142 sessions, every tool call):

| What | Who | Covered by `octox` before this? |
|---|---|---|
| Its own memory directory | every Agent | allowed: the directory it is given |
| An app's code — building, debugging, running its own scripts (OctoFeature's daily `tools/refresh.sh`) | Octo, Doctor, Weber | only a whole new version (`apps update`, §8.12) |
| An app's data — Sapphire's vault read and pulled with `git` | Weber, Octo | only what the app's own tools offer |
| An app's backend — restarted, its output read | Octo | no |
| `octopus.db` and the metrics database, read-only | Weber, until 2026-12-08 | yes, since `octox monitor` / `sessions` / `ledger` (§7.5) |
| A sign-in's home | Octo, while debugging | deliberately not (signing in stays the person's) |

The gaps were all inside applications, so three verbs close them:

- `octox apps exec <app> [--data] [--timeout S] -- <command>`
  (`POST /api/v1/apps/{app}/exec`) runs a shell command in the app's code
  directory or, with `--data`, its data directory (`$APP_DATA_DIR`), as the
  app's account runs anything (the runtime's `exec`, over the `agent` base a
  turn's shell has, plus the app's own variables). Never the asking turn's
  bearer (`OCTO_TOKEN` is blanked), never an `OCTOPUS_*` variable or the
  app's token. Its output (stdout and stderr, the last 64 KB) comes back with
  its exit code; past its timeout (default 120 s, at most 600) its whole
  process group is killed. A command in the code directory re-reads the app's
  status after, as a build turn's end does.
- `octox apps restart <app>` stops the backend and starts it again now, on the
  current code, and says whether it came up, with its last lines.
- `octox apps logs <app> [--lines N]` — what the running backend has said, or
  the end of `<app>.runtime/logs/backend.log` when it is not running.

**Who.** The person, and any of their Agents that may use apps (the `apps`
capability every new Agent has), on any of the account's apps but a bundled
one, which is read-only. Not only the app's own Agent: that rule shipped first
and locked Weber out of the Sapphire vault Octo built, which is nearly all of
Weber's work — so it went the same day, and the principle with it is in
CLAUDE.md (security never at the cost of the user's experience). `exec` and
`restart` change things, so they declare `apps:write`; `logs` declares
`apps:read`. `ApplicationManager.may_work_on` refuses only a bundled app.

The guide's head now says what is an Agent's own to work in directly — its
working directory and its own memory directory — and that an app's directories
are reached with `octox apps exec`; the `apps` section names the three verbs.

Tests: `tests/test_octox_apps_exec.py` (its own Agent running its script and
working in its data, the environment carrying no secret, another Agent's app
only while acting for the person, a bundled app refused, the timeout and the
output cap, a command that removes its page seen, restart and logs from the
running backend and from its log file); `test_octox_create_real.py` (on
claude, codex and agy, an Agent asked in plain words runs its app's script
through `octox apps exec`).

### 8.14 Every capability on by default (2026-12-22)

Archer, 2026-12-22, asked why the other Agents could not install skills
themselves: "skills，create app，create agent，ask for you，都打开" — every
capability on by default, for his Agents and every other person's, each one a
person may still switch off.

`skills`, `create_agents`, `create_apps` and `act_for_you` were "its person's
to grant" (off for a new Agent, on for Octo). Grouped by sounding powerful,
not by what they reach, that set left every Agent but Octo unable to keep
what it learned as a skill, to make an app or an Agent, or to change a
setting it was asked to change — and the person to find four switches per
Agent. Under "within one account, grant broadly" (CLAUDE.md), the default is
every capability:

* **`DEFAULT_CAPABILITIES` is `CAPABILITIES`.** A new Agent, made on the page
  or by `octox agents create`, may do everything `octox` offers.
* **Each existing Agent of every account is given every capability once**
  (`_migrate_every_agent_every_capability`, stamped). An Agent its person
  switches a capability off for afterwards keeps it off.
* **Each is a switch on the Agent's page**, as before.

What does not change, because it is not a capability:

* the person's alone (`person_routes.PERSON_ONLY`): signing in and its
  secrets, accounts and invitations, letting an outside app in, their own
  answers and consents;
* an Agent makes no Agent stronger than itself (§8.10);
* every change an Agent makes to a skill, an Agent or an app is a card with
  Undo.

Tests: `test_capabilities_migration.py` (a new Agent has every capability;
the once-for-all grant in every account; switched off, it stays off),
`test_skills.py` (a new Agent writes skills; one switched off cannot),
`test_agents_api.py`, and `test_person_routes.py` (the gate still holds for
an Agent its person switched `act_for_you` off for).
