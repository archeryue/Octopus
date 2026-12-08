# `octo` — one way in to Octopus's data

> **Status:** in-progress — Steps 1 and 2 built (§7, [`ledger-and-agentboard.md`](ledger-and-agentboard.md)), step 4 designed (§8), step 3 deferred (§6): a single client, `octo`, over one server-side interface layer, so agents, Applications and people reach Octopus's data the same way instead of each hacking the web API or the database.

> Every feature planned next — the Ledger and its Board, the Ontology, the Router
> ([`agent-router-and-channels.md`](agent-router-and-channels.md)) — needs the same
> internal data, read by agents, by Applications and by people. Today each
> consumer gets there its own way. This plan puts one interface on the server
> and one client, `octo`, in front of it. Step 1 — the interface layer for what
> exists, and `octo` over it — is built; §7 is how.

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
- **`octo` is a thin client over it. It never opens a database.** The MCP
  namespaces become thin shells over the same routes; the SPA keeps its own
  routes where they serve UI only, and uses these where the data is shared.

### 2.2 Identity is the bearer

What `octo` can see and do is decided entirely by the token it presents. The
commands do not know or care who is calling.

| Caller | Bearer | Scope |
|---|---|---|
| A session's agent (and its sub-agents, and anything its shell runs) | The session's existing MCP bearer, `mcp_identity.mint(session_id, installation_id, user_id)` — signed, stateless, already carries the session and its owner | That session's account; actions attributed to that session |
| An Application backend | Its app token, extended to carry the permissions its manifest declares (§2.3) | Those permissions, in its owner's account |
| A person in a terminal | Their account's bearer (`octo login`, as the SPA's sign-in) | Their account |

The bearer reaches the process as `OCTO_TOKEN` and the base URL as
`OCTO_API_BASE`. Inside a session these come from the same assembly that already
builds the MCP entries, and the base URL is the runtime's `callback_base` — the
server as seen from wherever the session runs. That is already a designed
direction of the Runtime interface
([`runtime-providers.md`](runtime-providers.md)
§7), so `octo` works unchanged on the local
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
- **Progressive help.** `octo --help` lists the nouns; `octo ledger --help` the
  verbs. A model asks for what it needs when it needs it, instead of every MCP
  tool schema riding in every turn. A short skill text tells agents `octo` exists
  and when to reach for it.
- **Bounded output.** Lists are paged; long fields are spilled behind `--full` or a
  follow-up `show`. This is the Inline & Spill discipline from
  [`agent-router-and-channels.md`](agent-router-and-channels.md) §2, applied
  to a CLI.
- **Reads are safe to retry; writes are idempotent** where an id makes them so.

### 2.5 Commands (first cut)

```
octo whoami
octo agents   list | show <agent>
octo sessions list [--agent A] [--status S] | show <session> | read <session> [--tail N]
octo ledger   list [--agent A] [--status S] [--origin O] | show <item> | note <item> <text>
octo board    [--agent A]                       # the Ledger's current view
octo schedule list | show | create | update | delete
octo bg       run <command> [--description D] | list | show <task>
octo ask      <agent> <request> [--files …]     # agent-to-agent, as mcp__ask_agent__ask
octo ontology search <query> | get <entity> | put <entity> …
octo apps     list | data get|put <key> …       # an Application's own store
octo monitor  overview | turns | errors | …     # replaces reading octopus-metrics.db
octo devices  | device show|exec|cp|forward|notify …   # machines the user connected
```

The `device` verbs, and the `--device` option of `octo bg run`, are specified
in [`devices.md`](devices.md). Device control is part of this CLI, not a
separate tool: the same interface layer, bearers and scopes, extended with
per-device grants.

`octo monitor` moves the reports of today's `octopus monitor` behind the
interface layer, so even operational reads stop opening the database.

### 2.6 `octo` and `octopus`

- **`octopus`** (`server/cli.py`: `serve`, `handoff`, `pull`) runs and administers
  a server. It stays as it is.
- **`octo`** is the everyday client for agents, Applications and people. It
  ships in the same Python package first, as a second console script.
- It is designed to become a **single static binary** later. A copy in every
  tenant VM image costs a few MB and no interpreter
  ([`runtime-providers.md`](runtime-providers.md)).
  The interface is the contract, so the client's language can change without
  any consumer noticing.

