import { describe, expect, it } from "vitest";

import type { Message } from "../stores/sessionStore";
import { cardedResultIds } from "./cardedTools";
import { askOutcome } from "./askOutcome";
import { cardedCall } from "./octoCall";

const result = (content: string): Message => ({ role: "user", type: "tool_result", content, tool_use_id: "t1" });

describe("an agent's octox ask (interaction-review.md §2.7)", () => {
  it("is a card, carrying its questions", () => {
    const call: Message = {
      role: "assistant",
      type: "tool_use",
      tool_name: "Bash",
      tool_use_id: "t1",
      octo: { noun: "ask", verb: null, args: { questions: [{ question: "Which deploy?", options: [] }] } },
    };
    expect(cardedCall(call)).toEqual({ kind: "ask_user", questions: ["Which deploy?"] });
    // Its result row is the card's to say.
    expect(cardedResultIds([call, result('{"question_id": "q1"}')]).has("t1")).toBe(true);
  });

  it("asked, refused with octox's reason, or still going out", () => {
    expect(askOutcome(undefined)).toEqual({ kind: "pending" });
    expect(askOutcome(result('{"question_id": "q1", "note": "…"}'))).toEqual({ kind: "asked" });
    expect(
      askOutcome(result('exit 4\n{"error": {"status": 403, "message": "This agent may not ask its person."}}'))
    ).toEqual({ kind: "refused", reason: "This agent may not ask its person." });
  });

  it("a Connector's call keeps its answer in its own row", () => {
    const call: Message = { role: "assistant", type: "tool_use", tool_name: "mcp__lamp_house_61f866__pick", tool_use_id: "t1" };
    expect(cardedResultIds([call, result('[{"type":"text","text":"picked"}]')]).has("t1")).toBe(true);
  });
});
