import { createECDH, randomBytes } from "node:crypto";

import { test, expect, type Page, type APIRequestContext } from "@playwright/test";
import { E2E_SERVER } from "../playwright.config";

// A notification on the person's device when an Agent asks them
// (docs/plans/browser-notifications.md), in a real browser, with Octopus's own
// code — the page, its service worker, the server — and the two things that
// are the browser vendor's stood in for: the push service a subscription
// lives on, and the system's notification centre. Headless Chromium refuses
// notifications to every site whatever it is granted, so what the worker asks
// the browser to show is recorded inside the worker itself.

const TOKEN = "changeme";
const API = `${E2E_SERVER}/api`;
const H = { Authorization: `Bearer ${TOKEN}` };

test.afterAll(async ({ request }) => {
  const res = await request.get(`${API}/sessions`, { headers: H });
  if (res.ok()) {
    for (const s of (await res.json()) as { id: string; name: string }[]) {
      if (s.name.startsWith("Notify ")) await request.delete(`${API}/sessions/${s.id}`, { headers: H }).catch(() => {});
    }
  }
  const targets = await request.get(`${API}/notifiers`, { headers: H });
  if (targets.ok()) {
    for (const n of (await targets.json()) as { id: string; type: string }[]) {
      if (n.type === "browser_push") await request.delete(`${API}/notifiers/${n.id}`, { headers: H }).catch(() => {});
    }
  }
});

async function login(page: Page) {
  await page.goto("/");
  await page.locator('input[type="password"]').fill(TOKEN);
  await page.locator("button.btn-login").click();
  await expect(page.locator(".conn-status.on")).toBeVisible({ timeout: 15_000 });
}

async function createSession(request: APIRequestContext, name: string): Promise<string> {
  const res = await request.post(`${API}/sessions`, {
    headers: { ...H, "Content-Type": "application/json" },
    data: { name, working_dir: "/tmp" },
  });
  expect(res.ok()).toBeTruthy();
  return (await res.json()).id;
}

const b64url = (b: Buffer) => b.toString("base64").replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

/** The browser's side, stood in for: permission is the person's Allow, and a
 *  subscription is one on FCM with a real P-256 key, as Chrome would make. */
async function standInBrowser(page: Page) {
  const ecdh = createECDH("prime256v1");
  ecdh.generateKeys();
  const sub = {
    endpoint: `https://fcm.googleapis.com/fcm/send/e2e-${Date.now()}`,
    keys: { p256dh: b64url(ecdh.getPublicKey()), auth: b64url(randomBytes(16)) },
  };
  await page.addInitScript((sub) => {
    let permission: NotificationPermission = "default";
    Object.defineProperty(Notification, "permission", { get: () => permission });
    Notification.requestPermission = async () => (permission = "granted");
    let current: PushSubscription | null = null;
    const make = (key: BufferSource | null) =>
      ({
        endpoint: sub.endpoint,
        options: { applicationServerKey: key },
        toJSON: () => sub,
        unsubscribe: async () => ((current = null), true),
      }) as unknown as PushSubscription;
    PushManager.prototype.getSubscription = async () => current;
    PushManager.prototype.subscribe = async (opts?: PushSubscriptionOptionsInit) =>
      (current = make((opts?.applicationServerKey as BufferSource) ?? null));
  }, sub);
  return sub;
}

/** Record, inside the worker, what it asks the browser to show. */
async function recordShown(worker: import("@playwright/test").Worker) {
  await worker.evaluate(() => {
    const sw = self as unknown as ServiceWorkerGlobalScope & { shown: { title: string; options: NotificationOptions }[] };
    sw.shown = [];
    sw.registration.showNotification = async (title: string, options: NotificationOptions = {}) => {
      sw.shown.push({ title, options });
    };
  });
}

