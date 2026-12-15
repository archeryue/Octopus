/**
 * Which tool calls draw a card, and what they asked for (octo-cli.md §8.4).
 *
 * An agent reaches Octopus with `octox` commands in its shell; the server's
 * harness reads each shell call and says, on the message, whether it was one
 * and what it asked: `message.octo = {noun, verb, args}`. Transcripts from
 * before `octox` hold MCP calls instead (`mcp__bg__run`, …), recognised by
 * name. Both come out here as one `CardedCall`, so every card keys on this and
 * nothing else asks which era a call is from.
 *
 * What a card shows is read from the call's own tool_result either way: an
 * `octox` command prints the same JSON object the MCP tool answered with.
 * `resultBody` and `refusalReason` read that output out of a shell tool's
 * result, which may carry an exit-code line or stderr around it.
 */

import type { Message, OctoCall } from "../stores/sessionStore";

// The MCP names of the calls that drew cards before `octox`.
export const BG_RUN_TOOL = "mcp__bg__run";
export const APPS_OPEN_TOOL = "mcp__apps__open";
export const ARTIFACTS_PUBLISH_TOOL = "mcp__artifacts__publish";
export const ASK_AGENT_TOOL = "mcp__ask_agent__ask";

// An app key never contains `__` (the server collapses runs of anything else
// to one `_`), so the first `__` after it ends it; the tool's own name may.
const APP_TOOL = /^mcp__apps__([a-z][a-z0-9]*(?:_[a-z0-9]+)*)__([a-z][a-z0-9_]*)$/;

export type CardedCall =
  | { kind: "bg_run"; command: string }
  | { kind: "apps_open" }
  | { kind: "artifacts_publish" }
  | { kind: "app_tool"; app: string; tool: string }
  | { kind: "delegate"; agent: string; request: string; files?: string[] }
  | { kind: "skills_write" }
  | { kind: "skills_propose" }
  | { kind: "agents_create" }
  | { kind: "apps_create" }
  | { kind: "ask_user"; questions: string[] }
  | { kind: "notify"; title: string };

const str = (v: unknown): string => (typeof v === "string" ? v : "");

/** How `octox bg run a b c` records its command: one argument as given, more
 *  joined the way Python's `shlex.join` does (server/octo/cli.py). */
