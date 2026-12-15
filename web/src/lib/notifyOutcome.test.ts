import { describe, expect, it } from "vitest";

import type { Message } from "../stores/sessionStore";
import { cardedResultIds } from "./cardedTools";
import { notifyOutcome } from "./notifyOutcome";
import { cardedCall } from "./octoCall";

const result = (content: string): Message => ({ role: "user", type: "tool_result", content, tool_use_id: "t1" });

describe("an agent's octox notify (agent-notify.md §5)", () => {
  const call: Message = {
    role: "assistant",
    type: "tool_use",
    tool_name: "Bash",
    tool_use_id: "t1",
    octo: { noun: "notify", verb: null, args: { title: "Pick-up day: bring the scope" } },
  };

  it("is a card carrying what it said, and its result row is the card's", () => {
    expect(cardedCall(call)).toEqual({ kind: "notify", title: "Pick-up day: bring the scope" });
    expect(cardedResultIds([call, result('{"sent": true, "devices": 2, "note": "…"}')]).has("t1")).toBe(true);
  });

  it("sent to how many devices, held back with why, refused, or still going out", () => {
    expect(notifyOutcome(undefined)).toEqual({ kind: "pending" });
    expect(notifyOutcome(result('{"sent": true, "devices": 2, "session_id": "s", "note": "Sent"}'))).toEqual({
      kind: "sent",
      devices: 2,
    });
    expect(notifyOutcome(result('{"sent": true, "devices": 0, "session_id": "s", "note": "Recorded"}'))).toEqual({
      kind: "sent",
      devices: 0,
    });
    expect(
      notifyOutcome(result('{"sent": false, "session_id": "s", "note": "Not sent: notifications are off."}'))
    ).toEqual({ kind: "held", reason: "Not sent: notifications are off." });
    expect(
      notifyOutcome(result('exit 4\n{"error": {"status": 403, "message": "This caller does not have the scope"}}'))
    ).toEqual({ kind: "refused", reason: "This caller does not have the scope" });
  });
});
