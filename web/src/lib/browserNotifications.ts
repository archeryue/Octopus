/**
 * This browser's notifications: when an Agent asks its person something, the
 * device is told even when Octopus is not in front (browser-notifications.md).
 *
 * A notification is a push — the server sends it through the browser's push
 * service to `public/sw.js`, the service worker, which shows it — because a
 * page cannot reach anyone once it is in the background, and on iOS a
 * home-screen app's page is not running at all then. So turning them on is:
 * the browser's permission (asked only from a click: browsers refuse
 * otherwise), a push subscription made with the server's key, and that
 * subscription handed to the server.
 */

export type NotifyState =
  /** On here: subscribed, and the server has it. */
  | "on"
  /** Can be turned on with a click. */
  | "off"
  /** The person said no in the browser; only the browser's settings undo it. */
  | "blocked"
  /** iOS only shows notifications for Octopus added to the home screen. */
  | "needs-home-screen"
  /** This browser has no push at all. */
  | "unsupported";

const SW_URL = "/sw.js";

export interface PushEnv {
  hasPush: boolean;
  permission: NotificationPermission | "unsupported";
  ios: boolean;
  standalone: boolean;
}

export function pushEnv(): PushEnv {
  const nav = navigator as Navigator & { standalone?: boolean };
  const ios =
    /iPhone|iPad|iPod/.test(nav.userAgent) || (/Macintosh/.test(nav.userAgent) && nav.maxTouchPoints > 1);
  const standalone =
    nav.standalone === true || (typeof window.matchMedia === "function" && window.matchMedia("(display-mode: standalone)").matches);
  const hasPush =
    typeof window !== "undefined" &&
    window.isSecureContext &&
    "serviceWorker" in navigator &&
    "PushManager" in window &&
    "Notification" in window;
  return {
    hasPush,
    permission: "Notification" in window ? Notification.permission : "unsupported",
    ios,
    standalone,
  };
}

/** What can be offered here, before asking the subscription. */
export function baseState(env: PushEnv): Exclude<NotifyState, "on"> {
  if (!env.hasPush) return env.ios && !env.standalone ? "needs-home-screen" : "unsupported";
  if (env.permission === "denied") return "blocked";
  return "off";
}

/** A name for this device the person will recognize in their list. */
export function deviceLabel(userAgent: string = navigator.userAgent): string {
  const os = /iPhone/.test(userAgent)
    ? "iPhone"
    : /iPad/.test(userAgent) || (/Macintosh/.test(userAgent) && navigator.maxTouchPoints > 1)
      ? "iPad"
      : /Android/.test(userAgent)
        ? "Android"
        : /Windows/.test(userAgent)
          ? "Windows"
          : /Macintosh/.test(userAgent)
            ? "Mac"
            : /Linux/.test(userAgent)
              ? "Linux"
              : "This device";
  const browser = /Edg\//.test(userAgent)
    ? "Edge"
    : /Firefox\//.test(userAgent)
      ? "Firefox"
      : /Chrome\//.test(userAgent)
        ? "Chrome"
        : /Safari\//.test(userAgent)
          ? "Safari"
          : "";
  return browser ? `${browser} on ${os}` : os;
}

/** The server's key as the bytes `subscribe` takes. */
export function keyBytes(base64url: string): Uint8Array<ArrayBuffer> {
  const pad = "=".repeat((4 - (base64url.length % 4)) % 4);
  const raw = atob((base64url + pad).replace(/-/g, "+").replace(/_/g, "/"));
  const out = new Uint8Array(new ArrayBuffer(raw.length));
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
  return out;
}

/** Register the service worker; every page load does, so a new `sw.js`
 *  reaches the browser with the release that brought it. */
export async function registerServiceWorker(): Promise<ServiceWorkerRegistration | null> {
  if (!pushEnv().hasPush && !("serviceWorker" in navigator)) return null;
  try {
    return await navigator.serviceWorker.register(SW_URL, { scope: "/" });
  } catch {
    return null;
  }
}

async function registration(): Promise<ServiceWorkerRegistration | null> {
  if (!("serviceWorker" in navigator)) return null;
  return (await navigator.serviceWorker.getRegistration("/")) ?? (await registerServiceWorker());
}

