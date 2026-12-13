/**
 * What an agent's `octox ask` came to, read from its own tool_result
 * (interaction-review.md §2.7): still going out, put to the person (the form
 * is drawn under it), or refused and why. Pure, so it is tested on its own.
 */

import type { Message } from "../stores/sessionStore";
import { refusalReason, resultBody } from "./octoCall";

export type AskOutcome = { kind: "pending" } | { kind: "asked" } | { kind: "refused"; reason: string };

export function askOutcome(result: Message | undefined): AskOutcome {
  if (!result) return { kind: "pending" };
  const text = typeof result.content === "string" ? result.content : "";
  const body = resultBody(text);
  if (body && typeof body === "object" && typeof (body as { question_id?: unknown }).question_id === "string") {
    return { kind: "asked" };
  }
  return { kind: "refused", reason: refusalReason(text, "The question could not be asked.") };
}
