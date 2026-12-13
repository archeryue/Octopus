# Roadmap — back in the US (from 2026-12)

What to build when Archer is back in the US, in his order. Each item links to
the plan that holds its design; this page is the list, not the design.

1. `octox` first. Its step 1 (`/api/v1`, bearers, scopes) is the ground the
   Ledger and AgentBoard are built on; they are its step 2.
2. Antigravity next. It sits behind the harness contract and depends on
   neither of the others.
3. Channels next: what can connect to Octopus Agents. MCP (Claude, Gemini) is
   the first adapter.
4. Plugins next: what enriches the session interface. A custom Connector
   becomes an MCP server's address, and its interactive pages (MCP Apps) show in
   the session, as an Application's can.
5. Skills: a person sees and manages the skills of their Agents.
6. The interaction review: what loses the person's work, what is invisible,
   dangerous on a phone or said in Octopus's own words, fixed in that order.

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

## 3. Channels — what can connect to Octopus Agents

Plan: [`plans/channels.md`](plans/channels.md). Added by Archer on 2026-12-09.

A Channel reaches some of your Agents and holds the conversations with them.
Tools connect to it: Claude and Gemini over MCP first, then any other MCP
client. Slack and Telegram are not for now (Archer, 2026-12-10). The core is
one, and an adapter only translates. The person names the Agent; there is no
Router. Only the owner is answered.

1. `TurnWatch`: one answer to "is the reply final", shared with delegation and
   Applications.
2. The core, its conformance suite, and two fake adapters.
3. The MCP adapter, OAuth sign-in and the Channels page.
   *Done when* a real task given to an Agent from the Claude app and from the
   Gemini app comes back there with its result.

**Built and live** (2026-12-10; production `6ff92bd`), without Slack.

## 4. Plugins — what enriches the Octopus session interface

Plan: [`plans/plugins.md`](plans/plugins.md). Added by Archer on 2026-12-09. It
takes in MCP Apps hosting, the former item, whose design is
[`plans/mcp-apps-host.md`](plans/mcp-apps-host.md).

A Plugin is an interactive page inside a session, written to the MCP Apps
standard. It is never added on its own: it comes with a Connector or an
Application (Archer, 2026-12-10). A **custom Connector** is now an MCP server you
add by its address, in place of the hand-filled OAuth form nobody used. Cards stay the Application's own; the two share
the frame, the actions and the side panel.

1. Take out what cards and Plugins share. Nothing looks different.
2. Custom Connectors: an MCP server, added by its address. EspHub is the first.
3. The sandbox origin.
4. The Plugin host, with Connectors as the first provider.
5. Applications as the second, with no change to the host.
6. Every tier, with a real MCP App end to end.

**Built and live** (2026-12-11 to 12-13; production `b1dcf67`, tag `eco-1.0`):
all six steps. EspHub and Higgsfield are custom Connectors added by their
addresses, Higgsfield's pages work in the conversation, and Sapphire's
`pick_notes` is the first Application page, on the live app (Archer,
2026-12-13).

## 5. Skills — what an Agent knows how to do, in its person's hands

Plan: [`plans/skills.md`](plans/skills.md). Added by Archer on 2026-12-10.
**Built** (2026-12-12; per Agent 2026-12-13, before release): each skill is an
Agent's own, managed in its config — no account library, nothing under Manage
(Archer, 2026-12-13) — on every engine (confirmed on real runs), `octox skills`,
and the three-dots menu into the Agent's config. An Agent may write its own
skills, told and undoable.

Skills were treated as an implementation detail users would not care about. That
is no longer so: most of them know the word now. So a person sees which skills
each of their Agents has, and manages them explicitly.

What the plan has to settle:

- **What "manage" covers.** At least: see them, read one, add, edit, remove, and
  turn one on or off for an Agent.
- **Where they belong.** To one Agent, or to the account and shared by the Agents
  that are given them.
- **What is already there.** Each engine has skills of its own, and a working
  directory can carry some too. The page should show where each comes from and
  which can be changed.
- **One skill on every engine.** How Claude Code, Codex and Antigravity each find
  skills goes behind the harness contract, like memory does. An Agent that
  changes engine keeps its skills.
- **Trust.** A skill is instructions, and sometimes scripts, that run with the
  Agent's access. One brought in from outside is shown before it is added.
- **Who may write one.** Whether an Agent can add or change its own skills, and
  how its person hears of it.

**The way into an Agent's config changes with it** (Archer, 2026-12-10). Today
it opens by double-clicking the Agent's row in the sidebar, which nothing on
screen says, so skills there would go unseen. Instead each row gets one
three-dots button at its right, opening a short menu:

- **New chat**
- **Config**
- **Unpin** (**Pin**, on a row that is there only because it needs you)

Most used first (Archer, 2026-12-13). The menu takes the place of the pin and
"+" icons that appear on hover and of the double-click. It stays while the Agent
is running, when the "+" is gone today. On a touch screen it shows on the Agent
that is unfolded and on no folded one (`ui-principles.md` §3). The system Agent
cannot be unpinned, so its menu leaves that out.

## 6. The interaction review — buttons, menus and dialogs, at a desk and on a phone

Plan: [`plans/interaction-review.md`](plans/interaction-review.md). Added by
Archer on 2026-12-11, last on the list.

Every page, menu and dialog was screenshotted at a desk and on a phone, with a
real turn in the conversation, and each finding checked against the code. In
the order to fix them:

1. **First** (§1): a message sent on a weak network lost with all its text (shown at once instead, with "!" and Retry, kept across a reload, sent when the network is back, never twice); a Connector disconnected by one stray tap on a phone; an
   answer nobody gave shown as the person's; Settings opening under the
   phone's drawer; names broken one letter to a line on a phone; a "+" the home
   screen points at that is not there.
2. **Next** (§2): Octopus's wiring shown as words (raw commands, JSON, internal
   names); an engine chip that is a sign-in picker and is missing on a phone;
   slash commands that need Enter twice; Schedules and Channels with nothing to
   start; an Agent's settings that are hard to find; example text that reads as
   an Agent's own; grey text too faint to read; phone headers that cut titles.
3. **Smaller** (§3), and what works and stays (§4).

Item 5's three-dots menu is also the fix for §2.11, so the two are done together.

**Built (2026-12-13)**, every item of §1–§3, each with a test that fails without
it: the weak network first, then what was dangerous, invisible or said as the
person's, Octopus's own words, and the smaller ones. What each became is under
its finding in the plan.