/** Whether this browser is on, as far as it can tell without the server. */
export async function currentState(): Promise<NotifyState> {
  const env = pushEnv();
  const base = baseState(env);
  if (base !== "off" || env.permission !== "granted") return base;
  const reg = await registration();
  const sub = await reg?.pushManager.getSubscription();
  return sub ? "on" : "off";
}

/** Turn notifications on here. Must be called from the person's click. */
export async function turnOn(token: string, api: string = `${window.location.origin}/api`): Promise<NotifyState> {
  const env = pushEnv();
  const base = baseState(env);
  if (base !== "off") return base;
  const permission = await Notification.requestPermission();
  if (permission !== "granted") return permission === "denied" ? "blocked" : "off";
  const reg = await registration();
  if (!reg) return "unsupported";
  const headers = { Authorization: `Bearer ${token}`, "Content-Type": "application/json" };
  const keyRes = await fetch(`${api}/notifiers/push/key`, { headers });
  if (!keyRes.ok) throw new Error(`The server did not give its key (${keyRes.status}).`);
  const { public_key } = (await keyRes.json()) as { public_key: string };
  let sub = await reg.pushManager.getSubscription();
  // A subscription made with another key (another Octopus on this origin
  // once, or a key that changed) cannot be pushed to with this one.
  if (sub && !sameKey(sub, public_key)) {
    await sub.unsubscribe();
    sub = null;
  }
  sub ??= await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(public_key) });
  const res = await fetch(`${api}/notifiers/push`, {
    method: "POST",
    headers,
    body: JSON.stringify({ subscription: sub.toJSON(), label: deviceLabel() }),
  });
  if (!res.ok) throw new Error(`The server did not take this browser (${res.status}).`);
  return "on";
}

function sameKey(sub: PushSubscription, publicKey: string): boolean {
  const have = sub.options?.applicationServerKey;
  if (!have) return true;
  const want = keyBytes(publicKey);
  const got = new Uint8Array(have);
  return got.length === want.length && got.every((b, i) => b === want[i]);
}

/** Turn notifications off here — the person's choice, or signing out. */
export async function turnOff(token: string, api: string = `${window.location.origin}/api`): Promise<void> {
  const reg = await registration();
  const sub = await reg?.pushManager.getSubscription();
  if (!sub) return;
  const endpoint = sub.endpoint;
  await sub.unsubscribe().catch(() => false);
  if (token) {
    await fetch(`${api}/notifiers/push/unsubscribe`, {
      method: "POST",
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify({ endpoint }),
    }).catch(() => {});
  }
}

/** Close this device's notifications about a question that no longer needs
 *  an answer — answered here, or anywhere. */
export async function closeQuestionNotifications(questionId: string): Promise<void> {
  const reg = await registration().catch(() => null);
  if (!reg || typeof reg.getNotifications !== "function") return;
  for (const n of await reg.getNotifications({ tag: `q:${questionId}` })) n.close();
}

/** Close the notifications this page knows need nothing more: a question no
 *  longer pending in a conversation whose questions it holds, and any —
 *  question or something an Agent told (`n:`, agent-notify.md) — in the
 *  conversation the person is looking at right now. Run when the page comes
 *  to the front and when a conversation is opened, which is when a person
 *  would otherwise find a stale one on the lock screen. */
export async function tidyNotifications(
  pending: Record<string, readonly { question_id: string }[]>,
  lookingAt: string | null,
): Promise<void> {
  const reg = await registration().catch(() => null);
  if (!reg || typeof reg.getNotifications !== "function") return;
  for (const n of await reg.getNotifications()) {
    const data = (n.data ?? {}) as { session_id?: string; question_id?: string };
    if (!data.session_id) continue;
    if (n.tag.startsWith("n:")) {
      if (data.session_id === lookingAt) n.close();
      continue;
    }
    if (!n.tag.startsWith("q:")) continue;
    const known = pending[data.session_id];
    const stale = known !== undefined && !known.some((q) => q.question_id === data.question_id);
    if (stale || data.session_id === lookingAt) n.close();
  }
}
