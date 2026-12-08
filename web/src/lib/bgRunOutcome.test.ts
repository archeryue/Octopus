import { describe, expect, it } from "vitest";

import { bgRunOutcome } from "./bgRunOutcome";
import type { Message } from "../stores/sessionStore";

const result = (content: string, is_error = false): Message => ({
  role: "tool",
  type: "tool_result",
  tool_use_id: "toolu_1",
  content,
  is_error,
});

describe("bgRunOutcome", () => {
  it("is pending until the call has a result", () => {
    expect(bgRunOutcome(undefined)).toEqual({ kind: "pending" });
  });

  it("reads the task id the bg tool answered with", () => {
    expect(
      bgRunOutcome(result("Started bg task `07839cf0a080` (spill probe). The command is running…"))
    ).toEqual({ kind: "started", taskId: "07839cf0a080" });
  });

  it("reads the task `octox bg run` printed, and says octox's refusal", () => {
    const task = { id: "9f3e2a1b0c4d", status: "running", command: "pytest -q" };
    expect(bgRunOutcome(result(JSON.stringify(task)))).toEqual({ kind: "started", taskId: "9f3e2a1b0c4d" });
    const refused = 'Exit code 4\n{"error": {"status": 403, "message": "This agent may not start background tasks"}}';
    expect(bgRunOutcome(result(refused, true))).toEqual({
      kind: "not_started",
      reason: "This agent may not start background tasks",
    });
  });

  it("reads it through the JSON envelope a CLI wraps a tool's text in", () => {
    expect(
      bgRunOutcome(result('{"result":"Started bg task `abc123`. The command is running"}'))
    ).toEqual({ kind: "started", taskId: "abc123" });
  });

  it("is not started when the call's arguments were rejected", () => {
    const outcome = bgRunOutcome(
      result(
        "Error executing tool run: 1 validation error for bg_runArguments\ncommand\n  Field required",
        true
      )
    );
    expect(outcome).toEqual({
      kind: "not_started",
      reason: "Error executing tool run: 1 validation error for bg_runArguments",
    });
  });

  it("is not started when the tool refused, said in the tool's words", () => {
    expect(
      bgRunOutcome(result('{"result":"Error: command must be a non-empty shell command string."}'))
    ).toEqual({
      kind: "not_started",
      reason: "Error: command must be a non-empty shell command string.",
    });
  });

  it("does not trust a task id in a result that is an error", () => {
    expect(bgRunOutcome(result("Started bg task `x1` … then it failed", true)).kind).toBe(
      "not_started"
    );
  });

  it("says something even for an empty result", () => {
    expect(bgRunOutcome(result(""))).toEqual({
      kind: "not_started",
      reason: "the tool call did not start a task",
    });
  });
});
