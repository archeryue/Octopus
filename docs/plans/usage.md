# Usage: what every engine and every Agent spends

> **Status:** shipped — Every turn records its tokens by engine and model with a list-price equivalent, history is backfilled from each engine's own transcripts, `octox usage` reads it, and the bundled Usage app shows each person their own.

> Archer, 2026-12-23: 「我们有必要做个 token 统计的 application。我们可以直观看到
> 不同 engine 和不同 agent 的用量情况。可以做成官方默认的 app，让每个用户都可以
> 看到自己的。」 — and, on the follow-up: 「新建 Usage，然后呢尽可能去回填历史。」
>
> Deciding whether a subscription is the right size took an afternoon of
> `ccusage`, ad-hoc SQL over the Monitor's turn events and a hand-written
> transcript parser, and the answer still could not say which Agent spent what.
> The numbers exist — every engine reports them at the end of every turn — and
> Octopus was throwing them away.

---

## 1. What was missing

At the end of a turn each CLI says what it used, and Octopus kept almost none
of it:

| Engine | What the CLI reports at turn end | What Octopus kept |
|---|---|---|
| Claude Code | `usage` — this turn's tokens; `modelUsage` — per model, **cumulative over the CLI session**, with `costUSD`; `total_cost_usd` — cumulative | `total_cost_usd` in the Monitor's `turn` event (`detail.cost`) |
| Codex | `turn.completed.usage` — this turn's tokens; no model, no money | nothing |
| Antigravity | `session/prompt` result `usage` — this turn's tokens; the model is the session's | nothing |

The Monitor's cost is cumulative per CLI session, so a turn's cost is a
difference between two rows of the same resume id, and it says nothing about
models or the other two engines. The Monitor is also the operator's and keeps
30 days; usage is the person's and is kept.

Measured on 2026-12-23 against the engines themselves: Claude's `usage` is the
turn's alone and its `modelUsage` grows across `--resume`; Codex and agy report
the turn's alone.

## 2. Principles

1. **The engine's own numbers, never an estimate of tokens.** A record holds
   what the engine said. Money is the one derived value (§5).
2. **Behind the harness boundary** ([`harness-layer.md`](harness-layer.md)).
   Each engine's parser turns its report into one `TurnUsage`; where an
   engine's history lives and how to read it is a profile hook. Nothing outside
   `server/harness/` names an engine.
3. **The person's, like their conversations.** Rows carry their owner; every
   read is scoped by `/api/v1`'s `Caller`, and an agent reads only the agents
   its `may_read_agent` allows.
4. **History as far back as the engines kept it** — every transcript, rollout
   and conversation store still on disk — and never twice.

## 3. A usage record