function shellJoin(words: string[]): string {
  if (words.length === 1) return words[0];
  return words
    .map((w) => (w === "" ? "''" : /^[\w@%+=:,./-]+$/.test(w) ? w : `'${w.replace(/'/g, `'"'"'`)}'`))
    .join(" ");
}

function fromOcto(call: OctoCall): CardedCall | null {
  const a = call.args ?? {};
  switch (`${call.noun} ${call.verb ?? ""}`) {
    case "bg run": {
      const words = Array.isArray(a.command) ? a.command.filter((w): w is string => typeof w === "string") : [];
      return { kind: "bg_run", command: shellJoin(words) };
    }
    case "apps open":
      return { kind: "apps_open" };
    case "artifacts publish":
      return { kind: "artifacts_publish" };
    case "skills write":
      return { kind: "skills_write" };
    case "skills propose":
      return { kind: "skills_propose" };
    case "agents create":
      return { kind: "agents_create" };
    case "apps create":
      return { kind: "apps_create" };
    case "ask ": {
      const qs = Array.isArray(a.questions) ? a.questions : [];
      return {
        kind: "ask_user",
        questions: qs.map((q) => (q && typeof q === "object" ? str((q as { question?: unknown }).question) : "")),
      };
    }
    case "notify ":
      return { kind: "notify", title: str(a.title) };
    case "apps call":
      return str(a.app) && str(a.tool) ? { kind: "app_tool", app: str(a.app), tool: str(a.tool) } : null;
    case "agents ask": {
      const files = Array.isArray(a.file) ? a.file.filter((f): f is string => typeof f === "string") : undefined;
      return { kind: "delegate", agent: str(a.agent), request: str(a.request), files };
    }
    default:
      return null;
  }
}

function fromMcp(name: string, input: Record<string, unknown> | undefined): CardedCall | null {
  if (name === BG_RUN_TOOL) return { kind: "bg_run", command: str(input?.command) };
  if (name === APPS_OPEN_TOOL) return { kind: "apps_open" };
  if (name === ARTIFACTS_PUBLISH_TOOL) return { kind: "artifacts_publish" };
  if (name === ASK_AGENT_TOOL) {
    const files = Array.isArray(input?.files)
      ? (input.files as unknown[]).filter((f): f is string => typeof f === "string")
      : undefined;
    return { kind: "delegate", agent: str(input?.name), request: str(input?.request), files };
  }
  const m = APP_TOOL.exec(name);
  return m ? { kind: "app_tool", app: m[1], tool: m[2] } : null;
}

/** The card a tool-use message draws, or null for one that draws none. */
export function cardedCall(m: Message): CardedCall | null {
  if (m.type !== "tool_use") return null;
  if (m.octo) return fromOcto(m.octo);
  return m.tool_name ? fromMcp(m.tool_name, m.tool_input) : null;
}

/** The tool's text, out of whichever envelope a CLI stored it in — a
 * structured result (`{"result": "…"}`), or the MCP content list a tool
 * that answers with plain content leaves (`[{"type": "text", "text": "…"}]`,
 * what Claude Code records for an app's tool) — or the tool's own JSON
 * object when it is not wrapped. */
export function unwrap(text: string): unknown {
  let body: unknown = text.trim();
  for (let i = 0; i < 3 && typeof body === "string"; i++) {
    try {
      body = JSON.parse(body);
    } catch {
      return body;
    }
    if (body && typeof body === "object" && "result" in body && typeof (body as { result: unknown }).result === "string") {
      body = (body as { result: string }).result;
    } else if (isTextBlocks(body)) {
      body = body.map((b) => b.text).join("");
    }
  }
  return body;
}

function isTextBlocks(v: unknown): v is { type: "text"; text: string }[] {
  return (
    Array.isArray(v) &&
    v.length > 0 &&
    v.every((b) => b && typeof b === "object" && (b as { type?: unknown }).type === "text" && typeof (b as { text?: unknown }).text === "string")
  );
}

function lastJsonObject(text: string): Record<string, unknown> | null {
  const lines = text.split("\n");
  for (let i = lines.length - 1; i >= 0; i--) {
    const line = lines[i].trim();
    if (!line.startsWith("{")) continue;
    try {
      const v: unknown = JSON.parse(line);
      if (v && typeof v === "object" && !Array.isArray(v)) return v as Record<string, unknown>;
    } catch {
      // Not this line.
    }
  }
  return null;
}

/** What a call answered: the MCP tool's JSON, or the object an `octox`
 *  command printed — a line of its own, which a shell tool's result may
 *  surround with an exit-code line or stderr. A string when it is neither. */
export function resultBody(text: string): unknown {
  const body = unwrap(text);
  if (typeof body !== "string") return body;
  return lastJsonObject(body) ?? body;
}

/** One line saying why a call came to nothing: `octox`'s own error message
 *  (`{"error": {"status", "message"}}` on stderr) when it printed one, else
 *  the first line of the answer. */
export function refusalReason(text: string, fallback: string, max = 200): string {
  const body = resultBody(text);
  if (body && typeof body === "object" && "error" in body) {
    const e = (body as { error: unknown }).error;
    if (e && typeof e === "object" && typeof (e as { message?: unknown }).message === "string") {
      return ((e as { message: string }).message.trim() || fallback).slice(0, max);
    }
  }
  const said = typeof body === "string" ? body : unwrap(text);
  const line = (typeof said === "string" ? said : text).split("\n").find((l) => l.trim())?.trim() ?? "";
  return line.slice(0, max) || fallback;
}

/** The delegation a call started, from its result: the JSON `octox agents
 *  ask` printed (`{"delegation_id": …}`), or the text the MCP tool of older
 *  transcripts answered ("Started delegation `<id>`"). */
export function delegationIdFrom(text: string): string | null {
  const body = resultBody(text);
  if (body && typeof body === "object") {
    const id = (body as { delegation_id?: unknown }).delegation_id;
    if (typeof id === "string" && id) return id;
  }
  const m = text.match(/Started delegation `([A-Za-z0-9]+)`/);
  return m ? m[1] : null;
}
