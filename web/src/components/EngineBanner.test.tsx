/**
 * The notice above a conversation whose agent moved to another engine
 * (harness-errors.md §4.1): the conversation stays where it is, the page says
 * so, offers to move it to the agent's engine, and can be closed.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { EngineBanner } from "./EngineBanner";
import { useSessionStore, type Agent, type SessionInfo } from "../stores/sessionStore";

const noop = async () => undefined;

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
  localStorage.clear();
  vi.unstubAllGlobals();
});

describe("EngineBanner", () => {
  it("says the conversation stays on its engine after the agent moved", () => {
    render(<EngineBanner session={session()} agent={vera()} onContinue={noop} />);
    const banner = screen.getByTestId("engine-banner");
    expect(banner).toHaveTextContent("This conversation runs on Codex");
    expect(banner).toHaveTextContent("Vera now uses Antigravity");
    expect(banner).toHaveTextContent("Continue on Antigravity");
  });

  it("is not there while the agent is on the conversation's engine", () => {
    render(<EngineBanner session={session()} agent={vera({ backend: "codex" } as Partial<Agent>)} onContinue={noop} />);
    expect(screen.queryByTestId("engine-banner")).toBeNull();
  });

  it("is not there for a conversation with no agent to compare", () => {
    render(<EngineBanner session={session()} agent={undefined} onContinue={noop} />);
    expect(screen.queryByTestId("engine-banner")).toBeNull();
  });

  it("moves the conversation to the agent's engine", async () => {
    const onContinue = vi.fn(async () => undefined);
    render(<EngineBanner session={session()} agent={vera()} onContinue={onContinue} />);
    fireEvent.click(screen.getByRole("button", { name: /Continue on Antigravity/ }));
    await waitFor(() => expect(onContinue).toHaveBeenCalledWith("antigravity"));
  });

  it("says why when it could not be moved there", async () => {
    const onContinue = vi.fn(async () => {
      throw new Error("This conversation is working; move it once it is done.");
    });
    render(<EngineBanner session={session()} agent={vera()} onContinue={onContinue} />);
    fireEvent.click(screen.getByRole("button", { name: /Continue on Antigravity/ }));
    await screen.findByText("This conversation is working; move it once it is done.");
  });

  it("closes, stays closed for this conversation, and comes back when the agent moves again", () => {
    const { unmount } = render(<EngineBanner session={session()} agent={vera()} onContinue={noop} />);
    fireEvent.click(screen.getByRole("button", { name: "Close this notice" }));
    expect(screen.queryByTestId("engine-banner")).toBeNull();
    unmount();
    // A reload: still closed.
    render(<EngineBanner session={session()} agent={vera()} onContinue={noop} />);
    expect(screen.queryByTestId("engine-banner")).toBeNull();
    cleanup();
    // Another conversation of the same agent is still told.
    render(<EngineBanner session={session({ id: "other" })} agent={vera()} onContinue={noop} />);
    expect(screen.getByTestId("engine-banner")).toBeInTheDocument();
    cleanup();
    // The agent moved again: told again.
    render(
      <EngineBanner
        session={session()}
        agent={vera({ backend: "claude-code" } as Partial<Agent>)}
        onContinue={noop}
      />
    );
    expect(screen.getByTestId("engine-banner")).toBeInTheDocument();
  });
});
