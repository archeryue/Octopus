# The Ledger and AgentBoard: every Agent's work, in one place

> **Status:** shipped — The system keeps a Ledger of every session's work across all of an account's Agents, agents read it with `octox ledger`, and the bundled AgentBoard app shows it to the person.

> Today an Agent's sessions cannot see each other, and the person is the one who
> remembers what each of them is doing. This plan gives the account one record
> of all its work — the **Ledger** — written by the system from what actually
> happens, readable by every agent through `octox` and by the person through a
> bundled app, **AgentBoard**. Nothing is pushed into a turn: an agent learns the
> picture when it asks for it, so a session costs exactly what it costs today.
>
> It replaces the Router design of
> [`agent-router-and-channels.md`](agent-router-and-channels.md), which Archer
> dropped on 2026-12-07: no Router, no Agent Chat, no Channels, no Watchdog. What
> survives from it is the Ledger (its §5.3) and the Board (its §5.9), renamed
> AgentBoard.

---

## 1. The problem

An Agent's sessions share configuration, not state
([`agent-router-and-channels.md`](agent-router-and-channels.md) §1). A session
starts blind to the work in flight next to it, under the same Agent or another
one; two sessions redo or contradict each other; and the only place the whole
picture exists is the person's head. `octox sessions list` / `read` (step 1 of
[`octo-cli.md`](octo-cli.md)) can reach every transcript, but a transcript is
thousands of rows — nobody, model or person, reads twelve of them to find out
what is going on.

## 2. Principles

1. **The direct path costs nothing.** No turn waits on the Ledger, and nothing is
   injected into a turn. The only addition to a session is one sentence in the
   tools prompt saying `octox ledger` exists. A regression test holds this (§8).
2. **Written by the system, from events.** Never by a model as a duty: what the
   Ledger says is what happened.
3. **Read by pulling.** An agent runs `octox ledger …` when the task calls for it;
   the person opens AgentBoard. Decided 2026-12-07: pull only, no
   start-of-session card (§10).
4. **One account, one picture — unless an agent is told otherwise.** It is a
   personal product: by default every agent may read every other agent's work.
   Two settings per agent narrow that (§5).

## 3. The Ledger

### 3.1 One item per session

A **ledger item** is one session: a piece of work. Its key *is* the session id
— the same rule as a delegation, whose id is its child session's — so there is
no second id space, and an item opens its session directly. Every origin is
recorded (`user`, `schedule`, `delegation`, `fork`, `application`, `app`): a
schedule fire and a delegation are work like any other, and `origin` lets a
reader leave them out.

```
ledger_items
  session_id PK → sessions(id) ON DELETE CASCADE
  user_id, agent_id, origin, parent_session_id
  title                 -- the session's name, followed live
  state                 -- working | needs_you | idle | archived
  summary               -- the tail of the last reply (≤ 300 chars)
  last_prompt           -- the head of the last person/injected prompt (≤ 300 chars)
  files_touched         -- JSON list, newest last, ≤ 50 paths
  turns, errors         -- counts
  bg_running            -- background tasks of this session still running
  created_at, last_activity_at, archived_at

ledger_events
  id PK, session_id → ledger_items ON DELETE CASCADE, user_id, agent_id
  at, kind, text, ref
  kind: turn_started | turn_ended | turn_failed | question | bg_started |
        bg_completed | delegated | archived | unarchived | renamed
```

- **`state`** is derived, never guessed: `working` while a turn runs or a bg task
  of the session is running; `needs_you` while a question or an approval waits on
  a person; `archived` once archived; `idle` otherwise.
- **`summary`** is the tail of the session's last assistant reply. A one-line
  summary from a cheap model was the Router plan's idea (§5.3 there); it costs a
  model call per turn, and the tail of the reply costs nothing, so the tail it is
  (§10).
- **`files_touched`** are the paths the agent's file-editing tools wrote. Which
  tool calls write which paths is a harness fact — Claude's `Edit` / `Write` /
  `MultiEdit` / `NotebookEdit`, Codex's `file_change` items — so each
  `RuntimeProfile` names them (§6), and nothing outside `server/harness/` knows a
  tool's name. Shell redirections are not guessed at.
