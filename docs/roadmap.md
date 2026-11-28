# Roadmap — back in the US (from 2026-12)

What to build when Archer is back in the US, in his order. Each item links to
the plan that holds its design; this page is the list, not the design.

Suggested sequencing, by dependency rather than by number:

1. Item 1 first: it is the precondition for anyone but the operator using an
   install.
2. Item 4, step 1 next: it is step 0 of item 3.
3. Then items 3 and 2 can run in parallel.
4. Item 5 after item 4, step 1: device control is part of `octo` and stands on
   its interface layer, bearers and scopes.
5. Item 6 depends on nothing and is small. It can go first: it is felt in
   every session, on every device.

---

## 1. Multi-tenancy: the bugs it left

Plan: [`plans/multi-tenancy-gaps.md`](plans/multi-tenancy-gaps.md) — every item
below has its ID, evidence and fix there; §7 is the design that closes them by
class.

**Connector isolation** (§3):

- **C1** 🔴 — the token cache is shared by every installation of a kind.
  **Fixed** (step 2): connector tool modules hold no state; every call fetches
  its own installation's token, and a structural test fails on any module-level
  state under `server/mcp_servers/`.
- **C2** 🔴 — custom connectors are broken in-process and can leak their token.
  **Fixed** (step 2): the API base arrives with the call's token, and every
  connector (Gmail and GitHub included) refuses a URL outside its own API.
- **C3–C7** — OAuth callback not bound to its browser; ownership checked on write
  but never on use (**C4 fixed**, step 4); disabled accounts keep their connectors; disconnect does not
  revoke; every refresh failure treated as revocation.
  **Fixed** (C3, C6, C7 in step 7; C5 in step 5): the callback is bound to the
  starting browser by an HttpOnly cookie; disconnect revokes at the provider
  first and says when it could not; only a revoked grant marks a connector for
  reconnect (a 503 or timeout is transient), and a provider 401 refreshes and
  retries once.

**Old interfaces that don't take or check the user** (class A, "one ownership
rule, on write *and* on use", §7.1):

- **X1** 🔴 — the WebSocket acts on any session id it is given.
  **Fixed** (`multi-tenancy-fixes`, step 1).
- **S1** 🔴 — a schedule can fire into another account's session.
  **Fixed** (step 1): checked when created and again when it fires.
- **H2 / H3** — another account's credential can be attached, used, or
  overwritten on re-auth. **Fixed** (step 4): refused on every write path
  (and an unknown id with it), checked again at use for both backends, and
  re-auth is scoped.
- **S5** — an agent's credential is never checked for ownership. **Fixed**
  (step 4), with H2.
- **X2** — archiving or deleting an agent acts before checking ownership.
  **Fixed** (step 4): looked up through the owner first.
- Broadcasts to every account: **S2** `session_archived`, **S8**
  `schedules_changed`. **Fixed** (steps 1 and 6), by class: every frame names its
  owner, the bus fails closed (a frame with no owner reaches no account's
  browser), and a structural test lists every sender.
- Audit the remaining internal helpers still called without a `user_id` (the
  legacy single-user signatures), so scoping is never optional by default.
  **Fixed** (step 4): `user_id` has no default anywhere in `server/` outside
  FastAPI dependencies; a cross-account read is written `UNSCOPED` with its
  reason, never in a request handler (`tests/test_scoping_explicit.py`). The
  audit found an archived session's transcript readable by any account that
  knew its id, and a connector route that would have 500ed on every call.

**Schedules and the harness** (§4, §5):

- **H1** 🔴 — a turn with no usable credential runs on the operator's own CLI
  login. No silent fallback (§7.4). **Not doing** (decided 2026-11-27): the
  accounts on this install are people the operator trusts with the box's own
  login, so the fallback is acceptable. Step 3 (H1 with S6, H6, H7, H9) is
  dropped; recorded in the plan's §10.
- **S3, H5** — disabled means off, everywhere (§7.3). **Fixed** (step 5): one
  `is_active` predicate behind every scope-bearer check (REST, socket, MCP
  mounts), the turn gate, the scheduler, connector tokens (C5) and credential
  resolution; disabling stops the account's turns, queue and held processes
  now; scope bearers expire (12 h), and a held process is not reused past
  them.
- **S4, H4** — turn caps incomplete; hitting one silently loses work.
  **Fixed** (step 6): one turn gate in `send_message` with a per-account and a
  global cap; schedule fires, research leaves and one-shots counted; system
  injections wait for a slot instead of being dropped (a child's question to
  its parent is admitted over the cap); held processes and research capped
  per account.
