# Roadmap — back in the US (from 2026-12)

What to build when Archer is back in the US, in his order. Each item links to
the plan that holds its design; this page is the list, not the design.

1. `octox` first. Its step 1 (`/api/v1`, bearers, scopes) is the ground the
   Ledger and AgentBoard are built on; they are its step 2.
2. Antigravity next. It sits behind the harness contract and depends on
   neither of the others.
3. Channels next: people reach their Agents from the tools they already use.
   MCP (Claude, Gemini) is the first adapter.
4. MCP Apps hosting last. It stands on the app tools and live cards, which
   have shipped.

Devices ([`plans/devices.md`](plans/devices.md)) are off the list for now, by
Archer's call on 2026-12-05. The plan stays as written.

The Router architecture ([`plans/agent-router-and-channels.md`](plans/agent-router-and-channels.md):
Router, Agent Chat, Channels, Router notes, Watchdog, Ontology) is off the list,
by Archer's call on 2026-12-07. Its Ledger and Board survive as `octox` step 2,
[`plans/ledger-and-agentboard.md`](plans/ledger-and-agentboard.md). Channels came
back on 2026-12-09 as item 3, without the Router: the person names the Agent, and
no model decides where a message goes.

---

## 1. `octox` — the CLI and its interface layer

Plan: [`plans/octo-cli.md`](plans/octo-cli.md) §3.

1. `/api/v1` for what exists (sessions, agents, schedules, bg, monitor), with
   scopes and tenant checks; `octox` over it; the session bearer and base URL in
   every turn's environment.
   *Done when* the nightly SRE check runs on `octox` alone.
   **Built and live** (2026-12-07, plan §7; production `3b8b702`): every read
   the SRE check makes is an `octox` command, exercised against a passive copy of
   the live data, and the nightly check's prompt now uses `octox` alone.
2. **The Ledger and AgentBoard**
   ([`plans/ledger-and-agentboard.md`](plans/ledger-and-agentboard.md)): a
   system-written record of every session's work across all Agents,
   `/api/v1/ledger` + `octox ledger` for agents (pull only, nothing injected), two
   per-agent visibility settings enforced across every v1 read, and the bundled
   AgentBoard app for the person.
   **Built and live** (2026-12-08, plan §11; production `a56a36d`): the Ledger
   backfilled every existing session on first start, and a live session reads
   the other Agents' work through `octox ledger list --all-agents`. Both CLIs
   do it in the real-CLI tier.
3. Application permissions: manifest scopes, confirmation, scoped app tokens.
   *Later*, by Archer's call on 2026-12-08: no app backend needs Octopus's
   data yet ([`plans/octo-cli.md`](plans/octo-cli.md) §6).
4. `octox` replaces the Octopus MCP namespaces (bg, schedule, ask_agent, ask,
   artifacts, apps); connectors stay MCP. Agents get six capabilities; an
   agent schedules only itself and asks another agent to schedule itself.
   **Built and live** (2026-12-08, plan §8, §8.8 and §8.9; production
   `00a2889`): the command is `octox` (renamed from `octo` the same day, since
   the operations agent is called Octo), every agent was told through A2A and
   keeps it in its own memory, and an unnamed schedule zone is the person's.
5. A static binary, when a VM image wants it.

## 2. Antigravity as a third harness backend

Plan: [`plans/antigravity-backend.md`](plans/antigravity-backend.md). What it
states about `agy` was observed on real signed-in turns (agy 1.5.26,
2026-12-08); the notes below are from the first probe, without a sign-in
(1.5.24, 2026-12-04).

- **Transport: ACP, not `-p`.** `agy acp` (JSON-RPC over stdio) lets a second
  prompt steer a running turn, takes MCP servers per session (HTTP needs
  `--process-per-session`), appends a system prompt
  (`_meta.antigravity.systemPrompt.append`), sends permission requests and
  questions to the client, and loads, resumes and forks sessions. `-p` with
  `stream-json` can do none of the first five, and its `ask_question` answers
  itself with blanks (google-antigravity/antigravity-cli#1896).
- **Isolation:** `--gemini-dir <abs>` (undocumented) moves all of agy's state
  into one directory. With no D-Bus, agy stores the sign-in token in a file
  that follows `XDG_CONFIG_HOME`. Each credential therefore gets its own
  directory, as `CODEX_HOME` does for Codex, without changing `HOME`.
- **Terms:** wrapping the unmodified CLI headless or over ACP is permitted.
  Pooling one entitlement across users is not, so every account signs in with
  its own Google login.

1. Sign in once (`agy acp --login`, or a Gemini API key), then confirm what only
   a real turn shows: the `session/update` kinds, MCP HTTP `headers`
   pass-through, system-prompt append, the web-search tool's name, and resume.
   Write the plan.
   **Done** (2026-12-08): signed in with Archer's subscription; every one of
   them confirmed on a real turn, plus shell output, permissions, steering,
   cancel and `ask_question` (plan §1).
2. ACP in the harness engine: a third `StdinMode`, a JSON-RPC driver that
   answers the agent's requests (permission → policy or Octopus's approval UI,
   question → the ask form), all inside `server/harness/`.