- **`ledger_events`** is the timeline: what an item did, in order, for the
  AgentBoard detail view and `octox ledger events`. Text is capped (300 chars); the
  transcript remains the full record.

### 3.2 Written from the broadcast bus, off the turn's path

`LedgerManager` subscribes to the SessionManager broadcast bus as an internal
subscriber — the pattern `DelegationManager` and `ApplicationManager` use —
and reads frames it already sends: `user_message`, `status`, `assistant_text`,
`result`, `error`, `question_request` / `question_answer`, `bg_started` /
`bg_completed`, `session_archived` / `session_unarchived`, and the tool frames
for files.

`_broadcast` awaits every subscriber inside the turn, so the Ledger's callback
does no I/O: it **appends the frame to an in-memory queue and returns**. One
writer task drains the queue, folds frames into item updates, and commits in
batches. A turn therefore never waits on a Ledger write, and a Ledger failure is
logged, never raised into a turn.

A frame for a session with no item yet creates the item (a new session, a fork,
a delegation child). Deleting a session cascades to its item.

### 3.3 Backfill

Every session that exists when this ships gets its item once, at startup, in the
background — the pattern of the Artifacts backfill. For each session without an
item: title, origin, agent, created and last-activity times, turn count, the
tail of its last reply, the head of its last prompt, files touched (through the
same profile hook, over the stored history), and its state from the live
session (archived, or idle). Events are not reconstructed: a backfilled item's
timeline begins with one `backfilled` event saying so. Idempotent by existence,
like `adopt_orphan_rows`: a crash mid-way resumes where it stopped.

## 4. Reading it

### 4.1 `/api/v1/ledger`

One new scope, `ledger:read`, given to a person, the operator and every session
(the four reads it already has become five).

| Route | What |
|---|---|
| `GET /api/v1/ledger` | Items, most recently active first. Filters: `agent` (id or name), `state` (repeatable), `active` (working or needs_you), `origin`, `q` (title, summary, last prompt), `window` (last activity within), `changed_since` (for polling). Keyset paging. |
| `GET /api/v1/ledger/{session_id}` | One item, with its files and counts. |
| `GET /api/v1/ledger/{session_id}/events` | Its timeline, newest first, paged. |

### 4.2 `octox ledger`

```
octox ledger list [--agent NAME] [--active] [--state S] [--all-agents]
                 [--origin O] [--window 7d] [--q TEXT] [--human]
octox ledger show <session>
octox ledger events <session>
```

From inside a session `list` defaults to the caller's own Agent, and
`--all-agents` widens it to every agent the caller may see (§5); a person sees
all by default. Both harness guides gain one sentence under the existing `octox`
paragraph: what `octox ledger` is for, and to use it when work may overlap with
another session's.

## 5. Who may see whose work

Two settings per agent, both on by default, both on the agent page:

| Setting (`agents` column) | Meaning |
|---|---|
| **Sees other Agents' work** (`ledger_sees_others`) | This agent's sessions may read other agents' work. Off: a focused agent that should not wander. |
| **Shares its work with other Agents** (`ledger_shared`) | Other agents' sessions may read this agent's work. Off: a private agent — health, finances. |

A session of agent A may read work of agent B when A = B, or A sees others
**and** B shares. A person always sees everything in their account; these
settings govern agents only.

The rule is enforced in `/api/v1`, in one place (`Caller.may_read_agent`), and
for **every** read of another agent's work — not only the Ledger. Step 1 let a
session read every transcript in its account; a "private" agent whose ledger
items were hidden but whose transcripts, bg tasks and schedule prompts were not
would be private in name only. So `sessions`, `sessions/{id}/messages`, `bg`,
`schedules` and `ledger` all answer 404 for an agent the caller may not read,
and leave it out of their lists. A structural test fails for a v1 read route
that returns another agent's data without the check.

