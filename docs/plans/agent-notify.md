# Telling the person: `octox notify`, and a schedule's switch

> **Status:** shipped — An Agent tells its person on their devices when something can't wait; a schedule's run may only while its switch is on; an app may too, once its person allows it (§8).

Archer, 2026-12-15: push notifications already reach the person when an Agent
*asks* them something (`browser-notifications.md`). Some schedules exist to
*remind* them — pick-up day, the half-yearly bank transfer — and some watch for
something that must reach them the day it happens (an index down 20%). Their
results were written into a conversation nobody had open, which for a reminder
is no reminder at all. "Most things don't need a strong notification; I'll read
them when I come. The ones that do are few."

## 1. What it is

* **`octox notify "<title>" [--body …] [--quiet]`** — one general ability: an
  Agent tells its person, on every device they turned notifications on in. A
  tap opens the conversation. Whether to is the Agent's judgement, made in the
  turn from what it found: a watch whose condition did not happen says nothing.
* **A schedule's "Notify me" switch** — off by default, shown on the Schedules
  page. Only while it is on may a run of that schedule notify; off, every run's
  result waits to be read, whatever the Agent thinks. The person flips it there
  whenever a schedule turns out too loud.

It is not a schedule *type*. A watch is a task 99 days out of 100 and a
reminder on the hundredth, so a type would be wrong whichever way it was set;
and an Agent has things to say that come from no schedule (a two-hour training
run finished). The switch is a **permission**: it bounds what the Agent may do,
the Agent decides within it.

## 2. Who may, from which turn

Decided by `server/agent_notify.py` from what the turn is — never from what the
Agent says it is:

| The turn | May it notify |
|---|---|
| A schedule's fire (`Session._turn_schedule_id`, set by `send_message` from the fire) | Only while that schedule's `notify` is on |
| A later turn of a fresh schedule session (a bg task's result, an agent's reply) | As the schedule whose last run that session is; none left (deleted, a one-time one done) → no |
| A conversation's own turn — the person's, or what follows it (a bg result, a delegation's reply) | Yes |
| A delegate's, a Channel's, a running app's | No — the same three `octox ask` never reaches the devices from: a delegate tells the Agent that asked it, a Channel's person is in the outside app, an app's conversation is the app's |

A turn that may not is answered `sent: false` with why and where the result
should go instead — not an error, so the Agent does not try again; its card
says "didn't notify you" with the reason.

The scope is `questions:write`, the `ask` capability: an Agent that may ask its
person may tell them something. A new capability, off by default, would have
silenced every reminder Agent the day it shipped (CLAUDE.md, "Security never at
the cost of the user's experience"). The Agent page names the capability "Ask
and tell you".

## 3. How the run knows

The scheduler passes `schedule_id` to `start_message` (a fire into the
schedule's conversation) or `send_message` (a fresh session);
`QueuedPrompt.schedule_id` carries it through the queue, and `send_message`
holds it on the session for exactly the turn's length.

The Agent is told in the turn itself: the `[scheduled:…]` marker's line says
either that this schedule may notify (and when it should: the reminder itself,
or the condition it watches for has happened) or that notifications are off and
it must not run `octox notify`. The guide's section (under the `ask`
capability) says when to use it at all: only what the person would want to
know now; most results wait to be read. `octox schedule create --notify` is
the switch at creation, for "remind me…" and "tell me when…";
`octox schedule update <id> --notify | --no-notify` and the Schedules page
change it later. The page's "New schedule" form has the same choice (a
checkbox, off); a `/schedule` typed in chat starts off, and is switched on the
page.

## 4. What is sent, and kept

* **A push** (`agent_notify`) through the browser push notifier, tagged
  `n:<session>`: a later notification from the same run replaces the earlier
  one, on the screen and still in transit at the push service (`Topic`). Title
  `<Agent> · <title>`, body as given (≤120 and ≤400 characters). `--quiet` sends
  it with no sound and not held on screen.
* **A webhook** takes `agent_notify` too: one more place the person chose to
  be told.
* **A record**, `agent_notifications` (owned like every account row), whether
  or not a device was there to show it. The Schedules page's "last told you" —
  when, what, and the run it came from — is read from it (`load_schedules`
  joins the newest), never stored on the schedule. The answer says how many
  devices it went to; zero means recorded, nothing rang, and the Agent is told
  so.
* **A cap**: one Agent tells its person at most 10 times an hour
  (`HOURLY_CAP`), counted from the record, so a watch with a broken condition
  cannot ring a phone all night.

## 5. What the person sees

* **On a device**: the notification; a tap opens the conversation. Opening
  that conversation in Octopus — or coming back to the tab while it is open —
  closes it (`tidyNotifications`), as a question's is closed once settled.
* **In the conversation**: a one-line card in place of the shell call —
  "Weber notified you: Pick-up day · 1 device", or "didn't notify you" and why
  (`NotifyCard`, `lib/notifyOutcome.ts`).
* **The Notifications page**, the account menu's second row (Account,
  Notifications, Archived sessions): this device's switch, and every device and
  webhook that is told, each removable. It was a section of "Account and
  settings"; the switch is per device, and a person turning it on on a new
  phone has to find it at once, so it is a page of its own. The menu holds no
  switch: one way in, and the page says why a device cannot be turned on
  (blocked, needs the home screen, unsupported).
