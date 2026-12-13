/**
 * Sending what the person typed so that a weak network never loses it
 * (interaction-review.md §1.1). The entries live in `stores/outboxStore`; this
 * is what moves them: sent now or when the connection is back, failed when
 * Octopus does not answer, and gone once Octopus shows the message itself.
 *
 * The socket is bound by `useWebSocket` (`bindTransport`); nothing here opens
 * one.
 */

import {
  ACK_TIMEOUT_MS,
  newClientId,
  useOutboxStore,
  type OutboxEntry,
} from "../stores/outboxStore";
import type { AttachmentMetadata } from "../stores/sessionStore";

/** Sends a frame if the connection is open; says whether it did. */
type Transmit = (frame: Record<string, unknown>) => boolean;

let transmit: Transmit = () => false;
/** Reads a conversation's transcript again from Octopus. */
let reload: (sessionId: string) => void = () => {};
const timers = new Map<string, ReturnType<typeof setTimeout>>();

export function bindTransport(fn: Transmit | null, reloadTranscript?: (sessionId: string) => void): void {
  transmit = fn ?? (() => false);
  reload = reloadTranscript ?? (() => {});
}

const outbox = () => useOutboxStore.getState();

function disarm(clientId: string): void {
  const t = timers.get(clientId);
  if (t !== undefined) clearTimeout(t);
  timers.delete(clientId);
}

function frameOf(e: OutboxEntry): Record<string, unknown> {
  const frame: Record<string, unknown> = {
    type: "send_message",
    session_id: e.sessionId,
    content: e.content,
    client_id: e.clientId,
  };
  if (e.attachmentIds?.length) frame.attachment_ids = e.attachmentIds;
  return frame;
}

/** Put it on the wire if there is one; either way, say where it stands. */
function dispatch(e: OutboxEntry): void {
  disarm(e.clientId);
  if (!transmit(frameOf(e))) {
    outbox().update(e.clientId, { state: "waiting", error: undefined });
    return;
  }
  outbox().update(e.clientId, { state: "sending", error: undefined });
  timers.set(
    e.clientId,
    setTimeout(() => {
      timers.delete(e.clientId);
      const now = outbox().entries.find((x) => x.clientId === e.clientId);
      if (now && now.state === "sending" && !now.acked) {
        outbox().update(e.clientId, { state: "failed", error: "Octopus didn't answer." });
      }
    }, ACK_TIMEOUT_MS)
  );
}

/** The person sent this: drawn at once, delivered as soon as it can be. */
export function sendFromOutbox(
  sessionId: string,
  content: string,
  attachmentIds?: string[],
  attachments?: AttachmentMetadata[]
): string {
  const entry: OutboxEntry = {
    clientId: newClientId(),
    sessionId,
    content,
    attachmentIds: attachmentIds?.length ? attachmentIds : undefined,
    attachments: attachments?.length ? attachments : undefined,
    state: "waiting",
    at: Date.now(),
  };
  outbox().add(entry);
  dispatch(entry);
  return entry.clientId;
}

/** The person's Retry: the same message, under the same id. */
export function retry(clientId: string): void {
  const e = outbox().entries.find((x) => x.clientId === clientId);
  if (e) dispatch(e);
}

/** The person takes it back into the box; it is no longer to be sent. */
export function takeBack(clientId: string): OutboxEntry | undefined {
  const e = outbox().entries.find((x) => x.clientId === clientId);
  if (!e) return undefined;
  disarm(clientId);
  outbox().remove(clientId);
  return e;
}

/** The connection dropped: what was on the wire unanswered waits for the next
 *  one. If it did arrive, sending it again starts nothing. */
export function connectionLost(): void {
  for (const e of outbox().entries) {
    if (e.state === "sending" && !e.acked) {
      disarm(e.clientId);
      outbox().update(e.clientId, { state: "waiting" });
    }
  }
}

/** The connection is (back) up: send what waited, and ask about what a reload
 *  left unknown. */
export async function connectionOpened(token: string | null): Promise<void> {
  const entries = [...outbox().entries].sort((a, b) => a.at - b.at);
  for (const e of entries) if (e.state === "waiting") dispatch(e);

  const checking = entries.filter((e) => e.state === "checking");
  const bySession = new Map<string, OutboxEntry[]>();
  for (const e of checking) bySession.set(e.sessionId, [...(bySession.get(e.sessionId) ?? []), e]);
  for (const [sessionId, list] of bySession) {
    const params = new URLSearchParams();
    for (const e of list) params.append("id", e.clientId);
    let res: Response;
    try {
      res = await fetch(`${window.location.origin}/api/sessions/${encodeURIComponent(sessionId)}/client-messages?${params}`, {
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      });
    } catch {
      continue; // still unknown; asked again on the next connection
    }
    if (res.status === 404) {
      // The conversation is gone: nowhere to show it or send it.
      for (const e of list) outbox().remove(e.clientId);
      continue;
    }
    if (!res.ok) continue;
    const body = (await res.json().catch(() => null)) as { taken?: unknown } | null;
    const taken = new Set(Array.isArray(body?.taken) ? (body.taken as string[]) : []);
    for (const e of list) {
      if (taken.has(e.clientId)) outbox().remove(e.clientId); // the transcript shows it
      else outbox().update(e.clientId, { state: "failed", error: "Not sent." });
    }
  }
}

/**
 * Octopus's side, for a frame that concerns an outbox entry. Returns true when
 * the frame was only about the entry and needs nothing else done with it.
 */
export function heard(data: Record<string, unknown>): boolean {
  const clientId = typeof data.client_id === "string" ? data.client_id : null;
  if (!clientId) return false;
  const e = outbox().entries.find((x) => x.clientId === clientId);
  switch (data.type) {
    case "message_received":
      disarm(clientId);
      if (data.duplicate) {
        // A repeat: Octopus has the first. Whatever showed it back may have
        // been lost with the answer, so the transcript is read again rather
        // than trusted to hold it.
        outbox().remove(clientId);
        if (e) reload(e.sessionId);
      } else if (e) outbox().update(clientId, { acked: true, state: "sending", error: undefined });
      return true;
    case "error":
      if (!e) return false;
      disarm(clientId);
      outbox().update(clientId, {
        state: "failed",
        error: typeof data.message === "string" ? data.message : "Not sent.",
      });
      return true;
    case "user_message":
    case "queued":
    case "steered":
      // Shown by Octopus under its id: the transcript (or the queue) has it.
      disarm(clientId);
      outbox().remove(clientId);
      return false;
    default:
      return false;
  }
}