### 2.7 `octo` and MCP

- **Data and actions — Ledger, sessions, Board, Ontology, schedules, apps:**
  `octo` first. Any agent with a shell can use it — Claude, Codex, sub-agents,
  scripts, an Application's `start.sh` — and it costs no per-turn tokens until
  used.
- **What needs the turn machinery stays MCP.** That is `bg` (its result comes
  back as a new turn), `ask` (asking the user, which blocks on the UI), and the
  delegation tools' reply injection. Their bodies call the same interface layer.
- Whether a namespace that is pure data (e.g. `schedule`) is retired in favour of
  `octo` is decided by measurement: per-turn tokens, and how often a model picks
  the right tool. It is not decided by preference.

---

## 3. Order of work

1. **The interface layer for what exists.** `/api/v1` routes for sessions,
   agents, schedules, bg tasks and monitor reports, with scopes and tenant
   checks; `octo` covering them; the session bearer and base URL injected into
   every turn's environment; the skill text.
   *Done when* the nightly SRE check runs on `octo` alone, without opening a
   database.
2. **The Ledger and AgentBoard**, built on this layer
   ([`ledger-and-agentboard.md`](ledger-and-agentboard.md)): `/api/v1/ledger`,
   `octo ledger`, per-agent visibility across every v1 read, and the bundled
   AgentBoard app.
3. **Application permissions**: manifest scopes, the confirm step, app tokens
   that carry scopes, `apps:data`. *Deferred* by Archer's call on 2026-12-08
   (§6).
4. **MCP namespaces re-pointed** at the interface layer, and the measurement of
   §2.7. Designed in §8.
5. **Static binary**, when a VM image wants it.
6. **Devices** ([`devices.md`](devices.md)), on top of step 1.

The Ontology routes that were step 5 went with the Router design (dropped
2026-12-07; [`agent-router-and-channels.md`](agent-router-and-channels.md)).

Every step keeps the direct path of a hand-made session unchanged. A session
that never runs `octo` pays nothing for its existence beyond two environment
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
3. Which MCP namespaces, if any, retire in favour of `octo` (§2.7), by
   measurement — step 4.
4. Rate limits per bearer kind, once Applications call it on a loop — step 3,
   with app tokens.

## 6. What this defers

- A public, third-party API. `/api/v1` serves Octopus's own agents,
  Applications and users. Opening it to outside developers is a later product
  decision.
- Language bindings beyond the CLI. An Application backend in any language can
  call `octo` or the HTTP surface directly.
- Step 3, Application permissions (§2.3, §3). Archer's call on 2026-12-08:
  no Application needs Octopus's data from its backend yet. AgentBoard reads
  the Ledger from its page, signed in as the person viewing it. Taken up when
  an app backend has a real need, e.g. a digest that runs with no tab open.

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
| An account's (`octo login`) | `person` | all, `monitor:read` only for an admin |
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
  (0600), written by `octo login` (username + password → an account bearer,
  or `--token` read from a prompt for the pre-accounts install token).
- JSON on stdout by default, `--human` for tables; errors as JSON on stderr.
  Exit codes: `0` ok, `1` server error, `2` usage, `3` not found, `4` not
  allowed (401/403), `5` server unreachable.
- Help is progressive: `octo --help` lists the nouns, `octo <noun> --help` the
  verbs.
- `octo health` asks any instance's unauthenticated `/health`, which is how a
  check looks at another one (the mirror) without a token for it.

It reaches a session two ways. `server/octo/bin/octo` is a shell shim that
runs the client with the install's own interpreter (`.venv/bin/python`, else
`python3`); the agent environment (`child_env.agent_env`) puts that directory
first on `PATH`, so every shell a turn or a bg task runs finds it, on a
checkout, a systemd install and the Docker image alike. And `pyproject.toml`
declares the `octo` console script for a person's own machine.

### 7.4 Into every turn

`octo_env.octo_env(session_id, user_id)` is `OCTO_TOKEN` (the session's
scope bearer) and `OCTO_API_BASE` (`Runtime.callback_base`, the server as seen
from where the session runs). `HarnessRun` lays it under the profile's own env
for every turn on every backend, and `bg_tasks` gives it to every task, so a
command a bg task runs is the same caller as its session. A session that never
runs `octo` pays for two variables.

