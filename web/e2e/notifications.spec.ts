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

  test("turned on from the Account page, the device is listed; turned off, it is gone", async ({ page, request }) => {
    const sub = await standInBrowser(page);
    await login(page);
    await page.locator(".btn-account").click();
    await page.locator(".menu-account").click();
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
    // And the list beside the switch says so at once.
    await expect(section.locator(".notifier-item", { hasText: device!.label })).toContainText("Told when an Agent asks you");

    await toggle.getByRole("button", { name: "Turn off" }).click();
    await expect(toggle).toHaveAttribute("data-state", "off");
    await expect(section.locator(".notifier-item", { hasText: device!.label })).toHaveCount(0);
    await expect
      .poll(async () => ((await (await request.get(`${API}/notifiers`, { headers: H })).json()) as { type: string }[]).filter((n) => n.type === "browser_push").length)
      .toBe(0);
  });
});