3. The `antigravity` `RuntimeProfile`: turn assembly, event mapping onto
   `HarnessEvent`, steering, resume, models, error patterns, memory through the
   system-prompt append.
4. Credentials and sign-in: a `LoginDriver` for the paste-the-code flow, a
   per-credential home, and API-key / ADC as alternatives. Then the Harness
   page and the agent form's backend picker.
5. Every tier: hermetic tests against a scripted ACP peer, and a `real_agy`
   marker with real-CLI and e2e cases alongside `real_claude` / `real_codex`.

**Built and live** (2026-12-09; production `5895a19`): all five steps. Signing
in with an API key or ADC is deferred (plan §10).

## 3. Channels — reach an Agent from outside Octopus

Added by Archer on 2026-12-09. No plan yet; writing it is the first step.

A Channel lets a person talk to their Agents from a tool they already use. One
layer holds what every Channel needs, and an adapter per tool carries messages
in and replies out. It builds on what exists: delegation
([`plans/agent-collaboration.md`](plans/agent-collaboration.md)) and the
conversations an Application holds with an Agent
([`plans/app-agent-access.md`](plans/app-agent-access.md)).

- **An outside thread is an Octopus session**, so it resumes, and can be read
  and continued in Octopus.
- **The person names the Agent.** No Router.
- **Two ways back.** Telegram and Slack take a reply when it is ready. An MCP
  client cannot be woken: a call waits a short while, then returns a handle the
  client checks (Claude ends a tool call after 240 seconds).
- **The owner only, by default.** An Agent runs commands on its owner's
  machine with its owner's accounts, so a Channel answers nobody else and
  reaches only the Agents chosen for it. Teammates need a restricted mode,
  which is a later decision; the layer keeps the sender's identity so that it
  can be added.
- **What arrives may be steered by others** (a page Claude read, a forwarded
  message). Actions that need a Confirm still need it, inside Octopus.

1. The plan: the layer, the MCP adapter, sign-in and the limits.
2. The Channel layer: threads to sessions, who may use it and which Agents it
   reaches, replies, questions, files, cancel.
3. The MCP adapter: Octopus as a remote MCP server for Claude and Gemini, with
   OAuth sign-in, a list of connected clients that can each be disconnected,
   the tools to ask an Agent and follow its work, and beside them read-only
   tools over `/api/v1` (Ledger, sessions, artifacts, an app's tools).
   *Done when* a real task given to an Agent from the Claude app and from the
   Gemini app comes back there with its result.
4. Telegram: a bot, with replies pushed to the phone.
5. Slack: tag an Agent in a thread, and it answers there.
6. Every tier; docs.

## 4. Octopus as an MCP Apps host

Plan: [`plans/mcp-apps-host.md`](plans/mcp-apps-host.md) §11. Last, by
Archer's call on 2026-12-05. It builds on the app tools and live cards of
[`plans/app-tools-and-cards.md`](plans/app-tools-and-cards.md), which have
shipped (`fa757d5`).

1. Prove that a call through an Octopus proxy links to its tool-use id on
   every CLI.
2. Remote MCP connectors: add by URL, MCP-spec OAuth (discovery, DCR, PKCE),
   tokens held by Octopus.
3. The proxy: `/mcp/remote/<conn>`, app-only tools filtered, every call's
   result recorded.
4. The sandbox origin (a wildcard domain per connector, or a second port) and
   its double iframe with the server's CSP.
5. Views in the conversation: the host protocol, lazy mount, heights the
   transcript can keep.
6. Expand into the side panel; consent; device permissions.
7. `ui/update-model-context` into the next turn.
8. Every tier, with one real connector end to end.
