import { useState } from "react";
import { IconX } from "@tabler/icons-react";
import { backendLabel } from "../lib/backends";
import { agentBackend, onAgentBackend, sessionBackend } from "../lib/sessionEngine";
import { useSessionStore, type Agent, type SessionInfo } from "../stores/sessionStore";

/** Where a closed notice is remembered: per conversation *and* the engine its
 * agent had moved to, so closing it is for this move only — if the agent moves
 * again, the conversation is told again. */
const closedKey = (sessionId: string, agentEngine: string) =>
  `octopus:engine-banner-closed:${sessionId}:${agentEngine}`;

function isClosed(sessionId: string, agentEngine: string): boolean {
  try {
    return localStorage.getItem(closedKey(sessionId, agentEngine)) === "1";
  } catch {
    return false;
  }
}

/** Said above a conversation whose agent has moved to another engine
 * (harness-errors.md §4.1, §4.3).
 *
 * A conversation stays on the engine it was created with — the person's
 * decision, 2026-12-09 — so changing an agent's engine changes its *new*
 * conversations only. This says which engine it runs on, and offers what moves
 * it: **Continue on <engine>** moves this same conversation there, in place
 * (§4.3) — its transcript, name, folder and schedules stay, and the new engine
 * is handed its recent history. It can be closed: a notice the person has read
 * and chosen to leave is clutter (Archer, 2026-12-23). */
export function EngineBanner({
  session,
  agent,
  onContinue,
}: {
  session: SessionInfo;
  agent: Agent | undefined;
  /** Move this conversation to `backend`, its agent's engine. */
  onContinue: (backend: string) => Promise<unknown>;
}) {
  const display = useSessionStore((s) => s.backendDisplay);
  const [starting, setStarting] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  // The closed notices this page has seen closed, so closing one re-renders.
  const [closedNow, setClosedNow] = useState<Set<string>>(() => new Set());
  const theirs = agentBackend(agent);
  if (!agent || theirs === null || onAgentBackend(session, agent)) return null;
  const key = closedKey(session.id, theirs);
  if (closedNow.has(key) || isClosed(session.id, theirs)) return null;

  const ours = backendLabel(display, sessionBackend(session));
  const now = backendLabel(display, theirs);

  const start = async () => {
    setStarting(true);
    setFailed(null);
    try {
      await onContinue(theirs);
    } catch (e) {
      setFailed(e instanceof Error && e.message ? e.message : "Could not move it there.");
    } finally {
      setStarting(false);
    }
  };

  const close = () => {
    try {
      localStorage.setItem(key, "1");
    } catch {
      // Private mode: closed for as long as this page is open.
    }
    setClosedNow((s) => new Set(s).add(key));
  };

  return (
    <div
      className="chat-engine-banner flex flex-wrap items-center gap-x-2 gap-y-1 px-4 py-1.5 shrink-0 border-b border-warn-border bg-warn-bg text-xs text-warn-foreground"
      data-testid="engine-banner"
    >
      <span className="min-w-0 flex-1">
        This conversation runs on <strong className="font-semibold">{ours}</strong>;{" "}
        {agent.name} now uses <strong className="font-semibold">{now}</strong>.
      </span>
      {failed && <span className="engine-banner-failed text-destructive">{failed}</span>}
      <button
        type="button"
        onClick={start}
        disabled={starting}
        title={`Goes on from its next turn on ${now}, which is handed its recent history. Its schedules stay with it.`}
        className="btn-engine-continue text-primary hover:underline disabled:opacity-50"
      >
        {starting ? "Moving…" : `Continue on ${now} →`}
      </button>
      <button
        type="button"
        onClick={close}
        aria-label="Close this notice"
        className="btn-engine-banner-close -mr-2 inline-flex h-7 w-7 items-center justify-center rounded text-warn-foreground/70 hover:bg-black/5 hover:text-warn-foreground"
      >
        <IconX size={14} />
      </button>
    </div>
  );
}