Both harness guides carry a short skill text: `octo` exists, what it reaches,
`octo --help` to find the rest.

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

*Done when* the nightly SRE check runs on `octo` alone: its reads are
`octo monitor overview|events|samples|logs|server`, `octo schedule list` for
`last_run_at`, and `octo health --base <mirror>` for the fallback.

Each read the check's prompt makes, and the `octo` that replaces it — run on
2026-12-07 against a passive copy of the live data (the account's admin
bearer), every one answering:

| The check read | `octo` |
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

## 8. Step 4: the MCP namespaces over the interface layer (design)

§2.1 promised that "the MCP namespaces become thin shells over the same
routes." Today they are not. Each one calls a session-scoped route of its own
under `/api/sessions/{sid}/…`, written for it alone, with its own auth and
tenant checks, all of them outside `Caller`. This step moves them onto
`/api/v1`, retires the routes nothing else uses, and then measures §2.7's open
question for the one namespace that `octo` duplicates completely.

### 8.1 What each namespace calls

| Namespace | Today | After |
|---|---|---|
| `schedule` — create, list, update, delete | `/api/sessions/{sid}/schedules[/{id}]` | `/api/v1/schedules` (already there, `schedules:read`/`write`) |
| `bg` — run, list, show, cancel | `POST /api/sessions/{sid}/bg-tasks`, `GET …/bg-tasks[/{id}]`, `POST …/{id}/cancel` | `/api/v1/bg` (already there, `bg:read`/`write`) |
| `ask_agent` — ask, follow-up, cancel, answer, list | `/api/sessions/{sid}/delegations[/{id}/…]` | new `/api/v1/delegations` |
| `ask` — user | `POST /api/sessions/{sid}/questions`, `GET …/{qid}/answer` (long poll) | new `/api/v1/questions` |
| `artifacts` — publish, list | `POST`/`GET /api/sessions/{sid}/artifacts` | new `/api/v1/artifacts` |
| `apps` — list, open, an app's own tool | `GET /api/sessions/{sid}/apps`, `POST …/apps/open`, `POST …/apps/{app}/tools/{tool}` | new `/api/v1/apps` |
| connector namespaces (`github`, `gmail`, custom) | an outside service, with the installation's token | unchanged: not Octopus's data |

The new routes call the same functions the old ones do
(`delegation_manager`, `session_manager.create_pending_question` /
`wait_for_question_answer`, `artifacts.publish`, `app_tools.call`,
`app_manifest`). The behaviour does not change. What changes is where a call
is checked.

### 8.2 Scopes

Each new write is granted the way `schedules:write` and `bg:write` are
(§7.2): only when the session's agent has the tool that does it.

| Scope | Granted to a session when its agent has | Covers |
|---|---|---|
| `delegations:read` | always (a read) | list, show |
| `delegations:write` | `ask_agent` | start, follow-up, cancel, answer |
| `questions:write` | `ask` | ask the person, wait for the answer |
| `artifacts:read` | always | list, show |
| `artifacts:write` | `artifacts` | publish |
| `apps:read` | always | list, an app's manifest |
| `apps:use` | `apps` | open a link, call an app's tool |

A person and the operator get them all. Every new route reads another
agent's data only through `Caller.may_read_agent`, and
`test_ledger_api.py`'s sweep already covers any new GET. A session's writes
reach only its own session (§7.2): you publish to your own conversation, ask
your own person, and delegate from your own session.

`questions` is the one long poll on `/api/v1`. It sets
`request.state.long_poll` as the old route did, so the monitor reads its
duration as think time, and its 408 means "no answer yet", not a failure.

### 8.3 One helper instead of six HTTP shims

`_host` gains `v1(method, path, *, json=None, params=None, timeout)`. It is
one loopback call to `/api/v1` with the call's scope bearer (`mint`, as
today), and it turns a non-2xx response into the one sentence the model is
shown. The status-to-sentence mapping is the same as `octo`'s exit codes:
401/403 is "not allowed", 404 is "not found", 422 is quoted verbatim.

