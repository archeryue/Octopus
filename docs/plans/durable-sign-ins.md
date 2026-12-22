# Durable sign-ins: grant once, not every week

> **Status:** shipped — A Claude sign-in is the year-long token `claude setup-token` makes; refreshes cannot race; an unusable sign-in is named, not swapped for another; the person is told when one needs them and two weeks before one ends.

Archer, 2026-12-20: "I need to re-auth the Engines time by time … I need to
re-auth the Connector, especially the Gmail. But I personally have already
authorized you … So there's no meaning to let myself re-auth them."

He had granted the access; nothing was asking him again. The sign-ins were
dying for mechanical reasons. Over the 30 days before this, 14 of 15 failed
turns were sign-ins: 13 Claude, 1 Codex.

## 1. Why they died

* **Gmail.** The Google OAuth app was in *Testing*, where Google ends every
  refresh token seven days after it was granted. The nightly SRE predicted the
  failure ten times, to the hour. The fix is the app's owner's alone: publish
  it ("In production") in Google Cloud Console, then reconnect once. An
  unverified app in production shows Google's "unverified app" screen at
  sign-in and is limited to 100 users, which a personal install never reaches.
  Its refresh tokens last until revoked. Publishing an *external* app asks for a home page and a privacy
  policy on its authorized domain: `https://octo.endlex.ai` (the public
  sign-in page) and `https://octo.endlex.ai/privacy.html`
  (`web/public/privacy.html`, served with the SPA's other static files, no
  sign-in). The policy says what is accessed (`gmail.modify`), that an agent's
  work on mail goes to the AI model provider that runs it, that tokens are
  stored encrypted, and how to disconnect; its contact is the operator's
  address (his choice, 2026-12-22).
* **Claude.** Octopus kept an interactive login's token: short-lived, kept alive
  by a refresh token that rotates on every use and has an absolute end
  (`refresh_token_expires_in`). The chain broke three ways:
  * the end was reached ("this login reached its time limit and cannot be
    renewed", the CLI says);
  * a sign-in elsewhere revoked it (three times in November);
  * two turns refreshed it at once, and the second was refused as a reused
    token. That marked a working credential dead (SRE backlog item 28).
* **Octopus made it worse.**
  * An unusable credential was silently swapped for the CLI's own sign-in.
    In the container there is none, so the turn failed with an error that
    named the wrong thing (item 9).
  * If the turn did work on that sign-in, the dead credential's flag was
    cleared. The next turn refreshed the dead token again, failed and flagged
    it, every few minutes (item 24).
  * Nobody was told until a schedule failed on it.

## 2. A Claude sign-in is a year-long token

`claude setup-token` makes the token Anthropic intends for unattended use:

* the same OAuth client and the same claude.ai sign-in Octopus already used;
* scope `user:inference` only;
* `expires_in: 31536000` sent with the code exchange.

What comes back is valid for a year and has no refresh token. This was
confirmed against Anthropic's server for a Max subscription on 2026-12-21:
"valid for 1 year".

`ClaudeCodeProvider` now asks for exactly that, and the sign-in the person
sees is unchanged. Nothing is minted (`mints_api_key = False`); the token set
is the credential, stored with `long_lived = 1` and `token_expires_at` a year
out.

* **Used until it ends.** There is nothing to refresh, so nothing rotates and
  nothing can race. A refresh leeway does not apply: it is used to its last
  minute. At its end the credential is flagged `token_expired` and its person
  told (§4).
* **What it cannot do.** It cannot reach claude.ai's Remote Control or Claude
  in Chrome, which want a fuller scope. Octopus uses neither.
* **A credential stored before this** keeps refreshing as it did, now under the
  lock (§3), until it is re-authorized, which makes it year-long.

## 3. Refreshing safely, and saying which sign-in

* **One refresh per credential at a time.** `_refresh_oauth_if_needed` takes a
  per-credential lock and reads the stored bundle again inside it: a turn that
  waited uses the refresh the first one made.
* **A lost race.** A refresh that fails while the stored bundle has meanwhile
  moved on (another process rotated it) uses that bundle instead of flagging
  the credential.
* **An unusable sign-in is named, and the turn stops.** This covers a
  credential that is:
  * missing;
  * for another engine;
  * flagged needs_reconnect;
  * undecryptable;
  * failed to refresh;
  * a directory-backed one whose login is gone (flagged too).

  The resolver returns why (`resolve_session_credential_or_problem`), and
  `_run_backend` surfaces it as the turn's error (`code: auth_expired`, the
  credential's id, so the badge lights) before anything is spawned. It no
  longer runs on whatever sign-in the CLI finds: that is a failure in the
  container, and somewhere with a host login it is an account nobody chose.
  No named credential is no problem: such a session still runs on its CLI's
  own sign-in.
* **A turn clears a flag only when it ran on that credential.** `turn.cred_id`
  is set only when a credential was resolved, which ends item 24's loop.

## 4. Telling the person

`server/reconnect_notice.py` sends `reconnect_needed` through the notifiers
(each subscribed browser, and webhooks). It carries a tag per sign-in
(`r:<kind>:<id>`) and the page a tap opens: `/?view=engines` or
`/?view=connectors`. `sw.js` opens that address, or posts `octopus:open-page`
to a window already open; `pageLink.viewOf` maps it to the store's manage view.

* **When an engine's sign-in flips** to needs_reconnect (`_mark_needs_reconnect`,
  only on the change), it is said once.
* **When a Connector flips** (`ConnectorManager.mark_needs_reconnect` and a
  refresh the provider calls revoked), it is said once. This is Gmail's case:
  found out from the 09:00 triage, ten times.
* **Two weeks before a year-long sign-in ends**, a daily sweep at 17:00 UTC
  (09:00 in San Jose: `ScheduleRunner._tell_expiring_sign_ins` →
  `tell_expiring_sign_ins`) tells each one once (`expiry_notice_at`).
  Re-authorizing clears the notice, so the next year is told too.
* **The Engines page** shows a year-long sign-in's "valid until", and in its last
  two weeks "ends soon" with **Renew** (the existing re-authorize, in place).

## 5. Tests

* `tests/test_durable_sign_ins.py`:
  * the Claude sign-in asks for the year-long token;
  * a long-lived token is used to its end and never refreshed, then flagged
    and told once;
  * two turns refreshing together refresh once;
  * a lost race uses the winner;
  * a real refresh failure flags and tells once;
  * a turn on a missing / flagged / other engine's sign-in says which and
    spawns nothing;
  * no named sign-in is no problem;
  * the two-week notice, once, again after a renewal;
  * the push's page and tag;
  * a Connector's flip told once.
* `tests/test_oauth_login.py`:
  * a Claude sign-in kept as its year-long token, nothing minted;
  * the exchange sends `expires_in = 31536000`;
  * the minting path kept for a provider that mints.
* `tests/test_session_manager.py`: a directory-backed test credential gets its
  marker.
* `components/HarnessPage.test.tsx`: "valid until", "ends soon" and Renew.
* `lib/pageLink.test.ts`: `?view=`.
* `e2e/notifications.spec.ts`: the reconnect push shown under its tag, a tap
  opening the Engines page, and `?view=connectors` from a cold start.

## 10. What this defers

The Google Cloud publishing step is the app owner's, in Google's console,
which has no API for it: done by the person, once. Codex and Antigravity keep
their own sign-ins. Each refreshes inside its own CLI's home, and neither
failed periodically (one Codex failure in 30 days). Each is told when it
flips (§4).
