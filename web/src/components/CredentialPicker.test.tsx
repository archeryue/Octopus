/**
 * The header credential chip is the only way to repoint a live session's
 * engine sign-in — it exists because a session's credential used to be fixed
 * at creation, stranding the conversation when that sign-in lapsed or was
 * deleted. It is also where a conversation moves to another engine. These
 * tests cover what it offers and what it sends.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

/** Radix opens its menu on pointerdown, which jsdom doesn't synthesize — the
 * keyboard path (Enter on the trigger) is equivalent and is the one a
 * keyboard user takes anyway. */
function openMenu() {
  fireEvent.keyDown(screen.getByLabelText(/Change this session.s sign-in/), {
    key: "Enter",
  });
}

import { CredentialPicker } from "./CredentialPicker";
import {
  useSessionStore,
  type Agent,
  type CredentialInfo,
  type SessionInfo,
} from "../stores/sessionStore";

const session = (o: Partial<SessionInfo> = {}) =>
  ({
    id: "s1",
    name: "root",
    working_dir: "/tmp",
    status: "idle",
    created_at: "2026-01-01T00:00:00Z",
    message_count: 0,
    agent_id: "ag1",
    origin: "user",
    backend: "claude-code",
    credential_id: null,
    archived: false,
    ...o,
  }) as SessionInfo;

const credential = (o: Partial<CredentialInfo> = {}) =>
  ({
    id: "c1",
    label: "archer-cc",
    backend: "claude-code",
    auth_type: "oauth",
    status: "active",
    needs_reconnect: false,
    ...o,
  }) as CredentialInfo;

const agent = (o: Partial<Agent> = {}) =>
  ({ id: "ag1", name: "Octo", credential_id: null, ...o }) as Agent;

let fetchMock: ReturnType<typeof vi.fn>;

function mount(s: SessionInfo, creds: CredentialInfo[], agents: Agent[] = [agent()]) {
  useSessionStore.setState({ token: "tok", credentials: creds, agents, sessions: [s] });
  return render(<CredentialPicker session={s} />);
}