test.describe("Notifications when an Agent asks", () => {
  test("the service worker shows a push, and a tap on it opens the conversation", async ({ page, context, request }) => {
    const id = await createSession(request, "Notify Tap Target");
    await login(page);
    // The page registered Octopus's worker.
    await page.evaluate(() => navigator.serviceWorker.ready.then(() => true));
    const worker = context.serviceWorkers().find((w) => new URL(w.url()).pathname === "/sw.js") ?? (await context.waitForEvent("serviceworker"));
    expect(new URL(worker.url()).pathname).toBe("/sw.js");
    await recordShown(worker);

    // A push, as the server sends it.
    const shown = await worker.evaluate(async (sessionId) => {
      const sw = self as unknown as ServiceWorkerGlobalScope & { shown: unknown[] };
      const payload = {
        type: "question_pending",
        title: "Octo is asking you",
        body: "Deploy to production?",
        session_id: sessionId,
        question_id: "q-e2e",
      };
      const event = new PushEvent("push", { data: JSON.stringify(payload) });
      const done: Promise<unknown>[] = [];
      Object.defineProperty(event, "waitUntil", { value: (p: Promise<unknown>) => done.push(p) });
      sw.dispatchEvent(event);
      await Promise.all(done);
      return sw.shown;
    }, id);
    expect(shown).toEqual([
      {
        title: "Octo is asking you",
        options: expect.objectContaining({
          body: "Deploy to production?",
          tag: "q:q-e2e",
          requireInteraction: true,
          data: { session_id: id, question_id: "q-e2e" },
        }),
      },
    ]);

    // A tap on it, with Octopus open on another page: the conversation opens.
    await expect(page.locator(".chat-header .crumb-current")).not.toHaveText("Notify Tap Target");
    const closed = await worker.evaluate(async (sessionId) => {
      const sw = self as unknown as ServiceWorkerGlobalScope;
      let closed = false;
      const event = new Event("notificationclick");
      Object.defineProperty(event, "notification", {
        value: { data: { session_id: sessionId, question_id: "q-e2e" }, close: () => (closed = true) },
      });
      const done: Promise<unknown>[] = [];
      Object.defineProperty(event, "waitUntil", { value: (p: Promise<unknown>) => done.push(p) });
      sw.dispatchEvent(event);
      await Promise.all(done);
      return closed;
    }, id);
    expect(closed).toBe(true);
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Notify Tap Target");
  });

  test("turned on from the Notifications page, the device is listed; turned off, it is gone", async ({ page, request }) => {
    const sub = await standInBrowser(page);
    await login(page);
    await page.locator(".btn-account").click();
    await page.locator(".menu-notifications").click();
    await expect(page.locator(".notifications-page")).toBeVisible();
    const section = page.locator(".account-section.notifications");
    const toggle = section.locator(".notify-toggle");
    await expect(toggle).toHaveAttribute("data-state", "off");

    await toggle.getByRole("button", { name: "Turn on" }).click();
    await expect(toggle).toHaveAttribute("data-state", "on");
    // The server has this browser, by its subscription, as a device of this account's.
    const listed = (await (await request.get(`${API}/notifiers`, { headers: H })).json()) as {
      type: string;
      label: string;
      config: { endpoint: string };
    }[];
    const device = listed.find((n) => n.type === "browser_push");
    expect(device?.config.endpoint).toBe(sub.endpoint);
    expect(device?.label).toMatch(/Chrome on /);
    // And the list below the switch says so at once.
    const listedHere = page.locator(".account-section.notification-targets");
    await expect(listedHere.locator(".notifier-item", { hasText: device!.label })).toContainText("Told when an Agent asks or tells you");

    await toggle.getByRole("button", { name: "Turn off" }).click();
    await expect(toggle).toHaveAttribute("data-state", "off");
    await expect(listedHere.locator(".notifier-item", { hasText: device!.label })).toHaveCount(0);
    await expect
      .poll(async () => ((await (await request.get(`${API}/notifiers`, { headers: H })).json()) as { type: string }[]).filter((n) => n.type === "browser_push").length)
      .toBe(0);
  });
});