- **S6** — Codex agents' scheduled fires run on the Claude backend. *(Dropped with step 3.)*
- **S7** — archived agents' schedules keep firing. **Fixed** (step 7): archive/delete unregister the
  jobs, unarchive restores them, and an archived agent starts no session.
- **H6–H9** — per-account Codex sign-ins, re-auth that destroys a working
  sign-in, token rotation reachable by any account, refresh races. *(H6, H7,
  H9 dropped with step 3; H8 is in step 7.)* **H8 fixed** (step 7): rotation answers 409 once
  accounts exist.

**Found in operation since** (recorded by the nightly SRE check):

- Invited accounts have no protected default agent (`is_system`), so their
  "Octo" can be unpinned or lost, and a session created without an agent has
  nowhere to go.
- The WebSocket bearer is logged in plain text (`/ws?token=…` in the access log).
  **Fixed** (step 1): the access log redacts `token`, `access_token` and
  `code` on every path, attachments and `/apps` included.
- Harness errors: classify a turn by its final failure event, not a keyword
  scan of all output (a 400 `model_not_found` was retried as "transient"). Show
  the provider's raw error. Clear `needs_reconnect` when a re-login succeeds.
  Add a version / health check for the harness CLIs, so a stale CLI is caught
  before users hit it.

**Found while fixing step 1** (2026-11-08), all **fixed** on `multi-tenancy-fixes`:

- Once accounts exist, an MCP scope bearer naming no owner was read as
  "every account's"; the WebSocket also accepted scope bearers.
- `/rewind`, `/fork` and `/unarchive` rebuilt the session without its owner, so
  with accounts the conversation vanished from its own account. `/fork` also
  copied the working directory into one directory every account shared; it now
  goes under the owner's.
- `/model` was never saved: `update_session_field` silently skipped fields it
  did not know, so the override lasted until the next restart. It now refuses
  them.
- Codex `/fork` stopped working with codex-cli 0.164, which only resumes
  rollouts with a canonical file name.

**Found in review** (2026-11-06):

- **The encryption library is not a declared dependency.**
  - Every stored secret is encrypted with `cryptography`'s Fernet
    (`server/crypto.py`): credentials, connector tokens, per-account keys.
  - But `cryptography` is missing from `pyproject.toml`. It is installed only
    transitively, through `mcp` → `pyjwt[crypto]`.
  - If `mcp` ever drops that dependency, a fresh install has no encryption
    library and the server cannot read or write any secret.
  - **Fixed** (`multi-tenancy-fixes`): `cryptography` is declared directly,
    with `starlette` and `anyio`, the two other packages the server imported
    without declaring. `tests/test_declared_dependencies.py` fails on any
    undeclared third-party import anywhere under `server/`.

## 2. The Runtime architecture

