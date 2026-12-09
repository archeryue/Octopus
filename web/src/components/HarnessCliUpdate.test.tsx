/**
 * Updating an engine CLI from the Harness page (harness-errors.md §5.1): only
 * the admin is offered it, it hands the release to one of their agents, and
 * the session doing it is opened.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import type { Agent } from "../stores/sessionStore";
import { useSessionStore } from "../stores/sessionStore";
import { HarnessCliStatus, type CliHealth } from "./HarnessCliStatus";

const ORIGIN = window.location.origin;
const DISPLAY = { "claude-code": "Claude Code", codex: "Codex" };

const outdated: CliHealth = {
  backend: "claude-code",
  status: "outdated",
  version: "2.1.332",
  latest: "2.1.337",
  path: "/opt/node/bin/claude",
  detail: "claude 2.1.332 is installed; 2.1.337 is the current release",
  checked_at: "2026-12-09T00:00:00+00:00",
};
const current: CliHealth = { ...outdated, backend: "codex", status: "ok", version: "0.174.0", latest: "0.174.0", detail: null };

const agent = (over: Partial<Agent>): Agent =>
  ({
    id: "a",
    name: "A",
    archived: false,
    pinned: false,
    pin_order: null,
    ...over,
  }) as Agent;

type Call = { url: string; method: string; body: unknown };

function stub(update: { status: number; body: unknown }) {
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      calls.push({ url, method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
      if (url === `${ORIGIN}/api/backends`) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            available: [],
            models: {},
            display: DISPLAY,
            health: { "claude-code": outdated, codex: current },
          }),
        };
      }
      if (url.endsWith("/update")) {
        return { ok: update.status < 400, status: update.status, json: async () => update.body };
      }
      // The opened session's snapshot: not what is under test here.
      return { ok: false, status: 404, json: async () => ({}) };
    })
  );
  return calls;
}

function signIn(isAdmin: boolean) {
  useSessionStore.setState({
    token: "t",
    identity: { label: "archer", user_id: "u1", is_admin: isAdmin },
    sessions: [],
    activeSessionId: null,
    agents: [
      agent({ id: "zed", name: "Zed" }),
      agent({ id: "gone", name: "Archived", archived: true, pinned: true, pin_order: 0 }),
      agent({ id: "octo", name: "Octo", pinned: true, pin_order: 2 }),
      agent({ id: "doc", name: "Doctor", pinned: true, pin_order: 1 }),
    ],
  });
}

beforeEach(() => signIn(true));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("updating an engine CLI", () => {
  it("is offered to the admin on an outdated CLI only", async () => {
    stub({ status: 201, body: {} });
    const { container } = render(<HarnessCliStatus />);
    await waitFor(() => expect(container.querySelector(".cli-claude-code")).not.toBeNull());
    const buttons = container.querySelectorAll(".btn-cli-update");
    expect(buttons).toHaveLength(1);
    expect(buttons[0].closest(".cli-health-row")?.classList.contains("cli-claude-code")).toBe(true);
  });

  it("is not offered to anyone else", async () => {
    signIn(false);
    stub({ status: 201, body: {} });
    const { container } = render(<HarnessCliStatus />);
    await waitFor(() => expect(container.querySelector(".cli-claude-code")).not.toBeNull());
    expect(container.querySelector(".btn-cli-update")).toBeNull();
  });

  it("hands the release to the chosen agent and opens its session", async () => {
    const session = {
      id: "s1",
      name: "Update Claude Code to 2.1.337",
      agent_id: "octo",
      working_dir: "/w",
      created_at: "2026-12-09T00:00:00+00:00",
      origin: "user",
      backend: "claude-code",
    };
    const calls = stub({ status: 201, body: { session, created: true } });
    const { container } = render(<HarnessCliStatus />);
    fireEvent.click(await screen.findByRole("button", { name: "Update…" }));

    expect(screen.getByText(/staging first/)).toBeTruthy();
    const select = container.querySelector(".cli-update-agent") as HTMLSelectElement;
    // The sidebar's order first, archived agents never.
    expect(Array.from(select.options).map((o) => o.value)).toEqual(["doc", "octo", "zed"]);
    expect(select.value).toBe("doc");
    fireEvent.change(select, { target: { value: "octo" } });
    fireEvent.click(screen.getByRole("button", { name: "Release 2.1.337" }));

    await waitFor(() => expect(useSessionStore.getState().activeSessionId).toBe("s1"));
    const post = calls.find((c) => c.url.endsWith("/update"))!;
    expect(post.url).toBe(`${ORIGIN}/api/backends/claude-code/update`);
    expect(post.method).toBe("POST");
    expect(post.body).toEqual({ agent_id: "octo" });
    expect(useSessionStore.getState().sessions.map((s) => s.id)).toEqual(["s1"]);
    expect(container.querySelector(".cli-update")).toBeNull();
  });

  it("says why the server refused", async () => {
    stub({ status: 409, body: { detail: "Claude Code is current; there is nothing to update." } });
    const { container } = render(<HarnessCliStatus />);
    fireEvent.click(await screen.findByRole("button", { name: "Update…" }));
    fireEvent.click(screen.getByRole("button", { name: "Release 2.1.337" }));
    await screen.findByText(/nothing to update/);
    expect(container.querySelector(".cli-update")).not.toBeNull();
    expect(useSessionStore.getState().activeSessionId).toBeNull();
  });

  it("can be called off", async () => {
    const calls = stub({ status: 201, body: {} });
    const { container } = render(<HarnessCliStatus />);
    fireEvent.click(await screen.findByRole("button", { name: "Update…" }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(container.querySelector(".cli-update")).toBeNull();
    expect(calls.some((c) => c.url.endsWith("/update"))).toBe(false);
  });
});
