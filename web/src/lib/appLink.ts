/**
 * Links into Applications, as the conversation and the side panel see them
 * (apps-in-the-conversation.md §4, §5).
 *
 * Two pure pieces, kept apart from any component so they can be pinned on
 * their own:
 *
 *  - `appLinkOutcome` — what became of one `mcp__apps__open` call, read from
 *    its own tool_result (the pattern `bgRunOutcome.ts` set). The card draws
 *    the link Octopus validated and answered with, never the model's input.
 *  - `readAppMessage` — the app ↔ Octopus message protocol (§4.3). Only these
 *    shapes are accepted; anything else an app posts is ignored.
 */

import type { AppLink } from "../api";
import type { Message } from "../stores/sessionStore";

export type { AppLink };

export const APPS_OPEN_TOOL = "mcp__apps__open";

export type AppLinkOutcome =
  | { kind: "pending" }
  | { kind: "opened"; link: AppLink }
  | { kind: "refused"; reason: string };

/** The tool's text, out of the JSON envelope a CLI may wrap it in
 * (`{"result": "…"}`) — or the tool's own JSON object when it is not
 * wrapped. */
function unwrap(text: string): unknown {
  let body: unknown = text.trim();
  for (let i = 0; i < 2 && typeof body === "string"; i++) {
    try {
      body = JSON.parse(body);
    } catch {
      return body;
    }
    if (body && typeof body === "object" && "result" in body && typeof (body as { result: unknown }).result === "string") {
      body = (body as { result: string }).result;
    }
  }
  return body;
}

function isLink(v: unknown): v is AppLink {
  if (!v || typeof v !== "object") return false;
  const o = v as Record<string, unknown>;
  return (
    typeof o.app === "string" &&
    o.app.length > 0 &&
    typeof o.title === "string" &&
    (o.target === undefined || typeof o.target === "string") &&
    (o.subtitle === undefined || o.subtitle === null || typeof o.subtitle === "string")
  );
}

export function appLinkOutcome(result: Message | undefined): AppLinkOutcome {
  if (!result) return { kind: "pending" };
  const text = result.content ?? "";
  const body = unwrap(text);
  if (!result.is_error && body && typeof body === "object" && "link" in body) {
    const link = (body as { link: unknown }).link;
    if (isLink(link)) return { kind: "opened", link: { ...link, target: link.target ?? "" } };
  }
  const said = typeof body === "string" ? body : text;
  const line = said.split("\n").find((l) => l.trim())?.trim() ?? "";
  return { kind: "refused", reason: line.slice(0, 200) || "the app could not be linked" };
}

// ------------------------------------------------------------ the protocol

export const MSG = {
  navigate: "octopus:v1:navigate",
  location: "octopus:v1:location",
  open: "octopus:v1:open",
} as const;

export type AppMessage =
  | { type: typeof MSG.location; target: string; title: string | null }
  | { type: typeof MSG.open; app: string | null; target: string; mode: "panel" | "full" };

const MAX_FIELD = 2048;

function str(v: unknown): string | null {
  return typeof v === "string" && v.length <= MAX_FIELD ? v : null;
}

/** One message an app posted to Octopus, if it is one of the protocol's;
 * null for anything else. The caller has already checked it came from the
 * frame it mounted, on this origin. */
export function readAppMessage(data: unknown): AppMessage | null {
  if (!data || typeof data !== "object") return null;
  const o = data as Record<string, unknown>;
  if (o.type === MSG.location) {
    const target = str(o.target);
    if (target === null) return null;
    return { type: MSG.location, target, title: str(o.title) };
  }
  if (o.type === MSG.open) {
    const target = str(o.target ?? "");
    if (target === null) return null;
    const app = o.app === undefined || o.app === null ? null : str(o.app);
    if (o.app !== undefined && o.app !== null && app === null) return null;
    return { type: MSG.open, app, target, mode: o.mode === "full" ? "full" : "panel" };
  }
  return null;
}

/** Identity of a link: the same app at the same page. */
export function linkKey(link: Pick<AppLink, "app" | "target">): string {
  return `${link.app}::${link.target ?? ""}`;
}
