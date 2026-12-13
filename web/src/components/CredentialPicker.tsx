import { useState } from "react";
import { IconCheck, IconChevronDown } from "@tabler/icons-react";
import { backendLabel } from "../lib/backends";
import {
  effectiveCredentialId,
  inheritedCredentialId,
  onAgentBackend,
  sessionBackend,
} from "../lib/sessionEngine";
import { useSessionStore, type SessionInfo } from "../stores/sessionStore";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "./ui/dropdown-menu";

const API = window.location.origin;

/** The header's credential chip, as a control.
 *
 * A session's engine credential used to be fixed at creation: if the sign-in
 * it was bound to lapsed or was deleted, the conversation was stranded with no
 * way back. The chip already said which credential a session was burning, so
 * it's the honest place to change it — pick another sign-in for this engine,
 * or fall back to the agent's.
 *
 * Only credentials matching the session's own backend are offered; the server
 * refuses a mismatch anyway (a Codex sign-in can't run a Claude session).
 *
 * It names the engine too, and the credential by the server's own rule
 * (`lib/sessionEngine`): an agent moved to another engine no longer lends its
 * credential to the conversations it left behind, and the chip used to show
 * that credential anyway — a Codex conversation wearing an Antigravity
 * sign-in, until its turn failed (harness-errors.md §4.1).
 */
export function CredentialPicker({ session }: { session: SessionInfo }) {
  const token = useSessionStore((s) => s.token);
  const credentials = useSessionStore((s) => s.credentials);
  const agents = useSessionStore((s) => s.agents);
  const setSessions = useSessionStore((s) => s.setSessions);
  const [busy, setBusy] = useState(false);

  const display = useSessionStore((s) => s.backendDisplay);

  const agent = agents.find((a) => a.id === session.agent_id);
  const backend = sessionBackend(session);
  const engine = backendLabel(display, backend);
  const usable = credentials.filter((c) => c.backend === backend);
  const effectiveId = effectiveCredentialId(session, agent);
  const effective = credentials.find((c) => c.id === effectiveId);
  const inherited = inheritedCredentialId(session, agent) !== null;
  // What "no credential of its own" falls back to: the agent's, only while
  // the agent is on this engine.
  const agentLends = !!agent?.credential_id && onAgentBackend(session, agent);

  const choose = async (credentialId: string | null) => {
    if (busy) return;
    setBusy(true);
    try {
      const res = await fetch(`${API}/api/sessions/${session.id}`, {
        method: "PATCH",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify({ credential_id: credentialId }),
      });
      if (!res.ok) return;
      const updated: SessionInfo = await res.json();
      const all = useSessionStore.getState().sessions;
      setSessions(all.map((s) => (s.id === updated.id ? updated : s)));
    } finally {
      setBusy(false);
    }
  };

  const title = effective
    ? `Runs on ${engine}, signed in as ${effective.label}${inherited ? " (the agent's)" : ""}`
    : `Runs on ${engine}, on the host's own sign-in`;
  // Amber only for a sign-in that needs reconnecting: next to "Connected", an
  // always-amber dot said something was wrong when nothing was
  // (interaction-review.md §2.8).
  const dot = effective?.needs_reconnect ? "bg-warn" : effective ? "bg-success" : "bg-gray-600";

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          className="credential-chip pill pill-neutral transition-colors hover:border-primary-100 hover:bg-primary-50"
          title={title}
          aria-label={`${title}. Change this session's sign-in`}
        >
          <span className={`credential-chip-dot size-1.5 rounded-sm ${dot}`} />
          {/* Only the name its person gave the sign-in (Archer, 2026-12-13:
              engine, dot and "Sign-in:" was too much to read); the host's own
              login has no name of theirs, so it is the engine's. Which engine,
              and whose sign-in, are the title and the menu's heading. */}
          <span className="credential-chip-name max-w-[14rem] truncate font-medium">
            {effective ? effective.label : engine}
          </span>
          <IconChevronDown size={12} className="opacity-60" />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" collisionPadding={8} className="w-64 max-w-[calc(100vw-16px)]">
        <DropdownMenuLabel className="text-xs font-medium text-gray-700">
          Sign-in for this conversation · {engine}
        </DropdownMenuLabel>
        {usable.map((c) => (
          <DropdownMenuItem
            key={c.id}
            className="credential-option"
            onClick={() => choose(c.id)}
          >
            <span className="flex-1 truncate">{c.label}</span>
            {c.needs_reconnect && (
              <span className="font-mono text-[10px] text-warn-foreground">
                expired
              </span>
            )}
            {session.credential_id === c.id && (
              <IconCheck size={14} className="text-primary" />
            )}
          </DropdownMenuItem>
        ))}
        {usable.length === 0 && (
          <DropdownMenuItem disabled>
            No {engine} credentials
          </DropdownMenuItem>
        )}
        <DropdownMenuSeparator />
        <DropdownMenuItem
          className="credential-option-inherit"
          onClick={() => choose(null)}
        >
          <span className="flex-1 truncate">
            {agentLends
              ? `Agent's credential (${agent?.name})`
              : "Host default sign-in"}
          </span>
          {!session.credential_id && <IconCheck size={14} className="text-primary" />}
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
