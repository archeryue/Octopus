import { useSessionStore, type SessionInfo } from "../stores/sessionStore";

/** Change a conversation (`PATCH /api/sessions/{id}`) — its sign-in, its
 * engine (harness-errors.md §4.3), its name or model — and put the answer in
 * the list. Throws an Error carrying the server's reason when it refuses. */
export async function patchSession(
  sessionId: string,
  body: Record<string, unknown>
): Promise<SessionInfo> {
  const { token } = useSessionStore.getState();
  const res = await fetch(`${window.location.origin}/api/sessions/${sessionId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const detail = await res.json().catch(() => null);
    throw new Error(typeof detail?.detail === "string" ? detail.detail : `HTTP ${res.status}`);
  }
  const updated = (await res.json()) as SessionInfo;
  const store = useSessionStore.getState();
  store.setSessions(store.sessions.map((s) => (s.id === updated.id ? updated : s)));
  return updated;
}

/** Move a conversation to another engine, in place. */
export function moveSessionEngine(sessionId: string, backend: string): Promise<SessionInfo> {
  return patchSession(sessionId, { backend });
}
