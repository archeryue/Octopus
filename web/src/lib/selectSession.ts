import { addSessionInfo, sessionInfoFromDetail } from "./hydrateSession";
import { fetchViews } from "../api/views";
import { useViewStore } from "../stores/viewStore";
import { useSessionStore } from "../stores/sessionStore";
import { applyTranscript } from "./transcript";

const API = window.location.origin;

/** Make `sessionId` the active chat session and load its snapshot.
 *
 * Selecting a session is more than a store write: the transcript, the pending
 * queue, the pending questions and the bg-task records all have to come down
 * with it, and the WS dedup baseline has to be bumped so a broadcast that
 * raced the fetch isn't rendered twice. The sidebar and the application view
 * both need exactly that, so it lives here rather than in either component.
 */
export async function selectSession(
  sessionId: string,
  agentId?: string | null
): Promise<void> {
  const store = useSessionStore.getState();
  const { token } = store;
  if (agentId) store.setActiveAgentId(agentId);
  store.setActiveSessionId(sessionId);

  const headers = { Authorization: `Bearer ${token}` };
  try {
    const [detailRes, bgRes, cardsRes] = await Promise.all([
      fetch(`${API}/api/sessions/${sessionId}`, { headers }),
      fetch(`${API}/api/sessions/${sessionId}/bg-tasks`, { headers }),
      fetch(`${API}/api/sessions/${sessionId}/cards`, { headers }),
    ]);
    if (detailRes.ok) {
      const data = await detailRes.json();
      const s = useSessionStore.getState();
      // A session created server-side (an application's build session, a
      // delegation child) may not be in the sidebar list yet. We already have
      // its detail in hand — adopt it rather than spending another request.
      addSessionInfo(sessionInfoFromDetail(data));
      applyTranscript(sessionId, data);
      s.setPendingQueue(sessionId, data.pending_queue || []);
      s.setPendingQuestions(sessionId, data.pending_questions || []);
      // Sub-agent cards are live state the server remembers for us, so a
      // reload mid-run repaints them instead of showing a frozen tool call.
      s.setSubagents(sessionId, data.subagents || []);
    }
    if (bgRes.ok) {
      useSessionStore.getState().setBgTasks(sessionId, await bgRes.json());
    }
    // App cards at their latest version (app-tools-and-cards.md §7) — the
    // tool_result holds the version the call ended at.
    if (cardsRes.ok) {
      const cards = await cardsRes.json();
      if (Array.isArray(cards)) useSessionStore.getState().setCards(cards);
    }
    // Connectors' pages, placed under their calls (mcp-apps-host.md §7).
    void fetchViews(token, sessionId)
      .then((views) => useViewStore.getState().setViews(sessionId, views))
      .catch(() => {});
  } catch {
    // A failed snapshot load leaves the session selected but empty; the WS
    // reconnect path refetches it.
  }
}

/** Open a conversation an application asked for (`octopus:v1:session`,
 * apps-in-the-conversation.md §4.3) — the Artifacts app's "open the
 * conversation it came from". An app names the id, so it is checked before
 * anything changes on screen: one the sidebar doesn't know must be one the
 * server will show this account (it answers 404 for anyone else's).
 * Returns whether it opened. */
export async function openSessionFromApp(sessionId: string): Promise<boolean> {
  const { token, sessions } = useSessionStore.getState();
  const known = sessions.find((s) => s.id === sessionId);
  if (!known) {
    try {
      const res = await fetch(`${API}/api/sessions/${encodeURIComponent(sessionId)}`, {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!res.ok) return false;
    } catch {
      return false;
    }
  }
  await selectSession(sessionId, known?.agent_id ?? null);
  return true;
}