The six namespaces' `_context()` / `_error()` / `httpx` blocks collapse into
it, so each tool body is its argument checks plus one `v1()` call. Their
signatures and texts stay exactly as the model sees them now, and so do the
`tool_result` shapes the UI reads: the bg chip, the app-link card, the
artifact card and the delegation cards.

### 8.4 What retires

Each of these routes has no caller in the SPA, the bundled apps or the tests
except the MCP namespace's own, as checked with `grep` on 2026-12-08:

- `/api/sessions/{sid}/schedules`, all four (the SPA uses `/api/schedules`);
- `POST /api/sessions/{sid}/bg-tasks` (the SPA keeps `GET` list and show for
  the chip, and `POST …/cancel`);
- `POST /api/sessions/{sid}/delegations` and `…/{id}/follow-up`,
  `…/{id}/answer` (the SPA keeps `GET` and `…/{id}/cancel` for its cards);
- `POST /api/sessions/{sid}/questions` and `GET …/{qid}/answer` (the SPA keeps
  `POST …/{qid}/answer`, which is how a person answers);
- `/api/sessions/{sid}/artifacts`, both, and `/api/sessions/{sid}/apps`,
  `…/apps/open`, `…/apps/{app}/tools/{tool}`.

A structural test fails for any module under `server/mcp_servers/` (connectors
excepted) that names `/api/sessions/`. This keeps a new namespace from growing
a private route again.

### 8.5 The measurement: does `schedule` retire?

§2.7 leaves to measurement whether a pure-data namespace gives way to `octo`.
Only `schedule` qualifies. Each of the others has the turn machinery or a
card in the conversation keyed on its tool's name: bg's chip, the app link,
the artifact card, the delegation cards, and `ask`'s form. `octo schedule`
already does everything `mcp__schedule__*` does.

What is measured, on both CLIs, in two configurations of the same agent: **A**,
`schedule` in its MCP set; **B**, without it, so `octo schedule` is the way.

1. **Per-turn cost.** The input tokens of a trivial turn ("reply OK"), A
   against B, read from each CLI's own usage report: Claude's `result.usage`
   with cache creation and reads separated, Codex's `turn.completed` usage.
   It is the price every turn of every session pays for the namespace.
2. **Getting it right.** Six requests, three runs of each, per CLI and
   configuration (72 turns):
   - "every weekday at 9" (cron);
   - "every 30 minutes" (interval);
   - "once, tomorrow at 15:00" (run_at);
   - pause an existing schedule by its description;
   - change an existing schedule's time;
   - delete one.

   Each is judged from the `schedules` table afterwards, by recurrence,
   prompt and enabled state, not from what the model says. Recorded per
   run: correct or not, the calls it took, the wall time, and the turn's
   tokens.

The decision rule, stated now so the numbers decide and not preference:
`schedule` retires from the default MCP set if B is correct at least as often
as A on both CLIs, and its median calls per request are no more than one above
A's. Otherwise it stays. Either way, the numbers go into this plan.

If it retires:
- it leaves the default per-agent MCP set;
- a startup migration removes it from every agent that has the default;
- `schedules:write` is then granted by the agent's `schedule` *permission*
  instead of its tool. The agent page keeps a "Can schedule itself" switch, so
  a person still decides;
- both harness guides' sentence names `octo schedule`.

The harness `/schedule` command is unaffected: it is the person's, not the
agent's.

### 8.6 Tests

- Hermetic tests:
  - every new route, against each caller kind;
  - the scope grants from §8.2;
  - `may_read_agent` on the new GETs (the sweep);
  - every namespace's tool bodies over `v1()`: the same `tool_result` texts as
    before, pinned by the existing namespace tests, which change only their
    route fixtures;
  - the structural test from §8.4;
  - the removed routes answer 404.
- Real-CLI: the existing per-namespace cases (schedule, bg, delegation chains,
  apps, artifacts, the connector confirm) run unchanged on both CLIs. That is
  the proof that the re-pointing changed nothing a model sees.
- e2e: the `@llm` bucket's bg, AskUserQuestion, delegation, schedule and
  artifacts specs, unchanged.
- The measurement is a script, `scripts/measure-schedule-tool.py`, with its
  output kept in §8.5. It is not a test: its result is a decision, made once.