## 6. Behind the harness boundary

`RuntimeProfile` gains `written_paths(event) -> list[str]`, called by the event
normalization that already turns a CLI's stream into `HarnessEvent`s; the paths
ride on the event (`HarnessEvent.paths_written`) and on the frame the session
broadcasts, where the Ledger reads them. For the backfill, the same profile maps
a stored history row to the paths it wrote. No tool name appears outside
`server/harness/` (the rule of [`harness-layer.md`](harness-layer.md)).

## 7. AgentBoard

A bundled Application (slug `agent-board`, name **AgentBoard**), pinned, shipped
in `apps/agent-board/` like Artifacts
([`apps-in-the-conversation.md`](apps-in-the-conversation.md) §7). It stores
nothing: it reads `/api/v1/ledger` with the person's bearer, exactly as the
Artifacts app reads its routes.

- **The board.** Four lanes — *Working*, *Needs you*, *Recent* (idle, active in
  the last 7 days), *Archived* (collapsed) — of item cards: the agent's avatar and
  name, the title, the summary, how long ago, the origin, a running-bg badge.
- **Filters.** Agent, origin, search; schedule fires and delegations can be
  hidden.
- **An item.** Its summary and last prompt, files touched, counts, and the
  timeline; **Open session** asks the SPA to go there
  (`octopus:v1:session`, honoured only for a session the account can read — the
  Artifacts precedent).
- **Live.** It polls with `changed_since` while visible (every 5 s), and stops
  when hidden.
- **Links.** `octopus.json` declares `#/agent/{agent_id}` and
  `#/item/{session_id}`, so an agent can open the board at an agent or an item
  in the conversation (`mcp__apps__open`).

## 8. Tests