* **On the Schedules page**: a "Notifies you" pill on a schedule whose switch
  is on, and under its runs the switch itself and the last time it told you,
  which opens that run.

Nothing marks the run's session as "needs you" in the sidebar: a schedule's
fresh session is archived when its run ends, and the person's word was that
most of this can wait to be read — the notification is the strong signal, the
conversation and the Schedules page are where it waits.

## 6. Tests

* `tests/test_agent_notify.py` — what the device receives (decrypted as the
  device would) and only the person's; quiet; no device; a delegate's, a
  Channel's and an app's never; own session and the capability only; the
  hourly cap and its hour passing; a fire tells only while its switch is on,
  and the Schedules list reads when it last did; a later turn of a fresh run,
  the switch turned off, the schedule gone; the marker's line both ways and
  the fire naming itself to its turn (fresh and appended); a turn carrying its
  schedule only while it runs; `--notify`/`--no-notify` through `octox`;
  `octox notify` end to end and read as a card; the guide; a webhook.
* `tests/test_browser_notifications.py` — a question's push carries its tag.
* `lib/notifyOutcome.test.ts`, `lib/browserNotifications.test.ts`,
  `components/SchedulesPage.test.tsx` — the card's outcome from the call's own
  result; what an Agent told closed once its conversation is in view; the
  switch, the pill and the last notification on the Schedules page, and the
  New schedule form's choice.

## 8. An app telling its person (2026-12-23)

An app's backend often knows first that something happened: a weight
dashboard sees a new low, a monitor someone built sees its line crossed.
Archer asked that an app the person allows may say so directly, the way an
Agent does with `octox notify` (`server/app_notify.py`).

* **The address.** `POST /apps/{app_id}/octopus/notify` with `{title, body?,
  quiet?}`. A backend is given it as `$OCTOPUS_NOTIFY_API`, beside
  `$OCTOPUS_AGENT_API`, and calls it with its scoped `OCTOPUS_APP_TOKEN`
  (`X-Octopus-App-Token`, or as the bearer). `octopus/` is the app's reserved
  prefix, as for its cards, so no page of the app's is shadowed. Its
  person's own bearer is accepted too, as on every `/apps/{id}/` route: the
  app open in Octopus is its person. `GET` on the same address answers
  `{allowed, remaining_this_hour, hourly_cap}` without sending anything, so
  an app can say in its own page whether it may.
* **The same limits as `octox notify`.** The title is kept to its first 120
  characters on one line, the body to 400; at the door, a title of 1 to 500
  characters and a body of up to 4,000 (422 otherwise).
* **Only with the person's grant.** `applications.allow_notifications` is
  off for every app: those from before this, and every app made since,
  forks included. An app without it is answered 403, saying where the person
  turns it on, and nothing is recorded or sent. The grant is
  `PUT /api/applications/{id}/notifications {allowed}`. It is the person's
  consent, so it is in `person_routes.PERSON_ONLY`: an Agent that wrote the
  app cannot give it the right to ring the phone. An archived app may not
  notify whatever its grant; the grant can still be taken back while it is
  archived, and is kept for when it comes back.
* **At most `HOURLY_CAP` (10) an hour per app.** The eleventh is 429 with
  `Retry-After: 3600`. The cap is the app's own; another app of the same
  person is not held to it.
* **What is sent.** An `app_notify` event through the person's notifiers:
  each subscribed browser, and their webhooks. On a device it is titled
  "<app> · <title>" and tagged `a:<app id>`, one per app on the screen. A tap
  opens the app in Octopus (`/?app=<id>`: `pageLink`'s `app`, both cold and
  through `octopus:open-page` to a window already open). The answer is
  `{sent, delivered_count, notification_id, remaining_this_hour, note}`, and
  every one sent is recorded in `app_notifications`, which the cap counts.
* **Where the person decides.** The Notifications page (the account menu,
  bottom left) has an **App notifications** section: each of the person's
  apps with its switch, by name. The apps that ship with Octopus are not
  listed, because none of them notifies and a switch that does nothing is
  noise. Archived apps leave the list. A change is broadcast as
  `application_updated`, so every tab shows it.
* **What a building Agent is told.** The build brief says how to call it,
  that it is off until the person allows it, what 403 and 429 mean, and to
  tell the person only what cannot wait.

Tests: `tests/test_app_notify.py` covers the default, the push the device
decrypts (and nobody else's), the limits, quiet, no device, the grant taken
back, archived, the cap and its hour, the status read, whose token, the
grant being the person's alone, the broadcast, the address and the brief.
`components/NotificationsPage.test.tsx` and `lib/pageLink.test.ts` cover the
section, its order and what it leaves out, a refused switch, and `?app=`.
`e2e/notifications.spec.ts` runs a real app backend posting through
`$OCTOPUS_NOTIFY_API`: refused, allowed on the page, sent; the push's tag; a
tap and `?app=` opening the app.

## 10. What this defers

Nothing. Quiet hours are the device's own (Do Not Disturb, Focus), which the
person already sets for everything else on it.
