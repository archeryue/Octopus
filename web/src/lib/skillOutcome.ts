/**
 * What an `octox skills write` or `propose` call did, read from its own
 * tool_result (skills.md §6): still running, refused (and why), a skill kept
 * or changed, or a proposal made. Pure, so it is tested on its own.
 */

import type { Message } from "../stores/sessionStore";
import { refusalReason, resultBody } from "./octoCall";

export type SkillOutcome =
  | { kind: "pending" }
  | { kind: "refused"; reason: string }
  | {
      kind: "written";
      skill: { id: string; name: string };
      change: "new" | "changed" | "unchanged";
      version: number;
      previous: number | null;
    }
  | { kind: "proposed"; proposal: string; name: string; change: "new" | "changed" };

export function skillOutcome(result: Message | undefined): SkillOutcome {
  if (!result) return { kind: "pending" };
  const text = typeof result.content === "string" ? result.content : "";
  const body = resultBody(text) as Record<string, unknown> | null;
  if (body && typeof body === "object") {
    const skill = body.skill as { id?: unknown; name?: unknown } | undefined;
    if (skill && typeof skill.id === "string" && typeof skill.name === "string") {
      const change = body.change === "changed" || body.change === "unchanged" ? body.change : "new";
      return {
        kind: "written",
        skill: { id: skill.id, name: skill.name },
        change,
        version: typeof body.version === "number" ? body.version : 1,
        previous: typeof body.previous === "number" ? body.previous : null,
      };
    }
    if (typeof body.proposal === "string" && typeof body.name === "string") {
      return { kind: "proposed", proposal: body.proposal, name: body.name, change: body.change === "changed" ? "changed" : "new" };
    }
  }
  return { kind: "refused", reason: refusalReason(text, "The skill was not kept.") };
}
