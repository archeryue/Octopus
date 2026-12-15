import type { Message } from "../stores/sessionStore";
import { shownMessages } from "./cardedTools";
import { connectorTool } from "./connectorTool";
import { cardedCall } from "./octoCall";

/**
 * The routine steps of a turn, folded (interaction-review.md §2.16).
 *
 * Most of a transcript is an Agent's own working: a shell command and its
 * output, a file read, an edit. A person reading the conversation wants what
 * the Agent said and what it did that reaches beyond its own desk — almost
 * never the working itself (Archer, 2026-12-14). So a run of such steps is
 * one row, "Ran 3 commands, edited 2 files", opened with a click; everything
 * else stays as it is:
 *
 *   - what anyone says: the Agent's prose, the person's messages, questions
 *     and answers, notices, errors, the end of a turn;
 *   - a call that draws something: an `octox` call with a card (a background
 *     task, asking another Agent, asking the person, an artifact, an app, a
 *     skill, an Agent made…), a Connector's or any MCP tool (a third party),
 *     a native sub-agent, a call that brought an interactive page.
 *
 * A routine call's result folds with it. Nothing is removed: the folded rows
 * are the same rows, drawn the same way once opened.
 */

export interface StepsItem {
  kind: "steps";
  /** The calls and results folded here, in order. */
  messages: readonly Message[];
}

export type ChatItem = Message | StepsItem;

export function isSteps(item: ChatItem): item is StepsItem {
  return (item as StepsItem).kind === "steps";
}

/** Calls that are not routine for reasons only the live page knows: a
 *  sub-agent run, a page drawn under the call. */
export type Notable = (toolUseId: string) => boolean;

const SUBAGENT_TOOLS = new Set(["Task", "Agent"]);

/** Whether a tool call is the Agent's own working rather than something the
 *  person should see as it is. */
export function isRoutineCall(m: Message, notable: Notable = () => false): boolean {
  if (m.type !== "tool_use") return false;
  const name = m.tool_name ?? "";
  if (name.startsWith("mcp__") || connectorTool(name)) return false;
  if (SUBAGENT_TOOLS.has(name) || name.startsWith("subagent:")) return false;
  if (cardedCall(m)) return false;
  if (m.tool_use_id && notable(m.tool_use_id)) return false;
  return true;
}

/** `shown` with each run of routine calls and their results made one
 *  `StepsItem`. Returns `shown` itself when nothing folds, so a memo on it
 *  does not churn. A result folds only with its own call's run; a result
 *  whose call is elsewhere (on a page not loaded yet) stays a row. */
export function foldSteps(shown: readonly Message[], notable: Notable = () => false): readonly ChatItem[] {
  const routine = new Set<string>();
  for (const m of shown) {
    if (m.tool_use_id && isRoutineCall(m, notable)) routine.add(m.tool_use_id);
  }
  if (routine.size === 0) return shown;
  const out: ChatItem[] = [];
  let run: Message[] | null = null;
  const close = () => {
    if (run) out.push({ kind: "steps", messages: run });
    run = null;
  };
  for (const m of shown) {
    const folds =
      (m.type === "tool_use" || m.type === "tool_result") && !!m.tool_use_id && routine.has(m.tool_use_id);
    if (folds) {
      if (m.type === "tool_result" && run === null) {
        // Its call is not in this run (something notable came between them):
        // the result stays where it is, as a row.
        out.push(m);
        continue;
      }
      (run ??= []).push(m);
    } else {
      close();
      out.push(m);
    }
  }
  close();
  return out;
}

/** What the conversation lists: the rows a card does not already say
 *  (`shownMessages`), with routine steps folded. */
export function chatItems(messages: readonly Message[], notable: Notable = () => false): readonly ChatItem[] {
  return foldSteps(shownMessages(messages), notable);
}

/** The sub-agent runs a session has, as `Notable`: a native sub-agent's call
 *  is never folded, whatever its CLI names it. */
export function subagentCalls(runs: Record<string, unknown> | undefined): Notable {
  return (id) => !!runs && id in runs;
}

/** What identifies an item across a page of older messages landing above
 *  it: a message is itself; a run of steps is its last message, which an
 *  older page can only extend upwards. */
export function itemKey(item: ChatItem): Message {
  return isSteps(item) ? item.messages[item.messages.length - 1] : item;
}

/** The tool_use ids in a run, which is what its open-or-folded state is kept
 *  by: a run that grows (a turn still working, an older page landing) is still
 *  the run that was opened. */
export function stepIds(item: StepsItem): string[] {
  const ids: string[] = [];
  for (const m of item.messages) {
    if (m.type === "tool_use" && m.tool_use_id) ids.push(m.tool_use_id);
  }
  return ids;
}

const VERBS: Record<string, [string, string]> = {
  Bash: ["Ran", "command"],
  Read: ["Read", "file"],
  Edit: ["Edited", "file"],
  MultiEdit: ["Edited", "file"],
  Write: ["Wrote", "file"],
  NotebookEdit: ["Edited", "notebook"],
  Grep: ["Searched", "time"],
  Glob: ["Searched", "time"],
  WebFetch: ["Fetched", "page"],
  WebSearch: ["Searched the web", "time"],
  TodoWrite: ["Updated the plan", "time"],
};

/** One line for a folded run: "Ran 3 commands, edited 2 files, read a file". */
export function summarizeSteps(item: StepsItem): string {
  const counts = new Map<string, number>();
  const order: string[] = [];
  for (const m of item.messages) {
    if (m.type !== "tool_use") continue;
    const name = m.tool_name || "tool";
    if (!counts.has(name)) order.push(name);
    counts.set(name, (counts.get(name) ?? 0) + 1);
  }
  // Edit, MultiEdit and Write are all "files changed" to a reader; merge them
  // under the first of them seen, so the line does not say "edited a file,
  // edited a file".
  const parts: string[] = [];
  const said = new Map<string, number>();
  for (const name of order) {
    const n = counts.get(name) ?? 0;
    const verb = VERBS[name];
    if (!verb) {
      parts.push(n === 1 ? `used ${name}` : `used ${name} ${n} times`);
      continue;
    }
    const [doing, noun] = verb;
    const phrase = `${doing}|${noun}`;
    if (said.has(phrase)) {
      said.set(phrase, (said.get(phrase) ?? 0) + n);
      continue;
    }
    said.set(phrase, n);
    parts.push(phrase);
  }
  const words = parts.map((p) => {
    if (!p.includes("|")) return p;
    const [doing, noun] = p.split("|");
    const n = said.get(p) ?? 1;
    if (noun === "time") return n === 1 ? doing.toLowerCase() : `${doing.toLowerCase()} ${n} times`;
    return `${doing.toLowerCase()} ${n === 1 ? `a ${noun}` : `${n} ${noun}s`}`;
  });
  const line = words.join(", ");
  return line.charAt(0).toUpperCase() + line.slice(1);
}

/** How many of a run's results came back as errors. */
export function failedSteps(item: StepsItem): number {
  return item.messages.filter((m) => m.type === "tool_result" && m.is_error).length;
}

/** What the newest step in a run is doing, for a run still going: its
 *  command or its file. */
export function latestStep(item: StepsItem): string | null {
  for (let i = item.messages.length - 1; i >= 0; i--) {
    const m = item.messages[i];
    if (m.type !== "tool_use") continue;
    const input = m.tool_input as Record<string, unknown> | undefined;
    if (input && typeof input.command === "string") return input.command;
    if (input && typeof input.file_path === "string") return input.file_path;
    return m.tool_name ?? null;
  }
  return null;
}
