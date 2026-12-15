/**
 * The routine steps of a turn, folded (interaction-review.md §2.16): what the
 * Agent says, and what it does beyond its own desk, stay as they are; its
 * commands, reads and edits become one line.
 */

import { describe, expect, it } from "vitest";

import { prependShift } from "./cardedTools";
import {
  chatItems,
  failedSteps,
  foldSteps,
  isRoutineCall,
  isSteps,
  itemKey,
  latestStep,
  stepIds,
  subagentCalls,
  summarizeSteps,
  type StepsItem,
} from "./foldSteps";
import type { Message } from "../stores/sessionStore";

let n = 0;
const call = (tool_name: string, tool_input: Record<string, unknown> = {}, extra: Partial<Message> = {}): Message => ({
  role: "assistant",
  type: "tool_use",
  tool_name,
  tool_use_id: `t${++n}`,
  tool_input,
  ...extra,
});
const result = (of: Message, content = "ok", is_error = false): Message => ({
  role: "user",
  type: "tool_result",
  tool_use_id: of.tool_use_id,
  content,
  is_error,
});
const said = (content: string): Message => ({ role: "assistant", type: "text", content });

describe("what is routine", () => {
  it("is a command, a read, an edit", () => {
    for (const name of ["Bash", "Read", "Edit", "Write", "Grep", "Glob", "TodoWrite", "SomethingNew"]) {
      expect(isRoutineCall(call(name))).toBe(true);
    }
  });

  it("is never a Connector's or any MCP tool, a sub-agent, or a call with a card", () => {
    expect(isRoutineCall(call("mcp__github_ab12cd__search_code"))).toBe(false);
    expect(isRoutineCall(call("mcp__lamp_house_61f866__pick"))).toBe(false);
    expect(isRoutineCall(call("mcp__bg__run"))).toBe(false);
    expect(isRoutineCall(call("Task"))).toBe(false);
    expect(isRoutineCall(call("Agent"))).toBe(false);
    expect(isRoutineCall(call("subagent:spawn_agent"))).toBe(false);
    // `octox` calls with a card: a background task, asking another Agent, asking the person.
    const bg = call("Bash", { command: "octox bg run pytest" }, { octo: { noun: "bg", verb: "run", args: { command: "pytest" } } });
    const a2a = call("Bash", { command: 'octox agents ask Vera "review"' }, {
      octo: { noun: "agents", verb: "ask", args: { agent: "Vera", request: "review" } },
    });
    const ask = call("Bash", { command: 'octox ask "Which?"' }, { octo: { noun: "ask", verb: null, args: { questions: [] } } });
    for (const m of [bg, a2a, ask]) expect(isRoutineCall(m)).toBe(false);
    // A run a session knows is a sub-agent's, whatever its CLI calls it.
    const odd = call("Spawn");
    expect(isRoutineCall(odd, subagentCalls({ [odd.tool_use_id!]: {} }))).toBe(false);
  });

  it("is never anything said", () => {
    expect(isRoutineCall(said("hello"))).toBe(false);
    expect(isRoutineCall({ role: "user", type: "text", content: "hi" })).toBe(false);
  });
});

