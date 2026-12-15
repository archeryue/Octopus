/**
 * What an agent's `octox notify` came to, read from its own tool_result
 * (agent-notify.md §5): still going out, sent (to how many devices), not sent
 * because this run may not tell the person (and why), or refused outright.
 * Pure, so it is tested on its own.
 */

import type { Message } from "../stores/sessionStore";
import { refusalReason, resultBody } from "./octoCall";

export type NotifyOutcome =
  | { kind: "pending" }
  | { kind: "sent"; devices: number }
  | { kind: "held"; reason: string }
  | { kind: "refused"; reason: string };

export function notifyOutcome(result: Message | undefined): NotifyOutcome {
  if (!result) return { kind: "pending" };
  const text = typeof result.content === "string" ? result.content : "";
  const body = resultBody(text);
  if (body && typeof body === "object" && typeof (body as { sent?: unknown }).sent === "boolean") {
    const b = body as { sent: boolean; devices?: unknown; note?: unknown };
    if (b.sent) return { kind: "sent", devices: typeof b.devices === "number" ? b.devices : 0 };
    return { kind: "held", reason: typeof b.note === "string" ? b.note : "Not sent." };
  }
  return { kind: "refused", reason: refusalReason(text, "The notification could not be sent.") };
}
