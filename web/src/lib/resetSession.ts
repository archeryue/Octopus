import { useSessionStore, type SessionInfo } from "../stores/sessionStore";

/** Start a conversation over: the server stops whatever the session is doing
 * (a turn, its CLI process, open questions), puts it in Archived with its
 * history, and answers with a fresh session of the same name and working
 * directory, on its agent's engine as it is now (harness-errors.md §4.2),
 * which takes its place here: what `/reset` does. `forget` drops whatever
 * else the caller holds for the old session. Throws when the server refuses. */
export async function resetSession(
  sessionId: string,
  forget?: (sessionId: string) => void
): Promise<SessionInfo> {
  const token = useSessionStore.getState().token;
  const res = await fetch(`${window.location.origin}/api/sessions/${sessionId}/archive`, {
    method: "POST",
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const fresh = (await res.json()) as SessionInfo;
  // The `session_archived` WS broadcast also updates the sessions list for any
  // other clients — and may have already landed in this tab before the HTTP
  // response. Dedupe by id on both removal AND insertion so the two paths
  // converge to the same list regardless of arrival order.
  const store = useSessionStore.getState();
  // The archived session is going away — drop any deferred /fork for it.
  store.clearPendingFork(sessionId);
  forget?.(sessionId);
  const next = store.sessions.filter((s) => s.id !== sessionId && s.id !== fresh.id);
  next.push(fresh);
  store.setSessions(next);
  store.setActiveSessionId(fresh.id);
  store.setMessages(fresh.id, []);
  store.setPendingQueue(fresh.id, []);
  store.setPendingQuestions(fresh.id, []);
  return fresh;
}
