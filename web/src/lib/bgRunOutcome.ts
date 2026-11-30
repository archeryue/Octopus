/**
 * What became of one `mcp__bg__run` call, read from its own tool_result.
 *
 * The tool_use cannot carry the task id — the server mints it — but the
 * result does: the bg tool answers "Started bg task `<id>` …" when the task
 * exists, and anything else when it does not. A call the model got wrong
 * (missing arguments, rejected by the tool's schema) comes back as an
 * `is_error` result; one the tool itself refused comes back as text starting
 * "Error". Either way no task will ever register, and the chip has to say so
 * instead of waiting for one.
 */

import type { Message } from "../stores/sessionStore";

export type BgRunOutcome =
  | { kind: "pending" }
  | { kind: "started"; taskId: string }
  | { kind: "not_started"; reason: string };

const STARTED = /Started bg task `([^`]+)`/;

export function bgRunOutcome(result: Message | undefined): BgRunOutcome {
  if (!result) return { kind: "pending" };
  const text = result.content ?? "";
  const started = STARTED.exec(text);
  if (started && !result.is_error) return { kind: "started", taskId: started[1] };
  return { kind: "not_started", reason: reasonFrom(text) };
}

/** The first line that says something, without the JSON envelope a CLI may
 * wrap a tool's text in (`{"result":"Error: …"}`). */
function reasonFrom(text: string): string {
  let body = text.trim();
  try {
    const parsed: unknown = JSON.parse(body);
    if (parsed && typeof parsed === "object" && "result" in parsed) {
      const inner = (parsed as { result: unknown }).result;
      if (typeof inner === "string") body = inner.trim();
    }
  } catch {
    // Plain text — the usual shape.
  }
  const line = body.split("\n").find((l) => l.trim()) ?? "";
  return line.trim().slice(0, 200) || "the tool call did not start a task";
}
