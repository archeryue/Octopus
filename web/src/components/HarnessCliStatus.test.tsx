/**
 * The Harness page's engine-CLI section (harness-errors.md §5): what each CLI
 * on this host is, as last checked, and — for the operator — "Check again".
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { useSessionStore } from "../stores/sessionStore";
import { HarnessCliStatus, type CliHealth } from "./HarnessCliStatus";

const AT = "2026-11-30T00:00:00+00:00";
// What `/api/backends` names each kind — the component takes the name from
// there rather than knowing any backend itself.
const DISPLAY = { "claude-code": "Claude Code", codex: "Codex", antigravity: "Antigravity" };
const row = (over: Partial<CliHealth>): CliHealth => ({
  backend: "claude-code",
  status: "ok",
  version: "2.0.14",
  latest: "2.0.14",
  path: "/usr/bin/claude",
  detail: null,
  checked_at: AT,
  ...over,
});

function stub(get: Record<string, CliHealth>, post?: Record<string, CliHealth> | number) {
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      expect(String(url)).toBe(`${window.location.origin}/api/backends/health`);
      if (typeof post === "number") return { ok: false, status: post, json: async () => ({}) };
      return { ok: true, status: 200, json: async () => ({ health: post }) };
    }
    expect(String(url)).toBe(`${window.location.origin}/api/backends`);
    return {
      ok: true,
      status: 200,
      json: async () => ({ available: [], models: {}, display: DISPLAY, health: get }),
    };
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

beforeEach(() => {
  useSessionStore.setState({
    token: "t",
    identity: { label: "op", user_id: null, is_admin: false },
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("HarnessCliStatus", () => {
  it("shows each CLI's version and state, and what a broken one said", async () => {
    stub({
      "claude-code": row({}),
      codex: row({
        backend: "codex",
        status: "broken",
        version: null,
        detail: "`codex --version` exited 1: Cannot find module",
      }),
    });
    render(<HarnessCliStatus />);
    await screen.findByText("Claude Code");
    expect(screen.getByText("Installed")).toBeTruthy();
    expect(screen.getByText("Not working")).toBeTruthy();
    expect(screen.getByText(/Cannot find module/)).toBeTruthy();
    expect(screen.getByText("2.0.14")).toBeTruthy();
  });

  it("names the release an outdated CLI is behind", async () => {
    stub({ codex: row({ backend: "codex", status: "outdated", version: "0.9.0", latest: "0.10.0", detail: "behind" }) });
    render(<HarnessCliStatus />);
    expect(await screen.findByText("0.9.0 → 0.10.0")).toBeTruthy();
    expect(screen.getByText("Update available")).toBeTruthy();
  });

  it("says when nothing has been checked yet", async () => {
    stub({});
    render(<HarnessCliStatus />);
    expect(await screen.findByText("Not checked yet.")).toBeTruthy();
  });

  it("checks again for the operator and shows the new answer", async () => {
    const fetchMock = stub(
      { codex: row({ backend: "codex", status: "missing", version: null, path: null, detail: "not installed" }) },
      { codex: row({ backend: "codex", version: "0.46.0", latest: "0.46.0" }) },
    );
    render(<HarnessCliStatus />);
    await screen.findByText("Not installed");
    fireEvent.click(screen.getByText("Check again"));
    await screen.findByText("Installed");
    expect(screen.getByText("0.46.0")).toBeTruthy();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("says so when the check could not run", async () => {
    stub({ codex: row({ backend: "codex" }) }, 503);
    render(<HarnessCliStatus />);
    await screen.findByText("Codex");
    fireEvent.click(screen.getByText("Check again"));
    expect(await screen.findByText("Could not check again (503).")).toBeTruthy();
  });

  it("offers no recheck to an account that is not an admin", async () => {
    useSessionStore.setState({ identity: { label: "bo", user_id: "u2", is_admin: false } });
    stub({ codex: row({ backend: "codex" }) });
    render(<HarnessCliStatus />);
    await screen.findByText("Codex");
    expect(screen.queryByText("Check again")).toBeNull();
  });

  it("offers the recheck to an admin", async () => {
    useSessionStore.setState({ identity: { label: "ad", user_id: "u1", is_admin: true } });
    stub({ codex: row({ backend: "codex" }) });
    render(<HarnessCliStatus />);
    await screen.findByText("Codex");
    await waitFor(() => expect(screen.getByText("Check again")).toBeTruthy());
  });
});