- **Hermetic.** The writer: every frame kind folds into the right item state,
  the callback never awaits I/O, batched commits, a failing write is logged and
  the turn unaffected; backfill (idempotent, resumable, both backends' files);
  the routes (filters, paging, `changed_since`, scope); visibility (the four
  combinations of the two settings, across every v1 read route, plus the
  structural test); migrations; the profile hook on both backends.
- **The direct path is unchanged.** For both backends, a turn's argv, env and
  system prompt are identical with the Ledger running or not, but for the one
  `octox ledger` sentence; and a turn's event loop never awaits a Ledger write.
- **Real CLI.** On Claude and on Codex, a session asked what its Agent's other
  sessions are doing answers from `octox ledger`.
- **E2E.** AgentBoard lists items by lane, filters by agent, opens an item and its
  session, and follows a turn live; the agent page's two settings persist and take
  effect.

## 9. Order of work

1. Schema, `LedgerManager` (queue + writer), the profile hook.
2. Backfill.
3. `ledger:read`, the routes, `Caller.may_read_agent` across every v1 read.
4. `octox ledger`, the harness-guide sentence.
5. The agent page's two settings.
6. AgentBoard.
7. Every tier; docs.

## 10. What this defers

- **A start-of-session card** (a short Ledger snapshot in a new session's first
  turn). Archer chose pull-only on 2026-12-07; it can be added on top later
  without changing the Ledger.
- **Model-written summaries.** The reply's tail until a cheap summary proves
  worth a call per turn.
- **Application scopes** (`ledger:read` in an app's manifest, scoped app tokens):
  [`octo-cli.md`](octo-cli.md) step 3. AgentBoard uses the person's bearer, as
  Artifacts does.

## 11. As built (2026-12-08)

Built on branch `ledger` in the order of §9. Where it differs from the text
above, or says more:

- **Schema.** `ledger_items` carries three columns §3.1 does not list:
  `turn_running` and `questions_pending` (the counters `state` is derived from,
  so a restart can re-derive it — `reset_ledger_live_state` zeroes both and
  recounts `bg_running` from `bg_tasks`), and `updated_at`, which moves with
  any write and is what `changed_since` compares (`last_activity_at` moves only
  with the work, so a rename alone would never reach a poller). Both tables are
  in `OWNED_TABLES`, so `adopt_orphan_rows` gives them an owner with the rest.
  The agent columns are `INTEGER NOT NULL DEFAULT 1`, on every existing agent.
- **`questions_pending` counts a question until it ends** — answered
  (`question_answer`) or withdrawn (`question_withdrawn`), never at a turn's
  idle. An agent's own `octox ask` ends its turn on purpose and needs its
  person until the answer, so a reset at idle hid exactly that from the board
  (octo-cli.md §8); every question that does end with its turn is withdrawn,
  with its frame, before the idle. A restart still zeroes the counter
  (`reset_ledger_live_state`): no question outlives the process.
- **Event kinds.** `turn_interrupted` joins the list: an interrupt is neither a
  turn that ended nor a failure, and is not counted in `errors`. The two error
  frames that are not failures now carry a `code` (`interrupted`,
  `auto_resumed`), and their texts are named constants
  (`sessions/base.py: NOT_A_FAILURE`) that the backfill reads stored rows by.
- **Renames.** No frame said a session was renamed; `PATCH /api/sessions/{id}`
  now broadcasts `session_renamed`, which the Ledger follows and every open
  tab's sidebar applies (`useWebSocket`).
- **Files.** A writing tool call's paths are recorded when its result comes
  back without an error, not when it is made: the callback keeps the call's
  paths by `tool_use_id` (bounded) and the result confirms them. Codex's
  `file_change` text carries its paths and is not taken as the reply.
- **Writer.** `server/ledger.py`. The callback reads the session's identity
  from memory and queues a cut-down record; the writer folds a batch (≤ 500
  frames) into whole rows and commits once (`db.write_ledger`, an upsert that
  skips a session deleted meanwhile). The backfill runs in the same task, in
  chunks of 20 between batches, so a live row and a backfilled one can never
  overwrite each other. A passive copy runs no writer.
- **Reads.** `LedgerPage.as_of` is five seconds before the read, so a write
  committing while a page is read is seen by the next poll; a row can come
  twice, and AgentBoard keeps the newer copy by session id. Items carry the
  agent's name and avatar, so neither `octox` nor the board needs a second
  call.
- **Visibility.** `Caller.readable_agents` / `may_read_agent`, computed once
  per request for a session caller; `readable_agent` (agents) and
  `require_readable_session` (sessions, messages, bg) are the two helpers every
  read goes through, and `/api/v1/agents` honours it too — a private agent's
  definition is its work as much as its transcripts. `whoami` and `monitor/*`
  are the exemptions, named in the sweep with their reasons (the caller
  itself; install telemetry, an admin's alone, with no transcript in it).
  `tests/test_ledger_api.py::test_no_v1_read_returns_a_private_agents_work`
  walks every v1 GET and fails for a new path parameter it cannot fill.
- **Codex's shell.** The real Codex test found that `octox` was not on the
  PATH of a Codex command at all: Codex ran each one as `bash -lc`, and a
  login shell rebuilds PATH from `/etc/profile`, dropping the dir
  `child_env.agent_path` puts first. Every Codex turn now passes
  `-c allow_login_shell=false` (`harness/codex.py: build_turn_argv`), so a
  command runs under `bash -c` with the turn's own environment.
- **AgentBoard.** `apps/agent-board/` (vanilla JS, no build). It also reloads
  in full every minute — what `changed_since` cannot say is a deleted session
  or an item ageing out of Recent. The Archived lane loads the last 30 days
  when unfolded. "Open session" is drawn only inside Octopus's frame, the only
  place there is someone to ask.

Tests: `tests/test_ledger.py` (writer, batching, the callback held off the
database, restart, backfill on both backends and resumed after a cut, the
profile hook, the migration), `tests/test_ledger_api.py` (routes, paging,
`changed_since`, the four combinations, the sweep, `octox ledger`, the direct
path), `tests/test_ledger_real.py` (Claude and Codex learn a sibling's work
through `octox ledger`), `web/e2e/agent-board.spec.ts`, and vitest for the
rename frame and the agent page's settings.
