/**
 * A `mcp__bg__run` call's chip follows the task *that call* started, read
 * from its own tool_result — and says so when it started none.
 *
 * Before this, the chip matched tasks by command text and waited forever for
 * a call that never made one: a model whose first call came back "Field
 * required" left a "Waiting for bg task to register…" spinner above the run
 * that did work (seen in the bg spill e2e).
 */

import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { cleanup, render } from "@testing-library/react";

import { MessageBubble } from "./MessageBubble";
import { useSessionStore, type BgTask, type Message } from "../stores/sessionStore";

const SID = "s1";
const COMMAND = "python3 -c 'print(1)'";

const call = (id: string, command?: string): Message => ({
  role: "assistant",
  type: "tool_use",
  tool_name: "mcp__bg__run",
  tool_use_id: id,
  tool_input: command === undefined ? {} : { command, description: "probe" },
});

const answer = (id: string, content: string, is_error = false): Message => ({
  role: "tool",
  type: "tool_result",
  tool_use_id: id,
  content,
  is_error,
});

const task = (id: string, status: BgTask["status"] = "completed"): BgTask => ({
  id,
  session_id: SID,
  command: COMMAND,
  description: "probe",
  working_dir: "/w",
  status,
  exit_code: status === "completed" ? 0 : null,
  stdout: "",
  stderr: "",
  truncated: false,
  started_at: "2026-11-30T05:13:59Z",
  completed_at: status === "completed" ? "2026-11-30T05:14:00Z" : null,
});

let saved: ReturnType<typeof useSessionStore.getState>;
beforeEach(() => {
  saved = useSessionStore.getState();
});
afterEach(() => {
  cleanup();
  useSessionStore.setState(saved, true);
});

function chipFor(message: Message): HTMLElement {
  const { container } = render(<MessageBubble message={message} sessionId={SID} />);
  const chip = container.querySelector<HTMLElement>(".octo-bgtask-chip");
  expect(chip).toBeTruthy();
  return chip!;
}

describe("bg run chip", () => {
  it("says a rejected call started nothing, instead of waiting for it", () => {
    const rejected = call("toolu_bad");
    useSessionStore.setState({
      messages: {
        [SID]: [
          rejected,
          answer(
            "toolu_bad",
            "Error executing tool run: 1 validation error for bg_runArguments\ncommand\n  Field required",
            true
          ),
        ],
      },
      bgTasks: { [SID]: [] },
    });
    const chip = chipFor(rejected);
    expect(chip.textContent).toContain("bg · not started");
    expect(chip.textContent).toContain("validation error for bg_runArguments");
    expect(chip.querySelector(".animate-spin")).toBeNull();
  });

  it("follows the task its own result names, even when another run has the same command", () => {
    const first = call("toolu_1", COMMAND);
    const second = call("toolu_2", COMMAND);
    useSessionStore.setState({
      messages: {
        [SID]: [
          first,
          answer("toolu_1", "Started bg task `task-one`. The command is running"),
          second,
          answer("toolu_2", "Started bg task `task-two`. The command is running"),
        ],
      },
      bgTasks: { [SID]: [task("task-one", "completed"), task("task-two", "running")] },
    });
    expect(chipFor(first).textContent).toContain("bg · completed");
    cleanup();
    expect(chipFor(second).textContent).toContain("bg · running");
  });

  it("is live from bg_started before the call's result arrives", () => {
    const pending = call("toolu_live", COMMAND);
    useSessionStore.setState({
      messages: { [SID]: [pending] },
      bgTasks: { [SID]: [task("task-live", "running")] },
    });
    expect(chipFor(pending).textContent).toContain("bg · running");
  });

  it("waits only while there is genuinely nothing yet", () => {
    const pending = call("toolu_wait", COMMAND);
    useSessionStore.setState({ messages: { [SID]: [pending] }, bgTasks: { [SID]: [] } });
    expect(chipFor(pending).textContent).toContain("Waiting for bg task to register");
  });
});
