/**
 * The notice above a conversation whose agent moved to another engine
 * (harness-errors.md §4.1): the conversation stays where it is, the page says
 * so, and offers a new conversation on the agent's engine.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { EngineBanner } from "./EngineBanner";
import { useSessionStore, type Agent, type SessionInfo } from "../stores/sessionStore";

const ORIGIN = window.location.origin;

const session = (o: Partial<SessionInfo> = {}) =>
  ({
    id: "review",
    name: "review",
    working_dir: "/w",
    status: "idle",
    created_at: "2026-12-09T00:00:00Z",
    agent_id: "vera",
    origin: "user",
    backend: "codex",
    credential_id: null,
    ...o,
  }) as SessionInfo;

const vera = (o: Partial<Agent> = {}) =>
  ({ id: "vera", name: "Vera", backend: "antigravity", credential_id: "g1", ...o }) as Agent;

beforeEach(() => {
  useSessionStore.setState({
    token: "t",
    sessions: [session()],
    activeSessionId: "review",
    backendDisplay: { codex: "Codex", antigravity: "Antigravity" },
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("EngineBanner", () => {
  it("says the conversation stays on its engine after the agent moved", () => {
    render(<EngineBanner session={session()} agent={vera()} />);
    const banner = screen.getByTestId("engine-banner");
    expect(banner).toHaveTextContent("This conversation runs on Codex");
    expect(banner).toHaveTextContent("Vera now uses Antigravity");
    expect(banner).toHaveTextContent("this one stays on Codex");
  });

  it("is not there while the agent is on the conversation's engine", () => {
    render(<EngineBanner session={session()} agent={vera({ backend: "codex" } as Partial<Agent>)} />);
    expect(screen.queryByTestId("engine-banner")).toBeNull();
  });

  it("is not there for a conversation with no agent to compare", () => {
    render(<EngineBanner session={session()} agent={undefined} />);
    expect(screen.queryByTestId("engine-banner")).toBeNull();
  });

  it("starts a new conversation with the agent, on its engine, and opens it", async () => {
    const created = session({ id: "fresh", name: "Vera — new", backend: "antigravity" });
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push(`${init?.method ?? "GET"} ${url}`);
        if (url === `${ORIGIN}/api/agents/vera/sessions`) {
          return { ok: true, status: 201, json: async () => created };
        }
        return { ok: false, status: 404, json: async () => ({}) };
      })
    );
    render(<EngineBanner session={session()} agent={vera()} />);
    fireEvent.click(screen.getByRole("button", { name: /New conversation on Antigravity/ }));
    await waitFor(() => expect(useSessionStore.getState().activeSessionId).toBe("fresh"));
    expect(calls[0]).toBe(`POST ${ORIGIN}/api/agents/vera/sessions`);
    expect(useSessionStore.getState().sessions.map((s) => s.id)).toEqual(["review", "fresh"]);
  });

  it("says so when the new conversation could not be started", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: false, status: 500, json: async () => ({}) })));
    render(<EngineBanner session={session()} agent={vera()} />);
    fireEvent.click(screen.getByRole("button", { name: /New conversation on Antigravity/ }));
    await screen.findByText("Could not start one.");
    expect(useSessionStore.getState().activeSessionId).toBe("review");
  });
});