`usage_records` in the main database (not the metrics file: it outlives the
Monitor's retention):

| Column | |
|---|---|
| `user_id` | the owner (NULL before accounts) |
| `session_id`, `agent_id` | the Octopus session and its Agent; NULL when the work happened outside Octopus or could not be placed (§6.3) |
| `credential_id` | the sign-in it ran on, when known |
| `backend`, `model` | the engine and the model the engine named |
| `at` | when (UTC) |
| `input_tokens`, `cache_write_5m_tokens`, `cache_write_1h_tokens`, `cache_read_tokens`, `output_tokens`, `reasoning_tokens` | as reported. `input_tokens` is input *not* read from or written to cache; reasoning is part of output where the engine bills it so, and kept separately for reading only |
| `cost_usd`, `cost_basis` | the list-price equivalent (§5); `engine` when the CLI reported it, `list` when priced from the table, `unpriced` for a model the table does not know |
| `source`, `source_key` | where the row came from (`turn`, or a history reader's name) and a key unique per source, so a backfill run twice adds nothing |
| `engine_session` | the engine's resume id, and for a `turn` row whose engine reports cumulative counts, the cumulative counts themselves (`cumulative`, JSON) — what the next turn's difference is taken against |
| `placement` | how a history record found its owner (§6.3): `session`, `agent`, `outside`, `unplaced`; live turns are `session` |

One row per turn and model for live turns; history readers write at the grain
their source has (one Claude API message, one Codex turn, one agy generation).
Reads aggregate, so the grain never shows.

## 4. Live: every turn

`HarnessEvent` gains `usage: TurnUsage | None`, set on `result` by each
engine's parser:

- **Claude Code** — `turn` from `usage` (with the model `modelUsage` names, the
  one with the most tokens when it names several), and `cumulative` from
  `modelUsage`: per model, tokens and `costUSD`.
- **Codex** — `turn` from `turn.completed.usage`. The model is not in the
  event; the profile's `usage_model` hook reads it from the rollout's last
  `turn_context` (`codex.py` already locates rollouts for forks).
- **Antigravity** — `turn` from the prompt result's `usage`, the model the
  session runs (`session/new`'s `currentModelId`, or the one set by
  `session/set_model`).

`usage.recorder.record_turn` (backend-neutral) runs from the session's
result handler:

1. When the report is cumulative and a previous `turn` row of the same
   `engine_session` exists, the turn is the difference per model — which
   counts a sub-agent's other model too, and the engine's own `costUSD`
   difference is the cost (`cost_basis='engine'`).
2. Otherwise (the first turn of a resume id, a counter that went backwards
   after a fork or a compaction) the turn is `usage` priced from the table.
3. The cumulative counts are stored on the row for the next difference.

Recording is off the turn's path: a failure is logged and the turn goes on.

## 5. Money: a list-price equivalent

A subscription has no per-token price, so the equivalent is what the same
tokens would cost at each provider's published API list price — the unit
Classmethod's and wokey.ai's measurements of plan limits use, so a person can
hold their own numbers against them. `server/usage/pricing.py` is one table:
per model, per million tokens, input, 5-minute cache write, 1-hour cache
write, cache read, output. Sources and dates are in the file: Anthropic's
model table (cached 2026-11-03), Google's Gemini API pricing and OpenAI's API
pricing (read 2026-12-23). A model id is matched exactly, then by its family
prefix (`gemini-4-neon-high` → `gemini-4-neon`), then left `unpriced` — never
guessed.

Claude's own `costUSD` uses the same list basis (`costBasis: "list"`); checked
on 2026-12-23, the table reproduces it to the cent.

## 6. Backfill

### 6.1 When

Once per install, in the background after startup (a `history_state` stamp
when it finishes). `usage_live_since` is stamped the first time the server
records a turn, and history readers take only what happened before it, so a
turn is never counted by both. Rows are `INSERT OR IGNORE` on
`(source, source_key)`, so an interrupted run resumes where it stopped.

### 6.2 What

Each profile names its history reader (`usage_history`), given a tenant and the
homes its credentials use, all read through the runtime:

- **Claude Code** — every `projects/**/*.jsonl` under the runtime's Claude
  config dir: one row per assistant API message (deduplicated by message id
  and request id, as the CLI writes a message once per content block), with
  its model, its tokens and the 5-minute/1-hour split. Sub-agent transcripts
  (`<session>/subagents/agent-*.jsonl`) are their parent's.
- **Codex** — every `sessions/**/rollout-*.jsonl` under each credential's
  `CODEX_HOME` and the default home: one row per `token_count` event
  (`last_token_usage`), the model from the latest `turn_context`.
- **Antigravity** — every `antigravity-cli/conversations/*.db` under each
  credential's home: one row per `gen_metadata` generation. Tokens are fields
  2 (input), 3 (output, thinking included), 5 (cache read) and 9 (thinking) of
  its usage message, and the model is field 19 — read on 2026-12-23 against
  two turns whose ACP-reported usage matched field for field. A generation
  carries no time; it is placed between its conversation's first and last
  step, by index.

### 6.3 Whose

A record is placed in this order:

1. its engine session is an Octopus session's current resume id;
2. it ran in a working directory, during the life (Ledger `created_at` to
   `last_activity_at`) of exactly one Octopus session there — that session;
   of several sessions of one Agent — that Agent, no session;
3. otherwise no session and no Agent: "outside Octopus" when no Octopus
   session ever ran in that directory, "unplaced" when several Agents did.

The owner is the session's, else the account whose user directory the working
directory is under, else the install's first admin — the person whose machine
it ran on.

Measured on this install: 73 of 1,168 Claude transcripts carry a current
resume id; rule 2 places most of the rest.

## 7. Reading it

`/api/v1/usage` (scope `usage:read`: every person, and every session — an
agent may look at what its account spends):

- `GET /usage/summary?from&to&group_by=…&tz&week_start` — totals, and buckets
  by `day` or `week` (a week starts on the weekday and hour given, so a
  person can align it with a plan's reset), each split by one of `backend`,
  `agent`, `model`.
- `GET /usage/sessions?from&to&limit` — the sessions that spent most.

A session caller's rows are those of agents it `may_read_agent`; the rest are
folded into one "other Agents" line, so totals stay true.

## 8. `octox usage`

`octox usage summary [--since 7d] [--by backend|agent|model] [--per day|week]`
and `octox usage sessions`. JSON by default, `--human` for tables, like every
noun.

## 9. The Usage app

`apps/usage/`, bundled and pinned for every account (`BUNDLED_APPS`). It reads
`/api/v1/usage` with the bearer it was opened with and stores nothing:

- a range (7 days, 30 days, 90 days, all) and a week start (the plan's reset);
- totals: equivalent cost, tokens by kind, turns;
- a stacked bar per week or day, split by engine, Agent or model;
- tables by engine, Agent and model, and the sessions that spent most, each
  session a link to its conversation (`octopus:v1:session`);
- what the numbers are, in one line: an API list-price equivalent, not a bill.

## 10. What this defers

- **A plan's quota.** How far into its 5-hour or weekly limit a subscription
  is comes from each provider's own account endpoint, not from the engines'
  turn reports, and differs per provider; nobody has asked for it in the app.

## 11. Tests

`tests/test_usage.py`: the pricing table (each family, prefixes, unpriced),
each parser's `TurnUsage` from the shapes recorded on 2026-12-23, the
recorder's difference (first turn, second turn, sub-agent model, counter
reset), every history reader against small real-shaped files, placement rules,
the cutoff and idempotence, `/api/v1/usage` grouping and scoping (tenant,
session caller, other Agents), and the bundled app's registration. `octox
usage` in `tests/test_octo_cli.py`. The Usage app in
`web/e2e/usage-app.spec.ts`.
