import { useState } from "react";
import { backendLabel } from "../lib/backends";
import { startAgentChat } from "../lib/openAgentChat";
import { agentBackend, onAgentBackend, sessionBackend } from "../lib/sessionEngine";
import { useSessionStore, type Agent, type SessionInfo } from "../stores/sessionStore";

/** Said above a conversation whose agent has moved to another engine
 * (harness-errors.md §4.1).
 *
 * A conversation stays on the engine it was created with — the person's
 * decision, 2026-12-09 — so changing an agent's engine changes its *new*
 * conversations only. Nothing on the page said so: the header named the
 * agent's new credential, the conversation looked switched, and its turn
 * failed. This says which engine it runs on, that the agent has moved, and
 * offers what actually moves it: a new conversation with the agent. */
export function EngineBanner({
  session,
  agent,
}: {
  session: SessionInfo;
  agent: Agent | undefined;
}) {
  const display = useSessionStore((s) => s.backendDisplay);
  const [starting, setStarting] = useState(false);
  const [failed, setFailed] = useState(false);
  const theirs = agentBackend(agent);
  if (!agent || theirs === null || onAgentBackend(session, agent)) return null;

  const ours = backendLabel(display, sessionBackend(session));
  const now = backendLabel(display, theirs);

  const start = async () => {
    setStarting(true);
    setFailed(false);
    try {
      await startAgentChat(agent.id);
    } catch {
      setFailed(true);
    } finally {
      setStarting(false);
    }
  };

  return (
    <div
      className="chat-engine-banner flex flex-wrap items-center gap-x-2 gap-y-1 px-4 py-1.5 shrink-0 border-b border-warn-border bg-warn-bg text-xs text-warn-foreground"
      data-testid="engine-banner"
    >
      <span>
        This conversation runs on <strong className="font-semibold">{ours}</strong>.{" "}
        {agent.name} now uses <strong className="font-semibold">{now}</strong> — that
        applies to new conversations; this one stays on {ours}.
      </span>
      {failed && <span className="text-destructive">Could not start one.</span>}
      <button
        type="button"
        onClick={start}
        disabled={starting}
        className="btn-engine-new-chat ml-auto text-primary hover:underline disabled:opacity-50"
      >
        {starting ? "Starting…" : `New conversation on ${now} →`}
      </button>
    </div>
  );
}
