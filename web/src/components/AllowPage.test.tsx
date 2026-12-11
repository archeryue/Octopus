/**
 * Letting an outside app in (channels.md §5). What matters: the page says where
 * the answer goes, never lets anything in without a Channel being chosen, and
 * survives an expired request or a lapsed sign-in.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { AllowPage } from "./AllowPage";
import { useSessionStore } from "../stores/sessionStore";
import type { ChannelInfo } from "../api";

const channel = (id: string, name: string, may_read = true): ChannelInfo => ({
  id,
  name,
  agents: [{ id: "a1", name: "Octo", description: "", may_read }],
  connections: [],
  created_at: "2026-12-01T00:00:00Z",
});

let channels: ChannelInfo[];
let posts: { path: string; body: unknown }[];
let answers: Record<string, () => Response>;
const leaveTo = vi.fn();

const respond = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

beforeEach(() => {
  channels = [];
  posts = [];
  answers = {};
  leaveTo.mockReset();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: unknown, init?: RequestInit) => {
      const path = new URL(String(url)).pathname;
      if (init?.method === "POST")
        posts.push({ path, body: init.body ? JSON.parse(String(init.body)) : null });
      if (answers[path]) return answers[path]();
      if (path === "/api/oauth/requests/r1")
        return respond({ app: "Claude", returns_to: "claude.ai", kind: "far", display: "Far" });
      if (path.endsWith("/allow")) return respond({ redirect: "https://claude.ai/cb?code=1" });
      if (path.endsWith("/deny"))
        return respond({ redirect: "https://claude.ai/cb?error=access_denied" });
      if (path === "/api/auth/identity")
        return respond({ label: "archer", user_id: "u1", is_admin: true });
      if (path === "/api/agents")
        return respond([
          { id: "a1", name: "Octo", avatar: null, channels_may_read: true },
          { id: "a2", name: "Quiet", avatar: null, channels_may_read: false },
        ]);
      if (path === "/api/channels" && init?.method === "POST") {
        const made = channel("new1", "Claude");
        channels = [...channels, made];
        return respond(made, 201);
      }
      return respond({ channels, kinds: [] });
    })
  );
  useSessionStore.setState({
    token: "t",
    identity: null,
    channels: [],
    channelKinds: [],
    agents: [],
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const show = () => render(<AllowPage requestId="r1" leaveTo={leaveTo} />);
const allowButton = () => screen.getByRole("button", { name: "Allow" }) as HTMLButtonElement;

describe("AllowPage", () => {
  it("says which app, where the answer goes and who is signed in", async () => {
    channels = [channel("c1", "Personal")];
    show();
    expect((await screen.findByRole("heading")).textContent).toBe("Let Claude reach your Agents?");
    expect(screen.getByText("claude.ai")).toBeTruthy();
    expect(screen.getByText("Signed in as archer")).toBeTruthy();
    expect(screen.getByRole("radio", { name: /Personal.*Octo · past work can be read/ })).toBeTruthy();
  });

  it("lets it in to the only Channel, and goes back to the app", async () => {
    channels = [channel("c1", "Personal")];
    show();
    await screen.findByRole("heading");
    fireEvent.click(allowButton());
    await waitFor(() => expect(leaveTo).toHaveBeenCalledWith("https://claude.ai/cb?code=1"));
    expect(posts).toEqual([
      { path: "/api/oauth/requests/r1/allow", body: { channel_id: "c1" } },
    ]);
    expect(screen.getByRole("status").textContent).toContain("Going back to claude.ai");
  });

  it("chooses nothing for the person when there is more than one Channel", async () => {
    channels = [channel("c1", "Personal"), channel("c2", "Work", false)];
    show();
    await screen.findByRole("heading");
    expect(allowButton().disabled).toBe(true);
    fireEvent.click(screen.getByRole("radio", { name: /Work.*past work is private/ }));
    fireEvent.click(allowButton());
    await waitFor(() => expect(posts[0]?.body).toEqual({ channel_id: "c2" }));
  });

  it("makes the first Channel on the spot, and makes it once if allowing fails", async () => {
    answers["/api/oauth/requests/r1/allow"] = () => respond({ detail: "Busy." }, 503);
    show();
    await screen.findByRole("heading");
    expect(allowButton().disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox", { name: /Octo/ }));
    fireEvent.click(allowButton());
    expect((await screen.findByRole("alert")).textContent).toBe("Busy.");
    expect(leaveTo).not.toHaveBeenCalled();
    delete answers["/api/oauth/requests/r1/allow"];
    fireEvent.click(allowButton());
    await waitFor(() => expect(leaveTo).toHaveBeenCalled());
    expect(posts).toEqual([
      { path: "/api/channels", body: { name: "Personal", agents: ["a1"] } },
      { path: "/api/oauth/requests/r1/allow", body: { channel_id: "new1" } },
      { path: "/api/oauth/requests/r1/allow", body: { channel_id: "new1" } },
    ]);
  });

  it("denies, and tells the app so", async () => {
    show();
    await screen.findByRole("heading");
    fireEvent.click(screen.getByRole("button", { name: "Deny" }));
    await waitFor(() =>
      expect(leaveTo).toHaveBeenCalledWith("https://claude.ai/cb?error=access_denied")
    );
  });

  it("says so when the request has expired", async () => {
    answers["/api/oauth/requests/r1"] = () =>
      respond({ detail: "This request has expired. Start again from the app." }, 404);
    show();
    expect(await screen.findByText("This request has expired. Start again from the app.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
  });

  it("goes to sign-in when the bearer has lapsed", async () => {
    answers["/api/oauth/requests/r1"] = () => respond({ detail: "Invalid token" }, 401);
    show();
    await waitFor(() => expect(useSessionStore.getState().token).toBe(""));
  });
});
