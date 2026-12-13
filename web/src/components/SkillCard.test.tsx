/**
 * An Agent's skill change in the conversation (skills.md §6): kept or changed
 * with Undo, proposed with Review, refused saying why.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { useSessionStore, type Message } from "../stores/sessionStore";
import { SkillForToolUse } from "./SkillCard";

const call: Message = { role: "assistant", type: "tool_use", tool_use_id: "t1", tool_name: "Bash", tool_input: { command: "octox skills write ./w" } };
let calls: { url: string; method: string }[];

function withResult(content: string) {
  useSessionStore.setState({
    token: "tok",
    messages: { s1: [call, { role: "user", type: "tool_result", tool_use_id: "t1", content }] },
  });
}

beforeEach(() => {
  calls = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: unknown, init?: RequestInit) => {
      calls.push({ url: String(url), method: init?.method ?? "GET" });
      if (String(url).includes("/restore")) return new Response(JSON.stringify({ version: 4 }));
      if (String(url).endsWith("/api/skills/proposals")) return new Response("[]");
      if (String(url).endsWith("/api/skills")) return new Response("[]");
      return new Response(JSON.stringify({}));
    })
  );
  useSessionStore.setState({ mainView: "chat", skillTarget: null });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("a skill card", () => {
  it("says a new skill was kept, and Undo archives it", async () => {
    withResult('{"skill": {"id": "s1", "name": "octopus-word"}, "change": "new", "version": 1, "previous": null}');
    render(<SkillForToolUse sessionId="s1" message={call} />);
    expect(screen.getByText(/Kept a new skill/)).toBeTruthy();
    fireEvent.click(screen.getByText("Undo"));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/api/skills/s1/archive") && c.method === "POST")).toBe(true));
    expect(await screen.findByText(/Archived; restore it/)).toBeTruthy();
    expect(screen.queryByText("Undo")).toBeNull();
  });

  it("undoes a change by restoring the version before, kept as a new one", async () => {
    withResult('{"skill": {"id": "s1", "name": "octopus-word"}, "change": "changed", "version": 3, "previous": 2}');
    render(<SkillForToolUse sessionId="s1" message={call} />);
    expect(screen.getByText(/Changed to v3/)).toBeTruthy();
    fireEvent.click(screen.getByText("Undo"));
    expect(await screen.findByText("Back to v2, kept as v4.")).toBeTruthy();
    expect(calls.some((c) => c.url.endsWith("/api/skills/s1/versions/2/restore"))).toBe(true);
  });

  it("opens the skill on the Skills page", () => {
    withResult('{"skill": {"id": "s1", "name": "octopus-word"}, "change": "new", "version": 1, "previous": null}');
    render(<SkillForToolUse sessionId="s1" message={call} />);
    fireEvent.click(screen.getByTitle("Open it on the Skills page"));
    expect(useSessionStore.getState().mainView).toBe("skills");
    expect(useSessionStore.getState().skillTarget).toEqual({ skill: "s1" });
  });

  it("offers a proposal for review", () => {
    withResult('{"proposal": "p1", "name": "house-style", "change": "changed"}');
    render(<SkillForToolUse sessionId="s1" message={call} />);
    expect(screen.getByText(/Proposed a change to/)).toBeTruthy();
    fireEvent.click(screen.getByText("Review"));
    expect(useSessionStore.getState().skillTarget).toEqual({ proposal: "p1" });
  });

  it("says why nothing was kept", () => {
    withResult("error 403: house-style is not yours to change: propose it instead");
    render(<SkillForToolUse sessionId="s1" message={call} />);
    expect(screen.getByText("No skill kept")).toBeTruthy();
  });
});
