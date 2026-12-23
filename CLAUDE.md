# Octopus Development Rules

## Do It Right The First Time (no MVPs, no future-polish)

**If we choose to do something, we do it perfectly — right now, in
this session.** No "minimal fix", no "MVP for now", no "we'll polish
this later". No deferral of cleanup to a "follow-up" item.

This rule is non-negotiable. Specifically that means:

- Never ship a half-done implementation and document the rest as
  "future work". If the full thing isn't worth doing right now, then
  don't start it at all.
- Never park the cleaner version in a "deferred work" note
  *instead* of doing it. Genuine deferrals (work that needs a real
  second use case, an external dep, or a user decision) belong in
  the relevant plan doc's §10 "What this defers"; nothing else is a
  legitimate place to stash "felt too long".
- Never add a comment like `# TODO: handle X properly later` or `#
  HACK: works for now`. If `X` matters, handle it in this change.
  If it doesn't matter, delete the comment.
- When the user asks "fix this", interpret it as "fix it the way a
  careful engineer with infinite time would" — not "ship the
  smallest patch that no longer crashes".
- "MVP" is not a status the user has to accept. There is no future
  in which a later session will go back and polish; in the AI era
  we have the bandwidth to do it right *now*, here, in one go.

This rule exists because past sessions repeatedly took the shortcut
and then had to be told to go back and do the real thing. Skip the
shortcut. Do the real thing the first time.

## Security Never at the Cost of the User's Experience

