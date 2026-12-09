import type { Agent, SessionInfo } from "../stores/sessionStore";

/** Which engine a conversation runs on, and on which credential — told the way
 * the server decides it (`effective_credential_id`), so the header never names
 * something a turn will not use (harness-errors.md §4.1).
 *
 * A session keeps the backend it was created with. Its agent's backend can
 * change afterwards, and the agent's credential then belongs to another engine:
 * the session no longer inherits it. Showing the agent's new credential on the
 * old conversation is what made a Codex conversation look like an Antigravity
 * one until its turn failed. */

const DEFAULT_BACKEND = "claude-code";

export function sessionBackend(session: SessionInfo): string {
  return session.backend || DEFAULT_BACKEND;
}

export function agentBackend(agent: Agent | undefined | null): string | null {
  return agent ? agent.backend || DEFAULT_BACKEND : null;
}

/** Does the session run on the engine its agent is on now? */
export function onAgentBackend(session: SessionInfo, agent: Agent | undefined | null): boolean {
  const theirs = agentBackend(agent);
  return theirs === null || theirs === sessionBackend(session);
}

/** The agent's credential, when the session inherits it: it has none of its
 * own, and its agent is on its backend. */
export function inheritedCredentialId(
  session: SessionInfo,
  agent: Agent | undefined | null
): string | null {
  if (session.credential_id || !agent?.credential_id) return null;
  return onAgentBackend(session, agent) ? agent.credential_id : null;
}

/** The credential a turn of this session runs on, or null for the CLI's own
 * sign-in. */
export function effectiveCredentialId(
  session: SessionInfo,
  agent: Agent | undefined | null
): string | null {
  return session.credential_id ?? inheritedCredentialId(session, agent);
}
