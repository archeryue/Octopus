import { describe, expect, it } from "vitest";

import { lineDiff } from "./lineDiff";

describe("lineDiff", () => {
  it("keeps the lines in common and marks what went and came", () => {
    expect(lineDiff("a\nb\nc", "a\nc\nd")).toEqual([
      { kind: "same", text: "a" },
      { kind: "gone", text: "b" },
      { kind: "same", text: "c" },
      { kind: "added", text: "d" },
    ]);
  });

  it("is all kept for the same text, and all new for an empty one", () => {
    expect(lineDiff("x\ny", "x\ny").every((l) => l.kind === "same")).toBe(true);
    expect(lineDiff("", "one")).toEqual([
      { kind: "gone", text: "" },
      { kind: "added", text: "one" },
    ]);
  });
});