beforeEach(() => {
  fetchMock = vi.fn(
    async () =>
      new Response(JSON.stringify(session({ credential_id: "c2" })), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      })
  );
  vi.stubGlobal("fetch", fetchMock);
  // Engine names are set per test; none carries into the next.
  useSessionStore.setState({ backendDisplay: {} });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("CredentialPicker", () => {
  it("names the engine when nothing is attached: the host's own login has no name of its person's", () => {
    useSessionStore.setState({ backendDisplay: { "claude-code": "Claude Code" } });
    mount(session(), []);
    const chip = screen.getByLabelText(/Change this session.s sign-in/);
    expect(chip.querySelector(".credential-chip-name")).toHaveTextContent(/^Claude Code$/);
    expect(chip.getAttribute("title")).toBe("Runs on Claude Code, on the host's own sign-in");
  });

  it("shows the agent's credential when the session inherits it", () => {
    mount(session(), [credential()], [agent({ credential_id: "c1" })]);
    expect(screen.getByLabelText(/Change this session.s sign-in/)).toHaveTextContent(
      "archer-cc"
    );
  });

  it("offers only credentials for this session's engine", () => {
    mount(session(), [
      credential(),
      credential({ id: "c2", label: "codex-gpt", backend: "codex" }),
    ]);
    openMenu();
    expect(screen.getByText("archer-cc")).toBeTruthy();
    expect(screen.queryByText("codex-gpt")).toBeNull();
  });

  it("PATCHes the session and updates the store when one is picked", async () => {
    mount(session(), [credential({ id: "c2", label: "new-key" })]);
    openMenu();
    fireEvent.click(screen.getByText("new-key"));

    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([u, init]) => {
          const body = (init as RequestInit | undefined)?.body;
          return (
            String(u).endsWith("/api/sessions/s1") &&
            (init as RequestInit)?.method === "PATCH" &&
            typeof body === "string" &&
            JSON.parse(body).credential_id === "c2"
          );
        })
      ).toBe(true)
    );
    await waitFor(() =>
      expect(useSessionStore.getState().sessions[0].credential_id).toBe("c2")
    );
  });

  it("can fall back to the agent's credential with an explicit null", async () => {
    mount(session({ credential_id: "c1" }), [credential()]);
    openMenu();
    fireEvent.click(screen.getByText(/Host default sign-in|Agent's credential/));

    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([, init]) => {
          const body = (init as RequestInit | undefined)?.body;
          return typeof body === "string" && JSON.parse(body).credential_id === null;
        })
      ).toBe(true)
    );
  });

  it("flags a lapsed credential in the list", () => {
    mount(session(), [credential({ needs_reconnect: true })]);
    openMenu();
    expect(screen.getByText("expired")).toBeTruthy();
  });

  it("says so when this engine has no credentials at all", () => {
    mount(session(), [credential({ id: "c9", backend: "codex" })]);
    openMenu();
    expect(screen.getByText(/No claude-code credentials/)).toBeTruthy();
  });

  it("shows only the sign-in's name, and is amber only when the sign-in needs reconnecting (interaction-review.md §2.8)", () => {
    useSessionStore.setState({ backendDisplay: { "claude-code": "Claude Code" } });
    const chip = () => screen.getByLabelText(/Change this session.s sign-in/);
    const dot = () => chip().querySelector(".credential-chip-dot")!.className;
    mount(session({ credential_id: "c1" }), [credential()]);
    // Nothing but the name its person gave it (Archer, 2026-12-13).
    expect(chip().querySelector(".credential-chip-name")).toHaveTextContent(/^archer-cc$/);
    expect(chip()).not.toHaveTextContent(/Sign-in:|Claude Code/);
    // Which engine and whose sign-in are still said, in its title.
    expect(chip().getAttribute("title")).toBe("Runs on Claude Code, signed in as archer-cc");
    expect(dot()).toContain("bg-success");
    cleanup();
    mount(session({ credential_id: "c1" }), [credential({ needs_reconnect: true })]);
    expect(dot()).toContain("bg-warn");
    cleanup();
    mount(session(), []);
    expect(dot()).toContain("bg-gray-600");
    // The host's own login has no name of its person's: the engine's.
    expect(chip().querySelector(".credential-chip-name")).toHaveTextContent(/^Claude Code$/);
  });

  it("its menu says what it changes", () => {
    mount(session(), [credential()]);
    openMenu();
    expect(screen.getByText(/^Sign-in for this conversation/)).toBeTruthy();
  });

  it("names the engine the conversation runs on", () => {
    useSessionStore.setState({ backendDisplay: { "claude-code": "Claude Code", codex: "Codex" } });
    mount(session({ backend: "codex" }), []);
    expect(screen.getByLabelText(/Change this session.s sign-in/).querySelector(".credential-chip-name"))
      .toHaveTextContent("Codex");
  });

  it("does not lend a conversation the credential of an agent that moved engine", () => {
    // harness-errors.md §4.1, the incident: Vera moved to Antigravity with a
    // Google sign-in; her Codex conversation stayed on Codex, on no credential.
    // The chip showed the Google sign-in, so it looked like Antigravity.
    useSessionStore.setState({
      backendDisplay: { codex: "Codex", antigravity: "Antigravity" },
    });
    mount(
      session({ backend: "codex" }),
      [credential({ id: "g1", label: "Google", backend: "antigravity" })],
      [agent({ name: "Vera", backend: "antigravity", credential_id: "g1" } as Partial<Agent>)]
    );
    const chip = screen.getByLabelText(/Change this session.s sign-in/);
    expect(chip).toHaveTextContent("Codex");
    expect(chip).not.toHaveTextContent("Google");
    openMenu();
    expect(screen.getByText("Host default sign-in")).toBeTruthy();
    expect(screen.queryByText(/Agent's credential/)).toBeNull();
  });

  it("moves the conversation to another engine, the agent's first (harness-errors.md §4.3)", async () => {
    useSessionStore.setState({
      backendDisplay: { "claude-code": "Claude Code", codex: "Codex", antigravity: "Antigravity" },
    });
    fetchMock.mockImplementation(
      async () =>
        new Response(JSON.stringify(session({ backend: "antigravity", credential_id: "g1" })), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
    );
    mount(session(), [], [agent({ name: "Weber", backend: "antigravity" } as Partial<Agent>)]);
    openMenu();
    expect(screen.getByText("Move this conversation to")).toBeTruthy();
    const options = [...document.querySelectorAll(".engine-option")].map((o) =>
      o.getAttribute("data-engine")
    );
    // Not its own engine; the agent's first.
    expect(options).toEqual(["antigravity", "codex"]);
    expect(screen.getByText("Weber's")).toBeTruthy();
    fireEvent.click(screen.getByText("Antigravity"));
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([u, init]) => {
          const body = (init as RequestInit | undefined)?.body;
          return (
            String(u).endsWith("/api/sessions/s1") &&
            typeof body === "string" &&
            JSON.parse(body).backend === "antigravity"
          );
        })
      ).toBe(true)
    );
    await waitFor(() => expect(useSessionStore.getState().sessions[0].backend).toBe("antigravity"));
  });

  it("says why when the server will not move it", async () => {
    useSessionStore.setState({
      backendDisplay: { "claude-code": "Claude Code", antigravity: "Antigravity" },
    });
    fetchMock.mockImplementation(
      async () =>
        new Response(
          JSON.stringify({ detail: "This conversation is working; move it once it is done." }),
          { status: 409, headers: { "Content-Type": "application/json" } }
        )
    );
    mount(session(), []);
    openMenu();
    fireEvent.click(screen.getByText("Antigravity"));
    await screen.findByText("This conversation is working; move it once it is done.");
    expect(useSessionStore.getState().sessions[0].backend).toBe("claude-code");
  });
});
