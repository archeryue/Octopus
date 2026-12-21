/**
 * The Harness page's sign-in dialog (antigravity-backend.md §6): which
 * backends it offers, and how each signs in, come from `GET /api/backends` —
 * the page names none of them itself.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { useSessionStore } from "../stores/sessionStore";
import { HarnessPage, endingSoon, lastsUntil } from "./HarnessPage";

const ORIGIN = window.location.origin;

type Call = { url: string; method: string; body: unknown };

function stub(credentials: unknown[] = []) {
  const calls: Call[] = [];
  const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    calls.push({ url, method, body });
    const json = (status: number, data: unknown) => ({
      ok: status < 400,
      status,
      json: async () => data,
    });
    if (url === `${ORIGIN}/api/backends`) {
      return json(200, { available: [], models: {}, health: {} });
    }
    if (url === `${ORIGIN}/api/credentials` && method === "GET") return json(200, credentials);
    if (url.endsWith("/oauth/start")) {
      return json(201, {
        login_id: "agy-login",
        device_url: "https://accounts.google.com/o/oauth2/v2/auth?client_id=x",
      });
    }
    if (url.endsWith("/oauth/complete")) {
      return json(201, {
        id: body.credential_id ?? "new-cred",
        backend: "antigravity",
        label: body.label,
        auth_type: "oauth",
        created_at: "2026-12-09T00:00:00Z",
      });
    }
    return json(204, {});
  });
  vi.stubGlobal("fetch", fetchMock);
  return calls;
}

beforeEach(() => {
  useSessionStore.setState({
    token: "t",
    identity: { label: "op", user_id: null, is_admin: false },
    credentials: [],
    agents: [],
  });
  useSessionStore.getState().setBackendInfo({
    registered: ["claude-code", "codex", "antigravity", "nosignin"],
    display: { "claude-code": "Claude Code", codex: "Codex", antigravity: "Antigravity" },
    login: {
      "claude-code": { method: "oauth_redirect", with: "Anthropic", keeps: "secret" },
      codex: { method: "device_code", with: "ChatGPT", keeps: "directory" },
      antigravity: { method: "oauth_redirect", with: "Google", keeps: "directory" },
      nosignin: null,
    },
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("HarnessPage sign-in", () => {
  it("offers every backend the server says can be signed in to, by its name", async () => {
    stub();
    const { container } = render(<HarnessPage onToggleSidebar={() => {}} />);
    fireEvent.click(container.querySelector(".btn-credential-add")!);
    const choices = Array.from(document.querySelectorAll("[class*='btn-choose-']"));
    expect(choices.map((b) => b.className.match(/btn-choose-(\S+)/)![1])).toEqual([
      "claude-code",
      "codex",
      "antigravity",
    ]);
    expect(screen.getByText("Antigravity")).toBeTruthy();
    expect(screen.getByText(/Sign in with Google/)).toBeTruthy();
  });

  it("signs in to Antigravity by pasting the code back, and says agy keeps the token", async () => {
    const calls = stub();
    const { container } = render(<HarnessPage onToggleSidebar={() => {}} />);
    fireEvent.click(container.querySelector(".btn-credential-add")!);
    fireEvent.click(document.querySelector(".btn-choose-antigravity")!);

    await screen.findByText("Sign in with Antigravity");
    expect(screen.getByText(/Octopus never holds the token/)).toBeTruthy();
    const start = calls.find((c) => c.url.endsWith("/oauth/start"))!;
    expect(start.body).toEqual({ backend: "antigravity", reauth_credential_id: null });
    await screen.findByText(/accounts\.google\.com/);

    fireEvent.change(document.querySelector("#cred-label")!, { target: { value: "Google" } });
    fireEvent.change(document.querySelector("#cred-code")!, { target: { value: "4/0Ab" } });
    fireEvent.click(document.querySelector(".btn-cred-submit")!);

    await waitFor(() =>
      expect(useSessionStore.getState().credentials.map((c) => c.label)).toEqual(["Google"])
    );
    const complete = calls.find((c) => c.url.endsWith("/oauth/complete"))!;
    expect(complete.body).toMatchObject({ login_id: "agy-login", code: "4/0Ab", label: "Google" });
  });

  it("asks a device-code backend for a label before it starts", async () => {
    stub();
    const { container } = render(<HarnessPage onToggleSidebar={() => {}} />);
    fireEvent.click(container.querySelector(".btn-credential-add")!);
    fireEvent.click(document.querySelector(".btn-choose-codex")!);
    await screen.findByText("Sign in with Codex");
    expect(document.querySelector("#device-label")).toBeTruthy();
    const start = document.querySelector(".btn-device-start") as HTMLButtonElement;
    expect(start.disabled).toBe(true);
  });

  it("renews an expired Antigravity sign-in in its own credential", async () => {
    const calls = stub([
      {
        id: "ag-1",
        backend: "antigravity",
        label: "Google",
        auth_type: "oauth",
        created_at: "2026-12-01T00:00:00Z",
        needs_reconnect: true,
      },
    ]);
    render(<HarnessPage onToggleSidebar={() => {}} />);
    const reconnect = await screen.findByRole("button", { name: /re-authorize/i });
    fireEvent.click(reconnect);
    await screen.findByText("Sign in with Antigravity");
    const start = calls.find((c) => c.url.endsWith("/oauth/start"))!;
    expect(start.body).toEqual({ backend: "antigravity", reauth_credential_id: "ag-1" });
  });
});

describe("a year-long sign-in (durable-sign-ins.md §2, §4)", () => {
  const year = (days: number) => ({
    id: "c-year",
    backend: "claude-code",
    label: "Max",
    auth_type: "oauth",
    created_at: "2026-12-21T00:00:00Z",
    needs_reconnect: false,
    long_lived: true,
    token_expires_at: new Date(Date.now() + days * 86400_000).toISOString(),
  });

  it("says until when it lasts, and offers to renew it in its last two weeks", async () => {
    expect(lastsUntil({ long_lived: false, token_expires_at: "2027-01-01T00:00:00Z" })).toBeNull();
    expect(endingSoon(year(200))).toBe(false);
    expect(endingSoon(year(10))).toBe(true);
    expect(endingSoon({ long_lived: false, token_expires_at: new Date().toISOString() })).toBe(false);

    stub([year(200)]);
    const { unmount } = render(<HarnessPage onToggleSidebar={() => {}} />);
    expect((await screen.findByText(/valid until/)).textContent).toContain(lastsUntil(year(200))!);
    expect(screen.queryByRole("button", { name: /renew/i })).toBeNull();
    unmount();

    stub([year(10)]);
    render(<HarnessPage onToggleSidebar={() => {}} />);
    expect(await screen.findByRole("button", { name: /renew/i })).toBeTruthy();
    expect(document.querySelector(".ending-soon")?.textContent).toBe("ends soon");
  });
});
