/**
 * What an Agent made with `octox agents create` / `octox apps create`, in the
 * conversation (octo-cli.md §8.10): the Agent or app, opened with a click,
 * taken back with Undo (an archive), live with the account's lists; or why
 * nothing was made.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { createdOutcome } from "../lib/createdOutcome";
import { useSessionStore, type Message } from "../stores/sessionStore";
import { CreatedForToolUse } from "./CreatedCard";

const call = (verb: string): Message => ({
  role: "assistant",
  type: "tool_use",
  tool_use_id: "t1",
  tool_name: "Bash",
  tool_input: { command: `octox ${verb}` },
});
const result = (content: string): Message => ({ role: "user", type: "tool_result", tool_use_id: "t1", content });

const AGENT = JSON.stringify({
  agent: { id: "ag9", name: "Calendar", avatar: "📅", description: "The family calendar" },
  note: "Made the Agent Calendar.",
});
const app = (status: string, backend = false) =>
  JSON.stringify({
    application: { id: "ap9", name: "Shape", icon: "📉", description: "Weight trend", status },
    link: { app: "ap9", target: "", title: "Shape" },
    backend,
    note: "Made.",
  });

let calls: { url: string; method: string }[];

function seed(c: Message, r: Message | null, extra: Record<string, unknown> = {}) {
  useSessionStore.setState({
    token: "tok",
    messages: { s1: r ? [c, r] : [c] },
    agents: [{ id: "octo", name: "Octo" } as never, { id: "ag9", name: "Calendar" } as never],
    applications: [
      { id: "ap0", name: "Artifacts", status: "ready", archived: false } as never,
      { id: "ap9", name: "Shape", status: "ready", archived: false, icon: "📉" } as never,
    ],
    ...extra,
  });
}

beforeEach(() => {
  calls = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: unknown, init?: RequestInit) => {
      calls.push({ url: String(url), method: init?.method ?? "GET" });
      return new Response(JSON.stringify({}));
    })
  );
  useSessionStore.setState({ mainView: "chat", editingAgentId: null });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("createdOutcome", () => {
  it("reads what was made, or why not", () => {
    expect(createdOutcome("agent", undefined)).toEqual({ kind: "pending" });
    expect(createdOutcome("agent", result(AGENT))).toMatchObject({ kind: "agent", id: "ag9", name: "Calendar", avatar: "📅" });
    expect(createdOutcome("app", result(app("ready", true)))).toMatchObject({ kind: "app", id: "ap9", status: "ready", backend: true });
    // octox's own error, on stderr after an exit line.
    const refused = 'Exit code 4\n{"error": {"status": 403, "message": "An agent cannot make one that may do more than itself: schedule"}}';
    expect(createdOutcome("agent", result(refused))).toEqual({
      kind: "refused",
      reason: "An agent cannot make one that may do more than itself: schedule",
    });
  });
});

describe("the card", () => {
  it("shows the Agent made; a click opens its settings, Undo archives it", async () => {
    seed(call("agents create Calendar"), result(AGENT));
    render(<CreatedForToolUse sessionId="s1" message={call("agents create Calendar")} what="agent" />);
    expect(screen.getByText("Calendar")).toBeTruthy();
    expect(screen.getByText("The family calendar")).toBeTruthy();
    fireEvent.click(screen.getByTitle("Open its settings"));
    expect(useSessionStore.getState().mainView).toBe("agent-form");
    expect(useSessionStore.getState().editingAgentId).toBe("ag9");
    fireEvent.click(screen.getByText("Undo"));
    await waitFor(() => expect(calls).toContainEqual({ url: expect.stringMatching(/\/api\/agents\/ag9\/archive$/), method: "POST" }));
    expect(await screen.findByText(/Archived; restore it from the Agents page/)).toBeTruthy();
    expect(screen.queryByText("Undo")).toBeNull();
  });

  it("says archived when it is archived elsewhere", () => {
    seed(call("agents create Calendar"), result(AGENT), { agents: [{ id: "octo", name: "Octo" }] });
    render(<CreatedForToolUse sessionId="s1" message={call("agents create Calendar")} what="agent" />);
    expect(screen.getByTestId("created-card").getAttribute("data-gone")).toBe("true");
    expect(screen.queryByText("Undo")).toBeNull();
  });

  it("follows an app built from a brief until it is ready", () => {
    seed(call("apps create Shape"), result(app("building")), {
      applications: [{ id: "ap9", name: "Shape", status: "building", archived: false }],
    });
    render(<CreatedForToolUse sessionId="s1" message={call("apps create Shape")} what="app" />);
    expect(screen.getByTestId("created-card-building")).toBeTruthy();
    expect((screen.getByTitle(/Open it in the side panel/) as HTMLButtonElement).disabled).toBe(true);
    useSessionStore.setState({ applications: [{ id: "ap9", name: "Shape", status: "ready", archived: false } as never] });
    return waitFor(() => {
      expect(screen.queryByTestId("created-card-building")).toBeNull();
      expect((screen.getByTitle(/Open it in the side panel/) as HTMLButtonElement).disabled).toBe(false);
    });
  });

  it("undoes an app by archiving it", async () => {
    seed(call("apps create Shape"), result(app("ready", true)));
    render(<CreatedForToolUse sessionId="s1" message={call("apps create Shape")} what="app" />);
    expect(screen.getByText(/with a backend/)).toBeTruthy();
    fireEvent.click(screen.getByText("Undo"));
    await waitFor(() =>
      expect(calls).toContainEqual({ url: expect.stringMatching(/\/api\/applications\/ap9\/archive$/), method: "POST" })
    );
    expect(await screen.findByText(/restore it from the Applications page/)).toBeTruthy();
  });

  it("says why nothing was made, and waits while the call runs", () => {
    seed(call("apps create X"), null);
    const { rerender } = render(<CreatedForToolUse sessionId="s1" message={call("apps create X")} what="app" />);
    expect(screen.getByText("Making an application…")).toBeTruthy();
    useSessionStore.setState({
      messages: { s1: [call("apps create X"), result('{"error": {"status": 403, "message": "--from is outside this session\'s working directory"}}')] },
    });
    rerender(<CreatedForToolUse sessionId="s1" message={call("apps create X")} what="app" />);
    expect(screen.getByText("No application made")).toBeTruthy();
    expect(screen.getByText(/outside this session's working directory/)).toBeTruthy();
  });
});
