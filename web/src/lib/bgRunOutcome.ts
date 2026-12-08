/**
 * What became of one background-task call, read from its own tool_result:
 * `octox bg run`, or an older transcript's `mcp__bg__run`.
 *
 * The tool_use cannot carry the task id — the server mints it — but the
 * result does: `octox bg run` prints the task as JSON (`{"id": …}`), and the
 * MCP tool answered "Started bg task `<id>` …". Anything else means no task
 * exists: a call the model got wrong comes back as an `is_error` result, one
 * Octopus refused prints its error. Either way no task will ever register,
 * and the chip has to say so instead of waiting for one.
 */

import type { Message } from "../stores/sessionStore";
import { refusalReason, resultBody } from "./octoCall";

export type BgRunOutcome =
  | { kind: "pending" }
  | { kind: "started"; taskId: string }
  | { kind: "not_started"; reason: string };

const STARTED = /Started bg task `([^`]+)`/;

export function bgRunOutcome(result: Message | undefined): BgRunOutcome {
  if (!result) return { kind: "pending" };
  const text = result.content ?? "";
  if (!result.is_error) {
    const started = STARTED.exec(text);
    if (started) return { kind: "started", taskId: started[1] };
    const body = resultBody(text);
    if (body && typeof body === "object" && typeof (body as { id?: unknown }).id === "string") {
      return { kind: "started", taskId: (body as { id: string }).id };
    }
  }
  return { kind: "not_started", reason: refusalReason(text, "the tool call did not start a task") };
}