Plan: [`runtime-providers.md`](https://github.com/archeryue/Octopus/blob/runtime-provider/docs/plans/runtime-providers.md),
on the `runtime-provider` branch; the platform side is
[Octopus-Runtime](https://github.com/archeryue/Octopus-Runtime) `docs/design.md`.

- **Done on the branch:**
  - steps 1–7: the `Runtime` interface, `LocalRuntime`, every spawn site through
    `exec()`, `expose` / `callback_base`, `confine` / `paths`, the ensure/release
    lifecycle;
  - the conformance suite.
- **Remaining:**
  - Rebase `runtime-provider` onto `main` and merge, keeping all suites green.
  - **The base environment** (decided 2026-11-28, replacing step 8's
    allowlist): the runtime supplies a child's base environment and callers
    pass only what Octopus adds. `LocalRuntime`'s base is `main`'s
    `child_env.agent_env()`, so nothing changes on one box; a remote provider
    uses its own machine's, and the server's environment never leaves the
    server. Implemented with the rebase.
  - **Step 9** — fork as a runtime step.
  - **`runtime-1.1` file operations**, implemented in `LocalRuntime` first: the
    largest gap for any remote provider.
  - The standard as a **wire protocol**, so a provider written in any language
    can conform; the conformance suite runnable over the network.
  - An `ensure` that can report "runtime offline", and every caller surfacing it.
  - ~~Held-process policy per tenant~~ — done on `main` by multi-tenancy step 6
    (`max_held_processes_per_user`, under the box-wide `_MAX_HELD_PROCESSES`).
- **Session history in the tenant's Runtime storage.** The writer stays the
  same: the Octopus server parses the CLI stream as it does today. Only *where*
  it writes moves behind the Runtime interface: append and read history as
  storage operations, like the `runtime-1.1` file operations. A server cannot
  open a SQLite file on another machine.
  - `LocalRuntime` implements it as one SQLite file per user, which also makes
    the single box physically isolated per account.
  - The site keeps metadata, the Ledger and rebuildable derived indexes
    (search). Migrating today's shared `messages` table needs a rollback path.
  - A Runtime is always online by assumption, so no "history unreadable"
    state exists. A Runtime down is an outage, and recovering from it is the
    provider's responsibility.
  - Fold this into `runtime-providers.md` when the branch merges.
- **Octopus defines the standard; it does not choose how a provider implements
  it.**
  - The first remote provider is
    [Octopus-Runtime](https://github.com/archeryue/Octopus-Runtime). Its
    virtualization technology, topology, hardware and order of work live in
    that repository.
  - What Octopus asks of it is to implement the standard and pass the
    conformance suite. It is not urgent on this side.

## 3. The Router architecture

Plan: [`plans/agent-router-and-channels.md`](plans/agent-router-and-channels.md) §7.

1. The **Ledger**, and the **Board as an official Application**: bundled
   Applications, app scopes.
2. The **Agent Chat** and the **Router**: worker mode of delegation, slots,
   reclamation, rotation.
3. **Channels**: the adapter framework, one external source (GitHub or an IM),
   Threads and subscriptions.
4. Router **notes** to hand-made sessions, and **hand-over**.
5. **Watchdog**.
6. **Ontology**, with its own plan and official Application.

Invariant at every step: a hand-made session's time-to-first-token and per-turn
tokens do not change, enforced by a regression test.

## 4. `octo` — the CLI and its interface layer

Plan: [`plans/octo-cli.md`](plans/octo-cli.md) §3.

1. `/api/v1` for what exists (sessions, agents, schedules, bg, monitor), with
   scopes and tenant checks; `octo` over it; the session bearer and base URL in
   every turn's environment.
   *Done when* the nightly SRE check runs on `octo` alone.
2. Ledger and Board routes, built on it from day one.
3. Application permissions: manifest scopes, confirmation, scoped app tokens.
4. MCP namespaces re-pointed at the interface layer; measure which pure-data ones
   retire.
5. Ontology routes.
6. A static binary, when a VM image wants it.

## 5. Devices

Plan: [`plans/devices.md`](plans/devices.md) §6. Starts after `octo` step 1.

1. Shell devices: the `octod` daemon (pairing, outbound connection, `exec`,
   files, forward), the device registry and per-Agent grants, `octo device …`,
   Ledger records.
2. Long jobs on devices (`octo bg run --device`), queueing for offline devices,
   phone approvals for sensitive actions.
3. Phones as capability devices.
4. Cloud device providers, Lambda first.

A Device is never a Runtime: a Runtime is always online, a Device may go
offline at any time, and the two get different designs.

## 6. Chat: open at the newest message, and stay there

Plan: [`plans/chat-scroll.md`](plans/chat-scroll.md).

Opening a session often lands mid-conversation. The cause, measured: the view
is parked at the bottom once, then images, bg-task chips and delegation cards
that fill in afterwards push the newest message off screen. Nothing brings it
back (§1).

1. **Stick to bottom.** While the reader is at the bottom, any height change
   keeps the newest content on screen; only the reader scrolling up releases
   it (§3). Replaces the three-frame park and `followOutput`.
2. **A snapshot never removes what is held** before its window: reconnect and
   reopen merge instead of replacing (§4).
3. **Reserve the size of late content:** image dimensions recorded at upload
   (and backfilled), a fixed frame for markdown images, placeholders shaped
   like the chips and cards they become (§5).
4. **A "Latest ↓" button** with the count of unseen messages (§6).
5. **Open with 100 messages instead of 200**, from one shared constant (§7).

*Done when* the scroll e2e (§9) passes in Chromium and mobile WebKit, and a long
real session opens at its newest message on the iPhone, the iPad and the PC.

**Done on main** (2026-11-27): all five steps, with the scroll e2e passing in
Chromium. Remaining for *done*: the WebKit run (needs `sudo npx playwright
install-deps webkit` on the box) and the check on the iPhone, iPad and PC
after it is deployed.
