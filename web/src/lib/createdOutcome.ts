/**
 * What an `octox agents create` or `octox apps create` call made, read from
 * its own tool_result (octo-cli.md §8.10): still running, refused (and why),
 * or the Agent or application it made. Pure, so it is tested on its own.
 */

import type { Message } from "../stores/sessionStore";
import { refusalReason, resultBody } from "./octoCall";

export type CreatedOutcome =
  | { kind: "pending" }
  | { kind: "refused"; reason: string }
  | { kind: "agent"; id: string; name: string; avatar: string | null; description: string }
  | {
      kind: "app";
      id: string;
      name: string;
      icon: string | null;
      description: string;
      status: "building" | "ready" | "failed";
      backend: boolean;
    };

const text = (v: unknown): string => (typeof v === "string" ? v : "");

export function createdOutcome(what: "agent" | "app", result: Message | undefined): CreatedOutcome {
  if (!result) return { kind: "pending" };
  const content = typeof result.content === "string" ? result.content : "";
  const body = resultBody(content) as Record<string, unknown> | null;
  if (body && typeof body === "object") {
    if (what === "agent") {
      const a = body.agent as Record<string, unknown> | undefined;
      if (a && typeof a.id === "string" && typeof a.name === "string") {
        return { kind: "agent", id: a.id, name: a.name, avatar: text(a.avatar) || null, description: text(a.description) };
      }
    } else {
      const a = body.application as Record<string, unknown> | undefined;
      if (a && typeof a.id === "string" && typeof a.name === "string") {
        const status = a.status === "ready" || a.status === "failed" ? a.status : "building";
        return {
          kind: "app",
          id: a.id,
          name: a.name,
          icon: text(a.icon) || null,
          description: text(a.description),
          status,
          backend: body.backend === true,
        };
      }
    }
  }
  return {
    kind: "refused",
    reason: refusalReason(content, what === "agent" ? "No Agent was made." : "No application was made."),
  };
}