describe("folding", () => {
  it("makes each run of steps one row between what is said", () => {
    const a = call("Bash", { command: "ls" });
    const b = call("Read", { file_path: "x.py" });
    const c = call("Edit", { file_path: "x.py" });
    const msgs = [said("Looking."), a, result(a), b, result(b), said("Fixing it."), c, result(c), said("Done.")];
    const items = foldSteps(msgs);
    expect(items.map((i) => (isSteps(i) ? `steps:${i.messages.length}` : i.content))).toEqual([
      "Looking.",
      "steps:4",
      "Fixing it.",
      "steps:2",
      "Done.",
    ]);
  });

  it("keeps a card's call as it is and breaks the run there", () => {
    const a = call("Bash", { command: "ls" });
    const bg = call("Bash", { command: "octox bg run pytest" }, { octo: { noun: "bg", verb: "run", args: { command: "pytest" } } });
    const b = call("Bash", { command: "pwd" });
    const items = foldSteps([a, result(a), bg, b, result(b)]);
    expect(items.length).toBe(3);
    expect(isSteps(items[0]) && items[0].messages.length).toBe(2);
    expect(items[1]).toBe(bg);
    expect(isSteps(items[2]) && items[2].messages.length).toBe(2);
  });

  it("leaves a result whose call is not in the run as a row", () => {
    const a = call("Bash", { command: "ls" });
    const stray = result(call("Bash"));
    // The call of `stray` is on an older page: its result stays a row.
    const items = foldSteps([stray, a, result(a)]);
    expect(items[0]).toBe(stray);
    expect(isSteps(items[1])).toBe(true);
  });

  it("returns the same list when nothing folds", () => {
    const msgs = [said("hi"), said("there")];
    expect(foldSteps(msgs)).toBe(msgs);
  });

  it("is one run across the thinking between steps, which is drawn as nothing", () => {
    // 2026-12-15: "Wrote a file", "Ran a command", "Ran a command" — three
    // rows far apart, because a `thinking` record sat between each step.
    const thinking = (): Message => ({ role: "assistant", type: "thinking", content: "…" });
    const a = call("Write", { file_path: "a.md" });
    const b = call("Bash", { command: "ls" });
    const c = call("Bash", { command: "pwd" });
    const items = chatItems([said("Two things to smooth out:"), thinking(), a, result(a), thinking(), b, result(b), thinking(), c, result(c)]);
    expect(items.length).toBe(2);
    expect(isSteps(items[1]) && summarizeSteps(items[1])).toBe("Wrote a file, ran 2 commands");
    // Nothing that is drawn as nothing is an item at all.
    const sub: Message = { role: "assistant", type: "subagent", content: "" };
    expect(chatItems([said("x"), sub, thinking()])).toEqual([said("x")].map((m) => expect.objectContaining(m)));
  });

  it("drops what a card already says before folding", () => {
    const bg = call("Bash", { command: "octox bg run pytest" }, { octo: { noun: "bg", verb: "run", args: { command: "pytest" } } });
    const items = chatItems([bg, result(bg, '{"id": "b1"}')]);
    expect(items).toEqual([bg]);
  });
});

describe("a folded run, as one line", () => {
  const run = (...messages: Message[]): StepsItem => ({ kind: "steps", messages });

  it("says what was done", () => {
    const a = call("Bash", { command: "ls" });
    const b = call("Bash", { command: "pytest" });
    const c = call("Edit", { file_path: "a.py" });
    const d = call("Write", { file_path: "b.py" });
    const e = call("Read", { file_path: "c.py" });
    expect(summarizeSteps(run(a, b, c, d, e))).toBe("Ran 2 commands, edited a file, wrote a file, read a file");
    expect(summarizeSteps(run(call("Grep"), call("Glob")))).toBe("Searched 2 times");
    expect(summarizeSteps(run(call("Frobnicate")))).toBe("Used Frobnicate");
  });

  it("counts what failed, and says what the newest step is", () => {
    const a = call("Bash", { command: "ls" });
    const b = call("Bash", { command: "pytest -q" });
    const item = run(a, result(a, "boom", true), b);
    expect(failedSteps(item)).toBe(1);
    expect(latestStep(item)).toBe("pytest -q");
    expect(stepIds(item)).toEqual([a.tool_use_id, b.tool_use_id]);
  });
});

describe("a page of older messages landing above a folded run", () => {
  it("moves the rows already shown by what it added, the run extended upwards", () => {
    const a = call("Bash", { command: "ls" });
    const b = call("Bash", { command: "pwd" });
    const words = said("Hello");
    const before = chatItems([b, result(b), said("after")]);
    // The page brings a sentence and a step that joins the run at the top.
    const after = chatItems([words, a, result(a), b, result(b), said("after")]);
    // One row (the sentence) went in front; the run is still one row.
    expect(prependShift(before, after, itemKey)).toBe(1);
  });
});