// An Agent telling its person (docs/plans/agent-notify.md): the same worker,
// a notification tagged by its conversation, quiet when asked to be; and the
// switch on the Schedules page that decides whether a schedule's runs may.
test.describe("Notifications when an Agent tells you", () => {
  async function shownFor(page: Page, context: import("@playwright/test").BrowserContext, payload: object) {
    await page.evaluate(() => navigator.serviceWorker.ready.then(() => true));
    const worker =
      context.serviceWorkers().find((w) => new URL(w.url()).pathname === "/sw.js") ??
      (await context.waitForEvent("serviceworker"));
    await recordShown(worker);
    return worker.evaluate(async (payload) => {
      const sw = self as unknown as ServiceWorkerGlobalScope & { shown: unknown[] };
      const event = new PushEvent("push", { data: JSON.stringify(payload) });
      const done: Promise<unknown>[] = [];
      Object.defineProperty(event, "waitUntil", { value: (p: Promise<unknown>) => done.push(p) });
      sw.dispatchEvent(event);
      await Promise.all(done);
      return sw.shown;
    }, payload);
  }

  test("shown with its conversation's tag, held on screen, or quiet when asked", async ({ page, context, request }) => {
    const id = await createSession(request, "Notify Told Target");
    await login(page);
    const loud = await shownFor(page, context, {
      type: "agent_notify",
      title: "Octo · Pick-up day",
      body: "Bring the scope and rings.",
      session_id: id,
      question_id: null,
      tag: `n:${id}`,
      quiet: false,
    });
    expect(loud).toEqual([
      {
        title: "Octo · Pick-up day",
        options: expect.objectContaining({
          body: "Bring the scope and rings.",
          tag: `n:${id}`,
          requireInteraction: true,
          silent: false,
          data: { session_id: id, question_id: null },
        }),
      },
    ]);
    const quiet = await shownFor(page, context, {
      type: "agent_notify",
      title: "Octo · FYI",
      body: "",
      session_id: id,
      tag: `n:${id}`,
      quiet: true,
    });
    expect(quiet).toEqual([
      {
        title: "Octo · FYI",
        options: expect.objectContaining({ tag: `n:${id}`, requireInteraction: false, silent: true }),
      },
    ]);
  });

  test("a schedule's runs may notify only once its switch is on", async ({ page, request }) => {
    const agents = (await (await request.get(`${API}/agents`, { headers: H })).json()) as { id: string }[];
    const name = `Notify switch ${Date.now()}`;
    const made = await request.post(`${API}/schedules`, {
      headers: { ...H, "Content-Type": "application/json" },
      data: { agent_id: agents[0].id, name, prompt: "check the index", interval_seconds: 3600 },
    });
    expect(made.ok()).toBeTruthy();
    const sched = (await made.json()) as { id: string; notify: boolean };
    expect(sched.notify).toBe(false);
    try {
      await login(page);
      await page.locator(".btn-manage-schedules").click();
      const card = page.locator(".schedule-item", { hasText: name });
      await expect(card.locator(".schedule-notify-pill")).toHaveCount(0);
      const sw = card.getByRole("switch", { name: `Let ${name} notify you` });
      await expect(sw).toHaveAttribute("aria-checked", "false");
      await sw.click();
      await expect(card.getByRole("switch", { name: `Stop ${name} notifying you` })).toHaveAttribute(
        "aria-checked",
        "true"
      );
      await expect(card.locator(".schedule-notify-pill")).toContainText("Notifies you");
      const listed = (await (await request.get(`${API}/schedules`, { headers: H })).json()) as {
        id: string;
        notify: boolean;
      }[];
      expect(listed.find((s) => s.id === sched.id)?.notify).toBe(true);
    } finally {
      await request.delete(`${API}/schedules/${sched.id}`, { headers: H });
    }
  });
});

// A sign-in that needs its person (docs/plans/durable-sign-ins.md §4): the push
// is shown under its sign-in's tag, and a tap opens the page it is renewed on —
// in the window already open, and from a cold start through `?view=`.
test.describe("Notifications when a sign-in needs you", () => {
  test("a tap opens the Engines page; the address does too", async ({ page, context }) => {
    await login(page);
    await page.evaluate(() => navigator.serviceWorker.ready.then(() => true));
    const worker =
      context.serviceWorkers().find((w) => new URL(w.url()).pathname === "/sw.js") ??
      (await context.waitForEvent("serviceworker"));
    await recordShown(worker);
    const shown = await worker.evaluate(async () => {
      const sw = self as unknown as ServiceWorkerGlobalScope & { shown: unknown[] };
      const payload = {
        type: "reconnect_needed",
        title: "Reconnect your Claude Code sign-in",
        body: "The Claude Code sign-in “Max” needs signing in again.",
        url: "/?view=engines",
        tag: "r:engine:c1",
      };
      const event = new PushEvent("push", { data: JSON.stringify(payload) });
      const done: Promise<unknown>[] = [];
      Object.defineProperty(event, "waitUntil", { value: (p: Promise<unknown>) => done.push(p) });
      sw.dispatchEvent(event);
      await Promise.all(done);
      return sw.shown;
    });
    expect(shown).toEqual([
      {
        title: "Reconnect your Claude Code sign-in",
        options: expect.objectContaining({ tag: "r:engine:c1", data: expect.objectContaining({ url: "/?view=engines" }) }),
      },
    ]);

    await expect(page.locator(".harness-page")).toHaveCount(0);
    await worker.evaluate(async () => {
      const sw = self as unknown as ServiceWorkerGlobalScope;
      const event = new Event("notificationclick");
      Object.defineProperty(event, "notification", {
        value: { data: { url: "/?view=engines" }, close: () => undefined },
      });
      const done: Promise<unknown>[] = [];
      Object.defineProperty(event, "waitUntil", { value: (p: Promise<unknown>) => done.push(p) });
      sw.dispatchEvent(event);
      await Promise.all(done);
    });
    await expect(page.locator(".harness-page")).toBeVisible();

    // Opened cold, the address alone does it, and forgets itself.
    await page.goto("/?view=connectors");
    await expect(page.locator(".connectors-page")).toBeVisible();
    await expect.poll(() => page.evaluate(() => window.location.search)).toBe("");
  });
});
