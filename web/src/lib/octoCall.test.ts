import { describe, expect, it } from "vitest";

import type { Message } from "../stores/sessionStore";
import { cardedCall, delegationIdFrom, refusalReason, resultBody } from "./octoCall";

const octo = (noun: string, verb: string | null, args: Record<string, unknown> = {}): Message => ({
  role: "assistant",
  type: "tool_use",
  tool_name: "Bash",
  tool_use_id: "t1",
  tool_input: { command: "octox …" },
  octo: { noun, verb, args },
});
const mcp = (name: string, input: Record<string, unknown> = {}): Message => ({
  role: "assistant",
  type: "tool_use",
  tool_name: name,
  tool_use_id: "t1",
  tool_input: input,
});

describe("cardedCall", () => {
  it("reads an octox call by its noun and verb", () => {
    expect(cardedCall(octo("bg", "run", { command: ["pytest -q"] }))).toEqual({ kind: "bg_run", command: "pytest -q" });
    // Several words are joined as `octox bg run` records them (shlex.join).
    expect(cardedCall(octo("bg", "run", { command: ["echo", "a b", "it's"] }))).toEqual({
      kind: "bg_run",
      command: `echo 'a b' 'it'"'"'s'`,
    });
    expect(cardedCall(octo("apps", "open", { app: "sapphire" }))).toEqual({ kind: "apps_open" });
    expect(cardedCall(octo("artifacts", "publish", { path: "r.md" }))).toEqual({ kind: "artifacts_publish" });
    expect(cardedCall(octo("apps", "call", { app: "sapphire", tool: "search_notes" }))).toEqual({
      kind: "app_tool",
      app: "sapphire",
      tool: "search_notes",
    });
    expect(cardedCall(octo("agents", "ask", { agent: "Vera", request: "look", file: ["a.py"] }))).toEqual({
      kind: "delegate",
      agent: "Vera",
      request: "look",
      files: ["a.py"],
    });
  });

  it("draws nothing for the octox calls that have no card", () => {
    for (const [noun, verb] of [["bg", "list"], ["apps", "list"], ["ledger", "list"]] as const) {
      expect(cardedCall(octo(noun, verb))).toBeNull();
    }
  });

  it("an octox ask is a card, even with no questions read (interaction-review.md §2.7)", () => {
    expect(cardedCall(octo("ask", null))).toEqual({ kind: "ask_user", questions: [] });
  });

  it("still reads an older transcript's MCP calls by name", () => {
    expect(cardedCall(mcp("mcp__bg__run", { command: "ls" }))).toEqual({ kind: "bg_run", command: "ls" });
    expect(cardedCall(mcp("mcp__apps__open"))).toEqual({ kind: "apps_open" });
    expect(cardedCall(mcp("mcp__artifacts__publish"))).toEqual({ kind: "artifacts_publish" });
    expect(cardedCall(mcp("mcp__ask_agent__ask", { name: "Vera", request: "r" }))).toEqual({
      kind: "delegate",
      agent: "Vera",
      request: "r",
      files: undefined,
    });
    expect(cardedCall(mcp("mcp__apps__sapphire__search_notes"))).toEqual({
      kind: "app_tool",
      app: "sapphire",
      tool: "search_notes",
    });
    // A tool's own name may hold `__`; an app key never does.
    expect(cardedCall(mcp("mcp__apps__notes__a__b"))).toEqual({ kind: "app_tool", app: "notes", tool: "a__b" });
    for (const name of ["mcp__apps__list", "Read", "Bash"]) expect(cardedCall(mcp(name))).toBeNull();
  });

  it("is null for anything but a tool call", () => {
    expect(cardedCall({ role: "tool", type: "tool_result", tool_use_id: "t1", content: "{}" })).toBeNull();
  });
});

describe("reading what an octox command printed", () => {
  it("finds the object on its own line among a shell result's other lines", () => {
    expect(resultBody('{"id": "abc"}')).toEqual({ id: "abc" });
    expect(resultBody('warning: slow disk\n{"id": "abc"}\n')).toEqual({ id: "abc" });
    expect(resultBody("plain words")).toBe("plain words");
  });

  it("says octox's own error message when it refused", () => {
    const failed = 'Exit code 3\n{"error": {"status": 404, "message": "No app \'nope\'"}}';
    expect(refusalReason(failed, "fallback")).toBe("No app 'nope'");
    expect(refusalReason("Error: couldn't open it", "fallback")).toBe("Error: couldn't open it");
    expect(refusalReason("", "fallback")).toBe("fallback");
  });

  it("finds a delegation's id in octox's JSON and in the MCP tool's text", () => {
    expect(delegationIdFrom('{"delegation_id": "d123", "note": "…"}')).toBe("d123");
    expect(delegationIdFrom("Started delegation `d456` to Vera")).toBe("d456");
    expect(delegationIdFrom("Error: no agent named Zed")).toBeNull();
  });
});
