/* Octopus's service worker: notifications only (browser-notifications.md).
 *
 * It caches nothing and intercepts no request — Octopus is always the server's
 * latest, and a cached page is how a tab ends up calling an API that has moved
 * on. It does two things: show what the server pushed when an Agent asks its
 * person something or tells them something (`octox notify`), and bring the
 * person to that conversation when they tap it.
 */

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

// The server names the tag: `q:<question>` for a question, `n:<session>` for
// what an Agent told its person (agent-notify.md). A push from before it did
// is a question's.
const tagFor = (data) => data.tag || `q:${data.question_id || data.session_id || "octopus"}`;

self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch {
    data = { title: "Octopus", body: event.data ? event.data.text() : "" };
  }
  // Every push shows a notification: a push that shows none is one Chrome
  // answers with a notice of its own and Safari counts against the site's
  // permission. So the server pushes only what must be seen — an Agent
  // asking, or telling — and one that needs nothing more is closed by the
  // page (`closeQuestionNotifications`, `tidyNotifications`), not by another
  // push. A quiet one makes no sound and is not held on the screen.
  const quiet = data.quiet === true;
  event.waitUntil(
    self.registration.showNotification(data.title || "Octopus", {
      body: data.body || "",
      tag: tagFor(data),
      renotify: !quiet,
      silent: quiet,
      requireInteraction: !quiet,
      icon: "/icon-192.png",
      badge: "/icon-192.png",
      data: { session_id: data.session_id, question_id: data.question_id, url: data.url },
    })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const sessionId = event.notification.data && event.notification.data.session_id;
  // A sign-in that needs its person names the page to open instead
  // (durable-sign-ins.md §4), as does an app's notification, which opens the
  // app (agent-notify.md §8); only an address inside Octopus is followed.
  const url = event.notification.data && event.notification.data.url;
  const page = typeof url === "string" && url.startsWith("/?") ? url : null;
  const target = page || (sessionId ? `/?session=${encodeURIComponent(sessionId)}` : "/");
  event.waitUntil(
    (async () => {
      const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
      const own = windows.find((w) => new URL(w.url).origin === self.location.origin);
      if (own) {
        // The conversation first: bringing the window forward is the
        // browser's to allow (only from a real tap), and a refusal must not
        // cost the person the conversation they tapped for.
        if (page) own.postMessage({ type: "octopus:open-page", url: page });
        else own.postMessage({ type: "octopus:open-session", session_id: sessionId });
        await own.focus().catch(() => undefined);
        return;
      }
      await self.clients.openWindow(target);
    })()
  );
});
