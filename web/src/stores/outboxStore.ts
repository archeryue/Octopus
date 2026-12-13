/**
 * What the person sent that Octopus has not yet shown back
 * (interaction-review.md §1.1).
 *
 * A message is drawn in the conversation the moment it is sent, under an id
 * the browser gives it (`clientId`). Octopus acknowledges it
 * (`message_received`) and later shows it under the same id (`user_message`,
 * `queued` or `steered`), at which point the transcript has it and the entry
 * here goes. Until then the entry is one of:
 *
 * - `sending`: on an open connection, not yet acknowledged. With no answer in
 *   `ACK_TIMEOUT_MS` it is `failed`.
 * - `waiting`: no connection. It is sent when the connection is back; a
 *   repeat of one that did arrive starts nothing (Octopus keys on the id).
 * - `checking`: restored from a reload, before Octopus has said whether it has
 *   it (`GET /api/sessions/{id}/client-messages`).
 * - `failed`: not taken, with the reason; the person retries it or takes it
 *   back into the box. Never sent again on its own.
 *
 * An entry that is not yet acknowledged is kept in localStorage, so a reload
 * or a closed tab never loses what was typed. Its own store: keyed by session,
 * sharing nothing else with sessionStore.
 */

import { create } from "zustand";

import type { AttachmentMetadata } from "./sessionStore";

export type OutboxState = "sending" | "waiting" | "checking" | "failed";

export interface OutboxEntry {
  clientId: string;
  sessionId: string;
  content: string;
  attachmentIds?: string[];
  /** Shown on the bubble; the ids are what is sent. */
  attachments?: AttachmentMetadata[];
  state: OutboxState;
  /** Octopus has it; it only waits to be shown under its id. */
  acked?: boolean;
  /** Why it failed, in words for the person. */
  error?: string;
  /** When it was first sent (ms): the order entries are drawn and resent in. */
  at: number;
}

export const ACK_TIMEOUT_MS = 10_000;
export const OUTBOX_KEY = "octopus.outbox";

/** An id the server accepts (`^[A-Za-z0-9_-]{8,64}$`). `getRandomValues`, not
 *  `randomUUID`: the latter exists only on a secure origin, and Octopus is
 *  also reached over plain http on a LAN. */
export function newClientId(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return "c-" + Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** What survives a reload: everything Octopus has not acknowledged, each
 *  to be asked about before it is shown as sent or not. */
export function restore(raw: string | null): OutboxEntry[] {
  if (!raw) return [];
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed
      .filter(
        (e): e is OutboxEntry =>
          !!e &&
          typeof e === "object" &&
          typeof (e as OutboxEntry).clientId === "string" &&
          typeof (e as OutboxEntry).sessionId === "string" &&
          typeof (e as OutboxEntry).content === "string" &&
          typeof (e as OutboxEntry).at === "number"
      )
      .map((e) => ({ ...e, state: "checking" as const, acked: false, error: undefined }));
  } catch {
    return [];
  }
}

function load(): OutboxEntry[] {
  try {
    return restore(window.localStorage.getItem(OUTBOX_KEY));
  } catch {
    return [];
  }
}

function save(entries: OutboxEntry[]): void {
  const kept = entries.filter((e) => !e.acked);
  try {
    if (kept.length) window.localStorage.setItem(OUTBOX_KEY, JSON.stringify(kept));
    else window.localStorage.removeItem(OUTBOX_KEY);
  } catch {
    // Storage full or refused: the entry still shows until the page closes.
  }
}

interface OutboxStore {
  entries: OutboxEntry[];
  add: (entry: OutboxEntry) => void;
  update: (clientId: string, patch: Partial<OutboxEntry>) => void;
  remove: (clientId: string) => void;
}

export const useOutboxStore = create<OutboxStore>((set) => ({
  entries: load(),
  add: (entry) =>
    set((s) => {
      const entries = [...s.entries, entry];
      save(entries);
      return { entries };
    }),
  update: (clientId, patch) =>
    set((s) => {
      if (!s.entries.some((e) => e.clientId === clientId)) return {};
      const entries = s.entries.map((e) => (e.clientId === clientId ? { ...e, ...patch } : e));
      save(entries);
      return { entries };
    }),
  remove: (clientId) =>
    set((s) => {
      if (!s.entries.some((e) => e.clientId === clientId)) return {};
      const entries = s.entries.filter((e) => e.clientId !== clientId);
      save(entries);
      return { entries };
    }),
}));

/** One session's entries, oldest first. */
export function entriesFor(entries: OutboxEntry[], sessionId: string | null): OutboxEntry[] {
  if (!sessionId) return [];
  return entries.filter((e) => e.sessionId === sessionId).sort((a, b) => a.at - b.at);
}
