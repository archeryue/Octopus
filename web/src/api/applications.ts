/** Typed fetch wrappers for the /api/applications routes (applications.md §5).
 *
 * Applications are agent-built static web apps: the row lives here, the files
 * are served under `/apps/{id}/` and rendered in an iframe. */

import type { AppManifest, ApplicationCreate, ApplicationRead, ApplicationUpdate } from ".";

const API = window.location.origin;

/** The cookie the server accepts on `/apps/*` — an iframe can't send an
 * Authorization header, and neither can the app's own `<script src>` /
 * `fetch` sub-requests (applications.md §3). */
export const APP_TOKEN_COOKIE = "octopus_app_token";

function authHeaders(token: string): HeadersInit {
  return { "Content-Type": "application/json", Authorization: `Bearer ${token}` };
}

async function json<T>(res: Response): Promise<T> {
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    const detail =
      body && typeof body.detail === "string" ? body.detail : `HTTP ${res.status}`;
    throw new Error(detail);
  }
  return res.json() as Promise<T>;
}

export async function fetchApplications(
  token: string,
  opts: { archived?: boolean } = {}
): Promise<ApplicationRead[]> {
  const query = opts.archived ? "?archived=true" : "";
  return json(
    await fetch(`${API}/api/applications${query}`, { headers: authHeaders(token) })
  );
}

/** Archive an application: it leaves every list but the Applications page's
 * Archived section, keeping its row and its files, so restoring it puts it
 * back exactly as it was. */
export async function archiveApplication(
  token: string,
  id: string
): Promise<ApplicationRead> {
  return json(
    await fetch(`${API}/api/applications/${id}/archive`, {
      method: "POST",
      headers: authHeaders(token),
    })
  );
}

export async function unarchiveApplication(
  token: string,
  id: string
): Promise<ApplicationRead> {
  return json(
    await fetch(`${API}/api/applications/${id}/unarchive`, {
      method: "POST",
      headers: authHeaders(token),
    })
  );
}

/** Pin an application to the sidebar (at the bottom), or take it out. An
 * unpinned application keeps serving; only the sidebar stops listing it
 * (sidebar-pins.md). */
export async function setApplicationPinned(
  token: string,
  id: string,
  pinned: boolean
): Promise<ApplicationRead> {
  return json(
    await fetch(`${API}/api/applications/${id}/${pinned ? "pin" : "unpin"}`, {
      method: "POST",
      headers: authHeaders(token),
    })
  );
}

/** Let an application tell its person on their devices, or stop it
 * (agent-notify.md §8). The person's own grant: off until they give it. */
export async function setApplicationNotifications(
  token: string,
  id: string,
  allowed: boolean
): Promise<ApplicationRead> {
  return json(
    await fetch(`${API}/api/applications/${id}/notifications`, {
      method: "PUT",
      headers: authHeaders(token),
      body: JSON.stringify({ allowed }),
    })
  );
}

/** The sidebar order of the pinned applications, top first. Returns every
 * live application in its new state. */
export async function reorderApplicationPins(
  token: string,
  ids: string[]
): Promise<ApplicationRead[]> {
  return json(
    await fetch(`${API}/api/applications/pin-order`, {
      method: "PUT",
      headers: authHeaders(token),
      body: JSON.stringify({ ids }),
    })
  );
}

/** The create body as callers actually write it. `instructions` and
 * `entrypoint` carry server-side defaults, but openapi-typescript keeps
 * defaulted fields required — so relax exactly those two here rather than
 * making every call site restate them. */
export type NewApplication = Omit<
  ApplicationCreate,
  "instructions" | "entrypoint"
> &
  Partial<Pick<ApplicationCreate, "instructions" | "entrypoint">>;

export async function createApplication(
  token: string,
  body: NewApplication
): Promise<ApplicationRead> {
  return json(
    await fetch(`${API}/api/applications`, {
      method: "POST",
      headers: authHeaders(token),
      body: JSON.stringify(body),
    })
  );
}

export async function updateApplication(
  token: string,
  id: string,
  body: ApplicationUpdate
): Promise<ApplicationRead> {
  return json(
    await fetch(`${API}/api/applications/${id}`, {
      method: "PATCH",
      headers: authHeaders(token),
      body: JSON.stringify(body),
    })
  );
}

export async function buildApplication(
  token: string,
  id: string,
  prompt: string
): Promise<ApplicationRead> {
  return json(
    await fetch(`${API}/api/applications/${id}/build`, {
      method: "POST",
      headers: authHeaders(token),
      body: JSON.stringify({ prompt }),
    })
  );
}

/** Copy an application that ships with Octopus into one of the account's
 * own (apps-in-the-conversation.md §7): `agentId` is who changes it from here. */
export async function forkApplication(
  token: string,
  id: string,
  name: string,
  agentId: string
): Promise<ApplicationRead> {
  return json(
    await fetch(`${API}/api/applications/${id}/fork`, {
      method: "POST",
      headers: authHeaders(token),
      body: JSON.stringify({ name, agent_id: agentId }),
    })
  );
}

/** Publish the token to the `/apps` path so the iframe (and everything the
 * app itself loads) authenticates. Same-origin, so a plain document.cookie
 * write is all it takes; `Secure` only when the page is already https, or the
 * browser drops it on plain-http localhost. */
export function primeAppCookie(token: string): void {
  const secure = window.location.protocol === "https:" ? "; Secure" : "";
  document.cookie = `${APP_TOKEN_COOKIE}=${encodeURIComponent(
    token
  )}; path=/apps; SameSite=Lax${secure}`;
}

/** URL of an application's entry document. `v` busts the iframe cache on an
 * explicit reload (the server sends no-store, but a same-src assignment
 * wouldn't re-navigate at all). */
export function applicationUrl(id: string, version?: number | string): string {
  const q = version === undefined ? "" : `?v=${encodeURIComponent(String(version))}`;
  return `${API}/apps/${id}/${q}`;
}

/** The URL of a page inside an application (apps-in-the-conversation.md §4.1):
 * `target` resolved against the app's own root, so a fragment, a query or a
 * relative path all land inside it. Anything that would resolve elsewhere —
 * an absolute path, `..`, another origin — is refused here as well as by the
 * server, because this is the string an iframe is pointed at. `version`, as
 * for `applicationUrl`, forces a fresh navigation. */
export function appTargetUrl(id: string, target: string, version?: number | string): string {
  const root = `${API}/apps/${id}/`;
  const url = new URL(target || "", root);
  if (url.origin !== window.location.origin || !url.pathname.startsWith(`/apps/${id}/`)) {
    return root;
  }
  if (version !== undefined) url.searchParams.set("v", String(version));
  return url.href;
}

/** What an app's `octopus.json` says — how the panel moves it to a new page
 * without a reload. */
export async function fetchApplicationManifest(token: string, id: string): Promise<AppManifest> {
  return json<AppManifest>(
    await fetch(`${API}/api/applications/${id}/manifest`, { headers: authHeaders(token) })
  );
}
