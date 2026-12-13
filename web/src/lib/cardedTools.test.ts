import { describe, expect, it } from "vitest";

import type { Message } from "../stores/sessionStore";
import { cardedResultIds, prependShift, shownMessages } from "./cardedTools";
import { APPS_OPEN_TOOL, ARTIFACTS_PUBLISH_TOOL, BG_RUN_TOOL } from "./octoCall";

const call = (id: string, tool: string): Message => ({
  role: "assistant",
  type: "tool_use",
  tool_name: tool,
  tool_use_id: id,
  tool_input: {},
});
const result = (id: string, content = "{}"): Message => ({
  role: "user",
  type: "tool_result",
  tool_use_id: id,
  content,
});
const text = (content: string): Message => ({ role: "assistant", type: "text", content });

describe("cardedResultIds", () => {
  it("names the calls whose card says their whole result", () => {
    const ids = cardedResultIds([
      call("bg", BG_RUN_TOOL),
      call("open", APPS_OPEN_TOOL),
      call("pub", ARTIFACTS_PUBLISH_TOOL),
      call("ask", "mcp__ask_agent__ask"),
      call("read", "Read"),
    ]);
    expect([...ids].sort()).toEqual(["bg", "open", "pub"]);
  });
});

describe("octox calls (octo-cli.md §8.4)", () => {
  const octo = (id: string, noun: string, verb: string | null, args: Record<string, unknown> = {}): Message => ({
    role: "assistant",
    type: "tool_use",
    tool_name: "Bash",
    tool_use_id: id,
    tool_input: { command: `octox ${noun} ${verb ?? ""}` },
    octo: { noun, verb, args },
  });

  it("cards the same calls by what the shell command asked for", () => {
    const ids = cardedResultIds([
      octo("bg", "bg", "run", { command: ["pytest -q"] }),
      octo("open", "apps", "open", { app: "sapphire" }),
      octo("pub", "artifacts", "publish", { path: "r.md" }),
      octo("ask", "agents", "ask", { agent: "Vera", request: "look" }),
      octo("list", "bg", "list"),
      octo("mkagent", "agents", "create", { name: "Calendar" }),
      octo("mkapp", "apps", "create", { name: "Shape" }),
      { role: "assistant", type: "tool_use", tool_name: "Bash", tool_use_id: "sh", tool_input: { command: "ls" } },
    ]);
    expect([...ids].sort()).toEqual(["bg", "mkagent", "mkapp", "open", "pub"]);
  });

  it("leaves an app tool's result to its card the same way", () => {
    const card = { id: "c_1", app: "a1", version: 1, card: { layout: "list", title: "x" }, shape: { layout: "list", rows: 1, fields: 0, actions: false } };
    const msgs = [
      octo("drew", "apps", "call", { app: "sapphire", tool: "search_notes" }),
      result("drew", JSON.stringify({ text: "3 notes", card })),
      octo("said", "apps", "call", { app: "sapphire", tool: "search_notes" }),
      result("said", JSON.stringify({ text: "nothing found", card: null })),
    ];
    expect([...cardedResultIds(msgs)]).toEqual(["drew"]);
  });

  it("does not show the turn that hands an answer already on screen to the agent", () => {
    const answered: Message = { role: "assistant", type: "question_answer", content: "Postgres" };
    const handoff: Message = { role: "user", type: "text", content: "[user-answer question=q1]\nPostgres" };
    const typed: Message = { role: "user", type: "text", content: "Postgres, as I said" };
    expect(shownMessages([answered, handoff, typed])).toEqual([answered, typed]);
  });
});

describe("app tools (app-tools-and-cards.md §6)", () => {
  const TOOL = "mcp__apps__sapphire__search_notes";
  const card = { id: "c_1", app: "a1", version: 1, card: { layout: "list", title: "x" }, shape: { layout: "list", rows: 1, fields: 0, actions: false } };

  it("leaves the result to the card only when there is one, or the call failed", () => {
    const msgs = [
      call("drew", TOOL),
      result("drew", JSON.stringify({ text: "3 notes", card })),
      call("said", TOOL),
      result("said", JSON.stringify({ text: "nothing found", card: null })),
      call("failed", TOOL),
      result("failed", "Error (502) trying to run sapphire__search_notes: down"),
      call("running", TOOL),
      call("own", "mcp__apps__list"),
    ];
    expect([...cardedResultIds(msgs)].sort()).toEqual(["drew", "failed"]);
    // The text-only answer is the one row of the three that stays.
    expect(shownMessages(msgs).filter((m) => m.type === "tool_result").map((m) => m.tool_use_id)).toEqual(["said"]);
  });
});

describe("shownMessages", () => {
  it("leaves a carded call's result to its card, and every other result as a row", () => {
    const msgs = [
      text("hi"),
      call("pub", ARTIFACTS_PUBLISH_TOOL),
      result("pub"),
      call("read", "Read"),
      result("read", "file body"),
      // The delegation card does not show a refusal; its result must stay.
      call("ask", "mcp__ask_agent__ask"),
      result("ask", "No agent named 'Vera'"),
    ];
    const shown = shownMessages(msgs);
    expect(shown).not.toContain(msgs[2]);
    expect(shown).toEqual([msgs[0], msgs[1], msgs[3], msgs[4], msgs[5], msgs[6]]);
  });

  it("keeps the very same array when nothing is hidden", () => {
    const msgs = [text("a"), call("read", "Read"), result("read")];
    expect(shownMessages(msgs)).toBe(msgs);
  });

  it("shows a result whose call is not held yet, until the call arrives", () => {
    // The call is on an older page that hasn't loaded: there is no card on
    // screen, so the row is the only thing saying what happened.
    const msgs = [result("open"), text("after")];
    expect(shownMessages(msgs)).toEqual(msgs);
  });
});

describe("prependShift", () => {
  it("is the page's size when the page hides nothing that was shown", () => {
    const held = [text("c"), text("d")];
    const page = [text("a"), text("b")];
    expect(prependShift(shownMessages(held), shownMessages([...page, ...held]))).toBe(2);
  });

  it("counts only the rows that stay when the page brings the call of a shown result", () => {
    // The page ends with a publish call whose result opened the held window:
    // that result showed as a row, and goes once its call (and card) arrives.
    const orphan = result("pub");
    const after1 = text("after");
    const held = [orphan, after1];
    const page = [text("a"), call("pub", ARTIFACTS_PUBLISH_TOOL)];
    const before = shownMessages(held);
    const after = shownMessages([...page, ...held]);
    expect(after).toEqual([page[0], page[1], after1]);
    // `after1` was at row 1 and is now at row 2: the list moved by one, not
    // by the two messages the page added.
    expect(prependShift(before, after)).toBe(1);
  });

  it("is the whole length when nothing was shown before", () => {
    expect(prependShift([], [text("a"), text("b")])).toBe(2);
  });
});
