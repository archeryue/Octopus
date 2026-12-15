# Browser notifications: told on your device when an Agent asks

> **Status:** shipped — A push to each device its person turned on, when an Agent asks them something.

Archer, 2026-12-14: when an Agent asks for the person, "很大概率我切到别的地方去做别的事儿了，就没法响应" — they are in another tab, another app, or the phone is in their pocket, and the question waits, or times out and the Agent goes on without them.

## 1. What it is

When an Agent asks its person something — `octox ask`, a Connector's Confirm, any question that puts a form in the conversation — each browser the person turned notifications on in is told: "Weber is asking you — File it under Projects?". A tap opens that conversation. Nothing else is notified: a session going idle stays a webhook's business (the Notifications page), and a question nobody can answer from a device is not sent to one:

* a **delegate's** question goes to the Agent that asked it (`agent-collaboration.md`);
* a **Channel's** question is answered in the outside app (`channels.md`);
* a **running app's** conversation asks through the app (`app-agent-access.md`).

## 2. Why a push, and not the page

A page cannot reach anyone once it is not in front, and on iOS a home-screen app's page is not running at all then. So it is Web Push — the only way a browser is told something while nothing of the site runs:

* `server/webpush.py`: VAPID (RFC 8292) with an install-wide ES256 key pair, message encryption (RFC 8291 over RFC 8188 `aes128gcm`) and the push itself (RFC 8030), on `cryptography` alone. Held byte for byte to RFC 8291's own test vector (`tests/test_browser_notifications.py`).
* The key pair is made on first use and kept (`web_push_keys`, encrypted under the master key): every browser subscribed with its public half, so a new one would silence them all.
* An endpoint is accepted only on a browser vendor's push service (`PUSH_HOSTS`: FCM, Mozilla, Apple, WNS): it arrives in a request, and Octopus must not POST to an address of the requester's choosing.

## 3. Turning it on

A browser asks for the permission only from a click. Two places:

* **The Notifications page** — the account menu's second row, after Account (`NotificationsPage`, agent-notify.md §5): this device's switch (`NotifyToggle`), and below it every device and webhook, each with its own way to stop it ("device", "Told when an Agent asks or tells you").
* **Under an Agent's question** (`NotifyToggle offer`): "Not looking when an Agent asks? Get a notification on this device." — where the person learns they want it. Shown only while it can be turned on with a click; *Not now* puts it away for good in that browser.

What each browser is offered (`lib/browserNotifications.ts`): on, off, blocked (said no in the browser; only its site settings undo that), **needs the home screen** (iOS shows a site's notifications only for one added to the home screen, and says so with the steps), unsupported.

On: the permission, a push subscription made with the server's key (`GET /api/notifiers/push/key`), handed to the server (`POST /api/notifiers/push`). It is a `notifiers` row of type `browser_push`, owned by the account; one browser is one row, by its endpoint — subscribing again updates it, and the same browser signed in to another account moves to it. Off, and signing out in that browser, unsubscribe it there and remove the row (`POST /api/notifiers/push/unsubscribe`). A push service answering 404/410 (unsubscribed, expired, permission revoked) removes the row too, rather than trying it on every question.

## 4. What the device does

`web/public/sw.js`, the service worker — notifications only: it caches nothing and intercepts no request, since a cached page is how a tab ends up calling an API that has moved on.

* A push shows its notification, tagged by the question (`q:<id>`), held until acted on.
* A tap focuses an open Octopus and opens the conversation (`octopus:open-session`), or opens Octopus at `/?session=<id>`.
* **Every push shows a notification.** Chrome answers a push that shows none with a notice of its own, and Safari counts it against the site's permission. So nothing is pushed when a question is answered or withdrawn; the page closes what needs no answer any more: when an answer or withdrawal arrives (`closeQuestionNotifications`), when it comes to the front (`tidyQuestionNotifications`: questions it knows are settled, and the conversation in view), and shortly after a question arrives in the conversation the person is looking at.

## 4a. Checked on real devices (2026-12-15)

Three test questions through production, each from `octox ask`:

| Device | Push service | Shown |
|---|---|---|
| iPhone, Octopus added to the home screen | Apple (`web.push.apple.com`), 201 | On the lock screen; a tap opened the conversation |
| Chrome on Windows | FCM, 201 | Not at first; shown once Windows itself let Chrome notify |

A push accepted by the push service and still not seen is the system's
setting, not Octopus's: Chrome hands the notification to the system, which
drops it, or keeps it in its notification centre only, when Chrome is off in
Settings → System → Notifications or Do not disturb / Focus is on (on a Mac,
System Settings → Notifications → Google Chrome). In a browser *tab* on an
iPhone or iPad — Safari or Chrome, both WebKit — there is no push at all: the
switch says to add Octopus to the home screen first, and a home-screen
Octopus signs in on its own.

## 5. Tests

* `tests/test_browser_notifications.py` — RFC 8291's vector, a VAPID token verified with its public key, push services only, real keys only, one key for good and encrypted at rest, a question reaching its person's devices and no one else's (decrypted as the device would), only `question_pending`, a gone subscription dropped, the trigger on asking and not on answering or withdrawing, no push for a delegate's, a Channel's or an app's question, the routes (on, again, off; refused endpoints; the generic create refusing a device).
* `lib/browserNotifications.test.ts`, `components/NotifyToggle.test.tsx` — what each browser is offered, the subscription handed over with the key, off, closing by tag and on coming to the front; the offer and the switch.
* `e2e/notifications.spec.ts` — in a real browser, with Octopus's page, worker and server as they run and only the vendor's two parts stood in for (the push service a subscription lives on; the notification centre, which headless Chromium refuses to every site): a push dispatched inside the worker asks for its notification, a tap opens the conversation (the conversation first, then the window brought forward, which only a real tap may do), and the Notifications page's switch puts this browser in the list and takes it out.

## 10. What this defers

Nothing. A push to a phone that is off waits at the push service for a day (`TTL`); a question still open after that is still in the conversation, with its auto-answer timer.
