# What a failed turn is, and what the user is told

> **Status:** shipped — A turn is judged by its terminal event, every failure carries the provider's words, a credential that works again is unflagged, and each harness CLI's install is checked.

## 1. Problem

Four failures on the live install, each handled wrongly by the same piece of
code — the classifier that decides what a failed turn was:

- **A permanent error retried as transient.** On 2026-10-18 Codex answered
  every turn with `400 Bad Request: The 'gpt-5.5' model is not supported`.
  The classifier scanned *all* the turn's output — every event and the whole
  of stderr — for keywords, found "stream disconnected" in a models-refresh
  log line, retried each turn twice and told the user the provider was having
  trouble. The real reason was on screen nowhere.
- **A failure with nothing to show.** On 2026-11-15 six messages in a row
  ended with only a result row: no reply, no error. The turn had failed with a
  reason the classifier did not recognise, and an unrecognised failure fell
  through to "the turn is over".
- **A flag that never cleared.** A credential flagged `needs_reconnect` by a
  401 stayed flagged after the user signed in again and turns ran on it fine.
  Only the re-authorize dialog cleared it, and a sign-in done any other way
  (on the host, by the CLI's own refresh) never went through that dialog.
- **The wrong credential marked dead.** A Claude turn handed an agent's Codex
  credential failed with "Invalid API key"; the Codex sign-in, which was fine,
  was flagged and taken out of use.

And beneath all four: nobody looked at the CLIs themselves. A missing or
damaged `codex`, or one far behind the API it talks to, surfaced only as turns
failing in ways that read like the provider's fault.

## 2. A turn is judged by how it ended

`_Attempt` keeps two things apart (`server/sessions/turns.py`):

- `result_error` — the terminal `result` event, when it reports an error;
- `last_error` — the last non-terminal `error` event.

A turn **failed** when its result reports an error, or when there was no
result at all. An `error` event followed by a successful result is not a
failure: Codex emits one for a dropped stream it then recovers from, and
treating it as a failure used to trigger a needless "continue" retry. The
turn's **final failure** is the failing result, or — only when there was no
result — the last error event.

What the classifiers read is split by source (`_Failure`):

- `terminal` — the final failure's text, or stderr when there is no event.
  The **permanent** and **transient** classifiers read this, so a log line
  cannot make a retryable failure look permanent or the other way round.
- `everything` — the final failure plus stderr. The **auth** and
  **stale-session** classifiers read this, because those signals are printed
  only on stderr by one CLI or the other.

Order: watchdog timeout (handled before any of this) → auth → permanent →
stale session → transient → premature exit (Claude's mid-turn exit bug) →
otherwise the failure is surfaced as `turn_failed`. An interrupt cancels the
task and never reaches classification, so a user's own stop is never reported
as a failure.

## 3. Permanent errors, and the provider's words

`RuntimeProfile.permanent_error_patterns` names, per harness, the rejections
of the *request itself*: a 400, an unknown model, a malformed or oversized
request. Retrying sends the same request and gets the same answer, so a match
stops the turn at once with `code="provider_rejected"`. `Harness.is_permanent_error`
matches them; `tests/test_harness_errors.py` pins that none of them also reads
as transient.

Every failure the user is shown ends with what the provider said — the final
failure's text, else the last five lines of stderr, else "the CLI exited
without saying why", at most 600 characters. That holds for
`provider_rejected`, `turn_failed`, `transient_exhausted` and `auth_expired`
alike. Claude's failing `result` puts its text (or its `errors` list) on the
event's `content`, which is where the words come from; a successful result's
text is the reply and stays out of it.

Every failure is also recorded on the monitor as `kind="turn_failure"` with
its `error_code` and the provider's words in `detail.provider` — a week of
Codex failures used to be undiagnosable because only the generic message was
kept.

## 4. Credentials: unflagged when they work, flagged only when they're theirs

- **A successful turn unflags its credential.** After a turn that did not
  fail, `_credential_worked` clears `needs_reconnect` and
  `last_refresh_error_code` on the credential it ran on, if they were set, and
  broadcasts `credential_updated` to the owner. The client refetches its
  credentials on that frame, so the Harness page's "token expired" badge goes
  out the way it came in — on the `auth_expired` error frame.
- **Auth expiry flags only a credential of the harness that rejected it.**
  A credential whose `backend` is not the harness's is left alone and the
  mismatch logged; the user still gets the auth prompt for the turn.

### 4.1 An agent changes engine; its conversations stay, and say so

A session keeps the backend it was created with, and inherits its agent's
credential only while the agent is on that backend (`effective_credential_id`).
On 2026-12-09 Vera moved from Codex to Antigravity. The agent form cleared her
Codex credential (it cannot be an Antigravity agent's), and her "review"
conversation, still on Codex, ran Codex on no credential at all. In a container
the CLI has no sign-in of its own, so the turn got a 401, reported as "the CLI's
own sign-in has expired". Meanwhile the header's credential chip worked out the
effective credential as "the session's, else the agent's", so it showed the new
Google sign-in and the conversation looked switched.

The person decided a conversation **stays on its engine** and keeps working,
rather than moving with its agent. Everything else follows from that:

- **It keeps its credential.** When `PATCH /api/agents/{id}` changes the
  backend, `keep_credential_on_backend_change` pins the agent's old credential
  onto every session of the agent's that was running on the old backend
  through it: archived ones too, but not one with its own credential or on
  another backend. Each live one is broadcast as `session_credential_changed`.
  A refused change pins nothing.
- **The page tells the truth.**
  - The chip computes the credential by the server's rule
    (`web/src/lib/sessionEngine.ts`) and names the engine ("Codex · …").
  - A conversation whose agent is on another engine carries a notice saying
    so, with **Continue on <engine>** and a ✕ (`EngineBanner`, §4.2).
  - Before saving, the agent form says how many existing conversations stay
    on the old engine. The Engine label reads "for new conversations".
- **The error says what happened.** A 401 on no credential names the reason:
  "This conversation runs on Codex, but Vera now uses Antigravity, so it has no
  Codex credential to run on…". Otherwise it says no credential is set on the
  conversation or its agent. Nothing claims a sign-in expired that never
  existed.

### 4.2 A fresh conversation is on its agent's engine (2026-12-23)

Archer moved Weber to Antigravity, ran `/reset` in "ideas" and got a fresh
conversation that was still on Claude Code. The notice's "New conversation on
Antigravity" started one in the default workspace instead of Weber's vault,
and could not be closed. **A fresh conversation carries no CLI history, so it
is the agent's as the agent is now**; and an existing one moves rather than
being replaced (§4.3).

- **A reset lands on the agent's engine.** `archive_session(replace=True)`
  makes the successor on the agent's backend, with the same name and working
  directory. The old credential goes along only on the same engine; across
  engines the successor inherits its agent's, as any new conversation does.
  Schedules set up in the old conversation (`origin_session_id`) are moved
  onto the successor as before, so their runs follow it onto the new engine.
  The agent's memory is the agent's on every engine (`memory.md`), so what it
  learned comes along; the CLI's own context does not, as with any reset.
- **A session made without naming an engine is on its agent's.**
  `create_session(backend=None)` is the agent's backend: a schedule's fire
  named none and ran Claude Code for an agent on another engine.
- **The notice moves the conversation, and closes.** `EngineBanner` offers
  **Continue on <engine>**, which moves this same conversation there in place
  (§4.3). Its ✕ closes it for that conversation and that move
  (`localStorage`, keyed on the session and the agent's engine), so it comes
  back only if the agent moves again.

### 4.3 Any conversation on any engine (2026-12-23)

Archer: "we need to support different sessions can use different engines."
A conversation's engine is its own, chosen when it starts (its agent's) and
changeable at any time, like its sign-in and its `/model`.

- **Moved in place.** `PATCH /api/sessions/{id}` with `backend`
  (`SessionManager.move_to_engine`): the same session id, transcript, name,
  working directory and schedules, run from the next turn by the new engine.
  Its agent is untouched. Refused (409) while a turn is running or queued; a
  held CLI process is let go first.
- **What only meant something to the old engine is dropped**: the resume id
  and the `/model` override.
- **Its sign-in**: the one named in the same request (it must be the new
  engine's); else the agent's, inherited, while the agent is on that engine;
  else the person's first working sign-in for it; else none, the CLI's own.
  It can be changed in the header after, as always.
- **The new engine is handed the history.** It holds none of the
  conversation, so `sessions.engine_moved_from` records the engine it came
  from and the next turn's dispatched prompt is wrapped with the recent tail
  of Octopus's own record (`fork_helpers.wrap_for_lost_history`, the last 60
  messages, saying "moved here from <engine>" and how many were left out), the
  same channel a lost session recovers through. Only the dispatched prompt is
  wrapped; what is persisted is what the person typed. The first `result`
  clears it.
- **Every tab is told**: `session_engine_changed` carries the engine, the
  sign-in and what the engine can do (`can_steer`, `can_fork`).
- **Where.** The header's sign-in chip (`CredentialPicker`) lists "Move this
  conversation to" with every other engine, the agent's first, and the
  notice's **Continue on <engine>** is the same move. An Agent acting for its
  person can do it through `octox api patch /api/sessions/<id>`.

## 5. Harness CLI health

`server/harness/health.py` checks each registered harness's CLI:
`<binary> --version`, run through the runtime under no tenant (it is a fact
about the host) with a 15 s bound, compared with the `latest` dist-tag of the
profile's `npm_package` (`@anthropic-ai/claude-code`, `@openai/codex`) from the
npm registry with a 5 s bound. Four states:

| status | meaning | what to do |
|---|---|---|
| `missing` | the binary does not resolve | install it |
| `broken` | it resolves, but `--version` fails, hangs or prints no version — with what it said | reinstall it |
| `outdated` | it runs, and its package has published a newer release | release it (§5.1) |
| `ok` | it runs, and is current or the registry could not be asked | — |

An unreachable registry is not evidence of anything, so it reads as `ok` with
`latest: null`. Versions compare numerically part by part (`0.9.0 <
0.10.0`).

`CliHealthMonitor` checks at startup and every
`harness_health_interval_seconds` (6 h; 0 disables it, as the test suite
does). A change of state is logged once: WARNING into a bad state, INFO back
out. It runs on a passive copy too — it reads, it does not act, and a
pre-release check is exactly where a broken CLI in a new image should show.

`GET /api/backends` carries `health` — the last answer per kind, empty until
the first check finishes. `POST /api/backends/health` checks again now, for
the operator only (it spawns processes on the host); concurrent callers share
one check. The Harness page shows each CLI's version, state and — when it is
not working — its own words, with "Check again" for the operator.

### 5.1 Updating a CLI is a release, and the admin's

The image pins every CLI (`Dockerfile`: `CLAUDE_CODE_VERSION`, `CODEX_VERSION`,
`AGY_VERSION`/`AGY_BUILD`/`AGY_SHA512`) and turns every self-updater off. An
update written into a running container's layer is gone at its next start,
and it would run a version no suite has tried. So an update is a release that
moves the pin, decided by the person on 2026-12-09 over three alternatives
(install in place into a persistent prefix; both; only reword the badge):
updates are rare, and a release is the one path that tests what ships.

- **Who is told.** `GET /api/backends` says a newer release exists only to
  whoever can release it: the admin, or the operator of an install with no
  accounts yet. Everybody else gets `CliHealth.version_only()` — `outdated`
  reads as `ok`, without `latest` or the detail that names it. `missing` and
  `broken` are everybody's news and stay as they are.
- **Who can start one.** `POST /api/backends/{backend}/update` `{agent_id}`,
  `OperatorUser` only; the agent must be the caller's own and live. 409 when
  the CLI is not `outdated` (or not checked yet), 404 for an unknown backend.
- **What it does.** Octopus holds neither the source nor a way to deploy, so
  it installs nothing: `server/cli_updates.py` opens a session of that agent's
  named `Update <CLI> to <version>` and starts a turn opening
  `[cli-update:<backend>]`. The request is self-contained: the pins to move
  (`RuntimeProfile.image_pins`, the version's first; agy's build and sha512
  from the manifest the version came from, whichever release it names by
  then), reading the CLI's changes for anything Octopus depends on, every suite
  against the new version, commit and merge, then staging before production
  under the install's own release rules. The production switch still waits on
  the person's Confirm in the EndlexAPI connector.
- **Twice.** A live session of the caller's with that name is the release
  already under way: the route answers 200 with it rather than starting a
  second one of the same change.
- **The page.** On an `outdated` row the admin gets **Update…**: what will
  happen, which agent does it (the sidebar's pinned agents first, archived
  never), and **Release <version>**, which opens the session.

## 6. Tests

- `tests/test_harness_errors.py` — each incident in §1 replayed through
  `_run_backend`, the per-backend permanent patterns, Claude's result text.
- `tests/test_cli_health.py` — the four states against real shell-script CLIs
  through the real spawn path, the registry lookup, the monitor's logging,
  sharing and timer, and the two routes.
- `tests/test_agent_backend_change.py` — the pin through the real route
  (which sessions, archived too, the broadcast, a refused change), and in
  `tests/test_harness_errors.py` the two no-credential messages. On the client,
  the chip (`CredentialPicker.test.tsx`), `EngineBanner.test.tsx`, the form's
  note (`AgentFormPage.test.tsx`), the broadcast (`useWebSocket.test.ts`) and
  the e2e "a conversation left on another engine than its agent says so".
- `tests/test_cli_updates.py` — every pin is an `ARG` of the Dockerfile, the
  request per backend, who is told and who may start one, someone else's
  agent, nothing to update, and the second click.
- `web/src/components/HarnessCliUpdate.test.tsx` and the e2e "an outdated
  CLI is updated by handing the release to an agent" — the button for the
  admin only, the agent picker, the session opened, a refusal shown.
- `web/src/components/HarnessCliStatus.test.tsx`,
  `web/src/hooks/useWebSocket.test.ts` — the section and the
  `credential_updated` refetch.
