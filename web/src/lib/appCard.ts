/**
 * App tools and their cards, as the conversation reads them
 * (app-tools-and-cards.md §4–§7). Pure, so each piece is pinned on its own.
 *
 *  - `appToolName` — whether a tool is an app's (`mcp__apps__<app>__<tool>`),
 *    and which.
 *  - `appToolOutcome` — what became of one call, read from its own
 *    tool_result: a card, text alone, or a failure.
 *  - `cardRows` — the height a card reserves, from the shape its first
 *    version fixed, so a later version never moves the transcript.
 */

import type { components } from "../api/contracts";
import type { Message } from "../stores/sessionStore";
import { unwrap } from "./appLink";

export type AppCard = components["schemas"]["AppCard"];
export type AppCardRecord = components["schemas"]["AppCardRecord"];
export type AppCardShape = components["schemas"]["AppCardShape"];

// An app key never contains `__` (the server collapses runs of anything else
// to one `_`), so the first `__` after it ends it; the tool's own name may.
const APP_TOOL = /^mcp__apps__([a-z][a-z0-9]*(?:_[a-z0-9]+)*)__([a-z][a-z0-9_]*)$/;

/** `{app, tool}` for an app tool's full name, null for anything else —
 *  including the namespace's own `list` and `open`. */
export function appToolName(name: string | undefined | null): { app: string; tool: string } | null {
  if (!name) return null;
  const m = APP_TOOL.exec(name);
  return m ? { app: m[1], tool: m[2] } : null;
}

export type AppToolOutcome =
  | { kind: "pending" }
  /** The app drew a card: the transcript shows it in place of the result. */
  | { kind: "card"; text: string; card: AppCardRecord }
  /** It answered with text alone: the result row is the only thing that
   *  shows what happened, so it stays. */
  | { kind: "text"; text: string }
  | { kind: "failed"; reason: string };

function isRecord(v: unknown): v is AppCardRecord {
  if (!v || typeof v !== "object") return false;
  const o = v as Record<string, unknown>;
  return (
    typeof o.id === "string" &&
    typeof o.app === "string" &&
    typeof o.version === "number" &&
    !!o.card &&
    typeof o.card === "object" &&
    !!o.shape &&
    typeof o.shape === "object"
  );
}

export function appToolOutcome(result: Message | undefined): AppToolOutcome {
  if (!result) return { kind: "pending" };
  const text = result.content ?? "";
  const body = unwrap(text);
  if (!result.is_error && body && typeof body === "object" && "text" in body) {
    const o = body as { text: unknown; card?: unknown };
    const said = typeof o.text === "string" ? o.text : "";
    if (isRecord(o.card)) return { kind: "card", text: said, card: o.card };
    return { kind: "text", text: said };
  }
  const said = typeof body === "string" ? body : text;
  const line = said.split("\n").find((l) => l.trim())?.trim() ?? "";
  return { kind: "failed", reason: line.slice(0, 300) || "the app's tool failed" };
}

/** Whether the call's result row is said by its card: when a card was
 *  drawn, or the call failed (the card frame says so). Text alone keeps its
 *  row. */
export function resultShownByCard(result: Message | undefined): boolean {
  const o = appToolOutcome(result);
  return o.kind === "card" || o.kind === "failed";
}

/** The newer of two versions of a card: the store's (kept current by
 *  `app_card_updated`) or the one in the tool_result (version 1, or whatever
 *  the call ended at). */
export function newest(a: AppCardRecord | undefined, b: AppCardRecord | undefined): AppCardRecord | undefined {
  if (!a) return b;
  if (!b) return a;
  return b.version > a.version ? b : a;
}

/** Rows of body a shape reserves, in the units `DataCard` draws: a list's
 *  reserved rows, a summary's fields, a progress card's bar line plus its
 *  fields. A media card is a fixed 16:9 box and reserves none. */
export function cardRows(shape: AppCardShape): number {
  switch (shape.layout) {
    case "list":
      return Math.max(1, shape.rows);
    case "summary":
      return shape.fields;
    case "progress":
      return 1 + shape.fields;
    case "media":
      return 0;
  }
}

/** A progress value as a percentage, clamped; null for an indeterminate bar. */
export function percent(value: number | null | undefined): number | null {
  if (value === null || value === undefined || Number.isNaN(value)) return null;
  return Math.round(Math.min(1, Math.max(0, value)) * 100);
}
