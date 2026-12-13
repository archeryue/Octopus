/**
 * What the person has typed and not sent, per conversation
 * (interaction-review.md §1.1): kept in localStorage, so switching
 * conversations, a reload or a closed tab never loses a long message.
 */

const PREFIX = "octopus.draft.";

export function readDraft(sessionId: string | null): string {
  if (!sessionId) return "";
  try {
    return window.localStorage.getItem(PREFIX + sessionId) ?? "";
  } catch {
    return "";
  }
}

export function writeDraft(sessionId: string | null, text: string): void {
  if (!sessionId) return;
  try {
    if (text) window.localStorage.setItem(PREFIX + sessionId, text);
    else window.localStorage.removeItem(PREFIX + sessionId);
  } catch {
    // Storage full or refused: the box still holds it until the page closes.
  }
}
