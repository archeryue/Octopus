import { describe, expect, it } from "vitest";

import type { PluginViewInfo } from "../api/views";
import type { Message } from "../stores/sessionStore";
import { viewsByCall } from "./pluginViews";

const view = (id: string, args: Record<string, unknown>, at: string, toolUseId: string | null = null): PluginViewInfo => ({
  id,
  installation_id: "i1",
  connector: "Lamp House",
  tool: "pick",
  tool_name: "mcp__lamp_i1__pick",
  arguments: args,
  tool_use_id: toolUseId,
  height: null,
  created_at: at,
});

const call = (id: string, input: Record<string, unknown>, name = "mcp__lamp_i1__pick"): Message => ({
  role: "assistant",
  type: "tool_use",
  tool_use_id: id,
  tool_name: name,
  tool_input: input,
});

describe("which call a page belongs to", () => {
  it("takes the id the CLI named", () => {
    const v = view("v1", { a: 1 }, "1", "toolu_9");
    expect(viewsByCall([call("toolu_1", { a: 1 }), call("toolu_9", { a: 1 })], [v]).get("toolu_9")).toBe(v);
  });

  it("matches the rest in order, the same tool with the same arguments", () => {
    const a = view("a", { text: "same" }, "1");
    const b = view("b", { text: "same" }, "2");
    const c = view("c", { text: "other" }, "3");
    const placed = viewsByCall(
      [call("t1", { text: "same" }), call("x", { text: "same" }, "Bash"), call("t2", { text: "same" }), call("t3", { text: "other" })],
      [c, b, a]
    );
    expect([placed.get("t1")?.id, placed.get("t2")?.id, placed.get("t3")?.id, placed.get("x")]).toEqual(["a", "b", "c", undefined]);
  });

  it("does not care how the arguments' keys are ordered", () => {
    const v = view("v", { b: 2, a: { y: 1, x: 2 } }, "1");
    expect(viewsByCall([call("t", { a: { x: 2, y: 1 }, b: 2 })], [v]).get("t")).toBe(v);
  });

  it("leaves a call with no page alone, and a page with no call unplaced", () => {
    const placed = viewsByCall([call("t", { a: 1 })], [view("v", { a: 2 }, "1")]);
    expect(placed.size).toBe(0);
  });
});
