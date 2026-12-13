import { describe, expect, it } from "vitest";

import type { Message } from "../stores/sessionStore";
import { skillOutcome } from "./skillOutcome";

const result = (content: string): Message => ({ role: "user", type: "tool_result", tool_use_id: "t", content });

describe("what an `octox skills` call did", () => {
  it("is pending until its result arrives", () => {
    expect(skillOutcome(undefined)).toEqual({ kind: "pending" });
  });

  it("is the skill kept, or changed, from the JSON octox printed", () => {
    const kept = skillOutcome(
      result('{"skill": {"id": "s1", "name": "octopus-word"}, "change": "new", "version": 1, "previous": null, "note": "x"}')
    );
    expect(kept).toEqual({ kind: "written", skill: { id: "s1", name: "octopus-word" }, change: "new", version: 1, previous: null });
    const changed = skillOutcome(
      result('Command exited 0\n{"skill": {"id": "s1", "name": "w"}, "change": "changed", "version": 3, "previous": 2}')
    );
    expect(changed).toMatchObject({ kind: "written", change: "changed", version: 3, previous: 2 });
  });

  it("is a proposal, or a refusal in octox's words", () => {
    expect(skillOutcome(result('{"proposal": "p1", "name": "house-style", "change": "changed"}'))).toEqual({
      kind: "proposed", proposal: "p1", name: "house-style", change: "changed",
    });
    const refused = skillOutcome(result("error 403: house-style is not yours to change: propose it instead"));
    expect(refused.kind).toBe("refused");
  });
});