Archer, 2026-12-13: **做安全工作，除非面临巨大风险，例如我的私钥泄露。否则一定要在不影响用户体验的情况下进行。**
Security work is done without hurting the user's experience — unless the risk
is enormous (a leaked private key, a secret exposed, one account reaching
another's data). Only then may safety cost usability.

That means, before any change that tightens something — a rule in an Agent's
guide, an owner check, a capability default, a gate, a confirmation:

- Find out who already does that work today (`octox ledger`, `octox sessions
  read`, the transcripts) and keep it working **in the same change**. If
  keeping it needs a new verb or route, build that first.
- Within one account, grant broadly: an Agent works on any of its person's
  apps, not only the ones it made. What stays the person's alone is signing in,
  secrets, other accounts, and their own consents.
- Never ship a restriction and then ask the person how to undo it. If an Agent
  reports it is blocked, unblock it at once and say so.

This rule exists because on 2026-12-13 "go through `octox` only" and an "own
Agent only" check on `octox apps exec` stopped real work — Weber's whole job in
the Sapphire vault — and the fix had to be pulled out of the person.

## After Every Code Change

You MUST verify your changes before considering them done:

1. **Backend unit tests**: `.venv/bin/pytest tests/ -v` (3,097 tests; all of them
   run on a dev box with the three CLIs installed and signed in — a skip means a
   lapsed login, not a passing suite). The real-CLI tier is selected by marker,
   not by listing filenames:

   - `pytest -m "not real"` — the hermetic tier: 3,004 tests, ~155 s, no CLI
     required. This is what the pre-commit hook and `scripts/check.sh` run.
   - `pytest -m real` — the 93 tests that drive a live model. `real_claude`
     (45), `real_codex` (23) and `real_agy` (23) want a CLI that is installed
     *and signed in*; one two-hop case carries both of the first two.
     `real_agy` signs in through a credential home named by `AGY_TEST_HOME`
     (the sandbox's `with-agy-home`), because agy keeps its sign-in nowhere a
     test could find by itself. `claude_bin` (1) and `codex_bin` (2) want only
     the binary, because a test of `codex login` must not require already
     being logged in.

   The markers resolve in `tests/conftest.py:pytest_runtest_setup`, so the
   availability probe fires at setup and never at import — evaluating it at
   import is what used to make a plain `--collect-only` spawn a real `claude`
   call (16.44 s vs 0.80 s). Run with the nvm bin prepended so `codex`
   resolves (see Conventions).
2. **Frontend unit tests**: `cd web && bun run test` (777 tests)
3. **TypeScript check**: `cd web && bun run typecheck` (`tsc -b --force`).
   Not `tsc --noEmit`: `web/tsconfig.json` is a solution file — `"files": []`
   plus two references — so `--noEmit` on it checks *zero* files and exits 0
   whatever is broken. It passed for months while `bun run build` failed.
4. **E2E tests**: `cd web && bun run test:e2e` (188 tests, no skips, ~6 min,
   Playwright auto-starts servers). It *is* the two buckets, run as two
   invocations — not one run that covers both. The accounts spec needs a second
   backend and dev server of its own (`playwright.config.ts`: claiming an
   install retires the token every other spec signs in with), and with those two
   idle servers up the real-CLI half failed a different Chat test on each of two
   runs. So the buckets are also the unit of iteration —
   `bun run test:e2e:fast` (136 pure-UI tests, ~65 s — login / accounts /
   sessions /
   dialogs / sidebar / sidebar pins / virtualized chat / attachments / etc.) and
   `bun run test:e2e:llm` (52 real-LLM tests, ~5 min, **one worker** — two
   concurrent real-CLI turns on this box time out about one run in three, a
   different test each time, and serially the bucket is faster anyway — chat, /schedule,
   an agent scheduling itself, /showme, /reset, `octox bg run`, `octox ask`, agent-collaboration,
   notifier, codex sign-in, an Antigravity turn, handoff/pull). Anything that drives a real
   `claude` / `codex` turn carries `@llm` in its describe title; the
   `:fast` script uses `--grep-invert @llm`. `codex.spec.ts` needs a
   signed-in `codex` (`codex login --device-auth`); a lapsed login fails
   it rather than hiding it. `antigravity.spec.ts` needs `agy` and a signed-in
   home in `AGY_TEST_HOME`. The run listens on 8765 / 5174 (and 8766 / 5175
   for the accounts pair); when any of them is someone else's, move them with
   `OCTOPUS_E2E_API_PORT`, `OCTOPUS_E2E_WEB_PORT`, `OCTOPUS_E2E_ACCOUNTS_PORT`,
   `OCTOPUS_E2E_ACCOUNTS_WEB_PORT`. A spec takes its URLs from
   `playwright.config.ts` (`E2E_SERVER`, `E2E_WEB`), never a literal port.

**Zero test failures are acceptable.** All tests must pass before committing. If a test fails, investigate and fix it — do not ignore, skip, or dismiss any failure as "flaky" or "pre-existing".

## Test Coverage

| Suite | Tool | Command | Count | Scope |
|-------|------|---------|-------|-------|
| Backend unit | pytest | `pytest -m "not real"` | 3004 | The whole backend, hermetically: usage (each engine's turn report, the recorder's difference, list prices, history read and placed once, `/api/v1/usage` by whom it may be), config, models, session manager, database + migrations, REST + WS routers, harness layer, connectors (OAuth, typed credentials, host-executed actions and their confirmation), delegations (and one from before a restart read back from its session), applications, scheduler, token rotation, accounts + keys + workspace confinement + tenant isolation (behavioural *and* structural — no route may go unscoped), the in-process connector MCP namespaces, an agent's ten capabilities (their scopes, the guide, the migration from `mcp_servers`; making an Agent that can do no more than its maker, an app copied only from the session's own work, a new version of an app put in by any Agent that makes apps with its data left byte for byte and its emoji set or cleared, a command run inside any app's code or data by any Agent that uses apps, its backend restarted and its log read; the gate over the person's own routes for every kind of bearer, and an Agent acting for its person through `octox api`) and which shell calls are `octox` calls, `octox ask` answered as a turn, when an asked-for answer is final (`turn_watch.py`), monitoring, and the Runtime interface (LocalRuntime *and* RemoteRuntime over the wire protocol against the provider conformance suite, the server-side ensure/release lifecycle, every spawn site and file access going through it, offline at every caller, history migration and rollback), artifacts' versions, restore and thumbnails, and `/api/v1` (every route one scope, each caller kind, tenant and own-session limits, paging, monitor events/samples/logs) with the `octox` client over it, and the Ledger (its writer off the bus, backfill, and `Caller.may_read_agent` on every v1 read of another agent's work), a question ending explicitly (withdrawn at turn end, interrupt, archive; a SIGTERM with a Confirm long-poll open exits at once), and whose clock a schedule runs on (the person's reported time zone, adopted at bootstrap), and the Antigravity backend — the ACP transport and tool policy, agy's recorded turns mapped onto the transcript's vocabulary, the engine against a scripted agy (steer, cancel, stale load, unknown model, not signed in, the agent dying, a question, fork), Google sign-in against a fake `agy acp --login`; and an Application's pages (its tools and files only, never asked about, gone with the app), Skills (each one an Agent's own, versions, import through a review, laid out per turn and given to each engine its own way, writing and proposing, another Agent's skills as its work, the move from the library build), and custom Connectors against a real MCP server with a sign-in of its own (every way a client introduces itself, tokens refreshed and taken back, tools switched off, a connection per conversation, a server that is down, which addresses, whose it is); and a CLI update as a release — only the admin told of one or able to start it, each pin an `ARG` of the Dockerfile; and Channels (the conformance suite over a pushed and a fetched fake: every answer once and in order, questions, files, restart, drain, isolation, and over the MCP adapter itself, signed in over HTTP; Markdown in each tool's markup; a finished session really put away; the OAuth server — PKCE, redirects, a spent code, a rotated token, every way access ends — the drop page, the person-only `/api/channels`); a message sent on a weak network taken once by its id, and an agent's change of engine leaving its conversations on theirs with the credential they ran on, and a 401 on no credential saying why, and a conversation moved to another engine in place (its sign-in, the recent history handed to the new engine once, its schedules staying with it, never while it works), a reset and a schedule's fire on their agent's engine; and a notification pushed to a person's devices when an Agent asks them (Web Push held to RFC 8291's vector, a verified VAPID token, push services only, whose devices, not for a delegate's, a Channel's or an app's question, a gone device dropped); and an Agent telling its person with `octox notify` (the device's payload, the record, a conversation's turn may, a schedule's fire only while its switch is on — a later turn of its run, a schedule gone — a delegate's, a Channel's and an app's never, the hourly cap, the switch through the API and `octox`); and an app its person allowed telling them (`server/app_notify.py`: off until allowed, for old apps and new; titled as the app, a tap opening it; that app's token or its person; the same limits; its own hourly cap; the grant the person's alone; `$OCTOPUS_NOTIFY_API`); and the skills Octopus gives every Agent (every account's, on by default, switched off for one Agent, only where its runtime has a Chromium, an own copy standing in, an upgrade rewriting the layout, `octox skills`); and sign-ins that last (a Claude sign-in as the year-long token, used to its end; one refresh per credential at a time and a lost race using the winner; an unusable named sign-in stopping the turn and saying which; the person told when an engine's sign-in or a Connector flips and two weeks before a year-long one ends). No CLI, no network beyond loopback. ~155 s. |
| Real-CLI tier | pytest | `pytest -m real` | 93 | The cases that must drive a live model: all three backends end to end (Antigravity's turn, command, write, resume, held process, steer, tool policy, models, native fork, print mode, not signed in), an agent releasing through the EndlexAPI connector (deploy, then switch only after Confirm), delegation chains, an Application hearing an agent's relay rather than the turn that asked, an agent scheduling itself and another asking it to (A2A), an agent asking the person with `octox ask` and acting on the answer turn, an agent linking a page in an app, an agent publishing an artifact, an agent calling an app's own tool, whose page its answer names, on every CLI, memory read-back, fork copy, codex login, and an agent finding its own session through `octox` on every CLI, an agent learning a sibling session's work from `octox ledger` on every CLI, the EndlexAPI connector reached from every CLI's own MCP client, a server added by its address used on every CLI, a page placed under the call it came with on every CLI, and a skill used on every engine it was given to, and kept by an agent and used on its next turn, an agent adding an app it wrote with `octox apps create` on every CLI, and making an Agent no stronger than itself, and an Agent acting for its person through `octox api`, and running its app's own script through `octox apps exec`, on every CLI, and a reminder's run notifying only while its schedule may, on Claude and Codex, and "remind me…" setting a schedule that may, and a new Agent finding the built-in browser and reading a page only its JavaScript writes, on every CLI. Needs a signed-in CLI. |
| Frontend unit | vitest | `cd web && bun run test` | 777 | Zustand store (older pages prepended with the list's start moved in the same update), `useWebSocket`, and every component with logic worth pinning — delegation and sub-agent cards, fork dialog, app icons and backends, streaming buffer, sidebar fold and pins, the All tab, mobile drawer, viewport height, the sign-in screen's two eras, the account page, the file viewer and its sources, app links, the app panel and its store, the artifact card by kind (server thumbnail, pdf.js first page, excerpt, table corner, page title, version badge; missing and edited) and Save as artifact, app-tool data cards (fixed heights from their shape, live versions), the Artifacts app's Markdown renderer, a connector's typed-credentials form, a custom Connector's form (only what its server asks for) and its tools and Agents, a Connector's page (asked before it shows, absent without pages, kept in place when its Connector is gone) and the MCP Apps host protocol message by message and against the MCP Apps library's own `App` and schemas, the one frame and the one way out of what is drawn in a conversation (`SessionFrame`, `act()`, and every kind held to them), an Agent's config in tabs (General, Skills, Tools, Sharing; a dot for one with unsaved changes), its Skills tab and a skill's page, and the card an agent's skill change draws, and the card for an Agent or app an agent made (opened, Undo, live with the account's lists), each Agent row's and each Application row's menu, an app's connector picker, an agent's reading settings (Ledger and Channels), the Channels page drawn from kinds that do not exist, the page that lets an app in, a session put away while you read it and brought back by a follow-up, a withdrawn question, the browser's time-zone report, a render error kept to its own part of the page (a Connector's page, a message, Octopus itself) and a tab left open across a release asked to reload, a late agent save that must not end a reopened form, and the Engines page's sign-in drawn from the server's backend list (Antigravity's paste-back, a device code's label, a renewal in place), and an outdated CLI's Update, the admin's only; a message sent on a weak network (shown at once, waiting, failed with Retry and Edit, kept across a reload) and the box's draft per conversation, and a conversation's engine told truthfully — the header chip by the server's credential rule, the notice when its agent moved engine (closed for good, or moving the conversation there), a conversation moved to any engine from the header, the agent form's note before saving; an Agent's routine steps folded into one row (what folds and what never does, a run growing, a page landing above it) and this browser's notifications (what each browser is offered, on and off, closed once answered); and iOS's automatic zoom kept off; `octox notify`'s card, a schedule's Notify me switch and its last notification, and what an Agent told closed once its conversation is opened; the account menu (Account, Notifications, Archived sessions) and the Notifications page, with its App notifications (each of the person's apps, off until turned on; Octopus's own not listed) and `?app=`; the built-in skills in an Agent's Skills tab (switched off, why one is not given, read, made its own); a year-long sign-in's "valid until" and Renew, and `?view=`. ~4 s. |
| E2E | Playwright | `cd web && bun run test:e2e` | 188 | The product as a user meets it, in a real browser: login (and the interface's fonts served by Octopus itself, nothing fetched from another host), sessions, real Claude turns, steering, queue + interrupt, mobile layout (a row's menu on touch only on the row chosen, and each sidebar column's dots measured under its +, on a phone and an iPad), connectors (an EndlexAPI connector against a fake console, and a real turn that switches only after Confirm; a custom Connector signed in to in the server's own tab, a tool switched off, disconnected; a real Agent's call whose page is drawn under it on the pages origin, with no Octopus cookie or API in reach, calling its own tool, asking before a link or a message, beside the chat and again after a reload; an Application's page under a real Agent's `octox apps call`, shown at once and reaching its own app's tool), applications, the file preview, an app in the side panel, Artifacts (an upload, Save as artifact, the sandboxed HTML page, gallery thumbnails, a PDF drawn by pdf.js, image stepping, versions with diff and restore, the phone layout), app-tool cards (drawn, opened, updated live by the app's backend, kept across a reload), sidebar pins (drag + keyboard reorder), `/rewind`, the Monitor application (the operator's, opened from the sidebar), AgentBoard (lanes, filters, an item's timeline, following work live) and an agent's two Ledger settings, Antigravity's sign-in and a real Antigravity chat turn, Skills (an Agent's own, in its config from its row's menu: written, changed, compared, restored, switched off and archived, and not another Agent's; a real Agent keeping a skill and its card's Undo), a real Agent adding an app it wrote with `octox apps create` (its card opens it in the side panel, Undo archives it), an outdated CLI handed to an agent to release, a conversation left on another engine than its agent saying so, its notice closed across a reload, and the conversation moved there in place and back from the header, a message on a weak network (lost, offline, retried and shown once), and accounts end to end (claim the install, invite, register, isolation, sign-out, password change) and Channels (an outside app let in, refused, disconnected, the drop page and both pages on a phone; a real Agent answering it with a file from that phone) against a backend of their own; a conversation of mostly folded steps opening at its newest message and paging back without moving; a push shown by Octopus's own service worker and its tap opening the conversation, an Agent's `octox notify` shown under its conversation's tag (quiet when asked), and a schedule's Notify me switch; an app's real backend refused, allowed on the Notifications page, then telling its person through `$OCTOPUS_NOTIFY_API`, its push tapped and `?app=` opening the app; a new Agent's built-in browser skill, switched off for it alone, read and made its own; a reconnect push and its tap opening the Engines page; the Usage app (its tiles, ranges and tables, and a real Claude turn counted when it ends, under its engine and its conversation); the public privacy policy. `:fast` (136, ~80 s) skips the `@llm` half; `:llm` (52, ~5 min) is the rest, and `test:e2e` is the two in sequence. |

For what any individual test covers, ask the suite rather than this table:
`pytest --collect-only -q`, or `-m real` / `-m "not real"` to see a tier. A
hand-written inventory of 3,097 tests cannot stay true, and it cost ~16 KB of
every session's context to try.

## Project Structure

### Core

- `server/` — Python backend (FastAPI)
- `server/cli.py` — CLI entry point (`serve`, `handoff`, `pull`)
- `server/database.py` — SQLite persistence layer
- `server/scheduler.py` — APScheduler-based recurring task runner
- `server/jsonl_parser.py` — Claude Code JSONL session parser
- `server/jsonl_writer.py` — JSONL writer for session export
- `server/routers/` — REST + WebSocket routers (`sessions`, `schedules`, `agents`, `applications`, `credentials`, `connectors`, `channels`, `delegations`, `preferences`, `ws`). `preferences` is the person's time zone, reported by the browser (`web/src/lib/reportTimezone.ts`); a schedule whose zone is not named takes it rather than the server's, which in Docker is UTC (`docs/plans/schedule-tool.md` §10).
- `server/fork_helpers.py` — Pure helpers for session tree-rewind (`/rewind`): git-anchor capture at turn-start, side-effect classification over parent rows, safe-revert preflight + git-stash execution. Backend-agnostic and side-effect-contained.
- `docs/plans/token-rotation.md` — `OCTOPUS_AUTH_TOKEN` is both the
  credential clients send and the key `crypto.py` derives to encrypt every
  stored secret, so changing it is one server-side operation (`POST
  /api/auth/rotate`): re-key the secrets, rewrite the env files, swap the live
  setting, drop the processes carrying the old one, and hand the new token to
  the clients already holding the old one. No restart, nothing to edit by hand.
- `docs/plans/scheduled-runs.md` — What a scheduled fire is: the overlap
  guard that stops a slow schedule stacking runs, the `[scheduled:…]` marker
  that tells an agent nobody is waiting to answer questions, and
  `last_run_session_id` linking "last run" to the session it happened in.
- `docs/plans/native-subagents.md` — Native sub-agents, surfaced: Claude
  Code's `Task`/`Agent` runs and Codex's `spawn_agent`/`wait` collaboration
  calls normalized onto one `SubagentUpdate`, shown as a live card keyed on
  the spawning tool call's id (never its name — the CLIs rename it), and
  `agents.subagents` → `--agents` so an Octopus agent brings its own helpers.
- `server/app_agent.py` — The conversations a *running* application holds with an agent (`docs/plans/app-agent-access.md`): `/apps/{id}/agent/{agents,conversations,ask,chat}`, mounted under the app's own path so its page reaches them at `agent/…` relative to itself and its backend reaches them with the scoped `OCTOPUS_APP_TOKEN`. A conversation is a real session (`origin='app'`, `sessions.app_id`), so it resumes across turns and can be read in the chat view; the manager registers a turn on the broadcast bus *before* starting it and converts session events into the vocabulary an app consumes (`delta`, `message`, `tool`, `question`, `done`, `error`), streamed as SSE by `chat` or awaited whole by `ask`.
- `server/app_backends.py` — Supervised backend processes for Applications (`docs/plans/application-backends.md`): an app declares a backend with an executable `start.sh` at its root (optionally `install.sh`), Octopus allocates a port, runs them with a minimal environment, waits for the port to accept, proxies `/apps/{id}/api/*` to it, and stops it when idle. Three directories with three owners: `<slug>/` code (rewritten by a rebuild), `<slug>.data/` the app's own state (never touched), `<slug>.runtime/` installed dependencies (deletable to force a clean reinstall).
- `docs/plans/deploy-pipeline.md` — Octopus as EndlexAPI deploys it, in
  Docker. `Dockerfile` (toolchain → deps → web → **gates** → runtime: the
  hermetic tier, vitest and tsc run inside the build, so no image exists for a
  commit that fails them) and `uv.lock`. `server/instance.py` is the process's
  own state — build (`release.json`), **passive** (`OCTOPUS_PASSIVE`: a copy of
  the data, starts nothing, refuses writes and turns) and **draining** (a
  release is waiting; new work is refused, work in flight finishes, schedule
  fires are owed in `schedules.deferred_fire_at`). `server/routers/admin.py`
  is `/api/admin/{activity,drain}`, deploy token only. `OCTOPUS_DATA_DIR` puts
  every path setting not given explicitly under one directory
  (`DATA_DIR_LAYOUT`); `tests/test_config.py` fails for a path setting
  missing from it.
### Applications

- `server/applications.py` — Applications (`docs/plans/applications.md`): agent-built static web apps. Owns the app directory under `~/.octopus/applications`, the *build session* (a normal session with `origin='application'` whose working dir is the app dir), and a `building|ready|failed` status **derived** from whether the entrypoint exists when a build turn ends — the manager subscribes to the SessionManager broadcast bus (the DelegationManager pattern), so a change typed straight into the build session updates the badge too. `POST /{id}/build` runs another turn in that same session. Archiving
(`POST /{id}/archive` / `/unarchive`) keeps the row **and** the files so the
Applications page's Archived section can restore an app exactly as it was;
the name index is live-only, so an archived name frees up (same rule as
agents, which gained `POST /api/agents/{id}/unarchive` for the same section).
- `server/routers/applications.py` — `/api/applications` CRUD **plus** `/apps/{id}/{path}` — the app itself, streamed out of its directory with traversal + symlink guards, `Cache-Control: no-store`, and bearer / `?token=` / `octopus_app_token`-cookie auth (an iframe can't send an Authorization header)
- `server/app_manifest.py` + `server/api_v1/apps.py` — Applications in the conversation (`docs/plans/apps-in-the-conversation.md` §4, §9). A link is `{app, target}`, opened at `/apps/{app}/{target}`; `normalize_target` keeps a target inside the app (no scheme, no absolute path, no `..` even percent-encoded, not `api/` or `agent/`). An app declares its pages in an `octopus.json` (`links`, `navigate: hash|message`), read live through the runtime and leniently — a broken manifest is the empty one. `octox apps list` / `open` sit on `/api/v1/apps{,/{app}/open}`; `open` prints `{"link": …}` JSON that the conversation's `AppLinkCard` reads back from the call's own tool_result. `web/src/components/AppPanel.tsx` is the session page's split (chat | app, a sheet on a phone) and the `octopus:v1:*` postMessage protocol, accepted only from the frame it mounted; `stores/panelStore.ts` the per-session back stack, where `seq` (not `target`) is what moves the frame, so an app reporting its own location is never sent back there.
- `server/bundled_apps.py` + `apps/` — Applications that ship with Octopus (`docs/plans/apps-in-the-conversation.md` §7). Source in the repo at `apps/<slug>/`, listed in `BUNDLED_APPS`, read-only from the install through `InstallFiles` (never the account's runtime). One `applications` row per account per app (`bundled` = the slug, unique per owner archived or not), made by `sync` at startup and `install_for` at account creation / bootstrap; `sync` also refreshes a shipped row's description, entry page and status and archives the rows of an app no longer shipped. `app_files(row)` is where every app read starts, so routes never branch on the kind. A bundled app is never built, has no backend, cannot be deleted while it ships, and changes by **Fork** (`POST /api/applications/{id}/fork`) into an ordinary app the account owns.
- `server/artifacts.py` + `server/routers/artifacts.py` + `server/api_v1/artifacts.py` + `apps/artifacts/` — Artifacts (`docs/plans/apps-in-the-conversation.md` §6): an artifact is a **reference** to a file — in the session's working directory, or an upload — never a copy. `artifacts` is `UNIQUE (session_id, path)` (publishing again updates, it doesn't add), stores no size or mtime (statted live; a deleted file is shown as missing), and is re-confined on every read (`resolve_safe_path` for a published file, the attachment store for an upload). Three ways in: every upload (`origin='upload'`, recorded in the upload request; older uploads backfilled once at startup), the agent's `octox artifacts publish <path> [--title …]` (`agent`, `/api/v1/artifacts`), and the viewer's "Save as artifact" (`user`). The publish result `{artifact, link, note}` is what the conversation's card reads (`artifactOutcome`); `link` points into the account's bundled **Artifacts** app (`#/a/<id>`), which lists, filters and searches, renders by kind — HTML only inside a `sandbox="allow-scripts"` `srcdoc` frame, every file fetched as a blob with the bearer so no token is ever in a URL — and asks the SPA to go to an artifact's conversation with `octopus:v1:session`, which the SPA honours only for a session the account can read.
- `server/app_tools.py` — App tools and live cards (`docs/plans/app-tools-and-cards.md`): an app's `octopus.json` declares `tools` (name, description, JSON-Schema `input_schema`, an `endpoint` under `api/`); `octox apps tools <app>` lists them, `octox apps call` (`POST /api/v1/apps/{app}/tools/{tool}`, the app by id, name or key) validates the arguments and POSTs `{tool, arguments, card_id, session_id}` to the backend with `X-Octopus-App-Token`, and the answer is `{text, card}`. A card is data in a closed vocabulary (`models.AppCard`: `list`/`summary`/`media`/`progress`, ≤4 KB, targets inside the app, images the app's own files) drawn by `web/src/components/DataCard.tsx`; `app_cards` keeps its latest version, its first version fixes its **shape** (so its height), and the backend moves it on with `PUT $OCTOPUS_CARDS_API/<card_id>` (`/apps/{id}/octopus/cards/…`; version 409, shape 422), broadcast as `app_card_updated` and snapshot at `GET /api/sessions/{sid}/cards`. The built-in cards are live too: the app link follows its app's status, and `ArtifactCard.tsx` draws an artifact by its kind and says missing / edited from `artifact_saved`, which publish, save and upload broadcast.
- `docs/plans/artifacts-gallery-and-versions.md` — The Artifacts app as a gallery and a viewer, and an artifact's history. `artifact_versions` keeps a numbered version per publish of changed bytes (a snapshot ≤25 MB under `<attachments>/.artifacts/<id>/`, the newest 20 keep their bytes; an upload's v1 is the attachment itself); `POST /api/artifacts/{id}/versions/{n}/restore` writes one back and keeps the result as a new version. Thumbnails are made server-side with Pillow (WebP, 480/960 px, keyed on size+mtime so the URL is immutable, a `.none` marker so a bad file is tried once). pdf.js comes from `pdfjs-dist`, published by `web/vite.config.ts` at `/vendor/pdfjs/` and loaded on demand by both the chat card (`web/src/lib/pdfjs.ts`) and the app (`apps/artifacts/pdfview.js`); `apps/artifacts/diff.js` is the version diff.
- `server/usage/` + `server/db/usage.py` + `server/api_v1/usage.py` + `apps/usage/` — Usage (`docs/plans/usage.md`): what every engine and Agent spent. Each engine's parser reads its turn report into a `TurnUsage` on `result` (`HarnessEvent.usage`: Claude's turn `usage` and per-model running `modelUsage` with its own list-basis `costUSD`; Codex's `turn.completed.usage`, its model from the rollout through the profile's `usage_model`; agy's prompt-result usage under the session's model), and `usage/recorder.py` writes `usage_records` — the difference of the running totals from the same engine session's last turn row when there is one, else the turn priced from `usage/pricing.py`'s list-price table (Anthropic, Google, OpenAI; exact id, then family, else unpriced). History is backfilled once in the background (`usage/backfill.py`, stamps `usage_live_since` / `usage_backfilled_at`) from each profile's `usage_history` reader — Claude transcripts, Codex rollouts, agy conversation stores — placed by resume id, then by working directory and the session's Ledger life, else "outside" Octopus or "unplaced". `/api/v1/usage/{summary,sessions}` (`usage:read`, every person and session; a session's unreadable Agents fold into `~other`) buckets by day or by a week starting at any weekday and hour in the caller's time zone; `octox usage`; the bundled, pinned **Usage** app draws it.
- `server/agent_manager.py` — Agent CRUD (durable assistant definitions that own sessions/schedules)
- `server/skills.py` + `server/db/skills.py` + `server/routers/skills.py` + `server/api_v1/skills.py` — Skills (`docs/plans/skills.md`): each skill (a SKILL.md directory) is one Agent's own, managed in that Agent's config — `/api/agents/{agent}/skills…`, no account library, nothing under Manage (Archer, 2026-12-13) — every change a version in the account's runtime (`<skills_dir>/<id>/v<n>/`), switched off without being archived; imported from a URL or a zip through a review that shows scripts in full. A database from the library build is moved once at startup (`SkillManager.migrate_per_agent`). `SessionManager.skill_library` lays an Agent's enabled skills out per turn in its own directory, shaped as a plugin, and `RuntimeProfile.skills` says how its engine takes them (`plugin_dir`: Claude Code's `--plugin-dir`; `listed`: Codex and Antigravity are told each skill and its SKILL.md path in the system prompt) — confirmed on real runs; nothing goes into a sign-in's shared home or the working dir. An Agent with the `skills` capability writes its own through `octox skills write`/`propose`: it changes only its agent-written skills, proposes a change to one its person wrote, and its person sees each change as a card with Undo. Skills that ship with Octopus (`docs/plans/platform-skills.md`, `server/bundled_skills.py`, source in `skills/<name>/`, the browser first) are given to every Agent of every account, on until its person switches one off for an Agent (`agent_builtin_skills_off`), only where its runtime has what the skill `requires`, and not while the Agent has its own of the same name; laid out with the Agent's own. `web/src/components/AgentSkills.tsx` (the Agent's Skills section and a skill's page; its Built in section and `BuiltinSkill.tsx`), `SkillView.tsx`, `SkillCard.tsx`; each Agent row's three-dots menu (New chat, Config, Pin/Unpin — most used first) is in `SidebarAgents.tsx`.
- `server/agent_memory.py` — Per-agent native memory (`docs/plans/memory.md`): one canonical markdown dir per agent (`<agents_dir>/<id>/memory/`), shared by both harnesses. Claude points its auto-memory at it via `CLAUDE_COWORK_MEMORY_PATH_OVERRIDE`; Codex via an injected `developer_instructions` blurb naming the dir (its native `features.memories` pipeline is unused — it doesn't run in headless `exec`). Memory is decoupled from both harnesses' config/auth dirs — `CLAUDE_CONFIG_DIR` and `CODEX_HOME` are never touched, so auth and `--resume` transcripts are unaffected. Pure path helpers + idempotent provisioning.
### Accounts

- `docs/plans/multi-tenancy.md` — one site, many people: the label becomes a
  username, the token becomes a password, and every account gets its own rows,
  keys and directories. The install itself is an era: before the first account
  `OCTOPUS_AUTH_TOKEN` is the way in and `user_id` is NULL on every row; after
  it, the token opens nothing and every row has an owner. `POST
  /api/auth/bootstrap` is the one-way door between the two — it re-encrypts
  every stored secret under the new account's key, adopts the orphan rows *and
  the live `Session` objects*, and keeps the working directories the existing
  sessions already use as that account's `extra_roots`.
- `server/users.py` — accounts: scrypt password hashing (stdlib, so no new
  dependency), `UserManager` (create / authenticate / set-password / disable /
  issue-token / resolve-token / invites / register). A password is spent once
  for a bearer that can be revoked without changing it; the row keeps only
  digests.
- `server/crypto.py` — `master_key()` (env wins, else a 0600 file created with
  `O_EXCL`) plus per-account DEK wrap/unwrap. Generating the key rather than
  demanding one is deliberate: a key an operator has to invent is a key that
  ends up guessable or lost, and losing it loses every stored secret.
- `server/workspace.py` — `paths_for(user_id)`: every `settings.*_dir` as a
  function of an account, with the pre-accounts answer being the legacy layout.
  `confine()` resolves symlinks *before* comparing, because a check against the
  literal path is decoration.
- `server/bootstrap.py` — the upgrade above, in one operation, reporting what it
  moved rather than asking to be trusted.
- `server/db/users.py` — `users` / `invites` / `auth_tokens`, `adopt_orphan_rows`
  (idempotent by `user_id IS NULL`, not by a ledger stamp), and `claim_invite`
  whose use-count check is inside the UPDATE so two registrations cannot both
  win the last use.
- `web/src/components/SignIn.tsx` / `AccountPage.tsx` — the sign-in screen asks
  whichever question the install can answer (`GET /api/auth/state`), and the
  account page is where an install becomes an account, a password changes, and
  an admin manages invites and people.

### Agents, memory and delegation

- `server/turn_watch.py` — When an asked-for answer is final
  (`docs/plans/channels.md` §2). An agent that asks another agent or its person
  ends its turn and is *owed* a reply; the answer is the end of the first turn
  that leaves nothing owed. `SessionManager.turn_watch` is the one instance;
  delegations and `app_agent.py` wait on it, and nothing else may decide that an
  agent is done by listening for `result`.
- `server/channels/` — Channels: what connects to Octopus Agents from outside
  (`docs/plans/channels.md`). One Channel is one outside app: connecting it makes
  the Channel under the app's own name, its person can rename it, and the same
  app signing in again finds it (`channel_of_app`: name *and* return host). It is
  stored as two rows under one id, which only `server/db/channels.py` knows. One
  core for every tool: `contract` (the values
  and the one `ChannelAdapter` protocol; all an adapter may import), `core`
  (`ChannelManager`: seen once → known person → conversation → Agent →
  exchange, watched by `TurnWatch`), `outbox` (an answer is a row first;
  `pushed` tools are sent it, `fetched` ones read it), `render` (Markdown in
  each tool's markup, cut between blocks), `conformance` (the suite every
  adapter passes; `tests/channel_bench.py` is its two opposite fakes). A
  difference between tools is a trait on `ChannelKind`: nothing outside
  `adapters/` names a kind. `agents.channels_may_read` says whether a Channel
  may read an agent's past work. `archive_when_idle` is how a finished session
  (a Channel's, a delegation's) is put away: asked when its queue runs dry,
  never inside the turn that finishes it. An adapter is handed one thing, the
  `Desk` (`desk.py`): Octopus for one Channel, and past work through the
  same `/api/v1` functions and `may_read_agent` as everybody (`Caller` of kind
  `channel`). `adapters/mcp.py` is Claude, Gemini and any MCP client, served at
  `/channels/mcp` by `web.py` with the one-time drop page (`drop.html`) and
  signed file links (`links.py`). `server/routers/channels.py` is the person's
  page; an agent only reads (`octox channels list`).
- `server/oauth_server.py` — Octopus as an OAuth 2.1 authorization server, so an
  outside app signs in to an account (`docs/plans/channels.md` §5): dynamic
  registration, PKCE, hour-long access tokens bound to one address, all digests
  at rest. The person decides at `/?allow=<request>` (`AllowPage.tsx`), which
  `SpaFiles` in `main.py` never lets be framed; `/?session=<id>` opens a
  conversation (`web/src/lib/pageLink.ts`). `server/public_url.py` is Octopus's
  own address: the setting, else the one the request came to; a Channel
  remembers its own for links made later.
- `server/delegations.py` — Agent-to-agent delegation manager (`docs/plans/agent-collaboration.md`). Subscribes to the SessionManager broadcast bus; on a tracked child session's `assistant_text` / `result` / `error` / `question_request` events, captures + finalises and injects an `[agent-reply:<name> delegation=<id>]` (or `agent-question`, or `agent-error`) follow-up turn into the parent session via the same `start_message` path bg-task delivery uses. Cycle and depth-3 guards walk `parent_session_id`. `answer_pending_question(delegation_id, choice)` drains the child's oldest pending question on the parent's behalf — same Event-signal machinery the human UI uses (first to drain wins). The delegation id IS the child session id; no parallel id space, no new persistence table.
- `server/capabilities.py` + `server/harness/octo_guide.py` + `server/harness/octo_call.py` — `octox` is the one way an agent reaches Octopus (`docs/plans/octo-cli.md` §8). An agent's ten **capabilities** (`agents.capabilities`: `bg`, `schedule`, `delegate`, `ask`, `artifacts`, `apps`, `skills`, `create_agents`, `create_apps`, `act_for_you` — every one on by default for every Agent of every account, each a switch its person may turn off, `octo-cli.md` §8.14; a made Agent can do no more than its maker, `octo-cli.md` §8.10; `act_for_you` is the person's own routes through `octox api`, all but signing in and their consents, §8.11) are each one `/api/v1` write scope a session gets (`api_v1/caller.py`); reads need none. A schedule is only ever its own agent's — another agent is asked (`octox agents ask`) to schedule itself. The turn's system prompt is `render_octo_guide(capabilities, shell_note=profile.shell_note)`: a section per capability and nothing about the rest. `octox ask` returns at once and the answer arrives as a `[user-answer question=<id>]` turn (`create_pending_question(answer_as_turn=True)`); a delegation whose child ends its turn on such a question stays open. The conversation's cards key on `message.octo` = `{noun, verb, args}`: `octo_call.recognize` reads a shell command with `octox`'s own parser (after each profile's `shell_command` unwraps its CLI's shell call), live on the frame and recomputed for every stored row on read (`db/history._as_message`), so nothing is stored; `web/src/lib/octoCall.ts` is the client half, which also knows the old `mcp__*` names. `agents.mcp_servers` is legacy, frozen for rollback.
### `octox` and `/api/v1`

- `docs/plans/octo-cli.md` §7 — One interface layer, one client. `server/api_v1/` is `/api/v1` (agents, sessions + transcripts, schedules, bg, monitor): every route names exactly one scope through `require(scope)` (`caller.py`), and the `Caller` is a person (account bearer; `monitor:read` only for an admin), the operator (the install token, before accounts), or a session (its per-session bearer — reads across its account, writes only its own agent and session, write scopes only with the matching tool, refused once the session is not live). Lists page by keyset cursor (`paging.py`, ≤200); long text is capped inline and lifted with `full`. `monitor` adds raw `events` / `samples` and `logs` from `server/monitor/logbuffer.py`, an in-process ring of the server's own log (bearers redacted), so an SRE needs neither `sqlite3` nor journald.
- `docs/plans/ledger-and-agentboard.md` — The Ledger: one item per session
  (`ledger_items`, keyed on the session id) and its timeline (`ledger_events`),
  written by `server/ledger.py`'s `LedgerManager` from the broadcast bus — the
  callback only queues (a turn awaits every subscriber), one writer task folds
  batches and backfills sessions older than it. Files written come from
  `RuntimeProfile.written_paths` / `history_written_paths`, carried on frames as
  `paths_written`. Read through `/api/v1/ledger` (`ledger:read`) and `octox
  ledger`; shown by the bundled **AgentBoard** app (`apps/agent-board/`).
  `agents.ledger_sees_others` / `ledger_shared` gate every v1 read of another
  agent's work through `Caller.may_read_agent`;
  `tests/test_ledger_api.py`'s sweep fails for a v1 read that skips it.
- `server/octo/` — the client: stdlib only (no server import, ~170 ms to start), JSON by default and `--human` tables, exit codes 0/1 server/2 usage/3 not found/4 not allowed/5 unreachable. Identity from `OCTO_TOKEN` + `OCTO_API_BASE`, else `octox login`'s `$XDG_CONFIG_HOME/octox/config.json` (0600; one saved under the old `octo/` moves on first read). `server/octo/bin/octox` is the shim `child_env.agent_path` puts first on every agent PATH. The command was `octo` until 2026-12-08 (`octo-cli.md` §8.9): renamed because the account's operations agent is called Octo; the package, `message.octo`, `OCTO_*` keep their names, and `octo_call.COMMAND_NAMES` still reads old transcripts' `octo …` calls.
- `server/person_routes.py` — who may use the person's own routes, everything under `/api/` but `/api/v1` (`docs/plans/octo-cli.md` §8.11): one middleware before routing, so no route can forget. The person's bearer passes untouched; a connector namespace's reaches only `INSTALLATION_ROUTES`; a turn's needs `act_for_you` and never reaches `PERSON_ONLY` (signing in and its secrets, accounts, letting an outside app in, the person's answers and consents). `octox api routes` / `octox api <method> <path>` are an Agent's way in; `tests/test_person_routes.py` runs the gate over every route.
- `server/octo_env.py` — `octo_env(session_id, user_id)`: the session bearer and callback base, laid under every turn's env by `HarnessRun._render` and given to every bg task. `tests/conftest.py` strips both at import, since a suite run inside a turn inherits them.

### The harness boundary

- `server/mcp_http.py` + `server/mcp_identity.py` — The connector MCP namespaces (the only MCP left: Octopus's own retired into `octox`, `docs/plans/octo-cli.md` §8), served in-process (`docs/plans/polish-2026-09.md` §4 B1): each kind is mounted at `/mcp/<kind>` over streamable-HTTP instead of spawned as a stdio subprocess per session (7 per session, ~39 MB PSS each), and identity rides in a per-session bearer because Codex has no per-server header. Every request stands alone (stateless), and the SDK runs a `def` tool body on a worker thread: these bodies call back into this same process, so on the event loop each call would wait for a reply the loop cannot serve.
- `server/deps.py` — Request-scoped dependencies (`§3 A2`): routers declare `session_manager: SessionMgr` and FastAPI resolves it, so a test overrides one dependency instead of monkeypatching a module global in every router. The singleton stays for the background paths (scheduler, delegations, bridges).
- `server/aio.py` — `drain_cancelled` / `stopped_within`: the two teardown shapes that were written as `except (asyncio.CancelledError, Exception): pass` in eight places (`§8 F4`). The cancellation is expected; anything else is the task's last words and now reaches the log.
- `server/runtime/` — Where a tenant's work executes, and where its files and session history live (`docs/plans/runtime-providers.md`, `runtime-2.0`): the `Runtime` protocol (`base` — exec, async `confine`, file ops `stat`/`realpath`/`read_file`/`write_file`/`append_file`/`list_dir`/`glob`/`make_dirs`/`remove`/`copy`/`rename`/`home`/`getenv` that raise the builtin `OSError`s, `history_*`, and `RuntimeOffline`), `LocalRuntime` — child processes on this box, its disk (`local_files`) and one SQLite history file per tenant (`local_history`) (`local`), `get_runtime()` returning the configured provider (`runtime_provider`: `local`, `remote`, or `package.module:Class`) wrapped in `ManagedRuntime`, which calls `ensure` before every `exec`, file and history op and `release` once a tenant has nothing running (`registry`), the framework-free provider conformance suite (`conformance`), and the wire protocol (§15): `wire` (framing, error kinds), `remote.RemoteRuntime` (the client — reattaching output streams, backpressure, write-behind history) and `remote_server.RuntimeServer` (the reference server, `octopus runtime serve`; `tests/test_runtime_remote.py` runs the whole conformance suite through it). Every process Octopus starts for a tenant — turn, one-shot, bg task, Application backend, `git`, `codex login` — goes through `get_runtime().exec(ExecSpec(...))`, and every file of a tenant's (uploads, prompt spills, codex homes, apps, agent memory, the file viewer) through the runtime's file ops — never `open()` or `Path` on the server; `ExecSpec.env` is only what Octopus adds, laid over a base the runtime supplies from its own machine — `agent` (LocalRuntime: the operator's environment minus `OCTOPUS_*`) or `minimal` (PATH/HOME/LANG, for an Application's scripts) — so no server variable is ever shipped to a runtime. `tunnel.py` is the one deliberate exception.
- `server/db/history.py` — Session history, stored in the owner's runtime (`runtime-providers.md` §14): the `messages` methods keep their names but read and append through `get_runtime().history_*`; the legacy `messages` table is migrated per session at startup and kept as the rollback path (`octopus history rollback` / `drop-legacy`).
- `server/file_kinds.py` — What a file is, for showing it (`docs/plans/apps-in-the-conversation.md` §3.3): `kind_of` / `mime_for` / `renderable` from a *name*, `disposition_for` (`inline` only for raster images and PDF, so nothing a user or agent names runs on Octopus's origin; `?download=1` is always `attachment`), and `describe` → `FileMeta`, the one shape the viewer opens a working-dir file, an upload or an artifact by. `web/src/lib/viewerSource.ts` is its client half: a viewer *source* and its meta / bytes / download URLs.
- `server/routers/responses.py` — `runtime_file_response`: a tenant's file streamed out of its runtime with Range / HEAD / Last-Modified, shared by attachments, the file viewer and the Application static route.
- `server/harness/` — Harness layer: the single boundary for all model/runtime interaction (`docs/plans/harness-layer.md`). One `Harness` class + one `HarnessRun` engine, configured by a `RuntimeProfile` *value* per backend kind (`claude_code`, `codex`, `antigravity`) — no per-framework subclasses. Holds `assembly` (shared per-turn MCP/system-prompt assembly), `run` (subprocess+JSONL engine + PATH helpers), `registry` (`get_harness`/`available_backends`), `login` (LoginDriver protocol). Capabilities are derived from the profile; `run_oneshot` powers backend-agnostic `/schedule` parsing.
- `docs/plans/antigravity-backend.md` — Google's Antigravity CLI (`agy`) as
  the third backend, over the Agent Client Protocol: `server/harness/acp.py`
  (the protocol, the tool policy that answers agy's permission requests) and
  `StdinMode.ACP` in `run.py` (open or load the session, steer as a further
  prompt, cancel, a turn ends on its *last* prompt's answer);
  `server/harness/antigravity.py` maps agy's tools onto Octopus's names, so
  the transcript, Ledger and `octox` cards learn nothing new. A credential is
  a home holding `.gemini/` (`paths(owner).antigravity_home/<id>`), signed in
  by `server/antigravity_login.py` driving `agy acp --login`. agy rewrites its
  own executable unless `AGY_CLI_DISABLE_AUTO_UPDATE=true` (exactly), so
  every spawn carries it (`RuntimeProfile.cli_env`) and the image's copy is
  read-only. `GET /api/backends` names each backend and says how it signs in
  (`web/src/lib/backends.ts`), so the UI names none of them itself.
- `server/cli_updates.py` — Updating a harness CLI is a release
  (`docs/plans/harness-errors.md` §5.1): the image pins every CLI
  (`RuntimeProfile.image_pins`), so the Engines page's **Update** installs
  nothing — `POST /api/backends/{backend}/update` (admin only) opens a session
  of one of the admin's agents asked to move the pin, pass every suite and
  release it, staging before production. Only the admin is told a newer
  release exists (`CliHealth.version_only` for everyone else).

### Connectors

- `server/connectors/` — Connector framework: `base` (ConnectorBase + backend-neutral MCP entry), `oauth` (provider protocol + redirect-URI login manager), `registry`, built-in `github`/`gmail`/`endlexapi`. A **custom Connector** (`docs/plans/plugins.md` §2) is an MCP server added by its address, kind `mcp`, one `connector_mcp_servers` row per installation: `discovery` (its sign-in, read from the server: client-id metadata at `/oauth/client.json`, then registration, then by hand), `remote` (the connections out, one per session and installation), `egress` (the address actually connected to is checked each time; inside is for an admin only), `resolve.connector_of(db, installation)` (the one way to a connector from an installation). `server/remote_connectors.py` joins them; `/api/connectors/{id}/token` refuses this kind, so its credential never leaves the process
- `server/connector_manager.py` — Connector business logic (install upsert, in-app OAuth-client config DB→env resolve, token-refresh lifecycle)
- `docs/plans/durable-sign-ins.md` — sign-ins that last: a Claude sign-in is the year-long token `claude setup-token` makes (`ClaudeCodeProvider`: `user:inference`, `expires_in` a year, `long_lived`), used to its end and never refreshed; a refreshable credential refreshed once per credential at a time (`_refresh_locks`, a lost race uses the winner); a named sign-in that cannot be used stops the turn and says which (`resolve_session_credential_or_problem`), never swapped for the CLI's own; `server/reconnect_notice.py` tells the person when an engine's sign-in or a Connector flips, and two weeks before a year-long one ends (the scheduler's daily sweep), a tap opening `/?view=engines|connectors`.
- `server/mcp_servers/connectors/` — Per-kind MCP namespaces (`github`, `gmail`, `actions`, and `remote` for every custom Connector, which also settles what the model reads of a result) + shared token/truncation helpers
- `server/pages.py` + `server/plugin_views.py` + `web/src/components/PluginView.tsx` + `web/src/lib/mcpAppsHost.ts` — MCP Apps: a page in the conversation, brought by a Connector or by one of the person's Applications (`docs/plans/mcp-apps-host.md`, `plugins.md` §3). `pages.py` is the pages origin (`OCTOPUS_PAGES_ORIGIN`, a second name for this same server, answered before anything of Octopus's) serving only the outer frame, to a URL Octopus signed with the page's CSP and the origin that may show it. `plugin_views.py` keeps each call that came with a page (`plugin_views`, with its `provider`), opens it for the browser, and asks the view's provider (`ConnectorPages`, `ApplicationPages`) for a `Source` that does what the page asks only within itself — nothing after that asks which provider it was; what a page tells the Agent rides in the next turn's prompt, never in what its person sees. An app's tool names its page in `octopus.json` (`"view": {"page": …}`); its pages show without asking, and reach only that app's declared tools and files. `lib/pluginViews.ts` places a page under its call (the call whose own result names it, as `octox apps call`'s does; else Claude Code's id; else in order); `lib/mcpAppsHost.ts` is the protocol, answering only the frame it mounted, tested against the MCP Apps library's own `App`. `components/SessionFrame.tsx` is the one frame of what is drawn beside the words (an app's card, an app link, an artifact, a page: its height, held while above the reader; mounted when near; who it is from) and `lib/sessionAction.ts` the one way out of it (`act()`: open, full, send, call, link, tell, with a person's click acting at once and a page's request held to the policy) — plugins.md §5, §6.
- `docs/plans/composer-and-time.md` — Three affordances the transcript and
  composer were withholding: `messages.created_at` revealed on hover
  (`MessageTime`, attached once in `ChatView.renderMessage` so every message
  shape gets it, and stamped in `_persist_message` so the WS event carries the
  same value as the row — NULL and blank for rows older than the column, never
  invented); shell-style ArrowUp/ArrowDown history (`lib/composerHistory.ts`,
  pure; `lib/injectedTurns.ts` is the one list of user-role messages the user
  never typed, shared with the rewind picker); and `/model`, a per-session
  override in `sessions.model` that wins over `agents.model` — the same shape
  `sessions.backend` has. The route stores any string on purpose;
  `RuntimeProfile.models` is a shortlist for the picker, empty for Codex
  because nothing here establishes which names `codex -m` takes.
- `docs/plans/sidebar-pins.md` — The sidebar is shortcuts, the page is
  everything: `pinned` + `pin_order` on agents and applications, the sidebar
  lists only pinned rows (drag or keyboard to reorder, `@dnd-kit`), and the
  Agents / Applications pages' **All** tab (the section's "+", then All)
  lists every row — pinned, not pinned, archived — with pin, open/chat,
  archive, restore. Nothing in the UI hard-deletes: removal is always an
  archive (a sidebar session's button is `archive?replace=false`). An
  unpinned row joins the sidebar only while it needs you
  (`lib/sidebarPins.ts`). Unpinned is still live (delegation, schedules,
  serving); archived is out of use. Agents now broadcast `agent_*` events.
- `docs/plans/mobile.md` — Octopus on a phone: the drawer that puts itself
  away, 16px fields (iOS zoom), touch hit areas and hover-only affordances,
  headers that shed context rather than function, and the safe-area insets a
  home-screen install needs. Three separate triggers kept apart: `max-width`
  for layout, `hover: none` for input, `env(safe-area-inset-*)` for hardware.
  A touch test must set `isMobile`/`hasTouch`, not just a narrow viewport —
  resizing triggers the `max-width` rules and leaves `(hover: none)` unmatched,
  which is how the sidebar shipped with every row's delete button revealed at
  once.
### Frontend and tests

- `docs/ui-principles.md` — **the rules every interface change follows, and
  its checklist.** Desk, iPad and phone are all first: nothing core may be
  missing or impossible to use on a phone (Archer, 2026-12-13). Layout by
  `max-width`, input by `hover: none` (an iPad is wide *and* touch); a hover
  affordance shows on the row you chose on touch, and is untappable while
  hidden; menus hold common actions, most used first; one name per thing,
  the person's own names first; alignment measured by a test; the reader's
  place never moved by arriving data; nothing the page needs from another host.
- `web/` — React frontend (Vite + TypeScript). The interface follows
  `docs/plans/console-redesign.md`: `src/styles/tokens.css` is the whole
  palette + type system (blue `#2563b8`, Hanken Grotesk over IBM Plex Mono for
  anything technical), the sidebar is `SidebarAgents` (two-level: agents with
  their sessions) + `SidebarApplications` + `SidebarManage` (Schedules /
  Connectors / Channels / Engines summary rows; Monitor is a bundled Application,
  the operator's alone, `BundledApp.admin_only`) + `SidebarAccount`, and every manage or
  create surface is a **main-area page** behind the store's `mainView`
  (`SchedulesPage`, `ConnectorsPage`, `ChannelsPage`, `HarnessPage`, `AgentFormPage`,
  `ApplicationFormPage`) rather than a dialog. `PageHeader` is the shared
  breadcrumb bar.
- `tests/` — Backend tests (pytest)
- `web/src/**/*.test.ts` — Frontend unit tests (vitest, colocated with source)
- `web/e2e/` — End-to-end tests (Playwright, auto-cleanup after runs)

## Commands

> **Frontend gotcha**: the backend serves `web/dist/` (the built SPA),
> not `web/src/`. Any source change needs `cd web && bun run build`
> before `octopus serve` / `uvicorn server.main:app` users will see it.
> For live HMR, run `cd web && bun dev` and hit the dev server's port
> (5173) instead of the backend.
>
> **Shipping to the running service**: restart the backend *before*
> rebuilding the frontend (`sudo systemctl restart octopus`, wait for
> `/health`, then `bun run build`). The other order leaves a new SPA
> calling an old server — on 2026-09-27 a fresh sidebar's `POST
> /agents/{id}/unpin` got 405 for the two minutes until the restart. An
> open tab still on the old `index.html` will 404 its hashed assets
> after the rebuild either way; a reload fixes it.

```bash
# Backend
.venv/bin/pytest tests/ -v              # run backend tests
.venv/bin/uvicorn server.main:app       # start server (serves web/dist/)

# Frontend
cd web && bun run test                  # run frontend unit tests
cd web && bun run build                 # typecheck + build (refreshes web/dist/)
cd web && bun dev                       # live dev server on :5173

# E2E (Playwright)
cd web && bun run test:e2e              # run e2e tests (headless)
cd web && bun run test:e2e:ui           # run e2e tests with Playwright UI
cd web && npx playwright test --reporter=list  # verbose output
```

## Conventions

### Language and style

- Backend uses Python 3.12+, type hints, async/await
- Frontend uses React 19, TypeScript strict mode, zustand for state
- Use `useSessionStore.getState()` (not hook selectors) inside callbacks/effects that mutate store to avoid re-render loops
### Environment traps

- `agy` is not on a dev box's PATH: the image installs it at
  `/usr/local/bin/agy`; in the sandbox it is `~/.octopus-dev/sandbox/agy/bin`,
  which `with-agy-home` puts first. Never run it without
  `AGY_CLI_DISABLE_AUTO_UPDATE=true` — it rewrites its own executable.
- The JS toolchain (`bun`, `node`, `npm`, `npx`) and `codex` live under `~/.nvm/versions/node/*/bin`, **not** on the default PATH. Prepend that bin dir for any frontend/codex command (`export PATH="$HOME/.nvm/versions/node/<ver>/bin:$PATH"`). It's also required for the 4 `test_backend_codex_real.py` tests to resolve `codex` (otherwise they error rather than skip)
