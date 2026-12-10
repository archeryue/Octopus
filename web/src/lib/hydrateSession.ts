import type { SessionInfo } from "../stores/sessionStore";
import { useSessionStore } from "../stores/sessionStore";

const API = window.location.origin;

/** Fields `GET /api/sessions/{id}` adds on top of SessionInfo. */
const DETAIL_ONLY_FIELDS = [
  "messages",
  "pending_queue",
  "pending_questions",
  "subagents",
  "next_message_seq",
] as const;

/** `GET /api/sessions/{id}` returns a SessionInfo superset — drop the
 * detail-only fields so the sidebar list holds a clean SessionInfo. */
export function sessionInfoFromDetail(detail: Record<string, unknown>): SessionInfo {
  const info = { ...detail };
  for (const field of DETAIL_ONLY_FIELDS) delete info[field];
  return info as unknown as SessionInfo;
}

/** Sessions this tab has seen put away. An answer to a request sent just
 * before says "live" and arrives after: it must not bring the row back. */
const putAway = new Set<string>();

/** A live or archived session this tab already has a row for. */
export function knownSession(id: string): SessionInfo | undefined {
  const { sessions, archivedSessions } = useSessionStore.getState();
  return sessions.find((s) => s.id === id) ?? archivedSessions.find((s) => s.id === id);
}

/** The server archived it: out of the list, and still there to read. */
export function sessionPutAway(id: string): void {
  putAway.add(id);
  const store = useSessionStore.getState();
  const row = store.sessions.find((s) => s.id === id);
  if (!row) return;
  store.setSessions(store.sessions.filter((s) => s.id !== id));
  store.setArchivedSessions([
    { ...row, archived: true },
    ...store.archivedSessions.filter((s) => s.id !== id),
  ]);
}

/** It is back: a follow-up reached it, or somebody restored it. */
export async function sessionBroughtBack(id: string): Promise<void> {
  putAway.delete(id);
  const store = useSessionStore.getState();
  const row = store.archivedSessions.find((s) => s.id === id);
  if (row) {
    store.setArchivedSessions(store.archivedSessions.filter((s) => s.id !== id));
    addSessionInfo({ ...row, archived: false });
  } else {
    await hydrateSession(id);
  }
}

/** Make sure this tab has a row for `sessionId`.
 *
 * Sessions created server-side — an application's build session, a delegation
 * child, a fork — exist before any client hears about them, and the list is
 * only fetched on mount and on reconnect. Without this, opening one shows a
 * transcript the sidebar and chat header can't name. No-op when it's already
 * there.
 */
export async function hydrateSession(sessionId: string): Promise<void> {
  const store = useSessionStore.getState();
  if (!sessionId || !store.token) return;
  if (knownSession(sessionId)) return;
  try {
    const res = await fetch(`${API}/api/sessions/${sessionId}`, {
      headers: { Authorization: `Bearer ${store.token}` },
    });
    if (!res.ok) return;
    addSessionInfo(sessionInfoFromDetail(await res.json()));
  } catch {
    // The mount fetch / reconnect refetch will pick it up.
  }
}

/** Add a session to the list it belongs in, live or archived, unless it's
 * already there (a concurrent hydrate or the reconnect refetch may have won
 * the race). */
export function addSessionInfo(info: SessionInfo): void {
  const store = useSessionStore.getState();
  if (store.sessions.some((s) => s.id === info.id)) return;
  if (info.archived || putAway.has(info.id)) {
    if (store.archivedSessions.some((s) => s.id === info.id)) return;
    store.setArchivedSessions([...store.archivedSessions, { ...info, archived: true }]);
    return;
  }
  store.setSessions([...store.sessions, info]);
}
