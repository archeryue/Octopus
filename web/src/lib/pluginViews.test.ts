import { describe, expect, it } from "vitest";

import type { PluginViewInfo } from "../api/views";
import type { Message } from "../stores/sessionStore";
import { viewsByCall } from "./pluginViews";

const view = (id: string, args: Record<string, unknown>, at: string, toolUseId: string | null = null): PluginViewInfo => ({
  id,
  source: "connector:i1",
  from: "Lamp House",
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

  it("puts an Application's page under the call whose answer names it", () => {
    // `octox apps call` is a shell command: its tool is the CLI's shell, and
    // only its answer says which page it came with.
    const v = { ...view("0123456789abcdef", { n: 1 }, "1"), tool_name: "apps:notes:pick", source: "application:a1" };
    const shell = (id: string): Message => call(id, { command: "octox apps call notes pick" }, "Bash");
    const result = (id: string, content: string): Message => ({ role: "user", type: "tool_result", tool_use_id: id, content });
    const placed = viewsByCall(
      [
        shell("s1"),
        result("s1", '{"text": "other call", "card": null, "view": null}'),
        shell("s2"),
        result("s2", '{"text": "picked", "card": null, "view": "0123456789abcdef"}'),
      ],
      [v]
    );
    expect(placed.get("s2")).toBe(v);
    expect(placed.has("s1")).toBe(false);
  });

  it("leaves a call with no page alone, and a page with no call unplaced", () => {
    const placed = viewsByCall([call("t", { a: 1 })], [view("v", { a: 2 }, "1")]);
    expect(placed.size).toBe(0);
  });
});
