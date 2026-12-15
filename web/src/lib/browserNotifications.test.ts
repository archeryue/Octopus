/**
 * Turning this browser's notifications on and off (browser-notifications.md):
 * what each browser can be offered, the subscription handed to the server
 * with its key, and the notifications closed once their question needs no
 * answer.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  baseState,
  closeQuestionNotifications,
  deviceLabel,
  keyBytes,
  tidyNotifications,
  turnOff,
  turnOn,
  type PushEnv,
} from "./browserNotifications";

const env = (over: Partial<PushEnv> = {}): PushEnv => ({
  hasPush: true,
  permission: "default",
  ios: false,
  standalone: false,
  ...over,
});

describe("what can be offered", () => {
  it("a browser with push, unless the person said no", () => {
    expect(baseState(env())).toBe("off");
    expect(baseState(env({ permission: "granted" }))).toBe("off");
    expect(baseState(env({ permission: "denied" }))).toBe("blocked");
  });

  it("on iOS, only once Octopus is on the home screen", () => {
    expect(baseState(env({ hasPush: false, ios: true, standalone: false }))).toBe("needs-home-screen");
    expect(baseState(env({ hasPush: false, ios: false }))).toBe("unsupported");
  });

  it("names the device as its person knows it", () => {
    expect(deviceLabel("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1")).toBe(
      "Safari on iPhone"
    );
    expect(deviceLabel("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36 Edg/131.0")).toBe(
      "Edge on Windows"
    );
    expect(deviceLabel("Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36")).toBe(
      "Chrome on Android"
    );
  });

  it("decodes the server's key", () => {
    expect(Array.from(keyBytes("AAEC_w"))).toEqual([0, 1, 2, 255]);
  });
});

// ---------------------------------------------------------------- with a browser

type Note = { tag: string; data: unknown; close: () => void; closed?: boolean };

function fakeBrowser(permission: NotificationPermission = "default") {
  const notes: Note[] = [];
  let sub: { endpoint: string; options: { applicationServerKey: ArrayBuffer | null }; toJSON: () => unknown; unsubscribe: () => Promise<boolean> } | null =
    null;
  const pushManager = {
    getSubscription: vi.fn(async () => sub),
    subscribe: vi.fn(async (opts: { applicationServerKey: Uint8Array }) => {
      sub = {
        endpoint: "https://fcm.googleapis.com/fcm/send/abc",
        options: { applicationServerKey: opts.applicationServerKey.buffer as ArrayBuffer },
        toJSON: () => ({ endpoint: "https://fcm.googleapis.com/fcm/send/abc", keys: { p256dh: "P", auth: "A" } }),
        unsubscribe: vi.fn(async () => {
          sub = null;
          return true;
        }),
      };
      return sub;
    }),
  };
  const reg = {
    pushManager,
    getNotifications: vi.fn(async (filter?: { tag?: string }) =>
      notes.filter((n) => !n.closed && (!filter?.tag || n.tag === filter.tag))
    ),
  };
  Object.defineProperty(navigator, "serviceWorker", {
    configurable: true,
    value: { getRegistration: vi.fn(async () => reg), register: vi.fn(async () => reg) },
  });
  Object.defineProperty(window, "PushManager", { configurable: true, value: function PushManager() {} });
  const Notification = { permission, requestPermission: vi.fn(async () => "granted" as NotificationPermission) };
  Object.defineProperty(window, "Notification", { configurable: true, value: Notification });
  vi.stubGlobal("Notification", Notification);
  Object.defineProperty(window, "isSecureContext", { configurable: true, value: true });
  const note = (tag: string, data: unknown) => {
    const n: Note = { tag, data, close: () => (n.closed = true) };
    notes.push(n);
    return n;
  };
  return { reg, pushManager, Notification, note, subscription: () => sub };
}

let calls: { url: string; init?: RequestInit }[];

beforeEach(() => {
  calls = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      if (url.endsWith("/notifiers/push/key")) return new Response(JSON.stringify({ public_key: "BAEC" }), { status: 200 });
      if (url.endsWith("/notifiers/push")) return new Response("{}", { status: 201 });
      return new Response(null, { status: 204 });
    })
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("turning it on and off", () => {
  it("asks permission from the click, subscribes with the server's key, and hands it over", async () => {
    const b = fakeBrowser();
    expect(await turnOn("tok", "/api")).toBe("on");
    expect(b.Notification.requestPermission).toHaveBeenCalledOnce();
    const key = b.pushManager.subscribe.mock.calls[0][0] as { userVisibleOnly: boolean; applicationServerKey: Uint8Array };
    expect(key.userVisibleOnly).toBe(true);
    expect(Array.from(key.applicationServerKey)).toEqual(Array.from(keyBytes("BAEC")));
    const handed = calls.find((c) => c.url === "/api/notifiers/push")!;
    const body = JSON.parse(String(handed.init!.body));
    expect(body.subscription.endpoint).toBe("https://fcm.googleapis.com/fcm/send/abc");
    expect((handed.init!.headers as Record<string, string>).Authorization).toBe("Bearer tok");

    await turnOff("tok", "/api");
    expect(b.subscription()).toBeNull();
    const off = calls.find((c) => c.url === "/api/notifiers/push/unsubscribe")!;
    expect(JSON.parse(String(off.init!.body))).toEqual({ endpoint: "https://fcm.googleapis.com/fcm/send/abc" });
  });

  it("stays off when the person says no in the browser", async () => {
    const b = fakeBrowser();
    b.Notification.requestPermission.mockResolvedValueOnce("denied");
    expect(await turnOn("tok", "/api")).toBe("blocked");
    expect(b.pushManager.subscribe).not.toHaveBeenCalled();
  });
});

describe("closing what needs no answer", () => {
  it("closes a question's notification by its tag", async () => {
    const b = fakeBrowser("granted");
    const n = b.note("q:q1", { session_id: "s1", question_id: "q1" });
    const other = b.note("q:q2", { session_id: "s1", question_id: "q2" });
    await closeQuestionNotifications("q1");
    expect(n.closed).toBe(true);
    expect(other.closed).toBeUndefined();
  });

  it("on coming to the front: settled questions, and the conversation in view", async () => {
    const b = fakeBrowser("granted");
    const settled = b.note("q:q1", { session_id: "s1", question_id: "q1" });
    const waiting = b.note("q:q2", { session_id: "s1", question_id: "q2" });
    const unknown = b.note("q:q3", { session_id: "s9", question_id: "q3" });
    const inView = b.note("q:q4", { session_id: "s2", question_id: "q4" });
    await tidyNotifications({ s1: [{ question_id: "q2" }], s2: [{ question_id: "q4" }] }, "s2");
    expect(settled.closed).toBe(true);
    expect(waiting.closed).toBeUndefined();
    // Nothing is known of that conversation's questions here: left alone.
    expect(unknown.closed).toBeUndefined();
    expect(inView.closed).toBe(true);
  });

  it("closes what an Agent told only once its conversation is in view", async () => {
    const b = fakeBrowser("granted");
    const told = b.note("n:s1", { session_id: "s1" });
    const elsewhere = b.note("n:s2", { session_id: "s2" });
    await tidyNotifications({}, "s1");
    expect(told.closed).toBe(true);
    expect(elsewhere.closed).toBeUndefined();
  });
});
